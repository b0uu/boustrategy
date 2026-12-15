import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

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
    with (
        closing(connect(tmp_path / "plain.db")) as plain,
        closing(connect(tmp_path / "shared.db", wal=True)) as shared,
    ):
        timeouts = [conn.execute("PRAGMA busy_timeout").fetchone()[0] for conn in (plain, shared)]
        synchronous = [conn.execute("PRAGMA synchronous").fetchone()[0] for conn in (plain, shared)]

    assert timeouts == [30000, 30000]
    assert synchronous == [2, 1]


def test_a_new_database_gets_every_index_and_the_current_fingerprint(tmp_path: Path) -> None:
    with closing(connect(tmp_path / "boustrategy.db")) as conn:
        indexes = _indexes(conn)
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        tables = (table_exists(conn, "decision_records"), table_exists(conn, "missing"))

    assert INDEXES <= indexes
    assert version == schema_fingerprint()
    assert tables == (True, False)


def test_a_current_database_skips_setup_and_an_older_one_is_migrated(tmp_path: Path) -> None:
    path = tmp_path / "boustrategy.db"
    with closing(connect(path)) as conn:
        conn.execute("DROP INDEX x_posts_review")
        conn.commit()

    with closing(connect(path)) as current:
        skipped = "x_posts_review" in _indexes(current)
        current.execute("PRAGMA user_version = 7")
        current.commit()
    with closing(connect(path)) as migrated:
        migrated_indexes = _indexes(migrated)
        version = migrated.execute("PRAGMA user_version").fetchone()[0]

    assert skipped is False
    assert "x_posts_review" in migrated_indexes
    assert version == schema_fingerprint()


def test_a_trigger_version_change_alone_reruns_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.storage import publication_changes

    path = tmp_path / "boustrategy.db"
    with closing(connect(path)):
        pass
    monkeypatch.setattr(
        publication_changes, "TRIGGER_VERSION", publication_changes.TRIGGER_VERSION + 1
    )

    with closing(connect(path)) as migrated:
        stored = migrated.execute("SELECT version FROM publication_trigger_version").fetchone()
        version = migrated.execute("PRAGMA user_version").fetchone()[0]

    assert stored == (publication_changes.TRIGGER_VERSION,)
    assert version == schema_fingerprint()


def test_a_legacy_table_gains_its_added_columns(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as legacy:
        legacy.execute(
            "CREATE TABLE x_posts (post_id TEXT PRIMARY KEY, handle TEXT NOT NULL, posted_at TEXT "
            "NOT NULL, text TEXT NOT NULL, url TEXT NOT NULL, fetched_at TEXT NOT NULL, "
            "review_status TEXT NOT NULL DEFAULT 'unreviewed')"
        )
        legacy.commit()

    with closing(connect(path)) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(x_posts)")}
        indexes = _indexes(conn)

    assert {"conversation_id", "reply_context", "media_json"} <= columns
    assert "x_posts_review" in indexes


def test_an_attempt_recorded_before_effort_was_kept_reads_back_with_no_effort(
    tmp_path: Path,
) -> None:
    from app.storage.runtime import get_attempt

    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as legacy:
        legacy.execute(
            "CREATE TABLE runtime_attempts (attempt_id TEXT PRIMARY KEY, public_id TEXT NOT NULL "
            "UNIQUE, run_id TEXT NOT NULL, attempt_number INTEGER NOT NULL, fence INTEGER NOT "
            "NULL, status TEXT NOT NULL, stage TEXT NOT NULL, model TEXT NOT NULL, observed_model "
            "TEXT, started_at TEXT NOT NULL, heartbeat_at TEXT NOT NULL, finished_at TEXT, reason "
            "TEXT, public_summary TEXT, UNIQUE(run_id, attempt_number))"
        )
        legacy.execute(
            "INSERT INTO runtime_attempts VALUES ('attempt', 'public', 'run', 1, 1, 'no_action', "
            "'finished', 'model', NULL, '2026-06-10T21:45:00+00:00', "
            "'2026-06-10T21:45:00+00:00', '2026-06-10T21:46:00+00:00', NULL, 'No action.')"
        )
        legacy.commit()

    with closing(connect(path)) as conn:
        attempt = get_attempt(conn, "attempt")

    assert (attempt.status, attempt.failed_stage, attempt.reasoning_effort) == (
        "no_action",
        None,
        None,
    )
