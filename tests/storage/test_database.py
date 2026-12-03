import sqlite3
from pathlib import Path

from app.storage.database import connect, schema_fingerprint, table_exists

INDEXES = {
    "status_events_subject",
    "broker_events_intent",
    "execution_packets_intent",
    "x_posts_review",
    "snapshots_profile_time",
}


def _indexes(conn: sqlite3.Connection) -> set[str]:
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}


def test_a_connection_waits_for_locks_and_relaxes_sync_only_under_wal(tmp_path: Path) -> None:
    plain = connect(tmp_path / "plain.db")
    shared = connect(tmp_path / "shared.db", wal=True)

    timeouts = [conn.execute("PRAGMA busy_timeout").fetchone()[0] for conn in (plain, shared)]
    synchronous = [conn.execute("PRAGMA synchronous").fetchone()[0] for conn in (plain, shared)]

    assert timeouts == [30000, 30000]
    assert synchronous == [2, 1]
    plain.close()
    shared.close()


def test_a_new_database_gets_every_index_and_the_current_fingerprint(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")

    assert INDEXES <= _indexes(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == schema_fingerprint()
    assert table_exists(conn, "decision_records") and not table_exists(conn, "missing")
    conn.close()


def test_a_current_database_skips_setup_and_an_older_one_is_migrated(tmp_path: Path) -> None:
    path = tmp_path / "boustrategy.db"
    conn = connect(path)
    conn.execute("DROP INDEX x_posts_review")
    conn.commit()
    conn.close()

    current = connect(path)
    skipped = "x_posts_review" in _indexes(current)
    current.execute("PRAGMA user_version = 7")
    current.commit()
    current.close()
    migrated = connect(path)

    assert skipped is False
    assert "x_posts_review" in _indexes(migrated)
    assert migrated.execute("PRAGMA user_version").fetchone()[0] == schema_fingerprint()
    migrated.close()


def test_a_legacy_table_gains_its_added_columns(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    legacy = sqlite3.connect(path)
    legacy.execute(
        "CREATE TABLE x_posts (post_id TEXT PRIMARY KEY, handle TEXT NOT NULL, posted_at TEXT "
        "NOT NULL, text TEXT NOT NULL, url TEXT NOT NULL, fetched_at TEXT NOT NULL, "
        "review_status TEXT NOT NULL DEFAULT 'unreviewed')"
    )
    legacy.commit()
    legacy.close()

    conn = connect(path)

    columns = {row[1] for row in conn.execute("PRAGMA table_info(x_posts)")}
    assert {"conversation_id", "reply_context", "media_json"} <= columns
    assert "x_posts_review" in _indexes(conn)
    conn.close()
