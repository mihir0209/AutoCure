"""Own the shared AutoCure logging handler and optional demo tasks in each lifespan."""

import asyncio
from contextlib import asynccontextmanager
import logging
import os
from pathlib import Path
import random
import sys

ROOT = Path(__file__).resolve().parent.parent
if not __package__:
    # Running a single service script adds only demo_services to sys.path.
    sys.path.insert(0, str(ROOT))

from src.websocket_client.autocure_handler import AutoCureHandler


def enabled(name, default=False):
    return os.getenv(name, str(default)).lower() in ('1', 'true', 'yes', 'on')


def service_logger(name):
    logger = logging.getLogger(name)
    logger.setLevel(logging.DEBUG)
    if not logger.handlers:
        logger.addHandler(logging.StreamHandler(sys.stdout))
    return logger


async def inject_errors(logger, functions, interval):
    while True:
        await asyncio.sleep(random.randint(*interval))
        fn = random.choice(functions)
        try:
            fn()
        except Exception:
            logger.exception('Simulated failure in %s', fn.__name__)


def demo_lifespan(logger, functions, interval, equipped=False):
    @asynccontextmanager
    async def lifespan(app):
        user_id = f'{logger.name}-svc'
        base = (os.getenv('AUTOCURE_WS_BASE') or 'ws://127.0.0.1:9292/ws/logs').rstrip('/')
        url = (os.getenv('AUTOCURE_WS') or f'{base}/{user_id}').replace('{user_id}', user_id)
        handler = None
        task = None
        app.state.autocure = None
        app.state.inject_errors = enabled('AUTOCURE_INJECT_ERRORS')
        try:
            if enabled('AUTOCURE_ENABLED', equipped):
                handler = AutoCureHandler(url, source_root=ROOT)
                handler.start_background()
                logger.addHandler(handler)
                app.state.autocure = handler
            if app.state.inject_errors:
                task = asyncio.create_task(inject_errors(logger, functions, interval), name=f'{user_id}-injector')
            logger.info('%s started', user_id)
            yield
        finally:
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            app.state.inject_errors = False
            if handler:
                logger.removeHandler(handler)
                await handler.stop()
                handler.close()
                app.state.autocure = None
    return lifespan


def service_health(app, name):
    handler = getattr(app.state, 'autocure', None)
    return {'service': name, 'status': 'healthy', 'autocure': bool(handler and handler.is_connected),
            'autocure_enabled': handler is not None, 'inject_errors': getattr(app.state, 'inject_errors', False)}
