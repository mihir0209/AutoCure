"""H11 cross-worker live socket ownership and durable Redis log buffers."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from database.redis_service import RedisService
from distributed import (
    LIVE_CONNECTION_KEY_PREFIX, LIVE_CONNECTION_TTL_SECONDS,
    claim_live_connection, live_connection_key, release_live_connection,
    renew_live_connection, restore_live_connection,
)
from utils import cache as cache_module
from utils.models import LogEntry, UserRegistration


class FakeAsyncRedis:
    """Minimal async Redis subset for H11 helpers, lists and snapshot scans."""

    def __init__(self):
        self.data = {}
        self.ttls = {}
        self.lists = {}
        self.published = []
        self.eval_error = None
        self.get_error = None

    async def eval(self, script, numkeys, key, *args):
        if self.eval_error:
            raise self.eval_error
        if "psetex" in script:
            claimed, previous, pttl = args[0], args[1], int(args[2])
            if self.data.get(key) != claimed:
                return 0
            if previous and pttl > 0:
                self.data[key] = previous
                self.ttls[key] = pttl
            else:
                self.data.pop(key, None)
                self.ttls.pop(key, None)
            return 1
        if "pttl" in script:
            previous = self.data.get(key)
            pttl = self.ttls.get(key, -2) if previous is not None else -2
            self.data[key] = args[0]
            self.ttls[key] = int(args[1]) * 1000
            return [previous, pttl]
        if "expire" in script:
            value, ttl = args[0], int(args[1])
            if self.data.get(key) != value or key not in self.data:
                return 0
            self.ttls[key] = ttl * 1000
            return 1
        if "del" in script:
            if self.data.get(key) == args[0]:
                self.data.pop(key, None)
                self.ttls.pop(key, None)
                return 1
            return 0
        raise AssertionError(f"Unhandled eval script: {script}")

    async def publish(self, channel, data):
        self.published.append((channel, json.loads(data)))
        return 1

    async def scan_iter(self, match=None, count=None):
        prefix = match[:-1] if match and match.endswith("*") else match
        for key in list(self.data):
            if prefix is None or key.startswith(prefix):
                yield key

    async def get(self, key):
        if self.get_error:
            raise self.get_error
        return self.data.get(key)

    async def exists(self, key):
        return 1 if key in self.data else 0

    async def delete(self, *keys):
        count = 0
        for key in keys:
            if key in self.data:
                self.data.pop(key, None)
                self.ttls.pop(key, None)
                count += 1
            if key in self.lists:
                self.lists.pop(key, None)
                count += 1
        return count

    def pipeline(self):
        return FakePipeline(self)

    async def lrange(self, key, start, end):
        items = list(self.lists.get(key, []))
        length = len(items)
        if start < 0:
            start = max(0, length + start)
        if end < 0:
            end = length + end
        if start > end or start >= length:
            return []
        return items[start:end + 1]


class FakePipeline:
    def __init__(self, redis):
        self.redis = redis
        self.ops = []

    def rpush(self, key, value):
        self.ops.append(("rpush", key, value))
        return self

    def ltrim(self, key, start, end):
        self.ops.append(("ltrim", key, start, end))
        return self

    async def execute(self):
        results = []
        for op in self.ops:
            if op[0] == "rpush":
                _, key, value = op
                self.redis.lists.setdefault(key, []).append(value)
                results.append(len(self.redis.lists[key]))
            elif op[0] == "ltrim":
                _, key, start, end = op
                items = self.redis.lists.get(key, [])
                length = len(items)
                if start < 0:
                    start = max(0, length + start)
                if end < 0:
                    end = length + end
                self.redis.lists[key] = items[start:end + 1] if start <= end else []
                results.append(True)
        return results


class FakeSocket:
    def __init__(self):
        self.accepted = False
        self.closed = []
        self.sent = []

    async def accept(self):
        self.accepted = True

    async def close(self, code=1000):
        self.closed.append(code)

    async def send_json(self, data):
        self.sent.append(data)


@pytest.fixture
def redis_env(monkeypatch):
    import main
    fake = FakeAsyncRedis()
    service = RedisService()
    service.redis = fake
    service._initialized = True
    monkeypatch.setattr(main, '_active_redis', lambda: fake)
    monkeypatch.setattr(cache_module, '_redis', lambda: service)
    return main, fake, service


def _add_registration(main, uid, owner='admin'):
    reg = UserRegistration(
        user_id=uid, repo_url='https://github.com/example/h11',
        base_branch='main', created_at='2026-04-01T10:00:00+00:00')
    main.user_registrations[uid] = reg
    main._registration_owners[uid] = owner
    return reg


def _cleanup_registration(main, uid):
    main.user_registrations.pop(uid, None)
    main._registration_owners.pop(uid, None)
    main.user_repos.pop(uid, None)
    main.manager.log_buffers.pop(uid, None)
    main.manager._has_errors.pop(uid, None)
    main.manager._log_write_failed.pop(uid, None)
    main.manager.websockets.pop(uid, None)
    main.manager.active_connections.pop(uid, None)


@pytest.mark.asyncio
async def test_live_connection_helpers_claim_restore_renew_release():
    redis = FakeAsyncRedis()
    prev, pttl = await claim_live_connection(redis, 'svc-a', 'v1', 60)
    assert prev is None and pttl == -2
    key = live_connection_key('svc-a')
    assert redis.data[key] == 'v1' and redis.ttls[key] == 60000

    prev, pttl = await claim_live_connection(redis, 'svc-a', 'v2', 60)
    assert prev == 'v1' and 59000 <= pttl <= 60000
    assert redis.data[key] == 'v2'

    # Stale claimant restore cannot touch a newer owner's value.
    assert await restore_live_connection(redis, 'svc-a', 'v1', 'old', 5000) is False
    assert redis.data[key] == 'v2'
    # Current claimant rollback restores previous value with remaining TTL.
    assert await restore_live_connection(redis, 'svc-a', 'v2', 'v1', 12345) is True
    assert redis.data[key] == 'v1' and redis.ttls[key] == 12345

    # Invalid prior values/TTL types delete only the current claimed value.
    for previous, ttl_ms in (
            (None, 1000), ('v1', 0), ('v1', -1), ('v1', None),
            ('v1', '5000'), ('v1', True), ('v1', 5.0)):
        claimed_previous, claimed_pttl = await claim_live_connection(
            redis, 'svc-a', 'claim', 60)
        assert claimed_previous == 'v1' and claimed_pttl > 0
        assert await restore_live_connection(
            redis, 'svc-a', 'claim', previous, ttl_ms) is True
        assert key not in redis.data
        await claim_live_connection(redis, 'svc-a', 'v1', 60)

    assert await renew_live_connection(redis, 'svc-a', 'other', 30) is False
    assert await renew_live_connection(redis, 'svc-a', 'v1', 30) is True
    assert redis.ttls[key] == 30000
    assert await release_live_connection(redis, 'svc-a', 'other') is False
    assert await release_live_connection(redis, 'svc-a', 'v1') is True
    assert key not in redis.data

    redis.eval_error = RuntimeError('down')
    with pytest.raises(RuntimeError):
        await claim_live_connection(redis, 'svc-b', 'v', 10)
    with pytest.raises(RuntimeError):
        await renew_live_connection(redis, 'svc-b', 'v', 10)
    with pytest.raises(RuntimeError):
        await release_live_connection(redis, 'svc-b', 'v')
    with pytest.raises(RuntimeError):
        await restore_live_connection(redis, 'svc-b', 'v', None, None)


def test_connection_id_validation_and_snapshot_validation(redis_env):
    main, fake, service = redis_env
    manager = main.ConnectionManager()
    sock = FakeSocket()
    with pytest.raises(ValueError):
        manager.register_connection(sock, 'svc', connection_id='x' * 65)
    with pytest.raises(ValueError):
        manager.register_connection(sock, 'svc', connection_id='')
    manager.register_connection(sock, 'svc', connection_id='valid-cid')
    # Invalid/oversized/mismatched snapshot values are skipped.
    prefix = LIVE_CONNECTION_KEY_PREFIX
    fake.data[prefix + 'valid'] = json.dumps({
        'connection_id': 'cid', 'worker': 'w', 'user_id': 'valid',
        'connected_at': '2026-01-01T00:00:00+00:00'})
    fake.data[prefix + 'bad-json'] = '{bad'
    fake.data[prefix + 'oversized'] = 'x' * 2000
    fake.data[prefix + 'mismatch'] = json.dumps({
        'connection_id': 'cid', 'worker': 'w', 'user_id': 'other',
        'connected_at': '2026-01-01T00:00:00+00:00'})
    fake.data[prefix + 'overlong-fields'] = json.dumps({
        'connection_id': 'c' * 65, 'worker': 'w', 'user_id': 'overlong-fields',
        'connected_at': '2026-01-01T00:00:00+00:00'})
    fake.data[prefix + 'bad id'] = json.dumps({
        'connection_id': 'cid', 'worker': 'w', 'user_id': 'bad id',
        'connected_at': '2026-01-01T00:00:00+00:00'})
    snapshot = asyncio.run(manager.connection_snapshot())
    assert 'valid' in snapshot and 'bad-json' not in snapshot
    assert 'oversized' not in snapshot and 'mismatch' not in snapshot
    assert 'overlong-fields' not in snapshot and 'bad id' not in snapshot
    fake.get_error = RuntimeError('read failure')
    fallback = asyncio.run(manager.connection_snapshot())
    assert set(fallback) == {'svc'}
    assert fallback['svc']['connection_id'] == 'valid-cid'


@pytest.mark.asyncio
async def test_live_claim_replacement_remote_close_heartbeat_and_release(redis_env, monkeypatch):
    main, fake, service = redis_env
    monkeypatch.setattr(main.config, 'workers', 2)
    manager = main.ConnectionManager()
    other_manager = main.ConnectionManager()
    events1, events2 = [], []
    monkeypatch.setattr(manager, '_publish', lambda kind, payload: events1.append((kind, payload)))
    monkeypatch.setattr(other_manager, '_publish', lambda kind, payload: events2.append((kind, payload)))
    ws1, ws2 = FakeSocket(), FakeSocket()
    manager.register_connection(ws1, 'live-svc', connection_id='cid-1')
    manager.add_log('live-svc', LogEntry(level='INFO', user_id='live-svc', message='keep'))
    assert await manager.claim_live_socket(ws1, 'live-svc', 'cid-1') is True
    assert manager.live_claims[ws1][0] == 'live-svc'

    other_manager.register_connection(ws2, 'live-svc', connection_id='cid-2')
    assert await other_manager.claim_live_socket(ws2, 'live-svc', 'cid-2') is True
    assert events2 == [('close_service_connection', {
        'user_id': 'live-svc', 'connection_id': 'cid-1'})]

    # Remote replacement closes matching old socket code 1000, preserves buffers,
    # suppresses dashboard disconnection broadcast.
    monkeypatch.setattr(main, 'manager', manager)
    broadcast = AsyncMock()
    monkeypatch.setattr(manager, 'broadcast_dashboard', broadcast)
    await main._apply_remote_event('close_service_connection', {
        'user_id': 'live-svc', 'connection_id': 'cid-1'})
    assert ws1.closed == [1000]
    assert 'live-svc' not in manager.websockets
    assert manager.log_buffers['live-svc']
    assert broadcast.await_count == 0
    # Stale/malformed event cannot close a newer local socket.
    new_ws = FakeSocket()
    manager.register_connection(new_ws, 'live-svc', connection_id='cid-3')
    assert await manager.claim_live_socket(new_ws, 'live-svc', 'cid-3') is True
    await main._apply_remote_event('close_service_connection', {
        'user_id': 'live-svc', 'connection_id': 'cid-1'})
    assert new_ws.closed == []
    await main._apply_remote_event('close_service_connection', {'user_id': 5})
    await main._apply_remote_event('close_service_connection', {
        'user_id': 'live-svc', 'connection_id': 'x' * 65})
    assert new_ws.closed == []

    # Heartbeat renews; lost lease closes 1000; one error does not skip others.
    fake.data[live_connection_key('live-svc')] = 'other-owner'
    await manager.renew_live_claims(fake)
    assert any(code == 1000 for code in new_ws.closed)
    assert 'live-svc' not in manager.websockets
    assert manager.log_buffers['live-svc']

    # Error on first renewal does not skip renewing second claim.
    s1, s2 = FakeSocket(), FakeSocket()
    manager.register_connection(s1, 'svc-one', connection_id='one')
    manager.register_connection(s2, 'svc-two', connection_id='two')
    assert await manager.claim_live_socket(s1, 'svc-one', 'one') is True
    assert await manager.claim_live_socket(s2, 'svc-two', 'two') is True
    calls = []

    async def flaky_renew(redis, service_id, value, ttl):
        calls.append(service_id)
        if service_id == 'svc-one':
            raise RuntimeError('one failed')
        return True

    monkeypatch.setattr(main, 'renew_live_connection', flaky_renew)
    await manager.renew_live_claims(fake)
    assert calls == ['svc-one', 'svc-two']
    assert manager.live_claims[s1] and manager.live_claims[s2]

    # Normal disconnect captures/schedules release before stale checks;
    # stale socket release cannot remove a newer owner's key.
    manager.disconnect('svc-one', s1)
    assert s1 not in manager.live_claims
    await manager.drain_pending_claim_releases(fake)
    assert live_connection_key('svc-one') not in fake.data
    old_ws = FakeSocket()
    other_manager.register_connection(old_ws, 'svc-two', connection_id='old')
    # Claim new owner on svc-two and then disconnect a stale local socket.
    new_owner_ws = FakeSocket()
    manager.register_connection(new_owner_ws, 'svc-two', connection_id='new')
    assert await manager.claim_live_socket(new_owner_ws, 'svc-two', 'new') is True
    value_before = fake.data[live_connection_key('svc-two')]
    manager.disconnect('svc-two', s2)  # stale socket for svc-two
    await manager.drain_pending_claim_releases(fake)
    assert fake.data[live_connection_key('svc-two')] == value_before


@pytest.mark.asyncio
async def test_post_claim_guard_rolls_back_and_claim_failure_fallbacks(redis_env, monkeypatch):
    main, fake, service = redis_env
    manager = main.ConnectionManager()
    ws = FakeSocket()
    manager.register_connection(ws, 'guard-svc', connection_id='cid-a')
    original_claim = main.claim_live_connection

    # Simulate Redis claim returning an old owner while a newer local/remote
    # owner wins before claim_live_socket resumes: rollback must not erase it.
    async def slow_claim_replace(redis, service_id, value, ttl):
        fake.data[live_connection_key(service_id)] = value
        replacement = FakeSocket()
        manager.register_connection(replacement, 'guard-svc',
                                    connection_id='cid-b')
        fake.data[live_connection_key(service_id)] = 'newer-owner-value'
        return 'old-owner-value', 12345
    monkeypatch.setattr(main, 'claim_live_connection', slow_claim_replace)
    assert await manager.claim_live_socket(ws, 'guard-svc', 'cid-a') is False
    assert fake.data[live_connection_key('guard-svc')] == 'newer-owner-value'
    assert not manager.live_claims

    # Stale claim still current in Redis restores the prior owner value/TTL.
    ws_restore = FakeSocket()
    restore_manager = main.ConnectionManager()
    restore_manager.register_connection(
        ws_restore, 'restore-svc', connection_id='cid-r')

    async def slow_claim_restore(redis, service_id, value, ttl):
        fake.data[live_connection_key(service_id)] = value
        fake.ttls[live_connection_key(service_id)] = 1000
        replacement = FakeSocket()
        restore_manager.register_connection(
            replacement, 'restore-svc', connection_id='cid-r2')
        return 'prior-value', 5555
    monkeypatch.setattr(main, 'claim_live_connection', slow_claim_restore)
    assert await restore_manager.claim_live_socket(
        ws_restore, 'restore-svc', 'cid-r') is False
    assert fake.data[live_connection_key('restore-svc')] == 'prior-value'
    assert fake.ttls[live_connection_key('restore-svc')] == 5555

    # Workers > 1 fail closed with 1011 and no events; missing Redis also fails.
    monkeypatch.setattr(main.config, 'workers', 2)
    events = []
    fail_manager = main.ConnectionManager()
    monkeypatch.setattr(fail_manager, '_publish',
                        lambda kind, payload: events.append((kind, payload)))
    ws2 = FakeSocket()
    fail_manager.register_connection(ws2, 'fail-svc', connection_id='cid-f')
    monkeypatch.setattr(main, 'claim_live_connection', original_claim)
    fake.eval_error = RuntimeError('redis down')
    assert await fail_manager.claim_live_socket(ws2, 'fail-svc', 'cid-f') is False
    assert ws2.closed == [1011]
    assert 'fail-svc' not in fail_manager.websockets
    assert events == []
    fake.eval_error = None

    # Workers == 1 continues local and snapshot/API still shows unclaimed socket.
    monkeypatch.setattr(main.config, 'workers', 1)
    ws3 = FakeSocket()
    fail_manager.register_connection(ws3, 'local-svc', connection_id='cid-l')
    fake.eval_error = RuntimeError('redis down')
    assert await fail_manager.claim_live_socket(ws3, 'local-svc', 'cid-l') is True
    assert fail_manager.websockets['local-svc'] is ws3
    fake.eval_error = None
    snapshot = await fail_manager.connection_snapshot()
    assert snapshot['local-svc']['connection_id'] == 'cid-l'

    # Missing Redis with workers > 1 also fails closed.
    monkeypatch.setattr(main.config, 'workers', 2)
    monkeypatch.setattr(main, '_active_redis', lambda: None)
    ws4 = FakeSocket()
    fail_manager.register_connection(ws4, 'none-svc', connection_id='cid-n')
    assert await fail_manager.claim_live_socket(ws4, 'none-svc', 'cid-n') is False
    assert ws4.closed == [1011]


@pytest.mark.asyncio
async def test_trusted_local_connect_and_claim_flow(redis_env):
    main, fake, service = redis_env
    manager = main.ConnectionManager()
    ws = FakeSocket()
    previous, connection_id = await manager.connect(
        ws, 'local-claim', connection_id='trusted-cid')
    assert previous is None and connection_id == 'trusted-cid'
    assert ws.accepted is True
    assert await manager.claim_live_socket(ws, 'local-claim', 'trusted-cid') is True
    assert fake.data[live_connection_key('local-claim')]


@pytest.mark.asyncio
async def test_durable_logs_append_read_trim_order_and_remote_events(redis_env, monkeypatch):
    main, fake, service = redis_env
    manager = main.ConnectionManager()
    other = main.ConnectionManager()
    for idx in range(3):
        manager.add_log('svc-log', LogEntry(
            level='ERROR' if idx == 1 else 'INFO',
            user_id='svc-log', message=f'msg-{idx}',
            payload={'index': idx},
        ))
    # Immediate post-send read must await pending ordered writes.
    logs = await manager.get_service_logs('svc-log')
    assert [item.message for item in logs] == ['msg-0', 'msg-1', 'msg-2']
    assert logs[1].payload == {'index': 1}
    raw = fake.lists['autocure:logs:svc-log']
    assert len(raw) == 3
    assert json.loads(raw[0])['message'] == 'msg-0'
    assert json.loads(raw[-1])['message'] == 'msg-2'
    assert await manager.has_service_errors('svc-log') is True

    # Remote log event updates local mirror only (no duplicate Redis write).
    monkeypatch.setattr(main, 'manager', other)
    await main._apply_remote_event('log', {
        'user_id': 'svc-log', 'entry': logs[0].model_dump(mode='json')})
    assert len(fake.lists['autocure:logs:svc-log']) == 3
    assert [item.message for item in other.log_buffers['svc-log']] == ['msg-0']
    assert [item.message for item in await other.get_service_logs('svc-log')] == [
        'msg-0', 'msg-1', 'msg-2']

    # Direct RedisService trim cap and malformed entry skipping.
    for idx in range(5):
        await service.append_service_log('direct', {'index': idx}, max_entries=2)
    assert [item['index'] for item in await service.get_service_logs('direct')] == [3, 4]
    fake.lists['autocure:logs:broken'] = ['not-json', json.dumps([1]), json.dumps({'ok': True})]
    assert await service.get_service_logs('broken') == [{'ok': True}]
    assert await service.clear_service_logs('direct') == 1

    # Explicit clear awaits pending writes, clears Redis+local, publishes event.
    await manager.clear_service_logs('svc-log', publish=True, best_effort=False)
    assert 'autocure:logs:svc-log' not in fake.lists
    assert 'svc-log' not in manager.log_buffers
    assert any(kind == 'clear_service_logs'
               and payload == {'user_id': 'svc-log'}
               for _, envelope in fake.published
               for kind, payload in [(envelope['kind'], envelope['payload'])])


@pytest.mark.asyncio
async def test_durable_log_clear_boundary_failure_and_sticky_marker(redis_env, monkeypatch):
    main, fake, service = redis_env
    manager = main.ConnectionManager()
    manager.add_log('svc-clear', LogEntry(
        level='INFO', user_id='svc-clear', message='before'))
    await manager.flush_service_log_writes('svc-clear')

    # Hold clear in flight while a new log is appended; post-boundary entry stays.
    gate = asyncio.Event()
    release = asyncio.Event()
    clear_calls = []

    async def slow_clear(user_id):
        clear_calls.append(user_id)
        gate.set()
        await release.wait()
        return fake.lists.pop(f'autocure:logs:{user_id}', None) is not None or True

    monkeypatch.setattr(cache_module, 'clear_service_logs', slow_clear)
    clear_task = asyncio.create_task(
        manager.clear_service_logs('svc-clear', publish=False, best_effort=False))
    await gate.wait()
    manager.add_log('svc-clear', LogEntry(
        level='ERROR', user_id='svc-clear', message='after'))
    release.set()
    assert await clear_task is True
    assert [item.message for item in await manager.get_service_logs('svc-clear')] == [
        'after']

    # Explicit clear failure leaves local/marker untouched and does not publish.
    events = []
    monkeypatch.setattr(manager, '_publish',
                        lambda kind, payload: events.append((kind, payload)))
    monkeypatch.setattr(cache_module, 'clear_service_logs',
                        AsyncMock(return_value=False))
    monkeypatch.setattr(cache_module, 'append_service_log', AsyncMock(return_value=False))
    manager.add_log('svc-fail', LogEntry(
        level='INFO', user_id='svc-fail', message='sticky'))
    await manager.flush_service_log_writes('svc-fail')
    assert 'svc-fail' in manager._log_write_failed
    # Later successful append must not clear the sticky failure marker.
    monkeypatch.setattr(cache_module, 'append_service_log', AsyncMock(return_value=True))
    manager.add_log('svc-fail', LogEntry(
        level='INFO', user_id='svc-fail', message='later'))
    await manager.flush_service_log_writes('svc-fail')
    assert 'svc-fail' in manager._log_write_failed
    events.clear()
    assert await manager.clear_service_logs(
        'svc-fail', publish=False, best_effort=False) is False
    assert [item.message for item in manager.log_buffers['svc-fail']] == ['sticky', 'later']
    assert 'svc-fail' in manager._log_write_failed
    assert events == []
    # Best-effort failure similarly retains local/marker and publishes nothing.
    assert await manager.clear_service_logs(
        'svc-fail', publish=True, best_effort=True) is False
    assert 'svc-fail' in manager.log_buffers
    assert events == []

    # Explicit success performs exactly one delete and clears marker.
    delete_calls = []

    async def good_clear(user_id):
        delete_calls.append(user_id)
        fake.lists.pop(f'autocure:logs:{user_id}', None)
        return True

    monkeypatch.setattr(cache_module, 'clear_service_logs', good_clear)
    assert await manager.clear_service_logs(
        'svc-fail', publish=False, best_effort=False) is True
    assert delete_calls == ['svc-fail']
    assert 'svc-fail' not in manager._log_write_failed
    assert 'svc-fail' not in manager.log_buffers

    # Clear event malformed/oversized ignored; valid clears local mirror only.
    monkeypatch.setattr(main, 'manager', manager)
    await main._apply_remote_event('clear_service_logs', {'user_id': 'bad id'})
    await main._apply_remote_event('clear_service_logs', {'user_id': 'x' * 129})
    manager.log_buffers['remote-clear'] = [LogEntry(
        level='INFO', user_id='remote-clear', message='local')]
    manager._log_write_failed['remote-clear'] = 1
    await main._apply_remote_event('clear_service_logs', {'user_id': 'remote-clear'})
    assert 'remote-clear' not in manager.log_buffers
    assert 'remote-clear' not in manager._log_write_failed

    # Periodic flush is a no-op while Redis is active; local fallback still flushes.
    manager.log_buffers['auto'] = [LogEntry(
        level='INFO', user_id='auto', message='auto')]
    manager._has_errors['auto'] = False
    manager.periodic_flush_all()
    assert 'auto' in manager.log_buffers
    monkeypatch.setattr(main, '_active_redis', lambda: None)
    manager.periodic_flush_all()
    assert manager.log_buffers['auto'] == []


@pytest.mark.asyncio
async def test_api_logs_connections_status_summary_with_durable_state(redis_env, offline_server, monkeypatch):
    main, fake, service = redis_env
    uid = 'h11-api-svc'
    _add_registration(main, uid)
    manager = main.manager
    ws = FakeSocket()
    manager.register_connection(ws, uid, connection_id='api-cid')
    assert await manager.claim_live_socket(ws, uid, 'api-cid') is True
    manager.add_log(uid, LogEntry(level='ERROR', user_id=uid, message='api-err'))
    await manager.flush_service_log_writes(uid)
    try:
        async with AsyncClient(transport=ASGITransport(app=main.app),
                               base_url='http://testserver') as http:
            resp = await http.get(f'/api/v1/logs/{uid}?limit=5')
            assert resp.status_code == 200
            data = resp.json()
            assert data['total_logs'] == 1 and data['has_errors'] is True
            assert data['logs'][-1]['message'] == 'api-err'
            all_logs = (await http.get('/api/v1/logs?limit=10')).json()['logs']
            assert any(item['message'] == 'api-err' for item in all_logs)
            conns = (await http.get('/api/v1/connections')).json()
            service_row = next(row for row in conns['services'] if row['user_id'] == uid)
            assert service_row['status'] == 'connected'
            assert service_row['last_connected_at']
            user = (await http.get(f'/api/v1/user/{uid}')).json()
            assert user['connected'] is True
            status = (await http.get('/api/v1/status')).json()
            assert status['active_connections'] >= 1
            summary = (await http.get('/api/v1/dashboard/summary')).json()
            assert summary['active_connections'] >= 1
            assert summary['total_logs'] >= 1 and summary['total_errors'] >= 1
            cleared = await http.delete(f'/api/v1/logs/{uid}')
            assert cleared.status_code == 200
            assert cleared.json()['status'] == 'cleared'
            monkeypatch.setattr(cache_module, 'clear_service_logs',
                                AsyncMock(return_value=False))
            failed = await http.delete(f'/api/v1/logs/{uid}')
            assert failed.status_code == 503
            assert failed.json()['detail'] == 'Log store unavailable'
    finally:
        _cleanup_registration(main, uid)
        fake.lists.pop(f'autocure:logs:{uid}', None)
        manager.active_connections.pop(uid, None)
        manager.websockets.pop(uid, None)


@pytest.mark.asyncio
async def test_cache_wrappers_unavailable_and_absent_key_clear(redis_env, monkeypatch):
    main, fake, service = redis_env
    assert await cache_module.clear_service_logs('absent-key') is True
    assert await cache_module.get_service_logs('absent-key') == []
    unavailable = SimpleNamespace(_initialized=False, redis=None)
    monkeypatch.setattr(cache_module, '_redis', lambda: unavailable)
    assert await cache_module.append_service_log('x', {'message': 'x'}) is False
    assert await cache_module.get_service_logs('x') is None
    assert await cache_module.clear_service_logs('x') is False
    service.redis = None
    service._initialized = False
    monkeypatch.setattr(cache_module, '_redis', lambda: service)
    assert await cache_module.get_service_logs('x') is None
    assert await cache_module.clear_service_logs('x') is False


@pytest.mark.asyncio
async def test_malformed_or_oversized_previous_claim_ignored(redis_env, monkeypatch):
    main, fake, service = redis_env
    async def malformed_claim(redis, service_id, value, ttl):
        return '{bad', 5000

    manager = main.ConnectionManager()
    events = []
    monkeypatch.setattr(manager, '_publish',
                        lambda kind, payload: events.append((kind, payload)))
    ws = FakeSocket()
    manager.register_connection(ws, 'malformed-svc', connection_id='m1')
    monkeypatch.setattr(main, 'claim_live_connection', malformed_claim)
    assert await manager.claim_live_socket(ws, 'malformed-svc', 'm1') is True
    assert events == []
    assert manager.live_claims[ws][0] == 'malformed-svc'

    async def oversized_claim(redis, service_id, value, ttl):
        return 'x' * 2000, 5000

    manager2 = main.ConnectionManager()
    events2 = []
    monkeypatch.setattr(manager2, '_publish',
                        lambda kind, payload: events2.append((kind, payload)))
    ws2 = FakeSocket()
    manager2.register_connection(ws2, 'oversized-svc', connection_id='m2')
    monkeypatch.setattr(main, 'claim_live_connection', oversized_claim)
    assert await manager2.claim_live_socket(ws2, 'oversized-svc', 'm2') is True
    assert events2 == []


@pytest.mark.asyncio
async def test_clear_waits_for_prior_pending_append_then_deletes(redis_env, monkeypatch):
    main, fake, service = redis_env
    manager = main.ConnectionManager()
    order = []

    async def slow_append(user_id, entry):
        await asyncio.sleep(0.01)
        order.append('append')
        return await service.append_service_log(user_id, entry)

    async def record_clear(user_id):
        order.append('clear')
        return await service.clear_service_logs(user_id) >= 0

    monkeypatch.setattr(cache_module, 'append_service_log', slow_append)
    monkeypatch.setattr(cache_module, 'clear_service_logs', record_clear)
    manager.add_log('order-svc', LogEntry(
        level='INFO', user_id='order-svc', message='ordered'))
    assert await manager.clear_service_logs(
        'order-svc', publish=False, best_effort=False) is True
    assert order == ['append', 'clear']
    assert 'autocure:logs:order-svc' not in fake.lists
    assert 'order-svc' not in manager.log_buffers


def test_lifespan_heartbeat_starts_and_shutdown_releases_claims(
        redis_env, offline_server, monkeypatch):
    import time
    import importlib
    redis_module = importlib.import_module('database.redis_service')
    main, fake, service = redis_env
    monkeypatch.setattr(main, '_load_registrations', lambda: None)
    monkeypatch.setattr(main, 'LIVE_CONNECTION_HEARTBEAT_SECONDS', 0.02)

    class FakeRedisLifecycle:
        def __init__(self):
            self._initialized = False
            self.redis = None
            self.closed = False

        async def initialize(self):
            self._initialized = True
            self.redis = fake

        async def close(self):
            self._initialized = False
            self.redis = None
            self.closed = True

    lifecycle = FakeRedisLifecycle()
    monkeypatch.setattr(redis_module, 'redis_service', lifecycle)
    renew_mock = AsyncMock()
    monkeypatch.setattr(main.manager, 'renew_live_claims', renew_mock)
    ws = FakeSocket()
    value = json.dumps({
        'connection_id': 'life-cid', 'worker': 'w', 'user_id': 'life-svc',
        'connected_at': '2026-01-01T00:00:00+00:00'}, sort_keys=True,
        separators=(',', ':'))
    with TestClient(main.app, base_url='http://testserver'):
        main.manager.register_connection(ws, 'life-svc', connection_id='life-cid')
        main.manager.live_claims[ws] = ('life-svc', value)
        fake.data[live_connection_key('life-svc')] = value
        deadline = time.time() + 1.0
        while renew_mock.await_count == 0 and time.time() < deadline:
            time.sleep(0.01)
        assert renew_mock.await_count >= 1
    assert live_connection_key('life-svc') not in fake.data
    assert main.manager.live_claims == {}
    assert main.manager._log_sequences == {}
    assert lifecycle.closed is True


@pytest.mark.asyncio
async def test_authoritative_registration_delete_closes_socket_before_clear(
        redis_env, offline_server, monkeypatch):
    main, fake, service = redis_env
    monkeypatch.setattr(main, '_load_registrations', lambda: None)
    uid = 'h11-close-order'
    reg = _add_registration(main, uid)
    main._save_registration(reg, owner='admin')
    manager = main.manager
    ws = FakeSocket()
    manager.register_connection(ws, uid, connection_id='order-cid')
    manager.log_buffers[uid] = [LogEntry(
        level='INFO', user_id=uid, message='close-order')]
    manager._log_sequences[uid] = [1]
    order = []
    original_clear = manager.clear_service_logs

    async def recording_clear(user_id, **kwargs):
        order.append(('clear', list(ws.closed)))
        return await original_clear(user_id, **kwargs)

    monkeypatch.setattr(manager, 'clear_service_logs', recording_clear)
    try:
        result = await main.unregister_user(uid)
        assert result['status'] == 'success'
        assert ws.closed == [1000]
        assert order and order[0][0] == 'clear' and 1000 in order[0][1]
    finally:
        _cleanup_registration(main, uid)
        try:
            main.get_token_store().delete_registration(uid)
        except Exception:
            pass
        fake.lists.pop(f'autocure:logs:{uid}', None)


@pytest.mark.asyncio
async def test_live_claim_payload_privacy(redis_env):
    main, fake, service = redis_env
    manager = main.ConnectionManager()
    ws = FakeSocket()
    manager.register_connection(ws, 'privacy-svc', connection_id='privacy-cid')
    assert await manager.claim_live_socket(ws, 'privacy-svc', 'privacy-cid') is True
    raw = fake.data[live_connection_key('privacy-svc')]
    data = json.loads(raw)
    assert set(data) == {'connection_id', 'worker', 'user_id', 'connected_at'}
    assert 'privacy-cid' in raw and 'password' not in raw and 'token' not in raw
    snapshot = await manager.connection_snapshot()
    assert snapshot['privacy-svc']['connection_id'] == 'privacy-cid'


@pytest.mark.asyncio
async def test_shutdown_drains_log_writes_and_claim_releases(redis_env, monkeypatch):
    main, fake, service = redis_env
    manager = main.ConnectionManager()
    ws = FakeSocket()
    manager.register_connection(ws, 'shutdown-svc', connection_id='shutdown-cid')
    assert await manager.claim_live_socket(ws, 'shutdown-svc', 'shutdown-cid') is True
    manager.add_log('shutdown-svc', LogEntry(
        level='INFO', user_id='shutdown-svc', message='shutdown-log'))
    manager.disconnect('shutdown-svc', ws)
    assert manager.live_claim_releases
    await manager.flush_all_service_log_writes()
    await manager.drain_pending_claim_releases(fake)
    await manager.release_live_claims(fake)
    assert live_connection_key('shutdown-svc') not in fake.data
    assert not manager.live_claim_releases
    assert json.loads(fake.lists['autocure:logs:shutdown-svc'][-1])['message'] == 'shutdown-log'


def test_registration_create_clears_stale_durable_logs(redis_env):
    main, fake, service = redis_env
    monkeypatch_ctx = pytest.MonkeyPatch()
    try:
        monkeypatch_ctx.setattr(main, '_load_registrations', lambda: None)
        uid = 'h11-register-clear'
        _cleanup_registration(main, uid)
        fake.lists[f'autocure:logs:{uid}'] = [json.dumps({
            'level': 'INFO', 'user_id': uid, 'message': 'stale'})]
        with TestClient(main.app, base_url='http://testserver') as client:
            resp = client.post('/api/v1/register', json={
                'user_id': uid,
                'repo_url': 'https://github.com/example/h11-register',
                'base_branch': 'main',
            })
            assert resp.status_code == 200, resp.text
        assert f'autocure:logs:{uid}' not in fake.lists
        _cleanup_registration(main, uid)
        main.get_token_store().delete_registration(uid)
    finally:
        monkeypatch_ctx.undo()


@pytest.mark.asyncio
async def test_registration_lifecycle_clears_durable_logs_and_sync_is_local_only(offline_server, monkeypatch):
    import main
    main, _, _ = offline_server
    fake = FakeAsyncRedis()
    service = RedisService()
    service.redis = fake
    service._initialized = True
    monkeypatch.setattr(main, '_active_redis', lambda: fake)
    monkeypatch.setattr(cache_module, '_redis', lambda: service)
    monkeypatch.setattr(main, '_load_registrations', lambda: None)
    uid = 'h11-life-svc'
    reg = _add_registration(main, uid)
    main._save_registration(reg, owner='admin')
    manager = main.manager
    try:
        manager.add_log(uid, LogEntry(
            level='INFO', user_id=uid, message='old-log'))
        await manager.flush_service_log_writes(uid)
        assert fake.lists.get(f'autocure:logs:{uid}')
        # Metadata-only sync preserves durable/local logs and reports no clear flag.
        store = main.get_token_store()
        original_get = store.get_registration
        updated = dict(original_get(uid))
        updated['repo_token'] = 'rotated-token'
        monkeypatch.setattr(store, 'get_registration',
                            lambda service_id: updated)
        _changed, _socket, clear_logs = await main._sync_registration_from_store_detailed(uid)
        assert clear_logs is False
        assert fake.lists.get(f'autocure:logs:{uid}')
        assert manager.log_buffers.get(uid)
        # Identity replacement sync reports clear_local and clears local mirror
        # only, not the shared durable Redis buffer.
        updated['repo_url'] = 'https://github.com/example/replaced'
        _changed, _socket, clear_logs = await main._sync_registration_from_store_detailed(uid)
        assert clear_logs is True
        assert fake.lists.get(f'autocure:logs:{uid}')
        assert uid not in manager.log_buffers
        # Authoritative delete route clears shared durable Redis logs.
        store = main.get_token_store()
        monkeypatch.setattr(store, 'get_registration', original_get)
        fake.lists[f'autocure:logs:{uid}'] = [json.dumps(
            LogEntry(level='INFO', user_id=uid, message='delete-me').model_dump(mode='json'))]
        result = await main.unregister_user(uid)
        assert result['status'] == 'success'
        assert f'autocure:logs:{uid}' not in fake.lists
        assert uid not in main.user_registrations
    finally:
        _cleanup_registration(main, uid)
        try:
            main.get_token_store().delete_registration(uid)
        except Exception:
            pass
        fake.lists.pop(f'autocure:logs:{uid}', None)


@pytest.mark.asyncio
async def test_renew_stale_claim_release_failure_retries_via_pending_set(
        redis_env, monkeypatch):
    main, fake, service = redis_env
    manager = main.ConnectionManager()
    ws = FakeSocket()
    manager.register_connection(ws, 'stale-release', connection_id='stale-cid')
    assert await manager.claim_live_socket(
        ws, 'stale-release', 'stale-cid') is True
    value = fake.data[live_connection_key('stale-release')]
    manager.websockets['stale-release'] = FakeSocket()
    original_release = main.release_live_connection
    calls = []

    async def flaky_release(redis, service_id, claim_value):
        calls.append((service_id, claim_value))
        if len(calls) <= 2:
            raise RuntimeError('redis down')
        return await original_release(redis, service_id, claim_value)

    monkeypatch.setattr(main, 'release_live_connection', flaky_release)
    await manager.renew_live_claims(fake)
    assert ws not in manager.live_claims
    assert ('stale-release', value) in manager.live_claim_releases
    tasks = list(manager.live_release_tasks)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    assert len(calls) == 2
    assert ('stale-release', value) in manager.live_claim_releases
    await manager.drain_pending_claim_releases(fake)
    assert calls[-1] == ('stale-release', value)
    assert ('stale-release', value) not in manager.live_claim_releases
    assert live_connection_key('stale-release') not in fake.data


@pytest.mark.asyncio
async def test_clear_tail_removed_after_success_and_failure(redis_env,
                                                            monkeypatch):
    main, fake, service = redis_env
    manager = main.ConnectionManager()
    for uid in ('tail-ok', 'tail-fail'):
        manager.add_log(uid, LogEntry(level='INFO', user_id=uid, message=uid))
    await manager.flush_all_service_log_writes()
    assert await manager.clear_service_logs(
        'tail-ok', publish=False, best_effort=False) is True
    assert 'tail-ok' not in manager._log_write_tails
    assert 'autocure:logs:tail-ok' not in fake.lists
    monkeypatch.setattr(cache_module, 'clear_service_logs',
                        AsyncMock(return_value=False))
    assert await manager.clear_service_logs(
        'tail-fail', publish=False, best_effort=False) is False
    assert 'tail-fail' not in manager._log_write_tails
    assert [entry.message for entry in manager.log_buffers['tail-fail']] == [
        'tail-fail']


@pytest.mark.asyncio
async def test_trigger_analysis_reads_durable_logs_after_restart(
        redis_env, offline_server, monkeypatch):
    main, fake, service = redis_env
    uid = 'h11-durable-analysis'
    _add_registration(main, uid)
    manager = main.manager
    manager.add_log(uid, LogEntry(
        level='ERROR', user_id=uid, message='durable analysis error'))
    await manager.flush_service_log_writes(uid)
    manager.log_buffers.pop(uid, None)
    manager._has_errors.pop(uid, None)
    manager._log_sequences.pop(uid, None)
    analyze = AsyncMock(return_value={'status': 'completed', 'report_id': 'rid'})
    monkeypatch.setattr(main, 'analyze_error', analyze)
    try:
        async with AsyncClient(transport=ASGITransport(app=main.app),
                               base_url='http://testserver') as http:
            response = await http.post(f'/api/v1/analyze/{uid}')
        assert response.status_code == 200
        body = response.json()
        assert body['status'] == 'queued' and body['error_count'] == 1
        assert analyze.await_count == 1
    finally:
        _cleanup_registration(main, uid)
        manager._log_sequences.pop(uid, None)
        manager._log_write_tails.pop(uid, None)
        manager._log_write_failed.pop(uid, None)
        fake.lists.pop(f'autocure:logs:{uid}', None)


@pytest.mark.asyncio
async def test_trigger_analysis_revalidates_registration_after_durable_read(
        redis_env, offline_server, monkeypatch):
    main, fake, service = redis_env
    uid = 'h11-analysis-revalidate'
    _add_registration(main, uid)
    manager = main.manager
    manager.add_log(uid, LogEntry(
        level='ERROR', user_id=uid, message='replace during read'))
    await manager.flush_service_log_writes(uid)
    original_get = manager.get_service_logs

    async def replace_during_read(user_id):
        logs = await original_get(user_id)
        main.user_registrations.pop(user_id, None)
        main._registration_owners.pop(user_id, None)
        return logs

    monkeypatch.setattr(manager, 'get_service_logs', replace_during_read)
    analyze = AsyncMock(return_value={'status': 'completed', 'report_id': 'rid'})
    monkeypatch.setattr(main, 'analyze_error', analyze)
    try:
        async with AsyncClient(transport=ASGITransport(app=main.app),
                               base_url='http://testserver') as http:
            response = await http.post(f'/api/v1/analyze/{uid}')
        assert response.status_code == 409
        assert analyze.await_count == 0
        assert not main.get_job_store().list_jobs(kind=main.ANALYSIS_JOB_KIND)
    finally:
        _cleanup_registration(main, uid)
        manager._log_sequences.pop(uid, None)
        manager._log_write_tails.pop(uid, None)
        manager._log_write_failed.pop(uid, None)
        fake.lists.pop(f'autocure:logs:{uid}', None)
