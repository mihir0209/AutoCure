"""Exercise the application stores against populated, pre-migration tables."""

import base64
import os
import secrets
import sqlite3
from contextlib import closing
from dataclasses import asdict
from pathlib import Path

from integration.support import Context


# Keep these fixtures independent of the application schema builders. Both engines
# had the same columns here, with different table names and timestamp defaults.
_REPORT_COLUMNS = """
    report_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL DEFAULT '',
    error_type TEXT NOT NULL DEFAULT 'Unknown',
    severity TEXT NOT NULL DEFAULT 'medium',
    confidence REAL NOT NULL DEFAULT 0.0,
    root_cause TEXT NOT NULL DEFAULT '',
    source_file TEXT NOT NULL DEFAULT '',
    line_number INTEGER NOT NULL DEFAULT 0,
    file_path TEXT NOT NULL,
    file_name TEXT NOT NULL,
    report_type TEXT NOT NULL DEFAULT 'analysis',
    proposals_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
"""
_REGISTRATION_COLUMNS = """
    user_id TEXT PRIMARY KEY,
    email TEXT DEFAULT '',
    repo_url TEXT DEFAULT '',
    repo_token TEXT DEFAULT '',
    base_branch TEXT DEFAULT 'main',
    notification_email TEXT DEFAULT NULL,
    created_at TEXT DEFAULT {now}
"""


def _populate(conn, table, columns, row, placeholder):
    # Identifiers are fixed by the fixtures below. Bind all values, including paths.
    markers = ', '.join([placeholder] * len(row))
    with closing(conn.cursor()) as cur:
        cur.execute(f"CREATE TABLE {table} ({columns})")
        cur.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({markers})", tuple(row.values()))


def _seed(ctx, report, registration):
    encoded = base64.b64encode(registration["repo_token"].encode("ascii")).decode("ascii")
    stored = {**registration, "repo_token": encoded}
    if ctx.lane == "postgres":
        import psycopg2

        assert os.environ["DB_NAME"] == "ac_legacy" and os.environ["DB_HOST"] == "127.0.0.1"
        with closing(psycopg2.connect(
            dbname="ac_legacy", host="127.0.0.1", port=os.environ["DB_PORT"],
            user=os.environ["DB_USER"], password=os.environ["DB_PASSWORD"], connect_timeout=2,
        )) as conn:
            _populate(conn, "store_reports", _REPORT_COLUMNS, report, "%s")
            columns = _REGISTRATION_COLUMNS.format(now="now()::text")
            _populate(conn, "token_registrations", columns, stored, "%s")
            conn.commit()
    else:
        data = ctx.root / "legacy" / "data"
        data.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(data / "reports.db")) as conn:
            _populate(conn, "reports", _REPORT_COLUMNS, report, "?")
            conn.commit()
        with closing(sqlite3.connect(data / "tokens.db")) as conn:
            columns = _REGISTRATION_COLUMNS.format(now="(datetime('now'))")
            _populate(conn, "registrations", columns, stored, "?")
            conn.commit()


def _check_reports(reports, legacy, path):
    migrated = dict(legacy, confidence=0.75, proposals_json="", branch_name="", branch_url="",
                    compare_url="", fix_status="pending", publication_target="")
    assert asdict(reports.get(legacy["report_id"])) == migrated

    path.write_text("<p>integration</p>", encoding="utf-8")
    proposal = '[{"file_path":"processor.py","line_number":2}]'
    target = secrets.token_hex(32)
    rid = reports.insert(
        file_path=str(path), file_name=path.name, user_id="new-service", confidence=5,
        proposals_count=1, proposals_json=proposal, publication_target=target,
    )
    assert reports.get(rid).fix_status == "pending"
    branch = ("autocure/fix-" + rid, "file:///branch", "file:///compare", "pushed")
    assert reports.update_branch_info(rid, *branch)

    # Re-run schema initialization without hitting the process-wide factory cache.
    reopened = type(reports)()
    current = reopened.get(rid)
    assert current.confidence == 0.5 and current.proposals_count == 1
    assert current.proposals_json == proposal and current.publication_target == target
    assert (current.branch_name, current.branch_url, current.compare_url, current.fix_status) == branch
    assert reopened.count() == 2 and reopened.count(user_id="new-service") == 1
    assert reopened.list_reports(user_id="new-service") == [current]
    assert reopened.get_file_path(rid) == str(path)
    assert reopened.delete_with_file(rid) and not path.exists()
    assert reopened.get(rid) is None and reopened.count() == 1
    assert asdict(reopened.get(legacy["report_id"])) == migrated


def _check_registrations(tokens, legacy):
    uid = legacy["user_id"]
    assert tokens.get_registration(uid) == dict(legacy, owner="")
    updated = dict(legacy, owner="viewer", repo_token=secrets.token_hex(16), base_branch="main")
    # An upsert must retain the original registration timestamp.
    tokens.save_registration(**dict(updated, created_at=None))
    reopened = type(tokens)()
    assert reopened.count() == 1 and reopened.get_registration(uid) == updated
    assert reopened.get_registrations_by_owner("viewer") == {uid: updated}
    assert reopened.get_registrations_by_owner("other") == {}
    assert reopened.delete_registration(uid)
    assert reopened.get_all_registrations() == {} and reopened.count() == 0


def _check_accounts(accounts):
    password = secrets.token_hex(24)
    accounts.create_user("viewer", password, role="viewer")
    try:
        accounts.create_user("viewer", secrets.token_hex(24))
    except ValueError as exc:
        assert "already exists" in str(exc)
    else:
        raise AssertionError("duplicate account accepted")
    reopened = type(accounts)()
    user = reopened.verify_user("viewer", password)
    assert user is not None and user.username == "viewer" and user.role == "viewer"
    assert reopened.verify_user("viewer", secrets.token_hex(24)) is None


def run(ctx: Context) -> None:
    root = ctx.root / "legacy"
    assert Path(os.environ["AUTOCURE_DATA_ROOT"]) == root
    assert ctx.lane in ("sqlite", "postgres") and os.environ["DB_TYPE"] == ctx.lane
    created = "2020-01-02T03:04:05+00:00"
    report = dict(
        report_id="legacy", user_id="old-service", error_type="LookupError", severity="high",
        confidence=75, root_cause="missing item", source_file="old.py", line_number=42,
        file_path=str(root / "old.html"), file_name="old.html", report_type="review",
        proposals_count=2, created_at=created,
    )
    registration = dict(
        user_id="old-service", email="old@example.invalid", repo_url="file:///old",
        repo_token=secrets.token_hex(16), base_branch="stable",
        notification_email="notify@example.invalid", created_at=created,
    )
    _seed(ctx, report, registration)

    # Importing these modules establishes the process-wide config and default paths.
    from auth import AuthManager, get_auth_manager
    from database.report_store import ReportStore, get_report_store
    from database.token_store import TokenStore, get_token_store

    expected = (ReportStore, TokenStore, AuthManager)
    if ctx.lane == "postgres":
        from database.pg_auth import PgAuthManager
        from database.pg_report_store import PgReportStore
        from database.pg_token_store import PgTokenStore

        expected = (PgReportStore, PgTokenStore, PgAuthManager)
    reports, tokens, accounts = get_report_store(), get_token_store(), get_auth_manager()
    assert (type(reports), type(tokens), type(accounts)) == expected
    _check_reports(reports, report, root / "new.html")
    _check_registrations(tokens, registration)
    _check_accounts(accounts)
    ctx.note("Legacy migrations, store operations and second initialization passed")
