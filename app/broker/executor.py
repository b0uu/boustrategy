"""Execute policy-approved live intents, one bounded broker session per intent.

The session follows docs/execution/EXECUTOR.md: it builds the packet through the
trusted CLI, reviews and places the exact packet through Robinhood, and records
the lifecycle through the same CLI. Afterwards this module checks the ledger
against the session's own report so a placed-but-unrecorded order is loud.
"""

import argparse
import json
import os
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.broker.collector import DEFAULT_COLLECTOR_MODEL, collect_snapshot, default_codex_home
from app.broker.config import get_live_profile, load_live_profiles
from app.broker.lifecycle import append_execution_event, latest_execution_status
from app.broker.session import BrokerSessionFailure, run_broker_session
from app.broker.valuation import exclusive
from app.schemas.broker_execution import BrokerExecutionEvent, BrokerExecutionStatus
from app.schemas.live_execution import ExecutionProfile, LivePortfolioSnapshot
from app.schemas.order_intent import OrderIntent, OrderSide
from app.storage.database import connect
from app.x.calendar import (
    NEW_YORK,
    CalendarCoverageError,
    completed_session,
    is_session,
    session_close,
)

DEFAULT_EXECUTION_MODEL = "gpt-5.6-sol"
PLACED_OUTCOMES = {"submitted", "partially_filled", "filled"}
# An intent's guard is anchored to the price the review read, so it is executable only in the
# session it was decided in (see pending_live_intents). Attempts are capped because a packet
# that keeps failing its band would otherwise burn one execution session on every tick of the
# market-hours schedule.
MAX_ATTEMPTS_PER_INTENT = 3
MIN_RETRY_INTERVAL = timedelta(minutes=15)
# The only broker tools an unattended session may call without a human: reviewing and placing
# the one packet this session executes.
EXECUTION_TOOLS = ("review_equity_order", "place_equity_order")

# Every stop that isn't a fault carries one of these labels, so a blocked order reads as a
# named, expected outcome ("price_above_allowed_range") rather than a free-text note. The packet
# CLI prints the same codes; a blocked report without one is flagged as a problem.
BlockReason = Literal[
    "price_above_allowed_range",
    "price_below_allowed_range",
    "price_above_entry_band",
    "price_below_exit_band",
    "missing_entry_price_band",
    "outside_regular_market_hours",
    "spread_too_wide",
    "stale_quote",
    "quote_timestamp_in_future",
    "insufficient_buying_power",
    "max_order_notional_exceeded",
    "buy_has_non_positive_delta",
    "sell_has_non_negative_delta",
    "ticker_not_tradable",
    "ticker_not_fractionable",
    "packet_expired",
    "broker_account_mismatch",
    "existing_order_found",
    "decision_intent_mismatch",
    "live_profile_disabled",
    "intent_is_not_live",
    "intent_profile_mismatch",
    "preflight_profile_mismatch",
    "preflight_ticker_mismatch",
    "live_asset_type_not_allowed",
    "live_order_type_not_allowed",
    "crisis_blocks_ordinary_buy",
    "missing_reference_price",
    "near_session_open_or_close",
    "notional_below_minimum",
]


class ExecutionReport(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    order_intent_id: str = Field(min_length=1)
    outcome: Literal[
        "filled",
        "partially_filled",
        "submitted",
        "canceled",
        "review_rejected",
        "not_placed",
        "failed",
        "blocked",
    ]
    execution_packet_id: str | None = None
    broker_execution_record_id: str | None = None
    broker_order_id: str | None = None
    reason_code: BlockReason | None = None
    notes: str = Field(default="", max_length=2000)


def session_boundary(now: datetime) -> datetime | None:
    """Close of the last completed session: intents older than this are stale."""
    return session_close(completed_session(now))


def pending_live_intents(
    conn: sqlite3.Connection, profile: ExecutionProfile, *, now: datetime
) -> list[OrderIntent]:
    rows = conn.execute(
        """
        SELECT intent_json FROM order_intents
        WHERE execution_mode = 'LIVE' AND execution_profile_id = ?
          AND order_intent_id NOT IN (SELECT order_intent_id FROM broker_execution_records)
        ORDER BY created_at
        """,
        (profile.execution_profile_id,),
    ).fetchall()
    intents = [OrderIntent.model_validate_json(row[0]) for row in rows]
    # An intent executes only in the session it was decided in. Its guard is anchored to the
    # price the review read, and the next open can be far from it; an unfilled intent expires at
    # the close and a later in-session review decides afresh.
    opened = session_open(now)
    if opened is None:
        return []
    return [intent for intent in intents if intent.created_at >= opened]


def session_open(now: datetime) -> datetime | None:
    """The regular-session open of now's New York trading day, or None on a non-session day."""
    day = now.astimezone(NEW_YORK).date()
    try:
        if not is_session(day):
            return None
    except CalendarCoverageError:
        return None
    return datetime.combine(day, time(9, 30), NEW_YORK)


def attempt_history(
    ledger: Path, since: datetime | None, conn: sqlite3.Connection | None = None
) -> dict[str, tuple[int, datetime]]:
    """Attempts per intent since ``since``, and when the latest one started.

    The ledger line is written only after a session ends, so a run that died mid-session is
    known from what it left in the database instead: the execution_sessions row written
    before launch, or a packet the session built. Either one makes the next attempt check
    broker order history before placing, since the dead session may have placed an order.
    """
    seen: dict[str, list[datetime]] = {}
    if ledger.is_file():
        for line in ledger.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                attempted_at = datetime.fromisoformat(row["attempted_at"])
            except (ValueError, KeyError, TypeError):
                continue
            if since is None or attempted_at >= since:
                seen.setdefault(str(row.get("order_intent_id", "")), []).append(attempted_at)
    if conn is not None:
        # One execution_sessions row stands for every ledger line its tick wrote, so it adds an
        # attempt only when no ledger line shares its start.
        for intent_id, raw in conn.execute(
            "SELECT order_intent_id, attempted_at FROM execution_sessions"
        ):
            attempted_at = datetime.fromisoformat(raw)
            if (since is None or attempted_at >= since) and attempted_at not in seen.get(
                intent_id, []
            ):
                seen.setdefault(intent_id, []).append(attempted_at)
        for intent_id, raw in conn.execute(
            "SELECT order_intent_id, MAX(created_at) FROM live_execution_packets "
            "GROUP BY order_intent_id"
        ):
            created_at = datetime.fromisoformat(raw)
            if (since is None or created_at >= since) and intent_id not in seen:
                seen[intent_id] = [created_at]
    return {key: (len(values), max(values)) for key, values in seen.items()}


class ReconciledOrder(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    broker_execution_record_id: str = Field(min_length=1)
    status: Literal["SUBMITTED", "PARTIALLY_FILLED", "FILLED", "CANCELED", "FAILED", "NOT_FOUND"]
    occurred_at: AwareDatetime | None = None
    detail: str = Field(default="", max_length=500)


# One session reads at most this many orders, so a backlog is reconciled in several sessions
# rather than truncated by one.
RECONCILE_BATCH = 50


class ReconciliationReport(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    orders: list[ReconciledOrder] = Field(max_length=RECONCILE_BATCH)


UNRESOLVED_STATUSES = {
    None,
    BrokerExecutionStatus.REVIEWED,
    BrokerExecutionStatus.SUBMITTED,
    BrokerExecutionStatus.PARTIALLY_FILLED,
}
# The sweep runs only in the session's last quarter hour, when packets already refuse new
# placements, and leaves alone any order younger than this.
CANCEL_WINDOW = timedelta(minutes=15)


def unresolved_broker_orders(
    conn: sqlite3.Connection, profile: ExecutionProfile
) -> list[dict[str, Any]]:
    """Every recorded order of this profile, from any session, the ledger can't call finished.

    A crash can commit the record and stop before its SUBMITTED event, and an order can stay
    open past the session it was placed in, so neither the record's age nor its latest event
    alone says the broker is done with it.
    """
    orders = []
    for (
        record_id,
        intent_id,
        packet_id,
        broker_order_id,
        ticker,
        side,
        submitted_at,
    ) in conn.execute(
        "SELECT broker_execution_record_id, order_intent_id, execution_packet_id, "
        "broker_order_id, ticker, side, submitted_at FROM broker_execution_records "
        "WHERE execution_profile_id = ? ORDER BY julianday(submitted_at)",
        (profile.execution_profile_id,),
    ):
        status = latest_execution_status(conn, record_id)
        if status in UNRESOLVED_STATUSES:
            orders.append(
                {
                    "broker_execution_record_id": record_id,
                    "order_intent_id": intent_id,
                    "execution_packet_id": packet_id,
                    "broker_order_id": broker_order_id,
                    "ticker": ticker,
                    "side": side,
                    "submitted_at": submitted_at,
                    "status": status.value if status else None,
                }
            )
    return orders


def reconcile_open_orders(
    db_path: str | Path,
    profile: ExecutionProfile,
    orders: list[dict[str, Any]],
    *,
    session: Callable[..., Any],
    model: str,
    codex_home: str | Path | None,
    log_dir: Path,
    clock: Callable[[], datetime],
    cancel: bool = False,
    deadline: datetime | None = None,
) -> list[dict[str, Any]]:
    """Bring each listed order's ledger up to what the broker reports.

    Runs before any new placement, so a swap's buy sees its sale's fill and a crashed
    session's order is known before another is considered. With ``cancel`` it cancels the
    listed orders that are still open, which only the opt-in close-of-session sweep asks for;
    no batch starts at or after ``deadline``, and none may run past it. An order left with a
    problem is one whose broker state is still unknown or, for a cancel, still open.
    """
    kind = "cancel" if cancel else "reconcile"
    action = (
        "If an order is still open (queued, confirmed or partially filled), cancel it with "
        "cancel_equity_order, then read its state again and report the state after the cancel. "
        "Cancel nothing that isn't listed here. "
        if cancel
        else "You may only read: never place, review, cancel or modify any order. "
    )
    results: list[dict[str, Any]] = []
    for offset in range(0, len(orders), RECONCILE_BATCH):
        batch = orders[offset : offset + RECONCILE_BATCH]
        checked = clock()
        stamp = checked.strftime("%Y%m%dT%H%M%S%fZ")
        remaining = 300.0 if deadline is None else (deadline - checked).total_seconds()
        if remaining < 1:
            results += [
                {
                    kind: order["broker_execution_record_id"],
                    "ticker": order["ticker"],
                    "problems": ["cancel_window_closed"],
                }
                for order in orders[offset:]
            ]
            break
        listed = "; ".join(
            f"record {order['broker_execution_record_id']}: broker order id "
            f"{order['broker_order_id']}, {order['side']} {order['ticker']}, submitted "
            f"{order['submitted_at']}"
            for order in batch
        )
        try:
            report: ReconciliationReport = session(
                "You are a broker order reconciler for an autonomous investment harness, launched "
                f"unattended. Use only Robinhood account {profile.account_alias} (account "
                f"fingerprint {profile.broker_account_fingerprint}); never print a full account "
                "number. Call get_equity_orders for that account and find each order listed below "
                f"by its broker order id. Orders: {listed}. "
                + action
                + "Report every listed order exactly once with its broker_execution_record_id and "
                "the broker's current status: SUBMITTED for an order still queued or confirmed and "
                "not yet filled, PARTIALLY_FILLED, FILLED, CANCELED, FAILED for rejected or "
                "failed, or NOT_FOUND when the broker has no order with that id. Set occurred_at "
                "to the broker's timestamp for that state when it shows one, with a timezone "
                "offset. Do not ask questions; no human will answer. Return only the JSON object "
                "required by the schema.",
                schema=ReconciliationReport,
                model=model,
                codex_home=codex_home or default_codex_home(),
                sandbox="read-only",
                timeout_seconds=int(min(300.0, remaining)),
                log_path=log_dir
                / f"{kind}-{profile.execution_profile_id}-{stamp}-{offset // RECONCILE_BATCH}.log",
                approved_tools=("cancel_equity_order",) if cancel else (),
            )
        except BrokerSessionFailure as error:
            results += [
                {
                    kind: order["broker_execution_record_id"],
                    "ticker": order["ticker"],
                    "session_failure": str(error),
                    "problems": [f"{kind}_failed"],
                }
                for order in batch
            ]
            continue
        requested = [order["broker_execution_record_id"] for order in batch]
        reported_ids = [item.broker_execution_record_id for item in report.orders]
        # A report that names an order twice, skips one or adds one can't say which state is
        # true, so none of it is applied: a partial fill read as a fill would release an
        # unfunded swap buy.
        if len(set(reported_ids)) != len(reported_ids) or set(reported_ids) != set(requested):
            results += [
                {
                    kind: order["broker_execution_record_id"],
                    "ticker": order["ticker"],
                    "problems": ["reconciliation_report_ambiguous"],
                }
                for order in batch
            ]
            continue
        reported = {item.broker_execution_record_id: item for item in report.orders}
        # A state is stamped no later than when the broker was read for it, so a fill a later
        # batch finds keeps its own time instead of the tick's start.
        observed = clock()
        with closing(connect(db_path)) as conn:
            for order in batch:
                record_id = order["broker_execution_record_id"]
                item = reported[record_id]
                result: dict[str, Any] = {
                    kind: record_id,
                    "ticker": order["ticker"],
                    "status": item.status,
                }
                results.append(result)
                if item.status == "NOT_FOUND":
                    result["problems"] = ["reconciled_order_not_found"]
                    continue
                if cancel and item.status in {"SUBMITTED", "PARTIALLY_FILLED"}:
                    result["problems"] = ["cancel_not_confirmed"]
                current = latest_execution_status(conn, record_id)
                # Every record is saved after its REVIEWED event, so one with no events at all
                # came from outside that path and the ledger has no history to extend.
                if current is None:
                    result.setdefault("problems", []).append("missing_event_history")
                    continue
                status = BrokerExecutionStatus(item.status)
                if status == current:
                    continue
                latest_at = conn.execute(
                    "SELECT occurred_at FROM broker_execution_events WHERE "
                    "broker_execution_record_id = ? ORDER BY julianday(occurred_at) DESC LIMIT 1",
                    (record_id,),
                ).fetchone()
                floor = datetime.fromisoformat(latest_at[0])
                steps: list[tuple[BrokerExecutionStatus, datetime]] = []
                # A record committed by a session that died before its SUBMITTED event still
                # needs that event first, at the submission the record itself states: the
                # record exists only because the broker accepted the order.
                if current == BrokerExecutionStatus.REVIEWED:
                    floor = max(datetime.fromisoformat(order["submitted_at"]), floor)
                    steps.append((BrokerExecutionStatus.SUBMITTED, floor))
                if not steps or status != BrokerExecutionStatus.SUBMITTED:
                    steps.append(
                        (
                            status,
                            min(max(item.occurred_at or observed, floor), max(observed, floor)),
                        )
                    )
                try:
                    for step, occurred_at in steps:
                        append_execution_event(
                            conn,
                            BrokerExecutionEvent(
                                broker_event_id=(
                                    f"bev_{kind}_{record_id}_{step.value.lower()}_{stamp}"
                                ),
                                broker_execution_record_id=record_id,
                                order_intent_id=order["order_intent_id"],
                                execution_packet_id=order["execution_packet_id"],
                                execution_profile_id=profile.execution_profile_id,
                                status=step,
                                occurred_at=occurred_at,
                                detail=f"{kind}: {item.detail}"[:500],
                            ),
                        )
                except ValueError as error:
                    result.setdefault("problems", []).append("reconciled_event_rejected")
                    result["reason"] = str(error).splitlines()[0]
    return results


RECOVERY_WARNING = (
    "An earlier execution session for this intent ended without reporting, so an order may "
    "already exist at the broker. Before reviewing or placing anything, call get_equity_orders "
    "for this account filtered to this symbol and today, and look for an order matching this "
    "intent's side. If any such order exists, place nothing: report outcome 'submitted' with its "
    "broker order id and say in notes that it was found in order history. Placing again would "
    "duplicate it, because a rebuilt packet carries a new ref_id the broker cannot deduplicate. "
)


def execution_prompt(
    intent: OrderIntent, profile: ExecutionProfile, prior_attempts: int = 0
) -> str:
    return (RECOVERY_WARNING if prior_attempts else "") + (
        "You are the execution-only worker for an autonomous investment harness, launched "
        "unattended. Read docs/execution/EXECUTOR.md first and follow it exactly, including its "
        "tool and record mapping section. Execute exactly one order intent: "
        f"{intent.order_intent_id} ({intent.side.value} {intent.ticker}, target weight "
        f"{intent.target_weight}) for execution profile {profile.execution_profile_id}, "
        f"account alias {profile.account_alias}, account fingerprint "
        f"{profile.broker_account_fingerprint}. Limits: maximum order notional "
        f"${profile.max_order_notional:.2f}, maximum quote age "
        f"{profile.max_quote_age_seconds} seconds, maximum spread "
        f"{profile.max_spread_bps} bps. The packet expires "
        f"{profile.max_quote_age_seconds} seconds after its quote, so go straight from the "
        "quote to the packet and the broker review. EXECUTOR.md and this prompt hold everything "
        "you need: don't search the repository, logs or earlier sessions. For the current time "
        'run python -c "from datetime import UTC, datetime; '
        'print(datetime.now(UTC).isoformat())". Run repository commands with the python on PATH '
        "from the repository root and write files only under data/broker/. Never run git. Never "
        "research, resize, substitute a ticker or account, or continue to another intent. Place "
        "at most one order, with ref_id set to the UUID derived from the execution packet ID as "
        "EXECUTOR.md shows. Report every blocked outcome with its reason_code. If placement "
        "returns an "
        "ambiguous error, query get_equity_orders before any retry and never place again while "
        "an order with that ref_id may exist. Do not ask questions; no human will answer. Finish "
        "by returning only the JSON object required by the schema, with notes summarizing what "
        "the broker reported."
    )


def verify_report(
    conn: sqlite3.Connection, intent: OrderIntent, report: ExecutionReport
) -> list[str]:
    problems = []
    row = conn.execute(
        "SELECT broker_execution_record_id, broker_order_id, execution_packet_id "
        "FROM broker_execution_records WHERE order_intent_id = ?",
        (intent.order_intent_id,),
    ).fetchone()
    if report.order_intent_id != intent.order_intent_id:
        problems.append("report_intent_mismatch")
    if report.outcome in PLACED_OUTCOMES:
        if row is None:
            problems.append("unrecorded_submission")
        elif report.broker_order_id and row[1] != report.broker_order_id:
            problems.append("broker_order_id_mismatch")
    elif row is not None:
        problems.append("record_without_reported_placement")
    if report.outcome == "blocked" and report.reason_code is None:
        problems.append("unlabeled_block")
    if report.execution_packet_id:
        packet = conn.execute(
            "SELECT 1 FROM live_execution_packets WHERE execution_packet_id = ?",
            (report.execution_packet_id,),
        ).fetchone()
        if packet is None:
            problems.append("reported_packet_missing")
    return problems


def execute_pending(
    db_path: str | Path,
    profile: ExecutionProfile,
    *,
    model: str = DEFAULT_EXECUTION_MODEL,
    codex_home: str | Path | None = None,
    repo_root: str | Path = ".",
    log_dir: Path,
    now: datetime | None = None,
    clock: Callable[[], datetime] | None = None,
    session: Callable[..., Any] = run_broker_session,
    max_intents: int = 2,
    max_attempts: int = MAX_ATTEMPTS_PER_INTENT,
    min_retry_interval: timedelta = MIN_RETRY_INTERVAL,
    snapshot: Callable[[], object] | None = None,
    cancel_stale: bool = False,
) -> list[dict[str, Any]]:
    if not profile.enabled:
        raise ValueError(f"execution profile {profile.execution_profile_id} is disabled")
    log_dir.mkdir(parents=True, exist_ok=True)
    started = now or datetime.now(UTC)
    # A fixed ``now`` fixes the whole tick unless a clock is given too.
    read_clock = clock or ((lambda: started) if now is not None else (lambda: datetime.now(UTC)))
    database = Path(db_path)
    # Two executors on one database and profile would each see the other's intent as
    # unattempted, whatever log folder each was given.
    lock = database.with_name(f"{database.name}.executor-{profile.execution_profile_id}.lock")
    with exclusive(lock) as acquired:
        if not acquired:
            return [{"skipped": "executor_already_running"}]
        if cancel_stale:
            # The sweep places nothing and cancels only buys the close would otherwise leave
            # open: never a sale, which may be protecting the account, and never an order young
            # enough to have been placed this tick.
            day = started.astimezone(NEW_YORK).date()
            try:
                close = session_close(day)
            except CalendarCoverageError:
                close = None
            if close is None or not close - CANCEL_WINDOW <= started < close:
                return [{"skipped": "outside_cancel_window"}]
            with closing(connect(db_path)) as conn:
                stale = [
                    order
                    for order in unresolved_broker_orders(conn, profile)
                    if order["side"] == OrderSide.BUY.value
                    and datetime.fromisoformat(order["submitted_at"]) <= started - CANCEL_WINDOW
                ]
            if not stale:
                return []
            return reconcile_open_orders(
                db_path,
                profile,
                stale,
                session=session,
                model=model,
                codex_home=codex_home,
                log_dir=log_dir,
                clock=read_clock,
                cancel=True,
                deadline=close,
            )
        with closing(connect(db_path)) as conn:
            unresolved = unresolved_broker_orders(conn, profile)
        results = (
            reconcile_open_orders(
                db_path,
                profile,
                unresolved,
                session=session,
                model=model,
                codex_home=codex_home,
                log_dir=log_dir,
                clock=read_clock,
            )
            if unresolved
            else []
        )
        reconcile_failed = any(item.get("problems") for item in results)
        # A swap's buy waits for a snapshot taken after its sale filled, so a fill found here is
        # snapshotted now and the buy can go this tick rather than on a later valuation.
        if snapshot is not None and any(
            item.get("status") == "FILLED" and not item.get("problems") for item in results
        ):
            try:
                taken = snapshot()
                results.append(
                    {"post_fill_snapshot": getattr(taken, "portfolio_snapshot_id", "recorded")}
                )
            except (BrokerSessionFailure, ValueError, OSError) as error:
                results.append({"post_fill_snapshot": "failed", "reason": type(error).__name__})
        with closing(connect(db_path)) as conn:
            pending = pending_live_intents(conn, profile, now=started)
            ledger_path = log_dir / "executions.jsonl"
            history = attempt_history(ledger_path, session_boundary(started), conn)
            # When the broker's word on an earlier order is missing or contradictory, a buy could
            # spend cash that order holds and an order on its ticker could double it. Both wait
            # for a clean reconcile; a sale of another ticker only reduces exposure and still goes.
            unknown_tickers = (
                {order["ticker"] for order in unresolved_broker_orders(conn, profile)}
                if reconcile_failed
                else set()
            )
            # Held buys hold the sales that only fund them: selling for a buy that can't go
            # would leave the cash idle. A sale of a holding whose latest thesis review, as of
            # the pairing, judged it invalidated goes anyway, as the worker submits it anyway.
            funding_only = (
                {
                    row[0]
                    for row in conn.execute(
                        "SELECT s.sell_decision_id FROM swap_pairs s JOIN decision_records d "
                        "ON d.decision_id = s.sell_decision_id WHERE COALESCE(("
                        "SELECT json_extract(t.record_json, '$.state') FROM thesis_reviews t "
                        "WHERE t.mode = 'live' AND t.account_id = ? "
                        "AND json_extract(t.record_json, '$.ticker') = d.ticker "
                        "AND julianday(t.reviewed_at) <= julianday(s.created_at) "
                        "ORDER BY julianday(t.reviewed_at) DESC LIMIT 1), '') != 'invalidated'",
                        (profile.broker_account_fingerprint,),
                    )
                }
                if reconcile_failed
                else set()
            )
        # Sales go first and are never held back by the per-tick cap. The cap paces buys by the
        # sessions they launch, so buys held back by backoff or a pending swap don't use it up.
        intents = [intent for intent in pending if intent.side == OrderSide.SELL] + [
            intent for intent in pending if intent.side == OrderSide.BUY
        ]
        launched_buys = 0
        for intent in intents:
            if intent.side == OrderSide.BUY and launched_buys >= max_intents:
                break
            if reconcile_failed and (
                intent.side == OrderSide.BUY
                or intent.ticker in unknown_tickers
                or intent.decision_id in funding_only
            ):
                results.append(
                    {
                        "order_intent_id": intent.order_intent_id,
                        "skipped": "awaiting_order_reconciliation",
                    }
                )
                continue
            attempts, last_attempt = history.get(intent.order_intent_id, (0, None))
            if attempts >= max_attempts:
                results.append(
                    {"order_intent_id": intent.order_intent_id, "skipped": "attempt_cap_reached"}
                )
                continue
            if last_attempt is not None and started - last_attempt < min_retry_interval:
                results.append(
                    {"order_intent_id": intent.order_intent_id, "skipped": "retry_backoff"}
                )
                continue
            # A swap's buy is funded by its sale and, for a full exit, takes the slot it frees,
            # so only a complete fill releases it: a partial fill leaves both the holding and
            # too little cash. A full exit also waits until a snapshot taken after the fill no
            # longer holds the ticker, since a holding left behind would push the account past
            # its holdings cap. Like any intent, a waiting buy expires at the close.
            with closing(connect(db_path)) as conn:
                sale = conn.execute(
                    "SELECT r.broker_execution_record_id, o.intent_json FROM swap_pairs s "
                    "LEFT JOIN order_intents o ON o.decision_id = s.sell_decision_id "
                    "LEFT JOIN broker_execution_records r "
                    "ON r.order_intent_id = o.order_intent_id WHERE s.buy_decision_id = ?",
                    (intent.decision_id,),
                ).fetchone()
                sale_status = latest_execution_status(conn, sale[0]) if sale and sale[0] else None
                waiting = None
                if sale is not None:
                    if sale_status in {
                        BrokerExecutionStatus.CANCELED,
                        BrokerExecutionStatus.FAILED,
                    }:
                        waiting = "swap_sell_failed"
                    elif sale_status != BrokerExecutionStatus.FILLED:
                        waiting = "awaiting_swap_sale"
                    elif (sold := OrderIntent.model_validate_json(sale[1])).target_weight == 0:
                        after_fill = conn.execute(
                            "SELECT snapshot_json FROM live_portfolio_snapshots "
                            "WHERE execution_profile_id = ? AND julianday(captured_at) >= "
                            "(SELECT MAX(julianday(occurred_at)) FROM broker_execution_events "
                            "WHERE broker_execution_record_id = ? AND status = 'FILLED') "
                            "ORDER BY julianday(captured_at) DESC LIMIT 1",
                            (profile.execution_profile_id, sale[0]),
                        ).fetchone()
                        if after_fill is None or any(
                            position.ticker == sold.ticker
                            for position in LivePortfolioSnapshot.model_validate_json(
                                after_fill[0]
                            ).positions
                        ):
                            waiting = "awaiting_swap_position_close"
            if waiting is not None:
                results.append({"order_intent_id": intent.order_intent_id, "skipped": waiting})
                continue
            if intent.side == OrderSide.BUY:
                launched_buys += 1
            for rerun in (False, True):
                stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
                result: dict[str, Any] = {
                    "order_intent_id": intent.order_intent_id,
                    "ticker": intent.ticker,
                    "side": intent.side.value,
                    "attempted_at": started.isoformat(),
                }
                with closing(connect(db_path)) as conn:
                    conn.execute(
                        "INSERT OR IGNORE INTO execution_sessions VALUES (?, ?, ?)",
                        (intent.order_intent_id, started.isoformat(), model),
                    )
                    conn.commit()
                try:
                    report = session(
                        execution_prompt(intent, profile, attempts),
                        schema=ExecutionReport,
                        model=model,
                        codex_home=codex_home or default_codex_home(),
                        sandbox="workspace-write",
                        cwd=repo_root,
                        timeout_seconds=720,
                        log_path=log_dir / f"execute-{intent.order_intent_id}-{stamp}.log",
                        approved_tools=EXECUTION_TOOLS,
                    )
                except BrokerSessionFailure as error:
                    report = None
                    result["session_failure"] = str(error)
                with closing(connect(db_path)) as conn:
                    if report is not None:
                        result["report"] = report.model_dump(mode="json")
                        result["problems"] = verify_report(conn, intent, report)
                    else:
                        row = conn.execute(
                            "SELECT broker_order_id FROM broker_execution_records "
                            "WHERE order_intent_id=?",
                            (intent.order_intent_id,),
                        ).fetchone()
                        result["problems"] = [
                            "session_failed_after_submission" if row else "session_failed"
                        ]
                with ledger_path.open("a", encoding="utf-8") as ledger:
                    ledger.write(json.dumps(result) + "\n")
                results.append(result)
                attempts += 1
                # An expired packet or a stale quote says nothing about the price, only that the
                # session was slow, so waiting a tick to retry just delays the order. One more
                # session runs at once instead.
                if (
                    rerun
                    or attempts >= max_attempts
                    or report is None
                    or report.outcome != "blocked"
                    or report.reason_code not in {"packet_expired", "stale_quote"}
                ):
                    break
        # Holdings are published only from broker observations, so a fill is invisible to the
        # public portfolio until the next snapshot. Take one now; a failure is reported, not fatal.
        if snapshot is not None and any(
            item.get("report", {}).get("outcome") in {"filled", "partially_filled"}
            for item in results
        ):
            try:
                taken = snapshot()
                results.append(
                    {"post_fill_snapshot": getattr(taken, "portfolio_snapshot_id", "recorded")}
                )
            except (BrokerSessionFailure, ValueError, OSError) as error:
                results.append({"post_fill_snapshot": "failed", "reason": type(error).__name__})
        return results


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.broker.executor")
    parser.add_argument("--db", default="data/boustrategy.db")
    parser.add_argument("--profiles", default="ops/live.local.json")
    parser.add_argument("--profile", default="codex")
    parser.add_argument("--model", default=DEFAULT_EXECUTION_MODEL)
    parser.add_argument("--codex-home", default=default_codex_home())
    parser.add_argument("--logs", default="data/logs/broker")
    parser.add_argument("--max-intents", type=int, default=2)
    # Operator overrides for a supervised retry after a clean failure. Every retry still
    # checks broker order history before placing, so a relaxed cap can't duplicate an order.
    parser.add_argument("--max-attempts", type=int, default=MAX_ATTEMPTS_PER_INTENT)
    parser.add_argument(
        "--min-retry-minutes", type=float, default=MIN_RETRY_INTERVAL.total_seconds() / 60
    )
    # Off until the maintainer has watched a live sweep. A sweep run places nothing and works
    # only in the session's last quarter hour: it cancels buys the ledger still shows open,
    # which intents that expire at the close should never leave behind.
    parser.add_argument("--cancel-stale", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.max_attempts <= 20 or not 0 <= args.min_retry_minutes <= 60:
        parser.error("--max-attempts must be 1-20 and --min-retry-minutes 0-60")
    profile = get_live_profile(load_live_profiles(args.profiles), args.profile)

    def post_fill_snapshot() -> object:
        with closing(connect(args.db)) as conn:
            return collect_snapshot(
                conn,
                profile,
                model=DEFAULT_COLLECTOR_MODEL,
                codex_home=args.codex_home,
                log_dir=Path(args.logs),
            )

    results = execute_pending(
        args.db,
        profile,
        model=args.model,
        codex_home=args.codex_home,
        repo_root=os.getcwd(),
        log_dir=Path(args.logs),
        max_intents=args.max_intents,
        max_attempts=args.max_attempts,
        min_retry_interval=timedelta(minutes=args.min_retry_minutes),
        snapshot=post_fill_snapshot,
        cancel_stale=args.cancel_stale,
    )
    print(json.dumps({"executed": results}))
    if any(item.get("problems") for item in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
