import os
from datetime import UTC, datetime
from typing import Any, NamedTuple

import httpx

from app.x.posts import MediaItem, XPost

BASE_URL = "https://api.x.com/2"
_REQUEST_TIMEOUT = 30.0

# Shared across fetch_user_posts and fetch_posts_by_ids so the two endpoints
# never drift on which fields/expansions they request.
_TWEET_PARAMS: dict[str, str] = {
    "tweet.fields": "created_at,text,note_tweet,conversation_id,referenced_tweets,attachments",
    "expansions": "referenced_tweets.id,attachments.media_keys",
    "media.fields": "media_key,type,url,preview_image_url,alt_text",
}

# The lookup-by-id response carries author_id, not a handle, and _map_tweet
# requires one to build the post URL. Re-hydration only ever writes back the
# enrichment columns (conversation_id/reply_context/media_json), never url or
# handle, so this placeholder is never persisted.
_REHYDRATE_HANDLE = "__rehydrate__"


class XApiQuotaError(RuntimeError):
    """X refused the read for billing (402) or rate limiting (429), not for bad input.

    Callers keep whatever they already fetched: the refusal says nothing about those posts.
    """

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(f"X API returned HTTP {status_code}: {detail}")
        self.status_code = status_code
        self.detail = detail


def _raise_for_status(response: httpx.Response) -> None:
    if response.status_code in (402, 429):
        raise XApiQuotaError(response.status_code, response.text[:500])
    response.raise_for_status()


class FetchResult(NamedTuple):
    posts: list[XPost]
    billed_reads: int
    next_token: str | None = None


class UsageResult(NamedTuple):
    post_reads: int
    project_cap: int
    cap_reset_day: int


def _auth_headers() -> dict[str, str]:
    token = os.environ.get("X_BEARER_TOKEN")
    if not token:
        raise RuntimeError("X_BEARER_TOKEN environment variable is not set")
    return {"Authorization": f"Bearer {token}"}


def resolve_user_ids(handles: list[str]) -> dict[str, str]:
    resolved: dict[str, str] = {}
    for start in range(0, len(handles), 100):
        batch = handles[start : start + 100]
        response = httpx.get(
            f"{BASE_URL}/users/by",
            params={"usernames": ",".join(batch)},
            headers=_auth_headers(),
            timeout=_REQUEST_TIMEOUT,
        )
        _raise_for_status(response)
        for user in response.json().get("data", []):
            resolved[user["username"].lower()] = user["id"]
    return resolved


def fetch_post_usage() -> UsageResult:
    response = httpx.get(
        f"{BASE_URL}/usage/tweets",
        params={
            "days": "31",
            "usage.fields": "project_usage,project_cap,cap_reset_day",
        },
        headers=_auth_headers(),
        timeout=_REQUEST_TIMEOUT,
    )
    _raise_for_status(response)
    data = response.json()["data"]
    return UsageResult(
        post_reads=int(data["project_usage"]),
        project_cap=int(data["project_cap"]),
        cap_reset_day=int(data["cap_reset_day"]),
    )


def _preferred_text(tweet: dict[str, Any]) -> str:
    note_tweet = tweet.get("note_tweet")
    if note_tweet and note_tweet.get("text"):
        return str(note_tweet["text"])
    return str(tweet["text"])


def _map_media(media: dict[str, Any]) -> MediaItem | None:
    # Photos carry `url`; videos/gifs usually only carry `preview_image_url`
    # (X does not expose direct video file URLs via this endpoint).
    url = media.get("url") or media.get("preview_image_url") or ""
    if not url:
        return None
    return MediaItem(url=url, media_type=media["type"], alt_text=media.get("alt_text", ""))


def _map_tweet(
    tweet: dict[str, Any],
    handle: str,
    fetched_at: datetime,
    included: dict[str, str] | None = None,
    media_included: dict[str, MediaItem] | None = None,
) -> XPost:
    included = included or {}
    media_included = media_included or {}
    text = _preferred_text(tweet)

    conversation_id = tweet.get("conversation_id", "")
    reply_context = ""
    referenced = tweet.get("referenced_tweets") or []
    # Prefer replied_to over quoted when both are present: a reply's own text
    # is meaningless without the parent, whereas a quote at least stands on
    # its own — but an unreviewable quote has the same problem, so fall back
    # to it when there's no reply reference.
    replied_to_id = next((ref["id"] for ref in referenced if ref.get("type") == "replied_to"), None)
    quoted_id = next((ref["id"] for ref in referenced if ref.get("type") == "quoted"), None)
    retweeted_id = next((ref["id"] for ref in referenced if ref.get("type") == "retweeted"), None)
    if replied_to_id is not None and replied_to_id in included:
        reply_context = included[replied_to_id]
    elif quoted_id is not None and quoted_id in included:
        reply_context = included[quoted_id]

    # For a pure retweet, `text` is X's truncated echo ("RT @orig: first ~110
    # chars..."); the full original text is already sitting in `included`
    # (fetched and billed regardless), so swap it in instead of storing a
    # truncated copy. A retweet IS the content, not context on top of it, so
    # this replaces `text` rather than populating `reply_context`.
    if retweeted_id is not None and retweeted_id in included:
        full_text = included[retweeted_id]
        prefix_end = text.find(": ")
        if text.startswith("RT @") and prefix_end != -1:
            text = text[: prefix_end + 2] + full_text
        else:
            text = f"RT: {full_text}"

    media_keys = (tweet.get("attachments") or {}).get("media_keys") or []
    media = [media_included[key] for key in media_keys if key in media_included]

    return XPost(
        post_id=tweet["id"],
        handle=handle,
        posted_at=tweet["created_at"],
        text=text,
        url=f"https://x.com/{handle}/status/{tweet['id']}",
        fetched_at=fetched_at,
        conversation_id=conversation_id,
        reply_context=reply_context,
        media=media,
    )


def _parse_tweets_response(body: dict[str, Any], handle: str, fetched_at: datetime) -> FetchResult:
    data = body.get("data", [])
    included_tweets = body.get("includes", {}).get("tweets", [])
    included = {tweet["id"]: _preferred_text(tweet) for tweet in included_tweets}
    included_media = body.get("includes", {}).get("media", [])
    media_included: dict[str, MediaItem] = {}
    for media in included_media:
        mapped = _map_media(media)
        if mapped is not None:
            media_included[media["media_key"]] = mapped

    posts = [_map_tweet(tweet, handle, fetched_at, included, media_included) for tweet in data]
    # Media objects are not posts and are not separately billed by the API —
    # only tweet-shaped objects (data + included tweets) count toward reads.
    billed_reads = len(data) + len(included_tweets)
    return FetchResult(
        posts=posts, billed_reads=billed_reads, next_token=body.get("meta", {}).get("next_token")
    )


def fetch_user_posts(
    user_id: str,
    handle: str,
    since_id: str | None = None,
    start_time: datetime | None = None,
    pagination_token: str | None = None,
    exclude_replies: bool = False,
) -> FetchResult:
    if since_id is not None and start_time is not None:
        raise ValueError("since_id and start_time are mutually exclusive")
    params: dict[str, str] = {"max_results": "100", **_TWEET_PARAMS}
    if pagination_token is not None:
        params["pagination_token"] = pagination_token
    # X keeps an account's replies to its own posts (thread continuations) and
    # drops only its replies to other users; verified live on 2026-12-02.
    if exclude_replies:
        params["exclude"] = "replies"
    if since_id is not None:
        params["since_id"] = since_id
    if start_time is not None:
        params["start_time"] = (
            start_time.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        )

    response = httpx.get(
        f"{BASE_URL}/users/{user_id}/tweets",
        params=params,
        headers=_auth_headers(),
        timeout=_REQUEST_TIMEOUT,
    )
    _raise_for_status(response)
    fetched_at = datetime.now(UTC)
    return _parse_tweets_response(response.json(), handle, fetched_at)


def fetch_posts_by_ids(post_ids: list[str]) -> FetchResult:
    """Re-hydrate up to 100 posts by ID (used by the `rehydrate` backfill).

    Missing/deleted ids simply don't appear in the response `data` array
    (they show up in an `errors` array we don't need); callers diff the
    requested ids against the returned posts to report what's missing.
    """
    params: dict[str, str] = {"ids": ",".join(post_ids), **_TWEET_PARAMS}

    response = httpx.get(
        f"{BASE_URL}/tweets",
        params=params,
        headers=_auth_headers(),
        timeout=_REQUEST_TIMEOUT,
    )
    _raise_for_status(response)
    fetched_at = datetime.now(UTC)
    return _parse_tweets_response(response.json(), _REHYDRATE_HANDLE, fetched_at)
