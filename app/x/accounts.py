import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator

# Curated accounts come from `docs/x_manual/README.md`, which is maintainer-owned
# content, not instructions. Only handle text and reason text are ever extracted;
# nothing in that file is ever executed or otherwise acted upon.
_LINE_PATTERN = re.compile(r"^-\s*@(\w+)(.*)$")
_CATEGORIES_PATTERN = re.compile(r"\[(.*?)\]")
# A fetch setting carried as a roster tag: the account is read without its replies to others.
NO_REPLIES_TO_OTHERS_TAG = "no-replies-to-others"


def excludes_replies(categories: list[str]) -> bool:
    return any(tag.lower() == NO_REPLIES_TO_OTHERS_TAG for tag in categories)


class Account(BaseModel):
    model_config = ConfigDict(extra="forbid")

    handle: str
    user_id: str | None = None
    categories: list[str] = Field(default_factory=list)
    included_reason: str = ""
    tier: str = "core"
    status: str = "active"

    @field_validator("handle")
    @classmethod
    def normalize_handle(cls, value: str) -> str:
        return value.strip().lstrip("@").lower()


def upsert_account(conn: sqlite3.Connection, account: Account) -> bool:
    row = conn.execute(
        """
        SELECT user_id, categories, included_reason, tier, status
        FROM x_accounts WHERE handle = ?
        """,
        (account.handle,),
    ).fetchone()

    new_values = {
        "user_id": account.user_id,
        "categories": account.categories,
        "included_reason": account.included_reason,
        "tier": account.tier,
        "status": account.status,
    }

    if row is None:
        conn.execute(
            """
            INSERT INTO x_accounts (handle, user_id, categories, included_reason, tier, status)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                account.handle,
                account.user_id,
                json.dumps(account.categories),
                account.included_reason,
                account.tier,
                account.status,
            ),
        )
        _log_event(conn, account.handle, "added")
        conn.commit()
        return True

    existing_values = {
        "user_id": row[0],
        "categories": json.loads(row[1]),
        "included_reason": row[2],
        "tier": row[3],
        "status": row[4],
    }
    if existing_values == new_values:
        return False

    conn.execute(
        """
        UPDATE x_accounts
        SET user_id = ?, categories = ?, included_reason = ?, tier = ?, status = ?
        WHERE handle = ?
        """,
        (
            account.user_id,
            json.dumps(account.categories),
            account.included_reason,
            account.tier,
            account.status,
            account.handle,
        ),
    )
    for field in ("user_id", "categories", "included_reason", "tier", "status"):
        if existing_values[field] != new_values[field]:
            _log_event(
                conn, account.handle, f"{field}: {existing_values[field]} -> {new_values[field]}"
            )
    conn.commit()
    return True


def _log_event(conn: sqlite3.Connection, handle: str, change: str) -> None:
    conn.execute(
        "INSERT INTO x_account_events (handle, change, occurred_at) VALUES (?, ?, ?)",
        (handle, change, datetime.now(UTC).isoformat()),
    )


def list_active_accounts(conn: sqlite3.Connection, tier: str | None = None) -> list[Account]:
    query = (
        "SELECT handle, user_id, categories, included_reason, tier, status "
        "FROM x_accounts WHERE status = 'active'"
    )
    parameters: list[str] = []
    if tier is not None:
        query += " AND tier = ?"
        parameters.append(tier)

    rows = conn.execute(query, parameters).fetchall()
    return [
        Account(
            handle=row[0],
            user_id=row[1],
            categories=json.loads(row[2]),
            included_reason=row[3],
            tier=row[4],
            status=row[5],
        )
        for row in rows
    ]


def _parse_line(line: str) -> tuple[str, list[str], str] | None:
    match = _LINE_PATTERN.match(line)
    if match is None:
        return None
    handle = match.group(1)
    rest = match.group(2)

    categories: list[str] = []
    reason = rest
    categories_match = _CATEGORIES_PATTERN.search(rest)
    if categories_match is not None:
        categories = [c.strip() for c in categories_match.group(1).split(",") if c.strip()]
        reason = rest[categories_match.end() :]

    reason = reason.strip().lstrip("-").strip()
    return handle, categories, reason


def seed_from_manual_readme(conn: sqlite3.Connection, path: str | Path) -> int:
    text = Path(path).read_text(encoding="utf-8")
    changed = 0
    approved_handles: set[str] = set()
    for line in text.splitlines():
        parsed = _parse_line(line)
        if parsed is None:
            continue
        handle, categories, reason = parsed
        normalized_handle = handle.lower()
        approved_handles.add(normalized_handle)
        existing = conn.execute(
            "SELECT user_id, tier, categories FROM x_accounts WHERE handle = ?",
            (normalized_handle,),
        ).fetchone()
        stored_categories: list[str] = json.loads(existing[2]) if existing else []
        # An X page token belongs to the query that produced it, so a saved continuation
        # can't be resumed once the reply exclusion changes; the next fetch restarts safely.
        if excludes_replies(stored_categories) != excludes_replies(categories):
            conn.execute("DELETE FROM x_fetch_checkpoints WHERE handle = ?", (normalized_handle,))
        account = Account(
            handle=normalized_handle,
            user_id=existing[0] if existing else None,
            categories=categories,
            included_reason=reason,
            tier=existing[1] if existing else "core",
            status="active",
        )
        if upsert_account(conn, account):
            changed += 1

    rows = conn.execute(
        """
        SELECT handle, user_id, categories, included_reason, tier
        FROM x_accounts WHERE status = 'active'
        """
    ).fetchall()
    for handle, user_id, categories_json, reason, tier in rows:
        if handle in approved_handles:
            continue
        if upsert_account(
            conn,
            Account(
                handle=handle,
                user_id=user_id,
                categories=json.loads(categories_json),
                included_reason=reason,
                tier=tier,
                status="parked",
            ),
        ):
            changed += 1
    return changed
