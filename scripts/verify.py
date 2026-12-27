"""Run the repository's fixed verification lanes without importing the app."""

import argparse
from datetime import datetime, timezone
from importlib import metadata
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import uuid


ROOT = Path(__file__).resolve().parents[1]
HEALING_FILES = (
    'tests/test_healing_engine.py',
    'tests/test_ast_patcher_rigor.py',
    'tests/test_transaction.py',
    'tests/test_transaction_cli.py',
    'tests/test_regression_guard.py',
    'tests/test_cascading_patcher.py',
)


def _utc_now():
    return datetime.now(timezone.utc).isoformat()


def _installed_packages():
    return dict(sorted((dist.metadata['Name'], dist.version)
                       for dist in metadata.distributions() if dist.metadata.get('Name')))


def _child_environment(data_root):
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith('PYTEST_') and not key.lower().endswith('_proxy')
           and key.upper().replace('-', '_') not in ('NODE_OPTIONS', 'NPM_CONFIG_NODE_OPTIONS')
           and key.upper() not in {'AUTOCURE_PROFILE', 'AUTOCURE_BIND_NON_LOOPBACK',
                                   'AUTOCURE_TRUSTED_LOCAL_CONTAINER',
                                   'AUTOCURE_BOOTSTRAP_ADMIN_USERNAME',
                                   'AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD',
                                   'CORS_ORIGINS', 'AUTOCURE_COOKIE_SECURE',
                                   'AUTOCURE_TOKEN_KEY', 'AUTOCURE_TOKEN_KEY_PREVIOUS',
                                   'AUTOCURE_MAX_REQUEST_BYTES', 'AUTOCURE_MAX_UPLOAD_BYTES',
                                   'AUTOCURE_MAX_ZIP_ENTRIES', 'AUTOCURE_MAX_ZIP_UNCOMPRESSED_BYTES',
                                   'AUTOCURE_MAX_ZIP_FILE_BYTES', 'AUTOCURE_MAX_WS_MESSAGE_BYTES',
                                   'AUTOCURE_MAX_LOG_MESSAGE_BYTES', 'AUTOCURE_WORKERS'}}
    env.update(
        AUTOCURE_PROFILE='trusted-local', AUTOCURE_DATA_ROOT=data_root, DB_TYPE='sqlite', AI_PROVIDER='mock',
        ENABLE_EMAIL_NOTIFICATIONS='false', GIT_PULL_INTERVAL='0',
        PYTHON_DOTENV_DISABLED='1', PYTHONDONTWRITEBYTECODE='1',
        GITHUB_TOKEN='', GITHUB_WEBHOOK_SECRET='',
        SERVER_HOST='127.0.0.1', SERVER_PORT='9292',
        PYTEST_DISABLE_PLUGIN_AUTOLOAD='1', PYTEST_ADDOPTS='', PYTEST_PLUGINS='',
        NO_PROXY='*', no_proxy='*', PYTHONUTF8='1',
        PYTHONIOENCODING='utf-8:backslashreplace',
        NODE_OPTIONS='', npm_config_node_options='',
    )
    return env


def _plan_steps(suite, run_dir):
    commands = []
    if suite in ('all', 'python', 'healing'):
        commands.append(('pip-check', [sys.executable, '-m', 'pip', 'check']))
        if suite != 'healing':
            commands.append(('quickstart-check', [sys.executable, 'quickstart.py', '--check']))
        lane = 'healing' if suite == 'healing' else 'python'
        pytest = [sys.executable, '-B', '-m', 'pytest', '-q', '--tb=short',
                  '--show-capture=no', '-p', 'no:cacheprovider', '-p',
                  'pytest_asyncio.plugin', f'--junitxml={run_dir / (lane + ".xml")}']
        if suite == 'healing':
            pytest.extend(HEALING_FILES)
        commands.append((f'{lane}-tests', pytest))
    if suite in ('all', 'node'):
        node = shutil.which('node') or 'node'
        npm = (shutil.which('npm.cmd') if sys.platform == 'win32' else None)
        npm = npm or shutil.which('npm') or ('npm.cmd' if sys.platform == 'win32' else 'npm')
        commands.extend((('node-version', [node, '--version']),
                         ('npm-version', [npm, '--version']),
                         # npm ignores empty config environment values; an explicit
                         # empty CLI option also overrides a user/project .npmrc.
                         ('node-tests', [npm, '--node-options=', 'test'])))
    return [dict(name=name, command=command,
                 log_path=str(run_dir / f'{index:02d}-{name}.log'),
                 status='pending', exit_code=None, error=None)
            for index, (name, command) in enumerate(commands, 1)]


def _write_report(path, report):
    """Publish complete JSON, leaving the previous snapshot intact on failure."""
    temporary = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.tmp')
    try:
        with temporary.open('x', encoding='utf-8', newline='\n') as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass  # Do not hide the original write/replace error.


def _run_step(step, env):
    interrupted = False
    try:
        with Path(step['log_path']).open('wb') as log:
            try:
                result = subprocess.run(step['command'], cwd=ROOT, env=env,
                                        stdout=log, stderr=subprocess.STDOUT,
                                        shell=False, check=False)
            except KeyboardInterrupt:
                interrupted = True
                raise
            except FileNotFoundError as exc:
                step.update(status='failed', exit_code=127, error=str(exc))
            except OSError as exc:
                step.update(status='failed', exit_code=126, error=str(exc))
            else:
                step.update(status='passed' if result.returncode == 0 else 'failed',
                            exit_code=result.returncode)
    except OSError as exc:
        if interrupted:
            raise KeyboardInterrupt from exc  # A log-close error must not hide Ctrl+C.
        step.update(status='failed', exit_code=1, error=str(exc))


def _stop_report(report, status, error, current=None):
    report.update(status=status, error=error)
    for step in report['steps']:
        if status == 'interrupted' and step is current:
            step.update(status='interrupted', exit_code=130, error=error)
        elif step['status'] in ('pending', 'running'):
            step.update(status='not_run', exit_code=None, error=None)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--suite', choices=('all', 'python', 'healing', 'node'), default='all')
    parser.add_argument('--artifacts', default='test-results/verification',
                        help='base directory, relative to the repository root')
    args = parser.parse_args(argv)
    report = None
    current = None
    exit_code = 1
    try:
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, 'reconfigure'):
                stream.reconfigure(encoding='utf-8', errors='backslashreplace')
        base = (ROOT / args.artifacts).resolve()
        base.mkdir(parents=True, exist_ok=True)
        run_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ') + '-' + uuid.uuid4().hex
        run_dir = base / run_id
        run_dir.mkdir()  # Exclusive: even a collision must never reuse old evidence.
        print(f'Artifacts: {run_dir}')
        report_path = run_dir / 'verification.json'
        report = dict(
            schema_version=1, suite=args.suite, run_id=run_id, started_at=_utc_now(),
            finished_at=None, platform=platform.platform(), python_executable=sys.executable,
            python_version=platform.python_version(), packages=_installed_packages(),
            status='running', error=None, steps=_plan_steps(args.suite, run_dir),
        )
        with tempfile.TemporaryDirectory(prefix='autocure-verification-') as data_root:
            env = _child_environment(data_root)
            _write_report(report_path, report)
            for current in report['steps']:
                current['status'] = 'running'
                _write_report(report_path, report)
                print(f"Running {current['name']}; log: {current['log_path']}")
                _run_step(current, env)
                print(f"{current['name']}: {current['status']} ({current['exit_code']}); "
                      f"log: {current['log_path']}")
                if current['error']:
                    print(f"{current['name']}: {current['error']}", file=sys.stderr)
                _write_report(report_path, report)
                current = None
        passed = all(step['status'] == 'passed' for step in report['steps'])
        report['status'] = 'passed' if passed else 'failed'
        exit_code = 0 if passed else 1
    except KeyboardInterrupt:
        print('Verification interrupted.', file=sys.stderr)
        exit_code = 130
        if report is not None:
            _stop_report(report, 'interrupted', 'Interrupted by user', current)
    except OSError as exc:
        print(f'Verification error: {exc}', file=sys.stderr)
        if report is not None:
            _stop_report(report, 'failed', str(exc))

    if report is None:
        return exit_code

    # One recovery write allows a transient report failure to leave failed evidence.
    # No commands are launched during recovery; never announce an unwritten report.
    for _ in range(2):
        report['finished_at'] = _utc_now()
        try:
            _write_report(report_path, report)
        except OSError as exc:
            print(f'Could not write verification report: {exc}', file=sys.stderr)
            _stop_report(report, 'failed', str(exc))
            exit_code = 1
        except KeyboardInterrupt:
            print('Verification interrupted.', file=sys.stderr)
            _stop_report(report, 'interrupted', 'Interrupted by user', current)
            exit_code = 130
        else:
            print(f'Report: {report_path}')
            return exit_code
    return exit_code


if __name__ == '__main__':
    raise SystemExit(main())
