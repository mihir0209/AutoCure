"""Send real fixture exceptions through each documented adapter to one server."""

from contextlib import asynccontextmanager
import json
import logging
from pathlib import Path
import runpy
import shutil
import subprocess
import traceback

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from websockets.sync.client import connect

from integration.support import Blocked, Context, Server, emit_python, make_origin, wait_for
from websocket_client.autocure_handler import AutoCureHandler
from websocket_client.python_client import SelfHealerClient


def _lookup_error(pick):
    try:
        pick([])
    except IndexError as exc:
        return exc
    raise AssertionError('Expected the empty lookup to fail')


def _direct(url, uid, source, pick):
    client = SelfHealerClient(url, uid, source_root=source)
    client.connect()
    try:
        client.error('Lookup failed', exception=_lookup_error(pick))
        return wait_for(lambda: client.last_result)
    finally:
        client.disconnect()


def _fastapi(url, uid, source, pick):
    logger = logging.Logger(uid, logging.ERROR)
    handler = AutoCureHandler(url, logging.ERROR, service_name=uid, source_root=source)

    @asynccontextmanager
    async def lifespan(app):
        handler.start_background()
        logger.addHandler(handler)
        try:
            yield
        finally:
            logger.removeHandler(handler)
            await handler.stop()
            handler.close()

    service = FastAPI(lifespan=lifespan)

    @service.middleware('http')
    async def report_errors(request: Request, call_next):
        try:
            return await call_next(request)
        except IndexError:
            logger.exception('Lookup failed', extra={
                'api_endpoint': request.url.path, 'http_method': request.method,
            })
            raise

    @service.post('/pick')
    async def lookup():
        return pick([])

    # Keep the lifespan loop running while the handler receives the result.
    with TestClient(service, raise_server_exceptions=False) as http:
        assert http.post('/pick').status_code == 500
        result = wait_for(lambda: handler.last_result)
    assert not handler.is_connected
    return result


def _raw(url, uid, source, pick):
    exc = _lookup_error(pick)
    trace = traceback.TracebackException.from_exception(exc, limit=-1)
    frame = trace.stack[-1]
    frame.filename = Path(frame.filename).relative_to(source).as_posix()
    entry = {
        'level': 'ERROR', 'source': uid, 'message': f'IndexError: {exc}',
        'source_file': frame.filename, 'line_number': frame.lineno,
        'stack_trace': ''.join(trace.format()),
    }

    with connect(url, proxy=None, open_timeout=5, close_timeout=2) as socket:
        socket.send(json.dumps(entry))
        ack = json.loads(socket.recv(timeout=10))
        assert ack['type'] == 'error_received' and ack['user_id'] == uid, ack
        return json.loads(socket.recv(timeout=20))


def _node(node, *args):
    result = subprocess.run(
        [node, Path(__file__).with_name('sender.js'), *args], timeout=30,
        stdin=subprocess.DEVNULL, capture_output=True, encoding='utf-8', errors='replace',
    )
    if result.returncode == 2 and args == ('--check',):
        raise Blocked(result.stderr.strip())
    if result.returncode:
        raise RuntimeError(f'{args[0]} exited {result.returncode}: {result.stderr.strip()}')
    return result.stdout.strip()


def _check_request(app, uid):
    response = app.http.get(f'/api/v1/logs/{uid}')
    response.raise_for_status()
    entry, = response.json()['logs']
    assert entry['source'] == uid
    assert (entry['http_method'], entry['api_endpoint']) == ('POST', '/pick')
    if uid != 'fastapi':
        trigger = {'express': 'expressMiddleware', 'fastify': 'fastifyErrorHandler'}
        assert entry['metadata']['trigger'] == trigger[uid]
        assert entry['payload'] == {'items': None}


def run(ctx: Context) -> None:
    node = shutil.which('node')
    if not node:
        raise Blocked('The clients lane requires Node 24 on PATH')
    ctx.note(_node(node, '--check'))
    source, origin = make_origin(ctx)
    pick = runpy.run_path(str(source / 'processor.py'))['pick']
    python = {'python-direct': _direct, 'fastapi': _fastapi, 'raw': _raw}
    javascript = ('express', 'fastify', 'node-direct')

    with Server(ctx) as app:
        for uid in ('python-logging', *python, *javascript):
            url = app.register(uid, origin)
            if uid == 'python-logging':
                report = emit_python(app, uid, source)
            else:
                if uid in python:
                    event = python[uid](url, uid, source, pick)
                    assert event['type'] == 'analysis_complete' and event['user_id'] == uid, event
                    report_id = event['payload']['report_id']
                else:
                    report_id = _node(node, uid, url, source)
                report = app.report(uid)
                assert report_id and report['report_id'] == report_id, uid

            if uid in ('fastapi', 'express', 'fastify'):
                _check_request(app, uid)
            if uid in javascript:
                file, error = 'processor.js', 'TypeError'
            else:
                file, error = 'processor.py', 'IndexError'
                assert report['proposals_count'] == len(report['proposals']) == 1, uid
            assert report['user_id'] == uid and report['report_type'] == 'analysis', uid
            assert (report['source_file'], report['line_number'], report['error_type']) == (file, 2, error), uid
            assert report['root_cause'].startswith('Mock analysis'), uid
            ctx.note(f"{uid}: {error} at {file}:2, stored report {report['report_id']}")
