import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.policy.decision_policy import PortfolioContext
from app.prices.cache import upsert_daily_prices
from app.reason.worker import unanswered_short_calls
from app.schemas.decision_record import InvestmentDecisionRecord, ShortRemovalConditions
from app.schemas.order_intent import ExecutionMode
from app.schemas.runtime import AuthoredOutput
from app.state.pipeline import DecisionStatus, process_decision
from app.storage.database import connect
from app.storage.short_watchlist import (
    ShortCall,
    ShortDeclaration,
    short_call_report,
    short_removal_status,
    short_watchlist_history,
)
from tests.fixtures.decision_records import valid_decision_record_data
from tests.prices.test_cache import price_bar
from tests.reason.test_runtime import paper_run

RECEIVED = datetime(2026, 9, 30, tzinfo=UTC)
CONDITIONS = ShortRemovalConditions(cover_below=96.0, stop_above=144.0, review_by=date(2026, 10, 1))


def short_call(
    decision_id: str, decision: str, day: int, price: float, **overrides: Any
) -> dict[str, Any]:
    data = valid_decision_record_data()
    data.update(
        decision_id=decision_id,
        decision=decision,
        created_at=datetime(2026, 9, day, 15, tzinfo=UTC),
        counter_thesis="Bull case: backlog could re-accelerate.",
        what_is_priced_in="Consensus still prices a second-half recovery.",
        proposed_target_weight=0.0,
        final_target_weight=0.0,
        reference_price=price,
        reference_price_at=datetime(2026, 9, day, 14, 55, tzinfo=UTC),
    )
    if decision == "SHORT_WATCHLIST":
        data["short_removal_conditions"] = {
            "cover_below": round(price * 0.8, 2),
            "stop_above": round(price * 1.2, 2),
            "review_by": "2026-10-01",
        }
    data.update(overrides)
    return data


def paper_context(conn: sqlite3.Connection) -> PortfolioContext:
    return PortfolioContext(
        holdings_count=0,
        buy_add_trades_today=0,
        sell_trim_trades_today=0,
        short_watchlist_tickers=[
            call.ticker
            for call in short_watchlist_history(conn, "PAPER")
            if call.removed_at is None
        ],
    )


def open_call(conditions: ShortRemovalConditions | None = CONDITIONS) -> ShortCall:
    return ShortCall(
        ticker="NVDA",
        declarations=[
            ShortDeclaration(
                decision_id="s1",
                declared_at=datetime(2026, 9, 1, 15, tzinfo=UTC),
                reference_price=120.0,
                thesis_invalidation_criteria=["Backlog re-accelerates."],
                removal_conditions=conditions,
            )
        ],
    )


CLOSED_ON = date(2026, 9, 19)


def test_removal_status_names_each_condition_the_price_has_already_met() -> None:
    before = date(2026, 9, 20)

    assert short_removal_status(open_call(), 110.0, before, close_date=CLOSED_ON) == []
    assert short_removal_status(open_call(), 96.0, before, close_date=CLOSED_ON) == [
        "cover_below_hit"
    ]
    assert short_removal_status(open_call(), 95.0, before, close_date=CLOSED_ON) == [
        "cover_below_hit"
    ]
    assert short_removal_status(open_call(), 144.0, before, close_date=CLOSED_ON) == [
        "stop_above_hit"
    ]
    assert short_removal_status(open_call(), None, before, close_date=CLOSED_ON) == []
    assert short_removal_status(open_call(), 110.0, date(2026, 10, 1), close_date=CLOSED_ON) == [
        "review_by_reached"
    ]
    assert short_removal_status(open_call(), 95.0, date(2026, 10, 2), close_date=CLOSED_ON) == [
        "cover_below_hit",
        "review_by_reached",
    ]


def test_a_removed_or_unconditioned_call_is_never_due() -> None:
    removed = open_call()
    removed.removed_at = datetime(2026, 9, 10, tzinfo=UTC)

    assert short_removal_status(removed, 95.0, date(2026, 10, 2), close_date=CLOSED_ON) == []
    assert (
        short_removal_status(
            open_call(conditions=None), 95.0, date(2026, 10, 2), close_date=CLOSED_ON
        )
        == []
    )


def test_a_close_from_before_the_call_was_declared_never_meets_its_conditions() -> None:
    # Declared 2026-09-01 at 11:00 in New York.
    on_date = date(2026, 9, 20)

    earlier = short_removal_status(open_call(), 95.0, on_date, close_date=date(2026, 8, 31))

    assert earlier == []


def test_a_close_on_the_declarations_new_york_day_meets_its_conditions() -> None:
    call = open_call()
    # 02:00 UTC on 2026-09-02 is still the evening of 2026-09-01 in New York.
    call.declarations[-1].declared_at = datetime(2026, 9, 2, 2, tzinfo=UTC)

    that_day = short_removal_status(call, 95.0, date(2026, 9, 20), close_date=date(2026, 9, 1))

    assert that_day == ["cover_below_hit"]


def test_history_dates_each_declaration_and_removal() -> None:
    conn = connect(":memory:")
    for decision_id, decision, day, price in (
        ("s1", "SHORT_WATCHLIST", 1, 120.0),
        ("s2", "SHORT_WATCHLIST", 3, 118.0),
        ("r1", "SHORT_WATCHLIST_REMOVE", 5, 95.0),
        ("s3", "SHORT_WATCHLIST", 8, 101.0),
    ):
        outcome = process_decision(
            conn,
            short_call(decision_id, decision, day, price),
            paper_context(conn),
            received_at=RECEIVED,
        )
        assert outcome.final_status == DecisionStatus.POLICY_APPROVED

    first, second = short_watchlist_history(conn, "PAPER")

    assert first.ticker == "NVDA"
    assert [item.declared_at.day for item in first.declarations] == [1, 3]
    assert [item.reference_price for item in first.declarations] == [120.0, 118.0]
    assert (first.removed_at and first.removed_at.day, first.removal_price) == (5, 95.0)
    assert first.removal_decision_id == "r1"
    assert [item.decision_id for item in second.declarations] == ["s3"]
    assert second.removed_at is None
    conn.close()


def test_a_due_short_call_must_be_answered_before_the_review_is_accepted(tmp_path: Path) -> None:
    conn = connect(tmp_path / "source.db")
    run = paper_run(conn, tmp_path)
    process_decision(
        conn,
        short_call("s1", "SHORT_WATCHLIST", 1, 120.0),
        paper_context(conn),
        received_at=RECEIVED,
    )
    ignored = AuthoredOutput(public_summary="No action.")
    # 2026-10-02 is past the call's 2026-10-01 backstop, so the review owes it an answer.
    due_date = date(2026, 10, 2)

    unanswered = unanswered_short_calls(conn, run, due_date, ignored)
    before_due = unanswered_short_calls(conn, run, date(2026, 9, 20), ignored)
    removed = AuthoredOutput(
        decisions=[
            InvestmentDecisionRecord.model_validate(
                short_call("r1", "SHORT_WATCHLIST_REMOVE", 2, 118.0)
            )
        ],
        public_summary="Removed the call.",
    )

    assert unanswered is not None and "due for removal" in unanswered and "NVDA" in unanswered
    assert before_due is None
    assert unanswered_short_calls(conn, run, due_date, removed) is None
    conn.close()


def test_report_scores_a_removed_call_at_its_removal_and_an_open_one_at_the_last_close() -> None:
    conn = connect(":memory:")
    upsert_daily_prices(conn, [price_bar("AMD", date(2026, 9, 9), 90.0)])
    for decision_id, decision, day, price, ticker in (
        ("s1", "SHORT_WATCHLIST", 1, 120.0, "NVDA"),
        ("r1", "SHORT_WATCHLIST_REMOVE", 5, 95.0, "NVDA"),
        ("s2", "SHORT_WATCHLIST", 8, 101.0, "AMD"),
    ):
        process_decision(
            conn,
            short_call(decision_id, decision, day, price, ticker=ticker),
            paper_context(conn),
            received_at=RECEIVED,
        )

    nvda, amd = short_call_report(conn, "PAPER", None, date(2026, 9, 10))

    # A short gains as the price falls: NVDA 120 -> 95 is +20.83%, AMD 101 -> 90 is +10.89%.
    assert (nvda["status"], nvda["short_return_percent"], nvda["days_listed"]) == (
        "removed",
        20.8333,
        4,
    )
    assert (nvda["end_price"], nvda["ended_at"]) == (95.0, "2026-09-05")
    assert nvda["decision_ids"] == ["s1", "r1"]
    assert (amd["status"], amd["short_return_percent"], amd["days_listed"]) == ("open", 10.8911, 2)
    assert (amd["end_price"], amd["ended_at"], amd["due"]) == (90.0, "2026-09-09", [])
    conn.close()


def test_history_skips_rejected_removals_and_keeps_modes_apart() -> None:
    conn = connect(":memory:")

    rejected = process_decision(
        conn,
        short_call("r1", "SHORT_WATCHLIST_REMOVE", 2, 95.0),
        paper_context(conn),
        received_at=RECEIVED,
    )
    process_decision(
        conn,
        short_call("s1", "SHORT_WATCHLIST", 3, 120.0),
        received_at=RECEIVED,
        execution_mode=ExecutionMode.LIVE,
        execution_profile_id="codex",
    )

    assert rejected.policy_reasons == ["short_watchlist_entry_missing"]
    assert short_watchlist_history(conn, "PAPER") == []
    assert [call.ticker for call in short_watchlist_history(conn, "LIVE", "codex")] == ["NVDA"]
    assert short_watchlist_history(conn, "LIVE", "other") == []
    conn.close()


def test_two_live_profiles_shorting_one_ticker_keep_separate_calls() -> None:
    conn = connect(":memory:")
    for decision_id, decision, day, profile in (
        ("codex-short", "SHORT_WATCHLIST", 1, "codex"),
        ("other-short", "SHORT_WATCHLIST", 2, "other"),
        ("codex-cover", "SHORT_WATCHLIST_REMOVE", 3, "codex"),
    ):
        process_decision(
            conn,
            short_call(decision_id, decision, day, 120.0),
            received_at=RECEIVED,
            execution_mode=ExecutionMode.LIVE,
            execution_profile_id=profile,
        )

    calls = short_watchlist_history(conn, "LIVE")

    assert [
        ([item.decision_id for item in call.declarations], call.removal_decision_id)
        for call in calls
    ] == [(["codex-short"], "codex-cover"), (["other-short"], None)]
    assert [
        call.declarations[0].decision_id
        for call in short_watchlist_history(conn, "LIVE", execution_profile_ids=("other",))
    ] == ["other-short"]
    assert short_watchlist_history(conn, "LIVE", execution_profile_ids=()) == []
    conn.close()


def test_report_dates_an_evening_call_by_its_new_york_day() -> None:
    conn = connect(":memory:")
    process_decision(
        conn,
        short_call(
            "evening",
            "SHORT_WATCHLIST",
            1,
            120.0,
            created_at=datetime(2026, 9, 2, 1, 30, tzinfo=UTC),
            reference_price_at=datetime(2026, 9, 2, 1, 25, tzinfo=UTC),
        ),
        paper_context(conn),
        received_at=RECEIVED,
    )

    (report,) = short_call_report(conn, "PAPER", None, date(2026, 9, 10))

    assert (report["declared_at"], report["days_listed"]) == ("2026-09-01", 9)
    conn.close()


def test_a_renewal_the_worker_sets_aside_does_not_answer_a_due_short_call(tmp_path: Path) -> None:
    from app.reason.worker import execute_attempt

    conn = connect(tmp_path / "source.db")
    due_at = datetime(2026, 10, 2, 15, tzinfo=UTC)
    run = paper_run(conn, tmp_path, session_date=due_at.date(), prepared_at=due_at)
    process_decision(
        conn,
        short_call("s1", "SHORT_WATCHLIST", 1, 120.0),
        paper_context(conn),
        received_at=RECEIVED,
    )
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        # A renewal with fresh conditions but no price read from a quote page.
        renewal = short_call(
            namespace + "renew",
            "SHORT_WATCHLIST",
            2,
            118.0,
            created_at=due_at,
            reference_price=None,
            reference_price_at=None,
            short_removal_conditions={
                "cover_below": 90.0,
                "stop_above": 150.0,
                "review_by": "2026-10-20",
            },
        )
        return AuthoredOutput(
            decisions=[InvestmentDecisionRecord.model_validate(renewal)],
            public_summary="Renewed the short call.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "model",
        log_root=tmp_path / "logs",
        runner=author,
        clock=lambda: due_at,
    )

    assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
    # The original call is still the only declaration, and still outstanding.
    (call,) = short_watchlist_history(conn, "PAPER")
    assert [item.decision_id for item in call.declarations] == ["s1"]
    assert call.removed_at is None
    conn.close()


def test_a_renewal_policy_rejects_does_not_answer_a_due_short_call(tmp_path: Path) -> None:
    from app.reason.worker import execute_attempt
    from tests.fixtures.decision_records import public_story

    conn = connect(tmp_path / "source.db")
    due_at = datetime(2026, 10, 2, 15, tzinfo=UTC)
    run = paper_run(conn, tmp_path, session_date=due_at.date(), prepared_at=due_at)
    process_decision(
        conn,
        short_call("s1", "SHORT_WATCHLIST", 1, 120.0),
        paper_context(conn),
        received_at=RECEIVED,
    )
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        # Fresh conditions and a full story, but a review date past the 30-day horizon.
        renewal = short_call(
            namespace + "renew",
            "SHORT_WATCHLIST",
            2,
            118.0,
            created_at=due_at,
            reference_price_at=due_at,
            public_narrative=public_story(),
            short_removal_conditions={
                "cover_below": 90.0,
                "stop_above": 150.0,
                "review_by": "2026-12-20",
            },
        )
        return AuthoredOutput(
            decisions=[InvestmentDecisionRecord.model_validate(renewal)],
            public_summary="Renewed the short call.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "model",
        log_root=tmp_path / "logs",
        runner=author,
        clock=lambda: due_at,
    )

    assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
    # The original call is still the only declaration, and still outstanding.
    (call,) = short_watchlist_history(conn, "PAPER")
    assert [item.decision_id for item in call.declarations] == ["s1"]
    assert call.removed_at is None
    conn.close()


@pytest.mark.parametrize("regime", ["GREEN", "RED"])
def test_only_a_removal_policy_approves_answers_a_due_short_call(
    tmp_path: Path, regime: str
) -> None:
    from app.reason.worker import execute_attempt
    from tests.fixtures.decision_records import public_story

    conn = connect(tmp_path / "source.db")
    due_at = datetime(2026, 10, 2, 15, tzinfo=UTC)
    run = paper_run(conn, tmp_path, session_date=due_at.date(), prepared_at=due_at)
    process_decision(
        conn,
        short_call("s1", "SHORT_WATCHLIST", 1, 120.0),
        paper_context(conn),
        received_at=RECEIVED,
    )
    # The published regime the removal's stated regime is checked against.
    conn.execute(
        "INSERT INTO regime_snapshots VALUES "
        "('2026-10-01', 'GREEN', 'GREEN', 5, '{}', '2026-10-01T21:00:00+00:00')"
    )
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        # A RED regime state contradicts the published regime, so policy rejects the removal.
        removal = short_call(
            namespace + "remove",
            "SHORT_WATCHLIST_REMOVE",
            2,
            118.0,
            created_at=due_at,
            reference_price_at=due_at,
            public_narrative=public_story(),
            regime_state=regime,
        )
        return AuthoredOutput(
            decisions=[InvestmentDecisionRecord.model_validate(removal)],
            public_summary="Removed the short call.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "model",
        log_root=tmp_path / "logs",
        runner=author,
        clock=lambda: due_at,
    )

    assert (attempt.status, attempt.reason) == (
        ("completed", None) if regime == "GREEN" else ("failed", "insufficient_research")
    )
    (call,) = short_watchlist_history(conn, "PAPER")
    assert (call.removed_at is None) == (regime == "RED")
    conn.close()


def test_a_removal_approved_in_rehearsal_and_rejected_at_submission_fails_closed(
    tmp_path: Path,
) -> None:
    from app.reason.worker import execute_attempt
    from tests.fixtures.decision_records import public_story

    conn = connect(tmp_path / "source.db")
    due_at = datetime(2026, 10, 2, 15, tzinfo=UTC)
    run = paper_run(conn, tmp_path, session_date=due_at.date(), prepared_at=due_at)
    process_decision(
        conn,
        short_call("s1", "SHORT_WATCHLIST", 1, 120.0),
        paper_context(conn),
        received_at=RECEIVED,
    )
    # GREEN through the 1st; a RED observation for the 2nd becomes visible at 15:00:01.
    conn.executemany(
        "INSERT INTO regime_snapshots VALUES (?, ?, ?, 5, '{}', ?)",
        [
            ("2026-10-01", "GREEN", "GREEN", "2026-10-01T21:00:00+00:00"),
            ("2026-10-02", "RED", "RED", "2026-10-02T15:00:01+00:00"),
        ],
    )
    conn.commit()
    now = due_at

    # The clock crosses 15:00:01 right after the rehearsal is rolled back, as Astra reproduced.
    def advance_after_rehearsal(statement: str) -> None:
        nonlocal now
        if statement.upper().startswith("ROLLBACK TO"):
            now = due_at + timedelta(seconds=2)

    conn.set_trace_callback(advance_after_rehearsal)

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        removal = short_call(
            namespace + "remove",
            "SHORT_WATCHLIST_REMOVE",
            2,
            118.0,
            created_at=due_at,
            reference_price_at=due_at,
            public_narrative=public_story(),
            regime_state="GREEN",
        )
        return AuthoredOutput(
            decisions=[InvestmentDecisionRecord.model_validate(removal)],
            public_summary="Removed the short call.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "model",
        log_root=tmp_path / "logs",
        runner=author,
        clock=lambda: now,
    )
    conn.set_trace_callback(None)

    assert (attempt.status, attempt.reason) == ("blocked", "submission_blocked")
    (call,) = short_watchlist_history(conn, "PAPER")
    assert call.removed_at is None
    assert conn.execute(
        "SELECT COUNT(*) FROM decision_records WHERE decision_id != 's1'"
    ).fetchone() == (0,)
    conn.close()
