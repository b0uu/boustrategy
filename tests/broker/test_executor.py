import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.broker.collector import DEFAULT_COLLECTOR_MODEL
from app.broker.executor import (
    MAX_ATTEMPTS_PER_INTENT,
    RECOVERY_WARNING,
    ExecutionReport,
    ReconciliationReport,
    execute_pending,
    execution_prompt,
    pending_live_intents,
    reconcile_open_orders,
    unresolved_broker_orders,
    verify_report,
)
from app.broker.session import BrokerSessionFailure
from app.orders.create_order_intent import create_order_intent
from app.policy.decision_policy import PolicyResult
from app.schemas.broker_execution import BrokerExecutionRecord
from app.schemas.decision_record import InvestmentDecisionRecord
from app.schemas.live_execution import ExecutionProfile, LivePortfolioSnapshot
from app.schemas.order_intent import ExecutionMode, OrderIntent
from app.storage.database import connect
from app.storage.records import (
    save_broker_execution_record,
    save_decision_record,
    save_execution_packet,
    save_order_intent,
)
from tests.fixtures.decision_records import valid_decision_record, valid_decision_record_data
from tests.fixtures.live_execution import live_execution_packet


def _profile(enabled: bool = True) -> ExecutionProfile:
    return ExecutionProfile(
        execution_profile_id="codex",
        agent_provider="CODEX",
        account_alias="codex-agentic",
        broker_account_fingerprint="f00dfeedcafe0001",
        enabled=enabled,
        max_order_notional=20,
        max_quote_age_seconds=60,
        max_spread_bps=50,
    )


def _live_intent(db_path: Path, created_at: datetime) -> OrderIntent:
    conn = connect(db_path)
    record = valid_decision_record()
    intent = create_order_intent(
        record,
        PolicyResult(approved=True),
        execution_mode=ExecutionMode.LIVE,
        execution_profile_id="codex",
        created_at=created_at,
    )
    save_decision_record(conn, record)
    save_order_intent(conn, intent)
    conn.close()
    return intent


def _session_returning(
    payload: dict[str, Any],
    seen: dict[str, Any],
    reconciled: list[dict[str, Any]] | None = None,
) -> Any:
    def session(prompt: str, *, schema: Any, **kwargs: Any) -> Any:
        if schema is ReconciliationReport:
            seen.setdefault("reconciles", []).append((prompt, kwargs))
            return schema.model_validate({"orders": reconciled or []})
        seen["prompt"] = prompt
        seen["schema"] = schema
        seen["kwargs"] = kwargs
        return schema.model_validate(payload)

    return session


def _for(results: list[dict[str, Any]], intent: OrderIntent) -> dict[str, Any]:
    return next(item for item in results if item.get("order_intent_id") == intent.order_intent_id)


def _swap(db_path: Path, now: datetime) -> OrderIntent:
    """A sale from an earlier session, paired with a buy decided today."""
    conn = connect(db_path)
    sale = InvestmentDecisionRecord.model_validate(
        {
            **valid_decision_record_data(),
            "decision_id": "dec_sale",
            "ticker": "MU",
            "decision": "SELL",
            "proposed_target_weight": 0.0,
            "final_target_weight": 0.0,
        }
    )
    save_decision_record(conn, sale)
    save_order_intent(
        conn,
        create_order_intent(
            sale,
            PolicyResult(approved=True),
            execution_mode=ExecutionMode.LIVE,
            execution_profile_id="codex",
            created_at=now - timedelta(days=1),
        ),
    )
    conn.commit()
    conn.close()
    buy = _live_intent(db_path, now - timedelta(hours=1))
    conn = connect(db_path)
    conn.execute(
        "INSERT INTO swap_pairs (buy_decision_id, sell_decision_id, created_at) "
        "VALUES (?, 'dec_sale', ?)",
        (buy.decision_id, now.isoformat()),
    )
    conn.commit()
    conn.close()
    return buy


def _sale_status(db_path: Path, status: str | None, at: datetime) -> None:
    conn = connect(db_path)
    intent_id = conn.execute(
        "SELECT order_intent_id FROM order_intents WHERE decision_id='dec_sale'"
    ).fetchone()[0]
    record = BrokerExecutionRecord(
        broker_execution_record_id="ber_sale",
        order_intent_id=intent_id,
        execution_packet_id="ep_sale",
        execution_profile_id="codex",
        account_alias="codex-agentic",
        ticker="MU",
        side="SELL",
        order_type="LIMIT",
        requested_notional=10,
        limit_price=100,
        submitted_at=at,
        status="SUBMITTED",
        broker_order_id="rh-1",
        execution_price=0,
    )
    conn.execute(
        "INSERT OR IGNORE INTO broker_execution_records (broker_execution_record_id, "
        "order_intent_id, execution_packet_id, execution_profile_id, account_alias, "
        "submitted_at, ticker, side, status, broker_order_id, record_json) "
        "VALUES ('ber_sale', ?, 'ep_sale', 'codex', 'codex-agentic', ?, 'MU', 'SELL', "
        "'SUBMITTED', 'rh-1', ?)",
        (intent_id, at.isoformat(), record.model_dump_json()),
    )
    if status is not None:
        conn.execute(
            "INSERT INTO broker_execution_events (broker_event_id, broker_execution_record_id, "
            "order_intent_id, execution_packet_id, execution_profile_id, status, occurred_at, "
            "detail, event_json) VALUES (?, 'ber_sale', ?, 'ep_sale', 'codex', ?, ?, '', '{}')",
            (f"bev_sale_{status}", intent_id, status, at.isoformat()),
        )
    conn.commit()
    conn.close()


def test_a_swap_buy_waits_for_its_sale_to_fill(tmp_path: Path) -> None:
    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 15, 32, tzinfo=UTC)
    buy = _swap(db_path, now)
    seen: dict[str, Any] = {}
    payload = {"order_intent_id": buy.order_intent_id, "outcome": "not_placed", "notes": "x"}

    still_open = [{"broker_execution_record_id": "ber_sale", "status": "SUBMITTED"}]

    def tick() -> list[dict[str, Any]]:
        return execute_pending(
            db_path,
            _profile(),
            now=now,
            session=_session_returning(payload, seen, still_open),
            codex_home=tmp_path,
            repo_root=tmp_path,
            log_dir=tmp_path / "broker-logs",
        )

    unsold = tick()
    _sale_status(db_path, "SUBMITTED", now - timedelta(minutes=5))
    submitted = tick()
    _sale_status(db_path, "FILLED", now - timedelta(minutes=4))
    filled = tick()
    closed_at = now - timedelta(minutes=3)
    snapshot = LivePortfolioSnapshot(
        portfolio_snapshot_id=f"snap_{closed_at.isoformat()}",
        execution_profile_id="codex",
        broker_account_fingerprint="f00dfeedcafe0001",
        captured_at=closed_at,
        account_equity=100,
        buying_power=50,
        positions=[{"ticker": "NVDA", "market_value": 10}],
    )
    conn = connect(db_path)
    conn.execute(
        "INSERT INTO live_portfolio_snapshots VALUES (?, 'codex', ?, 100, ?)",
        (snapshot.portfolio_snapshot_id, closed_at.isoformat(), snapshot.model_dump_json()),
    )
    conn.commit()
    conn.close()
    closed = tick()

    assert [_for(result, buy).get("skipped") for result in (unsold, submitted, filled)] == [
        "awaiting_swap_sale",
        "awaiting_swap_sale",
        "awaiting_swap_position_close",
    ]
    assert "skipped" not in _for(closed, buy) and buy.order_intent_id in seen["prompt"]
    assert len(seen["reconciles"]) == 1


def test_a_swap_buy_is_never_sent_after_its_sale_fails(tmp_path: Path) -> None:
    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 15, 32, tzinfo=UTC)
    buy = _swap(db_path, now)
    _sale_status(db_path, "FAILED", now - timedelta(minutes=5))
    seen: dict[str, Any] = {}

    results = execute_pending(
        db_path,
        _profile(),
        now=now,
        session=_session_returning({"order_intent_id": buy.order_intent_id}, seen),
        codex_home=tmp_path,
        repo_root=tmp_path,
        log_dir=tmp_path / "broker-logs",
    )

    assert results == [{"order_intent_id": buy.order_intent_id, "skipped": "swap_sell_failed"}]
    assert seen == {}


def test_a_swap_buy_whose_sale_never_got_an_order_waits_rather_than_going_unfunded(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 15, 32, tzinfo=UTC)
    buy = _live_intent(db_path, now - timedelta(hours=1))
    conn = connect(db_path)
    conn.execute(
        "INSERT INTO swap_pairs (buy_decision_id, sell_decision_id, created_at) "
        "VALUES (?, 'dec_rejected_sale', ?)",
        (buy.decision_id, now.isoformat()),
    )
    conn.commit()
    conn.close()
    seen: dict[str, Any] = {}

    results = execute_pending(
        db_path,
        _profile(),
        now=now,
        session=_session_returning({"order_intent_id": buy.order_intent_id}, seen),
        codex_home=tmp_path,
        repo_root=tmp_path,
        log_dir=tmp_path / "broker-logs",
    )

    assert results == [{"order_intent_id": buy.order_intent_id, "skipped": "awaiting_swap_sale"}]
    assert seen == {}


def test_sales_go_first_and_only_buys_are_paced(tmp_path: Path) -> None:
    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 15, 32, tzinfo=UTC)
    conn = connect(db_path)
    for index, action in enumerate(["BUY", "BUY", "BUY", "SELL", "SELL", "SELL"]):
        record = InvestmentDecisionRecord.model_validate(
            {
                **valid_decision_record_data(),
                "decision_id": f"dec_{index}",
                "decision": action,
                **(
                    {"proposed_target_weight": 0.0, "final_target_weight": 0.0}
                    if action == "SELL"
                    else {}
                ),
            }
        )
        save_decision_record(conn, record)
        save_order_intent(
            conn,
            create_order_intent(
                record,
                PolicyResult(approved=True),
                execution_mode=ExecutionMode.LIVE,
                execution_profile_id="codex",
                created_at=now - timedelta(minutes=30 - index),
            ),
        )
    conn.commit()
    conn.close()
    sides: list[str] = []

    def session(prompt: str, *, schema: Any, **kwargs: Any) -> Any:
        sides.append("SELL" if "(SELL" in prompt else "BUY")
        return schema.model_validate(
            {
                "order_intent_id": prompt.split("order intent: ")[1].split(" ")[0],
                "outcome": "not_placed",
            }
        )

    execute_pending(
        db_path,
        _profile(),
        now=now,
        session=session,
        codex_home=tmp_path,
        repo_root=tmp_path,
        log_dir=tmp_path / "broker-logs",
    )

    assert sides == ["SELL", "SELL", "SELL", "BUY", "BUY"]


def test_pending_intents_skip_executed_and_out_of_session_ones(tmp_path: Path) -> None:
    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 15, 32, tzinfo=UTC)
    intent = _live_intent(db_path, now - timedelta(hours=1))
    conn = connect(db_path)

    from app.broker.lifecycle import append_execution_event
    from app.schemas.broker_execution import BrokerExecutionEvent

    fresh = pending_live_intents(conn, _profile(), now=now)
    save_execution_packet(conn, live_execution_packet(intent))
    append_execution_event(
        conn,
        BrokerExecutionEvent(
            broker_event_id="ber_1_reviewed",
            broker_execution_record_id="ber_1",
            order_intent_id=intent.order_intent_id,
            execution_packet_id=f"ep_codex_{intent.order_intent_id}",
            execution_profile_id="codex",
            status="REVIEWED",
            occurred_at=datetime(2026, 8, 26, 14, 0, 10, tzinfo=UTC),
        ),
    )
    save_broker_execution_record(
        conn,
        BrokerExecutionRecord(
            broker_execution_record_id="ber_1",
            order_intent_id=intent.order_intent_id,
            execution_packet_id=f"ep_codex_{intent.order_intent_id}",
            execution_profile_id="codex",
            account_alias="codex-agentic",
            ticker=intent.ticker,
            side=intent.side,
            order_type=intent.order_type,
            requested_notional=12.0,
            limit_price=200.0,
            submitted_at=datetime(2026, 8, 26, 14, 0, 30, tzinfo=UTC),
            status="SUBMITTED",
            broker_order_id="rh-1",
            execution_price=0.0,
        ),
    )
    after_record = pending_live_intents(conn, _profile(), now=now)
    too_old = pending_live_intents(conn, _profile(), now=now + timedelta(days=3))

    assert [item.order_intent_id for item in fresh] == [intent.order_intent_id]
    assert after_record == [] and too_old == []
    conn.close()


def test_execute_pending_runs_one_session_per_intent_and_verifies_ledger(tmp_path: Path) -> None:
    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 15, 32, tzinfo=UTC)
    intent = _live_intent(db_path, now - timedelta(hours=1))
    seen: dict[str, Any] = {}
    payload = {
        "order_intent_id": intent.order_intent_id,
        "outcome": "submitted",
        "execution_packet_id": "ep_missing",
        "broker_execution_record_id": "ber_missing",
        "broker_order_id": "rh-9",
        "notes": "placed but never recorded",
    }

    results = execute_pending(
        db_path,
        _profile(),
        now=now,
        session=_session_returning(payload, seen),
        codex_home=tmp_path,
        repo_root=tmp_path,
        log_dir=tmp_path / "broker-logs",
    )

    assert len(results) == 1
    assert results[0]["problems"] == ["unrecorded_submission", "reported_packet_missing"]
    assert seen["kwargs"]["sandbox"] == "workspace-write"
    assert seen["schema"] is ExecutionReport
    assert intent.order_intent_id in seen["prompt"]
    assert "docs/execution/EXECUTOR.md" in seen["prompt"]
    assert "ref_id" in seen["prompt"] and "Never run git" in seen["prompt"]
    ledger = (tmp_path / "broker-logs" / "executions.jsonl").read_text(encoding="utf-8")
    assert json.loads(ledger.splitlines()[0])["report"]["broker_order_id"] == "rh-9"
    conn = connect(db_path)
    assert conn.execute("SELECT order_intent_id, model FROM execution_sessions").fetchall() == [
        (intent.order_intent_id, "gpt-5.6-sol")
    ]
    conn.close()


def test_execute_pending_reports_session_failure_and_clean_non_placement(tmp_path: Path) -> None:
    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 15, 32, tzinfo=UTC)
    intent = _live_intent(db_path, now - timedelta(hours=1))

    def failing(prompt: str, **kwargs: Any) -> Any:
        raise BrokerSessionFailure("session_timeout")

    failed = execute_pending(
        db_path, _profile(), now=now, session=failing, codex_home=tmp_path, log_dir=tmp_path / "a"
    )
    clean = execute_pending(
        db_path,
        _profile(),
        now=now + timedelta(minutes=20),
        session=_session_returning(
            {
                "order_intent_id": intent.order_intent_id,
                "outcome": "blocked",
                "reason_code": "outside_regular_market_hours",
                "notes": "closed",
            },
            {},
        ),
        codex_home=tmp_path,
        log_dir=tmp_path / "b",
    )

    assert failed[0]["problems"] == ["session_failed"]
    assert failed[0]["session_failure"] == "session_timeout"
    assert clean[0]["problems"] == []
    assert clean[0]["report"]["reason_code"] == "outside_regular_market_hours"


def test_a_block_must_carry_a_known_label(tmp_path: Path) -> None:
    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 15, 32, tzinfo=UTC)
    intent = _live_intent(db_path, now - timedelta(hours=1))
    unlabeled = {"order_intent_id": intent.order_intent_id, "outcome": "blocked", "notes": "?"}

    results = execute_pending(
        db_path,
        _profile(),
        now=now,
        session=_session_returning(unlabeled, {}),
        codex_home=tmp_path,
        log_dir=tmp_path / "logs",
    )

    assert results[0]["problems"] == ["unlabeled_block"]
    labeled = ExecutionReport.model_validate(
        {**unlabeled, "reason_code": "price_above_allowed_range"}
    )
    assert labeled.reason_code == "price_above_allowed_range"
    try:
        ExecutionReport.model_validate({**unlabeled, "reason_code": "felt risky"})
    except ValueError:
        pass
    else:
        raise AssertionError("an unknown block label was accepted")


def test_a_fill_triggers_a_snapshot_and_a_snapshot_failure_is_reported(tmp_path: Path) -> None:
    now = datetime(2026, 9, 10, 15, 32, tzinfo=UTC)
    taken: list[str] = []

    class Snapshot:
        portfolio_snapshot_id = "snap_after_fill"

    def snapshot() -> object:
        taken.append("taken")
        return Snapshot()

    def failing_snapshot() -> object:
        raise BrokerSessionFailure("session_timeout")

    def run(folder: str, outcome: str, after_fill: Any) -> list[dict[str, Any]]:
        db_path = tmp_path / folder / "boustrategy.db"
        db_path.parent.mkdir()
        intent = _live_intent(db_path, now - timedelta(hours=1))
        report = {"order_intent_id": intent.order_intent_id, "outcome": outcome}
        if outcome == "blocked":
            report["reason_code"] = "price_above_allowed_range"
        return execute_pending(
            db_path,
            _profile(),
            now=now,
            session=_session_returning(report, {}),
            codex_home=tmp_path,
            log_dir=db_path.parent / "logs",
            snapshot=after_fill,
        )

    # Holdings are published from snapshots, so a fill takes one straight away.
    assert run("filled", "filled", snapshot)[-1] == {"post_fill_snapshot": "snap_after_fill"}
    assert taken == ["taken"]
    # No fill, no snapshot.
    assert "post_fill_snapshot" not in run("blocked", "blocked", snapshot)[-1]
    assert taken == ["taken"]
    # A snapshot that fails is reported by name and doesn't abort the run.
    assert run("unlucky", "filled", failing_snapshot)[-1] == {
        "post_fill_snapshot": "failed",
        "reason": "BrokerSessionFailure",
    }


def test_verify_report_flags_intent_mismatch_and_unexpected_record(tmp_path: Path) -> None:
    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 15, 32, tzinfo=UTC)
    intent = _live_intent(db_path, now)
    conn = connect(db_path)

    mismatch = verify_report(
        conn, intent, ExecutionReport(order_intent_id="other", outcome="not_placed")
    )

    assert mismatch == ["report_intent_mismatch"]
    assert "maximum order notional $20.00" in execution_prompt(intent, _profile())
    conn.close()


def test_an_intent_executes_only_in_the_session_it_was_decided(tmp_path: Path) -> None:
    db_path = tmp_path / "boustrategy.db"
    # Wednesday 18:15 ET, after the close: not executable Thursday, the price has moved on.
    overnight = _live_intent(db_path, datetime(2026, 9, 9, 22, 15, tzinfo=UTC))
    # Thursday 10:05 ET, in session: executable for the rest of Thursday's session only.
    in_session = _live_intent(tmp_path / "second.db", datetime(2026, 9, 10, 14, 5, tzinfo=UTC))
    thursday = datetime(2026, 9, 10, 14, 40, tzinfo=UTC)
    conn, second = connect(db_path), connect(tmp_path / "second.db")

    assert pending_live_intents(conn, _profile(), now=thursday) == []
    assert overnight.order_intent_id
    assert [
        item.order_intent_id for item in pending_live_intents(second, _profile(), now=thursday)
    ] == [in_session.order_intent_id]
    friday = datetime(2026, 9, 11, 13, 40, tzinfo=UTC)
    saturday = datetime(2026, 9, 12, 15, 0, tzinfo=UTC)
    assert pending_live_intents(second, _profile(), now=friday) == []
    assert pending_live_intents(second, _profile(), now=saturday) == []
    conn.close()
    second.close()


def test_execution_attempts_back_off_and_stop_at_the_cap(tmp_path: Path) -> None:
    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 14, 0, tzinfo=UTC)
    intent = _live_intent(db_path, now - timedelta(minutes=30))
    blocked = {"order_intent_id": intent.order_intent_id, "outcome": "blocked", "notes": "band"}
    sessions = 0

    def counting(prompt: str, *, schema: Any, **kwargs: Any) -> Any:
        nonlocal sessions
        sessions += 1
        return schema.model_validate(blocked)

    outcomes = []
    for minute in range(0, 240, 20):
        outcomes.append(
            execute_pending(
                db_path,
                _profile(),
                now=now + timedelta(minutes=minute),
                session=counting,
                codex_home=tmp_path,
                log_dir=tmp_path / "logs",
            )[0]
        )

    assert sessions == MAX_ATTEMPTS_PER_INTENT
    assert outcomes[-1]["skipped"] == "attempt_cap_reached"
    immediate_retry = execute_pending(
        db_path,
        _profile(),
        now=now + timedelta(minutes=5),
        session=counting,
        codex_home=tmp_path,
        log_dir=tmp_path / "logs",
    )
    assert immediate_retry[0]["skipped"] in {"retry_backoff", "attempt_cap_reached"}
    assert sessions == MAX_ATTEMPTS_PER_INTENT


def test_an_expired_packet_is_retried_at_once_but_only_once(tmp_path: Path) -> None:
    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 14, 0, tzinfo=UTC)
    intent = _live_intent(db_path, now - timedelta(minutes=30))
    expired = {
        "order_intent_id": intent.order_intent_id,
        "outcome": "blocked",
        "reason_code": "packet_expired",
    }
    priced_out = {**expired, "reason_code": "price_above_allowed_range"}
    reports = [expired, expired, priced_out]
    sessions = 0

    def scripted(prompt: str, *, schema: Any, **kwargs: Any) -> Any:
        nonlocal sessions
        sessions += 1
        return schema.model_validate(reports.pop(0))

    first_tick = execute_pending(
        db_path,
        _profile(),
        now=now,
        session=scripted,
        codex_home=tmp_path,
        log_dir=tmp_path / "logs",
    )
    later_tick = execute_pending(
        db_path,
        _profile(),
        now=now + timedelta(minutes=15),
        session=scripted,
        codex_home=tmp_path,
        log_dir=tmp_path / "logs",
    )

    assert [item["report"]["reason_code"] for item in first_tick] == [
        "packet_expired",
        "packet_expired",
    ]
    assert [item["report"]["reason_code"] for item in later_tick] == ["price_above_allowed_range"]
    assert sessions == MAX_ATTEMPTS_PER_INTENT


def test_a_retry_is_told_to_check_broker_history_before_placing_again(tmp_path: Path) -> None:
    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 14, 0, tzinfo=UTC)
    intent = _live_intent(db_path, now - timedelta(minutes=30))
    prompts: list[str] = []

    def recording(prompt: str, *, schema: Any, **kwargs: Any) -> Any:
        prompts.append(prompt)
        return schema.model_validate(
            {"order_intent_id": intent.order_intent_id, "outcome": "blocked", "notes": ""}
        )

    for minute in (0, 20):
        execute_pending(
            db_path,
            _profile(),
            now=now + timedelta(minutes=minute),
            session=recording,
            codex_home=tmp_path,
            log_dir=tmp_path / "logs",
        )

    assert not prompts[0].startswith(RECOVERY_WARNING)
    assert prompts[1].startswith(RECOVERY_WARNING)
    assert "get_equity_orders" in prompts[1] and "Placing again would duplicate" in prompts[1]


def test_a_session_that_died_before_its_ledger_line_makes_the_next_one_check_history(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 15, 32, tzinfo=UTC)
    intent = _live_intent(db_path, now - timedelta(hours=1))
    conn = connect(db_path)
    conn.execute(
        "INSERT INTO execution_sessions VALUES (?, ?, 'gpt-5.6-sol')",
        (intent.order_intent_id, (now - timedelta(minutes=20)).isoformat()),
    )
    conn.commit()
    conn.close()
    seen: dict[str, Any] = {}

    execute_pending(
        db_path,
        _profile(),
        now=now,
        session=_session_returning(
            {"order_intent_id": intent.order_intent_id, "outcome": "not_placed"}, seen
        ),
        codex_home=tmp_path,
        log_dir=tmp_path / "logs",
    )

    assert seen["prompt"].startswith(RECOVERY_WARNING)


def test_an_order_recorded_before_its_submission_event_is_reconciled_across_sessions(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 15, 32, tzinfo=UTC)
    _swap(db_path, now)
    _sale_status(db_path, "REVIEWED", now - timedelta(days=1, minutes=1))
    seen: dict[str, Any] = {}

    results = execute_pending(
        db_path,
        _profile(),
        now=now,
        session=_session_returning(
            {},
            seen,
            [
                {
                    "broker_execution_record_id": "ber_sale",
                    "status": "FILLED",
                    "occurred_at": (now - timedelta(days=1)).isoformat(),
                }
            ],
        ),
        codex_home=tmp_path,
        log_dir=tmp_path / "logs",
    )

    conn = connect(db_path)
    statuses = [
        row[0]
        for row in conn.execute(
            "SELECT status FROM broker_execution_events WHERE broker_execution_record_id="
            "'ber_sale' ORDER BY julianday(occurred_at), rowid"
        )
    ]
    conn.close()
    assert statuses == ["REVIEWED", "SUBMITTED", "FILLED"]
    assert results[0] == {"reconcile": "ber_sale", "ticker": "MU", "status": "FILLED"}
    prompt, kwargs = seen["reconciles"][0]
    assert "rh-1" in prompt and "never place, review, cancel" in prompt
    assert (kwargs["sandbox"], kwargs["approved_tools"]) == ("read-only", ())


def test_a_second_executor_skips_while_the_first_holds_the_lock(tmp_path: Path) -> None:
    from app.broker.valuation import exclusive

    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 15, 32, tzinfo=UTC)
    _live_intent(db_path, now - timedelta(hours=1))
    seen: dict[str, Any] = {}

    with exclusive(tmp_path / "boustrategy.db.executor-codex.lock") as held:
        results = execute_pending(
            db_path,
            _profile(),
            now=now,
            session=_session_returning({}, seen),
            codex_home=tmp_path,
            log_dir=tmp_path / "another-log-folder",
        )

    assert held is True
    assert results == [{"skipped": "executor_already_running"}]
    assert seen == {}


def test_buys_held_back_by_backoff_do_not_use_up_the_per_tick_cap(tmp_path: Path) -> None:
    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 15, 32, tzinfo=UTC)
    conn = connect(db_path)
    intents = []
    for index in range(3):
        record = InvestmentDecisionRecord.model_validate(
            {**valid_decision_record_data(), "decision_id": f"dec_{index}"}
        )
        intent = create_order_intent(
            record,
            PolicyResult(approved=True),
            execution_mode=ExecutionMode.LIVE,
            execution_profile_id="codex",
            created_at=now - timedelta(minutes=30 - index),
        )
        save_decision_record(conn, record)
        save_order_intent(conn, intent)
        intents.append(intent)
    for stalled in intents[:2]:
        conn.execute(
            "INSERT INTO execution_sessions VALUES (?, ?, 'gpt-5.6-sol')",
            (stalled.order_intent_id, (now - timedelta(minutes=5)).isoformat()),
        )
    conn.commit()
    conn.close()
    launched: list[str] = []

    def session(prompt: str, *, schema: Any, **kwargs: Any) -> Any:
        intent_id = prompt.split("order intent: ")[1].split(" ")[0]
        launched.append(intent_id)
        return schema.model_validate({"order_intent_id": intent_id, "outcome": "not_placed"})

    results = execute_pending(
        db_path,
        _profile(),
        now=now,
        session=session,
        codex_home=tmp_path,
        log_dir=tmp_path / "logs",
        max_intents=2,
    )

    assert [_for(results, item).get("skipped") for item in intents[:2]] == ["retry_backoff"] * 2
    assert launched == [intents[2].order_intent_id]


def test_a_partly_filled_sale_keeps_its_swap_buy_waiting(tmp_path: Path) -> None:
    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 15, 32, tzinfo=UTC)
    buy = _swap(db_path, now)
    _sale_status(db_path, "SUBMITTED", now - timedelta(minutes=6))
    _sale_status(db_path, "PARTIALLY_FILLED", now - timedelta(minutes=5))
    seen: dict[str, Any] = {}

    results = execute_pending(
        db_path,
        _profile(),
        now=now,
        session=_session_returning(
            {}, seen, [{"broker_execution_record_id": "ber_sale", "status": "PARTIALLY_FILLED"}]
        ),
        codex_home=tmp_path,
        log_dir=tmp_path / "logs",
    )

    assert _for(results, buy)["skipped"] == "awaiting_swap_sale"
    assert "prompt" not in seen


def _intent(
    db_path: Path, decision_id: str, ticker: str, decision: str, created_at: datetime
) -> OrderIntent:
    weights = {"proposed_target_weight": 0.0, "final_target_weight": 0.0}
    record = InvestmentDecisionRecord.model_validate(
        {
            **valid_decision_record_data(),
            "decision_id": decision_id,
            "ticker": ticker,
            "decision": decision,
            **(weights if decision == "SELL" else {}),
        }
    )
    intent = create_order_intent(
        record,
        PolicyResult(approved=True),
        execution_mode=ExecutionMode.LIVE,
        execution_profile_id="codex",
        created_at=created_at,
    )
    conn = connect(db_path)
    save_decision_record(conn, record)
    save_order_intent(conn, intent)
    conn.commit()
    conn.close()
    return intent


def _recorded(db_path: Path, intent: OrderIntent, record_id: str, at: datetime) -> None:
    """An order the broker accepted at ``at`` and the ledger still shows SUBMITTED."""
    record = BrokerExecutionRecord(
        broker_execution_record_id=record_id,
        order_intent_id=intent.order_intent_id,
        execution_packet_id=f"ep_{record_id}",
        execution_profile_id="codex",
        account_alias="codex-agentic",
        ticker=intent.ticker,
        side=intent.side.value,
        order_type="LIMIT",
        requested_notional=10,
        limit_price=100,
        submitted_at=at,
        status="SUBMITTED",
        broker_order_id=f"rh-{record_id}",
        execution_price=0,
    )
    conn = connect(db_path)
    conn.execute(
        "INSERT INTO broker_execution_records (broker_execution_record_id, order_intent_id, "
        "execution_packet_id, execution_profile_id, account_alias, submitted_at, ticker, side, "
        "status, broker_order_id, record_json) VALUES (?, ?, ?, 'codex', 'codex-agentic', ?, ?, "
        "?, 'SUBMITTED', ?, ?)",
        (
            record_id,
            intent.order_intent_id,
            f"ep_{record_id}",
            at.isoformat(),
            intent.ticker,
            intent.side.value,
            f"rh-{record_id}",
            record.model_dump_json(),
        ),
    )
    conn.execute(
        "INSERT INTO broker_execution_events (broker_event_id, broker_execution_record_id, "
        "order_intent_id, execution_packet_id, execution_profile_id, status, occurred_at, "
        "detail, event_json) VALUES (?, ?, ?, ?, 'codex', 'SUBMITTED', ?, '', '{}')",
        (f"bev_{record_id}", record_id, intent.order_intent_id, f"ep_{record_id}", at.isoformat()),
    )
    conn.commit()
    conn.close()


def _statuses(db_path: Path, record_id: str) -> list[str]:
    conn = connect(db_path)
    rows = conn.execute(
        "SELECT status FROM broker_execution_events WHERE broker_execution_record_id = ? "
        "ORDER BY julianday(occurred_at), rowid",
        (record_id,),
    ).fetchall()
    conn.close()
    return [row[0] for row in rows]


def test_the_sweep_cancels_only_buys_older_than_the_last_quarter_hour(tmp_path: Path) -> None:
    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 19, 50, tzinfo=UTC)
    old = _intent(db_path, "dec_old", "NVDA", "BUY", now - timedelta(hours=2))
    fresh = _intent(db_path, "dec_fresh", "AMD", "BUY", now - timedelta(hours=1))
    protective = _intent(db_path, "dec_protect", "MU", "SELL", now - timedelta(hours=1))
    _intent(db_path, "dec_pending", "AVGO", "BUY", now - timedelta(minutes=10))
    _recorded(db_path, old, "ber_old", now - timedelta(minutes=30))
    _recorded(db_path, fresh, "ber_fresh", now - timedelta(minutes=5))
    _recorded(db_path, protective, "ber_protect", now - timedelta(minutes=30))
    calls: list[tuple[str, Any, dict[str, Any]]] = []

    def session(prompt: str, *, schema: Any, **kwargs: Any) -> Any:
        calls.append((prompt, schema, kwargs))
        return schema.model_validate(
            {"orders": [{"broker_execution_record_id": "ber_old", "status": "CANCELED"}]}
        )

    results = execute_pending(
        db_path,
        _profile(),
        now=now,
        session=session,
        codex_home=tmp_path,
        log_dir=tmp_path / "logs",
        cancel_stale=True,
    )

    assert results == [{"cancel": "ber_old", "ticker": "NVDA", "status": "CANCELED"}]
    assert [schema for _, schema, _ in calls] == [ReconciliationReport]
    prompt, _, kwargs = calls[0]
    assert "rh-ber_old" in prompt and "ber_fresh" not in prompt and "ber_protect" not in prompt
    assert kwargs["approved_tools"] == ("cancel_equity_order",)
    assert _statuses(db_path, "ber_old") == ["SUBMITTED", "CANCELED"]
    assert _statuses(db_path, "ber_protect") == ["SUBMITTED"]


def test_the_sweep_runs_only_in_the_last_quarter_hour_of_a_session(tmp_path: Path) -> None:
    db_path = tmp_path / "boustrategy.db"
    called: list[str] = []

    def session(prompt: str, *, schema: Any, **kwargs: Any) -> Any:
        called.append(prompt)
        raise AssertionError("no session should start")

    def sweep(now: datetime) -> list[dict[str, Any]]:
        return execute_pending(
            db_path,
            _profile(),
            now=now,
            session=session,
            codex_home=tmp_path,
            log_dir=tmp_path / "logs",
            cancel_stale=True,
        )

    outside = [{"skipped": "outside_cancel_window"}]
    regular_close_minus_30 = sweep(datetime(2026, 9, 10, 19, 30, tzinfo=UTC))
    half_day_12_50 = sweep(datetime(2026, 11, 27, 17, 50, tzinfo=UTC))
    half_day_15_50 = sweep(datetime(2026, 11, 27, 20, 50, tzinfo=UTC))
    saturday = sweep(datetime(2026, 9, 12, 19, 50, tzinfo=UTC))

    assert regular_close_minus_30 == outside
    assert half_day_12_50 == []
    assert half_day_15_50 == outside
    assert saturday == outside
    assert called == []


@pytest.mark.parametrize(
    "reported",
    [
        [
            {"broker_execution_record_id": "ber_sale", "status": "PARTIALLY_FILLED"},
            {"broker_execution_record_id": "ber_sale", "status": "FILLED"},
        ],
        [
            {"broker_execution_record_id": "ber_sale", "status": "FILLED"},
            {"broker_execution_record_id": "ber_unasked", "status": "FILLED"},
        ],
        [],
    ],
)
def test_an_ambiguous_report_applies_nothing_and_holds_the_swap_buy(
    tmp_path: Path, reported: list[dict[str, Any]]
) -> None:
    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 15, 32, tzinfo=UTC)
    buy = _swap(db_path, now)
    _sale_status(db_path, "SUBMITTED", now - timedelta(days=1))
    seen: dict[str, Any] = {}

    results = execute_pending(
        db_path,
        _profile(),
        now=now,
        session=_session_returning({}, seen, reported),
        codex_home=tmp_path,
        log_dir=tmp_path / "logs",
    )

    assert _statuses(db_path, "ber_sale") == ["SUBMITTED"]
    assert results[0] == {
        "reconcile": "ber_sale",
        "ticker": "MU",
        "problems": ["reconciliation_report_ambiguous"],
    }
    assert _for(results, buy)["skipped"] == "awaiting_order_reconciliation"
    assert "prompt" not in seen


def test_a_failed_reconcile_holds_buys_and_orders_on_the_unknown_ticker(tmp_path: Path) -> None:
    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 15, 32, tzinfo=UTC)
    buy = _swap(db_path, now)
    _sale_status(db_path, "SUBMITTED", now - timedelta(days=1))
    same_ticker = _intent(db_path, "dec_mu_again", "MU", "SELL", now - timedelta(minutes=30))
    other_ticker = _intent(db_path, "dec_amd", "AMD", "SELL", now - timedelta(minutes=30))
    launched: list[str] = []

    def session(prompt: str, *, schema: Any, **kwargs: Any) -> Any:
        if schema is ReconciliationReport:
            raise BrokerSessionFailure("broker unreachable")
        intent_id = prompt.split("order intent: ")[1].split(" ")[0]
        launched.append(intent_id)
        return schema.model_validate({"order_intent_id": intent_id, "outcome": "not_placed"})

    results = execute_pending(
        db_path,
        _profile(),
        now=now,
        session=session,
        codex_home=tmp_path,
        log_dir=tmp_path / "logs",
    )

    assert results[0]["problems"] == ["reconcile_failed"]
    assert [_for(results, item).get("skipped") for item in (buy, same_ticker)] == [
        "awaiting_order_reconciliation"
    ] * 2
    assert launched == [other_ticker.order_intent_id]


R, S, PF, F, C, X = "REVIEWED", "SUBMITTED", "PARTIALLY_FILLED", "FILLED", "CANCELED", "FAILED"


@pytest.mark.parametrize(
    ("initial", "reported", "expected", "problem"),
    [
        *[(None, status, [], "missing_event_history") for status in (S, PF, F, C, X)],
        (None, "NOT_FOUND", [], "reconciled_order_not_found"),
        (R, S, [R, S], None),
        (R, PF, [R, S, PF], None),
        (R, F, [R, S, F], None),
        (R, C, [R, S, C], None),
        (R, X, [R, S, X], None),
        (R, "NOT_FOUND", [R], "reconciled_order_not_found"),
        (S, S, [S], None),
        (S, PF, [S, PF], None),
        (S, F, [S, F], None),
        (S, C, [S, C], None),
        (S, X, [S, X], None),
        (S, "NOT_FOUND", [S], "reconciled_order_not_found"),
        (PF, S, [PF], "reconciled_event_rejected"),
        (PF, PF, [PF], None),
        (PF, F, [PF, F], None),
        (PF, C, [PF, C], None),
        (PF, X, [PF, X], None),
        (PF, "NOT_FOUND", [PF], "reconciled_order_not_found"),
    ],
)
def test_reconcile_extends_a_recorded_history_only_by_legal_steps(
    tmp_path: Path,
    initial: str | None,
    reported: str,
    expected: list[str],
    problem: str | None,
) -> None:
    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 15, 32, tzinfo=UTC)
    _swap(db_path, now)
    _sale_status(db_path, initial, now - timedelta(days=1))
    conn = connect(db_path)
    orders = unresolved_broker_orders(conn, _profile())
    conn.close()

    results = reconcile_open_orders(
        db_path,
        _profile(),
        orders,
        session=_session_returning(
            {}, {}, [{"broker_execution_record_id": "ber_sale", "status": reported}]
        ),
        model="gpt-5.6-sol",
        codex_home=tmp_path,
        log_dir=tmp_path / "logs",
        clock=lambda: now,
    )

    assert _statuses(db_path, "ber_sale") == expected
    assert results[0].get("problems") == ([problem] if problem else None)


def test_a_fill_found_by_reconcile_is_snapshotted_so_its_swap_buy_goes_the_same_tick(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 15, 32, tzinfo=UTC)
    buy = _swap(db_path, now)
    _sale_status(db_path, "SUBMITTED", now - timedelta(days=1))
    seen: dict[str, Any] = {}

    def snapshot() -> object:
        snapshot = LivePortfolioSnapshot(
            portfolio_snapshot_id=f"snap_{now.isoformat()}",
            execution_profile_id="codex",
            broker_account_fingerprint="f00dfeedcafe0001",
            captured_at=now,
            account_equity=100,
            buying_power=50,
            positions=[{"ticker": "NVDA", "market_value": 10}],
        )
        conn = connect(db_path)
        conn.execute(
            "INSERT INTO live_portfolio_snapshots VALUES (?, 'codex', ?, 100, ?)",
            (snapshot.portfolio_snapshot_id, now.isoformat(), snapshot.model_dump_json()),
        )
        conn.commit()
        conn.close()
        return object()

    results = execute_pending(
        db_path,
        _profile(),
        now=now,
        session=_session_returning(
            {"order_intent_id": buy.order_intent_id, "outcome": "not_placed"},
            seen,
            [{"broker_execution_record_id": "ber_sale", "status": "FILLED"}],
        ),
        codex_home=tmp_path,
        log_dir=tmp_path / "logs",
        snapshot=snapshot,
    )

    assert {"post_fill_snapshot": "recorded"} in results
    assert "skipped" not in _for(results, buy) and buy.order_intent_id in seen["prompt"]


def test_a_backlog_over_one_session_is_reconciled_in_batches(tmp_path: Path) -> None:
    orders = [
        {
            "broker_execution_record_id": f"ber_{index}",
            "order_intent_id": f"oi_{index}",
            "execution_packet_id": f"ep_{index}",
            "broker_order_id": f"rh-{index}",
            "ticker": "NVDA",
            "side": "BUY",
            "submitted_at": "2026-09-10T14:00:00+00:00",
            "status": "SUBMITTED",
        }
        for index in range(51)
    ]
    batches: list[list[str]] = []

    def session(prompt: str, *, schema: Any, **kwargs: Any) -> Any:
        listed = re.findall(r"record (ber_\d+):", prompt)
        batches.append(listed)
        return schema.model_validate(
            {"orders": [{"broker_execution_record_id": r, "status": "NOT_FOUND"} for r in listed]}
        )

    results = reconcile_open_orders(
        tmp_path / "boustrategy.db",
        _profile(),
        orders,
        session=session,
        model="gpt-5.6-sol",
        codex_home=tmp_path,
        log_dir=tmp_path / "logs",
        clock=lambda: datetime(2026, 9, 10, 15, 32, tzinfo=UTC),
    )

    assert [len(batch) for batch in batches] == [50, 1]
    assert [item["reconcile"] for item in results] == [f"ber_{index}" for index in range(51)]


def test_a_failed_reconcile_holds_a_paired_sale_unless_the_worker_marked_it_a_required_exit(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 15, 32, tzinfo=UTC)
    stuck = _intent(db_path, "dec_amd", "AMD", "BUY", now - timedelta(hours=2))
    _recorded(db_path, stuck, "ber_amd", now - timedelta(minutes=30))
    funding = _intent(db_path, "dec_fund", "MU", "SELL", now - timedelta(minutes=20))
    _intent(db_path, "dec_nvda", "NVDA", "BUY", now - timedelta(minutes=20))
    required = _intent(db_path, "dec_exit", "INTC", "SELL", now - timedelta(minutes=19))
    _intent(db_path, "dec_avgo", "AVGO", "BUY", now - timedelta(minutes=19))
    reentered = _intent(db_path, "dec_qcom", "QCOM", "SELL", now - timedelta(minutes=18))
    _intent(db_path, "dec_arm", "ARM", "BUY", now - timedelta(minutes=18))
    legacy = _intent(db_path, "dec_amat", "AMAT", "SELL", now - timedelta(minutes=17))
    _intent(db_path, "dec_lrcx", "LRCX", "BUY", now - timedelta(minutes=17))
    unknown_exposure = _intent(db_path, "dec_amd_exit", "AMD", "SELL", now - timedelta(minutes=16))
    _intent(db_path, "dec_smci", "SMCI", "BUY", now - timedelta(minutes=16))
    independent = _intent(db_path, "dec_tsla", "TSLA", "SELL", now - timedelta(minutes=15))
    malformed = _intent(db_path, "dec_mrvl", "MRVL", "SELL", now - timedelta(minutes=14))
    _intent(db_path, "dec_on", "ON", "BUY", now - timedelta(minutes=14))
    conn = connect(db_path)
    conn.executemany(
        "INSERT INTO swap_pairs (buy_decision_id, sell_decision_id, created_at, required_exit) "
        "VALUES (?, ?, ?, ?)",
        [
            ("dec_nvda", "dec_fund", now.isoformat(), 0),
            ("dec_avgo", "dec_exit", now.isoformat(), 1),
            ("dec_arm", "dec_qcom", now.isoformat(), 0),
            ("dec_smci", "dec_amd_exit", now.isoformat(), 1),
            # Only the worker's exact 1 marks a required exit; any other value is held.
            ("dec_on", "dec_mrvl", now.isoformat(), 2),
        ],
    )
    # A pair written before the flag existed carries the default.
    conn.execute(
        "INSERT INTO swap_pairs (buy_decision_id, sell_decision_id, created_at) VALUES (?, ?, ?)",
        ("dec_lrcx", "dec_amat", now.isoformat()),
    )
    # QCOM's invalidation belongs to a holding sold before the current one was bought; the
    # worker didn't mark its new pairing a required exit, so the old review doesn't count.
    conn.execute(
        "INSERT INTO thesis_reviews VALUES (?, 'live', 'f00dfeedcafe0001', ?, ?, ?)",
        (
            "rev_qcom_old",
            "ep_qcom_old",
            (now - timedelta(days=30)).isoformat(),
            json.dumps({"ticker": "QCOM", "state": "invalidated"}),
        ),
    )
    conn.commit()
    conn.close()
    launched: list[str] = []

    def session(prompt: str, *, schema: Any, **kwargs: Any) -> Any:
        if schema is ReconciliationReport:
            raise BrokerSessionFailure("broker unreachable")
        intent_id = prompt.split("order intent: ")[1].split(" ")[0]
        launched.append(intent_id)
        return schema.model_validate({"order_intent_id": intent_id, "outcome": "not_placed"})

    results = execute_pending(
        db_path,
        _profile(),
        now=now,
        session=session,
        codex_home=tmp_path,
        log_dir=tmp_path / "logs",
    )

    for held in (funding, reentered, legacy, unknown_exposure, malformed):
        assert _for(results, held)["skipped"] == "awaiting_order_reconciliation"
    assert sorted(launched) == sorted([required.order_intent_id, independent.order_intent_id])


def test_a_required_paired_exit_keeps_going_while_reconciles_keep_failing(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "boustrategy.db"
    ticks = [datetime(2026, 9, 10, 19, minute, tzinfo=UTC) for minute in (15, 30, 45)]
    stuck = _intent(db_path, "dec_amd", "AMD", "BUY", ticks[0] - timedelta(hours=2))
    _recorded(db_path, stuck, "ber_amd", ticks[0] - timedelta(minutes=30))
    required = _intent(db_path, "dec_exit", "INTC", "SELL", ticks[0] - timedelta(minutes=5))
    _intent(db_path, "dec_avgo", "AVGO", "BUY", ticks[0] - timedelta(minutes=5))
    conn = connect(db_path)
    conn.execute(
        "INSERT INTO swap_pairs (buy_decision_id, sell_decision_id, created_at, required_exit) "
        "VALUES ('dec_avgo', 'dec_exit', ?, 1)",
        (ticks[0].isoformat(),),
    )
    conn.commit()
    conn.close()
    launched: list[str] = []

    def session(prompt: str, *, schema: Any, **kwargs: Any) -> Any:
        if schema is ReconciliationReport:
            raise BrokerSessionFailure("broker unreachable")
        intent_id = prompt.split("order intent: ")[1].split(" ")[0]
        launched.append(intent_id)
        return schema.model_validate({"order_intent_id": intent_id, "outcome": "not_placed"})

    for tick in ticks:
        execute_pending(
            db_path,
            _profile(),
            now=tick,
            session=session,
            codex_home=tmp_path,
            log_dir=tmp_path / "logs",
        )

    assert launched == [required.order_intent_id] * 3


def test_the_sweep_refuses_to_start_at_the_close(tmp_path: Path) -> None:
    db_path = tmp_path / "boustrategy.db"

    def session(prompt: str, *, schema: Any, **kwargs: Any) -> Any:
        raise AssertionError("no session should start")

    results = execute_pending(
        db_path,
        _profile(),
        now=datetime(2026, 11, 27, 18, 0, tzinfo=UTC),
        session=session,
        codex_home=tmp_path,
        log_dir=tmp_path / "logs",
        cancel_stale=True,
    )

    assert results == [{"skipped": "outside_cancel_window"}]


def test_a_sweep_given_only_a_clock_starts_at_that_clock(tmp_path: Path) -> None:
    db_path = tmp_path / "boustrategy.db"
    half_day_12_50 = datetime(2026, 11, 27, 17, 50, tzinfo=UTC)

    def session(prompt: str, *, schema: Any, **kwargs: Any) -> Any:
        raise AssertionError("no session should start")

    results = execute_pending(
        db_path,
        _profile(),
        clock=lambda: half_day_12_50,
        session=session,
        codex_home=tmp_path,
        log_dir=tmp_path / "logs",
        cancel_stale=True,
    )

    assert results == []


def test_a_sweep_defers_a_batch_the_close_would_overtake(tmp_path: Path) -> None:
    db_path = tmp_path / "boustrategy.db"
    start = datetime(2026, 11, 27, 17, 50, tzinfo=UTC)
    clock = iter(
        [
            start + timedelta(minutes=6),
            start + timedelta(minutes=8),
            datetime(2026, 11, 27, 18, 0, tzinfo=UTC),
        ]
    )
    for index in range(51):
        intent = _intent(
            db_path, f"dec_{index}", "NVDA", "BUY", start - timedelta(hours=2, minutes=index)
        )
        _recorded(db_path, intent, f"ber_{index}", start - timedelta(hours=1))
    timeouts: list[int] = []

    def session(prompt: str, *, schema: Any, **kwargs: Any) -> Any:
        timeouts.append(kwargs["timeout_seconds"])
        listed = re.findall(r"record (ber_\d+):", prompt)
        return schema.model_validate(
            {"orders": [{"broker_execution_record_id": r, "status": "CANCELED"} for r in listed]}
        )

    results = execute_pending(
        db_path,
        _profile(),
        now=start,
        clock=lambda: next(clock),
        session=session,
        codex_home=tmp_path,
        log_dir=tmp_path / "logs",
        cancel_stale=True,
    )

    assert timeouts == [240]
    deferred = [item for item in results if item.get("problems") == ["cancel_window_closed"]]
    assert len(deferred) == 1 and "status" not in deferred[0]


def test_a_sweep_that_leaves_an_order_open_reports_it(tmp_path: Path) -> None:
    db_path = tmp_path / "boustrategy.db"
    now = datetime(2026, 9, 10, 19, 50, tzinfo=UTC)
    old = _intent(db_path, "dec_old", "NVDA", "BUY", now - timedelta(hours=2))
    _recorded(db_path, old, "ber_old", now - timedelta(minutes=30))

    def session(prompt: str, *, schema: Any, **kwargs: Any) -> Any:
        return schema.model_validate(
            {"orders": [{"broker_execution_record_id": "ber_old", "status": "SUBMITTED"}]}
        )

    results = execute_pending(
        db_path,
        _profile(),
        now=now,
        session=session,
        codex_home=tmp_path,
        log_dir=tmp_path / "logs",
        cancel_stale=True,
    )

    assert results == [
        {
            "cancel": "ber_old",
            "ticker": "NVDA",
            "status": "SUBMITTED",
            "problems": ["cancel_not_confirmed"],
        }
    ]


def test_a_fill_reported_by_a_later_batch_keeps_its_own_time(tmp_path: Path) -> None:
    db_path = tmp_path / "boustrategy.db"
    started = datetime(2026, 9, 10, 15, 32, tzinfo=UTC)
    for index in range(51):
        intent = _intent(
            db_path, f"dec_{index}", "NVDA", "BUY", started - timedelta(hours=2, minutes=index)
        )
        _recorded(db_path, intent, f"ber_{index}", started - timedelta(hours=1, minutes=-index))
    returned = iter(
        [
            started,
            datetime(2026, 9, 10, 15, 33, tzinfo=UTC),
            datetime(2026, 9, 10, 15, 34, tzinfo=UTC),
            datetime(2026, 9, 10, 15, 36, tzinfo=UTC),
        ]
    )

    def session(prompt: str, *, schema: Any, **kwargs: Any) -> Any:
        listed = re.findall(r"record (ber_\d+):", prompt)
        return schema.model_validate(
            {
                "orders": [
                    {
                        "broker_execution_record_id": r,
                        "status": "FILLED",
                        "occurred_at": "2026-09-10T15:35:00+00:00",
                    }
                    if r == "ber_50"
                    else {"broker_execution_record_id": r, "status": "SUBMITTED"}
                    for r in listed
                ]
            }
        )

    conn = connect(db_path)
    orders = unresolved_broker_orders(conn, _profile())
    conn.close()

    reconcile_open_orders(
        db_path,
        _profile(),
        orders,
        session=session,
        model="gpt-5.6-sol",
        codex_home=tmp_path,
        log_dir=tmp_path / "logs",
        clock=lambda: next(returned),
    )

    conn = connect(db_path)
    filled_at = conn.execute(
        "SELECT occurred_at FROM broker_execution_events "
        "WHERE broker_execution_record_id = 'ber_50' AND status = 'FILLED'"
    ).fetchone()[0]
    conn.close()
    assert datetime.fromisoformat(filled_at) == datetime(2026, 9, 10, 15, 35, tzinfo=UTC)


def test_the_executor_cli_routes_its_collector_model_and_reasoning_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.broker import executor

    collector_models: list[object] = []
    session_efforts: list[object] = []

    def fake_execute_pending(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        kwargs["snapshot"]()
        kwargs["session"]("prompt", model=kwargs["model"])
        return []

    monkeypatch.setattr(executor, "load_live_profiles", lambda path: [])
    monkeypatch.setattr(executor, "get_live_profile", lambda profiles, name: _profile())
    monkeypatch.setattr(
        executor,
        "collect_snapshot",
        lambda conn, profile, **kwargs: collector_models.append(kwargs["model"]),
    )
    monkeypatch.setattr(
        executor,
        "run_broker_session",
        lambda prompt, **kwargs: session_efforts.append(kwargs["reasoning_effort"]),
    )
    monkeypatch.setattr(executor, "execute_pending", fake_execute_pending)
    base = ["executor", "--db", str(tmp_path / "source.db"), "--codex-home", str(tmp_path)]
    monkeypatch.setattr("sys.argv", base)
    executor.main()
    monkeypatch.setattr(
        "sys.argv", [*base, "--collector-model", "collector-x", "--reasoning-effort", "medium"]
    )
    executor.main()

    assert collector_models == [DEFAULT_COLLECTOR_MODEL, "collector-x"]
    assert session_efforts == ["low", "medium"]
