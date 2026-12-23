"""Offline recovery checks: emulate only the supervisor and abrupt process death."""

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace

import pytest

from healing.test_runner import TestRun
from healing.transaction import PatchTransaction, TransactionError
from integration import recovery
from integration.support import Context


class _ProcessLost(BaseException):
    pass


def _file(path):
    info = path.stat()
    return info.st_ino, stat.S_IMODE(info.st_mode), path.read_bytes()


def _observations(scene):
    return {path: _file(path) for path in (scene.target, *scene.pending.iterdir())}


def _record(scene):
    return json.loads((scene.ctx.artifacts / 'recovery.json').read_bytes())


def _failed(scene, stage):
    record = _record(scene)
    assert record['status'] == 'failed' and record['stage'] == record['stages'][-1] == stage
    assert 'complete' not in record['stages']
    assert {p.name for p in scene.ctx.artifacts.iterdir()} == {'recovery.json'}
    assert 'private-marker' not in json.dumps(record)
    return record['facts']


@pytest.fixture
def scene(tmp_path, monkeypatch):
    ctx = Context(tmp_path / 'scratch', tmp_path / 'artifacts', 'recovery')
    ctx.root.mkdir(mode=0o700)
    ctx.artifacts.mkdir()
    state = SimpleNamespace(ctx=ctx, target=ctx.root / 'workspace' / 'catalog.py',
                            temp=ctx.root / 'recovery-temp', before=lambda: None, after=lambda: None,
                            result=TestRun(73, 'private-marker', 0.125, 'completed-fail', True))

    def check_temp():
        assert tempfile.tempdir == str(state.temp)
        assert all(os.environ[key] == str(state.temp) for key in ('TEMP', 'TMP', 'TMPDIR'))

    def abrupt_exit(code):
        check_temp()
        assert code == 73
        raise _ProcessLost

    normal_exit = PatchTransaction.__exit__

    def lose_lease(tx, kind, *args):
        if kind is _ProcessLost:
            # The OS releases the lease, but a process lost inside the context
            # cannot run the transaction's automatic rollback or disposal.
            tx.lease.__exit__()
            return False
        return normal_exit(tx, kind, *args)

    def supervised(command, cwd, timeout):
        assert command == [sys.executable, '-I', '-B', str(Path(recovery.__file__).resolve()), '--crash-fixture']
        assert cwd == str(ctx.root) and timeout == 15
        check_temp()
        state.original = _file(state.target)
        state.before()
        with monkeypatch.context() as child:
            child.chdir(ctx.root)
            # The nested supervisor supplies its own unrelated temp settings.
            for key in ('TEMP', 'TMP', 'TMPDIR'):
                child.setenv(key, str(tmp_path))
            child.setattr(tempfile, 'tempdir', str(tmp_path))
            child.setattr(os, '_exit', abrupt_exit)
            child.setattr(PatchTransaction, '__exit__', lose_lease)
            with pytest.raises(_ProcessLost):
                recovery._crash_fixture()
        check_temp()
        state.pending, = state.temp.iterdir()
        state.manifest = state.pending / 'transaction.json'
        state.snapshot = state.pending / 'source.snapshot'
        state.after()
        state.observed = _observations(state)
        return state.result

    monkeypatch.setattr(recovery.test_runner, 'run_tests', supervised)
    return state


def test_restore_is_synced_atomic_then_new_transaction_rolls_back(scene, monkeypatch):
    keys = ('TMP', 'TEMP', 'TMPDIR')
    before = tempfile.tempdir, [os.getenv(key) for key in keys]
    sync, replace = os.fsync, os.replace
    synced = set()
    writes = []

    def flush(fd):
        sync(fd)
        info = os.fstat(fd)
        synced.add((info.st_ino, info.st_size))

    def observe(source, destination):
        if Path(destination) == scene.target:
            source = Path(source)
            assert source.parent == scene.target.parent
            inode, mode, data = _file(source)
            assert mode == scene.original[1] and (inode, len(data)) in synced
            writes.append((_record(scene)['stage'], data))
        replace(source, destination)

    monkeypatch.setattr(os, 'fsync', flush)
    monkeypatch.setattr(os, 'replace', observe)
    assert recovery.run(scene.ctx) is None
    assert before == (tempfile.tempdir, [os.getenv(key) for key in keys])
    original, candidate = scene.original[2], recovery.CANDIDATE
    assert not original.isascii() and original.count(b'\r\n') == original.count(b'\n') > 0
    assert writes == [('crash', candidate), ('restore', original), ('rollback', candidate), ('rollback', original)]
    assert _file(scene.target)[1:] == scene.original[1:]
    archive, = scene.temp.iterdir()
    assert archive != scene.pending and not scene.pending.exists()
    assert _file(archive / 'source.snapshot') == scene.observed[scene.snapshot]
    assert _file(archive / 'transaction.json') == scene.observed[scene.manifest]
    assert (archive / 'source.snapshot').read_bytes() == original
    digest = sha256(original).hexdigest()
    record = _record(scene)
    assert record['status'] == 'passed' and record['limits'] == {'child_seconds': 15}
    assert record['stages'] == ['prepare', 'crash', 'inspect', 'restore', 'rollback', 'complete']
    assert record['facts'] == dict(child_exit=73, tree_stopped=True, lease_blocked=True,
                                   original_sha256=digest, candidate_sha256=sha256(candidate).hexdigest(),
                                   restored_sha256=digest, mode_restored=True, rollback_verified=True)


@pytest.mark.parametrize('changes', [dict(tree_stopped=False), dict(error='private-marker'), dict(error=''),
                                     dict(exit_code=1), dict(outcome='timeout'), dict(outcome='completed-pass'),
                                     dict(duration_seconds=15.000001), dict(duration_seconds=float('nan'))])
def test_imperfect_supervision_records_crash_and_never_takes_lease(scene, monkeypatch, changes):
    vars(scene.result).update(changes)
    monkeypatch.setattr(recovery, 'WorkspaceLease', lambda *_: pytest.fail('Attempted lease before cleanup'))
    with pytest.raises(RuntimeError, match='supervised crash'):
        recovery.run(scene.ctx)
    facts = _failed(scene, 'crash')
    assert facts == dict(child_exit=scene.result.exit_code, tree_stopped=scene.result.tree_stopped,
                         original_sha256=sha256(scene.original[2]).hexdigest())
    assert _observations(scene) == scene.observed
    assert scene.target.read_bytes() == recovery.CANDIDATE
    assert scene.snapshot.read_bytes() == scene.original[2]


def test_interruption_preserves_supervisor_observations_and_propagates(scene, monkeypatch):
    def interrupt(*args, **kwargs):
        error = KeyboardInterrupt()
        error.test_run = TestRun(130, 'private-marker', 1.0, 'interrupted', False)
        raise error

    monkeypatch.setattr(recovery.test_runner, 'run_tests', interrupt)
    with pytest.raises(KeyboardInterrupt):
        recovery.run(scene.ctx)
    facts = _failed(scene, 'crash')
    assert facts['child_exit'] == 130 and facts['tree_stopped'] is False
    assert scene.target.read_bytes() == recovery.ORIGINAL


@pytest.mark.parametrize('busy', [False, True])
def test_only_the_actual_pending_transaction_can_block_the_lease(scene, monkeypatch, busy):
    @contextmanager
    def other_lease(_):
        if busy:
            raise TransactionError('Workspace is already owned by another transaction')
        yield

    monkeypatch.setattr(recovery, 'WorkspaceLease', other_lease)
    with pytest.raises(RuntimeError, match='Lease'):
        recovery.run(scene.ctx)
    facts = _failed(scene, 'inspect')
    assert facts['lease_blocked'] is False and facts['child_exit'] == 73 and facts['tree_stopped'] is True
    assert _observations(scene) == scene.observed


def _substitute(path):
    other = path.with_suffix('.other')
    other.write_bytes(path.read_bytes())
    other.chmod(stat.S_IMODE(path.stat().st_mode))
    other.replace(path)


def test_child_rejects_byte_identical_replacement_of_prepared_source(scene):
    scene.before = lambda: _substitute(scene.target)
    with pytest.raises(RuntimeError, match='Fixture identity'):
        recovery.run(scene.ctx)
    assert scene.target.read_bytes() == scene.original[2] and not list(scene.temp.iterdir())
    assert 'child_exit' not in _failed(scene, 'crash')


@pytest.mark.parametrize('change', ['target', 'snapshot', 'original-restored', 'mode', 'extra', 'missing',
                                    'same-bytes', 'same-evidence', 'archive-collision', 'target-path', 'manifest-mode',
                                    'floating-mode', 'original_sha256', 'candidate_sha256', 'unknown-field',
                                    'duplicate-key'])
def test_ambiguous_recovery_evidence_refuses_any_replacement(scene, change):
    def tamper():
        if change in ('target', 'snapshot'):
            getattr(scene, change).write_bytes(b'# edited after crash\r\n')
        elif change == 'original-restored':
            scene.target.write_bytes(scene.original[2])
        elif change == 'mode':
            scene.target.chmod(0o400)
        elif change == 'extra':
            (scene.pending / 'other').touch()
        elif change == 'missing':
            scene.snapshot.unlink()
        elif change == 'same-bytes':
            _substitute(scene.target)
        elif change == 'same-evidence':
            other = scene.temp / 'replacement'
            other.mkdir(mode=0o700)
            for path in scene.pending.iterdir():
                path.rename(other / path.name)
            scene.pending.rmdir()
            other.rename(scene.pending)
        elif change == 'archive-collision':
            (scene.temp / 'archived-transaction').mkdir()
        elif change == 'duplicate-key':
            scene.manifest.write_bytes(b'{"mode":0,' + scene.manifest.read_bytes()[1:])
        else:
            record = json.loads(scene.manifest.read_bytes())
            if change == 'target-path':
                record['target'] = str(scene.target.parent / '..' / 'workspace' / scene.target.name)
            elif change == 'manifest-mode':
                record['mode'] ^= 0o200
            elif change == 'floating-mode':
                record['mode'] = float(record['mode'])
            else:
                record[change] = '0' * 64
            scene.manifest.write_text(json.dumps(record), encoding='utf-8')

    scene.after = tamper
    with pytest.raises((RuntimeError, ValueError, FileNotFoundError)):
        recovery.run(scene.ctx)
    facts = _failed(scene, 'inspect')
    assert facts['lease_blocked'] is True and 'restored_sha256' not in facts
    assert _observations(scene) == scene.observed


@pytest.mark.parametrize('name', ['target', 'snapshot', 'manifest'])
def test_hardlinked_files_never_replaced(scene, name, tmp_path):
    scene.after = lambda: os.link(getattr(scene, name), tmp_path / 'alias')
    with pytest.raises(TransactionError, match='single link'):
        recovery.run(scene.ctx)
    assert _observations(scene) == scene.observed
    _failed(scene, 'inspect')


@pytest.mark.parametrize('name', ['workspace', 'temp', 'pending'])
def test_reject_directory_symlinks_or_junctions(scene, name, tmp_path):
    def link():
        path = scene.target.parent if name == 'workspace' else getattr(scene, name)
        moved = path.rename(tmp_path / 'moved')
        if os.name == 'nt':
            import _winapi
            _winapi.CreateJunction(str(moved), str(path))
        else:
            path.symlink_to(moved, target_is_directory=True)

    scene.after = link
    with pytest.raises(RuntimeError, match='link or reparse point'):
        recovery.run(scene.ctx)
    assert _observations(scene) == scene.observed
    _failed(scene, 'inspect')


@pytest.mark.parametrize('name', ['target', 'snapshot', 'manifest'])
def test_last_checkpoint_rejects_identity_changes_during_staging(scene, monkeypatch, name):
    sync = os.fsync

    def swap_after_sync(fd):
        sync(fd)
        _substitute(getattr(scene, name))
        scene.swapped = _observations(scene)

    scene.after = lambda: monkeypatch.setattr(os, 'fsync', swap_after_sync)
    with pytest.raises(RuntimeError, match='identity changed|changed during staging'):
        recovery.run(scene.ctx)
    assert 'restored_sha256' not in _failed(scene, 'restore')
    assert _observations(scene) == scene.swapped
    assert list(scene.target.parent.iterdir()) == [scene.target]


def test_staging_failure_leaves_candidate_and_pending_evidence(scene, monkeypatch):
    def fail_sync(_):
        raise OSError('private-marker')

    scene.after = lambda: monkeypatch.setattr(os, 'fsync', fail_sync)
    with pytest.raises(OSError, match='private-marker'):
        recovery.run(scene.ctx)
    assert 'restored_sha256' not in _failed(scene, 'restore')
    assert _observations(scene) == scene.observed
    assert list(scene.target.parent.iterdir()) == [scene.target]


def test_invalid_replacement_keeps_pending_evidence(scene, monkeypatch):
    replace = os.replace

    def corrupt(source, destination):
        replace(source, destination)
        if Path(destination) == scene.target:
            scene.target.write_bytes(b'# conflict\n')

    scene.after = lambda: monkeypatch.setattr(os, 'replace', corrupt)
    with pytest.raises(RuntimeError, match='verify atomic restoration'):
        recovery.run(scene.ctx)
    facts = _failed(scene, 'restore')
    assert facts['restored_sha256'] == sha256(scene.target.read_bytes()).hexdigest() != facts['original_sha256']
    assert _file(scene.manifest) == scene.observed[scene.manifest]
    assert _file(scene.snapshot) == scene.observed[scene.snapshot]


def test_retained_candidate_is_not_a_successful_rollback(scene, monkeypatch):
    scene.after = lambda: monkeypatch.setattr(PatchTransaction, 'restore', PatchTransaction.retain)
    with pytest.raises(RuntimeError, match='Fresh rollback failed'):
        recovery.run(scene.ctx)
    facts = _failed(scene, 'rollback')
    assert facts['rollback_verified'] is False and facts['restored_sha256'] == facts['original_sha256']
    assert scene.target.read_bytes() == recovery.CANDIDATE
