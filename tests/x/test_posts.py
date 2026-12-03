import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime

import pytest

from app.storage.database import connect
from app.x.accounts import Account, upsert_account
from app.x.client import FetchResult, UsageResult
from app.x.posts import (
    MAX_MONTHLY_POST_READS,
    MediaItem,
    XPost,
    insert_new_posts,
    mark_reviewed,
    reads_remaining,
    record_post_reads,
    set_post_reads,
    unreviewed_posts,
    unreviewed_thread_posts,
    update_post_enrichment,
)
from app.x.run import _cmd_fetch, _cmd_rehydrate, _cmd_usage_sync


def make_post(post_id: str = "1", handle: str = "someone") -> XPost:
    return XPost(
        post_id=post_id,
        handle=handle,
        posted_at=datetime(2026, 7, 1, tzinfo=UTC),
        text="hello world",
        url=f"https://x.com/{handle}/status/{post_id}",
        fetched_at=datetime(2026, 7, 1, 1, tzinfo=UTC),
    )


def test_insert_new_posts_ignores_duplicate_post_ids():
    conn = connect(":memory:")
    post = make_post("1")

    first = insert_new_posts(conn, [post])
    second = insert_new_posts(conn, [post, make_post("2")])

    assert first == 1
    assert second == 1
    conn.close()


def test_spend_guard_stops_fetch_before_fake_fetcher_is_called():
    conn = connect(":memory:")
    upsert_account(conn, Account(handle="core1", user_id="uid1", tier="core"))
    record_post_reads(conn, MAX_MONTHLY_POST_READS - 50)

    assert reads_remaining(conn) < 100

    called = False

    def fake_resolve(handles: list[str]) -> dict[str, str]:
        return {}

    def fake_fetch(
        user_id: str,
        handle: str,
        since_id: str | None,
        start_time: datetime | None,
        exclude_replies: bool = False,
    ) -> FetchResult:
        nonlocal called
        called = True
        return FetchResult(posts=[], billed_reads=0)

    _cmd_fetch(conn, resolve_ids=fake_resolve, fetch_posts=fake_fetch)

    assert called is False
    conn.close()


def test_fetch_computes_since_id_numerically_not_lexicographically():
    conn = connect(":memory:")
    upsert_account(conn, Account(handle="core1", user_id="uid1", tier="core"))
    insert_new_posts(
        conn,
        [
            make_post("99999999999", handle="core1"),
            make_post("1900000000000000000", handle="core1"),
        ],
    )

    received_since_ids: list[str | None] = []

    def fake_resolve(handles: list[str]) -> dict[str, str]:
        return {}

    def fake_fetch(
        user_id: str,
        handle: str,
        since_id: str | None,
        start_time: datetime | None,
        exclude_replies: bool = False,
    ) -> FetchResult:
        received_since_ids.append(since_id)
        return FetchResult(posts=[], billed_reads=0)

    _cmd_fetch(
        conn,
        resolve_ids=fake_resolve,
        fetch_posts=fake_fetch,
        now=lambda: datetime(2026, 7, 2, tzinfo=UTC),
    )

    assert received_since_ids == ["1900000000000000000"]
    conn.close()


def test_fetch_uses_recent_window_instead_of_stale_since_id():
    conn = connect(":memory:")
    upsert_account(conn, Account(handle="core1", user_id="uid1", tier="core"))
    insert_new_posts(conn, [make_post("1900000000000000000", handle="core1")])
    received: list[tuple[str | None, datetime | None]] = []

    def fake_fetch(
        user_id: str,
        handle: str,
        since_id: str | None,
        start_time: datetime | None,
        exclude_replies: bool = False,
    ) -> FetchResult:
        received.append((since_id, start_time))
        return FetchResult(posts=[], billed_reads=0)

    _cmd_fetch(
        conn,
        resolve_ids=lambda _: {},
        fetch_posts=fake_fetch,
        now=lambda: datetime(2026, 8, 24, tzinfo=UTC),
    )

    assert received == [(None, datetime(2026, 8, 20, tzinfo=UTC))]
    conn.close()


def test_mark_reviewed_enforces_unreviewed_to_captured_or_skipped_only():
    conn = connect(":memory:")
    insert_new_posts(conn, [make_post("1")])

    mark_reviewed(conn, "1", "captured")

    with pytest.raises(ValueError):
        mark_reviewed(conn, "1", "skipped")
    conn.close()


def test_context_fields_survive_insert_and_unreviewed_posts_round_trip():
    conn = connect(":memory:")
    post = XPost(
        post_id="1",
        handle="someone",
        posted_at=datetime(2026, 7, 1, tzinfo=UTC),
        text="Yes, and TSMC confirmed this",
        url="https://x.com/someone/status/1",
        fetched_at=datetime(2026, 7, 1, 1, tzinfo=UTC),
        conversation_id="100",
        reply_context="TSMC capacity is tight this quarter",
    )

    insert_new_posts(conn, [post])
    fetched = unreviewed_posts(conn)

    assert len(fetched) == 1
    assert fetched[0].conversation_id == "100"
    assert fetched[0].reply_context == "TSMC capacity is tight this quarter"
    conn.close()


def test_media_items_survive_insert_and_unreviewed_posts_round_trip():
    conn = connect(":memory:")
    post = XPost(
        post_id="1",
        handle="someone",
        posted_at=datetime(2026, 7, 1, tzinfo=UTC),
        text="chart attached",
        url="https://x.com/someone/status/1",
        fetched_at=datetime(2026, 7, 1, 1, tzinfo=UTC),
        media=[
            MediaItem(
                url="https://pbs.twimg.com/media/a.jpg", media_type="photo", alt_text="a chart"
            ),
            MediaItem(url="https://pbs.twimg.com/preview/b.jpg", media_type="video"),
        ],
    )

    insert_new_posts(conn, [post])
    fetched = unreviewed_posts(conn)

    assert len(fetched) == 1
    assert fetched[0].media == post.media
    assert all(isinstance(m, MediaItem) for m in fetched[0].media)
    conn.close()


def test_connect_migrates_post_012_schema_db_adding_media_json_column(tmp_path):
    db_path = tmp_path / "post012.db"
    old_conn = sqlite3.connect(db_path)
    old_conn.execute(
        """
        CREATE TABLE x_posts (
            post_id TEXT PRIMARY KEY,
            handle TEXT NOT NULL,
            posted_at TEXT NOT NULL,
            text TEXT NOT NULL,
            url TEXT NOT NULL,
            fetched_at TEXT NOT NULL,
            review_status TEXT NOT NULL DEFAULT 'unreviewed',
            conversation_id TEXT NOT NULL DEFAULT '',
            reply_context TEXT NOT NULL DEFAULT ''
        )
        """
    )
    old_conn.execute(
        """
        INSERT INTO x_posts (post_id, handle, posted_at, text, url, fetched_at)
        VALUES ('1', 'someone', '2026-07-01T00:00:00+00:00', 'hello',
                'https://x.com/x', '2026-07-01T01:00:00+00:00')
        """
    )
    old_conn.commit()
    old_conn.close()

    conn = connect(db_path)

    row = conn.execute(
        "SELECT post_id, handle, media_json FROM x_posts WHERE post_id = '1'"
    ).fetchone()
    assert row == ("1", "someone", "[]")
    conn.close()


def test_connect_migrates_old_schema_db_adding_context_columns(tmp_path):
    db_path = tmp_path / "old.db"
    old_conn = sqlite3.connect(db_path)
    old_conn.execute(
        """
        CREATE TABLE x_posts (
            post_id TEXT PRIMARY KEY,
            handle TEXT NOT NULL,
            posted_at TEXT NOT NULL,
            text TEXT NOT NULL,
            url TEXT NOT NULL,
            fetched_at TEXT NOT NULL,
            review_status TEXT NOT NULL DEFAULT 'unreviewed'
        )
        """
    )
    old_conn.execute(
        """
        INSERT INTO x_posts (post_id, handle, posted_at, text, url, fetched_at)
        VALUES ('1', 'someone', '2026-07-01T00:00:00+00:00', 'hello',
                'https://x.com/x', '2026-07-01T01:00:00+00:00')
        """
    )
    old_conn.commit()
    old_conn.close()

    conn = connect(db_path)

    row = conn.execute(
        "SELECT post_id, handle, conversation_id, reply_context FROM x_posts WHERE post_id = '1'"
    ).fetchone()
    assert row == ("1", "someone", "", "")
    conn.close()


def test_unreviewed_thread_posts_groups_same_handle_same_conversation():
    conn = connect(":memory:")
    insert_new_posts(
        conn,
        [
            make_post("1", handle="someone").model_copy(update={"conversation_id": "100"}),
            make_post("2", handle="someone").model_copy(update={"conversation_id": "100"}),
            make_post("3", handle="someone").model_copy(update={"conversation_id": "200"}),
            make_post("4", handle="other").model_copy(update={"conversation_id": "100"}),
        ],
    )

    thread = unreviewed_thread_posts(conn, "someone", "100", exclude_post_id="1")

    assert [p.post_id for p in thread] == ["2"]
    conn.close()


def test_fetch_records_billed_reads_including_included_tweets():
    conn = connect(":memory:")
    upsert_account(conn, Account(handle="core1", user_id="uid1", tier="core"))

    def fake_resolve(handles: list[str]) -> dict[str, str]:
        return {}

    def fake_fetch(
        user_id: str,
        handle: str,
        since_id: str | None,
        start_time: datetime | None,
        exclude_replies: bool = False,
    ) -> FetchResult:
        return FetchResult(posts=[make_post("1"), make_post("2")], billed_reads=3)

    _cmd_fetch(conn, resolve_ids=fake_resolve, fetch_posts=fake_fetch)

    assert reads_remaining(conn) == MAX_MONTHLY_POST_READS - 3
    conn.close()


def test_set_post_reads_replaces_local_estimate_with_authoritative_usage():
    conn = connect(":memory:")
    record_post_reads(conn, 500)

    set_post_reads(conn, 450)

    assert reads_remaining(conn) == MAX_MONTHLY_POST_READS - 450
    conn.close()


def test_usage_sync_reconciles_reads_and_reports_x_cap(capsys):
    conn = connect(":memory:")
    record_post_reads(conn, 500)

    def fake_fetch_usage() -> UsageResult:
        return UsageResult(post_reads=450, project_cap=2_000_000, cap_reset_day=1)

    _cmd_usage_sync(conn, fetch_usage=fake_fetch_usage)

    assert reads_remaining(conn) == MAX_MONTHLY_POST_READS - 450
    assert capsys.readouterr().out == (
        f"usage sync: used=450 remaining={MAX_MONTHLY_POST_READS - 450} "
        "x_project_cap=2000000 reset_day=1\n"
    )
    conn.close()


def test_usage_sync_accepts_provider_billing_cycle(capsys):
    conn = connect(":memory:")

    def fake_fetch_usage() -> UsageResult:
        return UsageResult(post_reads=450, project_cap=2_000_000, cap_reset_day=15)

    _cmd_usage_sync(conn, fetch_usage=fake_fetch_usage)

    assert reads_remaining(conn) == MAX_MONTHLY_POST_READS - 450
    assert "reset_day=15" in capsys.readouterr().out
    conn.close()


def test_end_to_end_fetch_stores_reply_context_readable_by_pipeline(tmp_path):
    """A reply's parent context survives fetch for the pipeline read side."""
    db_path = tmp_path / "e2e.db"
    conn = connect(db_path)
    upsert_account(conn, Account(handle="core1", user_id="uid1", tier="core"))

    reply_post = XPost(
        post_id="42",
        handle="core1",
        posted_at=datetime(2026, 7, 1, tzinfo=UTC),
        text="Yes, and TSMC confirmed this",
        url="https://x.com/core1/status/42",
        fetched_at=datetime(2026, 7, 1, 1, tzinfo=UTC),
        conversation_id="10",
        reply_context="TSMC capacity is tight this quarter",
    )

    def fake_resolve(handles: list[str]) -> dict[str, str]:
        return {}

    def fake_fetch(
        user_id: str,
        handle: str,
        since_id: str | None,
        start_time: datetime | None,
        exclude_replies: bool = False,
    ) -> FetchResult:
        return FetchResult(posts=[reply_post], billed_reads=2)

    _cmd_fetch(conn, resolve_ids=fake_resolve, fetch_posts=fake_fetch)
    conn.close()

    conn = connect(db_path)
    posts = unreviewed_posts(conn)

    assert len(posts) == 1
    assert posts[0].post_id == "42"
    assert posts[0].reply_context == "TSMC capacity is tight this quarter"
    conn.close()


def test_end_to_end_fetch_stores_media_readable_by_pipeline(tmp_path):
    """A fetched photo attachment survives for the pipeline read side."""
    from app.x.client import _map_tweet

    db_path = tmp_path / "e2e_media.db"
    conn = connect(db_path)
    upsert_account(conn, Account(handle="core1", user_id="uid1", tier="core"))

    fetched_at = datetime(2026, 7, 1, 1, tzinfo=UTC)
    raw_tweet = {
        "id": "43",
        "created_at": "2026-07-01T00:00:00.000Z",
        "text": "capacity chart attached",
        "attachments": {"media_keys": ["3_99"]},
    }
    media_included = {
        "3_99": MediaItem(
            url="https://pbs.twimg.com/media/chart.jpg",
            media_type="photo",
            alt_text="capacity chart",
        )
    }
    photo_post = _map_tweet(raw_tweet, "core1", fetched_at, media_included=media_included)

    def fake_resolve(handles: list[str]) -> dict[str, str]:
        return {}

    def fake_fetch(
        user_id: str,
        handle: str,
        since_id: str | None,
        start_time: datetime | None,
        exclude_replies: bool = False,
    ) -> FetchResult:
        return FetchResult(posts=[photo_post], billed_reads=1)

    _cmd_fetch(conn, resolve_ids=fake_resolve, fetch_posts=fake_fetch)
    conn.close()

    conn = connect(db_path)
    posts = unreviewed_posts(conn)

    assert len(posts) == 1
    assert posts[0].post_id == "43"
    assert [media.model_dump() for media in posts[0].media] == [
        {
            "url": "https://pbs.twimg.com/media/chart.jpg",
            "media_type": "photo",
            "alt_text": "capacity chart",
        }
    ]
    conn.close()


def _enriched_post(post_id: str = "1", handle: str = "someone") -> XPost:
    return make_post(post_id, handle).model_copy(
        update={
            "conversation_id": "100",
            "reply_context": "TSMC capacity is tight this quarter",
            "media": [MediaItem(url="https://pbs.twimg.com/media/a.jpg", media_type="photo")],
        }
    )


def test_update_post_enrichment_writes_enrichment_columns_for_unreviewed_row():
    conn = connect(":memory:")
    insert_new_posts(conn, [make_post("1")])

    result = update_post_enrichment(conn, _enriched_post("1"))

    assert result is True
    row = conn.execute(
        "SELECT conversation_id, reply_context, media_json FROM x_posts WHERE post_id = '1'"
    ).fetchone()
    assert row[0] == "100"
    assert row[1] == "TSMC capacity is tight this quarter"
    assert row[2] != "[]"
    conn.close()


def test_update_post_enrichment_does_not_touch_reviewed_row():
    conn = connect(":memory:")
    insert_new_posts(conn, [make_post("1")])
    mark_reviewed(conn, "1", "significant")

    result = update_post_enrichment(conn, _enriched_post("1"))

    assert result is False
    row = conn.execute(
        "SELECT review_status, conversation_id, reply_context, media_json "
        "FROM x_posts WHERE post_id = '1'"
    ).fetchone()
    assert row == ("significant", "", "", "[]")
    conn.close()


def test_rehydrate_requests_only_empty_conversation_unreviewed_ids_and_writes_enrichment():
    conn = connect(":memory:")
    insert_new_posts(
        conn,
        [
            make_post("1"),  # unreviewed, empty conversation_id -> eligible
            make_post("2").model_copy(update={"conversation_id": "50"}),  # already hydrated
            make_post("3"),  # unreviewed, empty conversation_id -> eligible
        ],
    )
    mark_reviewed(conn, "2", "captured")

    requested_ids: list[list[str]] = []

    def fake_fetch_by_ids(post_ids: list[str]) -> FetchResult:
        requested_ids.append(post_ids)
        return FetchResult(
            posts=[_enriched_post("1"), _enriched_post("3")],
            billed_reads=2,
        )

    _cmd_rehydrate(conn, fetch_by_ids=fake_fetch_by_ids)

    assert requested_ids == [["1", "3"]]
    row1 = conn.execute("SELECT conversation_id FROM x_posts WHERE post_id = '1'").fetchone()
    row3 = conn.execute("SELECT conversation_id FROM x_posts WHERE post_id = '3'").fetchone()
    assert row1[0] == "100"
    assert row3[0] == "100"
    assert reads_remaining(conn) == MAX_MONTHLY_POST_READS - 2
    conn.close()


def test_rehydrate_stops_before_fetching_when_budget_exhausted():
    conn = connect(":memory:")
    insert_new_posts(conn, [make_post("1")])
    record_post_reads(conn, MAX_MONTHLY_POST_READS - 50)

    assert reads_remaining(conn) < 100

    called = False

    def fake_fetch_by_ids(post_ids: list[str]) -> FetchResult:
        nonlocal called
        called = True
        return FetchResult(posts=[], billed_reads=0)

    _cmd_rehydrate(conn, fetch_by_ids=fake_fetch_by_ids)

    assert called is False
    conn.close()


def test_fetch_preserves_original_window_across_pages_and_failure() -> None:
    conn = connect(":memory:")
    upsert_account(conn, Account(handle="someone", user_id="uid", tier="core"))
    windows = []

    def first(user_id, handle, since_id, start_time, exclude_replies=False):
        windows.append((since_id, start_time))
        return FetchResult([make_post("200")], 1, "page2")

    _cmd_fetch(conn, fetch_posts=first)

    def failed(user_id, handle, since_id, start_time, pagination_token, exclude_replies=False):
        assert (since_id, start_time) == windows[0]
        assert pagination_token == "page2"
        raise RuntimeError("network failed")

    with pytest.raises(RuntimeError, match="network failed"):
        _cmd_fetch(conn, fetch_posts=failed)
    assert conn.execute("SELECT next_token FROM x_fetch_checkpoints").fetchone()[0] == "page2"

    def second(user_id, handle, since_id, start_time, pagination_token, exclude_replies=False):
        assert (since_id, start_time) == windows[0]
        assert pagination_token == "page2"
        return FetchResult([make_post("100")], 1)

    _cmd_fetch(conn, fetch_posts=second)
    assert conn.execute("SELECT COUNT(*) FROM x_posts").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM x_fetch_checkpoints").fetchone()[0] == 0
    conn.close()


def test_fetch_excludes_replies_only_for_tagged_accounts() -> None:
    conn = connect(":memory:")
    upsert_account(
        conn, Account(handle="quiet", user_id="1", categories=["news", "No-Replies-To-Others"])
    )
    upsert_account(conn, Account(handle="chatty", user_id="2", categories=["news"]))
    seen: dict[str, bool] = {}

    def fake_fetch(
        user_id, handle, since_id, start_time, pagination_token=None, exclude_replies=False
    ):
        seen[handle] = exclude_replies
        return FetchResult([], 0)

    _cmd_fetch(conn, resolve_ids=lambda _: {}, fetch_posts=fake_fetch)

    assert seen == {"quiet": True, "chatty": False}
    conn.close()


def test_fetch_continuation_page_keeps_excluding_replies() -> None:
    conn = connect(":memory:")
    upsert_account(conn, Account(handle="quiet", user_id="1", categories=["no-replies-to-others"]))
    conn.execute("INSERT INTO x_fetch_checkpoints VALUES ('quiet', '100', NULL, 'page2')")
    conn.commit()
    calls: list[tuple[str | None, bool]] = []

    def fake_fetch(
        user_id, handle, since_id, start_time, pagination_token=None, exclude_replies=False
    ):
        calls.append((pagination_token, exclude_replies))
        return FetchResult([], 0)

    _cmd_fetch(conn, resolve_ids=lambda _: {}, fetch_posts=fake_fetch)

    assert calls == [("page2", True)]
    conn.close()


@pytest.mark.parametrize("mutation", [record_post_reads, set_post_reads])
def test_negative_budget_mutations_leave_usage_unchanged(
    mutation: Callable[[sqlite3.Connection, int], None],
) -> None:
    conn = connect(":memory:")
    record_post_reads(conn, 10)
    with pytest.raises(ValueError, match="nonnegative"):
        mutation(conn, -100)
    assert reads_remaining(conn) == MAX_MONTHLY_POST_READS - 10
    conn.close()
