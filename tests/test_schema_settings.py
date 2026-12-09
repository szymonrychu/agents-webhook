import psycopg
import pytest

pytestmark = pytest.mark.critical

TYPES = ["grafana-alert", "gitlab-issue", "gitlab-mr", "github-issue", "github-pr", "raw"]


def _endpoint(conn, suffix="a", type_="github-pr"):
    return conn.execute(
        "INSERT INTO endpoints (suffix, type, preset_id, username, password_hash) "
        "VALUES (%s, %s, 'p', 'u', 'h') RETURNING id",
        (suffix, type_),
    ).fetchone()[0]


def _event(conn, endpoint_id, key="k", status="new", source="github", kind="mr"):
    return conn.execute(
        "INSERT INTO events (priority, endpoint_id, endpoint_suffix, type, source, kind, "
        "payload, dedup_key, status) VALUES (1, %s, 'a', 'github-pr', %s, %s, '{}', %s, %s) "
        "RETURNING id",
        (endpoint_id, source, kind, key, status),
    ).fetchone()[0]


def test_migration_applies_and_tables_exist(db):
    with psycopg.connect(db) as conn:
        names = {
            r[0]
            for r in conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema='public'"
            )
        }
    assert {"endpoints", "events"} <= names


def test_new_key_unique_per_endpoint_and_key(db):
    with psycopg.connect(db, autocommit=True) as conn:
        e1, e2 = _endpoint(conn, "a"), _endpoint(conn, "b")
        _event(conn, e1)
        with pytest.raises(psycopg.errors.UniqueViolation):
            _event(conn, e1)
        _event(conn, e2)  # other endpoint
        _event(conn, e1, key="other")  # other key
        _event(conn, e1, status="in-progress")
        _event(conn, e1, status="handled")
        _event(conn, e1, status="handled")


def test_new_key_free_again_after_status_moves(db):
    with psycopg.connect(db, autocommit=True) as conn:
        e1 = _endpoint(conn)
        first = _event(conn, e1)
        conn.execute("UPDATE events SET status='in-progress' WHERE id=%s", (first,))
        _event(conn, e1)


def test_check_status_type_source_kind_suffix(db):
    with psycopg.connect(db, autocommit=True) as conn:
        e1 = _endpoint(conn)
        for bad in (
            lambda: _event(conn, e1, key="s", status="bogus"),
            lambda: _event(conn, e1, key="t", source="bitbucket"),
            lambda: _event(conn, e1, key="u", kind="other"),
            lambda: _endpoint(conn, "x", "bogus"),
            lambda: _endpoint(conn, "has space"),
            lambda: _endpoint(conn, "a/b"),
            lambda: _endpoint(conn, ""),
            lambda: _endpoint(conn, "x" * 129),
        ):
            with pytest.raises(psycopg.errors.CheckViolation):
                bad()
        for i, t in enumerate(TYPES):
            _endpoint(conn, f"ok.{i}_~-", t)
        _endpoint(conn, "x" * 128)
        for status in ("new", "in-progress", "handled", "ignored", "failed"):
            _event(conn, e1, key=status, status=status)


def test_check_no_plaintext_password_column(db):
    with psycopg.connect(db) as conn:
        cols = {
            r[0]
            for r in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name='endpoints'"
            )
        }
    assert "password_hash" in cols
    assert "password" not in cols


def test_endpoint_delete_sets_event_endpoint_null(db):
    with psycopg.connect(db, autocommit=True) as conn:
        e1 = _endpoint(conn)
        ev = _event(conn, e1)
        conn.execute("DELETE FROM endpoints WHERE id=%s", (e1,))
        assert conn.execute("SELECT endpoint_id FROM events WHERE id=%s", (ev,)).fetchone() == (
            None,
        )
