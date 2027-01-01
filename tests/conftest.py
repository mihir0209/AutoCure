"""Configure isolated storage and offline providers before server imports."""

from contextlib import contextmanager
import logging
import os
from pathlib import Path
import socket
import tempfile
import threading
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock, patch
import pytest
import pytest_asyncio
from httpx import AsyncClient


_root = tempfile.TemporaryDirectory(prefix='autocure-tests-')
_root_path = Path(_root.name).resolve()
_H2A_KEYS = {
    'AUTOCURE_PROFILE', 'AUTOCURE_BIND_NON_LOOPBACK', 'AUTOCURE_TRUSTED_LOCAL_CONTAINER',
    'AUTOCURE_BOOTSTRAP_ADMIN_USERNAME', 'AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD',
    'CORS_ORIGINS', 'AUTOCURE_COOKIE_SECURE',
    'AUTOCURE_TOKEN_KEY', 'AUTOCURE_TOKEN_KEY_PREVIOUS',
    'AUTOCURE_MAX_REQUEST_BYTES', 'AUTOCURE_MAX_UPLOAD_BYTES',
    'AUTOCURE_MAX_ZIP_ENTRIES', 'AUTOCURE_MAX_ZIP_UNCOMPRESSED_BYTES',
    'AUTOCURE_MAX_ZIP_FILE_BYTES', 'AUTOCURE_MAX_WS_MESSAGE_BYTES',
    'AUTOCURE_MAX_LOG_MESSAGE_BYTES', 'AUTOCURE_WORKERS',
}
for _key in list(os.environ):
    if _key.upper() in _H2A_KEYS:
        del os.environ[_key]
os.environ.update(AUTOCURE_PROFILE='trusted-local', AUTOCURE_DATA_ROOT=str(_root_path), DB_TYPE='sqlite', AI_PROVIDER='mock',
                  ENABLE_EMAIL_NOTIFICATIONS='false', GIT_PULL_INTERVAL='0', GITHUB_TOKEN='',
                  GITHUB_WEBHOOK_SECRET='', PYTHON_DOTENV_DISABLED='1')


@pytest.fixture(autouse=True)
def _reset_local_rate_limits():
    from request_limits import reset_local_rate_limiter
    reset_local_rate_limiter()
    yield
    reset_local_rate_limiter()


@pytest.fixture(autouse=True)
def _clear_active_job_store_rows():
    def clear_rows():
        import sys
        job_store = sys.modules.get('database.job_store')
        if job_store is None:
            return
        store = getattr(job_store, '_store', None)
        if not isinstance(store, getattr(job_store, 'JobStore', ())):
            return
        try:
            import sqlite3
            with sqlite3.connect(store.db_path) as conn:
                conn.execute('DELETE FROM jobs')
                conn.commit()
        except Exception:
            pass

    clear_rows()
    yield
    clear_rows()


def pytest_unconfigure(config):
    # Windows requires log handles to close before the temporary directory is removed.
    seen = set()
    for logger in list(logging.Logger.manager.loggerDict.values()):
        if isinstance(logger, logging.Logger):
            for handler in logger.handlers[:]:
                seen.add(id(handler))
                if isinstance(handler, logging.FileHandler) and Path(handler.baseFilename).resolve().is_relative_to(_root_path):
                    logger.removeHandler(handler)
                    handler.close()
    for ref in list(getattr(logging, "_handlerList", [])):
        handler = ref()
        if handler is None or id(handler) in seen:
            continue
        if isinstance(handler, logging.FileHandler) and Path(handler.baseFilename).resolve().is_relative_to(_root_path):
            try:
                handler.close()
            except Exception:
                pass
    try:
        import sys
        incident_module = sys.modules.get('database.incident_store')
        if incident_module is not None:
            incident_module.close_incident_store()
    except Exception:
        pass
    _root.cleanup()


def make_log(
    level: str = "INFO",
    message: str = "test log entry",
    source_file: str = "app.py",
    line_number: int = 42,
    stack_trace: str = None,
) -> dict:
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "level": level,
        "message": message,
        "source_file": source_file,
        "line_number": line_number,
        "stack_trace": stack_trace,
    }


@pytest.fixture(scope='module')
def offline_server(tmp_path_factory):
    import main
    from database.redis_service import redis_service
    from database import report_store, token_store, job_store
    from services.github_service import GitHubService
    from utils.models import RepositoryInfo

    data = tmp_path_factory.mktemp('app')
    repo = data / 'checkout'
    repo.mkdir()
    (repo / 'processor.py').write_bytes(b'def pick(items, index):\r\n    return items[index]\r\n')
    github = Mock(spec=GitHubService)
    github.repos = {}
    github.prepare_checkout = AsyncMock(side_effect=lambda reg: RepositoryInfo(
        user_id=reg.user_id, repo_url=reg.repo_url, local_path=str(repo)))
    github._parse_repo_url.return_value = ('github.com', 'test', 'repo')
    github.publish_fixes = AsyncMock(return_value='abc123')
    with (patch.object(main, 'get_github_service', return_value=github),
          patch.object(redis_service, 'initialize', AsyncMock()),
          patch.object(token_store, '_token_store', token_store.TokenStore(data / 'tokens.db')),
          patch.object(job_store, '_store', job_store.JobStore(data / 'jobs.db')),
          patch.object(report_store, '_store', report_store.ReportStore(data / 'reports.db'))):
        yield main, github, repo
    main.user_registrations.clear()
    main.user_repos.clear()
    main._registration_owners.clear()
    main._publishing_reports.clear()
    main._publishing_claim_owners.clear()
    main._registration_state_lock = None
    main._checkout_local_locks.clear()
    main._checkout_holder_tasks.clear()
    main._checkout_attach_requests.clear()
    main._checkout_attachment_tasks.clear()
    main._checkout_attach_failures.clear()
    job_store.reset_job_store_for_tests()


@contextmanager
def serve_app(app, *, loop='auto'):
    """Bind an ephemeral loopback socket and signal when ASGI startup has completed."""
    import uvicorn
    ready = threading.Event()

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets)
            ready.set()

    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        server = Server(uvicorn.Config(app, loop=loop, log_config=None, access_log=False))
        thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        try:
            assert ready.wait(15) and server.started, 'Local ASGI server failed to start'
            yield f'http://127.0.0.1:{port}'
        finally:
            server.should_exit = True
            thread.join(15)
            assert not thread.is_alive(), 'ASGI server failed to shut down'


@pytest.fixture(scope='module')
def live_server(offline_server):
    main, _, _ = offline_server
    with serve_app(main.app, loop=main.SERVER_LOOP) as address:
        yield address


@pytest.fixture(scope='module', autouse=True)
def network_endpoints(request):
    if request.module.__name__.split('.')[-1] in ('test_regression', 'test_stress_load'):
        base = request.getfixturevalue('live_server')
        request.module.API_BASE = base
        request.module.WS_BASE = base.replace('http://', 'ws://') + '/ws/logs'


@pytest_asyncio.fixture
async def client(live_server):
    async with AsyncClient(base_url=live_server, timeout=30.0, trust_env=False) as c:
        yield c
