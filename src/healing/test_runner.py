"""Bounded test execution with owned descendants, not a security sandbox.

Linux uses a dedicated, single-admission subreaper: only that supervisor may
adopt/reap children. Windows admits a suspended process into a non-breakaway
Job before executing any target instructions. Other platforms fail closed.
The caller must still provide resource limits and exclusive workspace ownership.
Tests run as the caller and must not deliberately attack the supervisor itself.
"""

from __future__ import annotations

import ctypes
import json
import math
import os
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from typing import Optional


_OUTPUT_LIMIT = 1024 * 1024
_POLL_INTERVAL = 0.005
_HELPER_MODE = "--autocure-owned-test-supervisor"


@dataclass
class TestRun:
    exit_code: int
    output: str
    duration_seconds: float
    outcome: str
    tree_stopped: bool
    error: Optional[str] = None
    passed: tuple = ()
    failures: tuple = ()
    tests: tuple = ()

    __test__ = False


def _environment(root: str) -> dict[str, str]:
    # In particular: no credentials, PYTHONPATH, PYTHONSTARTUP, pytest options,
    # user site packages, or inherited plugin configuration from the host.
    names = ("PATH", "SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "SystemDrive")
    env = {name: os.environ[name] for name in names if name in os.environ}
    home = os.path.join(root, "home")
    cache = os.path.join(root, "cache")
    temporary = os.path.join(root, "tmp")
    pycache = os.path.join(root, "pycache")
    for directory in (home, cache, temporary, pycache):
        os.mkdir(directory, 0o700)
    env.update(
        HOME=home, USERPROFILE=home, APPDATA=cache, LOCALAPPDATA=cache,
        TMPDIR=temporary, TMP=temporary, TEMP=temporary,
        XDG_CACHE_HOME=cache, XDG_CONFIG_HOME=home, XDG_DATA_HOME=home,
        PYTHONPYCACHEPREFIX=pycache, PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1",
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONIOENCODING="utf-8:replace",
        PYTHONUNBUFFERED="1", LANG="C.UTF-8", LC_ALL="C.UTF-8",
    )
    # Pytest's own cache is otherwise relative to the repository, not XDG.
    # This controls its cache only; custom command argv is never modified.
    env["PYTEST_ADDOPTS"] = "-o " + json.dumps("cache_dir=" + cache, ensure_ascii=False)
    return env


def _restrict_windows_root(root: str) -> None:
    from ctypes import wintypes as w

    security = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    convert = security.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [w.LPCWSTR, w.DWORD, ctypes.POINTER(w.LPVOID), w.LPVOID]
    convert.restype = w.BOOL
    set_security = security.SetFileSecurityW
    set_security.argtypes, set_security.restype = [w.LPCWSTR, w.DWORD, w.LPVOID], w.BOOL
    kernel.LocalFree.argtypes, kernel.LocalFree.restype = [w.HANDLE], w.HANDLE
    descriptor = w.LPVOID()
    # Protected DACL, inherited by children: only each object's owner and SYSTEM.
    if not convert("D:P(A;OICI;FA;;;OW)(A;OICI;FA;;;SY)", 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not set_security(root, 0x80000004, descriptor):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.LocalFree(descriptor)


def _remove_root(root: str, deadline: float) -> None:
    # Do not let a test-generated directory forest make cleanup unbounded.
    def check() -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError("private test-directory cleanup exceeded deadline")

    def remove(directory: str) -> None:
        check()
        with os.scandir(directory) as entries:
            for entry in entries:
                check()
                if entry.is_dir(follow_symlinks=False):
                    remove(entry.path)
                else:
                    os.unlink(entry.path)
        check()
        os.rmdir(directory)

    remove(root)


class _LinuxOwner:
    def __init__(self) -> None:
        self.process: Optional[subprocess.Popen] = None
        self.status_fd: Optional[int] = None
        self.status = bytearray()
        self.result: Optional[dict] = None

    def start(self, command: list[str], cwd: str, env: dict[str, str],
              work_deadline: float, stop_deadline: float) -> None:
        read_fd, write_fd = os.pipe()
        self.status_fd = read_fd
        os.set_blocking(read_fd, False)
        previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
        try:
            self.process = subprocess.Popen(
                [sys.executable, "-I", "-S", os.path.abspath(__file__), _HELPER_MODE,
                 str(write_fd), str(work_deadline), str(stop_deadline),
                 json.dumps(command)],
                cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                close_fds=True, pass_fds=(write_fd,), start_new_session=True,
            )
            os.set_blocking(self.process.stdout.fileno(), False)
        finally:
            os.close(write_fd)
            signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)

    def read_output(self) -> bytes:
        if self.process is None or self.process.stdout is None:
            return b""
        try:
            return os.read(self.process.stdout.fileno(), 65536)
        except BlockingIOError:
            return b""

    def poll(self) -> Optional[dict]:
        # Check liveness before reading status: a packet can arrive between
        # these operations, but cannot arrive after an observed helper exit.
        code = self.process.poll() if self.process is not None else None
        if self.status_fd is not None:
            try:
                packet = os.read(self.status_fd, 8192)
            except BlockingIOError:
                packet = b""
            self.status.extend(packet)
            if len(self.status) > 8192:
                raise RuntimeError("oversized supervisor status")
            if b"\n" in self.status and self.result is None:
                result = json.loads(self.status.split(b"\n", 1)[0])
                if (not isinstance(result, dict)
                        or type(result.get("tree_stopped")) is not bool
                        or type(result.get("exit_code")) is not int
                        or result.get("outcome") not in {
                            "completed-pass", "completed-fail", "timeout", "launch-error"}):
                    raise RuntimeError("invalid supervisor status")
                self.result = result
        if code is None:
            return None
        if self.result is not None:
            return self.result
        return dict(exit_code=127, outcome="launch-error", tree_stopped=False,
                    error="test supervisor exited without tree-stop evidence")

    def stop(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)

    def close(self, deadline: float) -> bool:
        stopped = True
        try:
            if self.process is not None:
                if self.process.poll() is None:
                    self.process.kill()
                    try:
                        self.process.wait(timeout=max(0, deadline - time.monotonic()))
                    except subprocess.TimeoutExpired:
                        stopped = False
        finally:
            if self.process is not None and self.process.stdout is not None:
                self.process.stdout.close()
            if self.status_fd is not None:
                os.close(self.status_fd)
                self.status_fd = None
        return stopped


def _linux_supervisor(status_fd: int, work_deadline: float,
                      stop_deadline: float, command: list[str]) -> int:
    """Internal standalone child. Never import the repository's package here."""
    interrupted = False
    child: Optional[subprocess.Popen] = None
    result = dict(exit_code=127, outcome="launch-error", tree_stopped=False, error=None)

    def stop_requested(_number: int, _frame: object) -> None:
        nonlocal interrupted
        interrupted = True

    signal.signal(signal.SIGTERM, stop_requested)
    signal.signal(signal.SIGINT, stop_requested)
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    # The parent blocks these only across admission to avoid losing ownership
    # to a KeyboardInterrupt between fork/exec and assignment of its handle.
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT, signal.SIGTERM})
    children_path = f"/proc/self/task/{os.getpid()}/children"
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
            raise OSError(ctypes.get_errno(), "cannot establish child subreaper")
        enabled = ctypes.c_int()
        if libc.prctl(37, ctypes.byref(enabled), 0, 0, 0) != 0 or enabled.value != 1:
            raise RuntimeError("child subreaper could not be verified")
        # Establish that enumeration works before admitting the only test tree.
        with open(children_path, encoding="ascii") as source:
            if source.read().strip():
                raise RuntimeError("supervisor already has children")
        if interrupted or time.monotonic() >= work_deadline:
            result.update(exit_code=124, outcome="timeout")
        else:
            child = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                     close_fds=True, start_new_session=True)
            while True:
                code = child.poll()
                if code is not None:
                    result.update(exit_code=code,
                                  outcome="completed-pass" if code == 0 else "completed-fail")
                    break
                if interrupted or time.monotonic() >= work_deadline:
                    result.update(exit_code=124, outcome="timeout")
                    break
                time.sleep(min(_POLL_INTERVAL, max(0, work_deadline - time.monotonic())))
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        # No unrelated children are ever admitted to this single-purpose
        # supervisor. A child PID remains pinned (possibly a zombie) until WE
        # reap it, so kill cannot race with PID reuse. Killing direct children
        # repeatedly adopts and then stops setsid/double-fork escapees too.
        try:
            while time.monotonic() < stop_deadline:
                with open(children_path, encoding="ascii") as source:
                    children = [int(pid) for pid in source.read().split()]
                for pid in children:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                empty = False
                while True:
                    try:
                        pid, _status = os.waitpid(-1, os.WNOHANG)
                    except ChildProcessError:
                        empty = True
                        break
                    if pid == 0:
                        break
                if empty:
                    result["tree_stopped"] = True
                    break
                time.sleep(min(_POLL_INTERVAL, max(0, stop_deadline - time.monotonic())))
            if not result["tree_stopped"]:
                result["error"] = "test descendants could not be stopped/reaped before deadline"
            if child is not None and child.returncode is None and result["tree_stopped"]:
                # waitpid above has reaped it; prevent Popen's destructor from
                # retaining a misleading live-process entry.
                child.returncode = -signal.SIGKILL
        except Exception as exc:
            result["error"] = f"tree cleanup failed: {type(exc).__name__}: {exc}"
        try:
            os.write(status_fd, json.dumps(result).encode("utf-8", "replace") + b"\n")
        finally:
            os.close(status_fd)
    return 0


class _WindowsOwner:
    """Win32 API admission; Popen cannot expose its suspended primary thread."""

    def __init__(self) -> None:
        from ctypes import wintypes as w

        self.w = w
        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        self.job = self.process = self.thread = self.reader = None
        self.admitted = False
        self.terminated = False
        self.members = []
        self.observed_total = None
        self.code: Optional[int] = None

        class SECURITY_ATTRIBUTES(ctypes.Structure):
            _fields_ = [("length", w.DWORD), ("descriptor", w.LPVOID), ("inherit", w.BOOL)]

        class STARTUPINFO(ctypes.Structure):
            _fields_ = [("cb", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR),
                        ("title", w.LPWSTR), ("x", w.DWORD), ("y", w.DWORD),
                        ("xsize", w.DWORD), ("ysize", w.DWORD), ("xchars", w.DWORD),
                        ("ychars", w.DWORD), ("fill", w.DWORD), ("flags", w.DWORD),
                        ("show", w.WORD), ("reserved_size", w.WORD),
                        ("reserved_bytes", ctypes.POINTER(ctypes.c_byte)),
                        ("stdin", w.HANDLE), ("stdout", w.HANDLE), ("stderr", w.HANDLE)]

        class STARTUPINFOEX(ctypes.Structure):
            _fields_ = [("startup", STARTUPINFO), ("attributes", w.LPVOID)]

        class PROCESS_INFORMATION(ctypes.Structure):
            _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE),
                        ("pid", w.DWORD), ("tid", w.DWORD)]

        class BASIC_LIMIT(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                        ("flags", w.DWORD), ("min_ws", ctypes.c_size_t),
                        ("max_ws", ctypes.c_size_t), ("active_limit", w.DWORD),
                        ("affinity", ctypes.c_size_t), ("priority", w.DWORD),
                        ("scheduling", w.DWORD)]

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in
                        ("read_ops", "write_ops", "other_ops", "read_bytes", "write_bytes", "other_bytes")]

        class EXTENDED_LIMIT(ctypes.Structure):
            _fields_ = [("basic", BASIC_LIMIT), ("io", IO_COUNTERS),
                        ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                        ("peak_process", ctypes.c_size_t), ("peak_job", ctypes.c_size_t)]

        class ACCOUNTING(ctypes.Structure):
            _fields_ = [("user", ctypes.c_longlong), ("kernel", ctypes.c_longlong),
                        ("period_user", ctypes.c_longlong), ("period_kernel", ctypes.c_longlong),
                        ("faults", w.DWORD), ("total", w.DWORD),
                        ("active", w.DWORD), ("terminated", w.DWORD)]

        self.SA, self.SI, self.PI = SECURITY_ATTRIBUTES, STARTUPINFOEX, PROCESS_INFORMATION
        self.LIMIT, self.ACCOUNTING = EXTENDED_LIMIT, ACCOUNTING
        signatures = {
            "CreateJobObjectW": (w.HANDLE, [ctypes.POINTER(SECURITY_ATTRIBUTES), w.LPCWSTR]),
            "SetInformationJobObject": (w.BOOL, [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD]),
            "QueryInformationJobObject": (w.BOOL, [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD, w.LPVOID]),
            "AssignProcessToJobObject": (w.BOOL, [w.HANDLE, w.HANDLE]),
            "TerminateJobObject": (w.BOOL, [w.HANDLE, w.UINT]),
            "CreatePipe": (w.BOOL, [ctypes.POINTER(w.HANDLE), ctypes.POINTER(w.HANDLE), ctypes.POINTER(SECURITY_ATTRIBUTES), w.DWORD]),
            "SetHandleInformation": (w.BOOL, [w.HANDLE, w.DWORD, w.DWORD]),
            "CreateFileW": (w.HANDLE, [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.POINTER(SECURITY_ATTRIBUTES), w.DWORD, w.DWORD, w.HANDLE]),
            "InitializeProcThreadAttributeList": (w.BOOL, [w.LPVOID, w.DWORD, w.DWORD, ctypes.POINTER(ctypes.c_size_t)]),
            "UpdateProcThreadAttribute": (w.BOOL, [w.LPVOID, w.DWORD, ctypes.c_size_t, w.LPVOID, ctypes.c_size_t, w.LPVOID, w.LPVOID]),
            "DeleteProcThreadAttributeList": (None, [w.LPVOID]),
            "CreateProcessW": (w.BOOL, [w.LPCWSTR, w.LPWSTR, w.LPVOID, w.LPVOID, w.BOOL, w.DWORD, w.LPVOID, w.LPCWSTR, ctypes.POINTER(STARTUPINFOEX), ctypes.POINTER(PROCESS_INFORMATION)]),
            "ResumeThread": (w.DWORD, [w.HANDLE]),
            "OpenProcess": (w.HANDLE, [w.DWORD, w.BOOL, w.DWORD]),
            "TerminateProcess": (w.BOOL, [w.HANDLE, w.UINT]),
            "WaitForSingleObject": (w.DWORD, [w.HANDLE, w.DWORD]),
            "GetExitCodeProcess": (w.BOOL, [w.HANDLE, ctypes.POINTER(w.DWORD)]),
            "PeekNamedPipe": (w.BOOL, [w.HANDLE, w.LPVOID, w.DWORD, w.LPVOID, ctypes.POINTER(w.DWORD), w.LPVOID]),
            "ReadFile": (w.BOOL, [w.HANDLE, w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD), w.LPVOID]),
            "CloseHandle": (w.BOOL, [w.HANDLE]),
        }
        for name, (restype, argtypes) in signatures.items():
            function = getattr(self.api, name)
            function.restype, function.argtypes = restype, argtypes

    def _check(self, success: object) -> None:
        if not success:
            raise ctypes.WinError(ctypes.get_last_error())

    def start(self, command: list[str], cwd: str, env: dict[str, str],
              work_deadline: float, stop_deadline: float) -> None:
        w, api = self.w, self.api
        self.job = api.CreateJobObjectW(None, None)
        self._check(self.job)
        limit = self.LIMIT()
        limit.basic.flags = 0x2000  # KILL_ON_JOB_CLOSE; deliberately no breakaway flags
        self._check(api.SetInformationJobObject(self.job, 9, ctypes.byref(limit), ctypes.sizeof(limit)))
        security = self.SA(ctypes.sizeof(self.SA), None, True)
        reader, writer = w.HANDLE(), w.HANDLE()
        self._check(api.CreatePipe(ctypes.byref(reader), ctypes.byref(writer), ctypes.byref(security), 0))
        self.reader = reader.value
        nul = None
        attributes = None
        attributes_ready = False
        info = self.PI()
        try:
            self._check(api.SetHandleInformation(reader, 1, 0))
            nul = api.CreateFileW("NUL", 0x80000000, 3, ctypes.byref(security), 3, 0, None)
            if nul == ctypes.c_void_p(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            size = ctypes.c_size_t()
            api.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
            attributes = ctypes.create_string_buffer(size.value)
            self._check(api.InitializeProcThreadAttributeList(attributes, 1, 0, ctypes.byref(size)))
            attributes_ready = True
            handles = (w.HANDLE * 2)(writer.value, nul)
            self._check(api.UpdateProcThreadAttribute(attributes, 0, 0x20002,
                        ctypes.cast(handles, w.LPVOID), ctypes.sizeof(handles), None, None))
            startup = self.SI()
            startup.startup.cb = ctypes.sizeof(startup)
            startup.startup.flags = 0x100  # STARTF_USESTDHANDLES
            startup.startup.stdin = nul
            startup.startup.stdout = startup.startup.stderr = writer.value
            startup.attributes = ctypes.cast(attributes, w.LPVOID)
            environment = ctypes.create_unicode_buffer(
                "\0".join(f"{key}={value}" for key, value in sorted(env.items(), key=lambda item: item[0].upper())) + "\0\0")
            line = ctypes.create_unicode_buffer(subprocess.list2cmdline(command))
            self._check(api.CreateProcessW(None, line, None, None, True,
                        0x4 | 0x400 | 0x80000, environment, cwd,
                        ctypes.byref(startup), ctypes.byref(info)))
            self.process, self.thread = info.process, info.thread
            self._check(api.AssignProcessToJobObject(self.job, self.process))
            self.admitted = True
            if time.monotonic() >= work_deadline:
                raise TimeoutError("test admission exceeded execution deadline")
            if api.ResumeThread(self.thread) == 0xFFFFFFFF:
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            # ctypes can deliver a cooperative interruption immediately after
            # CreateProcess returns. Preserve handles written by the OS even
            # if Python has not yet assigned the instance fields.
            if self.process is None and info.process:
                self.process, self.thread = info.process, info.thread
            if attributes_ready:
                api.DeleteProcThreadAttributeList(attributes)
            api.CloseHandle(writer)
            if nul and nul != ctypes.c_void_p(-1).value:
                api.CloseHandle(nul)

    def read_output(self) -> bytes:
        if not self.reader:
            return b""
        available = self.w.DWORD()
        if not self.api.PeekNamedPipe(self.reader, None, 0, None, ctypes.byref(available), None):
            if ctypes.get_last_error() == 109:  # ERROR_BROKEN_PIPE
                return b""
            raise ctypes.WinError(ctypes.get_last_error())
        count = min(available.value, 65536)
        if not count:
            return b""
        data = ctypes.create_string_buffer(count)
        read = self.w.DWORD()
        self._check(self.api.ReadFile(self.reader, data, count, ctypes.byref(read), None))
        return data.raw[:read.value]

    def poll(self) -> Optional[dict]:
        if not self.process:
            return None
        state = self.api.WaitForSingleObject(self.process, 0)
        if state == 0xFFFFFFFF:
            raise ctypes.WinError(ctypes.get_last_error())
        if state != 0:
            return None
        if self.code is None:
            code = self.w.DWORD()
            self._check(self.api.GetExitCodeProcess(self.process, ctypes.byref(code)))
            self.code = code.value
        # Terminate the job even on immediate successful runner exit.
        self.stop()
        if self._accounting().active:
            return None
        return dict(exit_code=self.code, outcome="completed-pass" if self.code == 0 else "completed-fail",
                    tree_stopped=True, error=None)

    def _accounting(self):
        info = self.ACCOUNTING()
        self._check(self.api.QueryInformationJobObject(self.job, 1, ctypes.byref(info), ctypes.sizeof(info), None))
        return info

    def _pin_members(self) -> None:
        # TerminateJobObject can set ActiveProcesses to zero while processes
        # still hold files open. Pin the live members before requesting exit.
        before = self._accounting()

        class ProcessIds(ctypes.Structure):
            _fields_ = [("assigned", self.w.DWORD), ("count", self.w.DWORD),
                        ("ids", ctypes.c_size_t * max(1, before.active))]

        members = ProcessIds()
        self._check(self.api.QueryInformationJobObject(self.job, 3, ctypes.byref(members), ctypes.sizeof(members), None))
        if members.assigned != members.count:
            raise RuntimeError("Incomplete job process list")
        for pid in members.ids[:members.count]:
            handle = self.api.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE only
            if not handle and ctypes.get_last_error() == 87:  # Process already gone
                continue
            self._check(handle)
            self.members.append(handle)
        self.observed_total = before.total

    def stop(self) -> None:
        if self.job and not self.terminated:
            try:
                if self.admitted:
                    self._pin_members()
                elif self.process:
                    self._check(self.api.TerminateProcess(self.process, 127))
            finally:
                self._check(self.api.TerminateJobObject(self.job, 124))
                self.terminated = True

    def close(self, deadline: float) -> bool:
        try:
            if not self.process:
                return True
            self.stop()
            for handle in (self.process, *self.members):
                milliseconds = max(0, int((deadline - time.monotonic()) * 1000))
                if self.api.WaitForSingleObject(handle, milliseconds) != 0:
                    return False
            if not self.admitted:
                return True
            # A process admitted after the snapshot may have escaped the wait.
            after = self._accounting()
            return after.active == 0 and after.total == self.observed_total
        finally:
            for handle in self.members:
                self.api.CloseHandle(handle)
            self.members.clear()
            for name in ("thread", "process", "reader", "job"):
                handle = getattr(self, name)
                if handle:
                    self.api.CloseHandle(handle)
                    setattr(self, name, None)


def _pytest_result(path: str, result: dict) -> None:
    try:
        with open(path, encoding='utf-8') as stream:
            data = json.loads(stream.read(4 * 1024 * 1024))
        result.update(passed=tuple(data['passed']), failures=tuple(data['failures']), tests=tuple(data['tests']))
        if result['exit_code'] not in (0, 1, 5) or data['errors']:
            raise ValueError('pytest collection, setup, teardown or runner failure')
        if not data['passed'] and not data['failures']:
            result.update(outcome='no-tests', error='No tests executed successfully or failed during the call phase')
        elif bool(result['exit_code']) != bool(data['failures']):
            raise ValueError('pytest exit code disagrees with test outcomes')
    except (OSError, KeyError, TypeError, ValueError) as exc:
        result.update(outcome='pytest-error', error=f'Invalid pytest evidence: {exc}')


def run_tests(command: list[str], cwd: str, timeout: float, *, pytest_probe: bool = False) -> TestRun:
    """Run an explicit command, stopping/reaping its tree before reporting.

    Output is merged as bytes and replacement-decoded UTF-8, capped at 1 MiB
    (additional bytes are drained/discarded). The attempt deadline includes
    admission, execution and cleanup, not just the initial runner's wait.
    An interruption is re-raised with ``tree_stopped`` and ``test_run`` evidence.
    ``tree_stopped=False`` forbids certifying a stable workspace finalization.
    Neither environment isolation nor descendant ownership is a security jail.
    """
    started = time.monotonic()
    if not math.isfinite(timeout) or timeout <= 0:
        return TestRun(127, "", time.monotonic() - started, "launch-error", True,
                       "timeout must be finite and positive")
    deadline = started + timeout
    reserve = min(1.0, timeout * 0.25)
    work_deadline = deadline - reserve
    stop_deadline = deadline - min(0.05, timeout * 0.05)
    output = bytearray()
    root: Optional[str] = None
    owner = None
    result = dict(exit_code=127, outcome="launch-error", tree_stopped=True, error=None)
    interruption: Optional[BaseException] = None
    stopping = False

    def drain(final: bool = False) -> None:
        if owner is None:
            return
        # A continuously writing child must not monopolize deadline checks.
        for _ in range(16 if final else 4):
            if time.monotonic() >= deadline:
                break
            chunk = owner.read_output()
            if not chunk:
                break
            remaining = _OUTPUT_LIMIT - len(output)
            if remaining > 0:
                output.extend(chunk[:remaining])

    try:
        if (not isinstance(command, list) or not command
                or any(not isinstance(arg, str) or "\0" in arg for arg in command)):
            raise ValueError("command must be a nonempty list of NUL-free strings")
        if sys.platform == "linux":
            owner = _LinuxOwner()
        elif os.name == "nt":
            owner = _WindowsOwner()
        else:
            raise RuntimeError("owned test execution requires Linux subreaper or Windows Job support")
        root = tempfile.mkdtemp(prefix="autocure-test-")
        os.chmod(root, 0o700)
        if os.name == "nt":
            _restrict_windows_root(root)
        environment = _environment(root)
        if pytest_probe:
            environment['AUTOCURE_PYTEST_RESULT'] = os.path.join(root, 'pytest-result.json')
        # From this point, lack of admission/completion evidence is unresolved.
        result["tree_stopped"] = False
        owner.start(command, cwd, environment, work_deadline, stop_deadline)
        while time.monotonic() < stop_deadline:
            drain()
            completed = owner.poll()
            if completed is not None:
                result = completed
                if stopping:
                    result.update(exit_code=124, outcome="timeout")
                break
            if time.monotonic() >= work_deadline and not stopping:
                stopping = True
                owner.stop()
            time.sleep(min(_POLL_INTERVAL, max(0, stop_deadline - time.monotonic())))
        else:
            result.update(exit_code=124, outcome="timeout", tree_stopped=False,
                          error="test tree stop could not be established before deadline")
    except BaseException as exc:
        if isinstance(exc, Exception):
            result.update(exit_code=127, outcome="launch-error",
                          error=f"{type(exc).__name__}: {exc}")
        else:
            interruption = exc
            result.update(exit_code=130, outcome="interrupted", error=type(exc).__name__)
    finally:
        if owner is not None:
            closed = False
            try:
                try:
                    owner.stop()
                    while owner.process is not None and time.monotonic() < stop_deadline:
                        drain()
                        completed = owner.poll()
                        if completed is not None:
                            result["tree_stopped"] = completed["tree_stopped"]
                            break
                        time.sleep(min(_POLL_INTERVAL, max(0, stop_deadline - time.monotonic())))
                    drain(final=True)
                finally:
                    # Even a decode/read/signal failure must close the owning
                    # boundary and reap its immediate process where possible.
                    closed = owner.close(deadline)
                if isinstance(owner, _WindowsOwner):
                    result["tree_stopped"] = closed
                elif owner.process is None:
                    result["tree_stopped"] = True
                elif not closed:
                    result["tree_stopped"] = False
            except BaseException as exc:
                result["tree_stopped"] = False
                result["error"] = f"runner cleanup failed: {type(exc).__name__}: {exc}"
                if not isinstance(exc, Exception) and interruption is None:
                    interruption = exc
        if root is not None and result["tree_stopped"]:
            try:
                if pytest_probe and result['outcome'] in ('completed-pass', 'completed-fail') and not result['error']:
                    _pytest_result(environment['AUTOCURE_PYTEST_RESULT'], result)
                _remove_root(root, deadline)
            except BaseException as exc:
                result["error"] = f"private-directory cleanup failed: {type(exc).__name__}: {exc}; {root}"
                if not isinstance(exc, Exception) and interruption is None:
                    interruption = exc
        elif root is not None:
            retained = f"private test directory retained: {root}"
            result["error"] = f"{result['error']}; {retained}" if result["error"] else retained
    evidence = TestRun(result["exit_code"], output.decode("utf-8", "replace"),
                       time.monotonic() - started, result["outcome"],
                       result["tree_stopped"], result["error"], result.get('passed', ()),
                       result.get('failures', ()), result.get('tests', ()))
    if interruption is not None:
        evidence.outcome = "interrupted"
        evidence.exit_code = 130
        interruption.tree_stopped = evidence.tree_stopped
        interruption.test_run = evidence
        raise interruption
    return evidence


if __name__ == "__main__":
    if len(sys.argv) != 6 or sys.argv[1] != _HELPER_MODE or sys.platform != "linux":
        raise SystemExit("internal test supervisor invocation only")
    raise SystemExit(_linux_supervisor(int(sys.argv[2]), float(sys.argv[3]),
                                      float(sys.argv[4]), json.loads(sys.argv[5])))
