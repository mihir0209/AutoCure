"""Offline Phase 5 workload: real barriers and evidence, fake sockets, HTTP, server and Git."""

import asyncio
from collections import defaultdict
import json
import math

import httpx
import pytest
from websockets.exceptions import ConnectionClosedOK
from websockets.frames import Close
from websockets.protocol import State

from integration import drill, workload


IDS = {'catalog-a': 'a' * 12, 'catalog-b': 'b' * 12}
MAIN = 'refs/heads/main'
BASE = 'c' * 40
LOG = 'server-123456789abc.log'


class Socket:
    def __init__(self, world, uid):
        self.world = world
        self.uid = uid
        self.state = State.OPEN
        self.replies = iter(('error_received', 'analysis_complete'))
        self.trailing = asyncio.Queue()

    async def send(self, frame):
        w, uid = self.world, self.uid
        entry = json.loads(frame)
        if uid in workload.INFO:
            assert w.open_uids() == set(workload.INFO)
            n = len(w.logs[uid]) + 1
            assert entry == {'level': 'INFO', 'message': f'{uid}:{n}'}
            assert all(len(w.logs[other]) >= n - 1 for other in workload.INFO)
            w.observe(entry['message'])
            w.logs[uid].append(dict(entry, user_id=uid))
        else:
            assert w.open_uids() == set(IDS) and uid not in w.errors
            w.observe(f'send:{uid}')
            w.errors[uid] = entry
            await w.submitted.wait()

    async def recv(self):
        w, uid = self.world, self.uid
        assert set(w.errors) == set(IDS)
        name = next(self.replies, None)
        if name is None:
            frame = await self.trailing.get()
            if frame is None:
                raise ConnectionClosedOK(Close(1000, ''), Close(1000, ''), False)
            return frame
        event = dict(type=name, user_id=uid)
        if name == 'analysis_complete':
            event['payload'] = dict(report_id=IDS[uid], error_type='IndexError', root_cause=w.cause(uid),
                                    fix_proposals_count=1, email_sent=False)
        return json.dumps(w.observe(f'{name}:{uid}', event))

    async def close(self):
        self.state = State.CLOSED
        self.trailing.put_nowait(None)
        self.world.observe(f'close:{self.uid}')


class World:
    url = 'http://127.0.0.1:34567'

    def __init__(self, ctx):
        self.ctx = ctx
        self.clock = 0.0
        self.delays = {}
        self.changes = {}
        self.stopped = False
        self.origins = {}
        self.refs = {}
        self.states = {}
        self.sockets = {}
        self.logs = defaultdict(list)
        self.probes = 0
        self.errors = {}
        self.submitted = asyncio.Barrier(2)
        self.html = []

    def observe(self, step, data=None):
        self.clock += self.delays.get(step, 0)
        if step in self.changes:
            return self.changes[step](data)
        return data

    def __enter__(self):
        self.ctx.note(f'Started server pid=42, log={LOG}')
        return self

    def __exit__(self, *_):
        self.stopped = True
        log = b'pid=42 exit=0 tree_stopped=1\nSELF-HEALING SYSTEM SHUTDOWN COMPLETE\n'
        (self.ctx.artifacts / LOG).write_bytes(self.observe('shutdown', log))

    def make_origin(self, ctx):
        root = ctx.root / f'fixture-{len(self.origins)}'
        origin = root / 'catalog.git'
        root.mkdir()
        (root / 'processor.py').write_bytes(b'def pick(data):\n    return data[0]\n')
        self.refs[origin] = {MAIN: BASE}
        self.states[root] = (BASE.encode() + b'\n', b'refs/heads/main\n', b'index', b'', b'contents')
        return root, origin

    def register(self, uid, origin):
        assert uid not in self.origins and origin not in self.origins.values()
        self.origins[uid] = origin
        checkout = self.ready(uid)
        self.refs[checkout] = {MAIN: BASE, 'refs/remotes/origin/main': BASE}
        self.states[checkout] = self.states[origin.parent]
        return self.ws(uid)

    def ready(self, uid):
        return self.origins[uid].parent / 'checkout'

    def git(self, path, *args):
        if args == ('symbolic-ref', 'HEAD'):
            assert path in self.origins.values()
            return self.observe('origin-head', b'refs/heads/main\n')
        assert args == ('remote', 'get-url', '--all', 'origin')
        return (self.observe('remote', path.parent / 'catalog.git').as_uri() + '\n').encode()

    def ws(self, uid):
        return f'ws://127.0.0.1:34567/ws/logs/{uid}'

    async def connect(self, url, *, proxy, open_timeout, close_timeout):
        uid = url.rsplit('/', 1)[1]
        assert self.ws(uid) == url and uid not in self.sockets and proxy is None
        assert 0 < open_timeout <= 15 and 0 < close_timeout <= 15
        self.observe(f'open:{uid}')
        self.sockets[uid] = Socket(self, uid)
        return self.sockets[uid]

    def open_uids(self):
        return {uid for uid, ws in self.sockets.items() if ws.state is State.OPEN}

    def cause(self, uid):
        return f"Mock analysis of IndexError at processor.py:2. {self.errors[uid]['message']}"

    def report(self, uid):
        return dict(user_id=uid, report_id=IDS[uid], report_type='analysis', error_type='IndexError',
                    source_file='processor.py', line_number=2, root_cause=self.cause(uid),
                    fix_status='pending', publishing=False, branch_name='', branch_url='', compare_url='',
                    proposals_count=1, view_url=f'/api/v1/reports/{IDS[uid]}/view')

    def http(self, request):
        path, params = request.url.path, dict(request.url.params)
        assert request.method == 'GET' and str(request.url).startswith(self.url + '/')
        if path == '/health':
            self.probes += 1
            assert self.open_uids() == set(workload.INFO)
            assert all(len(self.logs[uid]) == 10 * self.probes for uid in workload.INFO)
            return self.observe(f'health:{self.probes}', httpx.Response(200, json={'status': 'healthy'}))
        if path.startswith('/api/v1/logs/'):
            uid = path.split('/')[-1]
            assert params == {'limit': '100'} and self.probes == 10
            data = dict(user_id=uid, total_logs=len(self.logs[uid]), logs=self.logs[uid])
            return httpx.Response(200, json=self.observe(f'logs:{uid}', data))
        if path == '/api/v1/reports':
            uid = params['user_id']
            data = {'total': 1, 'reports': [self.report(uid)]}
            return httpx.Response(200, json=self.observe(f'list:{uid}', data))
        uid, = [uid for uid, rid in IDS.items() if path.startswith(f'/api/v1/reports/{rid}')]
        if path.endswith('/view'):
            self.html.append(uid)
            html = f'<html>{self.cause(uid)}</html>'
            return httpx.Response(200, html=self.observe(f'html:{uid}', html))
        proposal = dict(target_file='processor.py', line_number=2, original_code='return data[0]',
                        suggested_code='return data[0] if data else None')
        detail = dict(self.report(uid), publication_blocker='', proposals=[proposal])
        return httpx.Response(200, json=self.observe(f'detail:{uid}', detail))

    def client(self, *, base_url, trust_env, timeout):
        assert base_url == self.url and not trust_env and 0 < timeout <= 15
        return httpx.AsyncClient(base_url=base_url, trust_env=False, transport=httpx.MockTransport(self.http))

    def result(self):
        assert self.stopped and not self.open_uids()
        return drill.read_record(self.ctx.artifacts / 'workload.json')

    def failure(self, stage, exc=AssertionError):
        with pytest.raises(exc):
            workload.run(self.ctx)
        data = self.result()
        assert data['status'] == 'failed' and data['stage'] == stage
        assert data['stages'][-1] == stage
        return data['facts']


@pytest.fixture
def world(tmp_path, monkeypatch):
    ctx = drill.DrillContext(tmp_path / 'scratch', tmp_path / 'artifacts', 'workload')
    ctx.root.mkdir()
    ctx.artifacts.mkdir()
    w = World(ctx)
    monkeypatch.setattr(workload, 'Server', lambda ctx: w)
    monkeypatch.setattr(workload, 'make_origin', w.make_origin)
    monkeypatch.setattr(workload, '_refs', lambda p: w.refs[p].copy())
    monkeypatch.setattr(workload, '_snapshot', w.states.__getitem__)
    monkeypatch.setattr(workload, 'git', w.git)
    monkeypatch.setattr(workload, 'connect', w.connect)
    monkeypatch.setattr(workload, 'AsyncClient', w.client)
    monkeypatch.setattr(workload, 'monotonic', lambda: w.clock)
    return w


def test_paced_delivery_full_deadlines_and_shutdown(world, monkeypatch):
    checkpoints = []
    write = drill._write_report

    def remember(path, data):
        write(path, data)
        checkpoints.append(drill.read_record(path))

    monkeypatch.setattr(drill, '_write_report', remember)
    # Setup time is excluded. Both first sends and last reads are included.
    world.delays = {'open:info-a': 60, 'info-a:1': 2, 'health:1': 0.125, 'health:2': 5,
                    'logs:info-d': 22.875, 'send:catalog-b': 3, 'html:catalog-b': 42}
    assert workload.run(world.ctx) is None
    saved = world.result()
    assert saved['status'] == 'passed' and saved['stages'] == ['prepare', 'info', 'analysis', 'complete']
    assert saved['limits'] == {'health_seconds': 5, 'info_seconds': 30, 'analysis_seconds': 45}
    facts = saved['facts']
    assert facts['events'] == 400 and facts['info_seconds'] == 30 and facts['analysis_seconds'] == 45
    assert facts['health_seconds'] == [0.125, 5] + [0] * 8 and facts['max_health_seconds'] == 5
    assert facts['healthy'] == world.probes == 10 and facts['routing_verified'] is True
    assert set(facts['report_ids']) == set(IDS.values()) and set(world.html) == set(IDS)
    assert len(world.logs) == 4 and len(world.sockets) == 6 and len(world.origins) == 2
    for uid, entry in world.errors.items():
        assert entry['level'] == 'ERROR' and entry['source'] == uid
        assert entry['source_file'] == 'processor.py' and entry['line_number'] == 2
        assert 'File "processor.py", line 2, in pick' in entry['stack_trace']
        assert entry['stack_trace'].endswith('IndexError: list index out of range\n')
        assert workload.MARKERS[uid] in entry['message']
    updates = [r['facts'] for r in checkpoints if r['stage'] == 'info']
    for n in range(1, 11):
        counts = [len(f['health_seconds']) for f in updates if f['events'] == n * 40]
        assert counts[:2] == [n - 1, n]


@pytest.mark.parametrize('change', [
    lambda data: dict(data, total_logs=101),
    lambda data: dict(data, total_logs=100.0),
    lambda data: dict(data, user_id='info-b'),
    lambda data: dict(data, logs=data['logs'][:-1]),
    lambda data: dict(data, logs=data['logs'][:1] + data['logs'][:-1]),
    lambda data: dict(data, logs=data['logs'][::-1]),
    lambda data: dict(data, logs=[dict(data['logs'][0], level='ERROR')] + data['logs'][1:]),
    lambda data: dict(data, logs=[dict(data['logs'][0], user_id='info-b')] + data['logs'][1:]),
    lambda data: dict(data, logs=[dict(data['logs'][0], message='info-b:1')] + data['logs'][1:]),
    lambda data: dict(data, logs=[None] + data['logs'][1:]),
], ids=['extra', 'float-total', 'service', 'missing', 'duplicate', 'order', 'level', 'owner', 'mixed', 'entry-type'])
def test_info_rejects_inexact_log_stream(world, change):
    world.changes['logs:info-a'] = change
    world.delays['logs:info-a'] = 0.25
    facts = world.failure('info')
    assert facts['info_seconds'] == 0.25 and facts['events'] == 400 and not world.errors


def test_short_prefix_waits_for_delivery(world):
    def prefix(data):
        del world.changes['logs:info-d']
        return dict(data, logs=data['logs'][:99], total_logs=99)

    world.changes['logs:info-d'] = prefix
    world.delays['logs:info-d'] = 1
    workload.run(world.ctx)
    assert world.result()['facts']['info_seconds'] == 2


def test_permanently_missing_event_exhausts_original_deadline(world, monkeypatch):
    # Advance both timeout scheduling and observed time, without a 30s test wait.
    class ClockLoop(asyncio.SelectorEventLoop):
        def time(self):
            return super().time() + world.clock

    monkeypatch.setattr(asyncio, 'SelectorEventLoop', ClockLoop)
    world.delays['logs:info-d'] = 31
    world.changes['logs:info-d'] = lambda data: dict(data, logs=data['logs'][:-1], total_logs=99)
    facts = world.failure('info')
    assert facts['info_seconds'] == 31 and facts['events'] == 400 and not world.errors


def fail(_):
    raise TimeoutError('synthetic private marker')


@pytest.mark.parametrize('response,exc', [
    (lambda _: httpx.Response(200, json={'status': 'down'}), AssertionError),
    (lambda _: httpx.Response(201, json={'status': 'healthy'}), AssertionError),
    (lambda _: httpx.Response(503, json={'status': 'healthy'}), AssertionError),
    (lambda _: httpx.Response(200, text='broken'), ValueError),
    (fail, TimeoutError),
])
def test_fast_failed_probe_retains_real_counts_and_duration(world, response, exc):
    world.changes['health:3'] = response
    world.delays['health:3'] = 0.0625
    facts = world.failure('info', exc)
    assert facts['events'] == 120 and facts['healthy'] == 2 and world.probes == 3
    assert facts['health_seconds'] == [0, 0, 0.0625] and facts['max_health_seconds'] == 0.0625
    assert facts['info_seconds'] == 0.0625 and 'private marker' not in json.dumps(world.result())


@pytest.mark.parametrize('step,field,limit', [
    ('health:10', 'max_health_seconds', 5),
    ('info-a:1', 'info_seconds', 30),
    ('logs:info-d', 'info_seconds', 30),
    ('analysis_complete:catalog-b', 'analysis_seconds', 45),
    ('html:catalog-b', 'analysis_seconds', 45),
])
def test_first_unacceptable_duration_is_recorded_without_rounding(world, step, field, limit):
    over = math.nextafter(float(limit), math.inf)
    world.delays[step] = over
    facts = world.failure('analysis' if limit == 45 else 'info')
    assert facts[field] == over
    if limit == 5:
        assert facts['health_seconds'][-1] == over and facts['healthy'] == 10
    if step == 'html:catalog-b':
        assert len(facts['report_ids']) == 2 and facts['routing_verified'] is False


@pytest.mark.parametrize('step,change', [
    ('error_received:catalog-a', lambda event: dict(event, user_id='catalog-b')),
    ('error_received:catalog-a', lambda event: dict(event, type='analysis_complete')),
    ('analysis_complete:catalog-a', lambda event: dict(event, user_id='catalog-b')),
    ('analysis_complete:catalog-a', lambda event: dict(event, type='error_received')),
    ('analysis_complete:catalog-a', lambda e: dict(e, payload=dict(e['payload'], report_id='private marker'))),
    ('analysis_complete:catalog-a', lambda e: dict(e, payload=dict(e['payload'], root_cause='wrong'))),
])
def test_replies_must_match_their_connection_and_order(world, step, change):
    world.changes[step] = change
    facts = world.failure('analysis', ExceptionGroup)
    assert facts['routing_verified'] is False and 'private marker' not in json.dumps(facts)


@pytest.mark.parametrize('destination', IDS)
@pytest.mark.parametrize('sender', IDS)
@pytest.mark.parametrize('step', ['list:catalog-a', 'html:catalog-b'])
def test_trailing_duplicate_or_misrouted_completion_fails(world, destination, sender, step):
    def deliver(result):
        frame = dict(type='analysis_complete', user_id=sender, payload=dict(report_id=IDS[sender],
                     error_type='IndexError', root_cause=world.cause(sender), fix_proposals_count=1, email_sent=False))
        world.sockets[destination].trailing.put_nowait(json.dumps(frame))
        return result

    world.changes[step] = deliver
    facts = world.failure('analysis')
    assert set(facts['report_ids']) == set(IDS.values()) and facts['routing_verified'] is False


@pytest.mark.parametrize('step,change', [
    ('analysis_complete:catalog-b', lambda e: dict(e, payload=dict(e['payload'], report_id=IDS['catalog-a']))),
    ('list:catalog-a', lambda d: dict(d, total=2)),
    ('list:catalog-a', lambda d: dict(d, reports=d['reports'] * 2)),
    ('list:catalog-a', lambda d: dict(d, reports=[dict(d['reports'][0], report_id=IDS['catalog-b'])])),
    ('detail:catalog-b', lambda d: dict(d, report_id=IDS['catalog-a'])),
    ('detail:catalog-b', lambda d: dict(d, user_id='catalog-a')),
    ('detail:catalog-b', lambda d: dict(d, root_cause='Mock analysis of IndexError')),
    ('detail:catalog-b', lambda d: dict(d, report_type='review')),
    ('detail:catalog-b', lambda d: dict(d, fix_status='pushed')),
    ('detail:catalog-b', lambda d: dict(d, publishing=True)),
    ('detail:catalog-b', lambda d: dict(d, branch_name='unexpected')),
    ('detail:catalog-b', lambda d: dict(d, proposals_count=True)),
    ('detail:catalog-b', lambda d: dict(d, proposals_count=0, proposals=[])),
    ('html:catalog-a', lambda _: '<html>Mock analysis IndexError</html>'),
    ('html:catalog-b', lambda html: html.replace(workload.MARKERS['catalog-b'], workload.MARKERS['catalog-a'])),
    ('html:catalog-a', lambda html: html + workload.MARKERS['catalog-b']),
])
def test_each_pending_report_and_html_must_match_one_completion(world, step, change):
    world.changes[step] = change
    facts = world.failure('analysis')
    assert len(facts['report_ids']) == 2 and facts['routing_verified'] is False


@pytest.mark.parametrize('change', ['main', 'new-branch', 'origin-head', 'checkout', 'local-ref', 'remote'])
def test_changed_git_state_fails_even_at_shutdown(world, change):
    def alter(log):
        origin, checkout = world.origins['catalog-b'], world.ready('catalog-b')
        if change == 'main':
            world.refs[origin][MAIN] = 'd' * 40
        elif change == 'new-branch':
            world.refs[origin]['refs/heads/other'] = BASE
        elif change == 'origin-head':
            world.changes['origin-head'] = lambda _: b'refs/heads/other\n'
        elif change == 'checkout':
            world.states[checkout] = (*world.states[checkout][:-1], b'changed file')
        elif change == 'local-ref':
            world.refs[checkout]['refs/heads/other'] = BASE
        else:
            world.changes['remote'] = lambda _: world.origins['catalog-a']
        return log

    world.changes['shutdown'] = alter
    assert world.failure('analysis')['routing_verified'] is True


def test_send_failure_records_partial_group_and_cancels_peers(world):
    world.changes['info-b:16'] = fail
    world.delays['info-b:16'] = 2
    facts = world.failure('info', ExceptionGroup)
    assert 60 <= facts['events'] < 64 and facts['events'] == sum(map(len, world.logs.values()))
    assert facts['healthy'] == 1 and facts['info_seconds'] == 2


def test_second_completion_failure_retains_first_report_and_elapsed_time(world, monkeypatch):
    first = []
    recv = Socket.recv

    async def lose_second(ws):
        frame = await recv(ws)
        if json.loads(frame)['type'] == 'analysis_complete':
            if first:
                world.clock += 2.5
                raise TimeoutError
            first.append(IDS[ws.uid])
        return frame

    monkeypatch.setattr(Socket, 'recv', lose_second)
    facts = world.failure('analysis', ExceptionGroup)
    assert len(first) == 1 and facts['report_ids'] == first and facts['analysis_seconds'] == 2.5
    assert facts['routing_verified'] is False


@pytest.mark.parametrize('step,stage,exc', [
    ('open:info-d', 'info', ExceptionGroup),
    ('close:info-a', 'info', TimeoutError),
    ('open:catalog-b', 'analysis', ExceptionGroup),
    ('shutdown', 'analysis', TimeoutError),
])
def test_failed_setup_or_shutdown_closes_every_open_socket(world, step, stage, exc):
    world.changes[step] = fail
    world.failure(stage, exc)
    assert world.sockets


def test_stalled_close_is_bounded_and_peers_still_close(world, monkeypatch):
    close = Socket.close
    cancelled = []

    async def stall(ws):
        try:
            if ws.uid == 'info-a':
                await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(ws.uid)
            raise
        finally:
            await close(ws)

    monkeypatch.setattr(Socket, 'close', stall)
    monkeypatch.setattr(workload, 'TIMEOUT', 0.1)
    world.changes['open:info-d'] = fail
    world.failure('info', TimeoutError)
    assert cancelled == ['info-a'] and len(world.sockets) == 3


def test_uncertified_shutdown_prevents_a_pass(world):
    world.changes['shutdown'] = lambda log: log.splitlines(keepends=True)[0]
    assert world.failure('complete', ValueError)['events'] == 400
