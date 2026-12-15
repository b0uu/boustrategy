"""Trusted account and quote collection for the live profile.

A broker session reads Robinhood through the bot's Codex identity and returns one
observation. This module checks the account fingerprint, attaches the theme each
position was opened under, and persists the snapshot through the same storage
boundary the manual CLI uses. Nothing here reviews or places an order.
"""

import argparse
import json
import os
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.broker.config import get_live_profile, load_live_profiles
from app.broker.session import BrokerSessionFailure, run_broker_session
from app.schemas.live_execution import (
    BrokerPreflight,
    ExecutionProfile,
    LivePortfolioSnapshot,
    LivePosition,
)
from app.schemas.reporting import ReportingPosition, ValuationObservation, balance_reconciles
from app.storage.database import connect
from app.storage.records import save_live_portfolio_snapshot
from app.x.calendar import (
    NEW_YORK,
    CalendarCoverageError,
    completed_session,
    is_session,
    previous_session,
    session_close,
)

DEFAULT_COLLECTOR_MODEL = "gpt-5.6-luna"
_FINGERPRINT_COMMAND = (
    'python -c "import hashlib,sys; '
    'print(hashlib.sha256(sys.argv[1].strip().encode()).hexdigest()[:16])" <account_number>'
)


class ObservedPosition(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    ticker: str = Field(min_length=1, max_length=12)
    market_value: float = Field(ge=0.0)
    quantity: float = Field(ge=0.0)
    average_cost: float | None = Field(default=None, ge=0.0)
    price: float | None = Field(default=None, ge=0.0)
    quote_at: AwareDatetime | None = None


class AccountObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    broker_account_fingerprint: str = Field(pattern=r"^[a-f0-9]{16}$")
    account_number_last4: str | None = Field(default=None, max_length=4)
    account_equity: float = Field(gt=0.0)
    buying_power: float = Field(ge=0.0)
    cash: float | None = Field(default=None, ge=0.0)
    positions: list[ObservedPosition] = Field(default_factory=list, max_length=50)
    broker_reported_at: str | None = Field(default=None, max_length=64)
    spy_price: float | None = Field(default=None, gt=0.0)
    qqq_price: float | None = Field(default=None, gt=0.0)


class QuoteObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    broker_account_fingerprint: str = Field(pattern=r"^[a-f0-9]{16}$")
    ticker: str = Field(min_length=1, max_length=12)
    bid: float = Field(gt=0.0)
    ask: float = Field(gt=0.0)
    quote_at: AwareDatetime
    tradable: bool
    fractionable: bool
    regular_market_hours: bool
    account_equity: float = Field(gt=0.0)
    buying_power: float = Field(ge=0.0)
    current_position_value: float = Field(ge=0.0)


def default_codex_home() -> str:
    return os.environ.get("CODEX_HOME") or str(Path.home() / ".codex-boustrategy")


def account_selection(profile: ExecutionProfile) -> str:
    return (
        "The broker grant exposes several accounts, including personal ones. Call get_accounts, "
        "then for each account number compute its fingerprint by running "
        f"{_FINGERPRINT_COMMAND} in the shell. Use only the account whose fingerprint equals "
        f"{profile.broker_account_fingerprint} for every later call. Never print a full account "
        "number. Never call any tool that reviews, places, modifies or cancels an order."
    )


def snapshot_prompt(profile: ExecutionProfile) -> str:
    return (
        "You are a read-only account collector for an autonomous investment harness. "
        + account_selection(profile)
        + " Then call get_portfolio and get_equity_positions for that account, and "
        "get_equity_quotes for every ticker held. Report account_equity as the total account "
        "value including cash and positions; if the portfolio tool reports equity 0 while cash "
        "or buying power is positive, use cash plus the market value of positions. Report "
        "buying_power as cash available to buy, and cash as the account's actual cash balance, "
        "which is often a different number. For every open equity position report the ticker, "
        "share quantity, current market value in dollars, average cost per share, the current "
        "price per share, and quote_at as that quote's own ISO 8601 timestamp with a timezone "
        "offset. Leave price and quote_at null rather than guessing when a quote is "
        "unavailable. Also call get_equity_quotes for SPY and QQQ and report their current "
        "prices as spy_price and qqq_price, or null when unavailable; they tell the reviews "
        "whether the whole market is moving. Put the last four characters of the account number in "
        "account_number_last4 and the broker's own timestamp, if any, in broker_reported_at. "
        "Return only the JSON object required by the schema."
    )


def preflight_prompt(profile: ExecutionProfile, ticker: str, now: datetime | None = None) -> str:
    today = (now or datetime.now(UTC)).astimezone(NEW_YORK).date()
    close = session_close(today)
    hours = (
        f"Set regular_market_hours to true only if the current New York time is inside today's "
        f"regular session, 09:30 to {close:%H:%M}."
        if close is not None
        else "Today is not a trading day, so set regular_market_hours to false."
    )
    return (
        "You are a read-only quote collector for an autonomous investment harness. "
        + account_selection(profile)
        + f" Then, for the symbol {ticker}: call get_equity_quotes for the current bid, ask and "
        "the broker's quote timestamp; call get_equity_tradability for that account to learn "
        "whether the symbol is tradable and whether fractional shares are allowed; call "
        "get_portfolio for account_equity and buying_power; call get_equity_positions and report "
        f"current_position_value as the market value held in {ticker}, or 0 if none. "
        + hours
        + " quote_at must be an ISO 8601 timestamp with a timezone offset. Return only the JSON "
        "object required by the schema."
    )


def theme_for_ticker(conn: sqlite3.Connection, ticker: str, execution_profile_id: str) -> str:
    """The theme of the latest approved live BUY or ADD of this ticker for this profile.

    The 60% theme cap is measured on these themes, so a paper idea, a watchlist note or a
    rejected proposal must never reclassify a holding the account already owns.
    """
    row = conn.execute(
        "SELECT d.record_json FROM decision_records d JOIN policy_evaluations e "
        "ON e.decision_id = d.decision_id WHERE d.ticker=? AND d.decision IN ('BUY', 'ADD') "
        "AND json_extract(e.evaluation_json, '$.approved') = 1 "
        "AND json_extract(e.evaluation_json, '$.execution_mode') = 'LIVE' "
        "AND json_extract(e.evaluation_json, '$.execution_profile_id') = ? "
        "ORDER BY julianday(d.created_at) DESC LIMIT 1",
        (ticker, execution_profile_id),
    ).fetchone()
    if row is None:
        return "unclassified"
    return str(json.loads(row[0]).get("primary_theme_id") or "unclassified")


QUOTE_CLOCK_SKEW = timedelta(seconds=5)


def _money(value: float) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"))


def _valuation(
    observed: AccountObservation,
    profile: ExecutionProfile,
    positions: list[LivePosition],
    reporting_positions: list[ReportingPosition],
    captured: datetime,
    stamp: str,
) -> ValuationObservation:
    """Build the reporting fact that public value, allocation and returns are computed from.

    The execution snapshot answers "may this order proceed". This answers "what was the
    account worth", which the public store needs separately and will not infer.
    """
    local_day = captured.astimezone(NEW_YORK).date()
    close = session_close(local_day) if is_session(local_day) else None
    at_close = close is not None and captured >= close
    previous = None
    if at_close:
        try:
            previous = previous_session(local_day)
        except CalendarCoverageError:
            # The calendar can't name a session before its first covered one; daily P&L
            # already reports that day unavailable.
            previous = None
    equity = _money(observed.account_equity)
    cash = _money(observed.cash) if observed.cash is not None else None
    priced = all(item.price_quality == "current" for item in reporting_positions)
    held = sum(
        (item.market_value for item in reporting_positions if item.market_value is not None),
        Decimal(0),
    )
    complete = (
        cash is not None
        and priced
        and balance_reconciles(cash + held, equity, len(reporting_positions))
    )
    return ValuationObservation(
        observation_id=f"val_{profile.execution_profile_id}_{stamp}",
        external_event_id=f"broker_valuation_{profile.execution_profile_id}_{stamp}",
        mode="live",
        account_id=profile.broker_account_fingerprint,
        occurred_at=captured,
        # A snapshot captured at a supplied time can be recorded no earlier than it happened.
        recorded_at=max(datetime.now(UTC), captured),
        equity=equity,
        cash=cash,
        positions=reporting_positions,
        complete=complete,
        phase="session_close" if at_close else "intraday",
        session_date=local_day if at_close else None,
        previous_session_date=previous,
    )


def collect_snapshot(
    conn: sqlite3.Connection,
    profile: ExecutionProfile,
    *,
    model: str = DEFAULT_COLLECTOR_MODEL,
    codex_home: str | Path | None = None,
    now: datetime | None = None,
    session: Callable[..., Any] = run_broker_session,
    log_dir: Path | None = None,
) -> LivePortfolioSnapshot:
    started = now or datetime.now(UTC)
    stamp = started.strftime("%Y%m%dT%H%M%S%fZ")
    # A Codex session occasionally stalls before its first turn and never recovers, while a
    # fresh one usually answers at once, so a failed read is tried once more before any caller
    # (preparation, valuation or a review) hears of it.
    tries = 0
    while True:
        try:
            observed = session(
                snapshot_prompt(profile),
                schema=AccountObservation,
                model=model,
                codex_home=codex_home or default_codex_home(),
                log_path=log_dir
                / f"snapshot-{profile.execution_profile_id}-{stamp}{'-retry' if tries else ''}.log"
                if log_dir
                else None,
            )
            break
        except BrokerSessionFailure:
            tries += 1
            if tries == 2:
                raise
    if observed.broker_account_fingerprint != profile.broker_account_fingerprint:
        raise ValueError("collector_account_mismatch")
    # The observation happened when the broker answered, which is after the session started.
    # That one clock decides freshness, the snapshot time and whether the snapshot is a closing
    # valuation; a broker clock a few seconds early must not carry the snapshot across the open
    # or the close, so such a quote is accepted as of the observation instead.
    observed_at = now or datetime.now(UTC)
    local = observed_at.astimezone(NEW_YORK)
    close = session_close(local.date())
    opened = datetime.combine(local.date(), time(9, 30), NEW_YORK)
    held_lines: list[tuple[ObservedPosition, Decimal, Decimal | None, Decimal]] = []
    for observation in observed.positions:
        quantity = Decimal(str(observation.quantity))
        price = Decimal(str(observation.price)) if observation.price is not None else None
        # Derive the value from quantity times price so the reporting position reconciles
        # exactly; brokers round the two independently and the schema checks the product.
        value = (
            (quantity * price).quantize(Decimal("0.01"))
            if price is not None
            else _money(observation.market_value)
        )
        # A closed line is dropped before freshness is judged, so its quote can never stand in
        # for a held line of the same ticker.
        if value > 0:
            held_lines.append((observation, quantity, price, value))
    oldest_current: datetime | None = None
    # In the regular session a quote must be as fresh as one an order may use; outside it, the
    # last completed session's prices are the current ones, but nothing older.
    if close is not None and opened <= local < close:
        oldest_current = observed_at - timedelta(seconds=profile.max_quote_age_seconds)
    elif any(price is not None and line.quote_at for line, _, price, _ in held_lines):
        try:
            oldest_current = datetime.combine(completed_session(observed_at), time(9, 30), NEW_YORK)
        except CalendarCoverageError:
            # Before the calendar covers a completed session, no quote can be shown to be from it.
            oldest_current = None
    captured = observed_at
    positions: list[LivePosition] = []
    reporting_positions: list[ReportingPosition] = []
    for observation, quantity, price, value in held_lines:
        current = (
            price is not None
            and observation.quote_at is not None
            and oldest_current is not None
            and oldest_current <= observation.quote_at <= observed_at + QUOTE_CLOCK_SKEW
        )
        theme = theme_for_ticker(conn, observation.ticker, profile.execution_profile_id)
        positions.append(
            LivePosition(
                ticker=observation.ticker,
                market_value=float(value),
                primary_theme_id=theme,
            )
        )
        reporting_positions.append(
            ReportingPosition(
                ticker=observation.ticker,
                quantity=quantity,
                market_value=value,
                average_cost=Decimal(str(observation.average_cost))
                if observation.average_cost is not None
                else None,
                price=price,
                quote_at=min(observation.quote_at, observed_at)
                if current and observation.quote_at is not None
                else None,
                price_quality="current" if current else "missing",
                theme=theme,
                asset_class="equity",
            )
        )
    snapshot = LivePortfolioSnapshot(
        portfolio_snapshot_id=f"snap_{profile.execution_profile_id}_{stamp}",
        execution_profile_id=profile.execution_profile_id,
        broker_account_fingerprint=profile.broker_account_fingerprint,
        captured_at=captured,
        account_equity=float(_money(observed.account_equity)),
        buying_power=observed.buying_power,
        positions=positions,
        reporting=_valuation(observed, profile, positions, reporting_positions, captured, stamp),
        collector_model=model,
        index_prices={
            index: price
            for index, price in (("SPY", observed.spy_price), ("QQQ", observed.qqq_price))
            if price is not None
        },
    )
    save_live_portfolio_snapshot(conn, snapshot, profile)
    return snapshot


def collect_preflight(
    profile: ExecutionProfile,
    ticker: str,
    *,
    model: str = DEFAULT_COLLECTOR_MODEL,
    codex_home: str | Path | None = None,
    session: Callable[..., Any] = run_broker_session,
    log_dir: Path | None = None,
) -> BrokerPreflight:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    observed = session(
        preflight_prompt(profile, ticker),
        schema=QuoteObservation,
        model=model,
        codex_home=codex_home or default_codex_home(),
        log_path=log_dir / f"preflight-{ticker}-{stamp}.log" if log_dir else None,
    )
    if observed.broker_account_fingerprint != profile.broker_account_fingerprint:
        raise ValueError("collector_account_mismatch")
    if observed.ticker.upper() != ticker.upper():
        raise ValueError("collector_ticker_mismatch")
    return BrokerPreflight(
        execution_profile_id=profile.execution_profile_id,
        broker_account_fingerprint=profile.broker_account_fingerprint,
        account_equity=observed.account_equity,
        buying_power=observed.buying_power,
        ticker=ticker.upper(),
        current_position_value=observed.current_position_value,
        bid=observed.bid,
        ask=observed.ask,
        quote_at=observed.quote_at,
        tradable=observed.tradable,
        fractionable=observed.fractionable,
        regular_market_hours=observed.regular_market_hours,
    )


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.broker.collector")
    parser.add_argument("--db", default="data/boustrategy.db")
    parser.add_argument("--profiles", default="ops/live.local.json")
    parser.add_argument("--profile", default="codex")
    parser.add_argument("--model", default=DEFAULT_COLLECTOR_MODEL)
    parser.add_argument("--codex-home", default=default_codex_home())
    parser.add_argument("--logs", default="data/logs/broker")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("snapshot")
    preflight = subparsers.add_parser("preflight")
    preflight.add_argument("--ticker", required=True)
    prepare = subparsers.add_parser("prepare-live")
    prepare.add_argument("--slot", required=True)
    prepare.add_argument("--model-label", required=True)
    prepare.add_argument("--out", required=True)
    prepare.add_argument("--date")
    prepare.add_argument("--digest-dir", default="data/digests")
    args = parser.parse_args()

    profile = get_live_profile(load_live_profiles(args.profiles), args.profile)
    if not profile.enabled:
        raise ValueError(f"execution profile {profile.execution_profile_id} is disabled")
    log_dir = Path(args.logs)
    if args.command == "preflight":
        result = collect_preflight(
            profile, args.ticker, model=args.model, codex_home=args.codex_home, log_dir=log_dir
        )
        print(result.model_dump_json())
        return
    with closing(connect(args.db)) as conn:
        snapshot = collect_snapshot(
            conn, profile, model=args.model, codex_home=args.codex_home, log_dir=log_dir
        )
        summary: dict[str, Any] = {
            "portfolio_snapshot_id": snapshot.portfolio_snapshot_id,
            "captured_at": snapshot.captured_at.isoformat(),
            "account_equity": snapshot.account_equity,
            "buying_power": snapshot.buying_power,
            "positions": len(snapshot.positions),
        }
        if args.command == "prepare-live":
            from app.reason.run import prepare_live_runs

            on_date = date.fromisoformat(args.date) if args.date else datetime.now(NEW_YORK).date()
            runs = prepare_live_runs(
                conn,
                on_date,
                args.slot,
                args.out,
                [(profile.execution_profile_id, args.model_label, snapshot.portfolio_snapshot_id)],
                digest_dir=args.digest_dir,
            )
            summary["reasoning_runs"] = [run.reasoning_run_id for run in runs]
        print(json.dumps(summary))


if __name__ == "__main__":
    main()
