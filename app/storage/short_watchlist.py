"""The short watchlist as dated calls, derived from policy-approved decision records."""

import sqlite3
from collections.abc import Collection
from datetime import date, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict

from app.schemas.decision_record import (
    Decision,
    InvestmentDecisionRecord,
    ShortRemovalConditions,
)
from app.x.calendar import NEW_YORK


class ShortDeclaration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision_id: str
    declared_at: datetime
    reference_price: float | None
    thesis_invalidation_criteria: list[str]
    removal_conditions: ShortRemovalConditions | None = None


class ShortCall(BaseModel):
    """One stretch on the short watchlist: every declaration until the call is removed."""

    model_config = ConfigDict(extra="forbid")

    ticker: str
    # The live profile that holds the call; None for paper calls.
    execution_profile_id: str | None = None
    declarations: list[ShortDeclaration]
    removed_at: datetime | None = None
    removal_decision_id: str | None = None
    removal_price: float | None = None


def short_removal_status(
    call: ShortCall, latest_close: float | None, on_date: date, *, close_date: date | None
) -> list[str]:
    """Name every removal condition an open call has already met.

    Prices are judged on completed closes, not intraday touches: the harness sees prices through
    daily bars, so an intraday rule would fire or not depending on when it happened to look. A
    close from before the latest declaration's New York day can't meet conditions set after it.
    """
    if call.removed_at is not None:
        return []
    latest = call.declarations[-1]
    conditions = latest.removal_conditions
    if conditions is None:
        return []
    close = (
        latest_close
        if close_date is not None and close_date >= latest.declared_at.astimezone(NEW_YORK).date()
        else None
    )
    due = []
    if close is not None and close <= conditions.cover_below:
        due.append("cover_below_hit")
    if close is not None and close >= conditions.stop_above:
        due.append("stop_above_hit")
    if on_date >= conditions.review_by:
        due.append("review_by_reached")
    return due


def short_call_report(
    conn: sqlite3.Connection,
    execution_mode: str,
    execution_profile_id: str | None,
    on_date: date,
    execution_profile_ids: Collection[str] | None = None,
) -> list[dict[str, Any]]:
    """Score every short call: its dates, its prices, and how the short would have done.

    A short gains when the price falls, so the return is (declared - ended) / declared. An open
    call is marked to its latest close; a removed one to the price recorded at removal.
    """
    from app.prices.cache import get_daily_prices

    report = []
    for call in short_watchlist_history(
        conn, execution_mode, execution_profile_id, execution_profile_ids
    ):
        first, latest = call.declarations[0], call.declarations[-1]
        declared_on = first.declared_at.astimezone(NEW_YORK).date()
        removed_on = call.removed_at.astimezone(NEW_YORK).date() if call.removed_at else None
        bars = get_daily_prices(conn, call.ticker, end=on_date)
        close = bars[-1].close if bars else None
        ended_at = removed_on or (bars[-1].bar_date if bars else None)
        end_price = call.removal_price if call.removed_at else close
        declared = first.reference_price
        percent = (
            (declared - end_price) / declared * 100
            if declared and end_price is not None and declared > 0
            else None
        )
        report.append(
            {
                "ticker": call.ticker,
                "status": "removed" if call.removed_at else "open",
                "declared_at": declared_on.isoformat(),
                "declared_price": declared,
                "declarations": [
                    item.declared_at.astimezone(NEW_YORK).date().isoformat()
                    for item in call.declarations
                ],
                "latest_declared_at": latest.declared_at.astimezone(NEW_YORK).date().isoformat(),
                "removed_at": removed_on.isoformat() if removed_on else None,
                "end_price": end_price,
                "ended_at": ended_at.isoformat() if ended_at else None,
                "short_return_percent": round(percent, 4) if percent is not None else None,
                "days_listed": ((removed_on or on_date) - declared_on).days,
                "removal_conditions": latest.removal_conditions.model_dump(mode="json")
                if latest.removal_conditions
                else None,
                "due": short_removal_status(
                    call, close, on_date, close_date=bars[-1].bar_date if bars else None
                ),
                "decision_ids": [item.decision_id for item in call.declarations]
                + ([call.removal_decision_id] if call.removal_decision_id else []),
            }
        )
    return report


def short_watchlist_history(
    conn: sqlite3.Connection,
    execution_mode: str,
    execution_profile_id: str | None = None,
    execution_profile_ids: Collection[str] | None = None,
    as_of: datetime | None = None,
) -> list[ShortCall]:
    """Each profile's calls, oldest first; ``execution_profile_ids`` limits them to those profiles,
    and ``as_of`` to the declarations and removals made by then.

    An empty ``execution_profile_ids`` for LIVE names no live profile, so there is nothing to show.
    """
    if execution_mode == "LIVE" and execution_profile_ids is not None and not execution_profile_ids:
        return []
    profiles = sorted(execution_profile_ids) if execution_profile_ids is not None else []
    profile_filter = (
        "AND json_extract(e.evaluation_json, '$.execution_profile_id') IN ("
        + ", ".join("?" for _ in profiles)
        + ")"
        if profiles
        else ""
    )
    rows = conn.execute(
        f"""
        SELECT d.record_json, json_extract(e.evaluation_json, '$.execution_profile_id')
        FROM decision_records d JOIN policy_evaluations e ON e.decision_id = d.decision_id
        WHERE d.decision IN ('SHORT_WATCHLIST', 'SHORT_WATCHLIST_REMOVE')
          AND json_extract(e.evaluation_json, '$.approved') = 1
          AND json_extract(e.evaluation_json, '$.execution_mode') = ?
          AND (? IS NULL OR json_extract(e.evaluation_json, '$.execution_profile_id') = ?)
          AND (? IS NULL OR julianday(d.created_at) <= julianday(?))
          {profile_filter}
        ORDER BY julianday(d.created_at), d.decision_id
        """,
        (
            execution_mode,
            execution_profile_id,
            execution_profile_id,
            as_of and as_of.isoformat(),
            as_of and as_of.isoformat(),
            *profiles,
        ),
    ).fetchall()
    calls: list[ShortCall] = []
    # Two profiles shorting the same ticker hold separate calls; one's removal never closes the
    # other's.
    open_calls: dict[tuple[str | None, str], ShortCall] = {}
    for record_json, profile_id in rows:
        record = InvestmentDecisionRecord.model_validate_json(record_json)
        key = (profile_id, record.ticker)
        call = open_calls.get(key)
        if record.decision == Decision.SHORT_WATCHLIST:
            if call is None:
                call = ShortCall(
                    ticker=record.ticker, execution_profile_id=profile_id, declarations=[]
                )
                open_calls[key] = call
                calls.append(call)
            call.declarations.append(
                ShortDeclaration(
                    decision_id=record.decision_id,
                    declared_at=record.created_at,
                    reference_price=record.reference_price,
                    thesis_invalidation_criteria=record.thesis_invalidation_criteria,
                    removal_conditions=record.short_removal_conditions,
                )
            )
        # Policy rejects removing an unlisted ticker when it has context; a removal approved
        # without that context has nothing to close.
        elif call is not None:
            call.removed_at = record.created_at
            call.removal_decision_id = record.decision_id
            call.removal_price = record.reference_price
            del open_calls[key]
    return calls
