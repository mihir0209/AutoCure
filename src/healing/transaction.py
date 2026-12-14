"""Single-file transactions under exclusive cooperative workspace ownership.

Not a filesystem jail or protection against non-cooperating external editors.
Recovery is never reconstructed from decoded source text.
"""
from __future__ import annotations

import codecs
import ctypes
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import tokenize
from dataclasses import dataclass
from typing import Optional


class TransactionError(RuntimeError):
    """The transaction cannot establish a verified terminal state."""


@dataclass(frozen=True)
class SourceSnapshot:
    path: str
    data: bytes
    mode: int
    identity: tuple
    digest: str

    @staticmethod
    def _identity(info):
        # On Windows stat and fstat can disagree on the meaning of ctime
        # (creation vs metadata change). Compare the explicit creation time.
        stamp = getattr(info, 'st_birthtime_ns', info.st_ctime_ns) if os.name == 'nt' else info.st_ctime_ns
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, stamp)

    @staticmethod
    def decode(data: bytes) -> str:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
        if encoding not in ("utf-8", "utf-8-sig"):
            raise TransactionError("Only UTF-8 source with an optional UTF-8 BOM is supported")
        return data.decode("utf-8-sig")

    @classmethod
    def capture(cls, path: str):
        path = os.path.abspath(path)
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise TransactionError('Target must be a regular file with a single link')
        with open(path, "rb") as source:
            before = os.fstat(source.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise TransactionError("Target is not a regular file")
            data = source.read()
            after = os.fstat(source.fileno())
        if (cls._identity(info) != cls._identity(before) or cls._identity(before) != cls._identity(after)
                or cls._identity(after) != cls._identity(os.lstat(path)) or after.st_nlink != 1):
            raise TransactionError("Source changed while being read")
        cls.decode(data)
        return cls(path, data, stat.S_IMODE(after.st_mode), cls._identity(after), hashlib.sha256(data).hexdigest())

    @property
    def text(self):
        return self.decode(self.data)

    def encode(self, text: str) -> bytes:
        prefix = codecs.BOM_UTF8 if self.data.startswith(codecs.BOM_UTF8) else b""
        return prefix + text.encode("utf-8")

    def matches(self, path: str, *, identity: bool = True) -> bool:
        try:
            other = self.capture(path)
        except (OSError, ValueError, SyntaxError, UnicodeError, TransactionError):
            return False
        return (not identity or self.identity == other.identity) and self.data == other.data and self.mode == other.mode


def _recovery_directory(root: str) -> Path:
    key = hashlib.sha256(os.path.normcase(os.path.realpath(root)).encode()).hexdigest()
    return Path(tempfile.gettempdir()).resolve() / f'autocure-recovery-{key}'


def _private_directory(root: str) -> str:
    location = _recovery_directory(root)
    if location.is_relative_to(Path(root).resolve()):
        raise TransactionError('Recovery directory must be outside the workspace')
    directory = str(location)
    os.mkdir(directory, 0o700)
    try:
        if os.name == "nt":
            # Protected DACL: only the current owner receives inherited full access.
            from ctypes import wintypes
            advapi = ctypes.WinDLL("advapi32", use_last_error=True)
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            convert = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
            convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
            convert.restype = wintypes.BOOL
            apply = advapi.SetFileSecurityW
            apply.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
            apply.restype = wintypes.BOOL
            kernel.LocalFree.argtypes = [ctypes.c_void_p]
            descriptor = ctypes.c_void_p()
            if not convert("D:P(A;OICI;FA;;;OW)", 1, ctypes.byref(descriptor), None):
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                if not apply(directory, 0x80000004, descriptor):
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                kernel.LocalFree(descriptor)
        else:
            os.chmod(directory, 0o700)
        return directory
    except BaseException:
        os.rmdir(directory)
        raise


class WorkspaceLease:
    """Nonblocking, process-wide cooperative ownership of one canonical workspace."""

    _held = set()
    _guard = threading.Lock()

    def __init__(self, root: str):
        self.root = os.path.normcase(os.path.realpath(root))
        self.handle = None

    def __enter__(self):
        with self._guard:
            if self.root in self._held:
                raise TransactionError("Workspace is already owned by this process")
            self._held.add(self.root)
        try:
            self._acquire()
            pending = _recovery_directory(self.root)
            if os.path.lexists(pending):
                raise TransactionError(f'Unresolved transaction. Inspect recovery files at {pending}')
            return self
        except BaseException:
            self.__exit__()
            raise

    def _acquire(self):
        if os.name == "nt":
            from ctypes import wintypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
            kernel.CreateMutexW.restype = wintypes.HANDLE
            kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel.ReleaseMutex.argtypes = [wintypes.HANDLE]
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            name = "Global\\AutoCureWorkspace-" + hashlib.sha256(self.root.encode()).hexdigest()
            handle = kernel.CreateMutexW(None, False, name)
            if not handle:
                raise ctypes.WinError(ctypes.get_last_error())
            status = kernel.WaitForSingleObject(handle, 0)
            if status != 0:
                if status == 0x80:
                    kernel.ReleaseMutex(handle)
                kernel.CloseHandle(handle)
                raise TransactionError("Workspace is busy or its previous owner did not finalize")
            self.handle = (kernel, handle)
        else:
            import fcntl
            fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BaseException:
                os.close(fd)
                raise TransactionError("Workspace is already owned by another transaction")
            self.handle = fd
        return self

    def __exit__(self, *exc):
        if self.handle is not None:
            if os.name == "nt":
                kernel, handle = self.handle
                kernel.ReleaseMutex(handle)
                kernel.CloseHandle(handle)
            else:
                os.close(self.handle)
            self.handle = None
        with self._guard:
            self._held.discard(self.root)


# Do not release ownership while admitted descendants may still mutate the workspace.
_quarantined_transactions = []


class PatchTransaction:
    """One scoped apply/test/retain-or-restore owner; exit restores unless committed."""

    def __init__(self, root: str, path: str, snapshot: SourceSnapshot, candidate: bytes):
        self.root, self.path = root, path
        self.original, self.candidate = snapshot, candidate
        self.lease = WorkspaceLease(root)
        self.directory = None
        self.recovery_path = None
        self.expected: Optional[SourceSnapshot] = None
        self.stage = "created"
        self.final_state = "unknown"
        self.recovery_state = "unavailable"
        self.errors = []
        self.applied = False
        self.finalized = False
        self.restore_attempted = False
        self.tree_stopped = True
        self.active = False

    def __enter__(self):
        self.lease.__enter__()
        self.active = True
        try:
            if self.original is None or os.path.normcase(os.path.abspath(self.path)) != os.path.normcase(self.original.path):
                raise TransactionError("Patch lacks an exact snapshot bound to this target")
            if not Path(self.path).resolve().is_relative_to(Path(self.root).resolve()):
                raise TransactionError('Target is outside the workspace')
            if not self.original.matches(self.path):
                self.final_state = "conflict"
                raise TransactionError("Target changed since patch generation")
            self.final_state = "original-unchanged"
            self.directory = _private_directory(self.root)
            self.recovery_path = os.path.join(self.directory, "source.snapshot")
            self.manifest = os.path.join(self.directory, 'transaction.json')
            self.record = {'target': self.original.path, 'mode': self.original.mode,
                           'original_sha256': self.original.digest,
                           'candidate_sha256': hashlib.sha256(self.candidate).hexdigest()}
            with open(self.manifest, 'x', encoding='utf-8') as manifest:
                json.dump(self.record, manifest)
                manifest.flush()
                os.fsync(manifest.fileno())
            with open(self.recovery_path, "xb") as recovery:
                os.chmod(self.recovery_path, 0o600)
                recovery.write(self.original.data)
                recovery.flush()
                os.fsync(recovery.fileno())
            self._recovery()
            self.stage = "snapshot"
            return self
        except BaseException:
            # Admission never writes to the target. Retire only our own files.
            if self.directory:
                try:
                    Path(self.recovery_path).unlink(missing_ok=True)
                    Path(self.manifest).unlink(missing_ok=True)
                    os.rmdir(self.directory)
                except OSError as error:
                    self.errors.append(f'Incomplete recovery setup at {self.directory}: {error}')
            self.lease.__exit__()
            self.active = False
            raise

    def _recovery(self) -> bytes:
        try:
            with open(self.manifest, encoding='utf-8') as manifest:
                if json.load(manifest) != self.record:
                    raise TransactionError('Recovery manifest does not match this transaction')
            with open(self.recovery_path, "rb") as source:
                data = source.read()
            if hashlib.sha256(data).hexdigest() != self.original.digest or data != self.original.data:
                raise TransactionError("Recovery snapshot is corrupt")
        except (OSError, ValueError, TypeError, TransactionError) as error:
            self.recovery_state = "unavailable"
            raise TransactionError(f"Recovery files missing or corrupt at {self.directory}") from error
        self.recovery_state = "verified-available"
        return data

    def _require_active(self):
        if not self.active or self.finalized:
            raise TransactionError("Transaction is not active")
        if not self.tree_stopped:
            raise TransactionError("Test-process tree has not been stopped and reaped")

    def _replace(self, data: bytes, expected: SourceSnapshot) -> SourceSnapshot:
        fd, staged = tempfile.mkstemp(prefix=".autocure-stage-", dir=os.path.dirname(self.path))
        try:
            with os.fdopen(fd, "wb") as destination:
                destination.write(data)
                destination.flush()
                os.fsync(destination.fileno())
            os.chmod(staged, self.original.mode)
            staged_snapshot = SourceSnapshot.capture(staged)
            if staged_snapshot.data != data or staged_snapshot.mode != self.original.mode:
                raise TransactionError("Staged source did not match candidate bytes or permissions")
            if not expected.matches(self.path):
                self.final_state = "conflict"
                raise TransactionError("Target changed at the pre-write checkpoint")
            # If replacement raises after taking effect, bind the observed new inode.
            try:
                os.replace(staged, self.path)
            except BaseException:
                current = SourceSnapshot.capture(self.path)
                if current.identity[:2] == staged_snapshot.identity[:2] and current.data == data and current.mode == self.original.mode:
                    self.expected = current
                raise
            current = SourceSnapshot.capture(self.path)
            # Rename may update ctime; compare inode, bytes and mode, then bind the full new identity.
            if current.identity[:2] != staged_snapshot.identity[:2] or current.data != data or current.mode != self.original.mode:
                self.final_state = "conflict"
                raise TransactionError("Target changed during replacement")
            self.expected = current
            return current
        finally:
            if os.path.exists(staged):
                os.unlink(staged)

    def apply(self):
        self._require_active()
        if self.applied:
            raise TransactionError("Candidate was already applied")
        self.stage = "validate"
        compile(self.candidate, self.path, 'exec', dont_inherit=True)
        self._recovery()
        self.stage = "apply"
        self._replace(self.candidate, self.original)
        self.applied = True
        self.final_state = "unknown"
        self.stage = "applied"
        return True

    def restore(self):
        self._require_active()
        self.restore_attempted = True
        self.stage = "restore"
        data = self._recovery()
        if self.original.matches(self.path):
            self.final_state = "original-unchanged"
        elif self.expected is not None and self.expected.matches(self.path):
            restored = self._replace(data, self.expected)
            if restored.data != self.original.data or restored.mode != self.original.mode or not restored.matches(self.path):
                raise TransactionError("Restored source could not be verified")
            self.final_state = "original-restored"
        else:
            self.final_state = "conflict"
            raise TransactionError("Observed target change prevents restoration")
        self.finalized = True
        self.stage = "restored"
        self._dispose()
        return self.final_state == "original-restored"

    def retain(self):
        self._require_active()
        self.stage = "retain"
        self._recovery()
        if not self.applied or self.expected is None or not self.expected.matches(self.path):
            self.final_state = "conflict"
            raise TransactionError("Candidate changed before retention")
        self.final_state = "candidate-retained"
        self.finalized = True
        self.stage = "retained"
        self._dispose()

    def _dispose(self):
        self.stage = "cleanup"
        os.unlink(self.recovery_path)
        self.recovery_state = "disposed"
        os.unlink(self.manifest)
        os.rmdir(self.directory)
        self.stage = "finalized"

    def metadata(self):
        if self.recovery_state == "verified-available":
            try:
                self._recovery()
            except TransactionError:
                pass
        metadata = {"stage": self.stage, "final_state": self.final_state,
                    "recovery_state": self.recovery_state, "errors": list(self.errors),
                    "tree_stopped": self.tree_stopped}
        if self.recovery_state == "verified-available":
            metadata["recovery_path"] = self.recovery_path
        return metadata

    def __exit__(self, exc_type, exc, traceback):
        try:
            if not self.tree_stopped:
                self.final_state = "unknown"
                self.errors.append("Test-process tree termination unresolved; workspace ownership quarantined")
                _quarantined_transactions.append(self)
            elif not self.finalized and not self.restore_attempted:
                try:
                    self.restore()
                except Exception as error:
                    self.errors.append(f"{self.stage}: {error}")
                    if exc is None:
                        raise TransactionError("Automatic restoration failed") from error
        finally:
            if self.tree_stopped:
                self.active = False
                self.lease.__exit__()
        return False
