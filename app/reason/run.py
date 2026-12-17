import argparse
import hashlib
import json
import re
import sqlite3
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict

from app.broker.config import get_live_profile, load_live_profiles
from app.events.fetch import FOMC_COVERAGE_END, EarningsUnavailable
from app.events.store import parse_watchlist, refresh_earnings, sync_fomc
from app.paper.broker import settle
from app.paper.context import portfolio_context, position_tickers
from app.prices.cache import PricesUnavailable, latest_bar_date, refresh_ticker
from app.reason.live_context import PortfolioBaseline, live_portfolio_context
from app.regime.run import score_date
from app.schemas.decision_record import RegimeState
from app.schemas.live_execution import ExecutionProfile, LivePortfolioSnapshot
from app.schemas.order_intent import ExecutionMode
from app.schemas.policy_reporting import PolicyEvaluationRecord, PolicyInputIdentity
from app.schemas.reasoning_run import ReasoningRun, ReasoningRunResult, reasoning_run_id
from app.state.pipeline import DecisionStatus, ProcessOutcome, process_decision
from app.storage.crisis import crisis_reasons
from app.storage.database import connect
from app.storage.records import (
    complete_reasoning_run,
    get_decision_record,
    get_live_portfolio_snapshot,
    get_reasoning_run,
    save_reasoning_run,
)
from app.storage.runtime import get_run, immediate, validate_fence
from app.storage.short_watchlist import short_call_report, short_watchlist_history
from app.triggers.evaluate import evaluate_triggers
from app.triggers.store import mark_triggers
from app.x.calendar import NEW_YORK, completed_session, completed_through, is_session, session_close
from app.x.pipeline import STALE_RUN_AGE

from .intake import build_intake

_CONSIDERED_STATUSES = {
    DecisionStatus.POLICY_APPROVED,
    DecisionStatus.POLICY_REJECTED,
    DecisionStatus.ORDER_INTENT_CREATED,
}
LIVE_SNAPSHOT_MAX_AGE = timedelta(minutes=5)
# In crisis mode a review whose account refresh failed may still sell on a snapshot this old;
# the executor reads a fresh quote per order, so nothing trades on the stale prices.
STALE_SELL_MAX_AGE = timedelta(minutes=30)
# U.S. equity and ETF symbols the daily-bar feed can serve.
_PRICED_TICKER = re.compile(r"^[A-Z][A-Z0-9.-]{0,9}$")


class PreparationResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_date: date
    prepared_at: datetime
    digest_path: str
    completed_digest_runs: list[str]
    refreshed_price_bars: dict[str, int]
    refreshed_calendar_events: dict[str, int]
    earnings_unavailable: list[str] = []
    counterfactual_prices_unavailable: list[str] = []
    fills_created: int
    intents_awaiting_price: int
    trigger_counts: dict[str, int]
    regime: RegimeState
    raw_regime: RegimeState
    regime_score: int
    bundle_path: str


_DIGEST_SLOT_ORDER = {"morning": 0, "midday": 1, "afternoon": 2, "close": 3, "weekly": 4}
# Stamped into a bundle prepared while X was down or out of credit, so the reviewing agent and
# the audit trail both see that the day's social evidence is missing rather than empty.
DIGEST_UNAVAILABLE = (
    "X digest unavailable for {on_date} (status: {reason}); proceeding with holdings, exposure, "
    "and risk review on independently fresh broker and market data."
)


def _completed_digest_runs(
    conn: sqlite3.Connection,
    on_date: date,
    digest_path: Path,
    *,
    allow_missing_digest: bool = False,
    now: datetime | None = None,
) -> list[str]:
    """The same-day digester runs a review may rely on.

    `allow_missing_digest` lets a live risk review go ahead on independently fresh broker and
    market data when X produced nothing today, returning an empty list instead of raising. It
    never waives the race guard: a digest still genuinely in flight holds the review back.
    """
    if not digest_path.is_file() and not allow_missing_digest:
        raise FileNotFoundError(f"missing same-day digest: {digest_path}")
    # A run is placed by when it last (re)started, not by its original start, which stays the
    # watermark for the posts it fetched: a morning run resumed after midday's digest holds posts
    # that digest never saw.
    rows = [
        (run_id, slot, active_at, "failed" if status == "started" and expired else status)
        for run_id, slot, active_at, status, expired in conn.execute(
            """
        SELECT run_id, slot, COALESCE(activity_at, started_at), status,
            julianday(COALESCE(activity_at, started_at)) <= julianday(?) AS expired
        FROM x_runs WHERE substr(run_id, 1, 10) = ? ORDER BY started_at, run_id
        """,
            (((now or datetime.now(UTC)) - STALE_RUN_AGE).isoformat(), on_date.isoformat()),
        )
    ]
    if not rows and not allow_missing_digest:
        raise ValueError(f"no digester run recorded for {on_date}")
    latest_digested = max(
        (
            (active_at, _DIGEST_SLOT_ORDER.get(slot, 99))
            for _, slot, active_at, status in rows
            if status == "digested"
        ),
        default=None,
    )
    # A failed run (an X outage, exhausted API credits) doesn't hold reviews back: they go ahead on
    # the digests that completed. An earlier exported run whose posts were swept into a later
    # digested run doesn't either. One still running does, so a review never races its digest.
    incomplete = [
        f"{run_id}:{status}"
        for run_id, slot, active_at, status in rows
        if status not in ("digested", "failed")
        and not (
            status == "exported"
            and latest_digested is not None
            and (active_at, _DIGEST_SLOT_ORDER.get(slot, 99)) < latest_digested
        )
    ]
    if incomplete:
        raise ValueError(f"digester runs aren't complete: {', '.join(incomplete)}")
    completed = [run_id for run_id, _, _, status in rows if status == "digested"]
    if not completed and not allow_missing_digest:
        raise ValueError(f"no digester run completed for {on_date}")
    # A digested run whose file is gone leaves the review nothing to read, so it is the same
    # degraded day as one with no digest at all.
    return completed if digest_path.is_file() else []


def _pending_intent_dates(conn: sqlite3.Connection) -> dict[str, date]:
    rows = conn.execute(
        """
        SELECT o.ticker, o.created_at
        FROM order_intents o
        LEFT JOIN paper_fills f ON f.order_intent_id = o.order_intent_id
        WHERE f.fill_id IS NULL AND o.execution_mode = 'PAPER'
        ORDER BY o.ticker
        """
    ).fetchall()
    pending: dict[str, date] = {}
    for ticker, created_at in rows:
        session_date = datetime.fromisoformat(created_at).astimezone(NEW_YORK).date()
        pending[ticker] = min(pending.get(ticker, session_date), session_date)
    return pending


def _historical_price_tickers(conn: sqlite3.Connection) -> set[str]:
    """Every ticker BouStrategy has held live, decided on, or weighed in a review's hunt."""
    tickers = [
        position["ticker"]
        for (snapshot_json,) in conn.execute("SELECT snapshot_json FROM live_portfolio_snapshots")
        for position in json.loads(snapshot_json)["positions"]
    ]
    tickers += [
        ticker for (ticker,) in conn.execute("SELECT DISTINCT ticker FROM decision_records")
    ]
    tickers += [
        candidate["ticker"]
        for (ledger_json,) in conn.execute("SELECT ledger_json FROM review_ledgers")
        for candidate in json.loads(ledger_json)["candidates"]
    ]
    normalized = {ticker.strip().upper() for ticker in tickers}
    return {ticker for ticker in normalized if _PRICED_TICKER.fullmatch(ticker)}


def prepare_session(
    conn: sqlite3.Connection,
    on_date: date,
    out_dir: str | Path,
    *,
    digest_dir: str | Path = "data/digests",
    watchlist_path: str | Path = "docs/watchlist.md",
    allow_missing_digest: bool = False,
) -> PreparationResult:
    digest_path = Path(digest_dir) / f"{on_date.isoformat()}.md"
    completed_runs = _completed_digest_runs(
        conn, on_date, digest_path, allow_missing_digest=allow_missing_digest
    )

    pending = _pending_intent_dates(conn)
    # Open short calls are tracked like holdings: their removal conditions are judged on closes,
    # so the monitor needs their bars refreshed even though the account holds no position.
    shorts = {
        call.ticker
        for mode in ("PAPER", "LIVE")
        for call in short_watchlist_history(conn, mode)
        if call.removed_at is None
    }
    # Live holdings come due for thesis review on their price moves, volume, earnings and
    # drawdowns, so they're tracked whether or not the watchlist names them.
    live_holdings = {
        position.ticker
        for (snapshot_json,) in conn.execute(
            "SELECT snapshot_json FROM live_portfolio_snapshots s WHERE julianday(captured_at)="
            "(SELECT MAX(julianday(captured_at)) FROM live_portfolio_snapshots "
            "WHERE execution_profile_id=s.execution_profile_id)"
        )
        for position in LivePortfolioSnapshot.model_validate_json(snapshot_json).positions
    }
    tracked_tickers = sorted(
        set(parse_watchlist(watchlist_path))
        | set(position_tickers(conn))
        | set(pending)
        | shorts
        | live_holdings
    )
    # 100 calendar days cover the 60 sessions the beta to QQQ is measured over.
    default_start = on_date - timedelta(days=100)
    refresh_starts = {
        ticker: min(default_start, pending.get(ticker, on_date) - timedelta(days=7))
        for ticker in tracked_tickers
    }
    regime_start = on_date - timedelta(days=760)
    for ticker in ("SPY", "QQQ", "SMH"):
        refresh_starts[ticker] = min(refresh_starts.get(ticker, on_date), regime_start)

    # Daily bars stop at the last completed session: a bar fetched while today still trades
    # would sit in daily_prices as if it were a close.
    completed_date = completed_through(on_date, datetime.now(UTC))
    refreshed: dict[str, int] = {}
    for ticker, start in sorted(refresh_starts.items()):
        refreshed[ticker] = refresh_ticker(conn, ticker, start, completed_date + timedelta(days=1))
    # Names no longer held or never bought keep their daily bars so exits, passes and de-risking
    # sales can be judged against what the price did next. They feed no earnings or triggers,
    # and a delisted or renamed one must never cost the session its review.
    counterfactual_unavailable: list[str] = []
    for ticker in sorted(_historical_price_tickers(conn) - set(refresh_starts)):
        latest = latest_bar_date(conn, ticker)
        # Every preparation runs inside the short window before its review, so a name already
        # priced through the completed session is not refetched by the later preparations that day.
        # A bar dated the completed session but fetched while it still traded (a manual trigger
        # run) is not its close, so it doesn't count.
        if latest is not None and latest > completed_date:
            continue
        if latest == completed_date:
            fetched_at = conn.execute(
                "SELECT fetched_at FROM daily_prices WHERE ticker = ? AND bar_date = ?",
                (ticker, latest.isoformat()),
            ).fetchone()[0]
            close = session_close(completed_date)
            if close is not None and datetime.fromisoformat(fetched_at) >= close:
                continue
        # The five-day overlap re-reads bars a recent split or dividend adjustment may have moved.
        start = default_start if latest is None else latest - timedelta(days=5)
        try:
            refreshed[ticker] = refresh_ticker(
                conn, ticker, start, completed_date + timedelta(days=1)
            )
        except PricesUnavailable:
            counterfactual_unavailable.append(ticker)

    fills, awaiting = settle(conn, through_date=completed_date)
    # One ticker's earnings feed breaking must not cost the session its review: the calendar is
    # context, while prices, regime, triggers and the intake are what the review runs on.
    calendar_counts: dict[str, int] = {}
    earnings_unavailable: list[str] = []
    for ticker in tracked_tickers:
        try:
            calendar_counts[ticker] = refresh_earnings(conn, ticker, today=on_date)
        except EarningsUnavailable:
            earnings_unavailable.append(ticker)
    calendar_counts["FOMC"] = sync_fomc(conn, FOMC_COVERAGE_END)
    trigger_counts = evaluate_triggers(conn, tracked_tickers, completed_date)
    published, score = score_date(conn, completed_date)
    bundle_path = build_intake(
        conn,
        on_date,
        out_dir,
        digest_dir,
        digest_banner=None
        if completed_runs
        else DIGEST_UNAVAILABLE.format(
            on_date=on_date.isoformat(),
            reason="digest file missing"
            if conn.execute(
                "SELECT 1 FROM x_runs WHERE substr(run_id, 1, 10) = ? AND status = 'digested'",
                (on_date.isoformat(),),
            ).fetchone()
            else "no digester run completed",
        ),
    )
    result = PreparationResult(
        session_date=on_date,
        prepared_at=datetime.now(UTC),
        digest_path=digest_path.as_posix(),
        completed_digest_runs=completed_runs,
        refreshed_price_bars=refreshed,
        refreshed_calendar_events=calendar_counts,
        earnings_unavailable=earnings_unavailable,
        counterfactual_prices_unavailable=counterfactual_unavailable,
        fills_created=fills,
        intents_awaiting_price=awaiting,
        trigger_counts=trigger_counts,
        regime=published,
        raw_regime=score.raw_regime,
        regime_score=score.score,
        bundle_path=bundle_path.as_posix(),
    )
    receipt_path = Path(out_dir) / "preparation.json"
    receipt_path.write_text(result.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return result


def prepare_live_runs(
    conn: sqlite3.Connection,
    on_date: date,
    slot: str,
    out_dir: str | Path,
    profiles: list[tuple[str, str, str]],
    *,
    digest_dir: str | Path = "data/digests",
    started_at: datetime | None = None,
) -> list[ReasoningRun]:
    start = started_at or datetime.now(UTC)
    # Broker snapshots, prices and regime are fresh on their own, so a dead X day degrades the
    # intake instead of cancelling the review; the banner keeps that explicit in the bundle. A
    # digest still in flight holds preparation back, as it does a scheduled review.
    completed = _completed_digest_runs(
        conn,
        on_date,
        Path(digest_dir) / f"{on_date.isoformat()}.md",
        allow_missing_digest=True,
        now=start,
    )
    digested = conn.execute(
        "SELECT 1 FROM x_runs WHERE substr(run_id, 1, 10) = ? AND status = 'digested'",
        (on_date.isoformat(),),
    ).fetchone()
    bundle_path = build_intake(
        conn,
        on_date,
        out_dir,
        digest_dir,
        live=True,
        digest_banner=None
        if completed
        else DIGEST_UNAVAILABLE.format(
            on_date=on_date.isoformat(),
            reason="digest file missing" if digested else "no digester run completed",
        ),
    )
    bundle_hash = hashlib.sha256(bundle_path.read_bytes()).hexdigest()
    runs = []
    for execution_profile_id, model_label, portfolio_snapshot_id in profiles:
        snapshot = get_live_portfolio_snapshot(conn, portfolio_snapshot_id)
        if snapshot is None:
            raise ValueError(f"missing portfolio snapshot {portfolio_snapshot_id}")
        if snapshot.execution_profile_id != execution_profile_id:
            raise ValueError("portfolio snapshot profile mismatch")
        if snapshot.captured_at > start or start - snapshot.captured_at > LIVE_SNAPSHOT_MAX_AGE:
            raise ValueError("initial portfolio snapshot is stale")
        run = ReasoningRun(
            reasoning_run_id=reasoning_run_id(on_date, slot, execution_profile_id),
            session_date=on_date,
            slot=slot,
            execution_profile_id=execution_profile_id,
            model_label=model_label,
            shared_bundle_path=bundle_path.as_posix(),
            shared_bundle_sha256=bundle_hash,
            portfolio_snapshot_id=portfolio_snapshot_id,
            started_at=start,
        )
        save_reasoning_run(conn, run)
        runs.append(run)
    return runs


def _submit_decision(
    conn: sqlite3.Connection,
    record_data: dict[str, Any],
    on_date: date,
    *,
    execution_mode: ExecutionMode = ExecutionMode.PAPER,
    execution_profile_id: str = "",
    reasoning_run_id: str = "",
    submission_snapshot_id: str = "",
    execution_profile: ExecutionProfile | None = None,
    submitted_at: datetime | None = None,
    runtime_bound: bool = False,
    funded_by_sale: bool = False,
    frees_holding: bool = False,
    swap_sale: tuple[str, float] | None = None,
    max_snapshot_age: timedelta = LIVE_SNAPSHOT_MAX_AGE,
    recorded_rejection: PolicyEvaluationRecord | None = None,
    crisis: bool | None = None,
    baseline: PortfolioBaseline | None = None,
    runtime_attempt_id: str | None = None,
) -> ProcessOutcome:
    raw_ticker = record_data.get("ticker")
    ticker = raw_ticker if isinstance(raw_ticker, str) else None
    if execution_mode == ExecutionMode.PAPER:
        portfolio = portfolio_context(conn, on_date, exclude_ticker=ticker)
    else:
        if execution_profile is None or not execution_profile.enabled:
            raise ValueError("live submission requires an enabled execution profile")
        if execution_profile.execution_profile_id != execution_profile_id:
            raise ValueError("live submission profile mismatch")
        run = get_reasoning_run(conn, reasoning_run_id)
        if run is None:
            raise ValueError(f"missing reasoning run {reasoning_run_id}")
        # Runtime submissions are bound to their attempt by validate_fence and the
        # identity check in submit_decision; the legacy PREPARED guard is for manual ones.
        if run.result != ReasoningRunResult.PREPARED and not runtime_bound:
            raise ValueError("reasoning run is not PREPARED")
        if run.execution_profile_id != execution_profile_id:
            raise ValueError("reasoning run profile mismatch")
        if not submission_snapshot_id:
            raise ValueError("live submission requires a fresh portfolio snapshot")
        snapshot = get_live_portfolio_snapshot(conn, submission_snapshot_id)
        if snapshot is None:
            raise ValueError(f"missing portfolio snapshot {submission_snapshot_id}")
        if snapshot.execution_profile_id != execution_profile_id:
            raise ValueError("portfolio snapshot profile mismatch")
        if snapshot.broker_account_fingerprint != execution_profile.broker_account_fingerprint:
            raise ValueError("portfolio snapshot account mismatch")
        now = submitted_at or datetime.now(UTC)
        if (
            on_date != now.astimezone(NEW_YORK).date()
            or run.session_date != on_date
            or (
                record_data.get("decision") in {"BUY", "ADD", "TRIM", "SELL"}
                and not is_session(on_date)
            )
        ):
            raise ValueError("prepared_session_stale")
        if snapshot.captured_at > now or now - snapshot.captured_at > max_snapshot_age:
            raise ValueError("portfolio snapshot is stale")
        raw_decision_id = record_data.get("decision_id")
        if not isinstance(raw_decision_id, str) or not raw_decision_id.startswith(
            f"{reasoning_run_id}_"
        ):
            raise ValueError("live decision_id must use the reasoning run namespace")
        portfolio = live_portfolio_context(
            conn,
            snapshot,
            on_date,
            exclude_ticker=ticker.strip().upper() if ticker else None,
            funded_by_sale=funded_by_sale,
            frees_holding=frees_holding,
            swap_sale=swap_sale,
            crisis=bool(crisis_reasons(conn, snapshot, snapshot.captured_at))
            if crisis is None
            else crisis,
            baseline=baseline,
            runtime_attempt_id=runtime_attempt_id,
        )
    evaluation_time = submitted_at or datetime.now(UTC)
    regime_date = (
        completed_session(evaluation_time) if execution_mode == ExecutionMode.LIVE else on_date
    )
    regime_row = conn.execute(
        "SELECT snapshot_date, regime, raw_regime, score, components_json, computed_at "
        "FROM regime_snapshots WHERE snapshot_date<=? AND julianday(computed_at)<=julianday(?) "
        "ORDER BY snapshot_date DESC LIMIT 1",
        (regime_date.isoformat(), evaluation_time.isoformat()),
    ).fetchone()
    if execution_mode == ExecutionMode.LIVE:
        expected_session = completed_session(evaluation_time)
        if regime_row is None:
            raise ValueError("regime_missing")
        if date.fromisoformat(regime_row[0]) != expected_session:
            raise ValueError("regime_stale")
        close = session_close(expected_session)
        if close is None or datetime.fromisoformat(regime_row[5]) < close:
            raise ValueError("regime_precedes_completed_session")
    true_regime_state = RegimeState(regime_row[1]) if regime_row else None
    current_weight = None
    if execution_mode == ExecutionMode.LIVE:
        assert snapshot is not None
        current_weight = (
            sum(
                p.market_value
                for p in snapshot.positions
                if p.ticker == (ticker or "").strip().upper()
            )
            / snapshot.account_equity
        )
    identity = PolicyInputIdentity(
        portfolio_snapshot_id=submission_snapshot_id or None,
        regime_snapshot_id=regime_row[0] if regime_row else None,
        regime_snapshot_hash=hashlib.sha256(json.dumps(list(regime_row)).encode()).hexdigest()
        if regime_row
        else None,
        current_weight=current_weight,
    )
    if execution_mode == ExecutionMode.LIVE:
        outcome = process_decision(
            conn,
            record_data,
            portfolio,
            true_regime_state,
            received_at=evaluation_time,
            input_identity=identity,
            execution_mode=execution_mode,
            execution_profile_id=execution_profile_id,
            commit=False,
            recorded_rejection=recorded_rejection,
        )
        if outcome.decision_id is None:
            raise ValueError("live submission requires a valid decision_id")
        assert run is not None
        authored = get_decision_record(conn, outcome.decision_id)
        if (
            authored
            and authored.public_narrative
            and any(
                stage.started_at and stage.started_at < run.started_at
                for stage in authored.public_narrative.stages
            )
        ):
            raise ValueError("public stage precedes its reasoning run")
        existing_link = conn.execute(
            """
            SELECT reasoning_run_id, submission_snapshot_id
            FROM reasoning_run_decisions WHERE decision_id = ?
            """,
            (outcome.decision_id,),
        ).fetchone()
        if existing_link is not None and existing_link != (
            reasoning_run_id,
            submission_snapshot_id,
        ):
            raise ValueError("decision is linked to another reasoning run or snapshot")
        conn.execute(
            """
            INSERT OR IGNORE INTO reasoning_run_decisions
                (reasoning_run_id, decision_id, submission_snapshot_id)
            VALUES (?, ?, ?)
            """,
            (reasoning_run_id, outcome.decision_id, submission_snapshot_id),
        )
    else:
        outcome = process_decision(
            conn,
            record_data,
            portfolio,
            true_regime_state,
            received_at=evaluation_time,
            input_identity=identity,
            execution_mode=execution_mode,
            execution_profile_id=execution_profile_id,
            commit=False,
            recorded_rejection=recorded_rejection,
        )
    return outcome


def submit_decision(
    conn: sqlite3.Connection,
    record_data: dict[str, Any],
    on_date: date,
    consume_trigger_ids: list[str] | None = None,
    *,
    execution_mode: ExecutionMode = ExecutionMode.PAPER,
    execution_profile_id: str = "",
    reasoning_run_id: str = "",
    submission_snapshot_id: str = "",
    execution_profile: ExecutionProfile | None = None,
    submitted_at: datetime | None = None,
    runtime_attempt_id: str | None = None,
    fence: int | None = None,
    funded_by_sale: bool = False,
    frees_holding: bool = False,
    swap_sale: tuple[str, float] | None = None,
    max_snapshot_age: timedelta = LIVE_SNAPSHOT_MAX_AGE,
    commit: bool = True,
    recorded_rejection: PolicyEvaluationRecord | None = None,
    crisis: bool | None = None,
    baseline: PortfolioBaseline | None = None,
) -> ProcessOutcome:
    """Submit one decision; with ``commit=False`` it joins the caller's open transaction.

    ``recorded_rejection`` records a decision the caller already evaluated and rejected,
    through the same identity, fence and linkage checks, without evaluating it again. A
    runtime review passes the crisis verdict and the ``baseline`` of orders it is bound to.
    """
    processing_time = submitted_at or datetime.now(UTC)
    if (runtime_attempt_id is None) != (fence is None):
        raise ValueError("runtime submission requires both attempt and fence")
    # Consuming triggers commits on its own, which would end the caller's transaction early.
    if not commit and (not conn.in_transaction or consume_trigger_ids):
        raise ValueError("an uncommitted submission needs the caller's transaction")
    with immediate(conn) if commit else nullcontext():
        if runtime_attempt_id is not None and fence is not None:
            attempt = validate_fence(conn, runtime_attempt_id, fence, processing_time)
            runtime_run = get_run(conn, attempt.run_id)
            if (
                runtime_run.mode != execution_mode.value.lower()
                or runtime_run.execution_profile_id != execution_profile_id
                or runtime_run.session_date != on_date
                or runtime_run.session_date != processing_time.astimezone(NEW_YORK).date()
                or runtime_run.reasoning_run_id != (reasoning_run_id or None)
            ):
                raise ValueError("runtime submission identity mismatch")
            prefix = (
                (runtime_run.reasoning_run_id or runtime_run.run_id)
                + "_"
                + runtime_attempt_id
                + "_"
            )
            if not str(record_data.get("decision_id", "")).startswith(prefix):
                raise ValueError("decision must use its attempt namespace")
        outcome = _submit_decision(
            conn,
            record_data,
            on_date,
            execution_mode=execution_mode,
            execution_profile_id=execution_profile_id,
            reasoning_run_id=reasoning_run_id,
            submission_snapshot_id=submission_snapshot_id,
            execution_profile=execution_profile,
            submitted_at=processing_time,
            runtime_bound=runtime_attempt_id is not None,
            funded_by_sale=funded_by_sale,
            frees_holding=frees_holding,
            swap_sale=swap_sale,
            max_snapshot_age=max_snapshot_age,
            recorded_rejection=recorded_rejection,
            crisis=crisis,
            baseline=baseline,
            runtime_attempt_id=runtime_attempt_id,
        )
        if runtime_attempt_id and outcome.decision_id:
            existing = conn.execute(
                "SELECT runtime_attempt_id FROM decision_records WHERE decision_id=?",
                (outcome.decision_id,),
            ).fetchone()
            if existing and existing[0] not in {"", runtime_attempt_id}:
                raise ValueError("decision belongs to another attempt")
            conn.execute(
                "UPDATE decision_records SET runtime_attempt_id=? WHERE decision_id=?",
                (runtime_attempt_id, outcome.decision_id),
            )
    if consume_trigger_ids and outcome.final_status in _CONSIDERED_STATUSES:
        mark_triggers(conn, consume_trigger_ids, "consumed")
    return outcome


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.reason.run")
    parser.add_argument("--db", default="data/boustrategy.db")
    subparsers = parser.add_subparsers(dest="command", required=True)

    prepare_parser = subparsers.add_parser("prepare")
    prepare_parser.add_argument("--date")
    prepare_parser.add_argument("--out", required=True)
    prepare_parser.add_argument("--digest-dir", default="data/digests")
    prepare_parser.add_argument("--watchlist", default="docs/watchlist.md")
    prepare_parser.add_argument(
        "--allow-missing-digest",
        action="store_true",
        help="live preparation only: go ahead with the X digest bannered as unavailable when X "
        "produced nothing today; paper preparation must not pass this",
    )

    intake_parser = subparsers.add_parser("intake")
    intake_parser.add_argument("--date")
    intake_parser.add_argument("--out", required=True)

    shorts_parser = subparsers.add_parser("shorts")
    shorts_parser.add_argument("--date")
    shorts_parser.add_argument("--mode", choices=("live", "paper"), default="live")
    shorts_parser.add_argument("--profile")
    shorts_parser.add_argument("--json", action="store_true")

    live_prepare_parser = subparsers.add_parser("prepare-live")
    live_prepare_parser.add_argument("--date")
    live_prepare_parser.add_argument("--slot", required=True)
    live_prepare_parser.add_argument("--out", required=True)
    live_prepare_parser.add_argument("--runs", required=True)
    live_prepare_parser.add_argument("--digest-dir", default="data/digests")

    complete_parser = subparsers.add_parser("complete-live")
    complete_parser.add_argument("--in", dest="input_path", required=True)

    submit_parser = subparsers.add_parser("submit")
    submit_parser.add_argument("--in", dest="input_path", required=True)
    submit_parser.add_argument("--date")
    submit_parser.add_argument("--consume-triggers")
    submit_parser.add_argument("--execution-profile")
    submit_parser.add_argument("--live-profiles", default="ops/live.local.json")
    submit_parser.add_argument("--reasoning-run")
    submit_parser.add_argument("--portfolio-snapshot")

    backfill_parser = subparsers.add_parser("backfill-prices")
    # Accepted after the subcommand too, so the one-shot backfill reads as one command line.
    backfill_parser.add_argument("--db", default=argparse.SUPPRESS)
    backfill_parser.add_argument("--since", default="2026-09-01")
    backfill_parser.add_argument("--date")

    args = parser.parse_args()
    conn = connect(args.db)
    try:
        on_date = (
            date.fromisoformat(args.date)
            if getattr(args, "date", None)
            else datetime.now(ZoneInfo("America/New_York")).date()
        )
        if args.command == "prepare":
            result = prepare_session(
                conn,
                on_date,
                args.out,
                digest_dir=args.digest_dir,
                watchlist_path=args.watchlist,
                allow_missing_digest=args.allow_missing_digest,
            )
            print(result.model_dump_json())
        elif args.command == "intake":
            print(build_intake(conn, on_date, args.out))
        elif args.command == "shorts":
            report = short_call_report(conn, args.mode.upper(), args.profile, on_date)
            if args.json:
                print(json.dumps(report, indent=1))
            elif not report:
                print("No short calls recorded.")
            else:
                for item in report:
                    ended = item["removed_at"] or "open"
                    percent = item["short_return_percent"]
                    print(
                        f"{item['ticker']:6} {item['status']:8} declared {item['declared_at']} at "
                        f"{item['declared_price']} -> {item['end_price']} ({ended}), "
                        f"{'n/a' if percent is None else format(percent, '+.2f') + '%'}, "
                        f"{item['days_listed']}d, due={item['due'] or 'no'}"
                    )
        elif args.command == "prepare-live":
            payload = json.loads(Path(args.runs).read_text(encoding="utf-8"))
            profiles = [
                (
                    item["execution_profile_id"],
                    item["model_label"],
                    item["portfolio_snapshot_id"],
                )
                for item in payload
            ]
            runs = prepare_live_runs(
                conn,
                on_date,
                args.slot,
                args.out,
                profiles,
                digest_dir=args.digest_dir,
            )
            print(json.dumps({"runs": [run.model_dump(mode="json") for run in runs]}))
        elif args.command == "backfill-prices":
            since = date.fromisoformat(args.since)
            last_session = completed_through(on_date, datetime.now(UTC))
            if since > last_session:
                parser.error(f"--since {since} is after the last completed session {last_session}")
            end = last_session + timedelta(days=1)
            backfilled: dict[str, int] = {}
            unavailable: list[str] = []
            # Every ticker is re-read from --since, not from its latest bar, so a gap between an
            # exit and today is filled whole.
            for ticker in sorted(_historical_price_tickers(conn) | {"SPY", "QQQ", "SMH"}):
                try:
                    backfilled[ticker] = refresh_ticker(conn, ticker, since, end)
                except PricesUnavailable:
                    unavailable.append(ticker)
            print(json.dumps({"refreshed_price_bars": backfilled, "unavailable": unavailable}))
        elif args.command == "complete-live":
            run = ReasoningRun.model_validate_json(
                Path(args.input_path).read_text(encoding="utf-8")
            )
            completed = complete_reasoning_run(conn, run)
            print(
                json.dumps(
                    {
                        "reasoning_run_id": completed.reasoning_run_id,
                        "result": completed.result.value,
                        "decision_ids": completed.decision_ids,
                    }
                )
            )
        else:
            record_data = json.loads(Path(args.input_path).read_text(encoding="utf-8"))
            trigger_ids = args.consume_triggers.split(",") if args.consume_triggers else []
            execution_mode = ExecutionMode.PAPER
            execution_profile_id = ""
            profile = None
            if args.execution_profile:
                config = load_live_profiles(args.live_profiles)
                profile = get_live_profile(config, args.execution_profile)
                if not profile.enabled:
                    raise ValueError(
                        f"execution profile {profile.execution_profile_id} is disabled"
                    )
                execution_mode = ExecutionMode.LIVE
                execution_profile_id = profile.execution_profile_id
                if not args.reasoning_run:
                    raise ValueError("live submit requires --reasoning-run")
            outcome = submit_decision(
                conn,
                record_data,
                on_date,
                trigger_ids,
                execution_mode=execution_mode,
                execution_profile_id=execution_profile_id,
                reasoning_run_id=args.reasoning_run or "",
                submission_snapshot_id=args.portfolio_snapshot or "",
                execution_profile=profile,
            )
            print(outcome.model_dump_json())
    finally:
        conn.close()


if __name__ == "__main__":
    main()
