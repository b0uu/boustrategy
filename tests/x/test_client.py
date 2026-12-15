from datetime import UTC, datetime

import pytest

from app.x.client import _REHYDRATE_HANDLE, _TWEET_PARAMS, _map_tweet, _parse_tweets_response
from app.x.posts import MediaItem


def test_map_tweet_uses_text_field_when_no_note_tweet():
    fetched_at = datetime(2026, 7, 1, 1, tzinfo=UTC)
    tweet = {
        "id": "1",
        "created_at": "2026-07-01T00:00:00.000Z",
        "text": "hello world",
    }

    post = _map_tweet(tweet, "someone", fetched_at)

    assert post.text == "hello world"
    assert post.post_id == "1"
    assert post.url == "https://x.com/someone/status/1"


def test_map_tweet_prefers_note_tweet_text_when_present():
    fetched_at = datetime(2026, 7, 1, 1, tzinfo=UTC)
    long_text = "a" * 5000
    tweet = {
        "id": "2",
        "created_at": "2026-07-01T00:00:00.000Z",
        "text": "hello world (truncated)…",
        "note_tweet": {"text": long_text},
    }

    post = _map_tweet(tweet, "someone", fetched_at)

    assert post.text == long_text


def test_map_tweet_sets_conversation_id_and_reply_context_from_included_parent():
    fetched_at = datetime(2026, 7, 1, 1, tzinfo=UTC)
    tweet = {
        "id": "3",
        "created_at": "2026-07-01T00:00:00.000Z",
        "text": "Yes, and TSMC confirmed this",
        "conversation_id": "100",
        "referenced_tweets": [{"type": "replied_to", "id": "1"}],
    }
    included = {"1": "TSMC capacity is tight this quarter"}

    post = _map_tweet(tweet, "someone", fetched_at, included)

    assert post.conversation_id == "100"
    assert post.reply_context == "TSMC capacity is tight this quarter"


def test_map_tweet_picks_up_reply_context_from_quoted_reference():
    fetched_at = datetime(2026, 7, 1, 1, tzinfo=UTC)
    tweet = {
        "id": "4",
        "created_at": "2026-07-01T00:00:00.000Z",
        "text": "this is exactly right",
        "conversation_id": "200",
        "referenced_tweets": [{"type": "quoted", "id": "9"}],
    }
    included = {"9": "the original quoted post text"}

    post = _map_tweet(tweet, "someone", fetched_at, included)

    assert post.reply_context == "the original quoted post text"


def test_map_tweet_replaces_truncated_retweet_text_with_full_included_text():
    fetched_at = datetime(2026, 7, 1, 1, tzinfo=UTC)
    long_text = "This is the full original tweet text with much more detail than the echo. " * 3
    tweet = {
        "id": "11",
        "created_at": "2026-07-01T00:00:00.000Z",
        "text": "RT @someone: short trunca…",
        "referenced_tweets": [{"type": "retweeted", "id": "9"}],
    }
    included = {"9": long_text}

    post = _map_tweet(tweet, "someone", fetched_at, included)

    assert post.text == f"RT @someone: {long_text}"
    assert "…" not in post.text
    assert post.reply_context == ""


def test_map_tweet_leaves_retweet_text_unchanged_when_original_not_in_included():
    fetched_at = datetime(2026, 7, 1, 1, tzinfo=UTC)
    tweet = {
        "id": "12",
        "created_at": "2026-07-01T00:00:00.000Z",
        "text": "RT @someone: short trunca…",
        "referenced_tweets": [{"type": "retweeted", "id": "9"}],
    }

    post = _map_tweet(tweet, "someone", fetched_at)

    assert post.text == "RT @someone: short trunca…"


def test_map_tweet_no_references_leaves_context_fields_empty():
    fetched_at = datetime(2026, 7, 1, 1, tzinfo=UTC)
    tweet = {
        "id": "5",
        "created_at": "2026-07-01T00:00:00.000Z",
        "text": "standalone post",
    }

    post = _map_tweet(tweet, "someone", fetched_at)

    assert post.conversation_id == ""
    assert post.reply_context == ""


def test_map_tweet_maps_photo_attachment_into_media():
    fetched_at = datetime(2026, 7, 1, 1, tzinfo=UTC)
    tweet = {
        "id": "6",
        "created_at": "2026-07-01T00:00:00.000Z",
        "text": "chart attached",
        "attachments": {"media_keys": ["3_1"]},
    }
    media_included = {
        "3_1": MediaItem(
            url="https://pbs.twimg.com/media/photo.jpg", media_type="photo", alt_text="a chart"
        ),
    }

    post = _map_tweet(tweet, "someone", fetched_at, media_included=media_included)

    assert len(post.media) == 1
    assert post.media[0].url == "https://pbs.twimg.com/media/photo.jpg"
    assert post.media[0].media_type == "photo"
    assert post.media[0].alt_text == "a chart"


def test_map_tweet_maps_video_attachment_using_preview_image_url():
    fetched_at = datetime(2026, 7, 1, 1, tzinfo=UTC)
    tweet = {
        "id": "7",
        "created_at": "2026-07-01T00:00:00.000Z",
        "text": "video attached",
        "attachments": {"media_keys": ["7_1"]},
    }
    media_included = {
        "7_1": MediaItem(url="https://pbs.twimg.com/preview/vid.jpg", media_type="video"),
    }

    post = _map_tweet(tweet, "someone", fetched_at, media_included=media_included)

    assert len(post.media) == 1
    assert post.media[0].url == "https://pbs.twimg.com/preview/vid.jpg"
    assert post.media[0].media_type == "video"


def test_map_tweet_with_no_attachments_has_empty_media():
    fetched_at = datetime(2026, 7, 1, 1, tzinfo=UTC)
    tweet = {
        "id": "8",
        "created_at": "2026-07-01T00:00:00.000Z",
        "text": "no media here",
    }

    post = _map_tweet(tweet, "someone", fetched_at)

    assert post.media == []


def test_map_media_skips_entry_with_no_usable_url():
    from app.x.client import _map_media

    assert _map_media({"media_key": "x_1", "type": "photo"}) is None


def test_map_media_prefers_url_over_preview_image_url():
    from app.x.client import _map_media

    mapped = _map_media(
        {
            "media_key": "x_1",
            "type": "photo",
            "url": "https://pbs.twimg.com/media/photo.jpg",
            "preview_image_url": "https://pbs.twimg.com/preview/should-not-use.jpg",
        }
    )

    assert mapped is not None
    assert mapped.url == "https://pbs.twimg.com/media/photo.jpg"


def test_parse_tweets_response_maps_parent_context_and_media_using_rehydrate_handle():
    fetched_at = datetime(2026, 7, 1, 1, tzinfo=UTC)
    body = {
        "data": [
            {
                "id": "10",
                "created_at": "2026-07-01T00:00:00.000Z",
                "text": "Yes, and TSMC confirmed this",
                "conversation_id": "5",
                "referenced_tweets": [{"type": "replied_to", "id": "1"}],
                "attachments": {"media_keys": ["3_1"]},
            }
        ],
        "includes": {
            "tweets": [
                {
                    "id": "1",
                    "created_at": "2026-06-30T00:00:00.000Z",
                    "text": "TSMC capacity is tight this quarter",
                }
            ],
            "media": [
                {
                    "media_key": "3_1",
                    "type": "photo",
                    "url": "https://pbs.twimg.com/media/photo.jpg",
                    "alt_text": "a chart",
                }
            ],
        },
    }

    result = _parse_tweets_response(body, _REHYDRATE_HANDLE, fetched_at)

    assert len(result.posts) == 1
    post = result.posts[0]
    assert post.post_id == "10"
    assert post.handle == "__rehydrate__"
    assert post.conversation_id == "5"
    assert post.reply_context == "TSMC capacity is tight this quarter"
    assert len(post.media) == 1
    assert post.media[0].url == "https://pbs.twimg.com/media/photo.jpg"
    # billed_reads = len(data) + len(includes.tweets); media is not billed.
    assert result.billed_reads == 2


def test_parse_tweets_response_omits_missing_ids_from_posts():
    fetched_at = datetime(2026, 7, 1, 1, tzinfo=UTC)
    body = {
        "data": [
            {"id": "10", "created_at": "2026-07-01T00:00:00.000Z", "text": "still here"},
        ],
        "errors": [{"value": "999", "detail": "Could not find tweet with ids: [999]."}],
    }

    result = _parse_tweets_response(body, _REHYDRATE_HANDLE, fetched_at)

    assert [p.post_id for p in result.posts] == ["10"]
    assert result.billed_reads == 1


def test_fetch_posts_by_ids_uses_shared_tweet_params_and_joins_ids(monkeypatch):
    captured: dict[str, object] = {}

    class FakeResponse:
        status_code = 200

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict[str, object]:
            return {"data": [], "includes": {}}

    def fake_get(url, params=None, headers=None, timeout=None):
        captured["url"] = url
        captured["params"] = params
        return FakeResponse()

    monkeypatch.setenv("X_BEARER_TOKEN", "test-token")
    monkeypatch.setattr("app.x.client.httpx.get", fake_get)

    from app.x.client import fetch_posts_by_ids

    fetch_posts_by_ids(["1", "2", "3"])

    assert captured["url"] == "https://api.x.com/2/tweets"
    params = captured["params"]
    assert isinstance(params, dict)
    assert params["ids"] == "1,2,3"
    for key, value in _TWEET_PARAMS.items():
        assert params[key] == value


def test_fetch_post_usage_returns_authoritative_project_usage(monkeypatch):
    captured: dict[str, object] = {}

    class FakeResponse:
        status_code = 200

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict[str, object]:
            return {
                "data": {
                    "project_usage": "4321",
                    "project_cap": "2000000",
                    "cap_reset_day": "1",
                }
            }

    def fake_get(url, params=None, headers=None, timeout=None):
        captured["url"] = url
        captured["params"] = params
        return FakeResponse()

    monkeypatch.setenv("X_BEARER_TOKEN", "test-token")
    monkeypatch.setattr("app.x.client.httpx.get", fake_get)

    from app.x.client import fetch_post_usage

    result = fetch_post_usage()

    assert result.post_reads == 4321
    assert result.project_cap == 2_000_000
    assert result.cap_reset_day == 1
    assert captured["url"] == "https://api.x.com/2/usage/tweets"
    assert captured["params"] == {
        "days": "31",
        "usage.fields": "project_usage,project_cap,cap_reset_day",
    }


def test_fetch_user_posts_sends_recent_start_time(monkeypatch):
    captured: dict[str, object] = {}

    class FakeResponse:
        status_code = 200

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict[str, object]:
            return {"data": []}

    def fake_get(url, params=None, headers=None, timeout=None):
        captured["params"] = params
        return FakeResponse()

    monkeypatch.setenv("X_BEARER_TOKEN", "test-token")
    monkeypatch.setattr("app.x.client.httpx.get", fake_get)

    from app.x.client import fetch_user_posts

    fetch_user_posts("1", "analyst", start_time=datetime(2026, 8, 20, 12, 0, 0, 956670, tzinfo=UTC))

    params = captured["params"]
    assert isinstance(params, dict)
    assert params["start_time"] == "2026-08-20T12:00:00Z"


def test_fetch_user_posts_excludes_replies_when_asked(monkeypatch):
    captured: dict[str, object] = {}

    class FakeResponse:
        status_code = 200

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict[str, object]:
            return {"data": []}

    def fake_get(url, params=None, headers=None, timeout=None):
        captured["params"] = params
        return FakeResponse()

    monkeypatch.setenv("X_BEARER_TOKEN", "test-token")
    monkeypatch.setattr("app.x.client.httpx.get", fake_get)

    from app.x.client import fetch_user_posts

    fetch_user_posts("1", "analyst", exclude_replies=True)

    params = captured["params"]
    assert isinstance(params, dict)
    assert params["exclude"] == "replies"


def test_fetch_user_posts_sends_no_exclude_by_default(monkeypatch):
    captured: dict[str, object] = {}

    class FakeResponse:
        status_code = 200

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict[str, object]:
            return {"data": []}

    def fake_get(url, params=None, headers=None, timeout=None):
        captured["params"] = params
        return FakeResponse()

    monkeypatch.setenv("X_BEARER_TOKEN", "test-token")
    monkeypatch.setattr("app.x.client.httpx.get", fake_get)

    from app.x.client import fetch_user_posts

    fetch_user_posts("1", "analyst")

    params = captured["params"]
    assert isinstance(params, dict)
    assert "exclude" not in params


@pytest.mark.parametrize("status", [402, 429])
def test_a_billing_or_rate_refusal_raises_a_quota_error_carrying_the_code(monkeypatch, status):
    class FakeResponse:
        status_code = status
        text = "UsageCapExceeded: monthly product cap reached"

        def raise_for_status(self) -> None:
            raise AssertionError("a quota refusal must not reach raise_for_status")

        def json(self) -> dict[str, object]:
            return {"data": []}

    monkeypatch.setenv("X_BEARER_TOKEN", "test-token")
    monkeypatch.setattr("app.x.client.httpx.get", lambda *args, **kwargs: FakeResponse())

    from app.x.client import XApiQuotaError, fetch_user_posts

    with pytest.raises(XApiQuotaError) as caught:
        fetch_user_posts("1", "analyst")

    assert caught.value.status_code == status
    assert "UsageCapExceeded" in str(caught.value)
