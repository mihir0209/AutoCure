"""Store settings must reach the driver exactly as in the startup probe."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from database import job_store, pg_auth, pg_report_store, pg_token_store


class _LockCursor:
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.connection.executed.append(sql)


class _LockConnection:
    """Minimal connection able to hold a constructor schema advisory lock."""

    def __init__(self):
        self.autocommit = False
        self.executed = []
        self.closed = 0

    def cursor(self, *args, **kwargs):
        return _LockCursor(self)

    def close(self):
        self.closed += 1


@pytest.mark.parametrize('module,store', [
    (pg_auth, pg_auth.PgAuthManager),
    (pg_report_store, pg_report_store.PgReportStore),
    (pg_token_store, pg_token_store.PgTokenStore),
    (job_store, job_store.PgJobStore),
])
def test_literal_connection_parameters_and_closure(monkeypatch, module, store):
    password = r"a synthetic 'quoted' value\with\slashes"
    cfg = SimpleNamespace(host='postgres', port=5432, database='db name',
                          user="host's user", password=password)
    monkeypatch.setattr(module, 'get_config', lambda: SimpleNamespace(database=cfg))
    monkeypatch.setattr(store, '_ensure_schema', lambda self: None)
    if store is pg_auth.PgAuthManager:
        monkeypatch.setattr(store, '_seed_admin', lambda self: None)
    connect = Mock()
    monkeypatch.setattr(module.psycopg2, 'connect', connect)
    if store in (pg_auth.PgAuthManager, job_store.PgJobStore):
        lock_connection = _LockConnection()
        connect.return_value = lock_connection
        instance = store()
        cfg.password = 'changed after construction'
        connect.assert_called_once_with(host='postgres', port=5432, dbname='db name',
                                        user="host's user", password=password)
        assert lock_connection.autocommit is True
        assert lock_connection.closed == 1
        expected_lock = ("SELECT pg_advisory_lock(hashtext('autocure_auth_schema'))"
                         if store is pg_auth.PgAuthManager
                         else "SELECT pg_advisory_lock(hashtext('autocure_job_schema'))")
        assert lock_connection.executed == [
            expected_lock,
            expected_lock.replace('pg_advisory_lock', 'pg_advisory_unlock'),
        ]
        connect.reset_mock()
        connect.return_value = Mock()
    else:
        connect.return_value = Mock()
        instance = store()
        cfg.password = 'changed after construction'
    with pytest.raises(RuntimeError, match='query failed'):
        with instance._conn() as connection:
            assert connection.autocommit is True
            raise RuntimeError('query failed')
    connect.assert_called_once_with(host='postgres', port=5432, dbname='db name',
                                    user="host's user", password=password)
    connect.return_value.close.assert_called_once_with()
