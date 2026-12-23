"""Opt-in, isolated AutoCure integration checks. See docs/DEVELOPMENT.md."""

import argparse
from datetime import datetime, timezone
import json
import math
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
from integration import drill
from scripts.verify import _write_report, _utc_now

LANES = ('sqlite', 'postgres', 'redis', 'clients', 'browser', 'providers', 'smtp', *drill.STAGES)
_OUTCOMES = ('completed-pass', 'completed-fail', 'timeout', 'launch-error', 'interrupted')
WORKER_TIMEOUT = 240


def _diagnostic(lane, exc):
    if lane in drill.STAGES:
        return drill.error_name(exc)
    return f'{type(exc).__name__}: {exc}'


def _classify(result, directory, lane, scratch=None):
    private = lane in drill.STAGES
    if result.error is not None or result.tree_stopped is not True:
        if private:
            return 'failed', 'Drill supervisor or cleanup failed'
        return 'failed', result.error or 'Could not confirm successful supervisor cleanup'
    if (type(result.duration_seconds) not in (int, float)
            or not 0 <= result.duration_seconds <= WORKER_TIMEOUT):
        return 'failed', 'Worker duration outside allowed range'
    if result.outcome not in ('completed-pass', 'completed-fail'):
        return 'failed', result.outcome if not private or result.outcome in _OUTCOMES else 'Unknown outcome'
    if result.exit_code not in (0, 2):
        if private:
            return 'failed', 'Drill worker failed'
        return 'failed', f'Worker exited with code {result.exit_code}; see {directory / "worker.log"}'
    try:
        record = drill.read_record(directory / 'completion.json')
    except (OSError, ValueError) as exc:
        return 'failed', f'No valid worker completion: {_diagnostic(lane, exc)}'
    if (result.outcome == 'completed-pass' and result.exit_code == 0
            and record == {'lane': lane, 'status': 'passed'}):
        if private:
            if scratch is None:
                return 'failed', 'Missing drill scratch directory'
            try:
                drill.validate(lane, directory, scratch)
            except (TypeError, ValueError, OSError, OverflowError):
                return 'failed', 'Drill evidence missing or invalid'
        return 'passed', None
    if (result.outcome == 'completed-fail' and result.exit_code == 2 and isinstance(record, dict)
            and record.get('lane') == lane and record.get('status') == 'blocked'
            and isinstance(record.get('error'), str) and record['error']):
        if private and record != {'lane': lane, 'status': 'blocked', 'error': drill.BLOCKED}:
            return 'failed', 'Invalid prerequisite result'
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
    private = lane in drill.STAGES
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
            result = run_tests(command, str(scratch), timeout=WORKER_TIMEOUT)
        except KeyboardInterrupt as exc:
            result = getattr(exc, 'test_run', None)
            step['status'] = 'interrupted'
            raise
        step['status'], step['error'] = _classify(result, directory, lane, scratch)
    finally:
        # Report secondary failures separately. In particular, an interrupted
        # run must never advance to the next lane because cleanup also failed.
        errors = []
        if result is not None:
            step['tree_stopped'] = result.tree_stopped is True
            if (type(result.duration_seconds) not in (int, float) or not math.isfinite(result.duration_seconds)
                    or result.duration_seconds < 0
                    or (private and (type(result.exit_code) is not int or result.outcome not in _OUTCOMES))):
                errors.append('Invalid worker supervisor result')
                step['status'] = 'failed'
            else:
                step.update(seconds=result.duration_seconds, exit_code=result.exit_code,
                            outcome=result.outcome)
        try:
            if private:
                # Discard the entire capture even on worker failure or interruption.
                log = (drill.worker_log(lane, step['status'], directory, scratch) if step['tree_stopped']
                       else f'[{lane}] supervisor did not confirm cleanup\n')
            else:
                log = result.output if result else 'No worker output available'
            Path(step['log']).write_text(log, encoding='utf-8', newline='')
        except Exception as exc:
            errors.append(f'Worker evidence: {_diagnostic(lane, exc)}')
        if step['tree_stopped']:
            try:
                shutil.rmtree(scratch, onexc=_remove_readonly)
                del step['scratch']
            except Exception as exc:
                errors.append(f'Scratch removal: {_diagnostic(lane, exc)}')
        if errors:
            step['cleanup_errors'] = errors
            step.update(status='failed', error=step['error'] or '; '.join(errors))


def _run(args):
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
                step.update(status='failed', error=_diagnostic(step['lane'], exc))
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
    try:
        return _run(args)
    except Exception as exc:
        # The evidence directory or manifest may itself be unwritable.
        print(f'Integration runner failed: {drill.error_name(exc)}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
