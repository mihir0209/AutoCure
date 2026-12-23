"""Opt-in, isolated AutoCure integration checks. See docs/DEVELOPMENT.md."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import shutil
import stat
import sys
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[1]
if __name__ == '__main__':
    sys.path[:0] = [str(ROOT), str(ROOT / 'src')]

from healing.test_runner import run_tests
from scripts.verify import _write_report, _utc_now

LANES = ('sqlite', 'postgres', 'redis', 'clients', 'browser', 'providers', 'smtp')


def _classify(result, directory, lane):
    if result.error is not None or not result.tree_stopped:
        return 'failed', result.error or 'Could not confirm successful supervisor cleanup'
    if result.outcome not in ('completed-pass', 'completed-fail'):
        return 'failed', result.outcome
    if result.exit_code not in (0, 2):
        return 'failed', f'Worker exited with code {result.exit_code}; see {directory / "worker.log"}'
    try:
        record = json.loads((directory / 'completion.json').read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        return 'failed', f'No valid worker completion: {exc}'
    if (result.outcome == 'completed-pass' and result.exit_code == 0
            and record == {'lane': lane, 'status': 'passed'}):
        return 'passed', None
    if (result.outcome == 'completed-fail' and result.exit_code == 2 and isinstance(record, dict)
            and record.get('lane') == lane and record.get('status') == 'blocked'
            and isinstance(record.get('error'), str) and record['error']):
        return 'blocked', record['error']
    return 'failed', 'Worker exit and completion did not confirm success'


def _remove_readonly(function, path, exc):
    # Git objects are read-only on Windows, even in disposable bare repositories.
    if os.name != 'nt' or not isinstance(exc, PermissionError):
        raise exc
    os.chmod(path, stat.S_IWRITE)
    function(path)


def _execute(step, directory, options):
    lane = step['lane']
    directory.mkdir()
    if sys.version_info[:2] != (3, 12):
        message = 'Integration checks require Python 3.12'
        step.update(status='blocked', error=message, tree_stopped=True)
        Path(step['log']).write_text(message + '\n', encoding='utf-8')
        return
    scratch = Path(tempfile.mkdtemp(prefix='ac-integration-')).resolve()
    step['scratch'] = str(scratch)
    result = None
    step['tree_stopped'] = False
    try:
        if scratch.is_relative_to(ROOT):
            step['tree_stopped'] = True
            raise ValueError('Set the system temporary directory outside the checkout')
        command = [sys.executable, '-I', '-B', '-u', '-X', 'utf8', str(ROOT / 'integration/worker.py'),
                   lane, str(directory), json.dumps(options)]
        try:
            result = run_tests(command, str(scratch), timeout=240)
        except KeyboardInterrupt as exc:
            result = getattr(exc, 'test_run', None)
            raise
        step['status'], step['error'] = _classify(result, directory, lane)
    finally:
        # Report secondary failures separately. In particular, an interrupted
        # run must never advance to the next lane because cleanup also failed.
        errors = []
        if result is not None:
            step.update(tree_stopped=result.tree_stopped, seconds=round(result.duration_seconds, 3),
                        exit_code=result.exit_code, outcome=result.outcome)
        try:
            Path(step['log']).write_text(result.output if result else 'No worker output available',
                                         encoding='utf-8', newline='')
        except Exception as exc:
            errors.append(f'Worker log: {type(exc).__name__}: {exc}')
        if step['tree_stopped']:
            try:
                shutil.rmtree(scratch, onexc=_remove_readonly)
                del step['scratch']
            except Exception as exc:
                errors.append(f'Scratch removal: {type(exc).__name__}: {exc}')
        if errors:
            step['cleanup_errors'] = errors
            step.update(status='failed', error=step['error'] or '; '.join(errors))


def main(argv=None):
    # Windows redirected output may otherwise use the system code page even
    # when all of the evidence files are written as UTF-8.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='backslashreplace')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('lane', choices=(*LANES, 'all'))
    parser.add_argument('--pg-bin', type=Path, help='PostgreSQL 16 binary directory')
    parser.add_argument('--redis-server', type=Path, help='Redis 7.4 server executable')
    parser.add_argument('--browser-path', type=Path, help='Playwright browser cache directory')
    parser.add_argument('--artifacts', type=Path, default=ROOT / 'test-results/integration')
    args = parser.parse_args(argv)
    lanes = LANES if args.lane == 'all' else (args.lane,)
    # Multicall binaries can choose the program from the invoked symlink name.
    options = {name: str(path.absolute()) if (path := getattr(args, name)) else None
               for name in ('pg_bin', 'redis_server', 'browser_path')}
    name = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ-') + uuid.uuid4().hex
    directory = args.artifacts.resolve() / name
    directory.mkdir(parents=True)
    manifest = directory / 'integration.json'
    print(f'Evidence: {manifest}', flush=True)
    steps = [dict(lane=lane, status='pending', error=None, log=str(directory / lane / 'worker.log'))
             for lane in lanes]
    report = dict(status='running', started=_utc_now(), python=platform.python_version(),
                  platform=platform.platform(), steps=steps)
    try:
        for step in steps:
            step['status'] = 'running'
            _write_report(manifest, report)
            try:
                _execute(step, directory / step['lane'], options)
            except Exception as exc:
                step.update(status='failed', error=f'{type(exc).__name__}: {exc}')
            _write_report(manifest, report)
            print(f"{step['lane']}: {step['status']} {step['error'] or ''}", flush=True)
            if step.get('tree_stopped') is False:
                break
        report['status'] = 'passed' if all(s['status'] == 'passed' for s in steps) else 'failed'
    except KeyboardInterrupt:
        step.update(status='interrupted', error='KeyboardInterrupt')
        report['status'] = 'interrupted'
    report['finished'] = _utc_now()
    _write_report(manifest, report)
    return {'passed': 0, 'failed': 1, 'interrupted': 130}[report['status']]


if __name__ == '__main__':
    raise SystemExit(main())
