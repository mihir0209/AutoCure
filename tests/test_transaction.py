"""Bounded S2 witnesses. Fixtures never require network or third-party plugins."""
import codecs
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))
from healing.ast_patcher import ASTPatcher
from healing.transaction import PatchTransaction, SourceSnapshot, TransactionError, _recovery_directory
from healing.verifier import RegressionVerifier
from healing.test_runner import TestRun, run_tests


ORIGINAL = b'def lookup(d, k):\n    return d[k]\n'


def _windows_dacl(path):
    """Read the DACL directly so the check does not depend on PowerShell modules."""
    import ctypes
    from ctypes import wintypes
    advapi = ctypes.WinDLL('advapi32', use_last_error=True)
    get_security = advapi.GetFileSecurityW
    get_security.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p,
                             wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    get_security.restype = wintypes.BOOL
    required = wintypes.DWORD()
    if not get_security(str(path), 4, None, 0, ctypes.byref(required)):
        if ctypes.get_last_error() != 122:
            raise ctypes.WinError(ctypes.get_last_error())
    buffer = ctypes.create_string_buffer(required.value)
    if not get_security(str(path), 4, buffer, required.value, ctypes.byref(required)):
        raise ctypes.WinError(ctypes.get_last_error())
    get_control = advapi.GetSecurityDescriptorControl
    get_control.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.WORD), ctypes.POINTER(wintypes.DWORD)]
    get_control.restype = wintypes.BOOL
    control = wintypes.WORD()
    revision = wintypes.DWORD()
    assert get_control(buffer, ctypes.byref(control), ctypes.byref(revision))
    get_dacl = advapi.GetSecurityDescriptorDacl
    get_dacl.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL),
                         ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL)]
    get_dacl.restype = wintypes.BOOL
    present = wintypes.BOOL()
    defaulted = wintypes.BOOL()
    dacl = ctypes.c_void_p()
    assert get_dacl(buffer, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted))
    if not present.value or not dacl.value:
        return control.value, []

    class AclSizeInformation(ctypes.Structure):
        _fields_ = [('AceCount', wintypes.DWORD), ('AclBytesInUse', wintypes.DWORD),
                    ('AclBytesFree', wintypes.DWORD)]
    info = AclSizeInformation()
    get_info = advapi.GetAclInformation
    get_info.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.c_int]
    get_info.restype = wintypes.BOOL
    assert get_info(dacl, ctypes.byref(info), ctypes.sizeof(info), 2)
    get_ace = advapi.GetAce
    get_ace.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    get_ace.restype = wintypes.BOOL
    aces = []
    for index in range(info.AceCount):
        ace = ctypes.c_void_p()
        assert get_ace(dacl, index, ctypes.byref(ace))
        header = ctypes.string_at(ace, 8)
        size = int.from_bytes(header[2:4], 'little')
        aces.append((header[0], header[1], int.from_bytes(header[4:8], 'little'),
                     ctypes.string_at(ace, size)[8:]))
    return control.value, aces


@pytest.fixture(autouse=True)
def clean_fault_evidence(tmp_path):
    directory = _recovery_directory(tmp_path / 'repo')
    assert not os.path.lexists(directory)
    yield
    if directory.is_dir():
        for name in ('source.snapshot', 'transaction.json'):
            (directory / name).unlink(missing_ok=True)
        directory.rmdir()


def fixture(tmp_path, data=ORIGINAL):
    repo = tmp_path / 'repo'
    repo.mkdir()
    source = repo / 'app.py'
    source.write_bytes(data)
    source.chmod(0o640)
    patcher = ASTPatcher(str(repo))
    patch = patcher.generate_patch('app.py', 2, 'KeyError')
    assert patch is not None
    return repo, source, patcher, patch


def quick_verifier(patcher, script='pass', timeout=10):
    # Allow for cold interpreter startup on busy hosts. Deadline tests pass their own limit.
    return RegressionVerifier(patcher, [sys.executable, '-B', '-c', script], timeout)


@pytest.mark.parametrize('data', [ORIGINAL, ORIGINAL.replace(b'\n', b'\r\n'),
    b'def lookup(d, k):\r\n    return d[k]\n', codecs.BOM_UTF8 + ORIGINAL,
    b'def lookup(d, k):\n    return d[k]'])
@pytest.mark.parametrize('retain', [False, True])
def test_source_bytes_bom_endings_and_permissions(tmp_path, data, retain):
    repo, source, patcher, patch = fixture(tmp_path, data)
    result = quick_verifier(patcher).verify_and_heal(patch, retain_on_success=retain)
    assert result.success and result.tests_passed
    assert result.metadata['recovery_state'] == 'disposed'
    assert source.read_bytes() == (patch.snapshot.encode(patch.patched_code) if retain else data)
    assert stat.S_IMODE(source.stat().st_mode) == patch.snapshot.mode
    assert result.rolled_back is (not retain)


@pytest.mark.parametrize('data,line', [
    ('def lookup(d, k):\r\n    é = "keep"; return d[k] # untouched\r\n'.encode(), 2),
    (b'def lookup(d, k):\r\n    return d[\r\n        k\r\n    ] # untouched\n', 2),
])
def test_generator_preserves_surrounding_utf8_spans(tmp_path, data, line):
    repo, source, patcher, patch = fixture(tmp_path, data)
    assert patch.snapshot.encode(patch.patched_code) == data.replace(
        b'd[k]' if b'd[k]' in data else b'd[\r\n        k\r\n    ]', b'd.get(k, None)')
    result = quick_verifier(patcher).verify_and_heal(patch)
    assert result.success and source.read_bytes() == data


def test_empty_and_unsupported_source_unchanged(tmp_path):
    source = tmp_path / 'empty.py'
    source.write_bytes(b'')
    assert SourceSnapshot.capture(str(source)).data == b''
    assert ASTPatcher(str(tmp_path)).generate_patch('empty.py', 1, 'KeyError') is None
    data = b'# coding: latin-1\ndef f(d): return d["\xe9"]\n'
    source.write_bytes(data)
    assert ASTPatcher(str(tmp_path)).generate_patch('empty.py', 2, 'KeyError') is None
    assert source.read_bytes() == data


@pytest.mark.parametrize('backup_kind', ['file', 'symlink'])
def test_direct_api_scoped_recovery_and_preexisting_backup(tmp_path, backup_kind):
    repo, source, patcher, patch = fixture(tmp_path)
    unrelated = tmp_path / 'unrelated'
    unrelated.write_bytes(b'not recovery')
    backup = source.with_name('app.py.autocure_bak')
    if backup_kind == 'file': backup.write_bytes(b'untouched backup')
    else:
        try:
            backup.symlink_to(unrelated)
        except OSError as exc:
            if getattr(exc, 'winerror', None) != 1314:
                raise
            pytest.skip('Creating fixture symlinks requires Windows developer mode or privilege')
    expected = backup.read_bytes()
    with patcher.transaction(patch) as transaction:
        recovery = Path(transaction.recovery_path)
        assert repo not in recovery.parents
        if os.name == 'nt':
            # Check the actual protected DACL: only OWNER RIGHTS (S-1-3-4) gets
            # inherited object/container full control, with no inherited ACEs.
            control, aces = _windows_dacl(recovery.parent)
            assert control & 0x1000, control
            assert aces == [(0, 3, 0x1f01ff, bytes.fromhex('010100000000000304000000'))], aces
        else:
            assert stat.S_IMODE(recovery.parent.stat().st_mode) == 0o700
            assert stat.S_IMODE(recovery.stat().st_mode) == 0o600
        assert patcher.apply_patch(patch, transaction=transaction)
        assert source.read_bytes() == transaction.candidate
        assert patcher.rollback_patch(patch, transaction=transaction)
        assert not recovery.exists()
    assert source.read_bytes() == ORIGINAL
    assert backup.read_bytes() == expected and unrelated.read_bytes() == b'not recovery'
    if backup_kind == 'symlink': assert backup.is_symlink()


def test_direct_api_retains_only_with_explicit_finalize(tmp_path):
    repo, source, patcher, patch = fixture(tmp_path)
    with patcher.transaction(patch) as transaction:
        patcher.apply_patch(patch, transaction=transaction)
        recovery = Path(transaction.recovery_path)
        transaction.retain()
    assert source.read_bytes() == transaction.candidate and not recovery.exists()
    with pytest.raises(TransactionError): transaction.restore()


@pytest.mark.parametrize('change', ['bytes', 'identity', 'permissions'])
def test_stale_generation_is_rejected_before_mutation(tmp_path, change):
    repo, source, patcher, patch = fixture(tmp_path)
    if change == 'bytes': source.write_bytes(b'# editor\n' + ORIGINAL)
    elif change == 'identity':
        other = repo / 'other'; other.write_bytes(ORIGINAL); other.chmod(0o640); other.replace(source)
    else: source.chmod(stat.S_IREAD if os.name == 'nt' else 0o600)
    current, mode = source.read_bytes(), source.stat().st_mode
    result = quick_verifier(patcher).verify_and_heal(patch)
    assert not result.success and not result.rolled_back
    assert result.metadata['test_outcome'] == 'not-run'
    assert result.metadata['final_state'] == 'conflict'
    assert source.read_bytes() == current and source.stat().st_mode == mode


@pytest.mark.parametrize('stage', ['apply', 'restore', 'retain'])
def test_edits_at_checkpoints_preserved(tmp_path, stage):
    repo, source, patcher, patch = fixture(tmp_path)
    transaction = patcher.transaction(patch)
    with pytest.raises(TransactionError):
        with transaction:
            if stage != 'apply': patcher.apply_patch(patch, transaction=transaction)
            edited = b'# independent editor\n' + source.read_bytes()
            source.write_bytes(edited)
            if stage == 'apply': patcher.apply_patch(patch, transaction=transaction)
            elif stage == 'restore': transaction.restore()
            else: transaction.retain()
    assert source.read_bytes() == edited
    assert transaction.final_state == 'conflict'
    assert transaction.metadata()['recovery_state'] == 'verified-available'
    assert Path(transaction.recovery_path).read_bytes() == ORIGINAL


def test_workspace_owned_across_test_and_finalize(tmp_path):
    repo, source, patcher, patch = fixture(tmp_path)
    with patcher.transaction(patch) as first:
        with pytest.raises(TransactionError):
            with patcher.transaction(patch): pass
        patcher.apply_patch(patch, transaction=first)
    assert source.read_bytes() == ORIGINAL


def test_workspace_lease_excludes_another_process_until_exit(tmp_path):
    repo, source, patcher, patch = fixture(tmp_path)
    script = '''
import sys
sys.path.insert(0, sys.argv[1])
from healing.transaction import TransactionError, WorkspaceLease
try:
    with WorkspaceLease('.'):
        pass
except TransactionError:
    sys.exit(9)
'''
    command = [sys.executable, '-B', '-c', script, str(Path(__file__).resolve().parents[1] / 'src')]
    with patcher.transaction(patch) as tx:
        tx.apply()
        assert subprocess.run(command, cwd=repo, timeout=10).returncode == 9
    assert subprocess.run(command, cwd=repo, timeout=10).returncode == 0
    assert source.read_bytes() == ORIGINAL


@pytest.mark.parametrize('fault', ['invalid', 'stage', 'partial', 'execution', 'interrupt', 'restore', 'cleanup', 'missing', 'corrupt'])
def test_transaction_faults_have_truthful_state(tmp_path, monkeypatch, fault):
    repo, source, patcher, patch = fixture(tmp_path)
    verifier = quick_verifier(patcher)
    replace = os.replace
    dispose = PatchTransaction._dispose
    captured = []
    original_enter = PatchTransaction.__enter__
    def enter(tx):
        result = original_enter(tx); captured.append(tx); return result
    monkeypatch.setattr(PatchTransaction, '__enter__', enter)
    if fault == 'invalid': patch.patched_code = 'def (\n'
    if fault in ('stage', 'partial', 'restore'):
        calls = [0]
        def replace_fault(src, dst):
            calls[0] += 1
            if fault == 'stage' or (fault == 'restore' and calls[0] == 2): raise OSError('injected replace failure')
            replace(src, dst)
            if fault == 'partial' and calls[0] == 1: raise OSError('after replacement')
        monkeypatch.setattr(os, 'replace', replace_fault)
    def execute(*args):
        if fault in ('missing', 'corrupt'):
            recovery = Path(captured[0].recovery_path)
            if fault == 'missing': recovery.unlink()
            else: recovery.write_bytes(b'corrupt')
        if fault == 'execution':
            error = RuntimeError('execution error'); error.tree_stopped = True; raise error
        if fault == 'interrupt':
            error = KeyboardInterrupt(); error.tree_stopped = True; raise error
        return TestRun(0, 'pass', 0, 'completed-pass', True)
    monkeypatch.setattr(verifier, '_execute', execute)
    if fault == 'cleanup':
        def fail_cleanup(tx): dispose(tx); raise OSError('post-disposal cleanup')
        monkeypatch.setattr(PatchTransaction, '_dispose', fail_cleanup)
    if fault == 'interrupt':
        with pytest.raises(KeyboardInterrupt) as interrupted: verifier.verify_and_heal(patch)
        assert interrupted.value.transaction_metadata['final_state'] == 'original-restored'
        assert source.read_bytes() == ORIGINAL
        return
    result = verifier.verify_and_heal(patch)
    assert not result.success
    if fault in ('missing', 'corrupt', 'restore'):
        assert not result.rolled_back
        assert source.read_bytes() == patch.snapshot.encode(patch.patched_code)
        assert result.metadata['recovery_state'] == ('unavailable' if fault in ('missing', 'corrupt') else 'verified-available')
        assert ('recovery_path' in result.metadata) is (fault == 'restore')
    else:
        assert source.read_bytes() == ORIGINAL
        assert result.metadata['final_state'] in ('original-restored', 'original-unchanged')
    if fault == 'cleanup':
        assert result.tests_passed and result.rolled_back and result.metadata['recovery_state'] == 'disposed'


def test_cleanup_failure_after_retention_does_not_restore(tmp_path, monkeypatch):
    repo, source, patcher, patch = fixture(tmp_path)
    original = PatchTransaction._dispose
    def dispose(tx): original(tx); raise OSError('after disposal')
    monkeypatch.setattr(PatchTransaction, '_dispose', dispose)
    result = quick_verifier(patcher).verify_and_heal(patch, retain_on_success=True)
    assert result.tests_passed and not result.success and not result.rolled_back
    assert result.metadata['final_state'] == 'candidate-retained'
    assert result.metadata['recovery_state'] == 'disposed'
    assert source.read_bytes() == patch.snapshot.encode(patch.patched_code)


@pytest.mark.parametrize('retain', [False, True])
def test_real_failed_candidate_restores_in_all_modes(tmp_path, retain):
    repo, source, patcher, patch = fixture(tmp_path)
    script = "from pathlib import Path; p=Path('app.py').read_bytes(); assert b'.get(' in p; Path('ran').write_bytes(p); raise SystemExit(9)"
    result = quick_verifier(patcher, script).verify_and_heal(patch, retain_on_success=retain)
    assert (repo / 'ran').read_bytes() == patch.snapshot.encode(patch.patched_code)
    assert not result.success and result.regression_detected and result.rolled_back
    assert result.exit_code == 9 and source.read_bytes() == ORIGINAL


@pytest.mark.parametrize('populated', [False, True])
def test_real_timeout_normalizes_output_and_restores(tmp_path, populated):
    repo, source, patcher, patch = fixture(tmp_path)
    script = "import os,time; " + ("os.write(1,b'out\\xff'); os.write(2,b'err\\xfe'); " if populated else '') + 'time.sleep(10)'
    result = quick_verifier(patcher, script, 1.5).verify_and_heal(patch, retain_on_success=True)
    assert result.exit_code == 124 and not result.tests_passed and not result.regression_detected
    assert result.rolled_back and not result.success and source.read_bytes() == ORIGINAL
    assert result.metadata['test_outcome'] == 'timeout'
    if populated: assert 'out\ufffd' in result.test_output and 'err\ufffd' in result.test_output
    else: assert result.test_output == ''


def test_launch_failure_restores(tmp_path):
    repo, source, patcher, patch = fixture(tmp_path)
    result = RegressionVerifier(patcher, [str(repo / 'missing-executable')], 2).verify_and_heal(patch)
    assert not result.success and not result.tests_passed and not result.regression_detected
    assert result.metadata['test_outcome'] == 'launch-error' and result.rolled_back
    assert source.read_bytes() == ORIGINAL


@pytest.mark.parametrize('timeout', [False, True])
def test_real_escaped_grandchild_inherited_pipe_stopped_before_restore(tmp_path, timeout, monkeypatch):
    repo, source, patcher, patch = fixture(tmp_path)
    grandchild = "import os,time; from pathlib import Path; Path('escaped-pid').write_text(str(os.getpid())); time.sleep(10); Path('escaped-write').write_text('alive')"
    group = 'creationflags=subprocess.CREATE_NEW_PROCESS_GROUP' if os.name == 'nt' else 'start_new_session=True'
    child = "import subprocess,sys,time; from pathlib import Path; subprocess.Popen([sys.executable,'-B','-c'," + repr(grandchild) + "], " + group + "); exec(\"while not Path('escaped-pid').exists(): time.sleep(.005)\")"
    parent = "import subprocess,sys,time; subprocess.run([sys.executable,'-B','-c'," + repr(child) + "]); " + ('time.sleep(10)' if timeout else 'pass')
    restore = PatchTransaction.restore

    def assert_stopped_then_restore(transaction):
        assert source.read_bytes() == patch.snapshot.encode(patch.patched_code)
        assert_process_stopped(int((repo / 'escaped-pid').read_text()))
        return restore(transaction)

    monkeypatch.setattr(PatchTransaction, 'restore', assert_stopped_then_restore)
    deadline = 4
    result = quick_verifier(patcher, parent, deadline).verify_and_heal(patch)
    assert not result.metadata['errors'], result.metadata
    assert result.metadata['tree_stopped'] and result.rolled_back
    assert result.metadata['test_outcome'] == ('timeout' if timeout else 'completed-pass')
    assert result.duration_seconds < deadline + .1
    assert source.read_bytes() == ORIGINAL
    assert not (repo / 'escaped-write').exists()


def assert_process_stopped(pid):
    if os.name == 'nt':
        # os.kill(pid, 0) terminates processes on Windows. Only request a wait handle.
        import _winapi
        try:
            handle = _winapi.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        except OSError as error:
            assert error.winerror == 87  # PID no longer exists
        else:
            try:
                assert _winapi.WaitForSingleObject(handle, 0) == 0
            finally:
                _winapi.CloseHandle(handle)
    else:
        with pytest.raises(ProcessLookupError): os.kill(pid, 0)


def test_runner_bounded_output_environment_and_fresh_bytecode(tmp_path, monkeypatch):
    monkeypatch.setenv('AUTOCURE_SECRET_WITNESS', 'do not inherit')
    script = "import os,sys; assert 'AUTOCURE_SECRET_WITNESS' not in os.environ; assert os.environ['PYTEST_DISABLE_PLUGIN_AUTOLOAD']=='1'; os.write(1,b'x'*1100000)"
    run = run_tests([sys.executable, '-B', '-c', script], str(tmp_path), 3)
    assert run.outcome == 'completed-pass' and run.tree_stopped and not run.error
    assert len(run.output) == 1024 * 1024


def test_unresolved_tree_preserves_evidence_without_stable_finalization(tmp_path, monkeypatch):
    repo, source, patcher, patch = fixture(tmp_path)
    verifier = quick_verifier(patcher)
    monkeypatch.setattr(verifier, '_execute', lambda *args: TestRun(124, '', 0, 'timeout', False, 'injected unresolved tree'))
    result = verifier.verify_and_heal(patch)
    assert not result.success and not result.rolled_back
    assert result.metadata['final_state'] == 'unknown'
    assert result.metadata['recovery_state'] == 'verified-available'
    assert Path(result.metadata['recovery_path']).read_bytes() == ORIGINAL
    # The injected tree never existed. Release its quarantine after asserting it.
    from healing.transaction import _quarantined_transactions
    tx = _quarantined_transactions.pop()
    tx.tree_stopped = True
    tx.__exit__(None, None, None)
    assert source.read_bytes() == ORIGINAL

@pytest.mark.skipif(sys.platform != 'linux', reason='Uses a cooperative Linux timer signal')
def test_runner_real_interruption_stops_tree(tmp_path):
    import signal
    def interrupt(*args): raise KeyboardInterrupt()
    previous = signal.signal(signal.SIGALRM, interrupt)
    try:
        signal.setitimer(signal.ITIMER_REAL, .3)
        with pytest.raises(KeyboardInterrupt) as error:
            run_tests([sys.executable, '-B', '-c', 'import time; time.sleep(10)'], str(tmp_path), 3)
        assert error.value.tree_stopped
        assert error.value.test_run.outcome == 'interrupted'
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


@pytest.mark.parametrize('checkpoint', ['apply', 'restore'])
def test_change_at_last_prewrite_checkpoint_is_not_overwritten(tmp_path, monkeypatch, checkpoint):
    repo, source, patcher, patch = fixture(tmp_path)
    original_matches = SourceSnapshot.matches
    edited = b'# edit at checkpoint\n' + ORIGINAL
    with pytest.raises(TransactionError):
        with patcher.transaction(patch) as transaction:
            if checkpoint == 'restore': transaction.apply()
            def changed_matches(snapshot, path, **kwargs):
                if Path(path) == source and list(repo.glob('.autocure-stage-*')):
                    source.write_bytes(edited)
                return original_matches(snapshot, path, **kwargs)
            monkeypatch.setattr(SourceSnapshot, 'matches', changed_matches)
            if checkpoint == 'restore': transaction.restore()
            else: transaction.apply()
    assert source.read_bytes() == edited
    assert transaction.final_state == 'conflict'
    assert Path(transaction.metadata()['recovery_path']).read_bytes() == ORIGINAL


@pytest.mark.parametrize('failure', ['timeout', 'launch-error'])
@pytest.mark.parametrize('explicit', [False, True])
def test_cli_infrastructure_evidence_is_not_regression(tmp_path, monkeypatch, failure, explicit):
    from healing import cli
    repo, source, patcher, patch = fixture(tmp_path)
    original = cli.RegressionVerifier
    def verifier(**kwargs):
        command = [str(repo / 'missing')] if failure == 'launch-error' else [sys.executable, '-B', '-c', 'import time; time.sleep(10)']
        return original(test_cmd=command, timeout=1.5, **kwargs)
    monkeypatch.setattr(cli, 'RegressionVerifier', verifier)
    report = tmp_path / 'report.json'
    args = ['heal', '--repo', str(repo), '--apply', '--output', str(report)]
    if explicit: args += ['--file', 'app.py', '--line', '2', '--error', 'KeyError']
    assert cli.main(args) == 1
    import json
    result = json.loads(report.read_text())
    assert not result['success'] and not result['regression_detected']
    assert result['metadata']['test_outcome'] == failure
    assert result['rolled_back'] is explicit
    assert source.read_bytes() == ORIGINAL


def test_existing_timestamp_valid_bytecode_cannot_mask_candidate(tmp_path):
    import py_compile
    repo, source, patcher, patch = fixture(tmp_path)
    cached_module = repo / 'cached.py'
    cached_module.write_bytes(b'value = "old"\n')
    previous = cached_module.stat()
    py_compile.compile(str(cached_module), doraise=True)
    cached_module.write_bytes(b'value = "new"\n')
    os.utime(cached_module, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    result = quick_verifier(patcher, 'import cached; assert cached.value == "new"').verify_and_heal(patch)
    assert result.success and result.tests_passed and result.rolled_back
    assert source.read_bytes() == ORIGINAL


def test_legacy_positional_rollback_cannot_retain(tmp_path):
    repo, source, patcher, patch = fixture(tmp_path)
    with pytest.raises(TypeError):
        quick_verifier(patcher).verify_and_heal(patch, str(repo), None, True)
    assert source.read_bytes() == ORIGINAL


@pytest.mark.parametrize('kind', ['symbolic', 'hard'])
def test_linked_source_is_rejected(tmp_path, kind):
    repo, source, patcher, patch = fixture(tmp_path)
    other = repo / 'other.py'
    source.rename(other)
    if kind == 'symbolic':
        try:
            source.symlink_to(other)
        except OSError as error:
            if getattr(error, 'winerror', None) == 1314:
                pytest.skip('Windows symlink privilege unavailable')
            raise
    else:
        os.link(other, source)
    assert patcher.generate_patch('app.py', 2, 'KeyError') is None
    assert not quick_verifier(patcher).verify_and_heal(patch).success
    assert source.samefile(other) and source.read_bytes() == ORIGINAL


def test_terminated_cli_blocks_restart_with_durable_mapping(tmp_path, capsys):
    from healing import cli
    repo, source, patcher, patch = fixture(tmp_path)
    # Exit at the exact point where the CLI has installed the candidate.
    script = '''
import sys, os
sys.path.insert(0, sys.argv[1])
from healing.cli import main, RegressionVerifier
RegressionVerifier._execute = lambda *a: os._exit(8)
main(['heal', '--file', 'app.py', '--line', '2', '--error', 'KeyError'])
'''
    command = [sys.executable, '-B', '-c', script, str(Path(__file__).resolve().parents[1] / 'src')]
    assert subprocess.run(command, cwd=repo, timeout=10).returncode == 8
    directory = _recovery_directory(repo)
    record = json.loads((directory / 'transaction.json').read_text())
    assert Path(record['target']) == source
    assert (directory / 'source.snapshot').read_bytes() == ORIGINAL
    assert record['original_sha256'] == hashlib.sha256(ORIGINAL).hexdigest()
    assert record['candidate_sha256'] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert source.read_bytes() != ORIGINAL
    assert cli.main(['heal', '--repo', str(repo)]) == 1
    assert str(directory) in capsys.readouterr().err


def test_admission_fault_releases_lease_without_touching_source(tmp_path, monkeypatch):
    repo, source, patcher, patch = fixture(tmp_path)
    with monkeypatch.context() as m:
        def fail(fd):
            raise OSError('fsync failed')
        m.setattr(os, 'fsync', fail)
        result = quick_verifier(patcher).verify_and_heal(patch)
    assert not result.success and source.read_bytes() == ORIGINAL
    assert not _recovery_directory(repo).exists()
    with patcher.transaction(patch) as tx:
        Path(tx.manifest).write_text('{}')
        with pytest.raises(TransactionError, match='corrupt'):
            tx.apply()
        Path(tx.manifest).write_text(json.dumps(tx.record))
    assert source.read_bytes() == ORIGINAL
