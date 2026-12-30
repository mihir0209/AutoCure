"""Run one scenario inside the verification runner's owned process tree."""

import asyncio
from contextlib import contextmanager
from importlib import import_module
import inspect
from importlib.util import find_spec
import json
import logging
import os
from pathlib import Path
import shutil
import socket
import sys

ROOT = Path(__file__).resolve().parents[1]
if __name__ == '__main__':
    sys.path[:0] = [str(ROOT), str(ROOT / 'src')]

from integration import drill
from integration.support import Blocked, Context
from scripts.verify import _write_report


PEER_LANES = ('providers', 'smtp')


def _run(scenario, ctx):
    result = scenario(ctx)
    if result is not None:
        if inspect.iscoroutine(result):
            result.close()
        raise TypeError('Integration scenario must run synchronously and return None')


def _database(ctx):
    os.environ['AUTOCURE_DATA_ROOT'] = str(ctx.root / 'legacy')
    from integration import stores, workflow

    _run(stores.run, ctx)
    os.environ['AUTOCURE_DATA_ROOT'] = str(ctx.root / 'app')
    if ctx.lane == 'postgres':
        os.environ['DB_NAME'] = 'ac_workflow'
    _run(workflow.run, ctx)


def _dispatch(ctx):
    if not __debug__:
        raise RuntimeError('Optimized workers cannot verify assertions')
    if not shutil.which('git'):
        raise Blocked('Git is required on PATH')
    required = ('httpx', 'fastapi', 'uvicorn', 'websockets', 'multipart', 'jinja2', 'pydantic',
                'dotenv', 'aiohttp', 'jsonschema', 'tree_sitter', 'tree_sitter_languages',
                'redis', 'cryptography')
    if ctx.lane == 'smtp':
        required += ('cryptography',)
    missing = [name for name in required if find_spec(name) is None]
    if missing:
        raise Blocked(f"Install the full Python requirements; missing: {', '.join(missing)}")
    if ctx.lane == 'sqlite':
        _database(ctx)
    elif ctx.lane == 'postgres':
        if not ctx.pg_bin or not ctx.pg_bin.is_dir():
            raise Blocked('Supply --pg-bin with the PostgreSQL 16 bin directory')
        from integration import postgres
        with postgres.cluster(ctx):
            _database(ctx)
    elif ctx.lane == 'redis':
        if not ctx.redis_server or not ctx.redis_server.is_file():
            raise Blocked('Supply --redis-server with the Redis 7.4 executable')
        from integration import redis_checks
        _run(redis_checks.run, ctx)
    elif ctx.lane == 'clients':
        from integration import clients
        _run(clients.run, ctx)
    elif ctx.lane == 'browser':
        if not ctx.browser_path or not ctx.browser_path.is_dir():
            raise Blocked('Supply --browser-path with the installed Playwright browser cache')
        from integration import browser
        _run(browser.run, ctx)
    elif ctx.lane == 'providers':
        from integration import providers
        _run(providers.run, ctx)
    elif ctx.lane == 'smtp':
        from integration import smtp
        _run(smtp.run, ctx)
    elif ctx.lane in drill.STAGES:
        _run(import_module(f'integration.{ctx.lane}').run, ctx)
    else:
        raise ValueError(f'Unknown integration lane {ctx.lane}')


@contextmanager
def isolated_environment(root):
    """Configure a disposable process for its lifetime, including nested servers."""
    # The supervisor supplies only OS essentials and private HOME/TEMP. Keep the
    # default Redis port reserved and non-listening so it cannot select a host DB.
    prefixes = ('GIT_', 'GITHUB_', 'DB_', 'REDIS_', 'NODE_', 'NPM_', 'PYTEST_',
                'AI_', 'AZURE_', 'GROQ_', 'CEREBRAS_', 'SMTP_', 'SENDER_')
    exact = {'AUTOCURE_PROFILE', 'AUTOCURE_BIND_NON_LOOPBACK',
             'AUTOCURE_TRUSTED_LOCAL_CONTAINER', 'AUTOCURE_BOOTSTRAP_ADMIN_USERNAME',
             'AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD', 'CORS_ORIGINS',
             'AUTOCURE_COOKIE_SECURE', 'AUTOCURE_TOKEN_KEY',
             'AUTOCURE_TOKEN_KEY_PREVIOUS', 'AUTOCURE_MAX_REQUEST_BYTES',
             'AUTOCURE_MAX_UPLOAD_BYTES', 'AUTOCURE_MAX_ZIP_ENTRIES',
             'AUTOCURE_MAX_ZIP_UNCOMPRESSED_BYTES', 'AUTOCURE_MAX_ZIP_FILE_BYTES',
             'AUTOCURE_MAX_WS_MESSAGE_BYTES', 'AUTOCURE_MAX_LOG_MESSAGE_BYTES',
             'AUTOCURE_WORKERS'}
    for name in list(os.environ):
        if name.upper().startswith(prefixes) or name.upper() in exact or name.lower().endswith('_proxy'):
            del os.environ[name]
    with socket.socket() as unused:
        unused.bind(('127.0.0.1', 0))
        os.environ.update(
            AUTOCURE_PROFILE='trusted-local', PYTHON_DOTENV_DISABLED='1', AI_PROVIDER='mock',
            ENABLE_EMAIL_NOTIFICATIONS='false', GIT_PULL_INTERVAL='0', DB_TYPE='sqlite',
            AUTOCURE_DATA_ROOT=str(root / 'app'),
            # Fixed test-only key for isolated integration lanes; never use in production.
            AUTOCURE_TOKEN_KEY='AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=',
            AUTOCURE_TOKEN_KEY_PREVIOUS='',
            REDIS_HOST='127.0.0.1', REDIS_PORT=str(unused.getsockname()[1]), NO_PROXY='*',
            GIT_ALLOW_PROTOCOL='file', GIT_TERMINAL_PROMPT='0', GIT_CONFIG_NOSYSTEM='1',
            GIT_CONFIG_GLOBAL=os.devnull, GIT_AUTHOR_NAME='Integration', GIT_COMMITTER_NAME='Integration',
            GIT_AUTHOR_EMAIL='integration@example.invalid', GIT_COMMITTER_EMAIL='integration@example.invalid',
        )
        yield


def main(lane, artifacts, options):
    paths = {key: Path(value) if value else None for key, value in json.loads(options).items()}
    is_drill = lane in drill.STAGES
    context = drill.DrillContext if is_drill else Context
    ctx = context(Path.cwd(), Path(artifacts), lane, **paths)
    completion = ctx.artifacts / 'completion.json'
    if (not sys.flags.isolated or any(ctx.root.iterdir()) or completion.exists()
            or ctx.root.is_relative_to(ROOT) or (is_drill and any(ctx.artifacts.iterdir()))):
        raise RuntimeError('Expected an isolated worker with new scratch and evidence directories')
    try:
        with isolated_environment(ctx.root):
            # Only explicit case summaries belong in the peer logs. Even a
            # library's error handler can include a request or server reply.
            if lane in PEER_LANES:
                logging.disable(logging.CRITICAL)
            _dispatch(ctx)
            if is_drill:
                drill.validate(lane, ctx.artifacts, ctx.root)
    except Blocked as exc:
        reason = drill.BLOCKED if is_drill else str(exc)
        ctx.note(f'Blocked: {reason}')
        _write_report(completion, {'lane': lane, 'status': 'blocked', 'error': reason})
        return 2
    except (Exception, asyncio.CancelledError) as exc:
        if is_drill:
            (ctx.root / 'drill-error').write_text(drill.error_name(exc), encoding='ascii')
            return 1
        if lane not in PEER_LANES:
            raise
        ctx.note(f'Local peer check failed: {type(exc).__name__}')
        return 1
    _write_report(completion, {'lane': lane, 'status': 'passed'})
    return 0


if __name__ == '__main__':
    raise SystemExit(main(*sys.argv[1:]))
