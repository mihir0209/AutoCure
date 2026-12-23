"""Bounded, single-server ingestion and analysis checks on disposable fixtures."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import json
from pathlib import Path
import re
import runpy
from time import monotonic
import traceback

from httpx import AsyncClient
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosedOK
from websockets.protocol import State

from integration.drill import Drill, LIMITS
from integration.support import Context, Server, git, make_origin
from integration.workflow import _refs, _snapshot


INFO = ('info-a', 'info-b', 'info-c', 'info-d')
MARKERS = {'catalog-a': 'empty-basket-17', 'catalog-b': 'empty-shelf-29'}
LIMIT = LIMITS['workload']
TIMEOUT = 15


async def _parallel(users, operation):
    # Cancel and join the remaining senders if one fails at a barrier or in I/O.
    async with asyncio.TaskGroup() as tasks:
        for uid in users:
            tasks.create_task(operation(uid))


@asynccontextmanager
async def _connections(app, users):
    sockets = {}

    async def open_one(uid):
        sockets[uid] = await connect(app.ws(uid), proxy=None, open_timeout=TIMEOUT, close_timeout=TIMEOUT)

    try:
        async with asyncio.timeout(TIMEOUT):
            await _parallel(users, open_one)
        yield sockets
    finally:
        # Attempt every close, even on partial setup or failure of another close.
        async with asyncio.timeout(TIMEOUT):
            results = await asyncio.gather(*(ws.close() for ws in sockets.values()), return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result


async def _get(http, path, **params):
    async with asyncio.timeout(TIMEOUT):
        response = await http.get(path, params=params)
    assert response.status_code == 200
    return response


async def _read_logs(http, uid):
    # A send can finish before the server drains its input. Only retry a valid
    # prefix, within the same deadline as the sends and health checks.
    while True:
        data = (await _get(http, f'/api/v1/logs/{uid}', limit=100)).json()
        logs, total = data['logs'], data['total_logs']
        assert data['user_id'] == uid and type(total) is int and 0 <= total <= 100
        assert type(logs) is list and len(logs) == total
        for number, entry in enumerate(logs, 1):
            assert type(entry) is dict and entry['user_id'] == uid
            assert entry['level'] == 'INFO' and entry['message'] == f'{uid}:{number}'
        if total == 100:
            return
        await asyncio.sleep(0.05)


async def _info(app, http, drill):
    events = healthy = 0
    probes = []
    start = None
    gate = asyncio.Barrier(len(INFO))
    drill.record('info', events=events, healthy=healthy, health_seconds=probes)

    async def send(uid):
        nonlocal start, events
        for number in range(first, first + 10):
            await gate.wait()
            # Async sends needn't yield. Synchronize each sequence and start the
            # shared clock on the first release, before any sender can write.
            if start is None:
                start = monotonic()
                deadline.reschedule(asyncio.get_running_loop().time() + LIMIT['info_seconds'])
            await sockets[uid].send(json.dumps({'level': 'INFO', 'message': f'{uid}:{number}'}))
            events += 1

    def checkpoint():
        elapsed = monotonic() - start
        facts = dict(events=events, info_seconds=elapsed, healthy=healthy, health_seconds=probes)
        if probes:
            facts['max_health_seconds'] = max(probes)
        drill.record('info', **facts)
        assert elapsed <= LIMIT['info_seconds']

    async with _connections(app, INFO) as sockets:
        try:
            async with asyncio.timeout(None) as deadline:
                for first in range(1, 101, 10):
                    async with asyncio.timeout(TIMEOUT):
                        await _parallel(INFO, send)
                    checkpoint()
                    assert all(ws.state is State.OPEN for ws in sockets.values())
                    before = monotonic()
                    try:
                        async with asyncio.timeout(TIMEOUT):
                            response = await http.get('/health')
                        ok = response.status_code == 200 and response.json()['status'] == 'healthy'
                        healthy += int(ok)
                    finally:
                        probes.append(monotonic() - before)
                        checkpoint()
                    assert ok and probes[-1] <= LIMIT['health_seconds']
                    assert all(ws.state is State.OPEN for ws in sockets.values())
                for uid in INFO:
                    await _read_logs(http, uid)
        finally:
            if start is not None:
                checkpoint()
        assert events == 400 and healthy == len(probes) == 10


def _error_entry(uid, source):
    pick = runpy.run_path(str(source / 'processor.py'))['pick']
    try:
        pick([])
    except IndexError as exc:
        trace = traceback.TracebackException.from_exception(exc, limit=-1)
        frame = trace.stack[-1]
        frame.filename = Path(frame.filename).relative_to(source).as_posix()
        assert (frame.filename, frame.lineno) == ('processor.py', 2)
        return dict(level='ERROR', source=uid, message=f'IndexError: {exc} [{MARKERS[uid]}]',
                    source_file=frame.filename, line_number=frame.lineno, stack_trace=''.join(trace.format()))
    raise AssertionError('Expected IndexError from the empty catalog')


@dataclass(frozen=True)
class _Fixture:
    origin: Path
    checkout: Path
    source_state: tuple
    checkout_refs: dict
    entry: dict

    def verify(self):
        base = self.source_state[0].decode().strip()
        assert _refs(self.origin) == {'refs/heads/main': base}
        assert git(self.origin, 'symbolic-ref', 'HEAD').splitlines() == [b'refs/heads/main']
        assert _snapshot(self.checkout) == self.source_state
        assert _refs(self.checkout) == self.checkout_refs
        urls = git(self.checkout, 'remote', 'get-url', '--all', 'origin').decode().splitlines()
        assert urls == [self.origin.as_uri()]


def _prepare(ctx, app, uid):
    source, origin = make_origin(ctx)
    state = _snapshot(source)
    assert state[1].splitlines() == [b'refs/heads/main'] and not state[3]
    assert _refs(origin) == {'refs/heads/main': state[0].decode().strip()}
    app.register(uid, origin)
    checkout = app.ready(uid)
    fixture = _Fixture(origin, checkout, state, _refs(checkout), _error_entry(uid, source))
    fixture.verify()
    return fixture


async def _verify_report(http, uid, rid, cause):
    listing = (await _get(http, '/api/v1/reports', user_id=uid)).json()
    assert type(listing['total']) is int and listing['total'] == 1
    assert type(listing['reports']) is list and len(listing['reports']) == 1
    path = f'/api/v1/reports/{rid}'
    detail = (await _get(http, path)).json()
    for report in (listing['reports'][0], detail):
        assert report['report_id'] == rid and report['user_id'] == uid and report['report_type'] == 'analysis'
        assert report['root_cause'] == cause and report['error_type'] == 'IndexError'
        assert report['source_file'] == 'processor.py'
        assert type(report['line_number']) is int and report['line_number'] == 2
        assert report['fix_status'] == 'pending' and report['publishing'] is False
        assert report['branch_name'] == report['branch_url'] == report['compare_url'] == ''
        assert type(report['proposals_count']) is int and report['proposals_count'] == 1
        assert report['view_url'] == path + '/view'
    assert detail['publication_blocker'] == '' and type(detail['proposals']) is list
    proposal, = detail['proposals']
    assert proposal['target_file'] == 'processor.py'
    assert type(proposal['line_number']) is int and proposal['line_number'] == 2
    assert proposal['original_code'] == 'return data[0]'
    suggested = proposal['suggested_code']
    assert type(suggested) is str and suggested.strip() not in ('', proposal['original_code'])
    response = await _get(http, path + '/view')
    assert response.headers['content-type'].split(';')[0] == 'text/html'
    html = response.text
    assert cause in html
    for owner, marker in MARKERS.items():
        assert (marker in html) == (owner == uid)


async def _expect_close(ws):
    """The next event must be our own normal close, even with queued frames."""
    try:
        await ws.recv()
    except ConnectionClosedOK as closed:
        assert closed.rcvd_then_sent is False
        return
    raise AssertionError('Unexpected frame after analysis completion')


async def _analysis(app, http, drill, fixtures):
    reports = {}
    causes = {}
    observers = []
    gate = asyncio.Barrier(len(fixtures))
    drill.record('analysis', report_ids=[], routing_verified=False)

    def checkpoint():
        elapsed = monotonic() - start
        drill.record('analysis', report_ids=list(reports.values()), analysis_seconds=elapsed)
        assert elapsed <= LIMIT['analysis_seconds']

    async def submit(uid):
        ws = sockets[uid]
        entry = fixtures[uid].entry
        async with asyncio.timeout(TIMEOUT):
            await gate.wait()
            await ws.send(json.dumps(entry))
        for expected in ('error_received', 'analysis_complete'):
            async with asyncio.timeout(TIMEOUT):
                event = json.loads(await ws.recv())
            assert event['type'] == expected and event['user_id'] == uid
        payload = event['payload']
        rid = payload['report_id']
        assert isinstance(rid, str) and re.fullmatch('[0-9a-f]{12}', rid)
        reports[uid] = rid
        checkpoint()
        assert payload['error_type'] == 'IndexError' and payload['email_sent'] is False
        assert type(payload['fix_proposals_count']) is int and payload['fix_proposals_count'] == 1
        assert payload['root_cause'] == f"Mock analysis of IndexError at processor.py:2. {entry['message']}"
        causes[uid] = payload['root_cause']
        observers.append(asyncio.create_task(_expect_close(ws)))

    try:
        async with _connections(app, fixtures) as sockets:
            start = monotonic()
            try:
                async with asyncio.timeout(LIMIT['analysis_seconds']):
                    await _parallel(fixtures, submit)
                    assert len(set(reports.values())) == len(observers) == 2
                    for uid in fixtures:
                        await _verify_report(http, uid, reports[uid], causes[uid])
                    assert all(ws.state is State.OPEN for ws in sockets.values())
            finally:
                checkpoint()
        # A frame can already be queued when the last HTTP response arrives.
        # Keep both receives active through the bounded closing handshake.
        async with asyncio.timeout(TIMEOUT):
            await asyncio.gather(*observers)
    finally:
        for task in observers:
            task.cancel()
        await asyncio.gather(*observers, return_exceptions=True)
    drill.record('analysis', routing_verified=True)


async def _exercise(app, drill, fixtures):
    http = AsyncClient(base_url=app.url, trust_env=False, timeout=TIMEOUT)
    try:
        await _info(app, http, drill)
        await _analysis(app, http, drill, fixtures)
    finally:
        async with asyncio.timeout(TIMEOUT):
            await http.aclose()


def run(ctx: Context) -> None:
    with Drill(ctx) as drill:
        with Server(ctx) as app:
            fixtures = {uid: _prepare(ctx, app, uid) for uid in MARKERS}
            assert len({case.origin for case in fixtures.values()}) == 2
            assert len({case.checkout for case in fixtures.values()}) == 2
            asyncio.run(_exercise(app, drill, fixtures), loop_factory=asyncio.SelectorEventLoop)
            for uid, case in fixtures.items():
                assert app.ready(uid) == case.checkout
        for case in fixtures.values():
            case.verify()
        ctx.note('Verified 400 ordered INFO events, 10 healthy responses and two independent pending analyses')
        drill.record('complete')
