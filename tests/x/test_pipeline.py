import json
import sqlite3
import subprocess
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from app.storage.database import connect
from app.x.accounts import Account, upsert_account
from app.x.client import FetchResult, XApiQuotaError
from app.x.pipeline import (
    cycle,
    download_media,
    render_digest,
    render_weekly,
    route_predictions,
    store_note,
)
from app.x.posts import (
    BUDGET_FLOOR,
    MAX_MONTHLY_POST_READS,
    MediaItem,
    XPost,
    insert_new_posts,
    reads_remaining,
    record_post_reads,
    set_post_reads,
)
from app.x.run import _cmd_fetch, _cmd_verify


def _post(
    post_id: str,
    text: str,
    *,
    handle: str = "analyst",
    fetched_at: datetime | None = None,
    media: list[MediaItem] | None = None,
) -> XPost:
    now = fetched_at or datetime.now(UTC)
    return XPost(
        post_id=post_id,
        handle=handle,
        posted_at=now,
        text=text,
        url=f"https://x.com/{handle}/status/{post_id}",
        fetched_at=now,
        media=media or [],
    )


def _run(conn: sqlite3.Connection, run_id: str, status: str = "exported") -> None:
    conn.execute(
        """
        INSERT INTO x_runs (run_id, slot, started_at, finished_at, status)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            run_id,
            run_id.rsplit("-", 1)[1],
            datetime.now(UTC).isoformat(),
            datetime.now(UTC).isoformat(),
            status,
        ),
    )
    conn.commit()


def _prediction_file(path: Path, records: list[dict[str, str | list[str]]]) -> Path:
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")
    return path


def test_database_creates_pipeline_tables(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")

    names = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'x_%'"
        )
    }

    assert {"x_runs", "x_route_decisions", "x_article_queue", "x_digest_notes"} <= names
    conn.close()


def test_cycle_calendar_no_op_creates_no_run(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")

    cycle(conn, "morning", date(2026, 7, 18), tmp_path / "out", lambda _: None)

    assert conn.execute("SELECT COUNT(*) FROM x_runs").fetchone()[0] == 0
    conn.close()


def test_weekly_cycle_creates_completed_anchor_and_repeats_as_no_op(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")

    cycle(conn, "weekly", date(2026, 7, 19), tmp_path / "out", lambda _: None)
    cycle(conn, "weekly", date(2026, 7, 19), tmp_path / "out", lambda _: None)

    assert conn.execute("SELECT status FROM x_runs").fetchone()[0] == "routed"
    conn.close()


def test_verify_rejects_missing_scheduled_run(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")

    with pytest.raises(RuntimeError, match="status=missing"):
        _cmd_verify(conn, "morning", date(2026, 7, 20))
    conn.close()


def test_verify_accepts_complete_run_and_calendar_no_op(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = connect(tmp_path / "synthetic.db")
    _run(conn, "2026-07-20-morning", "digested")

    _cmd_verify(conn, "morning", date(2026, 7, 20))
    _cmd_verify(conn, "morning", date(2026, 7, 18))

    assert "verified status=digested" in capsys.readouterr().out
    conn.close()


def test_verify_renders_a_run_routed_again_after_its_digest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # On October 9 the digester routed once more after rendering, which left the run routed and
    # stopped the pre-close review's preparation.
    conn = connect(tmp_path / "synthetic.db")
    _run(conn, "2026-07-20-morning", "routed")

    _cmd_verify(conn, "morning", date(2026, 7, 20), digest_dir=str(tmp_path))

    assert conn.execute("SELECT status FROM x_runs").fetchone()[0] == "digested"
    assert (tmp_path / "2026-07-20.md").is_file()
    assert "rendered the digest it was missing" in capsys.readouterr().out
    conn.close()


def test_cycle_retries_failed_run(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")
    _run(conn, "2026-07-20-morning", "failed")

    cycle(conn, "morning", date(2026, 7, 20), tmp_path / "out", lambda _: None)

    assert conn.execute("SELECT status FROM x_runs").fetchone()[0] == "exported"
    conn.close()


def test_cycle_crashes_for_nonretryable_stuck_run(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")
    _run(conn, "2026-07-20-morning", "started")

    with pytest.raises(RuntimeError, match="stuck"):
        cycle(conn, "morning", date(2026, 7, 20), tmp_path / "out", lambda _: None)
    conn.close()


def test_cycle_records_fetch_failure(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")

    def fail(_: sqlite3.Connection) -> None:
        raise ConnectionError("synthetic fetch failure")

    with pytest.raises(ConnectionError, match="synthetic fetch failure"):
        cycle(conn, "morning", date(2026, 7, 20), tmp_path / "out", fail)

    assert conn.execute("SELECT status FROM x_runs").fetchone()[0] == "failed"
    conn.close()


def test_cycle_retry_preserves_partial_fetch_usage(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")

    def partial_failure(target: sqlite3.Connection) -> None:
        insert_new_posts(target, [_post("1", "first attempt")])
        record_post_reads(target, 2)
        raise ConnectionError("partial fetch failure")

    with pytest.raises(ConnectionError, match="partial fetch failure"):
        cycle(conn, "morning", date(2026, 7, 20), tmp_path / "out", partial_failure)

    def successful_retry(target: sqlite3.Connection) -> None:
        insert_new_posts(target, [_post("2", "retry")])
        record_post_reads(target, 1)

    cycle(conn, "morning", date(2026, 7, 20), tmp_path / "out", successful_retry)

    assert conn.execute("SELECT posts_fetched, reads_used, status FROM x_runs").fetchone() == (
        2,
        3,
        "exported",
    )
    conn.close()


def test_cycle_records_exhausted_budget_as_failed_without_fetching(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")
    set_post_reads(conn, MAX_MONTHLY_POST_READS - BUDGET_FLOOR)
    fetched: list[bool] = []

    cycle(conn, "morning", date(2026, 7, 20), tmp_path / "out", lambda _: fetched.append(True))

    assert fetched == []
    assert conn.execute("SELECT posts_exported, status FROM x_runs").fetchone() == (0, "failed")
    conn.close()


def test_fetch_uses_all_active_accounts(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")
    upsert_account(conn, Account(handle="core", user_id="1", tier="core"))
    upsert_account(conn, Account(handle="scan", user_id="2", tier="scan"))
    handles: list[str] = []

    def fetch(
        user_id: str,
        handle: str,
        since_id: str | None,
        start_time: datetime | None,
        exclude_replies: bool = False,
    ) -> FetchResult:
        handles.append(handle)
        return FetchResult([], 0)

    _cmd_fetch(conn, resolve_ids=lambda _: {}, fetch_posts=fetch)

    assert handles == ["core", "scan"]
    conn.close()


def test_cycle_auto_routes_only_link_only_posts(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")

    def fetch(target: sqlite3.Connection) -> None:
        insert_new_posts(
            target,
            [
                _post("1", "New report https://example.com/a"),
                _post(
                    "2",
                    "https://example.com/media",
                    media=[MediaItem(url="https://example.com/image.jpg", media_type="photo")],
                ),
                _post(
                    "3",
                    "This sentence contains substantially more than forty characters "
                    "after its link https://example.com/b",
                ),
            ],
        )
        record_post_reads(target, 3)

    cycle(conn, "morning", date(2026, 7, 20), tmp_path / "out", fetch)

    routes = conn.execute(
        "SELECT post_id, route, predictor FROM x_route_decisions ORDER BY post_id"
    ).fetchall()
    assert routes == [("1", "article_queue", "code:link_only")]
    assert conn.execute("SELECT post_id FROM x_article_queue").fetchall() == [("1",)]
    assert conn.execute(
        "SELECT posts_fetched, posts_exported, reads_used, status FROM x_runs"
    ).fetchone() == (3, 2, 3, "exported")
    conn.close()


def test_cycle_export_excludes_pre_cutoff_unreviewed_post(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")
    cutoff = datetime.now(UTC) - timedelta(hours=2)
    conn.execute(
        """
        INSERT INTO x_runs (run_id, slot, started_at, finished_at, status)
        VALUES ('2026-07-19-close', 'close', ?, ?, 'routed')
        """,
        (cutoff.isoformat(), (cutoff + timedelta(minutes=1)).isoformat()),
    )
    insert_new_posts(
        conn, [_post("old", "old substantive post", fetched_at=cutoff - timedelta(seconds=1))]
    )

    out = tmp_path / "out"
    cycle(conn, "morning", date(2026, 7, 20), out, lambda _: None)

    assert list(out.glob("batch_*.jsonl")) == []
    assert (
        conn.execute(
            "SELECT posts_exported FROM x_runs WHERE run_id = '2026-07-20-morning'"
        ).fetchone()[0]
        == 0
    )
    conn.close()


@pytest.mark.parametrize(
    ("prediction", "rank"),
    [
        ("significant", ""),
        ("significant", "urgent"),
        ("skip", "headline"),
        ("unsupported", ""),
    ],
)
def test_route_rejects_bad_rank_combinations(tmp_path: Path, prediction: str, rank: str) -> None:
    conn = connect(tmp_path / "synthetic.db")
    insert_new_posts(conn, [_post("1", "claim")])
    _run(conn, "2026-07-20-morning")
    source = _prediction_file(
        tmp_path / "predictions.jsonl",
        [{"post_id": "1", "prediction": prediction, "rank": rank}],
    )

    with pytest.raises(ValueError):
        route_predictions(conn, "2026-07-20-morning", "judge", source)
    conn.close()


def test_route_stores_the_tickers_a_post_bears_on_and_warns_when_a_list_is_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = connect(tmp_path / "synthetic.db")
    insert_new_posts(conn, [_post("1", "HBM is sold out"), _post("2", "no ticker list")])
    _run(conn, "2026-07-20-morning")
    tagged = _prediction_file(
        tmp_path / "tagged.jsonl",
        [
            {
                "post_id": "1",
                "prediction": "significant",
                "rank": "headline",
                "tickers": ["MU", "NVDA", "MU"],
            }
        ],
    )
    untagged = _prediction_file(
        tmp_path / "untagged.jsonl",
        [{"post_id": "2", "prediction": "significant", "rank": "headline"}],
    )
    lowercase = _prediction_file(
        tmp_path / "lowercase.jsonl",
        [{"post_id": "2", "prediction": "significant", "rank": "headline", "tickers": ["mu"]}],
    )

    route_predictions(conn, "2026-07-20-morning", "judge", tagged)
    route_predictions(conn, "2026-07-20-morning", "judge", untagged)

    stored = conn.execute("SELECT tickers FROM x_route_decisions WHERE post_id = '1'").fetchone()
    assert stored == ('["MU", "NVDA"]',)
    assert "WARNING: 1 significant posts have no tickers list" in capsys.readouterr().out
    with pytest.raises(ValueError, match="uppercase"):
        route_predictions(conn, "2026-07-20-morning", "judge", lowercase)
    conn.close()


def test_route_rejects_unknown_post(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")
    _run(conn, "2026-07-20-morning")
    source = _prediction_file(
        tmp_path / "predictions.jsonl", [{"post_id": "missing", "prediction": "skip"}]
    )

    with pytest.raises(ValueError, match="unknown post_id"):
        route_predictions(conn, "2026-07-20-morning", "judge", source)
    conn.close()


def test_route_rejects_cross_run_and_same_run_replaces_without_touching_label(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "synthetic.db")
    insert_new_posts(conn, [_post("1", "claim")])
    _run(conn, "2026-07-20-morning")
    _run(conn, "2026-07-20-midday")
    first = _prediction_file(
        tmp_path / "first.jsonl",
        [{"post_id": "1", "prediction": "significant", "rank": "notable", "tickers": []}],
    )
    replacement = _prediction_file(
        tmp_path / "replacement.jsonl", [{"post_id": "1", "prediction": "skip"}]
    )

    route_predictions(conn, "2026-07-20-morning", "judge-1", first)
    route_predictions(conn, "2026-07-20-morning", "judge-2", replacement)
    assert conn.execute(
        "SELECT route, rank, predictor FROM x_route_decisions WHERE post_id = '1'"
    ).fetchone() == ("skip", "", "judge-2")
    assert (
        conn.execute("SELECT review_status FROM x_posts WHERE post_id = '1'").fetchone()[0]
        == "unreviewed"
    )

    with pytest.raises(ValueError, match="already routed"):
        route_predictions(conn, "2026-07-20-midday", "judge-3", first)
    conn.close()


def test_notes_and_renderers_are_deterministic_and_carry_pending_articles(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "synthetic.db")
    upsert_account(conn, Account(handle="analyst", user_id="1"))
    insert_new_posts(conn, [_post("1", "headline claim"), _post("2", "linked article")])
    _run(conn, "2026-07-20-morning", "routed")
    conn.execute(
        """
        INSERT INTO x_route_decisions
            (post_id, run_id, route, rank, reason, predictor, decided_at)
        VALUES ('1', '2026-07-20-morning', 'digest', 'headline', 'new evidence', 'judge', ?),
               ('2', '2026-07-20-morning', 'article_queue', '', '', 'code:link_only', ?)
        """,
        (datetime.now(UTC).isoformat(), datetime.now(UTC).isoformat()),
    )
    conn.execute(
        "INSERT INTO x_article_queue (post_id, queued_at) VALUES ('2', '2026-07-19T15:00:00+00:00')"
    )
    conn.commit()
    store_note(conn, date(2026, 7, 20), "morning", "judge", "first")
    store_note(conn, date(2026, 7, 20), "morning", "judge", "refined synthesis")
    store_note(conn, date(2026, 7, 20), "weekly", "weekly-judge", "weekly synthesis")

    daily_path = tmp_path / "daily.md"
    first = render_digest(conn, date(2026, 7, 20), daily_path)
    second = render_digest(conn, date(2026, 7, 20), daily_path)
    weekly = render_weekly(conn, date(2026, 7, 20), tmp_path / "weekly.md")

    assert first == second
    assert first.startswith("# X digest: 2026-07-20 ACTIONABLE\n")
    assert "## Actionable ACTIONABLE" not in first
    assert all(
        section in first
        for section in (
            "## Actionable",
            "## Notable",
            "## Context",
            "## Article queue",
            "## Synthesis",
            "## Ops",
        )
    )
    assert "refined synthesis" in first and "first" not in first
    assert "https://x.com/analyst/status/2" in first
    assert all(
        section in weekly
        for section in (
            "## Headlines",
            "## Per-account counts",
            "## Article queue",
            "## Synthesis",
            "## Ops",
        )
    )
    assert "weekly synthesis" in weekly
    conn.close()


def test_digest_has_no_actionable_marker_without_headlines(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")

    text = render_digest(conn, date(2026, 7, 20), tmp_path / "digest.md")

    assert text.startswith("# X digest: 2026-07-20\n")
    assert "ACTIONABLE" not in text
    assert "## Calendar" not in text
    conn.close()


def test_digest_renders_calendar_events_in_next_seven_days(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")
    conn.executemany(
        """
        INSERT INTO calendar_events
            (event_type, ticker, event_date, label, source, fetched_at)
        VALUES ('earnings', 'NVDA', ?, 'estimated', 'test', '2026-01-01')
        """,
        [("2026-07-20",), ("2026-07-26",), ("2026-07-27",)],
    )

    text = render_digest(conn, date(2026, 7, 20), tmp_path / "digest.md")

    assert "## Calendar" in text
    assert "2026-07-20 | earnings | NVDA | estimated" in text
    assert "2026-07-26 | earnings | NVDA | estimated" in text
    assert "2026-07-27" not in text
    conn.close()


def test_default_digest_path_is_gitignored() -> None:
    result = subprocess.run(
        ["git", "check-ignore", "data/digests/x.md"],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0


def test_download_media_writes_files_and_failure_markers(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    first_post = {
        "post_id": "1",
        "media": [
            {"url": "https://pbs.twimg.com/media/a.jpg", "media_type": "photo"},
            {"url": "https://pbs.twimg.com/media/b.png?name=large", "media_type": "photo"},
            {"url": "https://video.twimg.com/clip", "media_type": "video"},
        ],
    }
    (run_dir / "batch_001.jsonl").write_text(
        json.dumps(first_post) + "\n" + json.dumps({"post_id": "2", "media": []}) + "\n",
        encoding="utf-8",
    )

    def fetch(url: str) -> bytes:
        if url.endswith("b.png?name=large"):
            raise OSError("boom")
        return b"bytes"

    first = download_media(run_dir, fetch)
    second = download_media(run_dir, fetch)

    assert first == {"downloaded": 2, "cached": 0, "failed": 1}
    assert (run_dir / "media" / "1_1.jpg").read_bytes() == b"bytes"
    assert (run_dir / "media" / "1_3.jpg").exists()
    assert "boom" in (run_dir / "media" / "1_2.png.failed").read_text(encoding="utf-8")
    assert second == {"downloaded": 0, "cached": 2, "failed": 1}


def test_download_media_requires_batches(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no batch exports"):
        download_media(tmp_path, lambda url: b"")


def test_render_digest_marks_earlier_exported_run_failed_once_later_slot_completes(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "synthetic.db")
    conn.executemany(
        """
        INSERT INTO x_runs (run_id, slot, started_at, finished_at, status)
        VALUES (?, ?, ?, ?, ?)
        """,
        [
            (
                "2026-07-20-morning",
                "morning",
                "2026-07-20T12:45:00+00:00",
                "2026-07-20T12:50:00+00:00",
                "digested",
            ),
            (
                "2026-07-20-midday",
                "midday",
                "2026-07-20T16:30:00+00:00",
                "2026-07-20T16:30:05+00:00",
                "exported",
            ),
            (
                "2026-07-20-afternoon",
                "afternoon",
                "2026-07-20T18:15:00+00:00",
                "2026-07-20T18:20:00+00:00",
                "routed",
            ),
        ],
    )
    conn.commit()
    digest_path = tmp_path / "2026-07-20.md"

    first = render_digest(conn, date(2026, 7, 20), digest_path)
    second = render_digest(conn, date(2026, 7, 20), digest_path)

    statuses = dict(conn.execute("SELECT run_id, status FROM x_runs").fetchall())
    assert statuses == {
        "2026-07-20-morning": "digested",
        "2026-07-20-midday": "failed",
        "2026-07-20-afternoon": "digested",
    }
    assert "midday: fetched=0 exported=0 routed=0 reads_used=0 status=failed" in first
    assert first == second
    conn.close()


def test_render_digest_keeps_later_in_progress_exported_run(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")
    conn.executemany(
        """
        INSERT INTO x_runs (run_id, slot, started_at, finished_at, status)
        VALUES (?, ?, ?, ?, ?)
        """,
        [
            (
                "2026-07-20-morning",
                "morning",
                "2026-07-20T12:45:00+00:00",
                "2026-07-20T12:50:00+00:00",
                "digested",
            ),
            (
                "2026-07-20-midday",
                "midday",
                "2026-07-20T16:30:00+00:00",
                "2026-07-20T16:30:05+00:00",
                "exported",
            ),
        ],
    )
    conn.commit()

    render_digest(conn, date(2026, 7, 20), tmp_path / "2026-07-20.md")

    status = conn.execute(
        "SELECT status FROM x_runs WHERE run_id = '2026-07-20-midday'"
    ).fetchone()[0]
    assert status == "exported"
    conn.close()


def test_cycle_sweeps_unrouted_posts_across_consecutive_exported_runs(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")
    base = datetime.now(UTC) - timedelta(hours=4)
    conn.executemany(
        """
        INSERT INTO x_runs (run_id, slot, started_at, finished_at, status)
        VALUES (?, ?, ?, ?, ?)
        """,
        [
            (
                "2026-07-20-morning",
                "morning",
                base.isoformat(),
                (base + timedelta(minutes=5)).isoformat(),
                "digested",
            ),
            (
                "2026-07-20-midday",
                "midday",
                (base + timedelta(hours=1)).isoformat(),
                (base + timedelta(hours=1, seconds=5)).isoformat(),
                "exported",
            ),
            (
                "2026-07-20-afternoon",
                "afternoon",
                (base + timedelta(hours=2)).isoformat(),
                (base + timedelta(hours=2, seconds=5)).isoformat(),
                "exported",
            ),
        ],
    )
    insert_new_posts(
        conn,
        [
            _post("midday_post", "from midday", fetched_at=base + timedelta(hours=1, seconds=2)),
            _post(
                "afternoon_post",
                "from afternoon",
                fetched_at=base + timedelta(hours=2, seconds=2),
            ),
        ],
    )
    conn.commit()
    out = tmp_path / "close"

    cycle(conn, "close", date(2026, 7, 20), out, lambda _: None)

    exported_ids = [
        json.loads(line)["post_id"]
        for line in (out / "batch_001.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert exported_ids == ["afternoon_post", "midday_post"]
    conn.close()


def test_a_quota_refusal_mid_fetch_exports_what_was_fetched_and_warns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = connect(tmp_path / "quota.db")

    def partial(target: sqlite3.Connection) -> None:
        insert_new_posts(target, [_post("1", "fetched before the cap")])
        record_post_reads(target, 2)
        raise XApiQuotaError(402, "UsageCapExceeded")

    cycle(conn, "morning", date(2026, 7, 20), tmp_path / "out", partial)

    assert conn.execute("SELECT posts_fetched, posts_exported, status FROM x_runs").fetchone() == (
        1,
        1,
        "exported",
    )
    assert "budget warning: X API returned HTTP 402" in capsys.readouterr().out
    conn.close()


def test_a_quota_refusal_before_any_post_records_the_run_failed_without_a_digest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = connect(tmp_path / "empty-quota.db")

    def immediate_refusal(target: sqlite3.Connection) -> None:
        raise XApiQuotaError(429, "TooManyRequests")

    cycle(conn, "morning", date(2026, 7, 20), tmp_path / "out", immediate_refusal)

    assert conn.execute("SELECT posts_fetched, posts_exported, status FROM x_runs").fetchone() == (
        0,
        0,
        "failed",
    )
    assert "budget warning: X API returned HTTP 429" in capsys.readouterr().out
    conn.close()


def test_cycle_resumes_a_started_run_the_task_scheduler_killed(tmp_path: Path) -> None:
    conn = connect(tmp_path / "stale.db")
    conn.execute(
        "INSERT INTO x_runs (run_id, slot, started_at) VALUES ('2026-07-20-morning', 'morning', ?)",
        ((datetime.now(UTC) - timedelta(minutes=46)).isoformat(),),
    )
    conn.commit()

    cycle(conn, "morning", date(2026, 7, 20), tmp_path / "out", lambda _: None)

    assert conn.execute("SELECT status FROM x_runs").fetchone()[0] == "exported"
    conn.close()


def test_cycle_still_crashes_for_a_started_run_that_is_plausibly_alive(tmp_path: Path) -> None:
    conn = connect(tmp_path / "fresh.db")
    conn.execute(
        "INSERT INTO x_runs (run_id, slot, started_at) VALUES ('2026-07-20-morning', 'morning', ?)",
        ((datetime.now(UTC) - timedelta(minutes=20)).isoformat(),),
    )
    conn.commit()

    with pytest.raises(RuntimeError, match="stuck"):
        cycle(conn, "morning", date(2026, 7, 20), tmp_path / "out", lambda _: None)
    conn.close()


def test_digests_carry_only_recently_queued_articles(tmp_path: Path) -> None:
    conn = connect(tmp_path / "articles.db")
    insert_new_posts(conn, [_post("fresh", "fresh link"), _post("week", "week link")])
    insert_new_posts(conn, [_post("old", "old link"), _post("later", "later link")])
    conn.executemany(
        "INSERT INTO x_article_queue (post_id, queued_at) VALUES (?, ?)",
        [
            ("later", "2026-07-21T15:00:00+00:00"),
            ("fresh", "2026-07-19T15:00:00+00:00"),
            ("week", "2026-07-15T15:00:00+00:00"),
            ("old", "2026-07-01T15:00:00+00:00"),
        ],
    )
    conn.commit()

    daily = render_digest(conn, date(2026, 7, 20), tmp_path / "daily.md")
    weekly = render_weekly(conn, date(2026, 7, 20), tmp_path / "weekly.md")

    daily_queue = daily.split("## Article queue")[1].split("## Synthesis")[0]
    weekly_queue = weekly.split("## Article queue")[1].split("## Synthesis")[0]
    assert "status/fresh" in daily_queue
    assert "status/week" not in daily_queue and "status/old" not in daily_queue
    assert "status/fresh" in weekly_queue and "status/week" in weekly_queue
    assert "status/old" not in weekly_queue
    assert "status/later" not in daily_queue and "status/later" not in weekly_queue
    conn.close()


def test_cycle_expires_articles_left_pending_for_two_weeks(tmp_path: Path) -> None:
    conn = connect(tmp_path / "expiry.db")
    now = datetime.now(UTC)
    conn.executemany(
        "INSERT INTO x_article_queue (post_id, queued_at) VALUES (?, ?)",
        [
            ("stale", (now - timedelta(days=15)).isoformat()),
            ("recent", (now - timedelta(days=2)).isoformat()),
        ],
    )
    conn.commit()

    cycle(conn, "morning", date(2026, 7, 20), tmp_path / "out", lambda _: None)

    assert conn.execute(
        "SELECT post_id, status FROM x_article_queue ORDER BY post_id"
    ).fetchall() == [("recent", "pending"), ("stale", "expired")]
    conn.close()


def test_a_resumed_digester_run_counts_as_in_flight_and_keeps_its_earlier_posts(
    tmp_path: Path,
) -> None:
    from app.reason.run import _completed_digest_runs

    conn = connect(tmp_path / "resumed.db")
    killed_at = datetime.now(UTC) - timedelta(minutes=50)
    insert_new_posts(conn, [_post("early", "fetched before the kill", fetched_at=killed_at)])
    conn.execute(
        "INSERT INTO x_runs (run_id, slot, started_at) VALUES ('2026-07-20-morning', 'morning', ?)",
        ((killed_at - timedelta(minutes=1)).isoformat(),),
    )
    conn.commit()
    seen: list[str] = []

    def fetch(target: sqlite3.Connection) -> None:
        try:
            _completed_digest_runs(
                target, date(2026, 7, 20), tmp_path / "2026-07-20.md", allow_missing_digest=True
            )
        except ValueError as error:
            seen.append(str(error))

    cycle(conn, "morning", date(2026, 7, 20), tmp_path / "out", fetch)

    assert seen and "aren't complete" in seen[0]
    assert conn.execute("SELECT posts_fetched, status FROM x_runs").fetchone() == (1, "exported")
    conn.close()


def test_a_standalone_fetch_stops_cleanly_on_a_quota_refusal_and_keeps_what_it_fetched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys
    from functools import partial

    from app.x import run as x_run

    database = tmp_path / "standalone.db"
    with closing(connect(database)) as setup:
        upsert_account(setup, Account(handle="core", user_id="1", tier="core"))
        upsert_account(setup, Account(handle="scan", user_id="2", tier="scan"))

    def fetch(
        user_id: str,
        handle: str,
        since_id: str | None,
        start_time: datetime | None,
        exclude_replies: bool = False,
    ) -> FetchResult:
        if handle == "scan":
            raise XApiQuotaError(402, "UsageCapExceeded")
        return FetchResult([_post("kept", "fetched before the cap", handle=handle)], 1)

    monkeypatch.setattr(
        x_run, "_cmd_fetch", partial(x_run._cmd_fetch, resolve_ids=lambda _: {}, fetch_posts=fetch)
    )
    monkeypatch.setattr(sys, "argv", ["x", "--db", str(database), "fetch"])

    x_run.main()

    assert "budget warning: X API returned HTTP 402" in capsys.readouterr().out
    with closing(connect(database)) as conn:
        assert conn.execute("SELECT post_id FROM x_posts").fetchall() == [("kept",)]


def test_a_cycle_started_while_another_holds_the_x_lock_exits_without_writing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from typing import cast

    database = tmp_path / "race.db"
    with closing(connect(database)) as setup:
        setup.execute(
            "INSERT INTO x_runs (run_id, slot, started_at) VALUES (?, 'morning', ?)",
            ("2026-07-20-morning", (datetime.now(UTC) - timedelta(minutes=50)).isoformat()),
        )
        setup.commit()
    fetches: list[str] = []

    class InterleavedConnection:
        """Starts worker B's cycle right after worker A has read the run."""

        def __init__(self, inner: sqlite3.Connection) -> None:
            self.inner = inner
            self.interleaved = False

        def execute(self, sql: str, *args: object) -> sqlite3.Cursor:
            cursor = self.inner.execute(sql, *args)  # type: ignore[arg-type]
            if "FROM x_runs WHERE run_id = ?" in " ".join(sql.split()) and not self.interleaved:
                self.interleaved = True
                rows = cursor.fetchall()
                with closing(connect(database)) as other:
                    cycle(
                        other,
                        "morning",
                        date(2026, 7, 20),
                        tmp_path / "b",
                        lambda _: fetches.append("b"),
                    )
                return cast(sqlite3.Cursor, _Rows(rows))
            return cursor

        def __getattr__(self, name: str) -> object:
            return getattr(self.inner, name)

    class _Rows:
        def __init__(self, rows: list[object]) -> None:
            self.rows = rows

        def fetchone(self) -> object:
            return self.rows[0] if self.rows else None

    with closing(connect(database)) as conn:
        worker_a = cast(sqlite3.Connection, InterleavedConnection(conn))
        cycle(worker_a, "morning", date(2026, 7, 20), tmp_path / "a", lambda _: fetches.append("a"))

        assert fetches == ["a"]
        assert "another X cycle is running" in capsys.readouterr().out
        assert conn.execute("SELECT status FROM x_runs").fetchone() == ("exported",)
        assert not (tmp_path / "b").exists()


def _stale_morning(conn: sqlite3.Connection) -> str:
    started = (datetime.now(UTC) - timedelta(minutes=50)).isoformat()
    conn.execute(
        "INSERT INTO x_runs (run_id, slot, started_at, activity_at) "
        "VALUES ('2026-07-20-morning', 'morning', ?, ?)",
        (started, started),
    )
    conn.commit()
    return started


def test_a_later_slot_cannot_start_while_a_stale_run_recovers_and_runs_after_it(
    tmp_path: Path,
) -> None:
    from app.reason.run import _completed_digest_runs

    database = tmp_path / "overlap.db"
    with closing(connect(database)) as setup:
        _stale_morning(setup)

    def midday_fetch(target: sqlite3.Connection) -> None:
        insert_new_posts(target, [_post("mid", "midday evidence")])

    def morning_fetch(target: sqlite3.Connection) -> None:
        with closing(connect(database)) as other:
            cycle(other, "midday", date(2026, 7, 20), tmp_path / "midday", midday_fetch)
        insert_new_posts(target, [_post("late", "fetched while midday was refused")])

    with closing(connect(database)) as conn:
        cycle(conn, "morning", date(2026, 7, 20), tmp_path / "morning", morning_fetch)

        assert conn.execute("SELECT run_id, status FROM x_runs").fetchall() == [
            ("2026-07-20-morning", "exported")
        ]
        assert '"post_id": "late"' in (tmp_path / "morning" / "batch_001.jsonl").read_text(
            encoding="utf-8"
        )

        conn.execute("UPDATE x_runs SET status='digested'")
        conn.commit()
        cycle(conn, "midday", date(2026, 7, 20), tmp_path / "midday", midday_fetch)
        conn.execute("UPDATE x_runs SET status='digested' WHERE run_id='2026-07-20-midday'")
        conn.commit()
        digest = tmp_path / "2026-07-20.md"
        digest.write_text("# digest\n", encoding="utf-8")
        assert sorted(_completed_digest_runs(conn, date(2026, 7, 20), digest)) == [
            "2026-07-20-midday",
            "2026-07-20-morning",
        ]


def test_the_x_lock_frees_when_its_holder_is_killed_and_blocks_writers_while_held(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys

    from app.x.pipeline import x_lock_path

    database = tmp_path / "lock.db"
    with closing(connect(database)) as setup:
        setup.execute(
            "INSERT INTO x_article_queue (post_id, queued_at) VALUES ('stale', ?)",
            ((datetime.now(UTC) - timedelta(days=20)).isoformat(),),
        )
        setup.commit()
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys, time; from pathlib import Path; "
            "from app.broker.valuation import exclusive\n"
            "with exclusive(Path(sys.argv[1])) as held:\n"
            "    print(held, flush=True); time.sleep(120)",
            str(x_lock_path(database)),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "True"
        with closing(connect(database)) as conn:
            cycle(conn, "morning", date(2026, 7, 20), tmp_path / "held", lambda _: None)
            assert "another X cycle is running" in capsys.readouterr().out
            assert conn.execute("SELECT COUNT(*) FROM x_runs").fetchone()[0] == 0
            assert conn.execute("SELECT status FROM x_article_queue").fetchone() == ("pending",)
    finally:
        holder.kill()
        holder.wait()
        assert holder.stdout is not None
        holder.stdout.close()

    with closing(connect(database)) as conn:
        cycle(conn, "morning", date(2026, 7, 20), tmp_path / "freed", lambda _: None)
        assert conn.execute("SELECT status FROM x_runs").fetchone() == ("exported",)


def test_recovery_leaves_another_run_s_batches_in_a_shared_directory_alone(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "shared.db")
    _stale_morning(conn)
    conn.execute(
        "INSERT INTO x_article_queue (post_id, queued_at) VALUES ('old', ?)",
        ((datetime.now(UTC) - timedelta(days=20)).isoformat(),),
    )
    conn.commit()
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "batch_001.jsonl").write_text('{"post_id": "owner"}\n', encoding="utf-8")
    (shared / ".x-run").write_text("2026-07-19-close", encoding="utf-8")

    with pytest.raises(ValueError, match="another run"):
        cycle(conn, "morning", date(2026, 7, 20), shared, lambda _: None)

    assert (shared / "batch_001.jsonl").read_text(encoding="utf-8") == '{"post_id": "owner"}\n'
    assert conn.execute("SELECT status FROM x_runs").fetchone() == ("started",)
    assert conn.execute("SELECT status FROM x_article_queue").fetchone() == ("pending",)
    conn.close()


def test_a_run_of_the_same_name_from_another_database_leaves_a_shared_export_alone(
    tmp_path: Path,
) -> None:
    shared = tmp_path / "shared"

    def fetch_one(post_id: str) -> Callable[[sqlite3.Connection], None]:
        def fetch(target: sqlite3.Connection) -> None:
            insert_new_posts(target, [_post(post_id, f"post {post_id}")])

        return fetch

    with closing(connect(tmp_path / "first.db")) as first:
        cycle(first, "morning", date(2026, 7, 20), shared, fetch_one("db1"))
    with closing(connect(tmp_path / "second.db")) as second:
        _stale_morning(second)
        with pytest.raises(ValueError, match="another run"):
            cycle(second, "morning", date(2026, 7, 20), shared, fetch_one("db2"))

    assert '"post_id": "db1"' in (shared / "batch_001.jsonl").read_text(encoding="utf-8")


def test_a_stale_run_is_not_resumed_once_a_later_slot_has_routed_its_own_articles(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "intervening.db")
    _stale_morning(conn)

    def midday_fetch(target: sqlite3.Connection) -> None:
        insert_new_posts(target, [_post("link", "https://example.com/a")])

    cycle(conn, "midday", date(2026, 7, 20), tmp_path / "midday", midday_fetch)
    fetches: list[str] = []

    cycle(conn, "morning", date(2026, 7, 20), tmp_path / "morning", lambda _: fetches.append("x"))

    assert fetches == []
    assert conn.execute(
        "SELECT status FROM x_runs WHERE run_id='2026-07-20-morning'"
    ).fetchone() == ("failed",)
    conn.close()


def test_a_resumed_run_refused_by_x_before_any_new_post_is_failed_not_exported(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "resumed-quota.db")
    _stale_morning(conn)
    insert_new_posts(conn, [_post("routed", "already decided")])
    conn.execute(
        "INSERT INTO x_route_decisions (post_id, run_id, route, predictor, decided_at) "
        "VALUES ('routed', '2026-07-20-morning', 'skip', 'judge', ?)",
        (datetime.now(UTC).isoformat(),),
    )
    conn.commit()

    def refused(target: sqlite3.Connection) -> None:
        raise XApiQuotaError(402, "UsageCapExceeded")

    cycle(conn, "morning", date(2026, 7, 20), tmp_path / "out", refused)

    assert conn.execute("SELECT posts_fetched, status FROM x_runs").fetchone() == (0, "failed")
    conn.close()


def test_a_stale_run_interrupted_mid_export_recovers_into_its_own_directory(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "interrupted.db")
    _stale_morning(conn)
    out = tmp_path / "2026-07-20-morning"
    out.mkdir()
    (out / ".x-run").write_text(
        f"2026-07-20-morning\n{(tmp_path / 'interrupted.db').resolve()}", encoding="utf-8"
    )
    (out / "batch_001.jsonl").write_text('{"post_id": "partial"}\n', encoding="utf-8")

    def recovery_fetch(target: sqlite3.Connection) -> None:
        insert_new_posts(target, [_post("fresh", "fetched on recovery")])

    cycle(conn, "morning", date(2026, 7, 20), out, recovery_fetch)

    assert conn.execute("SELECT status FROM x_runs").fetchone() == ("exported",)
    exported = (out / "batch_001.jsonl").read_text(encoding="utf-8")
    assert '"post_id": "fresh"' in exported and "partial" not in exported
    conn.close()


def test_a_standalone_fetch_stands_aside_without_writing_while_an_x_cycle_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys
    from functools import partial

    from app.broker.valuation import exclusive
    from app.x import run as x_run
    from app.x.pipeline import x_lock_path

    database = tmp_path / "standalone-lock.db"
    with closing(connect(database)) as setup:
        upsert_account(setup, Account(handle="core", user_id="1", tier="core"))
    fetched: list[str] = []

    def fetch(
        user_id: str,
        handle: str,
        since_id: str | None,
        start_time: datetime | None,
        exclude_replies: bool = False,
    ) -> FetchResult:
        fetched.append(handle)
        return FetchResult([_post("p", "post", handle=handle)], 1)

    monkeypatch.setattr(
        x_run, "_cmd_fetch", partial(x_run._cmd_fetch, resolve_ids=lambda _: {}, fetch_posts=fetch)
    )
    monkeypatch.setattr(sys, "argv", ["x", "--db", str(database), "fetch"])

    with exclusive(x_lock_path(database)) as held:
        assert held
        x_run.main()

    assert fetched == []
    assert "another X cycle is running" in capsys.readouterr().out


def _routed_headline(conn: sqlite3.Connection, run_id: str, post_id: str, tmp_path: Path) -> None:
    insert_new_posts(conn, [_post(post_id, f"headline {post_id}")])
    if conn.execute("SELECT 1 FROM x_runs WHERE run_id=?", (run_id,)).fetchone() is None:
        _run(conn, run_id)
    route_predictions(
        conn,
        run_id,
        "judge",
        _prediction_file(
            tmp_path / f"{post_id}.jsonl",
            [
                {
                    "post_id": post_id,
                    "prediction": "significant",
                    "rank": "headline",
                    "reason": "new",
                    "tickers": ["NVDA"],
                }
            ],
        ),
    )


def test_a_route_or_render_during_another_render_waits_and_never_publishes_an_older_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.x import pipeline

    database = tmp_path / "publish.db"
    digest = tmp_path / "2026-07-20.md"
    with closing(connect(database)) as setup:
        _routed_headline(setup, "2026-07-20-morning", "101", tmp_path)
        insert_new_posts(setup, [_post("102", "headline 102")])
        _run(setup, "2026-07-20-midday")
    monkeypatch.setattr(pipeline, "X_LOCK_WAIT_SECONDS", 0.2)
    reads = reads_remaining
    interleaved: list[str] = []

    def midday_publishes_mid_render(conn: sqlite3.Connection, month: str | None = None) -> int:
        if not interleaved:
            interleaved.append("midday")
            with closing(connect(database)) as other:
                with pytest.raises(RuntimeError, match="X lock"):
                    _routed_headline(other, "2026-07-20-midday", "102", tmp_path)
                with pytest.raises(RuntimeError, match="X lock"):
                    render_digest(other, date(2026, 7, 20), digest)
        return reads(conn) if month is None else reads(conn, month)

    monkeypatch.setattr("app.x.pipeline.reads_remaining", midday_publishes_mid_render)
    with closing(connect(database)) as conn:
        render_digest(conn, date(2026, 7, 20), digest)
        monkeypatch.setattr("app.x.pipeline.reads_remaining", reads)

        assert dict(conn.execute("SELECT run_id, status FROM x_runs").fetchall()) == {
            "2026-07-20-morning": "digested",
            "2026-07-20-midday": "exported",
        }
        _routed_headline(conn, "2026-07-20-midday", "102", tmp_path)
        render_digest(conn, date(2026, 7, 20), digest)

    text = digest.read_text(encoding="utf-8")
    assert "status/101" in text and "status/102" in text


def test_a_render_marks_digested_only_the_runs_whose_evidence_it_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "exact.db"
    digest = tmp_path / "2026-07-20.md"
    with closing(connect(database)) as setup:
        _routed_headline(setup, "2026-07-20-morning", "101", tmp_path)
        _run(setup, "2026-07-20-midday")
    import os

    replace = os.replace

    def routed_behind_the_lock(source: str, target: str) -> None:
        replace(source, target)
        with closing(connect(database)) as other:
            other.execute("UPDATE x_runs SET status='routed' WHERE run_id='2026-07-20-midday'")
            other.commit()

    monkeypatch.setattr("app.x.pipeline.os.replace", routed_behind_the_lock)
    with closing(connect(database)) as conn:
        render_digest(conn, date(2026, 7, 20), digest)

        assert dict(conn.execute("SELECT run_id, status FROM x_runs").fetchall()) == {
            "2026-07-20-morning": "digested",
            "2026-07-20-midday": "routed",
        }


def test_verify_re_renders_a_digested_run_whose_evidence_the_digest_file_lacks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = connect(tmp_path / "verify.db")
    _routed_headline(conn, "2026-07-20-morning", "101", tmp_path)
    render_digest(conn, date(2026, 7, 20), tmp_path / "2026-07-20.md")
    (tmp_path / "2026-07-20.md").write_text("# X digest: 2026-07-20\n", encoding="utf-8")

    _cmd_verify(conn, "morning", date(2026, 7, 20), str(tmp_path))

    assert "status/101" in (tmp_path / "2026-07-20.md").read_text(encoding="utf-8")
    assert "re-rendered" in capsys.readouterr().out
    conn.close()


def test_a_cycle_whose_export_directory_another_cycle_holds_exits_without_writing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from app.broker.valuation import exclusive

    conn = connect(tmp_path / "second.db")
    out = tmp_path / "shared"
    fetches: list[str] = []

    with exclusive(out.with_name(out.name + ".x-cycle.lock")) as held:
        assert held
        cycle(conn, "morning", date(2026, 7, 20), out, lambda _: fetches.append("fetched"))

    assert fetches == []
    assert "another X cycle is writing" in capsys.readouterr().out
    assert conn.execute("SELECT COUNT(*) FROM x_runs").fetchone() == (0,)
    assert not out.exists()
    conn.close()


def test_render_digest_retries_a_swap_a_reader_briefly_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    conn = connect(tmp_path / "synthetic.db")
    _run(conn, "2026-07-20-morning", "routed")
    replace = os.replace
    calls: list[str] = []
    sleeps: list[float] = []

    def blocked_once(source: str, target: str) -> None:
        calls.append(target)
        if len(calls) == 1:
            raise PermissionError(13, "in use")
        replace(source, target)

    monkeypatch.setattr("app.x.pipeline.os.replace", blocked_once)
    monkeypatch.setattr("app.x.pipeline.time.sleep", sleeps.append)

    render_digest(conn, date(2026, 7, 20), tmp_path / "digest.md")

    assert (tmp_path / "digest.md").is_file()
    assert conn.execute("SELECT status FROM x_runs").fetchone() == ("digested",)
    assert len(sleeps) == 1
    conn.close()


def test_render_digest_that_cannot_swap_raises_and_leaves_no_transaction_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _superseded_morning_and_routed_midday(tmp_path / "synthetic.db")
    conn = connect(tmp_path / "synthetic.db")

    def always_blocked(source: str, target: str) -> None:
        raise PermissionError(13, "in use")

    monkeypatch.setattr("app.x.pipeline.os.replace", always_blocked)
    monkeypatch.setattr("app.x.pipeline.time.sleep", lambda seconds: None)

    with pytest.raises(PermissionError):
        render_digest(conn, date(2026, 7, 20), tmp_path / "digest.md")

    assert conn.in_transaction is False
    assert dict(conn.execute("SELECT run_id, status FROM x_runs").fetchall()) == {
        "2026-07-20-morning": "exported",
        "2026-07-20-midday": "routed",
    }
    assert not (tmp_path / "digest.md").exists()
    conn.close()


def test_render_weekly_retries_a_swap_a_reader_briefly_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    conn = connect(tmp_path / "synthetic.db")
    _run(conn, "2026-07-19-weekly", "routed")
    replace = os.replace
    calls: list[str] = []

    def blocked_once(source: str, target: str) -> None:
        calls.append(target)
        if len(calls) == 1:
            raise PermissionError(13, "in use")
        replace(source, target)

    monkeypatch.setattr("app.x.pipeline.os.replace", blocked_once)
    monkeypatch.setattr("app.x.pipeline.time.sleep", lambda seconds: None)

    render_weekly(conn, date(2026, 7, 19), tmp_path / "weekly.md")

    assert (tmp_path / "weekly.md").is_file()
    assert conn.execute("SELECT status FROM x_runs").fetchone() == ("digested",)
    conn.close()


def test_verify_rerenders_when_only_a_longer_post_id_shares_the_url_prefix(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = connect(tmp_path / "verify.db")
    _routed_headline(conn, "2026-07-20-morning", "101", tmp_path)
    conn.execute("UPDATE x_runs SET status = 'digested'")
    conn.commit()
    (tmp_path / "2026-07-20.md").write_text(
        "# X digest: 2026-07-20 ACTIONABLE\n\n## Actionable\n\n"
        "- @analyst | 2026-07-20 | other | new | https://x.com/analyst/status/1019\n",
        encoding="utf-8",
    )

    _cmd_verify(conn, "morning", date(2026, 7, 20), str(tmp_path))

    assert "re-rendered a digest that lacked its routed posts" in capsys.readouterr().out
    assert any(
        line.endswith("| https://x.com/analyst/status/101")
        for line in (tmp_path / "2026-07-20.md").read_text(encoding="utf-8").splitlines()
    )
    conn.close()


def test_verify_does_not_count_a_url_quoted_only_in_the_synthesis(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = connect(tmp_path / "verify.db")
    _routed_headline(conn, "2026-07-20-morning", "101", tmp_path)
    conn.execute("UPDATE x_runs SET status = 'digested'")
    conn.commit()
    (tmp_path / "2026-07-20.md").write_text(
        "# X digest: 2026-07-20\n\n## Actionable\n\n## Article queue\n\n## Synthesis\n\n"
        "### morning (judge)\n\nSee https://x.com/analyst/status/101 for the call.\n",
        encoding="utf-8",
    )

    _cmd_verify(conn, "morning", date(2026, 7, 20), str(tmp_path))

    assert "re-rendered a digest that lacked its routed posts" in capsys.readouterr().out
    conn.close()


def test_verify_waits_for_the_x_lock_and_gives_up_without_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.broker.valuation import exclusive
    from app.x.pipeline import x_lock_path

    database = tmp_path / "verify.db"
    conn = connect(database)
    _run(conn, "2026-07-20-morning", "digested")
    monkeypatch.setattr("app.x.run.X_LOCK_WAIT_SECONDS", 0.1)

    with exclusive(x_lock_path(database)) as held:
        assert held
        with pytest.raises(RuntimeError, match="X lock still held"):
            _cmd_verify(conn, "morning", date(2026, 7, 20), str(tmp_path))

    conn.close()


def _superseded_morning_and_routed_midday(database: Path) -> None:
    with closing(connect(database)) as setup:
        setup.executemany(
            """
            INSERT INTO x_runs (run_id, slot, started_at, finished_at, status)
            VALUES (?, ?, ?, ?, ?)
            """,
            [
                (
                    "2026-07-20-morning",
                    "morning",
                    "2026-07-20T12:45:00+00:00",
                    "2026-07-20T12:50:00+00:00",
                    "exported",
                ),
                (
                    "2026-07-20-midday",
                    "midday",
                    "2026-07-20T16:30:00+00:00",
                    "2026-07-20T16:35:00+00:00",
                    "routed",
                ),
            ],
        )
        setup.commit()


def test_digest_render_to_another_path_is_a_preview_that_certifies_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys

    from app.x import run as x_run

    database = tmp_path / "preview.db"
    _superseded_morning_and_routed_midday(database)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        ["x", "--db", str(database), "digest-render", "--date", "2026-07-20", "--out", "p.md"],
    )

    x_run.main()

    assert (tmp_path / "p.md").is_file()
    assert "preview" in capsys.readouterr().out
    with closing(connect(database)) as conn:
        assert dict(conn.execute("SELECT run_id, status FROM x_runs").fetchall()) == {
            "2026-07-20-morning": "exported",
            "2026-07-20-midday": "routed",
        }


def test_digest_render_to_the_canonical_path_certifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from app.x import run as x_run

    database = tmp_path / "canonical.db"
    _superseded_morning_and_routed_midday(database)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "x",
            "--db",
            str(database),
            "digest-render",
            "--date",
            "2026-07-20",
            "--out",
            "data/digests/2026-07-20.md",
        ],
    )

    x_run.main()

    with closing(connect(database)) as conn:
        assert dict(conn.execute("SELECT run_id, status FROM x_runs").fetchall()) == {
            "2026-07-20-morning": "failed",
            "2026-07-20-midday": "digested",
        }


def test_weekly_render_to_another_path_is_a_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from app.x import run as x_run

    database = tmp_path / "weekly.db"
    with closing(connect(database)) as setup:
        _run(setup, "2026-07-19-weekly", "routed")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        ["x", "--db", str(database), "weekly-render", "--date", "2026-07-19", "--out", "w.md"],
    )

    x_run.main()

    assert (tmp_path / "w.md").is_file()
    with closing(connect(database)) as conn:
        assert conn.execute("SELECT status FROM x_runs").fetchone() == ("routed",)
