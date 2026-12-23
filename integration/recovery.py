"""Crash one synthetic transaction and rehearse an offline, operator-verified restore."""

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if __name__ == '__main__':
    if not (sys.flags.isolated and sys.flags.dont_write_bytecode and sys.argv[1:] == ['--crash-fixture']):
        raise SystemExit(2)
    sys.path[:0] = [str(ROOT), str(ROOT / 'src')]

from healing import test_runner
from healing.transaction import (
    PatchTransaction, SourceSnapshot, TransactionError, WorkspaceLease, _recovery_directory,
)
from integration.drill import Drill, LIMITS


ORIGINAL = 'def price(catalog):\r\n    return catalog["café"]\r\n'.encode('utf-8')
CANDIDATE = 'def price(catalog):\r\n    return catalog.get("café")\r\n'.encode('utf-8')


def _require(condition, message):
    if not condition:
        raise RuntimeError(message)


def _plain(path):
    info = path.lstat()
    _require(not stat.S_ISLNK(info.st_mode) and not (
        getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ), 'Unexpected link or reparse point')
    return info


def _directory(path):
    info = _plain(path)
    _require(stat.S_ISDIR(info.st_mode), 'Expected a directory')
    if os.name != 'nt':
        _require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700,
                 'Expected a private directory')
    return info.st_dev, info.st_ino


def _capture(path):
    _plain(path)
    # Includes single-link, regular-file and stable read checks.
    return SourceSnapshot.capture(str(path))


def _names(directory):
    return {path.name for path in directory.iterdir()}


class _Fixture:
    def __init__(self, root):
        _directory(root)
        _require(root.resolve(strict=True) == root and not root.is_relative_to(ROOT), 'Invalid worker root')
        self.root = root
        self.workspace = root / 'workspace'
        self.temp = root / 'recovery-temp'
        self.target = self.workspace / 'catalog.py'
        self.archive = self.temp / 'archived-transaction'

    @property
    def pending(self):
        path = _recovery_directory(self.workspace)
        _require(path.parent == self.temp, 'Unexpected recovery location')
        return path

    def prepare(self):
        _require(not _names(self.root), 'Expected empty worker scratch')
        for directory in (self.workspace, self.temp):
            directory.mkdir(mode=0o700)
            if os.name == 'nt':
                test_runner._restrict_windows_root(str(directory))
        with self.target.open('xb') as stream:
            stream.write(ORIGINAL)
        self.target.chmod(0o640)
        original = _capture(self.target)
        _require(original.data == ORIGINAL, 'Original fixture did not persist')
        self.witness('prepared', original, create=True)
        return original

    def witness(self, name, *files, directory=None, create=False):
        # Private handoff between worker and child. Detect even a byte-identical
        # file substitution across process boundaries, without accepting paths.
        directories = [_directory(path) for path in (self.root, self.workspace, self.temp)]
        if directory is not None:
            directories.append(_directory(directory))
        _require(len(set(directories)) == len(directories), 'Unexpected directory alias')
        identities = [(file.identity, file.mode, file.digest) for file in files]
        data = json.dumps([directories, identities]).encode('ascii')
        path = self.root / name
        if create:
            with path.open('xb') as stream:
                stream.write(data)
        else:
            _require(_capture(path).data == data, 'Fixture identity changed')

    @contextmanager
    def private_temp(self):
        _directory(self.workspace)
        _directory(self.temp)
        previous = {key: os.environ.get(key) for key in ('TEMP', 'TMP', 'TMPDIR')}
        cached = tempfile.tempdir
        try:
            os.environ.update(dict.fromkeys(previous, str(self.temp)))
            tempfile.tempdir = str(self.temp)
            yield
        finally:
            tempfile.tempdir = cached
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def transaction(self, original):
        _require(original.data == ORIGINAL and original.path == str(self.target), 'Unknown original')
        return PatchTransaction(str(self.workspace), str(self.target), original, CANDIDATE)

    def apply(self, transaction):
        transaction.apply()  # Compiles before replacing, then binds the new file identity.
        candidate = _capture(self.target)
        _require(candidate == transaction.expected and candidate.data == CANDIDATE
                 and candidate.mode == transaction.original.mode, 'Unexpected applied candidate')
        return candidate

    def evidence(self, directory, original, candidate, *, create=False):
        _directory(directory)
        _require(_names(directory) == {'transaction.json', 'source.snapshot'}, 'Unexpected recovery files')
        manifest = _capture(directory / 'transaction.json')
        snapshot = _capture(directory / 'source.snapshot')
        expected = dict(target=str(self.target), mode=original.mode, original_sha256=sha256(ORIGINAL).hexdigest(),
                        candidate_sha256=sha256(CANDIDATE).hexdigest())
        # Both processes use the same transaction writer. Compare its exact
        # encoding, including key count and integer mode, on the captured inode.
        _require(manifest.data == json.dumps(expected).encode('ascii'), 'Unexpected transaction manifest')
        _require(snapshot.data == original.data == ORIGINAL and snapshot.digest == original.digest,
                 'Recovery snapshot does not match the original')
        _require(candidate.data == CANDIDATE and candidate.mode == original.mode, 'Unexpected candidate')
        self.witness('applied', candidate, manifest, snapshot, directory=directory, create=create)
        return snapshot

    def confirm(self, directory, original, candidate, *, staged=None):
        self.witness('prepared', original)
        workspace = {self.target.name}
        if staged is not None:
            workspace.add(staged.name)
        _require(_names(self.root) == {'workspace', 'recovery-temp', 'prepared', 'applied'}
                 and _names(self.temp) == {directory.name} and _names(self.workspace) == workspace,
                 'Unexpected files after crash')
        return self.evidence(directory, original, candidate)


def _crash_fixture():
    fixture = _Fixture(Path.cwd())
    with fixture.private_temp():
        _require(_names(fixture.root) == {'workspace', 'recovery-temp', 'prepared'} and
                 _names(fixture.workspace) == {fixture.target.name}, 'Unknown crash fixture')
        original = _capture(fixture.target)
        fixture.witness('prepared', original)
        with fixture.transaction(original) as transaction:
            candidate = fixture.apply(transaction)
            fixture.evidence(fixture.pending, original, candidate, create=True)
            os._exit(73)


def _crash(fixture, drill):
    command = [sys.executable, '-I', '-B', str(Path(__file__).resolve()), '--crash-fixture']
    limit = LIMITS['recovery']['child_seconds']
    drill.record('crash')
    try:
        result = test_runner.run_tests(command, str(fixture.root), timeout=limit)
    except KeyboardInterrupt as interrupted:
        result = getattr(interrupted, 'test_run', None)
        if result is not None:
            drill.record('crash', child_exit=result.exit_code, tree_stopped=result.tree_stopped)
        raise
    drill.record('crash', child_exit=result.exit_code, tree_stopped=result.tree_stopped)
    _require(result.outcome == 'completed-fail' and result.exit_code == 73 and result.tree_stopped is True
             and result.error is None and type(result.duration_seconds) in (int, float)
             and 0 <= result.duration_seconds <= limit,
             'Expected a supervised crash with confirmed cleanup')


def _inspect(fixture, original, drill):
    drill.record('inspect')
    fixture.witness('prepared', original)
    pending = fixture.pending
    try:
        with WorkspaceLease(str(fixture.workspace)):
            blocked = False
    except TransactionError as error:
        blocked = error.args == (f'Unresolved transaction. Inspect recovery files at {pending}',)
    drill.record('inspect', lease_blocked=blocked)
    _require(blocked, 'Lease was not blocked by the pending transaction')
    candidate = _capture(fixture.target)
    drill.record('inspect', candidate_sha256=candidate.digest)
    snapshot = fixture.confirm(pending, original, candidate)
    return candidate, snapshot


def _restore(fixture, original, candidate, snapshot, drill):
    drill.record('restore')
    pending = fixture.pending
    fixture.witness('prepared', original)
    with tempfile.NamedTemporaryFile(dir=fixture.workspace, delete_on_close=False) as stream:
        staged = Path(stream.name)
        stream.write(snapshot.data)
        stream.flush()
        os.fsync(stream.fileno())
        staged_info = os.fstat(stream.fileno())
        stream.close()  # Windows needs the handle closed for replacement.
        current = _plain(staged)
        _require(current.st_nlink == 1 and os.path.samestat(current, staged_info),
                 'Staged file identity changed')
        staged.chmod(original.mode)
        fixture.confirm(pending, original, candidate, staged=staged)
        replacement = _capture(staged)
        _require(replacement.identity[:2] == (staged_info.st_dev, staged_info.st_ino)
                 and replacement.data == ORIGINAL and replacement.mode == original.mode, 'Invalid staged original')
        _require(_capture(fixture.target) == candidate, 'Candidate changed during staging')
        os.replace(staged, fixture.target)
    restored = _capture(fixture.target)
    drill.record('restore', restored_sha256=restored.digest, mode_restored=restored.mode == original.mode)
    _require(restored.identity[:2] == replacement.identity[:2] and restored.data == original.data
             and restored.mode == original.mode, 'Could not verify atomic restoration')
    fixture.confirm(pending, original, candidate)
    _require(_capture(fixture.target) == restored, 'Restored source changed before archival')
    pending.rename(fixture.archive)
    fixture.confirm(fixture.archive, original, candidate)
    return restored


def run(ctx) -> None:
    with Drill(ctx) as drill:
        fixture = _Fixture(ctx.root)
        original = fixture.prepare()
        drill.record('prepare', original_sha256=original.digest)
        with fixture.private_temp():
            _crash(fixture, drill)
            candidate, snapshot = _inspect(fixture, original, drill)
            restored = _restore(fixture, original, candidate, snapshot, drill)

            drill.record('rollback')
            # A fresh transaction must acquire the lease and roll back on ordinary exit.
            with fixture.transaction(restored) as transaction:
                fixture.apply(transaction)
            fixture.confirm(fixture.archive, original, candidate)
            final = _capture(fixture.target)
            verified = (transaction.final_state == 'original-restored' and not transaction.errors
                        and transaction.recovery_state == 'disposed' and transaction.restore_attempted
                        and final == transaction.expected and final.data == ORIGINAL and final.mode == original.mode)
            drill.record('rollback', rollback_verified=verified)
            _require(verified, 'Fresh rollback failed')
            ctx.note('Confirmed exit 73, blocked lease, byte and mode restoration, and fresh rollback')
        drill.record('complete')


if __name__ == '__main__':
    _crash_fixture()
