"""Store settings must reach the driver exactly as in the startup probe."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from database import pg_auth, pg_report_store, pg_token_store


@pytest.mark.parametrize('module,store', [
    (pg_auth, pg_auth.PgAuthManager),
    (pg_report_store, pg_report_store.PgReportStore),
    (pg_token_store, pg_token_store.PgTokenStore),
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
    instance = store()
    cfg.password = 'changed after construction'
    with pytest.raises(RuntimeError, match='query failed'):
        with instance._conn() as connection:
            assert connection.autocommit is True
            raise RuntimeError('query failed')
    connect.assert_called_once_with(host='postgres', port=5432, dbname='db name',
                                    user="host's user", password=password)
    connect.return_value.close.assert_called_once_with()
