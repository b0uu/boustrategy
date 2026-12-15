import hashlib
import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.reason.intake import build_intake
from app.reason.runtime_prepare import assemble_intake
from app.reason.worker import (
    execute_attempt,
    unanswered_challengers,
    uncollected_x_citations,
    undecided_held_back_buys,
    unreviewed_holdings,
)
from app.schemas.decision_record import Decision, InvestmentDecisionRecord, RegimeState
from app.schemas.reasoning_run import ReasoningRun
from app.schemas.runtime import (
    AuthoredChallenger,
    AuthoredEarningsDate,
    AuthoredOutput,
    AuthoredThesisReview,
    AuthoredXTriage,
    CandidateConsidered,
    RuntimeAttempt,
    RuntimeRun,
)
from app.storage.database import connect
from app.storage.holding_reviews import live_holding_episodes
from app.storage.records import save_reasoning_run
from app.storage.runtime import finish, save_run
from tests.fixtures.decision_records import submittable_decision_record_data
from tests.reason.test_live_submit import _profile
from tests.reason.test_research_hunt import events
from tests.storage.test_holding_reviews import ACCOUNT, review, snapshot_at, x_post

# Wednesday 2026-09-23, 13:00 ET: the midday review point has passed and the market is open.
WEDNESDAY_MIDDAY = datetime(2026, 9, 23, 17, 0, tzinfo=UTC)


def live_review(
    conn: sqlite3.Connection,
    folder: Path,
    holdings: dict[str, tuple[float, float, float]] | None = None,
    slot: str = "midday",
) -> RuntimeRun:
    snapshot = snapshot_at(conn, folder, WEDNESDAY_MIDDAY, holdings or {"NVDA": (0.1, 200, 230)})
    path = folder / "live-intake.md"
    path.write_text("Deliberate live intake", encoding="utf-8")
    checksum = hashlib.sha256(path.read_bytes()).hexdigest()
    save_reasoning_run(
        conn,
        ReasoningRun(
            reasoning_run_id="legacy-live",
            session_date=WEDNESDAY_MIDDAY.date(),
            slot=slot,
            execution_profile_id="codex",
            model_label="review-model",
            shared_bundle_path=str(path),
            shared_bundle_sha256=checksum,
            portfolio_snapshot_id=snapshot.portfolio_snapshot_id,
            started_at=WEDNESDAY_MIDDAY,
        ),
    )
    conn.execute(
        "INSERT INTO regime_snapshots VALUES "
        "('2026-09-22','GREEN','GREEN',5,'{}','2026-09-22T21:00:00+00:00')"
    )
    conn.commit()
    return RuntimeRun(
        run_id="live-runtime",
        mode="live",
        account_id=ACCOUNT,
        execution_profile_id="codex",
        session_date=WEDNESDAY_MIDDAY.date(),
        slot=slot,
        prepared_at=WEDNESDAY_MIDDAY,
        intake_path=str(path),
        intake_sha256=checksum,
        reasoning_run_id="legacy-live",
    )


def test_a_live_intake_shows_cost_basis_and_the_holdings_due_a_review(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]

    prepared = assemble_intake(conn, run, tmp_path / "out", _profile())

    text = Path(prepared.intake_path).read_text(encoding="utf-8")
    facts = json.loads(text.split("# Starting portfolio facts\n\n")[1].split("\n\n", 1)[0])
    due = json.loads(text.split("# Holdings due for thesis review\n\n")[1].split("\n\n", 1)[0])
    assert facts["positions"][0] | {"primary_theme_id": None} == {
        "ticker": "NVDA",
        "market_value": 23.0,
        "primary_theme_id": None,
        "weight_percent": 23.0,
        "quantity": "0.1",
        "average_cost": "200.0",
        "price": "230.0",
        "unrealized_return_percent": 15.0,
        "realization_price_low": None,
        "realization_price_high": None,
        "invalidation_price": None,
        "range_basis": None,
        "move_since_last_close_percent": None,
        "qqq_move_since_last_close_percent": None,
        "beta_to_qqq": None,
        "excess_move_percent": None,
        "upside_to_fully_priced_percent": None,
        "downside_to_invalidation_percent": None,
        "reward_to_risk": None,
    }
    assert [(item["episode_id"], item["reasons"]) for item in due] == [
        (episode, ["scheduled_review", "range_missing"])
    ]
    conn.close()


def complete_review(episode: str, ticker: str = "NVDA", price: float = 230) -> AuthoredThesisReview:
    return AuthoredThesisReview(
        episode_id=episode,
        ticker=ticker,
        state="intact",
        summary="Would still own it at today's price.",
        sources_opened=["https://investor.nvidia.com/"],
        realization_price_low=price * 1.3,
        realization_price_high=price * 1.5,
        invalidation_price=price * 0.7,
        range_basis="Forward earnings times the multiple the thesis justifies.",
    )


def test_a_due_holding_needs_a_summary_and_an_opened_source(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    complete = complete_review(episode)

    shortfalls = [
        unreviewed_holdings(conn, run, AuthoredOutput(thesis_reviews=reviews, public_summary="x"))
        for reviews in (
            [],
            [complete.model_copy(update={"summary": None})],
            [complete.model_copy(update={"sources_opened": []})],
            [complete.model_copy(update={"episode_id": "live:guessed"})],
            [complete],
        )
    ]

    assert shortfalls[0] and "NVDA is due a thesis review" in shortfalls[0]
    assert shortfalls[1] and "needs a summary" in shortfalls[1]
    assert shortfalls[2] and "no opened source URL" in shortfalls[2]
    assert shortfalls[3] and "isn't a current holding episode" in shortfalls[3]
    assert shortfalls[4] is None
    conn.close()


def test_an_invalidated_holding_must_be_sold_or_trimmed_while_the_market_is_open(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    invalidated = complete_review(episode).model_copy(update={"state": "invalidated"})
    sell = InvestmentDecisionRecord.model_validate(
        {**submittable_decision_record_data(), "ticker": "NVDA", "decision": "SELL"}
    )

    kept = unreviewed_holdings(
        conn, run, AuthoredOutput(thesis_reviews=[invalidated], public_summary="x")
    )
    sold = unreviewed_holdings(
        conn,
        run,
        AuthoredOutput(decisions=[sell], thesis_reviews=[invalidated], public_summary="x"),
    )
    closed = unreviewed_holdings(
        conn,
        run,
        AuthoredOutput(thesis_reviews=[invalidated], public_summary="x"),
        trading_open=False,
    )

    assert kept and "record a SELL or TRIM" in kept
    assert sold is None
    assert closed is None
    conn.close()


def test_every_listed_x_headline_needs_a_verdict_and_a_thesis_changing_one_a_review(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    # Reviewed after the midday point, so only the headline that follows can call for another.
    run = live_review(conn, tmp_path).model_copy(
        update={"prepared_at": WEDNESDAY_MIDDAY + timedelta(hours=1)}
    )
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY)
    x_post(
        conn,
        "1",
        "Blackwell racks are sold out through next year",
        "headline",
        ["NVDA"],
        WEDNESDAY_MIDDAY + timedelta(minutes=30),
    )
    verdict = AuthoredXTriage(
        post_id="1", ticker="NVDA", changes_thesis=False, note="Already in the thesis."
    )

    shortfalls = [
        unreviewed_holdings(
            conn,
            run,
            AuthoredOutput(x_triage=triage, thesis_reviews=reviews, public_summary="x"),
        )
        for triage, reviews in (
            ([], []),
            ([verdict], []),
            ([verdict.model_copy(update={"changes_thesis": True})], []),
            ([verdict.model_copy(update={"changes_thesis": True})], [complete_review(episode)]),
        )
    ]

    assert shortfalls[0] and "has no x_triage verdict" in shortfalls[0]
    assert shortfalls[1] is None
    assert shortfalls[2] and "judged thesis-changing" in shortfalls[2]
    assert shortfalls[3] is None
    conn.close()


def test_a_thesis_changing_headline_is_recorded_and_its_review_starts_the_cooldown(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path).model_copy(
        update={"prepared_at": WEDNESDAY_MIDDAY + timedelta(minutes=2)}
    )
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    x_post(
        conn,
        "1",
        "Blackwell racks are sold out through next year",
        "headline",
        ["NVDA"],
        WEDNESDAY_MIDDAY + timedelta(minutes=1),
    )
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        return AuthoredOutput(
            thesis_reviews=[complete_review(episode)],
            x_triage=[
                AuthoredXTriage(
                    post_id="1", ticker="NVDA", changes_thesis=True, note="Supply outlook moved."
                )
            ],
            public_summary="Holdings reviewed.",
        )

    execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY + timedelta(minutes=3),
        log_root=tmp_path / "logs",
    )

    stored = json.loads(conn.execute("SELECT record_json FROM thesis_reviews").fetchone()[0])
    assert stored["review_reasons"] == ["scheduled_review", "range_missing", "x_digest"]
    assert conn.execute("SELECT post_id, ticker, changes_thesis FROM x_triage").fetchall() == [
        ("1", "NVDA", 1)
    ]
    conn.close()


# NVDA and MU hold $96 of $100, leaving $4 of buying power: below the 5% minimum position.
FULLY_INVESTED: dict[str, tuple[float, float, float]] = {
    "NVDA": (0.1, 200, 230),
    "MU": (1, 73, 73),
}


def decision(namespace: str, ticker: str, action: str, weight: float) -> InvestmentDecisionRecord:
    return InvestmentDecisionRecord.model_validate(
        {
            **submittable_decision_record_data(),
            "decision_id": f"{namespace}{action.lower()}_{ticker.lower()}",
            "ticker": ticker,
            "decision": action,
            "proposed_target_weight": weight,
            "final_target_weight": weight,
        }
    )


def amd_clears_the_bar() -> CandidateConsidered:
    return CandidateConsidered(
        ticker="AMD",
        idea_source="MI400 orders",
        sources_opened=["https://ir.amd.com/"],
        outcome=Decision.BUY,
        reason="Clears the bar on its merits.",
        clears_entry_bar=True,
    )


def test_a_candidate_cash_cannot_fund_is_tested_against_a_reviewed_holding(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    mu_review = complete_review(episodes["MU"]["episode_id"], "MU", 73)
    swap = AuthoredChallenger(
        candidate="AMD",
        incumbent="MU",
        incumbent_episode_id=episodes["MU"]["episode_id"],
        why_weakest="Its memory cycle has peaked.",
        verdict="swap",
        reasoning="AMD has more upside at today's price.",
    )
    sell_mu, buy_amd = decision("", "MU", "SELL", 0.0), decision("", "AMD", "BUY", 0.12)

    def gap(**output: Any) -> str | None:
        return unanswered_challengers(
            conn,
            run,
            AuthoredOutput(
                candidates_considered=[amd_clears_the_bar()], public_summary="x", **output
            ),
        )

    unanswered = gap()
    one_leg = gap(challenger_reviews=[swap], thesis_reviews=[mu_review], decisions=[buy_amd])
    underfunded = gap(
        challenger_reviews=[swap],
        thesis_reviews=[mu_review],
        decisions=[decision("", "MU", "TRIM", 0.7), buy_amd],
    )
    unreviewed = gap(challenger_reviews=[swap], decisions=[sell_mu, buy_amd])
    kept_but_bought = gap(
        challenger_reviews=[swap.model_copy(update={"verdict": "keep_incumbent"})],
        thesis_reviews=[mu_review],
        decisions=[buy_amd],
    )
    complete = gap(
        challenger_reviews=[swap], thesis_reviews=[mu_review], decisions=[sell_mu, buy_amd]
    )
    funded_conn = connect(tmp_path / "funded.db")
    funded = unanswered_challengers(
        funded_conn,
        live_review(funded_conn, tmp_path),
        AuthoredOutput(candidates_considered=[amd_clears_the_bar()], public_summary="x"),
    )
    funded_conn.close()

    watchlist_amd = decision("", "AMD", "WATCHLIST", 0.0).model_copy(
        update={
            "entry_price_max": 190.0,
            "reference_price": 180.0,
            "reference_price_at": WEDNESDAY_MIDDAY,
        }
    )
    buyable_watchlist = unanswered_challengers(
        conn, run, AuthoredOutput(decisions=[watchlist_amd], public_summary="x")
    )
    assert buyable_watchlist and "its WATCHLIST entry bound is above" in buyable_watchlist
    assert unanswered and "cash can't fund it" in unanswered
    assert one_leg and "needs a SELL or TRIM of MU and a BUY of AMD" in one_leg
    assert underfunded and "needs more than the 7.0%" in underfunded
    assert unreviewed and "must be reviewed as a fresh buy" in unreviewed
    assert kept_but_bought and "can't also be bought" in kept_but_bought
    assert complete is None
    assert funded is None
    conn.close()


@pytest.mark.parametrize(("mu_state", "required_exit"), [("intact", 0), ("invalidated", 1)])
def test_a_swap_submits_its_buy_first_and_pairs_it_outside_the_daily_limit(
    tmp_path: Path, mu_state: str, required_exit: int
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    # Two ordinary buys already today: the daily limit is spent.
    for index in range(2):
        conn.execute(
            "INSERT INTO order_intents (order_intent_id, decision_id, created_at, ticker, side, "
            "execution_mode, execution_profile_id, intent_json) "
            "VALUES (?, ?, ?, 'TSM', 'BUY', 'LIVE', 'codex', '{}')",
            (f"earlier_{index}", f"earlier_{index}", WEDNESDAY_MIDDAY.isoformat()),
        )
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=2)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                decision(namespace, "AMD", "BUY", 0.12),
                decision(namespace, "MU", "SELL", 0.0),
            ],
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"]),
                complete_review(episodes["MU"]["episode_id"], "MU", 73).model_copy(
                    update={"state": mu_state}
                ),
            ],
            candidates_considered=[amd_clears_the_bar()],
            challenger_reviews=[
                AuthoredChallenger(
                    candidate="AMD",
                    incumbent="MU",
                    incumbent_episode_id=episodes["MU"]["episode_id"],
                    why_weakest="Its memory cycle has peaked.",
                    verdict="swap",
                    reasoning="AMD has more upside at today's price.",
                )
            ],
            public_summary="Swapped MU for AMD.",
        )

    execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    intents = conn.execute(
        "SELECT ticker, side, decision_id FROM order_intents WHERE ticker IN ('AMD', 'MU') "
        "ORDER BY rowid"
    ).fetchall()
    pairs = conn.execute(
        "SELECT buy_decision_id, sell_decision_id, required_exit FROM swap_pairs"
    ).fetchall()
    assert [(ticker, side) for ticker, side, _ in intents] == [("AMD", "BUY"), ("MU", "SELL")]
    assert pairs == [(intents[0][2], intents[1][2], required_exit)]
    conn.close()


def test_a_swap_whose_buy_policy_rejects_keeps_the_holding_it_would_have_sold(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    # Five buys already today trip the circuit breaker, which counts swap buys too.
    for index in range(5):
        conn.execute(
            "INSERT INTO order_intents (order_intent_id, decision_id, created_at, ticker, side, "
            "execution_mode, execution_profile_id, intent_json) "
            "VALUES (?, ?, ?, 'TSM', 'BUY', 'LIVE', 'codex', '{}')",
            (f"earlier_{index}", f"earlier_{index}", WEDNESDAY_MIDDAY.isoformat()),
        )
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=2)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                decision(namespace, "AMD", "BUY", 0.12),
                decision(namespace, "MU", "SELL", 0.0),
            ],
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"]),
                complete_review(episodes["MU"]["episode_id"], "MU", 73),
            ],
            candidates_considered=[amd_clears_the_bar()],
            challenger_reviews=[
                AuthoredChallenger(
                    candidate="AMD",
                    incumbent="MU",
                    incumbent_episode_id=episodes["MU"]["episode_id"],
                    why_weakest="Its memory cycle has peaked.",
                    verdict="swap",
                    reasoning="AMD has more upside at today's price.",
                )
            ],
            public_summary="Swapped MU for AMD.",
        )

    execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    intents = conn.execute(
        "SELECT ticker, side FROM order_intents WHERE ticker IN ('AMD', 'MU')"
    ).fetchall()
    assert intents == []
    assert conn.execute("SELECT COUNT(*) FROM swap_pairs").fetchone()[0] == 0
    conn.close()


def test_a_review_that_skips_a_due_holding_is_retried_and_its_review_recorded(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    prompts: list[str] = []

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        prompts.append(prompt)
        reviews = [] if len(prompts) == 1 else [complete_review(episode)]
        return AuthoredOutput(
            thesis_reviews=reviews,
            earnings_dates=[
                AuthoredEarningsDate(
                    ticker="NVDA",
                    event_date=date(2026, 11, 18),
                    confirmed=True,
                    source_url="https://investor.nvidia.com/events",
                )
            ],
            public_summary="Holdings reviewed.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    stored = [json.loads(row[0]) for row in conn.execute("SELECT record_json FROM thesis_reviews")]
    assert attempt.status == "no_action"
    assert "holding NVDA is due a thesis review" in prompts[1]
    assert [(item["episode_id"], item["state"]) for item in stored] == [(episode, "intact")]
    assert stored[0]["review_reasons"] == ["scheduled_review", "range_missing"]
    assert "sources_opened" not in stored[0]
    assert conn.execute(
        "SELECT ticker, event_date, label, source FROM calendar_events"
    ).fetchall() == [("NVDA", "2026-11-18", "confirmed", "agent")]
    conn.close()


@pytest.mark.xfail(strict=True, reason="049b")
def test_a_review_that_still_skips_a_due_holding_keeps_its_new_buy_on_the_watchlist(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        buy = InvestmentDecisionRecord.model_validate(
            {
                **submittable_decision_record_data(),
                "decision_id": namespace + "buy",
                "ticker": "AKAM",
            }
        )
        return AuthoredOutput(decisions=[buy], public_summary="A new idea, holdings skipped.")

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    research = json.loads((tmp_path / "logs" / attempt.attempt_id / "research.json").read_text())
    later = run.model_copy(update={"prepared_at": WEDNESDAY_MIDDAY + timedelta(hours=2)})
    decided = AuthoredOutput(
        candidates_considered=[
            CandidateConsidered.model_validate(
                {
                    "ticker": "AKAM",
                    "idea_source": "held back at midday",
                    "sources_opened": ["https://investor.nvidia.com/q2"],
                    "outcome": "PASS",
                    "reason": "The entry bound no longer leaves room to fully priced.",
                }
            )
        ],
        public_summary="Decided the held-back buy.",
    )
    assert conn.execute("SELECT decision FROM decision_records").fetchall() == [("WATCHLIST",)]
    assert conn.execute("SELECT ticker, cause, decided_at FROM held_back_buys").fetchall() == [
        ("AKAM", "it left a holding's review unanswered", None)
    ]
    assert "NVDA is due a thesis review" in research["passes"][1]["review_gap"]
    assert attempt.public_summary and attempt.public_summary.endswith(
        "didn't submit this review's AKAM call, because it left a holding's review unanswered. "
        "New positions stay on the watchlist for the next review to decide."
    )
    assert "AKAM was held back" in (
        undecided_held_back_buys(conn, later, AuthoredOutput(public_summary="No action.")) or ""
    )
    assert undecided_held_back_buys(conn, later, decided) is None
    assert undecided_held_back_buys(conn, run, AuthoredOutput(public_summary="x")) is None
    intake = build_intake(conn, WEDNESDAY_MIDDAY.date(), tmp_path / "intake", live=True)
    assert "HELD BACK: an earlier review's BUY, set aside because it left a holding's review" in (
        intake.read_text(encoding="utf-8")
    )
    conn.close()


def test_a_report_after_a_morning_review_keeps_the_reviews_new_buy_on_the_watchlist(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY - timedelta(hours=5), {"NVDA": (0.1, 200, 230)})
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    # 08:10 ET: inside the noon point's grace, so only the report that follows makes NVDA due.
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY - timedelta(hours=4, minutes=50))
    conn.execute(
        "INSERT INTO calendar_events (event_type, ticker, event_date, label, source, fetched_at) "
        "VALUES ('earnings', 'NVDA', '2026-09-23', 'confirmed', 'agent', "
        "'2026-09-22T15:00:00+00:00')"
    )
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "AMD", "BUY", 0.12)],
            candidates_considered=[amd_clears_the_bar()],
            public_summary="Bought AMD, NVDA's report unanswered.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    ledger = conn.execute(
        "SELECT ledger_json FROM review_ledgers WHERE attempt_id=?", (attempt.attempt_id,)
    ).fetchone()
    assert attempt.status == "completed"
    assert conn.execute("SELECT ticker, decision FROM decision_records").fetchall() == [
        ("AMD", "WATCHLIST")
    ]
    assert conn.execute("SELECT ticker, cause, decided_at FROM held_back_buys").fetchall() == [
        ("AMD", "it left a holding's review unanswered", None)
    ]
    assert ledger is not None
    assert [(item["ticker"], item["outcome"]) for item in json.loads(ledger[0])["candidates"]] == [
        ("AMD", "WATCHLIST")
    ]
    assert conn.execute("SELECT ticker, side FROM order_intents").fetchall() == []
    conn.close()


def test_a_later_review_that_weighs_a_held_back_buy_marks_it_decided(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    conn.execute(
        "INSERT INTO held_back_buys VALUES ('dec_akam', 'AKAM', ?, 'a gap', ?, NULL)",
        (ACCOUNT, (WEDNESDAY_MIDDAY - timedelta(hours=3)).isoformat()),
    )
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        return AuthoredOutput(
            candidates_considered=[
                CandidateConsidered.model_validate(
                    {
                        "ticker": "AKAM",
                        "idea_source": "held back earlier today",
                        "sources_opened": ["https://www.ir.akamai.com/q2"],
                        "outcome": "PASS",
                        "reason": "The quote has run past the entry bound.",
                    }
                )
            ],
            public_summary="Passed on the held-back Akamai buy.",
        )

    execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    assert conn.execute("SELECT decided_at FROM held_back_buys").fetchone()[0] is not None
    conn.close()


def test_a_held_back_buy_without_a_watchlist_record_is_still_listed(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    conn.execute(
        "INSERT INTO held_back_buys VALUES ('dec_akam', 'AKAM', ?, 'a gap', ?, NULL)",
        (ACCOUNT, WEDNESDAY_MIDDAY.isoformat()),
    )
    conn.commit()

    intake = build_intake(conn, WEDNESDAY_MIDDAY.date(), tmp_path / "intake", live=True)

    assert "- AKAM: not listed. HELD BACK: an earlier review's BUY, set aside because a gap" in (
        intake.read_text(encoding="utf-8")
    )
    conn.close()


def test_a_holdings_gap_with_no_time_left_to_retry_is_still_accepted(
    tmp_path: Path, monkeypatch: Any
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    ticks = iter([0.0, 1790.0])
    monkeypatch.setattr("app.reason.worker.time", SimpleNamespace(monotonic=lambda: next(ticks)))
    calls = 0

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        nonlocal calls
        calls += 1
        return AuthoredOutput(public_summary="Holdings skipped.")

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
        timeout_seconds=1800,
    )

    assert (attempt.status, calls) == ("no_action", 1)
    conn.close()


def test_a_review_restates_the_range_and_loosens_it_only_with_evidence(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path).model_copy(
        update={"prepared_at": WEDNESDAY_MIDDAY + timedelta(minutes=5)}
    )
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    # Never reviewed, so due: its review must state the range.
    no_prices = unreviewed_holdings(
        conn,
        run,
        AuthoredOutput(
            thesis_reviews=[
                complete_review(episode).model_copy(
                    update={"realization_price_low": None, "realization_price_high": None}
                )
            ],
            public_summary="x",
        ),
    )
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY, prices=(260, 300, 180))
    stated = complete_review(episode).model_copy(
        update={
            "realization_price_low": 260.0,
            "realization_price_high": 300.0,
            "invalidation_price": 180.0,
        }
    )
    raised = stated.model_copy(update={"realization_price_low": 280.0})

    def gap(thesis_review: AuthoredThesisReview) -> str | None:
        return unreviewed_holdings(
            conn, run, AuthoredOutput(thesis_reviews=[thesis_review], public_summary="x")
        )

    unexplained = gap(raised)
    explained = gap(raised.model_copy(update={"range_change_evidence": "Guidance rose 20%."}))
    overpriced = gap(complete_review(episode, price=150))

    assert no_prices and "must restate realization_price_low" in no_prices
    assert unexplained and "without range_change_evidence" in unexplained
    assert explained is None
    assert overpriced and "at or above its overpriced bound 225.00" in overpriced
    assert gap(stated) is None
    conn.close()


def test_the_intake_ranks_holdings_by_upside_against_downside(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY, prices=(299, 345, 184))
    conn.commit()

    prepared = assemble_intake(conn, run, tmp_path / "out", _profile())

    text = Path(prepared.intake_path).read_text(encoding="utf-8")
    position = json.loads(text.split("# Starting portfolio facts\n\n")[1].split("\n\n", 1)[0])[
        "positions"
    ][0]
    assert (
        position["upside_to_fully_priced_percent"],
        position["downside_to_invalidation_percent"],
        position["reward_to_risk"],
    ) == (30.0, 20.0, 1.5)
    conn.close()


def test_testing_a_candidate_against_other_than_the_lowest_ranked_holding_needs_a_reason(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED).model_copy(
        update={"prepared_at": WEDNESDAY_MIDDAY + timedelta(minutes=5)}
    )
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    # NVDA at $230: 30% up, 20% down, a ratio of 1.5. MU at $73: about 10% up, 18% down.
    review(conn, episodes["NVDA"]["episode_id"], "NVDA", WEDNESDAY_MIDDAY, prices=(299, 345, 184))
    review(
        conn,
        episodes["MU"]["episode_id"],
        "MU",
        WEDNESDAY_MIDDAY + timedelta(seconds=1),
        prices=(80, 90, 60),
    )
    against_nvda = AuthoredChallenger(
        candidate="AMD",
        incumbent="NVDA",
        incumbent_episode_id=episodes["NVDA"]["episode_id"],
        why_weakest="Most crowded position.",
        verdict="keep_incumbent",
        reasoning="NVDA's thesis still beats AMD's.",
    )

    def gap(challenger: AuthoredChallenger) -> str | None:
        return unanswered_challengers(
            conn,
            run,
            AuthoredOutput(
                candidates_considered=[amd_clears_the_bar()],
                challenger_reviews=[challenger],
                thesis_reviews=[complete_review(episodes["NVDA"]["episode_id"])],
                public_summary="x",
            ),
        )

    unexplained = gap(against_nvda)
    explained = gap(against_nvda.model_copy(update={"ranking_departure": "MU reports in a week."}))

    assert unexplained and "MU has the lowest reward to risk" in unexplained
    assert explained is None
    conn.close()


def test_a_review_records_the_x_posts_it_cited_and_may_not_cite_uncollected_ones(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    conn.execute(
        "INSERT INTO x_posts (post_id, handle, posted_at, text, url, fetched_at) VALUES "
        "('111', 'synthwavedd', ?, 'A new frontier model shipped', "
        "'https://x.com/synthwavedd/status/111', ?)",
        (WEDNESDAY_MIDDAY.isoformat(), WEDNESDAY_MIDDAY.isoformat()),
    )
    conn.commit()

    def passed(url: str) -> AuthoredOutput:
        return AuthoredOutput(
            candidates_considered=[
                CandidateConsidered.model_validate(
                    {
                        "ticker": "AMD",
                        "idea_source": "notable post on a model launch",
                        "sources_opened": ["https://ir.amd.com/q2"],
                        "x_posts": [{"url": url, "role": "counter_evidence"}],
                        "outcome": "PASS",
                        "reason": "The launch runs on a competitor's accelerators.",
                    }
                )
            ],
            public_summary="Passed on AMD.",
        )

    execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=lambda prompt, **kwargs: passed("https://twitter.com/synthwavedd/status/111"),
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    assert conn.execute("SELECT post_id, subject, ticker, role FROM x_citations").fetchall() == [
        ("111", "candidate", "AMD", "counter_evidence")
    ]
    assert uncollected_x_citations(conn, passed("https://x.com/synthwavedd/status/111")) is None
    assert "222" in (
        uncollected_x_citations(conn, passed("https://x.com/someone/status/222")) or ""
    )
    conn.close()


def test_a_late_leg_failure_rolls_back_every_live_order_pairing_and_record(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        watch = decision(namespace, "TSM", "WATCHLIST", 0.0)
        return AuthoredOutput(
            decisions=[
                decision(namespace, "AMD", "BUY", 0.12),
                decision(namespace, "MU", "SELL", 0.0),
                watch,
                # A decision outside the review's namespace: the last leg fails at submission.
                watch.model_copy(
                    update={"decision_id": "elsewhere_watch", "public_summary": "Outside it"}
                ),
            ],
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"]),
                complete_review(episodes["MU"]["episode_id"], "MU", 73),
            ],
            candidates_considered=[amd_clears_the_bar()],
            challenger_reviews=[
                AuthoredChallenger(
                    candidate="AMD",
                    incumbent="MU",
                    incumbent_episode_id=episodes["MU"]["episode_id"],
                    why_weakest="Its memory cycle has peaked.",
                    verdict="swap",
                    reasoning="AMD has more upside at today's price.",
                )
            ],
            public_summary="Swapped MU for AMD.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    assert (attempt.status, attempt.reason) == ("blocked", "submission_blocked")
    for table in (
        "order_intents WHERE ticker IN ('AMD', 'MU')",
        "swap_pairs",
        "decision_records",
        "policy_evaluations",
        "reasoning_run_decisions",
        "held_back_buys",
        "review_ledgers",
        "thesis_reviews",
    ):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,), table
    conn.close()


def test_completion_metadata_that_cannot_be_recorded_releases_no_live_order(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                decision(namespace, "MU", "SELL", 0.0),
                decision(namespace, "AMD", "BUY", 0.05),
            ],
            # Long enough that the held-back explanation pushes it past the summary limit.
            public_summary="x" * 3990,
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    assert (attempt.status, attempt.reason) == ("blocked", "submission_blocked")
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM decision_records").fetchone() == (0,)
    conn.close()


class DeniesTheReviewsCommit(sqlite3.Connection):
    """A connection whose first COMMIT carrying decisions fails, as a locked database can."""

    denied = False

    def commit(self) -> None:
        if not self.denied and self.execute("SELECT COUNT(*) FROM decision_records").fetchone()[0]:
            self.denied = True
            raise sqlite3.OperationalError("database is locked")
        super().commit()


def test_a_denied_commit_releases_no_live_order_and_leaves_the_connection_idle(
    tmp_path: Path,
) -> None:
    path = tmp_path / "boustrategy.db"
    conn = connect(path)
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    submitting = sqlite3.connect(path, timeout=30.0, factory=DeniesTheReviewsCommit)
    submitting.execute("PRAGMA busy_timeout = 30000")
    submitting.execute("PRAGMA foreign_keys = ON")

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                decision(namespace, "AMD", "BUY", 0.12),
                decision(namespace, "MU", "SELL", 0.0),
            ],
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"]),
                complete_review(episodes["MU"]["episode_id"], "MU", 73),
            ],
            candidates_considered=[amd_clears_the_bar()],
            challenger_reviews=[
                AuthoredChallenger(
                    candidate="AMD",
                    incumbent="MU",
                    incumbent_episode_id=episodes["MU"]["episode_id"],
                    why_weakest="Its memory cycle has peaked.",
                    verdict="swap",
                    reasoning="AMD has more upside at today's price.",
                )
            ],
            public_summary="Swapped MU for AMD.",
        )

    attempt = execute_attempt(
        submitting,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    assert submitting.denied
    assert not submitting.in_transaction
    assert (attempt.status, attempt.reason) == ("blocked", "submission_blocked")
    for table in ("decision_records", "order_intents", "swap_pairs"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,), table
    assert conn.execute(
        "SELECT status, reason FROM runtime_attempts WHERE attempt_id=?", (attempt.attempt_id,)
    ).fetchone() == ("blocked", "submission_blocked")
    submitting.close()
    conn.close()


def test_a_fence_lost_at_completion_releases_no_live_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    current = [WEDNESDAY_MIDDAY]

    def finish_after_the_lease_ran_out(
        conn: sqlite3.Connection, attempt_id: str, fence: int, now: datetime, **kwargs: Any
    ) -> RuntimeAttempt:
        current[0] += timedelta(days=1)
        return finish(conn, attempt_id, fence, current[0], **kwargs)

    monkeypatch.setattr("app.reason.worker.finish", finish_after_the_lease_ran_out)

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                decision(namespace, "AMD", "BUY", 0.12),
                decision(namespace, "MU", "SELL", 0.0),
            ],
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"]),
                complete_review(episodes["MU"]["episode_id"], "MU", 73),
            ],
            candidates_considered=[amd_clears_the_bar()],
            challenger_reviews=[
                AuthoredChallenger(
                    candidate="AMD",
                    incumbent="MU",
                    incumbent_episode_id=episodes["MU"]["episode_id"],
                    why_weakest="Its memory cycle has peaked.",
                    verdict="swap",
                    reasoning="AMD has more upside at today's price.",
                )
            ],
            public_summary="Swapped MU for AMD.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: current[0],
        log_root=tmp_path / "logs",
    )

    assert attempt.status == "expired"
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM swap_pairs").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM thesis_reviews").fetchone() == (0,)
    conn.close()


def test_an_urgent_sale_rolls_back_with_a_later_failing_leg(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        watch = decision(namespace, "TSM", "WATCHLIST", 0.0)
        return AuthoredOutput(
            decisions=[
                decision(namespace, "MU", "SELL", 0.0),
                watch,
                watch.model_copy(
                    update={"decision_id": "elsewhere_watch", "public_summary": "Outside it"}
                ),
            ],
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"]),
                complete_review(episodes["MU"]["episode_id"], "MU", 73).model_copy(
                    update={"state": "invalidated"}
                ),
            ],
            public_summary="Sold MU on a broken thesis.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    # Accepted trade-off: no partial release, even of an exit.
    assert (attempt.status, attempt.reason) == ("blocked", "submission_blocked")
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM decision_records").fetchone() == (0,)
    conn.close()


def test_a_line_worth_nothing_is_left_out_of_the_intake_and_the_challenger_ranking(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    # The collector drops such a line now, but a snapshot stored before it did may still list one.
    snapshot_id, snapshot_json = conn.execute(
        "SELECT portfolio_snapshot_id, snapshot_json FROM live_portfolio_snapshots"
    ).fetchone()
    stored = json.loads(snapshot_json)
    stored["positions"].append({"ticker": "TSM", "market_value": 0.0, "primary_theme_id": ""})
    stored["reporting"]["positions"].append(
        {
            **stored["reporting"]["positions"][0],
            "ticker": "TSM",
            "quantity": "0",
            "market_value": "0.00",
        }
    )
    conn.execute(
        "UPDATE live_portfolio_snapshots SET snapshot_json=? WHERE portfolio_snapshot_id=?",
        (json.dumps(stored), snapshot_id),
    )
    conn.commit()

    prepared = assemble_intake(conn, run, tmp_path / "out", _profile())
    gap = unanswered_challengers(
        conn,
        run,
        AuthoredOutput(candidates_considered=[amd_clears_the_bar()], public_summary="x"),
    )

    text = Path(prepared.intake_path).read_text(encoding="utf-8")
    facts = json.loads(text.split("# Starting portfolio facts\n\n")[1].split("\n\n", 1)[0])
    assert sorted(position["ticker"] for position in facts["positions"]) == ["MU", "NVDA"]
    assert gap and "cash can't fund it" in gap
    conn.close()


TEN_HOLDINGS: dict[str, tuple[float, float, float]] = {
    ticker: (1, 5.5, 5.5)
    for ticker in ("NVDA", "MU", "AVGO", "TSM", "ASML", "AMAT", "LRCX", "KLAC", "ANET", "ORCL")
}


@pytest.mark.xfail(strict=True, reason="049b")
def test_a_full_book_needs_a_challenger_even_with_cash_and_frees_its_slot_with_a_full_sale(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, TEN_HOLDINGS)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    mu_review = complete_review(episodes["MU"]["episode_id"], "MU", 5.5).model_copy(
        update={
            "realization_price_low": 6.0,
            "realization_price_high": 7.0,
            "invalidation_price": 4.0,
        }
    )
    swap = AuthoredChallenger(
        candidate="AMD",
        incumbent="MU",
        incumbent_episode_id=episodes["MU"]["episode_id"],
        why_weakest="Its memory cycle has peaked.",
        verdict="swap",
        reasoning="AMD has more upside at today's price.",
    )

    def gap(**output: Any) -> str | None:
        return unanswered_challengers(
            conn,
            run,
            AuthoredOutput(
                candidates_considered=[amd_clears_the_bar()], public_summary="x", **output
            ),
        )

    unanswered = gap()
    trimmed = gap(
        challenger_reviews=[swap],
        thesis_reviews=[mu_review],
        decisions=[decision("", "MU", "TRIM", 0.02), decision("", "AMD", "BUY", 0.05)],
    )
    sold = gap(
        challenger_reviews=[swap],
        thesis_reviews=[mu_review],
        decisions=[decision("", "MU", "SELL", 0.0), decision("", "AMD", "BUY", 0.05)],
    )
    partly_sold = gap(
        challenger_reviews=[swap],
        thesis_reviews=[mu_review],
        decisions=[decision("", "MU", "SELL", 0.02), decision("", "AMD", "BUY", 0.05)],
    )

    assert unanswered and "already holds 10 positions" in unanswered
    assert trimmed and "must sell MU outright" in trimmed
    assert partly_sold and "must sell MU outright" in partly_sold
    assert sold is None
    conn.close()


@pytest.mark.xfail(strict=True, reason="049b")
def test_one_funding_sale_cannot_fund_two_swap_buys(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    swap = AuthoredChallenger(
        candidate="AMD",
        incumbent="MU",
        incumbent_episode_id=episodes["MU"]["episode_id"],
        why_weakest="Its memory cycle has peaked.",
        verdict="swap",
        reasoning="Both have more upside at today's price.",
    )
    avgo = amd_clears_the_bar().model_copy(update={"ticker": "AVGO"})

    shared = unanswered_challengers(
        conn,
        run,
        AuthoredOutput(
            candidates_considered=[amd_clears_the_bar(), avgo],
            challenger_reviews=[swap, swap.model_copy(update={"candidate": "AVGO"})],
            thesis_reviews=[complete_review(episodes["MU"]["episode_id"], "MU", 73)],
            decisions=[
                decision("", "MU", "SELL", 0.0),
                decision("", "AMD", "BUY", 0.03),
                decision("", "AVGO", "BUY", 0.03),
            ],
            public_summary="x",
        ),
    )

    assert shared and "MU can fund only one swap, but AMD and AVGO both name it" in shared
    conn.close()


@pytest.mark.xfail(strict=True, reason="049b")
def test_the_weakest_holding_is_named_among_those_with_a_ratio(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED).model_copy(
        update={"prepared_at": WEDNESDAY_MIDDAY + timedelta(minutes=5)}
    )
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    # Only MU states a range, so it alone has a reward to risk; NVDA's is unknown.
    review(conn, episodes["MU"]["episode_id"], "MU", WEDNESDAY_MIDDAY, prices=(80, 90, 60))
    against_nvda = AuthoredChallenger(
        candidate="AMD",
        incumbent="NVDA",
        incumbent_episode_id=episodes["NVDA"]["episode_id"],
        why_weakest="Most crowded position.",
        verdict="keep_incumbent",
        reasoning="NVDA's thesis still beats AMD's.",
    )

    unexplained = unanswered_challengers(
        conn,
        run,
        AuthoredOutput(
            candidates_considered=[amd_clears_the_bar()],
            challenger_reviews=[against_nvda],
            thesis_reviews=[complete_review(episodes["NVDA"]["episode_id"])],
            public_summary="x",
        ),
    )

    assert unexplained and "MU has the lowest reward to risk" in unexplained
    conn.close()


@pytest.mark.xfail(strict=True, reason="049b")
def test_an_authored_challenger_is_checked_even_when_cash_could_fund_the_candidate(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    funded_swap = AuthoredChallenger(
        candidate="AMD",
        incumbent="NVDA",
        incumbent_episode_id="live:not-an-episode",
        why_weakest="Most crowded position.",
        verdict="swap",
        reasoning="AMD has more upside.",
    )

    gap = unanswered_challengers(
        conn,
        run,
        AuthoredOutput(
            candidates_considered=[amd_clears_the_bar()],
            challenger_reviews=[funded_swap],
            public_summary="x",
        ),
    )
    unchallenged = unanswered_challengers(
        conn,
        run,
        AuthoredOutput(candidates_considered=[amd_clears_the_bar()], public_summary="x"),
    )

    assert gap and "isn't a current holding episode" in gap
    assert unchallenged is None
    conn.close()


def test_a_late_leg_failure_rolls_back_every_live_order_pairing_and_link(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=2)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        watch = decision(namespace, "TSM", "WATCHLIST", 0.0)
        return AuthoredOutput(
            decisions=[
                decision(namespace, "AMD", "BUY", 0.12),
                decision(namespace, "MU", "SELL", 0.0),
                watch,
                # A decision outside the attempt's namespace: the last leg fails.
                watch.model_copy(
                    update={
                        "decision_id": "elsewhere_one",
                        "public_summary": "Outside its namespace",
                    }
                ),
            ],
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"]),
                complete_review(episodes["MU"]["episode_id"], "MU", 73),
            ],
            candidates_considered=[amd_clears_the_bar()],
            challenger_reviews=[
                AuthoredChallenger(
                    candidate="AMD",
                    incumbent="MU",
                    incumbent_episode_id=episodes["MU"]["episode_id"],
                    why_weakest="Its memory cycle has peaked.",
                    verdict="swap",
                    reasoning="AMD has more upside at today's price.",
                )
            ],
            public_summary="Swapped MU for AMD.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    assert (attempt.status, attempt.reason) == ("blocked", "submission_blocked")
    for table in (
        "order_intents WHERE ticker IN ('AMD', 'MU')",
        "swap_pairs",
        "policy_evaluations",
        "reasoning_run_decisions",
        "review_ledgers",
        "thesis_reviews",
        "x_citations",
    ):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,), table
    conn.close()


def test_completion_that_cannot_be_recorded_releases_no_live_order(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                decision(namespace, "MU", "SELL", 0.0),
                decision(namespace, "AMD", "BUY", 0.05),
            ],
            candidates_considered=[amd_clears_the_bar()],
            # Long enough that the held-back explanation pushes it past the summary limit.
            public_summary="x" * 3990,
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    assert (attempt.status, attempt.reason) == ("blocked", "submission_blocked")
    assert conn.execute("SELECT COUNT(*) FROM order_intents WHERE ticker='MU'").fetchone() == (0,)
    conn.close()


@pytest.mark.xfail(strict=True, reason="049b")
def test_an_authored_challenger_naming_a_held_candidate_is_checked_not_skipped(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    held_swap = AuthoredChallenger(
        candidate="NVDA",
        incumbent="MU",
        incumbent_episode_id="live:not-an-episode",
        why_weakest="Its memory cycle has peaked.",
        verdict="swap",
        reasoning="More NVDA instead.",
    )

    gap = unanswered_challengers(
        conn,
        run,
        AuthoredOutput(
            challenger_reviews=[held_swap],
            decisions=[decision("", "MU", "SELL", 0.0), decision("", "NVDA", "BUY", 0.12)],
            public_summary="x",
        ),
    )
    itself = unanswered_challengers(
        conn,
        run,
        AuthoredOutput(
            challenger_reviews=[held_swap.model_copy(update={"candidate": "MU"})],
            public_summary="x",
        ),
    )

    assert gap and "NVDA is already held" in gap
    assert "isn't a current holding episode" in gap
    assert itself and "MU can't challenge itself" in itself
    conn.close()


@pytest.mark.xfail(strict=True, reason="049b")
def test_a_full_book_intake_explains_the_slot_limit_and_the_outright_sale(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, TEN_HOLDINGS)

    prepared = assemble_intake(conn, run, tmp_path / "out", _profile())

    text = Path(prepared.intake_path).read_text(encoding="utf-8")
    banner = text.split("# The portfolio holds the most positions it may\n\n")[1].split("\n\n")[0]
    assert "holds 10 positions" in banner
    assert "SELL to a final_target_weight of 0" in banner
    conn.close()


def test_two_independent_full_swaps_in_one_review_both_go_in_at_the_holding_limit(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, TEN_HOLDINGS)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=10)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                decision(namespace, "AMD", "BUY", 0.03),
                decision(namespace, "MU", "SELL", 0.0),
                decision(namespace, "INTC", "BUY", 0.03),
                decision(namespace, "TSM", "SELL", 0.0),
            ],
            thesis_reviews=[
                complete_review(episodes[ticker]["episode_id"], ticker, 5.5)
                for ticker in TEN_HOLDINGS
            ],
            candidates_considered=[
                amd_clears_the_bar(),
                amd_clears_the_bar().model_copy(update={"ticker": "INTC"}),
            ],
            challenger_reviews=[
                AuthoredChallenger(
                    candidate=candidate,
                    incumbent=incumbent,
                    incumbent_episode_id=episodes[incumbent]["episode_id"],
                    why_weakest="The weakest holding.",
                    verdict="swap",
                    ranking_departure="Each pair stands on its own.",
                    reasoning="More upside at today's price.",
                )
                for candidate, incumbent in (("AMD", "MU"), ("INTC", "TSM"))
            ],
            public_summary="Two swaps.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    intents = conn.execute("SELECT ticker, side FROM order_intents ORDER BY ticker").fetchall()
    assert attempt.status == "completed"
    assert intents == [("AMD", "BUY"), ("INTC", "BUY"), ("MU", "SELL"), ("TSM", "SELL")]
    assert conn.execute("SELECT COUNT(*) FROM swap_pairs").fetchone() == (2,)
    conn.close()


@pytest.mark.xfail(strict=True, reason="049b")
def test_a_breached_holdings_funding_sale_still_goes_when_its_buy_is_rejected(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED).model_copy(
        update={"prepared_at": WEDNESDAY_MIDDAY + timedelta(minutes=5)}
    )
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    # MU at $73 sits under the $75 invalidation price a review stated.
    review(conn, episodes["MU"]["episode_id"], "MU", WEDNESDAY_MIDDAY, prices=(80, 90, 75))
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=2)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                # Authored as RED without the extraordinary flag, so policy rejects the buy.
                decision(namespace, "AMD", "BUY", 0.12).model_copy(
                    update={"regime_state": RegimeState.RED}
                ),
                decision(namespace, "MU", "SELL", 0.0),
            ],
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"]),
                complete_review(episodes["MU"]["episode_id"], "MU", 73).model_copy(
                    update={
                        "realization_price_low": 80.0,
                        "realization_price_high": 90.0,
                        "invalidation_price": 75.0,
                        "move_attribution": "thesis",
                    }
                ),
            ],
            candidates_considered=[amd_clears_the_bar()],
            challenger_reviews=[
                AuthoredChallenger(
                    candidate="AMD",
                    incumbent="MU",
                    incumbent_episode_id=episodes["MU"]["episode_id"],
                    why_weakest="Under its invalidation price.",
                    verdict="swap",
                    reasoning="AMD has more upside at today's price.",
                )
            ],
            public_summary="Swapped MU for AMD.",
        )

    execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY + timedelta(minutes=5),
        log_root=tmp_path / "logs",
    )

    assert conn.execute("SELECT ticker, side FROM order_intents").fetchall() == [("MU", "SELL")]
    conn.close()


@pytest.mark.parametrize(
    ("stated_floor", "restated_floor", "regime", "orders"),
    [
        # Still breached on the floor it keeps: the sale goes though the buy is rejected.
        pytest.param(
            75.0,
            75.0,
            RegimeState.RED,
            [("MU", "SELL", None)],
            marks=pytest.mark.xfail(strict=True, reason="049b"),
        ),
        # A supported lower floor answers the breach: the sale only funded the buy.
        (75.0, 65.0, RegimeState.RED, []),
        # A raised floor the price now sits under makes the sale required.
        pytest.param(
            70.0,
            75.0,
            RegimeState.RED,
            [("MU", "SELL", None)],
            marks=pytest.mark.xfail(strict=True, reason="049b"),
        ),
        # Accepted beside its buy, an answered breach is no required exit.
        (75.0, 65.0, RegimeState.GREEN, [("AMD", "BUY", 0), ("MU", "SELL", None)]),
    ],
)
def test_a_funding_sale_is_required_only_by_the_range_that_will_stand(
    tmp_path: Path,
    stated_floor: float,
    restated_floor: float,
    regime: RegimeState,
    orders: list[tuple[str, str, int | None]],
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED).model_copy(
        update={"prepared_at": WEDNESDAY_MIDDAY + timedelta(minutes=5)}
    )
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    review(
        conn, episodes["MU"]["episode_id"], "MU", WEDNESDAY_MIDDAY, prices=(80, 90, stated_floor)
    )
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=2)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                decision(namespace, "AMD", "BUY", 0.12).model_copy(update={"regime_state": regime}),
                decision(namespace, "MU", "SELL", 0.0),
            ],
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"]),
                complete_review(episodes["MU"]["episode_id"], "MU", 73).model_copy(
                    update={
                        "realization_price_low": 80.0,
                        "realization_price_high": 90.0,
                        "invalidation_price": restated_floor,
                        "range_change_evidence": "Guidance held through the quarter.",
                        "move_attribution": "thesis",
                    }
                ),
            ],
            candidates_considered=[amd_clears_the_bar()],
            challenger_reviews=[
                AuthoredChallenger(
                    candidate="AMD",
                    incumbent="MU",
                    incumbent_episode_id=episodes["MU"]["episode_id"],
                    why_weakest="The weakest holding.",
                    verdict="swap",
                    reasoning="AMD has more upside at today's price.",
                )
            ],
            public_summary="Swapped MU for AMD.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY + timedelta(minutes=5),
        log_root=tmp_path / "logs",
    )
    floors = [
        json.loads(row[0])["invalidation_price"]
        for row in conn.execute(
            "SELECT record_json FROM thesis_reviews "
            "WHERE json_extract(record_json, '$.ticker') = 'MU' "
            "ORDER BY julianday(reviewed_at), rowid"
        )
    ]

    placed = conn.execute(
        "SELECT o.ticker, o.side, s.required_exit FROM order_intents o "
        "LEFT JOIN swap_pairs s ON s.buy_decision_id=o.decision_id ORDER BY o.ticker"
    ).fetchall()
    # Every case completes and keeps the restated floor, so an empty order set is the review's
    # answer, not a rollback.
    assert attempt.status == "completed"
    assert floors[-1] == restated_floor
    assert placed == orders
    conn.close()


@pytest.mark.xfail(strict=True, reason="049b")
def test_an_add_of_a_ticker_not_held_is_a_purchase_and_cant_bypass_a_losing_verdict(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=2)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "AMD", "ADD", 0.03)],
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"]),
                complete_review(episodes["MU"]["episode_id"], "MU", 73),
            ],
            candidates_considered=[
                amd_clears_the_bar().model_copy(update={"outcome": Decision.ADD})
            ],
            challenger_reviews=[
                AuthoredChallenger(
                    candidate="AMD",
                    incumbent="MU",
                    incumbent_episode_id=episodes["MU"]["episode_id"],
                    why_weakest="The weakest holding.",
                    verdict="keep_incumbent",
                    reasoning="MU still beats AMD.",
                )
            ],
            public_summary="Kept MU, added AMD.",
        )

    execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    assert conn.execute("SELECT ticker, decision FROM decision_records").fetchall() == [
        ("AMD", "WATCHLIST")
    ]
    conn.close()


def _earlier_order(
    conn: sqlite3.Connection, decision_id: str, ticker: str, decision: str, target: float
) -> None:
    """An order intent an earlier review placed today and the broker hasn't filled yet."""
    conn.execute(
        "INSERT INTO decision_records (decision_id, created_at, ticker, decision, record_json) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            decision_id,
            (WEDNESDAY_MIDDAY - timedelta(hours=1)).isoformat(),
            ticker,
            decision,
            json.dumps({"primary_theme_id": "ai_semiconductors", "final_target_weight": target}),
        ),
    )
    conn.execute(
        "INSERT INTO order_intents (order_intent_id, decision_id, created_at, ticker, side, "
        "execution_mode, execution_profile_id, intent_json) "
        "VALUES (?, ?, ?, ?, ?, 'LIVE', 'codex', '{}')",
        (
            "oi_" + decision_id,
            decision_id,
            (WEDNESDAY_MIDDAY - timedelta(hours=1)).isoformat(),
            ticker,
            "BUY" if decision in {"BUY", "ADD"} else "SELL",
        ),
    )


def _full_book_author(
    episodes: dict[str, dict[str, str]],
    decisions: list[tuple[str, str, float]],
    swaps: list[tuple[str, str]],
    candidates: list[str],
) -> Any:
    """A review of all ten holdings at $5.50 with the given decisions and (candidate, incumbent)
    swaps."""

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=10)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, *item) for item in decisions],
            thesis_reviews=[
                complete_review(episodes[ticker]["episode_id"], ticker, 5.5)
                for ticker in TEN_HOLDINGS
            ],
            candidates_considered=[
                amd_clears_the_bar().model_copy(update={"ticker": ticker}) for ticker in candidates
            ],
            challenger_reviews=[
                AuthoredChallenger(
                    candidate=candidate,
                    incumbent=incumbent,
                    incumbent_episode_id=episodes[incumbent]["episode_id"],
                    why_weakest="The weakest holding.",
                    verdict="swap",
                    ranking_departure="It stands on its own.",
                    reasoning="More upside at today's price.",
                )
                for candidate, incumbent in swaps
            ],
            public_summary="Reviewed the book.",
        )

    return author


@pytest.mark.xfail(strict=True, reason="049b")
def test_a_partial_sale_frees_no_slot_at_the_holding_limit(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, TEN_HOLDINGS)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=_full_book_author(
            episodes, [("AMD", "BUY", 0.03), ("MU", "SELL", 0.02)], [("AMD", "MU")], ["AMD"]
        ),
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    # Selling MU down to 2% leaves ten holdings, so AMD has no slot and MU's sale, which only
    # funded it, doesn't go either.
    assert attempt.status == "completed"
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM swap_pairs").fetchone() == (0,)
    conn.close()


def test_one_pending_entrant_frees_no_slot_for_an_unrelated_purchase(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, TEN_HOLDINGS)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    # Two earlier AMD purchases wait on outright sales of MU and TSM: one incoming holding, so
    # one of the two outgoing slots is AMD's and the other no one's until the sales fill.
    for decision_id, ticker, action, target in (
        ("d_amd_1", "AMD", "BUY", 0.03),
        ("d_amd_2", "AMD", "BUY", 0.03),
        ("d_mu", "MU", "SELL", 0.0),
        ("d_tsm", "TSM", "SELL", 0.0),
    ):
        _earlier_order(conn, decision_id, ticker, action, target)
    conn.executemany(
        "INSERT INTO swap_pairs (buy_decision_id, sell_decision_id, created_at) VALUES (?, ?, ?)",
        [
            ("d_amd_1", "d_mu", WEDNESDAY_MIDDAY.isoformat()),
            ("d_amd_2", "d_tsm", WEDNESDAY_MIDDAY.isoformat()),
        ],
    )
    conn.commit()
    author = _full_book_author(episodes, [("INTC", "BUY", 0.03)], [], ["INTC"])

    def extraordinary(prompt: str, **kwargs: Any) -> AuthoredOutput:
        output: AuthoredOutput = author(prompt, **kwargs)
        return output.model_copy(
            update={
                "decisions": [
                    item.model_copy(
                        update={
                            "extraordinary_opportunity": True,
                            "extraordinary_justification": "A once-a-cycle entry price.",
                        }
                    )
                    for item in output.decisions
                ]
            }
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=extraordinary,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    assert attempt.status == "completed"
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (4,)
    conn.close()


@pytest.mark.xfail(strict=True, reason="049b")
def test_a_holding_an_open_swap_already_sells_cannot_fund_another_at_the_holding_limit(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, TEN_HOLDINGS)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    # An earlier review's AMZN purchase waits on an outright sale of MU.
    _earlier_order(conn, "d_amzn", "AMZN", "BUY", 0.03)
    _earlier_order(conn, "d_mu", "MU", "SELL", 0.0)
    conn.execute(
        "INSERT INTO swap_pairs (buy_decision_id, sell_decision_id, created_at) VALUES (?, ?, ?)",
        ("d_amzn", "d_mu", WEDNESDAY_MIDDAY.isoformat()),
    )
    conn.commit()

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=_full_book_author(
            episodes, [("AMD", "BUY", 0.03), ("MU", "SELL", 0.0)], [("AMD", "MU")], ["AMD"]
        ),
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    # MU's one slot already belongs to AMZN, so neither AMD nor a second MU sale goes in.
    assert attempt.status == "completed"
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (2,)
    assert conn.execute("SELECT COUNT(*) FROM swap_pairs").fetchone() == (1,)
    conn.close()
