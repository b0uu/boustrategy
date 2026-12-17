import json
import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal

import pytest

from app.broker.session import BrokerSessionFailure
from app.reason.events import event_review_cause
from app.reason.worker import (
    execute_attempt,
    unanswered_challengers,
    unanswered_exposure,
    unreviewed_holdings,
)
from app.schemas.decision_record import Decision, RegimeState
from app.schemas.runtime import (
    AuthoredChallenger,
    AuthoredExposureDecision,
    AuthoredOutput,
    RuntimeRun,
)
from app.storage.database import connect
from app.storage.holding_reviews import live_holding_episodes
from app.storage.records import get_live_portfolio_snapshot
from app.storage.runtime import save_run
from app.triggers.store import insert_trigger
from tests.reason.test_live_submit import _profile
from tests.reason.test_research_hunt import candidate, events, report_model
from tests.reason.test_thesis_review_gate import (
    FULLY_INVESTED,
    WEDNESDAY_MIDDAY,
    amd_clears_the_bar,
    complete_review,
    decision,
    live_review,
)
from tests.storage.test_holding_reviews import ACCOUNT, review


def raw_regime(conn: sqlite3.Connection, raw: str) -> None:
    conn.execute("UPDATE regime_snapshots SET raw_regime=?", (raw,))
    conn.commit()


def test_crisis_mode_turns_off_swaps_and_bans_floors_on_sales(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["MU"]["episode_id"]
    floored = decision("", "MU", "TRIM", 0.5).model_copy(update={"entry_price_min": 70.0})
    output = AuthoredOutput(
        decisions=[floored],
        thesis_reviews=[complete_review(episode, "MU", 73)],
        candidates_considered=[amd_clears_the_bar()],
        public_summary="x",
    )

    calm_swap = unanswered_challengers(conn, run, output)
    crisis_swap = unanswered_challengers(conn, run, output, crisis=True)
    crisis_floor = unreviewed_holdings(conn, run, output, crisis=True)

    assert calm_swap and "cash can't fund it" in calm_swap
    assert crisis_swap is None
    # A floor is lifted by the worker, never a reason to send the review back.
    assert crisis_floor is None or "entry_price_min" not in crisis_floor
    conn.close()


def test_the_worker_lifts_a_floor_from_a_protective_exit_instead_of_retrying(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    calls: list[str] = []

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        calls.append(prompt)
        events(kwargs["log_dir"], opens=2)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                decision(namespace, "MU", "SELL", 0.0).model_copy(update={"entry_price_min": 70.0})
            ],
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"]),
                complete_review(episodes["MU"]["episode_id"], "MU", 73).model_copy(
                    update={"state": "invalidated"}
                ),
            ],
            public_summary="Sold MU.",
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

    floors = conn.execute(
        "SELECT json_extract(record_json, '$.entry_price_min') FROM decision_records "
        "WHERE ticker='MU'"
    ).fetchall()
    assert floors == [(None,)]
    assert len(calls) == 1
    conn.close()


def test_a_retry_amends_the_first_answer_and_never_replaces_a_better_one(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    prompts: list[str] = []

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        prompts.append(prompt)
        first = len(prompts) == 1
        events(kwargs["log_dir"], opens=5 if first else 0)
        return AuthoredOutput(
            candidates_considered=[candidate(ticker) for ticker in ("AMD", "TSM", "LRCX")]
            if first
            else [candidate("AMD")],
            public_summary="First pass." if first else "Second pass.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
        hunt_minimum=3,
    )

    research = json.loads((tmp_path / "logs" / attempt.attempt_id / "research.json").read_text())
    assert "Correct only these problems" in prompts[1]
    assert "YOUR PREVIOUS ANSWER:" in prompts[1] and "First pass." in prompts[1]
    assert {"kept_first_pass": True} in research["passes"]
    assert (attempt.status, attempt.public_summary) == ("no_action", "First pass.")
    conn.close()


def test_exposure_above_the_band_or_before_the_weekend_needs_an_answer(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    friday_preclose = run.model_copy(update={"slot": "preclose"})
    friday = WEDNESDAY_MIDDAY + timedelta(days=2, hours=2)

    def gap(target: RuntimeRun, **output: Any) -> str | None:
        return unanswered_exposure(
            conn, target, AuthoredOutput(public_summary="x", **output), now=WEDNESDAY_MIDDAY
        )

    in_band = gap(run)
    raw_regime(conn, "YELLOW")
    unanswered = gap(run)
    held = gap(
        run, exposure_decision=AuthoredExposureDecision(action="hold", reasoning="Theses intact.")
    )
    empty_reduce = gap(
        run, exposure_decision=AuthoredExposureDecision(action="reduce", reasoning="Trim beta.")
    )
    raw_regime(conn, "GREEN")
    weekend = unanswered_exposure(
        conn, friday_preclose, AuthoredOutput(public_summary="x"), now=friday
    )

    assert in_band is None
    assert unanswered and "exposure is 96.0% against the GREEN band" in unanswered
    assert held is None
    assert empty_reduce and "records no SELL or TRIM" in empty_reduce
    assert weekend and "last review before the weekend" in weekend
    conn.close()


def test_a_move_blamed_on_the_market_must_be_shown_to_be_the_markets(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path).model_copy(
        update={"prepared_at": WEDNESDAY_MIDDAY + timedelta(minutes=5)}
    )
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    # NVDA trades at $230, under the $240 invalidation price this review stated.
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY, prices=(300, 340, 240))
    restated = complete_review(episode).model_copy(
        update={
            "realization_price_low": 300.0,
            "realization_price_high": 340.0,
            "invalidation_price": 220.0,
            "range_change_evidence": "The whole market fell.",
        }
    )

    def gap(**update: Any) -> str:
        return (
            unreviewed_holdings(
                conn,
                run,
                AuthoredOutput(
                    thesis_reviews=[restated.model_copy(update=update)], public_summary="x"
                ),
            )
            or ""
        )

    unattributed = gap()
    blamed_on_market = gap(move_attribution="market")

    assert "say in move_attribution" in unattributed
    assert "without data to show the market explains it" in blamed_on_market
    conn.close()


def test_a_crisis_review_whose_refresh_fails_still_runs_but_only_sells(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    prompts: list[str] = []
    attempts: list[object] = []

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        prompts.append(prompt)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "AMD", "BUY", 0.12)],
            thesis_reviews=[complete_review(episode)],
            candidates_considered=[amd_clears_the_bar()],
            public_summary="Bought AMD.",
        )

    def broken() -> object:
        raise BrokerSessionFailure("robinhood unavailable")

    def attempt() -> Any:
        return execute_attempt(
            conn,
            run.run_id,
            "review-model",
            profile=_profile(),
            runner=author,
            clock=lambda: WEDNESDAY_MIDDAY,
            log_root=tmp_path / "logs",
            snapshot_collector=broken,
            retry=bool(attempts),
        )

    calm = attempt()
    attempts.append(calm)
    raw_regime(conn, "YELLOW")
    crisis = attempt()

    assert (calm.status, calm.reason) == ("blocked", "snapshot_stale")
    # The buy waits on the watchlist; nothing goes in on the stale facts but exits.
    assert crisis.status == "completed"
    assert "The account refresh failed" in prompts[-1]
    assert conn.execute("SELECT ticker, decision FROM decision_records").fetchall() == [
        ("AMD", "WATCHLIST")
    ]
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


def test_only_the_morning_and_midday_reviews_must_hunt(tmp_path: Path) -> None:
    def run_slot(slot: str) -> Any:
        folder = tmp_path / slot
        folder.mkdir()
        conn = connect(folder / "boustrategy.db")
        run = live_review(conn, folder, slot=slot)
        save_run(conn, run)
        episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
        attempt = execute_attempt(
            conn,
            run.run_id,
            "review-model",
            profile=_profile(),
            runner=lambda prompt, **kwargs: AuthoredOutput(
                thesis_reviews=[complete_review(episode)], public_summary="Holdings only."
            ),
            clock=lambda: WEDNESDAY_MIDDAY,
            log_root=folder / "logs",
            hunt_minimum=3,
        )
        conn.close()
        return attempt

    preclose, midday = run_slot("preclose"), run_slot("midday")

    assert preclose.status == "no_action"
    assert (midday.status, midday.reason) == ("failed", "insufficient_research")


def test_an_event_review_starts_on_an_urgent_cause_away_from_scheduled_slots(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    live_review(conn, tmp_path)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY, prices=(300, 340, 240))
    conn.commit()
    snapshot_id = conn.execute(
        "SELECT portfolio_snapshot_id FROM live_portfolio_snapshots"
    ).fetchone()
    snapshot = get_live_portfolio_snapshot(conn, snapshot_id[0])
    assert snapshot is not None
    near_preclose = WEDNESDAY_MIDDAY + timedelta(hours=1, minutes=45)
    mid_afternoon = WEDNESDAY_MIDDAY + timedelta(hours=1)

    quiet = event_review_cause(conn, snapshot, near_preclose)
    cause = event_review_cause(conn, snapshot, mid_afternoon)
    insert_trigger(
        conn,
        "event_review",
        "NVDA:below_invalidation_price",
        mid_afternoon.date(),
        mid_afternoon.date(),
        {},
    )
    repeated = event_review_cause(conn, snapshot, mid_afternoon)

    assert quiet is None
    assert cause == "NVDA:below_invalidation_price"
    assert repeated is None
    conn.close()


def test_a_kept_first_answer_records_the_model_that_wrote_it(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    calls = 0

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        nonlocal calls
        calls += 1
        first = calls == 1
        events(kwargs["log_dir"], opens=5 if first else 0)
        report_model(kwargs["log_dir"], "first-model" if first else "second-model")
        return AuthoredOutput(
            candidates_considered=[candidate(ticker) for ticker in ("AMD", "TSM", "LRCX")]
            if first
            else [candidate("AMD")],
            public_summary="First pass." if first else "Second pass.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
        hunt_minimum=3,
    )

    assert (attempt.status, attempt.public_summary, attempt.observed_model) == (
        "no_action",
        "First pass.",
        "first-model",
    )
    assert calls == 2
    conn.close()


def swap_author(
    episodes: dict[str, dict[str, str]],
    decisions: list[tuple[str, str, float]],
    swaps: list[tuple[str, str, str]],
) -> Any:
    """A review of both holdings that names the given swaps, as (candidate, incumbent, episode)."""

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=2)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, *item) for item in decisions],
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"]),
                complete_review(episodes["MU"]["episode_id"], "MU", 73),
            ],
            candidates_considered=[
                amd_clears_the_bar().model_copy(update={"ticker": candidate})
                for candidate in sorted({candidate for candidate, _, _ in swaps})
            ],
            challenger_reviews=[
                AuthoredChallenger(
                    candidate=candidate,
                    incumbent=incumbent,
                    incumbent_episode_id=episode,
                    why_weakest="The weakest holding.",
                    verdict="swap",
                    reasoning="More upside at today's price.",
                )
                for candidate, incumbent, episode in swaps
            ],
            public_summary="Swapped.",
        )

    return author


CASH_SHORT: dict[str, tuple[float, float, float]] = {
    "NVDA": (0.4, 220.0, 220.0),
    "MU": (1, 4.0, 4.0),
    "TSM": (1, 4.0, 4.0),
}


def test_a_reduce_answer_must_sell_more_than_it_buys(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    raw_regime(conn, "YELLOW")
    reduce = AuthoredExposureDecision(action="reduce", reasoning="Trim beta.")
    buy_amd = decision("", "AMD", "BUY", 0.12)

    def gap(*decisions: Any) -> str | None:
        return unanswered_exposure(
            conn,
            run,
            AuthoredOutput(exposure_decision=reduce, decisions=list(decisions), public_summary="x"),
            now=WEDNESDAY_MIDDAY,
        )

    # MU is 73% of the account: trimming it to 70% frees three points, the buy adds twelve.
    rotated = gap(decision("", "MU", "TRIM", 0.70), buy_amd)
    reduced = gap(decision("", "MU", "TRIM", 0.50), buy_amd)

    assert rotated and "sells less than it buys" in rotated
    assert reduced is None
    conn.close()


def test_a_review_without_buys_that_ignores_a_breached_invalidation_price_does_not_complete(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path).model_copy(
        update={"prepared_at": WEDNESDAY_MIDDAY + timedelta(minutes=5)}
    )
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    # NVDA trades at $230, under the $240 invalidation price a review stated.
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY, prices=(300, 340, 240))
    conn.commit()
    prompts: list[str] = []

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        prompts.append(prompt)
        return AuthoredOutput(public_summary="Nothing to do.")

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY + timedelta(minutes=5),
        log_root=tmp_path / "logs",
    )

    assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
    assert len(prompts) == 2 and "below_invalidation_price" in prompts[1]
    conn.close()


def test_the_review_is_judged_against_the_refreshed_account(tmp_path: Path) -> None:
    from tests.storage.test_holding_reviews import snapshot_at

    conn = connect(tmp_path / "boustrategy.db")
    # The prepared snapshot holds NVDA with no stated range, so a review of it would be due.
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    prompts: list[str] = []

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        prompts.append(prompt)
        return AuthoredOutput(public_summary="Nothing held, nothing to do.")

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY + timedelta(minutes=1),
        log_root=tmp_path / "logs",
        # NVDA was sold before the review ran.
        snapshot_collector=lambda: snapshot_at(
            conn, tmp_path, WEDNESDAY_MIDDAY + timedelta(minutes=1), {}
        ),
    )

    assert attempt.status == "no_action"
    assert len(prompts) == 1
    conn.close()


def test_crisis_mode_pairs_no_swap_and_one_sale_never_funds_two_buys(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    raw_regime(conn, "YELLOW")

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=2)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        extraordinary = {
            "extraordinary_opportunity": True,
            "extraordinary_justification": "A rare dislocation.",
        }
        swap = AuthoredChallenger(
            candidate="AMD",
            incumbent="MU",
            incumbent_episode_id=episodes["MU"]["episode_id"],
            why_weakest="Its memory cycle has peaked.",
            verdict="swap",
            reasoning="More upside at today's price.",
        )
        return AuthoredOutput(
            decisions=[
                decision(namespace, "AMD", "BUY", 0.03).model_copy(update=extraordinary),
                decision(namespace, "AVGO", "BUY", 0.03).model_copy(update=extraordinary),
                decision(namespace, "MU", "SELL", 0.0),
                # An idea of its own, not a rotation: crisis mode doesn't bar it.
                decision(namespace, "INTC", "BUY", 0.03).model_copy(update=extraordinary),
            ],
            exposure_decision=AuthoredExposureDecision(
                action="hold", reasoning="Theses intact through the stress."
            ),
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"]),
                complete_review(episodes["MU"]["episode_id"], "MU", 73),
            ],
            candidates_considered=[
                amd_clears_the_bar(),
                amd_clears_the_bar().model_copy(update={"ticker": "AVGO"}),
            ],
            challenger_reviews=[swap, swap.model_copy(update={"candidate": "AVGO"})],
            public_summary="Rotated in a panic.",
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

    decided = conn.execute(
        "SELECT ticker, decision FROM decision_records ORDER BY ticker"
    ).fetchall()
    assert attempt.status == "completed"
    assert conn.execute("SELECT COUNT(*) FROM swap_pairs").fetchone() == (0,)
    # The rotation's buys stay on the watchlist and its discretionary sale doesn't run alone.
    assert decided == [("AMD", "WATCHLIST"), ("AVGO", "WATCHLIST"), ("INTC", "BUY")]
    assert conn.execute(
        "SELECT COUNT(*) FROM order_intents WHERE ticker IN ('AMD', 'AVGO', 'MU')"
    ).fetchone() == (0,)
    conn.close()


def test_a_buy_it_cannot_submit_is_set_aside_without_costing_the_reviews_exits(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED, slot="preclose")
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=2)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                decision(namespace, "NVDA", "SELL", 0.0),
                decision(namespace, "MU", "TRIM", 0.5),
                decision(namespace, "AKAM", "BUY", 0.03).model_copy(
                    update={"public_narrative": None}
                ),
            ],
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"]).model_copy(
                    update={"state": "invalidated"}
                ),
                complete_review(episodes["MU"]["episode_id"], "MU", 73),
            ],
            public_summary="Sold NVDA, trimmed MU.",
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
    assert intents == [("MU", "SELL"), ("NVDA", "SELL")]
    assert "didn't submit this review's AKAM call" in (attempt.public_summary or "")
    conn.close()


@pytest.mark.parametrize("with_buy", [False, True])
@pytest.mark.parametrize(
    ("attribution", "evidence"),
    [
        # A lower floor with no evidence at all.
        ("thesis", None),
        # Round 6 #5: evidence, but blamed on the market with no market-relative data to show it.
        ("market", "The whole market fell."),
    ],
)
def test_an_unsupported_range_change_cannot_clear_a_breach_or_be_saved(
    tmp_path: Path, with_buy: bool, attribution: str, evidence: str | None
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path).model_copy(
        update={"prepared_at": WEDNESDAY_MIDDAY + timedelta(minutes=5)}
    )
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    # NVDA trades at $230, under the $240 invalidation price a review stated.
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY, prices=(300, 340, 240))
    conn.commit()
    lowered = complete_review(episode).model_copy(
        update={
            "realization_price_low": 300.0,
            "realization_price_high": 340.0,
            "invalidation_price": 140.0,
            "range_change_evidence": evidence,
            "move_attribution": attribution,
        }
    )

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "AMD", "BUY", 0.05)] if with_buy else [],
            thesis_reviews=[lowered],
            candidates_considered=[amd_clears_the_bar()] if with_buy else [],
            public_summary="Lowered the floor.",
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
            "SELECT record_json FROM thesis_reviews ORDER BY julianday(reviewed_at), rowid"
        )
    ]

    # A breach the review neither answers nor supportably moves fails it, buy or no buy: a
    # purchase can't stand in for the exit, and nothing of the attempt is kept.
    assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
    assert floors == [240.0]
    assert conn.execute("SELECT COUNT(*) FROM decision_records").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


@pytest.mark.parametrize(
    ("opens", "saved"),
    [
        (0, 0),
        (9, 0),
        (10, 10),
    ],
)
def test_thesis_reviews_without_their_own_opened_pages_are_not_saved(
    tmp_path: Path, opens: int, saved: int
) -> None:
    from tests.reason.test_thesis_review_gate import TEN_HOLDINGS

    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, TEN_HOLDINGS, slot="preclose")
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        # The pages counted are the whole review's: none more on a second pass.
        events(kwargs["log_dir"], opens=0 if kwargs["log_dir"].name == "second-pass" else opens)
        return AuthoredOutput(
            thesis_reviews=[
                complete_review(episodes[ticker]["episode_id"], ticker, 5.5)
                for ticker in TEN_HOLDINGS
            ],
            public_summary="Reviewed all ten holdings.",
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

    # Each review needs a page of its own; short of one per review, none is saved.
    assert attempt.status == "no_action"
    assert conn.execute("SELECT COUNT(*) FROM thesis_reviews").fetchone() == (saved,)
    conn.close()


def test_without_a_collector_the_review_is_judged_on_the_newest_snapshot(tmp_path: Path) -> None:
    from tests.storage.test_holding_reviews import snapshot_at

    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    # NVDA was sold after the run was prepared; the newer snapshot no longer holds it.
    snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY + timedelta(minutes=1), {})
    prompts: list[str] = []

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        prompts.append(prompt)
        return AuthoredOutput(public_summary="Nothing held, nothing to do.")

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY + timedelta(minutes=2),
        log_root=tmp_path / "logs",
    )

    assert attempt.status == "no_action"
    assert len(prompts) == 1
    conn.close()


def test_a_final_refresh_that_changes_the_holdings_authorizes_no_trade(tmp_path: Path) -> None:
    from tests.storage.test_holding_reviews import snapshot_at

    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    refreshes: list[int] = []

    def collector() -> object:
        refreshes.append(1)
        # The review is judged on an empty account; by submission NVDA is back.
        holdings: dict[str, tuple[float, float, float]] = (
            {} if len(refreshes) == 1 else {"NVDA": (0.1, 200.0, 230.0)}
        )
        return snapshot_at(
            conn, tmp_path, WEDNESDAY_MIDDAY + timedelta(minutes=len(refreshes)), holdings
        )

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "AMD", "BUY", 0.05)],
            candidates_considered=[amd_clears_the_bar()],
            public_summary="Bought AMD.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY + timedelta(minutes=len(refreshes) + 1),
        log_root=tmp_path / "logs",
        snapshot_collector=collector,
    )

    assert (attempt.status, attempt.reason) == ("blocked", "snapshot_stale")
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


def test_a_floor_lowered_on_a_rejected_market_story_keeps_the_old_statement_and_its_withholding(
    tmp_path: Path,
) -> None:
    from app.storage.holding_reviews import thesis_prices

    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path).model_copy(
        update={"prepared_at": WEDNESDAY_MIDDAY + timedelta(minutes=5)}
    )
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    # A withheld statement: NVDA at $230 sits above its unpublished $200 invalidation price.
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY, prices=(300, 340, 200))
    conn.commit()
    blamed = complete_review(episode).model_copy(
        update={
            "realization_price_low": 300.0,
            "realization_price_high": 340.0,
            "invalidation_price": 140.0,
            "range_basis": "A new basis that was never accepted.",
            "range_change_evidence": "The whole market fell.",
            "move_attribution": "market",
            "approved_for_publication": True,
        }
    )

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        return AuthoredOutput(
            thesis_reviews=[blamed],
            public_summary="Blamed the market.",
        )

    def attempt() -> Any:
        return execute_attempt(
            conn,
            run.run_id,
            "review-model",
            profile=_profile(),
            runner=author,
            clock=lambda: WEDNESDAY_MIDDAY + timedelta(minutes=5),
            log_root=tmp_path / "logs",
        )

    alone = attempt()
    stated = thesis_prices(
        conn, ACCOUNT, "codex", "NVDA", episode, WEDNESDAY_MIDDAY + timedelta(hours=1)
    )

    saved = conn.execute("SELECT COUNT(*) FROM thesis_reviews").fetchone()[0]
    # The new review is kept, with the statement it couldn't replace: its price, its basis and
    # its withheld status, whatever the new draft claimed.
    assert alone.status == "no_action"
    assert saved == 2
    assert stated is not None
    assert (stated["invalidation_price"], stated["range_basis"]) == (200.0, None)
    assert stated["approved_for_publication"] is False
    conn.close()


def test_a_sale_two_swaps_name_never_runs_alone_once_both_buys_are_held(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    mu = episodes["MU"]["episode_id"]

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=swap_author(
            episodes,
            [("AMD", "BUY", 0.03), ("AVGO", "BUY", 0.03), ("MU", "SELL", 0.0)],
            [("AMD", "MU", mu), ("AVGO", "MU", mu)],
        ),
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    assert attempt.status == "completed"
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    assert conn.execute(
        "SELECT ticker, decision FROM decision_records ORDER BY ticker"
    ).fetchall() == [("AMD", "WATCHLIST"), ("AVGO", "WATCHLIST")]
    conn.close()


def test_a_candidate_challenged_twice_releases_neither_sale(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=swap_author(
            episodes,
            [("AMD", "BUY", 0.03), ("MU", "SELL", 0.0), ("NVDA", "SELL", 0.0)],
            [("AMD", "MU", "live:not-an-episode"), ("AMD", "NVDA", episodes["NVDA"]["episode_id"])],
        ),
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )
    research = json.loads((tmp_path / "logs" / attempt.attempt_id / "research.json").read_text())

    # Still ambiguous after its second pass, the review ends with nothing written.
    assert "AMD is challenged more than once" in research["passes"][-1]["shortfall"]
    assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
    assert conn.execute("SELECT COUNT(*) FROM decision_records").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


def test_a_set_aside_buy_cannot_stand_in_for_an_exit_the_review_owes(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED, slot="preclose")
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=2)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            # NVDA is judged invalidated but not sold; the only order is a buy it can't submit.
            decisions=[
                decision(namespace, "AKAM", "BUY", 0.03).model_copy(
                    update={"public_narrative": None}
                )
            ],
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"]).model_copy(
                    update={"state": "invalidated"}
                ),
                complete_review(episodes["MU"]["episode_id"], "MU", 73),
            ],
            public_summary="Bought AKAM.",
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

    assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
    assert conn.execute("SELECT COUNT(*) FROM thesis_reviews").fetchone() == (0,)
    conn.close()


def test_the_ledger_and_holdbacks_follow_the_calls_actually_kept(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, slot="preclose")
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    # Two buys an earlier review held back.
    conn.executemany(
        "INSERT INTO held_back_buys VALUES (?, ?, ?, 'an earlier gap', ?, NULL)",
        [
            (
                f"earlier_{ticker}",
                ticker,
                ACCOUNT,
                (WEDNESDAY_MIDDAY - timedelta(days=1)).isoformat(),
            )
            for ticker in ("AMD", "AVGO")
        ],
    )
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            # AMD's buy can't be submitted; AVGO is claimed as bought with no record at all.
            decisions=[
                decision(namespace, "AMD", "BUY", 0.03).model_copy(
                    update={"public_narrative": None}
                )
            ],
            thesis_reviews=[complete_review(episode)],
            candidates_considered=[
                amd_clears_the_bar(),
                amd_clears_the_bar().model_copy(update={"ticker": "AVGO"}),
            ],
            public_summary="Bought AMD and AVGO.",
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
    ledger = json.loads(
        conn.execute(
            "SELECT ledger_json FROM review_ledgers WHERE attempt_id=?", (attempt.attempt_id,)
        ).fetchone()[0]
    )
    holdbacks = conn.execute(
        "SELECT decision_id, ticker, decided_at FROM held_back_buys ORDER BY ticker, held_at"
    ).fetchall()

    assert attempt.status == "completed"
    assert [(item["ticker"], item["outcome"]) for item in ledger["candidates"]] == [
        ("AMD", "WATCHLIST"),
        ("AVGO", "PASS"),
    ]
    # AMD's earlier holdback is closed at this review and answered by a new one of its own;
    # AVGO's, which no kept call answers, stays open.
    assert [
        (decision_id.startswith("earlier_"), ticker, decided_at)
        for decision_id, ticker, decided_at in holdbacks
    ] == [
        (True, "AMD", WEDNESDAY_MIDDAY.isoformat()),
        (False, "AMD", None),
        (True, "AVGO", None),
    ]
    conn.close()


def test_a_holding_that_appears_while_the_review_is_written_authorizes_no_trade(
    tmp_path: Path,
) -> None:
    from tests.storage.test_holding_reviews import snapshot_at

    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    current = WEDNESDAY_MIDDAY

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        nonlocal current
        # Another process records the account while the review is being written: MU appeared.
        for _ in range(4):
            current += timedelta(seconds=30)
            kwargs["pulse"]()
        snapshot_at(
            conn,
            tmp_path,
            current - timedelta(minutes=1),
            {"NVDA": (0.1, 200.0, 230.0), "MU": (0.1, 73.0, 73.0)},
        )
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "AMD", "BUY", 0.05)],
            thesis_reviews=[
                complete_review(
                    live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
                )
            ],
            candidates_considered=[amd_clears_the_bar()],
            public_summary="Bought AMD.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: current,
        log_root=tmp_path / "logs",
    )

    assert (attempt.status, attempt.reason) == ("blocked", "snapshot_stale")
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


def test_an_add_that_doesnt_go_in_reads_as_hold_in_the_ledger(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, slot="preclose")
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                decision(namespace, "NVDA", "ADD", 0.3).model_copy(
                    update={"public_narrative": None}
                )
            ],
            thesis_reviews=[complete_review(episode)],
            candidates_considered=[
                amd_clears_the_bar().model_copy(update={"ticker": "NVDA", "outcome": Decision.ADD})
            ],
            public_summary="Added to NVDA.",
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
    ledger = json.loads(
        conn.execute(
            "SELECT ledger_json FROM review_ledgers WHERE attempt_id=?", (attempt.attempt_id,)
        ).fetchone()[0]
    )

    assert [(item["ticker"], item["outcome"]) for item in ledger["candidates"]] == [
        ("NVDA", "HOLD")
    ]
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


def test_buys_that_a_stale_crisis_review_cant_submit_wait_on_the_watchlist(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    conn.execute(
        "INSERT INTO held_back_buys VALUES ('earlier_amd', 'AMD', ?, 'an earlier gap', ?, NULL)",
        (ACCOUNT, (WEDNESDAY_MIDDAY - timedelta(days=1)).isoformat()),
    )
    conn.commit()
    raw_regime(conn, "YELLOW")

    def broken() -> object:
        raise BrokerSessionFailure("robinhood unavailable")

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                decision(namespace, "AMD", "BUY", 0.03).model_copy(
                    update={
                        "extraordinary_opportunity": True,
                        "extraordinary_justification": "A rare dislocation.",
                    }
                )
            ],
            thesis_reviews=[complete_review(episode)],
            candidates_considered=[amd_clears_the_bar()],
            exposure_decision=AuthoredExposureDecision(action="hold", reasoning="Intact."),
            public_summary="Bought AMD.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
        snapshot_collector=broken,
    )
    ledger = json.loads(
        conn.execute(
            "SELECT ledger_json FROM review_ledgers WHERE attempt_id=?", (attempt.attempt_id,)
        ).fetchone()[0]
    )

    # The buy waits on the watchlist under a new holdback, which keeps the purchase open.
    assert attempt.status == "completed"
    assert [(item["ticker"], item["outcome"]) for item in ledger["candidates"]] == [
        ("AMD", "WATCHLIST")
    ]
    assert conn.execute("SELECT cause FROM held_back_buys WHERE decided_at IS NULL").fetchall() == [
        ("the account refresh failed, and no purchase goes in on facts up to 30 minutes old",)
    ]
    conn.close()


def test_a_holding_whose_quantity_changes_while_the_review_is_written_authorizes_no_trade(
    tmp_path: Path,
) -> None:
    from tests.storage.test_holding_reviews import snapshot_at

    conn = connect(tmp_path / "boustrategy.db")
    # Round 7: NVDA $88, MU and TSM $4 each, $4 of cash.
    run = live_review(conn, tmp_path, CASH_SHORT)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    current = WEDNESDAY_MIDDAY

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        nonlocal current
        for _ in range(4):
            current += timedelta(seconds=30)
            kwargs["pulse"]()
        # MU and TSM fell to a quarter share each and NVDA rose to $98, exhausting the cash; the
        # tickers didn't change.
        snapshot_at(
            conn,
            tmp_path,
            current - timedelta(minutes=1),
            {"NVDA": (0.4, 220.0, 245.0), "MU": (0.25, 4.0, 4.0), "TSM": (0.25, 4.0, 4.0)},
        )
        events(kwargs["log_dir"], opens=3)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                decision(namespace, "AMD", "BUY", 0.08),
                decision(namespace, "MU", "SELL", 0.0),
            ],
            thesis_reviews=[
                complete_review(episodes[ticker]["episode_id"], ticker, price)
                for ticker, (_, _, price) in CASH_SHORT.items()
            ],
            candidates_considered=[amd_clears_the_bar()],
            challenger_reviews=[
                AuthoredChallenger(
                    candidate="AMD",
                    incumbent="MU",
                    incumbent_episode_id=episodes["MU"]["episode_id"],
                    why_weakest="The weakest holding.",
                    ranking_departure="MU is the smallest.",
                    verdict="swap",
                    reasoning="More upside at today's price.",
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
        clock=lambda: current,
        log_root=tmp_path / "logs",
    )

    assert (attempt.status, attempt.reason) == ("blocked", "snapshot_stale")
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


@pytest.mark.parametrize("source", ["operator_statement", "filled_add"])
def test_a_statement_recorded_after_preparation_binds_the_review(
    tmp_path: Path, source: str
) -> None:
    from tests.storage.test_holding_reviews import decided_order, snapshot_at

    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    # After preparation an operator statement, or a filled ADD's range, sets a $240 floor; NVDA
    # still trades at $230.
    stated_at = WEDNESDAY_MIDDAY + timedelta(minutes=1)
    if source == "operator_statement":
        review(conn, episode, "NVDA", stated_at, prices=(300, 340, 240))
    else:
        decided_order(conn, "add_nvda", "ADD", stated_at, low=300, target=0.25)
        conn.execute(
            "UPDATE decision_records SET record_json = json_set(record_json, "
            "'$.invalidation_price', 240.0) WHERE decision_id = 'add_nvda'"
        )
    conn.commit()
    lowered = complete_review(episode).model_copy(
        update={
            "realization_price_low": 300.0,
            "realization_price_high": 340.0,
            "invalidation_price": 161.0,
            "move_attribution": "thesis",
        }
    )

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        return AuthoredOutput(thesis_reviews=[lowered], public_summary="Lowered the floor.")

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY + timedelta(minutes=3),
        log_root=tmp_path / "logs",
        snapshot_collector=lambda: snapshot_at(
            conn, tmp_path, WEDNESDAY_MIDDAY + timedelta(minutes=2), {"NVDA": (0.1, 200, 230)}
        ),
    )

    assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
    conn.close()


def test_two_swaps_that_each_fit_alone_cannot_spend_the_same_cash_twice(tmp_path: Path) -> None:
    from app.reason.worker import unfunded_purchases

    conn = connect(tmp_path / "boustrategy.db")
    # $100 of equity with $4 in cash; each swap's $8 buy is funded by a $4 sale.
    run = live_review(conn, tmp_path, CASH_SHORT)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    swaps = AuthoredOutput(
        decisions=[
            decision("", "AMD", "BUY", 0.08),
            decision("", "MU", "SELL", 0.0),
            decision("", "INTC", "BUY", 0.08),
            decision("", "TSM", "SELL", 0.0),
        ],
        thesis_reviews=[
            complete_review(episodes[ticker]["episode_id"], ticker, price)
            for ticker, (_, _, price) in CASH_SHORT.items()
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
                ranking_departure="Each pair stands on its own.",
                verdict="swap",
                reasoning="More upside at today's price.",
            )
            for candidate, incumbent in (("AMD", "MU"), ("INTC", "TSM"))
        ],
        public_summary="Two swaps.",
    )
    one = swaps.model_copy(
        update={
            "decisions": swaps.decisions[:2],
            "challenger_reviews": swaps.challenger_reviews[:1],
            "candidates_considered": swaps.candidates_considered[:1],
        }
    )

    both = unfunded_purchases(conn, run, swaps)
    alone = unfunded_purchases(conn, run, one)

    assert both and "its purchases need 8.0% of the account in cash" in both
    assert alone is None
    conn.close()


def test_a_holding_already_funding_an_open_swap_cant_fund_another(tmp_path: Path) -> None:
    from app.reason.worker import unfunded_purchases

    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    # Earlier today: an AVGO buy, still open, paired with an outright sale of MU.
    for decision_id, ticker, action, side, weight in (
        ("earlier_avgo", "AVGO", "BUY", "BUY", 0.03),
        ("earlier_mu", "MU", "SELL", "SELL", 0.0),
    ):
        conn.execute(
            "INSERT INTO decision_records (decision_id, created_at, ticker, decision, record_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                decision_id,
                WEDNESDAY_MIDDAY.isoformat(),
                ticker,
                action,
                json.dumps({"primary_theme_id": "chips", "final_target_weight": weight}),
            ),
        )
        conn.execute(
            "INSERT INTO order_intents (order_intent_id, decision_id, created_at, ticker, side, "
            "execution_mode, execution_profile_id, intent_json) "
            "VALUES (?, ?, ?, ?, ?, 'LIVE', 'codex', '{}')",
            (f"oi_{decision_id}", decision_id, WEDNESDAY_MIDDAY.isoformat(), ticker, side),
        )
    conn.execute(
        "INSERT INTO swap_pairs (buy_decision_id, sell_decision_id, created_at) "
        "VALUES ('earlier_avgo', 'earlier_mu', ?)",
        (WEDNESDAY_MIDDAY.isoformat(),),
    )
    conn.commit()
    swap = AuthoredOutput(
        decisions=[decision("", "AMD", "BUY", 0.03), decision("", "MU", "SELL", 0.0)],
        thesis_reviews=[complete_review(episodes["MU"]["episode_id"], "MU", 73)],
        candidates_considered=[amd_clears_the_bar()],
        challenger_reviews=[
            AuthoredChallenger(
                candidate="AMD",
                incumbent="MU",
                incumbent_episode_id=episodes["MU"]["episode_id"],
                why_weakest="The weakest holding.",
                verdict="swap",
                reasoning="More upside at today's price.",
            )
        ],
        public_summary="Swapped MU for AMD.",
    )

    gap = unfunded_purchases(conn, run, swap)

    assert gap and "MU already funds an open swap" in gap
    conn.close()


def test_a_stale_crisis_review_still_owes_its_exits(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    raw_regime(conn, "YELLOW")

    def broken() -> object:
        raise BrokerSessionFailure("robinhood unavailable")

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            # NVDA is judged invalidated and not sold; the only order is a purchase.
            decisions=[
                decision(namespace, "AMD", "BUY", 0.03).model_copy(
                    update={
                        "extraordinary_opportunity": True,
                        "extraordinary_justification": "A rare dislocation.",
                    }
                )
            ],
            thesis_reviews=[complete_review(episode).model_copy(update={"state": "invalidated"})],
            candidates_considered=[amd_clears_the_bar()],
            exposure_decision=AuthoredExposureDecision(action="hold", reasoning="Intact."),
            public_summary="Bought AMD.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
        snapshot_collector=broken,
    )

    assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
    assert conn.execute("SELECT COUNT(*) FROM thesis_reviews").fetchone() == (0,)
    conn.close()


def test_the_ledger_shows_a_suppressed_funding_sale_as_a_kept_holding(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED, slot="preclose")
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    author = swap_author(
        episodes,
        [("AMD", "BUY", 0.03), ("MU", "SELL", 0.0)],
        [("AMD", "MU", episodes["MU"]["episode_id"])],
    )

    def deficient(prompt: str, **kwargs: Any) -> AuthoredOutput:
        output: AuthoredOutput = author(prompt, **kwargs)
        return output.model_copy(
            update={
                "decisions": [
                    item.model_copy(update={"public_narrative": None})
                    if item.ticker == "AMD"
                    else item
                    for item in output.decisions
                ],
                "candidates_considered": [
                    *output.candidates_considered,
                    amd_clears_the_bar().model_copy(
                        update={"ticker": "MU", "outcome": Decision.SELL}
                    ),
                ],
            }
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=deficient,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )
    ledger = json.loads(
        conn.execute(
            "SELECT ledger_json FROM review_ledgers WHERE attempt_id=?", (attempt.attempt_id,)
        ).fetchone()[0]
    )

    assert [(item["ticker"], item["outcome"]) for item in ledger["candidates"]] == [
        ("AMD", "WATCHLIST"),
        ("MU", "HOLD"),
    ]
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


def test_a_crisis_that_begins_while_the_review_is_written_authorizes_no_swap(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    author = swap_author(
        episodes,
        [("AMD", "BUY", 0.03), ("MU", "SELL", 0.0)],
        [("AMD", "MU", episodes["MU"]["episode_id"])],
    )

    def turning(prompt: str, **kwargs: Any) -> AuthoredOutput:
        # The raw regime turns while the review is written; no new account snapshot arrives.
        raw_regime(conn, "YELLOW")
        output: AuthoredOutput = author(prompt, **kwargs)
        return output.model_copy(
            update={
                "decisions": [
                    item.model_copy(
                        update={
                            "extraordinary_opportunity": True,
                            "extraordinary_justification": "A rare dislocation.",
                        }
                    )
                    if item.ticker == "AMD"
                    else item
                    for item in output.decisions
                ],
                "exposure_decision": AuthoredExposureDecision(action="hold", reasoning="Intact."),
            }
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=turning,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    assert (attempt.status, attempt.reason) == ("blocked", "snapshot_stale")
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


def test_a_rejected_rotation_cant_leave_a_reduce_answer_with_only_a_purchase(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    # Round 8: $91 of $100 invested (MU $68, NVDA $23) in a YELLOW regime, so the review owes an
    # exposure answer.
    run = live_review(conn, tmp_path, {"MU": (1, 68.0, 68.0), "NVDA": (0.1, 230.0, 230.0)})
    save_run(conn, run)
    conn.execute("UPDATE regime_snapshots SET regime='YELLOW', raw_regime='YELLOW'")
    conn.commit()
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=2)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        yellow = {"regime_state": RegimeState.YELLOW}
        extraordinary = {
            **yellow,
            "extraordinary_opportunity": True,
            "extraordinary_justification": "A rare dislocation.",
        }
        return AuthoredOutput(
            decisions=[
                # Authored as RED in a YELLOW regime, so policy rejects it.
                decision(namespace, "AMD", "BUY", 0.03).model_copy(
                    update={"regime_state": RegimeState.RED}
                ),
                # All 68% of MU, funding AMD: as authored, the review sells far more than it buys.
                decision(namespace, "MU", "SELL", 0.0).model_copy(update=yellow),
                decision(namespace, "INTC", "BUY", 0.05).model_copy(update=extraordinary),
            ],
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"], "NVDA", 230),
                complete_review(episodes["MU"]["episode_id"], "MU", 68),
            ],
            candidates_considered=[
                amd_clears_the_bar(),
                amd_clears_the_bar().model_copy(update={"ticker": "INTC"}),
            ],
            challenger_reviews=[
                AuthoredChallenger(
                    candidate="AMD",
                    incumbent="MU",
                    incumbent_episode_id=episodes["MU"]["episode_id"],
                    why_weakest="The weakest holding.",
                    verdict="swap",
                    reasoning="More upside at today's price.",
                )
            ],
            exposure_decision=AuthoredExposureDecision(action="reduce", reasoning="Too much beta."),
            public_summary="Reduced and rotated.",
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

    # With AMD rejected, MU's sale only funded it; INTC alone would raise exposure to about 96%,
    # so the reduce answer is unmet and nothing of the attempt is kept.
    assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
    assert conn.execute("SELECT COUNT(*) FROM decision_records").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


@pytest.mark.parametrize(
    ("case", "bound", "mu_floor", "amd_weight"),
    [
        # Round 8: same shares, NVDA $88 -> $90 and MU $4 -> $2. MU's floor is far below, but its
        # sale and the $4 of cash now cover $6, not the $8 AMD buy.
        (
            "funding_short",
            {"NVDA": 225.0, "MU": 2.0},
            1.0,
            0.08,
        ),
        # MU slips under the floor the review just stated: its sale becomes a required exit,
        # although the $6 AMD buy is still affordable.
        (
            "floor_crossed",
            {"NVDA": 221.5, "MU": 3.4},
            3.5,
            0.06,
        ),
        # Round 1 #51: MU slips under a $3.95 floor, so its sale becomes a required exit while
        # AMD stays affordable; the sale's class changed, so the review is stale.
        ("exit_now_required", {"NVDA": 220.25, "MU": 3.9}, 3.95, 0.06),
        # An ordinary move that changes neither the funding nor any obligation.
        ("affordable_move", {"NVDA": 220.25, "MU": 3.9}, 1.0, 0.06),
    ],
)
def test_a_funding_holding_that_loses_value_while_the_review_is_written_authorizes_no_trade(
    tmp_path: Path, case: str, bound: dict[str, float], mu_floor: float, amd_weight: float
) -> None:
    from tests.storage.test_holding_reviews import snapshot_at

    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, CASH_SHORT)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    current = WEDNESDAY_MIDDAY

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        nonlocal current
        for _ in range(4):
            current += timedelta(seconds=30)
            kwargs["pulse"]()
        snapshot_at(
            conn,
            tmp_path,
            current - timedelta(minutes=1),
            {
                "NVDA": (0.4, 220.0, bound["NVDA"]),
                "MU": (1, 4.0, bound["MU"]),
                "TSM": (1, 4.0, 4.0),
            },
        )
        events(kwargs["log_dir"], opens=3)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                decision(namespace, "AMD", "BUY", amd_weight),
                decision(namespace, "MU", "SELL", 0.0),
            ],
            thesis_reviews=[
                complete_review(episodes[ticker]["episode_id"], ticker, price).model_copy(
                    update={"invalidation_price": mu_floor} if ticker == "MU" else {}
                )
                for ticker, (_, _, price) in CASH_SHORT.items()
            ],
            candidates_considered=[amd_clears_the_bar()],
            challenger_reviews=[
                AuthoredChallenger(
                    candidate="AMD",
                    incumbent="MU",
                    incumbent_episode_id=episodes["MU"]["episode_id"],
                    why_weakest="The weakest holding.",
                    ranking_departure="MU is the smallest.",
                    verdict="swap",
                    reasoning="More upside at today's price.",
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
        clock=lambda: current,
        log_root=tmp_path / "logs",
    )
    intents = conn.execute("SELECT ticker, side FROM order_intents ORDER BY ticker").fetchall()

    if case == "affordable_move":
        assert attempt.status == "completed"
        assert intents == [("AMD", "BUY"), ("MU", "SELL")]
        assert conn.execute("SELECT COUNT(*) FROM swap_pairs").fetchone() == (1,)
    else:
        assert (attempt.status, attempt.reason) == ("blocked", "snapshot_stale")
        assert intents == []
    conn.close()


def test_a_swap_and_an_ordinary_purchase_share_the_same_cash(tmp_path: Path) -> None:
    from app.reason.worker import unfunded_purchases

    conn = connect(tmp_path / "boustrategy.db")
    # $100 of equity with $8 in cash and a $4 MU holding.
    run = live_review(conn, tmp_path, {"NVDA": (0.4, 220.0, 220.0), "MU": (1, 4.0, 4.0)})
    swap_and_buy = AuthoredOutput(
        decisions=[
            decision("", "AMD", "BUY", 0.08),
            decision("", "MU", "SELL", 0.0),
            decision("", "INTC", "BUY", 0.08),
        ],
        challenger_reviews=[
            AuthoredChallenger(
                candidate="AMD",
                incumbent="MU",
                incumbent_episode_id="live:any",
                why_weakest="The weakest holding.",
                verdict="swap",
                reasoning="More upside at today's price.",
            )
        ],
        public_summary="A swap and a buy.",
    )

    gap = unfunded_purchases(conn, run, swap_and_buy)

    assert gap and "its purchases need 12.0% of the account in cash" in gap
    conn.close()


def test_one_sales_surplus_never_pays_for_another_purchase(tmp_path: Path) -> None:
    from app.reason.worker import unfunded_purchases

    conn = connect(tmp_path / "boustrategy.db")
    # $4 in cash; MU is worth $4 and TSM $16.
    run = live_review(
        conn,
        tmp_path,
        {"NVDA": (0.38, 200.0, 200.0), "MU": (1, 4.0, 4.0), "TSM": (1, 16.0, 16.0)},
    )
    # A $4 AVGO purchase from earlier today is still open.
    conn.execute(
        "INSERT INTO decision_records (decision_id, created_at, ticker, decision, record_json) "
        "VALUES ('earlier_avgo', ?, 'AVGO', 'BUY', ?)",
        (
            WEDNESDAY_MIDDAY.isoformat(),
            json.dumps({"primary_theme_id": "chips", "final_target_weight": 0.04}),
        ),
    )
    conn.execute(
        "INSERT INTO order_intents (order_intent_id, decision_id, created_at, ticker, side, "
        "execution_mode, execution_profile_id, intent_json) "
        "VALUES ('oi_earlier_avgo', 'earlier_avgo', ?, 'AVGO', 'BUY', 'LIVE', 'codex', '{}')",
        (WEDNESDAY_MIDDAY.isoformat(),),
    )
    conn.commit()
    swaps = AuthoredOutput(
        decisions=[
            decision("", "AMD", "BUY", 0.08),
            decision("", "MU", "SELL", 0.0),
            decision("", "INTC", "BUY", 0.08),
            decision("", "TSM", "SELL", 0.0),
        ],
        challenger_reviews=[
            AuthoredChallenger(
                candidate=candidate,
                incumbent=incumbent,
                incumbent_episode_id="live:any",
                why_weakest="The weakest holding.",
                verdict="swap",
                reasoning="More upside at today's price.",
            )
            for candidate, incumbent in (("AMD", "MU"), ("INTC", "TSM"))
        ],
        public_summary="Two swaps.",
    )

    gap = unfunded_purchases(conn, run, swaps)

    # AMD still needs $4 beyond MU's sale, AVGO holds $4: $8 against $4 of cash. TSM's $8
    # surplus belongs to the INTC swap alone.
    assert gap and "its purchases need 4.0% of the account in cash" in gap
    assert "only 0.0% is free" in gap
    conn.close()


def test_a_sale_dropped_when_policy_rejects_its_buy_reads_as_hold(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    author = swap_author(
        episodes,
        [("AMD", "BUY", 0.03), ("MU", "SELL", 0.0)],
        [("AMD", "MU", episodes["MU"]["episode_id"])],
    )

    def rejected(prompt: str, **kwargs: Any) -> AuthoredOutput:
        output: AuthoredOutput = author(prompt, **kwargs)
        return output.model_copy(
            update={
                "decisions": [
                    item.model_copy(update={"regime_state": RegimeState.RED})
                    if item.ticker == "AMD"
                    else item
                    for item in output.decisions
                ],
                "candidates_considered": [
                    *output.candidates_considered,
                    amd_clears_the_bar().model_copy(
                        update={"ticker": "MU", "outcome": Decision.SELL}
                    ),
                ],
            }
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=rejected,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )
    ledger = json.loads(
        conn.execute(
            "SELECT ledger_json FROM review_ledgers WHERE attempt_id=?", (attempt.attempt_id,)
        ).fetchone()[0]
    )

    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    outcomes = {item["ticker"]: item["outcome"] for item in ledger["candidates"]}
    mu_records = conn.execute("SELECT COUNT(*) FROM decision_records WHERE ticker='MU'")
    assert outcomes["MU"] == "HOLD"
    assert mu_records.fetchone() == (0,)
    conn.close()


@pytest.mark.parametrize("with_buy", [False, True])
def test_a_review_without_its_own_opened_pages_cant_answer_a_breach(
    tmp_path: Path, with_buy: bool
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path).model_copy(
        update={"prepared_at": WEDNESDAY_MIDDAY + timedelta(minutes=5)}
    )
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    # NVDA at $230 sits under its $240 floor.
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY, prices=(300, 340, 240))
    conn.commit()
    lowered = complete_review(episode).model_copy(
        update={
            "realization_price_low": 300.0,
            "realization_price_high": 340.0,
            "invalidation_price": 161.0,
            "range_change_evidence": "Guidance held.",
            "move_attribution": "thesis",
        }
    )

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "AMD", "BUY", 0.05)] if with_buy else [],
            thesis_reviews=[lowered],
            public_summary="Lowered the floor without opening a page.",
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

    assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
    assert conn.execute("SELECT COUNT(*) FROM thesis_reviews").fetchone() == (1,)
    conn.close()


def test_two_reviews_of_one_episode_are_sent_back_and_the_attempt_ends(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=2)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "NVDA", "SELL", 0.0)],
            thesis_reviews=[complete_review(episode), complete_review(episode)],
            public_summary="Reviewed NVDA twice.",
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

    assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


@pytest.mark.parametrize(
    "rejected_exit",
    [False, True],
)
def test_an_invalidation_without_its_own_opened_pages_still_owes_its_exit(
    tmp_path: Path, rejected_exit: bool
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path).model_copy(
        update={"prepared_at": WEDNESDAY_MIDDAY + timedelta(minutes=5)}
    )
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    # An intact statement on record, so nothing else makes NVDA due.
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY)
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        sale = decision(namespace, "NVDA", "SELL", 0.0).model_copy(
            update={"regime_state": RegimeState.RED}
        )
        return AuthoredOutput(
            decisions=[sale] if rejected_exit else [decision(namespace, "AMD", "BUY", 0.05)],
            thesis_reviews=[complete_review(episode).model_copy(update={"state": "invalidated"})],
            candidates_considered=[] if rejected_exit else [amd_clears_the_bar()],
            public_summary="NVDA's thesis broke.",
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

    assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


def test_an_invalidation_of_a_closed_episode_releases_no_sale(tmp_path: Path) -> None:
    from tests.storage.test_holding_reviews import snapshot_at

    conn = connect(tmp_path / "boustrategy.db")
    # MU held on the 21st, gone on the 22nd, held again on the 23rd.
    snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY - timedelta(days=2), FULLY_INVESTED)
    snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY - timedelta(days=1), {"NVDA": (0.1, 200, 230)})
    closed = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY - timedelta(days=2))["MU"]
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    author = swap_author(
        episodes,
        [("AMD", "BUY", 0.03), ("MU", "SELL", 0.0)],
        [("AMD", "MU", episodes["MU"]["episode_id"])],
    )

    def obsolete(prompt: str, **kwargs: Any) -> AuthoredOutput:
        output: AuthoredOutput = author(prompt, **kwargs)
        # Written after the wrapped author's own events, so all three reviews have a page.
        events(kwargs["log_dir"], opens=3)
        return output.model_copy(
            update={
                "decisions": [
                    item.model_copy(update={"regime_state": RegimeState.RED})
                    if item.ticker == "AMD"
                    else item
                    for item in output.decisions
                ],
                "thesis_reviews": [
                    *output.thesis_reviews,
                    complete_review(closed["episode_id"], "MU", 73).model_copy(
                        update={"state": "invalidated"}
                    ),
                ],
            }
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=obsolete,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    # The obsolete review is dropped and protects nothing; the current reviews still stand.
    assert attempt.status == "completed"
    assert ("AMD", "BUY", "policy_rejected") in _dispositions(conn)
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM thesis_reviews").fetchone() == (2,)
    conn.close()


@pytest.mark.parametrize("source", ["operator_statement", "filled_add"])
@pytest.mark.parametrize("stated_after_seconds", [20, 40])
def test_a_statement_recorded_while_the_review_is_written_binds_it(
    tmp_path: Path, stated_after_seconds: int, source: str
) -> None:
    from tests.storage.test_holding_reviews import decided_order, snapshot_at

    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    current = WEDNESDAY_MIDDAY

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        nonlocal current
        # An operator statement, or a filled ADD's range, sets a $240 floor at 17:00:20 (before
        # the 17:00:30 snapshot, still at $230) or at 17:00:40 (after it).
        stated_at = WEDNESDAY_MIDDAY + timedelta(seconds=stated_after_seconds)
        if source == "operator_statement":
            review(conn, episode, "NVDA", stated_at, prices=(300, 340, 240))
        else:
            decided_order(conn, "add_nvda", "ADD", stated_at, low=300, target=0.25)
            conn.execute(
                "UPDATE decision_records SET record_json = json_set(record_json, "
                "'$.invalidation_price', 240.0) WHERE decision_id = 'add_nvda'"
            )
        conn.commit()
        snapshot_at(
            conn, tmp_path, WEDNESDAY_MIDDAY + timedelta(seconds=30), {"NVDA": (0.1, 200, 230)}
        )
        for _ in range(2):
            current += timedelta(seconds=30)
            kwargs["pulse"]()
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "AMD", "BUY", 0.05)],
            thesis_reviews=[
                complete_review(episode).model_copy(
                    update={
                        "realization_price_low": 300.0,
                        "realization_price_high": 340.0,
                        "invalidation_price": 161.0,
                    }
                )
            ],
            candidates_considered=[amd_clears_the_bar()],
            public_summary="Lowered the floor and bought AMD.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: current,
        log_root=tmp_path / "logs",
    )

    assert (attempt.status, attempt.reason) == ("blocked", "snapshot_stale")
    # Only the filled ADD's own earlier intent remains.
    assert conn.execute("SELECT decision_id FROM order_intents").fetchall() == (
        [("add_nvda",)] if source == "filled_add" else []
    )
    conn.close()


def test_a_rejected_purchase_keeps_its_rejection_when_another_is_held_back(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    author = swap_author(
        episodes,
        [("AMD", "BUY", 0.03), ("MU", "SELL", 0.0), ("INTC", "BUY", 0.01)],
        [("AMD", "MU", episodes["MU"]["episode_id"])],
    )

    def emergent(prompt: str, **kwargs: Any) -> AuthoredOutput:
        output: AuthoredOutput = author(prompt, **kwargs)
        return output.model_copy(
            update={
                "decisions": [
                    item.model_copy(
                        update={
                            "theme_ids": ["emergent_theme"],
                            "primary_theme_id": "emergent_theme",
                        }
                    )
                    if item.ticker == "AMD"
                    else item
                    for item in output.decisions
                ],
                "candidates_considered": [
                    *output.candidates_considered,
                    amd_clears_the_bar().model_copy(update={"ticker": "INTC"}),
                ],
            }
        )

    execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=emergent,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    decided = conn.execute(
        "SELECT d.ticker, d.decision, json_extract(e.evaluation_json, '$.approved') "
        "FROM decision_records d JOIN policy_evaluations e USING(decision_id) ORDER BY d.ticker"
    ).fetchall()
    reasons = json.loads(
        conn.execute(
            "SELECT e.evaluation_json FROM policy_evaluations e "
            "JOIN decision_records d USING (decision_id) WHERE d.ticker = 'AMD'"
        ).fetchone()[0]
    )
    assert decided == [("AMD", "BUY", 0), ("INTC", "WATCHLIST", 1)]
    assert reasons["reasons"] == ["emergent_theme_not_vetted"]
    # AMD keeps the portfolio its rejection was evaluated against: the account as observed, as a
    # swap funded by MU's outright sale, before INTC was held back.
    assert reasons["portfolio"]["holdings_count"] == 2
    assert reasons["portfolio"]["funded_by_same_review_sale"] is True
    assert reasons["portfolio"]["holding_freed_by_same_review_sale"] is True
    assert reasons["portfolio"]["buy_add_trades_today"] == 0
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    # Only INTC, which policy approved, is held back; AMD's rejection already answers it.
    assert conn.execute("SELECT ticker FROM held_back_buys").fetchall() == [("INTC",)]
    conn.close()


def _dispositions(conn: sqlite3.Connection) -> list[tuple[str, str, str | None]]:
    """Each persisted decision as (ticker, decision, latest status), in ticker order."""
    from app.state.pipeline import latest_status

    return sorted(
        (ticker, decision, latest_status(conn, decision_id))
        for decision_id, ticker, decision in conn.execute(
            "SELECT decision_id, ticker, decision FROM decision_records"
        )
    )


@pytest.mark.parametrize("named_episode", [None, "MU", "NVDA"])
def test_an_invalidation_naming_another_holdings_episode_protects_no_sale(
    tmp_path: Path, named_episode: str | None
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED).model_copy(
        update={"prepared_at": WEDNESDAY_MIDDAY + timedelta(minutes=5)}
    )
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    # Intact statements on record for both holdings, so nothing else makes either due.
    review(conn, episodes["NVDA"]["episode_id"], "NVDA", WEDNESDAY_MIDDAY)
    review(conn, episodes["MU"]["episode_id"], "MU", WEDNESDAY_MIDDAY + timedelta(seconds=1))
    conn.commit()
    fresh_mu = complete_review(episodes["MU"]["episode_id"], "MU", 73)
    invalidated = fresh_mu.model_copy(update={"state": "invalidated"})
    thesis_reviews = {
        # MU reviewed as a fresh buy, as the swap requires, and nothing invalidated.
        None: [fresh_mu],
        # MU's own current episode invalidated: its sale is a required exit.
        "MU": [invalidated],
        # An invalidation that names MU but NVDA's current episode, beside MU's fresh review.
        "NVDA": [
            fresh_mu,
            invalidated.model_copy(update={"episode_id": episodes["NVDA"]["episode_id"]}),
        ],
    }[named_episode]

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=len(thesis_reviews))
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        # Policy rejects the AMD purchase for its regime, so MU's sale only goes if MU must be
        # exited.
        purchase = decision(namespace, "AMD", "BUY", 0.03).model_copy(
            update={"regime_state": RegimeState.RED}
        )
        return AuthoredOutput(
            decisions=[purchase, decision(namespace, "MU", "SELL", 0.0)],
            thesis_reviews=thesis_reviews,
            candidates_considered=[amd_clears_the_bar()],
            challenger_reviews=[
                AuthoredChallenger(
                    candidate="AMD",
                    incumbent="MU",
                    incumbent_episode_id=episodes["MU"]["episode_id"],
                    why_weakest="The weakest holding.",
                    verdict="swap",
                    ranking_departure="MU's thesis has weakened most.",
                    reasoning="More upside at today's price.",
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
    intents = conn.execute(
        "SELECT d.ticker, d.decision FROM order_intents i "
        "JOIN decision_records d ON d.decision_id = i.decision_id"
    ).fetchall()
    persisted_reviews = conn.execute("SELECT COUNT(*) FROM thesis_reviews").fetchone()[0]

    # Only an invalidation of MU's own current episode makes its sale a required exit; the
    # mismatched one is dropped without costing the review its valid parts.
    assert attempt.status == "completed"
    assert ("AMD", "BUY", "policy_rejected") in _dispositions(conn)
    assert intents == ([("MU", "SELL")] if named_episode == "MU" else [])
    assert persisted_reviews == 3
    conn.close()


@pytest.mark.parametrize(
    "obligation",
    [
        "invalidation",
        "breach_unanswered",
        "breach_lowered_without_opens",
        "breach_blamed_on_market",
    ],
)
def test_a_purchase_rejected_before_pruning_never_goes_in_beside_an_unanswered_obligation(
    tmp_path: Path, obligation: str
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path).model_copy(
        update={"prepared_at": WEDNESDAY_MIDDAY + timedelta(minutes=5)}
    )
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    # NVDA trades at $230: an intact statement for the invalidation case, a $240 floor (a
    # standing breach) for the others.
    floor = 0.01 if obligation == "invalidation" else 240.0
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY, prices=(300, 340, floor))
    conn.commit()
    lowered = complete_review(episode).model_copy(
        update={"realization_price_low": 300.0, "realization_price_high": 340.0}
    )
    thesis_reviews, opens = {
        "invalidation": ([complete_review(episode).model_copy(update={"state": "invalidated"})], 0),
        "breach_unanswered": ([], 0),
        "breach_lowered_without_opens": (
            [lowered.model_copy(update={"invalidation_price": 161.0})],
            0,
        ),
        "breach_blamed_on_market": (
            [
                lowered.model_copy(
                    update={
                        "invalidation_price": 140.0,
                        "range_change_evidence": "The whole market fell.",
                        "move_attribution": "market",
                    }
                )
            ],
            1,
        ),
    }[obligation]

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=opens)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        # The third ordinary purchase is rejected for the daily limit until the first two are
        # held back, which would make it approvable.
        return AuthoredOutput(
            decisions=[
                decision(namespace, ticker, "BUY", 0.05) for ticker in ("AMD", "INTC", "AVGO")
            ],
            thesis_reviews=thesis_reviews,
            candidates_considered=[
                amd_clears_the_bar().model_copy(update={"ticker": ticker})
                for ticker in ("AMD", "INTC", "AVGO")
            ],
            public_summary="Left NVDA's obligation open and bought three ideas.",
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

    assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
    assert conn.execute("SELECT COUNT(*) FROM decision_records").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM thesis_reviews").fetchone() == (1,)
    conn.close()


def test_a_purchase_policy_rejected_keeps_its_rejection_when_a_holdings_gap_holds_the_rest_back(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, slot="preclose")
    save_run(conn, run)
    # NVDA has no stated range, so it is due; the review doesn't answer it, a holdings gap that
    # keeps sales but holds back new money. $77 of cash funds all three purchases.

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                decision(namespace, ticker, "BUY", 0.05) for ticker in ("AMD", "INTC", "AVGO")
            ],
            candidates_considered=[
                amd_clears_the_bar().model_copy(update={"ticker": ticker})
                for ticker in ("AMD", "INTC", "AVGO")
            ],
            public_summary="Bought three ideas.",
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
    evaluation = conn.execute(
        "SELECT p.evaluation_json FROM policy_evaluations p "
        "JOIN decision_records d USING (decision_id) WHERE d.ticker = 'AVGO'"
    ).fetchone()

    # AVGO's rejection, made before the other two were held back, is the record of it; the held
    # back purchases wait on the watchlist and nothing places an order.
    assert attempt.status == "completed"
    assert _dispositions(conn) == [
        ("AMD", "WATCHLIST", "policy_approved"),
        ("AVGO", "BUY", "policy_rejected"),
        ("INTC", "WATCHLIST", "policy_approved"),
    ]
    assert evaluation is not None
    rejected = json.loads(evaluation[0])
    daily_limit = next(
        check for check in rejected["checks"] if check["rule_id"] == "daily_buy_add_limit_reached"
    )
    # Evaluated after AMD and INTC were approved, before the holdings gap held them back.
    assert rejected["reasons"] == ["daily_buy_add_limit_reached"]
    assert rejected["portfolio"]["buy_add_trades_today"] == 2
    assert (daily_limit["result"], daily_limit["observed"]) == ("failed", 2)
    assert sorted(
        row[0] for row in conn.execute("SELECT ticker FROM held_back_buys WHERE decided_at IS NULL")
    ) == ["AMD", "INTC"]
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


@pytest.mark.parametrize("stated_after_seconds", [20, 40])
def test_a_price_free_invalidation_recorded_while_the_review_is_written_binds_it(
    tmp_path: Path, stated_after_seconds: int
) -> None:
    from app.schemas.public_authoring import ThesisReview
    from app.storage.public_records import save_thesis_review
    from tests.storage.test_holding_reviews import snapshot_at

    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY)
    conn.commit()
    current = WEDNESDAY_MIDDAY

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        nonlocal current
        # An operator invalidates NVDA without stating prices at 17:00:20 or 17:00:40; the
        # 17:00:30 snapshot still shows the same holding.
        at = WEDNESDAY_MIDDAY + timedelta(seconds=stated_after_seconds)
        save_thesis_review(
            conn,
            ThesisReview(
                review_id="review_operator_invalidation",
                mode="live",
                account_id=ACCOUNT,
                episode_id=episode,
                ticker="NVDA",
                reviewed_at=at,
                recorded_at=at,
                author="operator",
                state="invalidated",
                summary="The thesis broke.",
                review_reasons=[],
            ),
        )
        conn.commit()
        snapshot_at(
            conn, tmp_path, WEDNESDAY_MIDDAY + timedelta(seconds=30), {"NVDA": (0.1, 200, 230)}
        )
        for _ in range(2):
            current += timedelta(seconds=30)
            kwargs["pulse"]()
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "AMD", "BUY", 0.05)],
            candidates_considered=[amd_clears_the_bar()],
            public_summary="Bought AMD.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: current,
        log_root=tmp_path / "logs",
    )

    assert (attempt.status, attempt.reason) == ("blocked", "snapshot_stale")
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


@pytest.mark.parametrize("duplicate", ["decision_id", "actionable_ticker"])
def test_a_duplicated_record_is_sent_back_and_ends_the_attempt_without_an_order(
    tmp_path: Path, duplicate: str
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED).model_copy(
        update={"prepared_at": WEDNESDAY_MIDDAY + timedelta(minutes=5)}
    )
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    review(conn, episodes["NVDA"]["episode_id"], "NVDA", WEDNESDAY_MIDDAY)
    review(conn, episodes["MU"]["episode_id"], "MU", WEDNESDAY_MIDDAY + timedelta(seconds=1))
    conn.commit()
    passes: list[int] = []

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        passes.append(1)
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        trim = decision(namespace, "MU", "TRIM", 0.3)
        if duplicate == "decision_id":
            # Round 6 #22: a valid exit and an unrelated purchase under one decision ID.
            other = decision(namespace, "AMD", "BUY", 0.03).model_copy(
                update={"decision_id": trim.decision_id}
            )
        else:
            # Round 6 #12: two actionable records for one ticker, so the target is ambiguous.
            other = decision(namespace, "MU", "TRIM", 0.2).model_copy(
                update={"decision_id": namespace + "trim_mu_again"}
            )
        return AuthoredOutput(
            decisions=[trim, other],
            candidates_considered=[amd_clears_the_bar()] if duplicate == "decision_id" else [],
            public_summary="Trimmed MU.",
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

    assert len(passes) == 2
    assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
    assert conn.execute("SELECT COUNT(*) FROM decision_records").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


def _cash_author(
    episodes: dict[str, dict[str, str]],
    holdings: dict[str, tuple[float, float, float]],
    decisions: list[tuple[str, str, float]],
    swaps: list[tuple[str, str]],
    rejected: str | None = None,
) -> Any:
    """A review of every holding at its price that makes the given decisions and swaps; the
    ``rejected`` ticker's record states a RED regime, so policy rejects it."""

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=len(holdings))
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                decision(namespace, ticker, action, weight).model_copy(
                    update={"regime_state": RegimeState.RED} if ticker == rejected else {}
                )
                for ticker, action, weight in decisions
            ],
            thesis_reviews=[
                complete_review(episodes[ticker]["episode_id"], ticker, price)
                for ticker, (_, _, price) in holdings.items()
            ],
            candidates_considered=[
                amd_clears_the_bar().model_copy(update={"ticker": ticker})
                for ticker, action, _ in decisions
                if action == "BUY"
            ],
            challenger_reviews=[
                AuthoredChallenger(
                    candidate=candidate,
                    incumbent=incumbent,
                    incumbent_episode_id=episodes[incumbent]["episode_id"],
                    why_weakest="The weakest holding.",
                    ranking_departure="Each pair stands on its own.",
                    verdict="swap",
                    reasoning="More upside at today's price.",
                )
                for candidate, incumbent in swaps
            ],
            public_summary="Rotated.",
        )

    return author


@pytest.mark.parametrize(
    ("holdings", "decisions", "swaps"),
    [
        # Round 7: $4 of cash; AMD for MU and INTC for TSM each need $4 beyond their own sale.
        (
            CASH_SHORT,
            [
                ("AMD", "BUY", 0.08),
                ("MU", "SELL", 0.0),
                ("INTC", "BUY", 0.08),
                ("TSM", "SELL", 0.0),
            ],
            [("AMD", "MU"), ("INTC", "TSM")],
        ),
        # Round 8 case A: $8 of cash; the AMD swap needs $4 of it and an ordinary INTC buy $8.
        (
            {"NVDA": (0.4, 220.0, 220.0), "MU": (1, 4.0, 4.0)},
            [("AMD", "BUY", 0.08), ("MU", "SELL", 0.0), ("INTC", "BUY", 0.08)],
            [("AMD", "MU")],
        ),
    ],
)
def test_purchases_that_fit_alone_but_not_together_are_all_held_back(
    tmp_path: Path,
    holdings: dict[str, tuple[float, float, float]],
    decisions: list[tuple[str, str, float]],
    swaps: list[tuple[str, str]],
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, holdings)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=_cash_author(episodes, holdings, decisions, swaps),
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    # No ranking among them: the whole conflicting set waits, and the sales that only funded
    # them don't go.
    assert attempt.status == "completed"
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM swap_pairs").fetchone() == (0,)
    assert sorted(
        row[0] for row in conn.execute("SELECT ticker FROM held_back_buys WHERE decided_at IS NULL")
    ) == sorted(ticker for ticker, action, _ in decisions if action == "BUY")
    conn.close()


def test_a_rejected_swaps_surplus_never_pays_for_another_purchase(tmp_path: Path) -> None:
    from tests.reason.test_thesis_review_gate import _earlier_order

    # Round 8 case B: $4 of free cash an earlier $4 AVGO purchase already claims; AMD needs $8
    # against MU's $4; INTC's $8 against TSM's $16 is rejected by policy, so TSM never sells.
    holdings = {"NVDA": (0.4, 190.0, 190.0), "MU": (1, 4.0, 4.0), "TSM": (1, 16.0, 16.0)}
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, holdings)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    _earlier_order(conn, "d_avgo", "AVGO", "BUY", 0.04)
    conn.commit()

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=_cash_author(
            episodes,
            holdings,
            [
                ("AMD", "BUY", 0.08),
                ("MU", "SELL", 0.0),
                ("INTC", "BUY", 0.08),
                ("TSM", "SELL", 0.0),
            ],
            [("AMD", "MU"), ("INTC", "TSM")],
            rejected="INTC",
        ),
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    assert attempt.status == "completed"
    assert ("INTC", "BUY", "policy_rejected") in _dispositions(conn)
    assert conn.execute("SELECT ticker FROM order_intents").fetchall() == [("AVGO",)]
    assert conn.execute("SELECT COUNT(*) FROM swap_pairs").fetchone() == (0,)
    conn.close()


@pytest.mark.parametrize("named_episode", [None, "MU", "NVDA"])
def test_an_unpersistable_invalidation_naming_another_holdings_episode_protects_no_sale(
    tmp_path: Path, named_episode: str | None
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED).model_copy(
        update={"prepared_at": WEDNESDAY_MIDDAY + timedelta(minutes=5)}
    )
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    # Round 10: intact statements on record for both holdings.
    review(conn, episodes["NVDA"]["episode_id"], "NVDA", WEDNESDAY_MIDDAY)
    review(conn, episodes["MU"]["episode_id"], "MU", WEDNESDAY_MIDDAY + timedelta(seconds=1))
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        # No page opened, so no review in this output can be saved.
        events(kwargs["log_dir"], opens=0)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        purchase = decision(namespace, "AMD", "BUY", 0.03).model_copy(
            update={"regime_state": RegimeState.RED}
        )
        invalidations = (
            []
            if named_episode is None
            else [
                complete_review(episodes[named_episode]["episode_id"], "MU", 73).model_copy(
                    update={"state": "invalidated"}
                )
            ]
        )
        return AuthoredOutput(
            decisions=[purchase, decision(namespace, "MU", "SELL", 0.0)],
            thesis_reviews=invalidations,
            candidates_considered=[amd_clears_the_bar()],
            challenger_reviews=[
                AuthoredChallenger(
                    candidate="AMD",
                    incumbent="MU",
                    incumbent_episode_id=episodes["MU"]["episode_id"],
                    why_weakest="The weakest holding.",
                    ranking_departure="MU's thesis has weakened most.",
                    verdict="swap",
                    reasoning="More upside at today's price.",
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
    intents = conn.execute(
        "SELECT d.ticker, d.decision FROM order_intents i "
        "JOIN decision_records d ON d.decision_id = i.decision_id"
    ).fetchall()

    # An unsaved invalidation of MU's own episode still owes MU's exit; one naming NVDA's
    # episode owes nothing and protects no sale.
    assert attempt.status == "completed"
    assert ("AMD", "BUY", "policy_rejected") in _dispositions(conn)
    assert intents == ([("MU", "SELL")] if named_episode == "MU" else [])
    assert conn.execute("SELECT COUNT(*) FROM thesis_reviews").fetchone() == (2,)
    conn.close()


@pytest.mark.parametrize("statement", ["price_free_invalidation", "breached_floor"])
def test_a_statement_recorded_between_the_refresh_and_capture_binds_the_review(
    tmp_path: Path, statement: str
) -> None:
    from app.schemas.public_authoring import ThesisReview
    from app.storage.public_records import save_thesis_review
    from tests.storage.test_holding_reviews import snapshot_at

    # Round 1 #45: refreshed at 17:00:30, a statement at 17:00:40, the worker starts at 17:01.
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY)
    snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY + timedelta(seconds=30), {"NVDA": (0.1, 200, 230)})
    stated_at = WEDNESDAY_MIDDAY + timedelta(seconds=40)
    if statement == "price_free_invalidation":
        save_thesis_review(
            conn,
            ThesisReview(
                review_id="review_operator_invalidation",
                mode="live",
                account_id=ACCOUNT,
                episode_id=episode,
                ticker="NVDA",
                reviewed_at=stated_at,
                recorded_at=stated_at,
                author="operator",
                state="invalidated",
                summary="The thesis broke.",
                review_reasons=[],
            ),
        )
    else:
        review(conn, episode, "NVDA", stated_at, prices=(300, 340, 240))
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        lowered = complete_review(episode).model_copy(
            update={
                "realization_price_low": 300.0,
                "realization_price_high": 340.0,
                "invalidation_price": 161.0,
            }
        )
        return AuthoredOutput(
            decisions=[decision(namespace, "AMD", "BUY", 0.05)],
            thesis_reviews=[] if statement == "price_free_invalidation" else [lowered],
            candidates_considered=[amd_clears_the_bar()],
            public_summary="Bought AMD.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY + timedelta(minutes=1),
        log_root=tmp_path / "logs",
    )

    assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


def test_a_replacement_that_cant_stand_creates_no_exit_of_its_own(tmp_path: Path) -> None:
    from app.storage.holding_reviews import thesis_prices

    # Round 1 #46: NVDA at $230 with a stated $300-340 range and $160 floor. The replacement
    # raises the range without evidence and lifts the floor to $240.
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path).model_copy(
        update={"prepared_at": WEDNESDAY_MIDDAY + timedelta(minutes=5)}
    )
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY, prices=(300, 340, 160))
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                decision(namespace, "AMD", "BUY", 0.05).model_copy(
                    update={"regime_state": RegimeState.RED}
                ),
                decision(namespace, "NVDA", "SELL", 0.0),
            ],
            thesis_reviews=[
                complete_review(episode).model_copy(
                    update={
                        "realization_price_low": 300.0,
                        "realization_price_high": 360.0,
                        "invalidation_price": 240.0,
                    }
                )
            ],
            candidates_considered=[amd_clears_the_bar()],
            challenger_reviews=[
                AuthoredChallenger(
                    candidate="AMD",
                    incumbent="NVDA",
                    incumbent_episode_id=episode,
                    why_weakest="The weakest holding.",
                    verdict="swap",
                    reasoning="More upside at today's price.",
                )
            ],
            public_summary="Swapped NVDA for AMD.",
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
    stated = thesis_prices(
        conn, ACCOUNT, "codex", "NVDA", episode, WEDNESDAY_MIDDAY + timedelta(hours=1)
    )

    # The $240 floor never stood, so NVDA's sale only funded the rejected AMD buy.
    assert attempt.status == "completed"
    assert ("AMD", "BUY", "policy_rejected") in _dispositions(conn)
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    assert stated is not None and stated["invalidation_price"] == 160.0
    conn.close()


def test_a_crisis_seen_by_the_first_refresh_authorizes_no_swap(tmp_path: Path) -> None:
    from tests.storage.test_holding_reviews import snapshot_at

    # Round 1 #47: the regime turns before authoring, seen by the initial refresh.
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    author = swap_author(
        episodes,
        [("AMD", "BUY", 0.03), ("MU", "SELL", 0.0)],
        [("AMD", "MU", episodes["MU"]["episode_id"])],
    )

    def extraordinary(prompt: str, **kwargs: Any) -> AuthoredOutput:
        output: AuthoredOutput = author(prompt, **kwargs)
        return output.model_copy(
            update={
                "decisions": [
                    item.model_copy(
                        update={
                            "extraordinary_opportunity": True,
                            "extraordinary_justification": "A rare dislocation.",
                        }
                    )
                    if item.ticker == "AMD"
                    else item
                    for item in output.decisions
                ],
                "exposure_decision": AuthoredExposureDecision(action="hold", reasoning="Intact."),
            }
        )

    def refresh() -> object:
        raw_regime(conn, "YELLOW")
        return snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY + timedelta(minutes=1), FULLY_INVESTED)

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=extraordinary,
        clock=lambda: WEDNESDAY_MIDDAY + timedelta(minutes=2),
        log_root=tmp_path / "logs",
        snapshot_collector=refresh,
    )

    # The rotation's purchase waits on the watchlist and its sale doesn't run alone.
    assert attempt.status == "completed"
    assert ("AMD", "WATCHLIST", "policy_approved") in _dispositions(conn)
    assert conn.execute("SELECT COUNT(*) FROM swap_pairs").fetchone() == (0,)
    assert conn.execute(
        "SELECT COUNT(*) FROM order_intents WHERE ticker IN ('AMD', 'MU')"
    ).fetchone() == (0,)
    conn.close()


def test_an_authored_reduction_must_lower_exposure_even_inside_the_band(tmp_path: Path) -> None:
    # Round 1 #48: GREEN, $23 of $100 invested, and a "reduce" answer that only buys.
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "AMD", "BUY", 0.05)],
            thesis_reviews=[complete_review(episode)],
            candidates_considered=[amd_clears_the_bar()],
            exposure_decision=AuthoredExposureDecision(action="reduce", reasoning="Less beta."),
            public_summary="Reduced, by buying.",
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

    assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


def test_a_holdback_claimed_bought_without_a_record_stays_undecided(tmp_path: Path) -> None:
    # Round 1 #49: an earlier AVGO holdback, claimed as bought with no AVGO record.
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    conn.execute(
        "INSERT INTO held_back_buys VALUES ('earlier_avgo', 'AVGO', ?, 'an earlier gap', ?, NULL)",
        (ACCOUNT, (WEDNESDAY_MIDDAY - timedelta(days=1)).isoformat()),
    )
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "AMD", "BUY", 0.05)],
            thesis_reviews=[complete_review(episode)],
            candidates_considered=[
                amd_clears_the_bar(),
                amd_clears_the_bar().model_copy(update={"ticker": "AVGO"}),
            ],
            public_summary="Bought AMD and AVGO.",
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

    assert attempt.status == "completed"
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    assert conn.execute(
        "SELECT decided_at FROM held_back_buys WHERE decision_id = 'earlier_avgo'"
    ).fetchone() == (None,)
    conn.close()


def test_a_purchase_left_after_pruning_is_funded_on_the_bound_account(tmp_path: Path) -> None:
    from tests.storage.test_holding_reviews import snapshot_at

    # Round 1 #50: $13 of cash at capture, $11 at bind; AMD needs $12 and INTC (rejected) $8.
    holdings = {"NVDA": (0.4, 210.0, 210.0), "MU": (1, 3.0, 3.0)}
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, holdings)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    current = WEDNESDAY_MIDDAY

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        nonlocal current
        for _ in range(4):
            current += timedelta(seconds=30)
            kwargs["pulse"]()
        snapshot_at(
            conn,
            tmp_path,
            current - timedelta(minutes=1),
            {"NVDA": (0.4, 210.0, 215.0), "MU": (1, 3.0, 3.0)},
        )
        events(kwargs["log_dir"], opens=2)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                decision(namespace, "AMD", "BUY", 0.12),
                decision(namespace, "INTC", "BUY", 0.08).model_copy(
                    update={"regime_state": RegimeState.RED}
                ),
            ],
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"], "NVDA", 210),
                complete_review(episodes["MU"]["episode_id"], "MU", 3),
            ],
            candidates_considered=[
                amd_clears_the_bar(),
                amd_clears_the_bar().model_copy(update={"ticker": "INTC"}),
            ],
            public_summary="Bought AMD and INTC.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: current,
        log_root=tmp_path / "logs",
    )

    assert attempt.status != "completed" or conn.execute(
        "SELECT COUNT(*) FROM order_intents WHERE ticker = 'AMD'"
    ).fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


def test_a_required_hunt_keeps_the_exits_beside_a_purchase_it_sets_aside(tmp_path: Path) -> None:
    # Round 1 #52: the deficient-purchase fixture in a midday hunt of three candidates.
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=5)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                decision(namespace, "NVDA", "SELL", 0.0),
                decision(namespace, "MU", "TRIM", 0.5),
                decision(namespace, "AKAM", "BUY", 0.03).model_copy(
                    update={"public_narrative": None}
                ),
            ],
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"]).model_copy(
                    update={"state": "invalidated"}
                ),
                complete_review(episodes["MU"]["episode_id"], "MU", 73),
            ],
            candidates_considered=[
                candidate("AKAM", "BUY"),
                candidate("TSM"),
                candidate("MSFT"),
                candidate("NVDA", "SELL"),
                candidate("MU", "TRIM"),
            ],
            public_summary="Sold NVDA, trimmed MU.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
        hunt_minimum=3,
    )

    intents = conn.execute("SELECT ticker, side FROM order_intents ORDER BY ticker").fetchall()
    assert attempt.status == "completed"
    assert intents == [("MU", "SELL"), ("NVDA", "SELL")]
    conn.close()


def test_an_invalidation_a_closed_market_review_cant_save_fails_it(tmp_path: Path) -> None:
    from tests.storage.test_holding_reviews import snapshot_at

    # Round 1 #53: after the close, an invalidation whose review lacks a summary.
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    evening = WEDNESDAY_MIDDAY + timedelta(hours=5, minutes=30)
    # The evening's review reads the regime scored on that day's close.
    conn.execute(
        "INSERT INTO regime_snapshots VALUES "
        "('2026-09-23', 'GREEN', 'GREEN', 5, '{}', '2026-09-23T20:30:00+00:00')"
    )
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        return AuthoredOutput(
            thesis_reviews=[
                complete_review(episode).model_copy(update={"state": "invalidated", "summary": ""})
            ],
            public_summary="NVDA's thesis broke.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: evening,
        log_root=tmp_path / "logs",
        snapshot_collector=lambda: snapshot_at(conn, tmp_path, evening, {"NVDA": (0.1, 200, 230)}),
    )

    assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
    conn.close()


def test_a_sale_of_a_ticker_not_held_is_not_released(tmp_path: Path) -> None:
    # Round 1 #54: NVDA is the only holding; an independent AMD SELL to zero.
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "AMD", "SELL", 0.0)],
            thesis_reviews=[complete_review(episode)],
            public_summary="Sold AMD.",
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

    assert attempt.status != "completed"
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


@pytest.mark.parametrize("reserved", [0.03, 0.05])
def test_an_earlier_cash_deficit_never_blocks_a_required_exit(
    tmp_path: Path, reserved: float
) -> None:
    from tests.reason.test_thesis_review_gate import _earlier_order

    # Round 1 #55: $4 of cash and an earlier open AVGO purchase of $3 or $5.
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    _earlier_order(conn, "d_avgo", "AVGO", "BUY", reserved)
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=2)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "NVDA", "SELL", 0.0)],
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"]).model_copy(
                    update={"state": "invalidated"}
                ),
                complete_review(episodes["MU"]["episode_id"], "MU", 73),
            ],
            public_summary="Sold NVDA.",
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

    assert attempt.status == "completed"
    assert conn.execute(
        "SELECT ticker, side FROM order_intents WHERE ticker = 'NVDA'"
    ).fetchall() == [("NVDA", "SELL")]
    conn.close()


def test_an_invalidated_holding_owes_its_review_as_well_as_its_exit(tmp_path: Path) -> None:
    # Round 1 #56: an earlier invalidation is the only due reason; the sale comes with no review.
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path).model_copy(
        update={"prepared_at": WEDNESDAY_MIDDAY + timedelta(minutes=5)}
    )
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY, state="invalidated")
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "NVDA", "SELL", 0.0)],
            public_summary="Sold NVDA.",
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

    assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
    conn.close()


def test_history_added_for_a_closed_episode_doesnt_unbind_the_review(tmp_path: Path) -> None:
    from tests.storage.test_holding_reviews import snapshot_at

    # Round 1 #59: MU was held the day before and isn't now; its old episode gains a review
    # while an NVDA exit is written.
    conn = connect(tmp_path / "boustrategy.db")
    snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY - timedelta(days=1), FULLY_INVESTED)
    closed = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY - timedelta(days=1))["MU"]
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        review(conn, closed["episode_id"], "MU", WEDNESDAY_MIDDAY - timedelta(hours=20))
        conn.commit()
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "NVDA", "SELL", 0.0)],
            thesis_reviews=[complete_review(episode).model_copy(update={"state": "invalidated"})],
            public_summary="Sold NVDA.",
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

    assert attempt.status == "completed"
    assert conn.execute("SELECT ticker, side FROM order_intents").fetchall() == [("NVDA", "SELL")]
    conn.close()


@pytest.mark.parametrize("injected", [True, False])
def test_a_statement_committed_just_after_capture_samples_its_clock_binds_the_review(
    tmp_path: Path, injected: bool
) -> None:
    from app.schemas.public_authoring import ThesisReview
    from app.storage.public_records import save_thesis_review
    from tests.storage.test_holding_reviews import snapshot_at

    # Round 2 #60: Capture samples 17:01:00, then an operator invalidation stamped 17:01:00.010
    # is committed before the review is written.
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY)
    conn.commit()
    captured = WEDNESDAY_MIDDAY + timedelta(minutes=1)
    authored = False
    refreshes = 0

    def refresh() -> object:
        nonlocal refreshes
        refreshes += 1
        if refreshes > 1:
            return snapshot_at(conn, tmp_path, captured, {"NVDA": (0.1, 200, 230)})
        snapshot = snapshot_at(
            conn, tmp_path, WEDNESDAY_MIDDAY + timedelta(seconds=30), {"NVDA": (0.1, 200, 230)}
        )
        if injected:
            stated_at = captured + timedelta(milliseconds=10)
            save_thesis_review(
                conn,
                ThesisReview(
                    review_id="review_operator_invalidation",
                    mode="live",
                    account_id=ACCOUNT,
                    episode_id=episode,
                    ticker="NVDA",
                    reviewed_at=stated_at,
                    recorded_at=stated_at,
                    author="operator",
                    state="invalidated",
                    summary="The thesis broke.",
                    review_reasons=[],
                ),
            )
            conn.commit()
        return snapshot

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        nonlocal authored
        authored = True
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "AMD", "BUY", 0.05)],
            candidates_considered=[amd_clears_the_bar()],
            public_summary="Bought AMD.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: captured + timedelta(seconds=1 if authored else 0),
        log_root=tmp_path / "logs",
        snapshot_collector=refresh,
    )
    intents = conn.execute("SELECT ticker, side FROM order_intents").fetchall()

    if injected:
        assert (attempt.status, attempt.reason) == ("blocked", "snapshot_stale")
        assert intents == []
    else:
        assert attempt.status == "completed"
        assert intents == [("AMD", "BUY")]
    conn.close()


def test_a_statement_another_connection_commits_after_capture_binds_the_review(
    tmp_path: Path,
) -> None:
    from app.schemas.public_authoring import ThesisReview
    from app.storage.public_records import save_thesis_review
    from tests.storage.test_holding_reviews import snapshot_at

    # Round 2 #60, the original interleaving: Capture reads the account at 17:01, then, while
    # the review is written, another connection commits an operator invalidation stamped
    # 17:00:59.990, before Capture's observation but after its read.
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY)
    snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY + timedelta(seconds=30), {"NVDA": (0.1, 200, 230)})
    conn.commit()
    captured = WEDNESDAY_MIDDAY + timedelta(minutes=1)
    authored = False

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        nonlocal authored
        authored = True
        stated_at = captured - timedelta(milliseconds=10)
        other = sqlite3.connect(tmp_path / "boustrategy.db")
        save_thesis_review(
            other,
            ThesisReview(
                review_id="review_operator_invalidation",
                mode="live",
                account_id=ACCOUNT,
                episode_id=episode,
                ticker="NVDA",
                reviewed_at=stated_at,
                recorded_at=stated_at,
                author="operator",
                state="invalidated",
                summary="The thesis broke.",
                review_reasons=[],
            ),
        )
        other.commit()
        other.close()
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "AMD", "BUY", 0.05)],
            candidates_considered=[amd_clears_the_bar()],
            public_summary="Bought AMD.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: captured + timedelta(seconds=1 if authored else 0),
        log_root=tmp_path / "logs",
    )

    assert (attempt.status, attempt.reason) == ("blocked", "snapshot_stale")
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


@pytest.mark.parametrize("complete", [False, True])
def test_only_a_replacement_that_can_stand_sets_the_floor_a_sale_answers(
    tmp_path: Path, complete: bool
) -> None:
    from app.storage.holding_reviews import thesis_prices

    # Round 2 #61: NVDA at $230 under a stated $300-340 range and $160 floor. The replacement
    # keeps the range and lifts the floor to $240; without a summary it can't stand.
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path).model_copy(
        update={"prepared_at": WEDNESDAY_MIDDAY + timedelta(minutes=5)}
    )
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY, prices=(300, 340, 160))
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        replacement = complete_review(episode).model_copy(
            update={
                "realization_price_low": 300.0,
                "realization_price_high": 340.0,
                "invalidation_price": 240.0,
            }
        )
        return AuthoredOutput(
            decisions=[
                decision(namespace, "AMD", "BUY", 0.05).model_copy(
                    update={"regime_state": RegimeState.RED}
                ),
                decision(namespace, "NVDA", "SELL", 0.0),
            ],
            thesis_reviews=[
                replacement if complete else replacement.model_copy(update={"summary": ""})
            ],
            candidates_considered=[amd_clears_the_bar()],
            challenger_reviews=[
                AuthoredChallenger(
                    candidate="AMD",
                    incumbent="NVDA",
                    incumbent_episode_id=episode,
                    why_weakest="The weakest holding.",
                    verdict="swap",
                    reasoning="More upside at today's price.",
                )
            ],
            public_summary="Swapped NVDA for AMD.",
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
    stated = thesis_prices(
        conn, ACCOUNT, "codex", "NVDA", episode, WEDNESDAY_MIDDAY + timedelta(hours=1)
    )
    intents = conn.execute("SELECT ticker, side FROM order_intents").fetchall()

    # The complete replacement stands, so $230 breaches its $240 floor and NVDA must go; the
    # incomplete one never stood, so NVDA's sale only funded the rejected AMD purchase.
    assert attempt.status == "completed"
    assert ("AMD", "BUY", "policy_rejected") in _dispositions(conn)
    assert stated is not None
    if complete:
        assert intents == [("NVDA", "SELL")]
        assert stated["invalidation_price"] == 240.0
    else:
        assert intents == []
        assert stated["invalidation_price"] == 160.0
    conn.close()


@pytest.mark.parametrize("before_refresh", ["YELLOW", "GREEN"])
def test_a_regime_that_recovers_during_the_first_refresh_restores_the_hunt(
    tmp_path: Path, before_refresh: str
) -> None:
    from tests.storage.test_holding_reviews import snapshot_at

    # Round 2 #62: YELLOW when the review starts, GREEN once the account is refreshed; the
    # review owes the full three-candidate hunt and gets the ordinary timeout.
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    raw_regime(conn, before_refresh)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    swap = swap_author(
        episodes,
        [("AMD", "BUY", 0.03), ("MU", "SELL", 0.0)],
        [("AMD", "MU", episodes["MU"]["episode_id"])],
    )
    timeouts: list[float] = []

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        timeouts.append(kwargs["timeout_seconds"])
        output: AuthoredOutput = swap(prompt, **kwargs)
        return output.model_copy(
            update={
                "decisions": [
                    item.model_copy(
                        update={
                            "extraordinary_opportunity": True,
                            "extraordinary_justification": "A rare dislocation.",
                        }
                    )
                    if item.ticker == "AMD"
                    else item
                    for item in output.decisions
                ],
                "exposure_decision": AuthoredExposureDecision(action="hold", reasoning="Intact."),
            }
        )

    refreshes: list[object] = []

    def refresh() -> object:
        # Only the initial refresh sees a change; the one before submission finds the same account.
        if refreshes:
            return refreshes[0]
        raw_regime(conn, "GREEN")
        refreshes.append(
            snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY + timedelta(minutes=1), FULLY_INVESTED)
        )
        return refreshes[0]

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY + timedelta(minutes=2),
        log_root=tmp_path / "logs",
        snapshot_collector=refresh,
        hunt_minimum=3,
    )

    assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    assert timeouts and max(timeouts) <= 1800
    conn.close()


def test_an_add_below_its_holdings_weight_never_counts_as_a_reduction(tmp_path: Path) -> None:
    # Round 2 #63: GREEN, NVDA is 23% of the account, the review answers "reduce" with an NVDA
    # ADD to 10% and an AMD BUY; both orders would buy.
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                decision(namespace, "NVDA", "ADD", 0.10),
                decision(namespace, "AMD", "BUY", 0.05),
            ],
            thesis_reviews=[complete_review(episode)],
            candidates_considered=[amd_clears_the_bar()],
            exposure_decision=AuthoredExposureDecision(action="reduce", reasoning="Less beta."),
            public_summary="Reduced, by buying.",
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

    assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


def test_a_trim_above_its_holdings_weight_never_answers_a_required_exit(tmp_path: Path) -> None:
    from tests.reason.test_thesis_review_gate import _earlier_order

    # Round 2 #63, inverse: NVDA is invalidated at 23% and the only answer is a TRIM to 24%.
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    _earlier_order(conn, "d_avgo", "AVGO", "BUY", 0.03)
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=2)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "NVDA", "TRIM", 0.24)],
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"]).model_copy(
                    update={"state": "invalidated"}
                ),
                complete_review(episodes["MU"]["episode_id"], "MU", 73),
            ],
            public_summary="Trimmed NVDA.",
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

    assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
    assert conn.execute("SELECT COUNT(*) FROM order_intents WHERE ticker = 'NVDA'").fetchone() == (
        0,
    )
    conn.close()


@pytest.mark.parametrize("considered", ["HOLD", "ADD"])
def test_a_discarded_add_answers_no_earlier_holdback_for_authorization_or_closure(
    tmp_path: Path, considered: str
) -> None:
    # Round 2 #64: an earlier NVDA holdback; the pre-close review keeps NVDA, authors an NVDA
    # ADD with no public narrative (discarded) and a valid AMD BUY.
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, slot="preclose")
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    conn.execute(
        "INSERT INTO held_back_buys VALUES ('earlier_nvda', 'NVDA', ?, 'an earlier gap', ?, NULL)",
        (ACCOUNT, (WEDNESDAY_MIDDAY - timedelta(days=1)).isoformat()),
    )
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                decision(namespace, "AMD", "BUY", 0.05),
                decision(namespace, "NVDA", "ADD", 0.24).model_copy(
                    update={"public_narrative": None}
                ),
            ],
            thesis_reviews=[complete_review(episode)],
            candidates_considered=[amd_clears_the_bar(), candidate("NVDA", considered)],
            public_summary="Bought AMD.",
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

    # The discarded ADD answers nothing, so the open holdback is a gap and AMD waits beside it.
    assert attempt.status == "completed"
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    assert conn.execute(
        "SELECT decided_at FROM held_back_buys WHERE decision_id = 'earlier_nvda'"
    ).fetchone() == (None,)
    conn.close()


@pytest.mark.parametrize("invalidated", [True, False])
def test_another_profiles_snapshot_never_splits_the_current_holding_episode(
    tmp_path: Path, invalidated: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tests.storage.test_holding_reviews as holding_reviews
    from app.schemas.public_authoring import ThesisReview
    from app.storage.public_records import save_thesis_review
    from tests.storage.test_holding_reviews import snapshot_at

    # Round 2 #65: codex holds NVDA throughout; an operator may invalidate it at 17:00:05, and
    # an empty snapshot of another profile on the same account lands at 17:00:15.
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY)
    if invalidated:
        stated_at = WEDNESDAY_MIDDAY + timedelta(seconds=5)
        save_thesis_review(
            conn,
            ThesisReview(
                review_id="review_operator_invalidation",
                mode="live",
                account_id=ACCOUNT,
                episode_id=episode,
                ticker="NVDA",
                reviewed_at=stated_at,
                recorded_at=stated_at,
                author="operator",
                state="invalidated",
                summary="The thesis broke.",
                review_reasons=[],
            ),
        )
    conn.commit()
    with monkeypatch.context() as patched:
        patched.setattr(
            holding_reviews,
            "_profile",
            lambda: _profile().model_copy(update={"execution_profile_id": "other"}),
        )
        snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY + timedelta(seconds=15), {})
    snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY + timedelta(seconds=30), {"NVDA": (0.1, 200, 230)})

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "AMD", "BUY", 0.05)],
            thesis_reviews=[complete_review(episode)],
            candidates_considered=[amd_clears_the_bar()],
            public_summary="Bought AMD.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY + timedelta(minutes=1),
        log_root=tmp_path / "logs",
    )
    intents = conn.execute("SELECT ticker, side FROM order_intents").fetchall()
    agent_reviews = conn.execute(
        "SELECT episode_id FROM thesis_reviews WHERE json_extract(record_json, '$.author')='agent'"
    ).fetchall()

    if invalidated:
        assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
        assert intents == []
    else:
        assert attempt.status == "completed"
        assert intents == [("AMD", "BUY")]
        assert agent_reviews == [(episode,)]
    current = live_holding_episodes(
        conn, ACCOUNT, WEDNESDAY_MIDDAY + timedelta(seconds=30), "codex"
    )
    assert current["NVDA"]["episode_id"] == episode
    conn.close()


@pytest.mark.parametrize("instant", ["later", "same"])
@pytest.mark.parametrize(
    "author",
    [
        "agent_attempt",
        "agent_reasoning_run",
        "operator",
    ],
)
def test_an_agents_invalidation_binds_only_its_own_profile_and_an_operators_binds_every_one(
    tmp_path: Path, author: str, instant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tests.storage.test_holding_reviews as holding_reviews
    from app.schemas.public_authoring import ThesisReview
    from app.storage.holding_reviews import holdings_due
    from app.storage.public_records import save_thesis_review
    from app.storage.records import save_live_portfolio_snapshot
    from app.storage.runtime import claim
    from tests.storage.test_holding_reviews import snapshot_at

    # Round 2 #65 and design rounds 4-5: codex first sees NVDA at 17:00, and another profile
    # either a second later or at the same instant (a snapshot without a reporting valuation),
    # when the two episodes share one name. Maintainer decision 8: an agent's invalidation,
    # linked through its attempt or only its reasoning run, binds its own run's profile; an
    # operator's binds every profile holding NVDA.
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    codex = get_live_portfolio_snapshot(
        conn,
        conn.execute(
            "SELECT portfolio_snapshot_id FROM live_portfolio_snapshots "
            "WHERE execution_profile_id='codex'"
        ).fetchone()[0],
    )
    assert codex is not None
    other_profile = _profile().model_copy(update={"execution_profile_id": "other"})
    if instant == "same":
        other = codex.model_copy(
            update={
                "portfolio_snapshot_id": "snapshot_other_same_instant",
                "execution_profile_id": "other",
                "reporting": None,
            }
        )
        save_live_portfolio_snapshot(conn, other, other_profile)
    else:
        with monkeypatch.context() as patched:
            patched.setattr(holding_reviews, "_profile", lambda: other_profile)
            other = snapshot_at(
                conn, tmp_path, WEDNESDAY_MIDDAY + timedelta(seconds=1), {"NVDA": (0.1, 200, 230)}
            )
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    stated_at = WEDNESDAY_MIDDAY + timedelta(minutes=1)
    attempt = (
        claim(conn, run.run_id, "review-model", stated_at) if author == "agent_attempt" else None
    )
    save_thesis_review(
        conn,
        ThesisReview(
            review_id="review_invalidation",
            mode="live",
            account_id=ACCOUNT,
            episode_id=episode,
            ticker="NVDA",
            reviewed_at=stated_at,
            recorded_at=stated_at,
            author="operator" if author == "operator" else "agent",
            state="invalidated",
            summary="The thesis broke.",
            review_reasons=[],
            reasoning_run_id=None if author == "operator" else run.reasoning_run_id,
            runtime_attempt_id=attempt.attempt_id if attempt else None,
        ),
    )
    conn.commit()

    def invalidated(snapshot: Any) -> bool:
        return any(
            "invalidated_without_exit" in holding["reasons"]
            for holding in holdings_due(conn, snapshot, stated_at + timedelta(minutes=1))
            if holding["ticker"] == "NVDA"
        )

    assert invalidated(codex)
    assert invalidated(other) == (author == "operator")
    conn.close()


def test_an_agent_review_of_another_profiles_episode_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tests.storage.test_holding_reviews as holding_reviews
    from app.schemas.public_authoring import ThesisReview
    from app.storage.public_records import save_thesis_review
    from app.storage.runtime import claim
    from tests.storage.test_holding_reviews import snapshot_at

    # Maintainer decision 8: codex has held NVDA since 17:00 and another profile since 17:00:01.
    # A review from codex's run may name only codex's episode.
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    with monkeypatch.context() as patched:
        patched.setattr(
            holding_reviews,
            "_profile",
            lambda: _profile().model_copy(update={"execution_profile_id": "other"}),
        )
        snapshot_at(
            conn, tmp_path, WEDNESDAY_MIDDAY + timedelta(seconds=1), {"NVDA": (0.1, 200, 230)}
        )
    stated_at = WEDNESDAY_MIDDAY + timedelta(minutes=1)
    attempt = claim(conn, run.run_id, "review-model", stated_at)

    def agent_review(episode_id: str) -> ThesisReview:
        return ThesisReview(
            review_id="review_" + episode_id[-8:],
            mode="live",
            account_id=ACCOUNT,
            episode_id=episode_id,
            ticker="NVDA",
            reviewed_at=stated_at,
            recorded_at=stated_at,
            author="agent",
            state="intact",
            summary="Still holds.",
            review_reasons=[],
            reasoning_run_id=run.reasoning_run_id,
            runtime_attempt_id=attempt.attempt_id,
        )

    others = live_holding_episodes(conn, ACCOUNT, stated_at, "other")["NVDA"]["episode_id"]
    own = live_holding_episodes(conn, ACCOUNT, stated_at, "codex")["NVDA"]["episode_id"]

    with pytest.raises(ValueError, match="episode"):
        save_thesis_review(conn, agent_review(others))
    save_thesis_review(conn, agent_review(own))
    conn.close()


def _sale(
    conn: sqlite3.Connection,
    decision_id: str,
    decision: str,
    target: float,
    at: Any,
    broker_status: str | None = None,
) -> None:
    """An earlier NVDA sale or trim intent, and its broker order when one was placed."""
    conn.execute(
        "INSERT INTO decision_records (decision_id, created_at, ticker, decision, record_json) "
        "VALUES (?, ?, 'NVDA', ?, ?)",
        (
            decision_id,
            at.isoformat(),
            decision,
            json.dumps({"primary_theme_id": "ai_semiconductors", "final_target_weight": target}),
        ),
    )
    conn.execute(
        "INSERT INTO order_intents (order_intent_id, decision_id, created_at, ticker, side, "
        "execution_mode, execution_profile_id, intent_json) "
        "VALUES (?, ?, ?, 'NVDA', 'SELL', 'LIVE', 'codex', '{}')",
        ("oi_" + decision_id, decision_id, at.isoformat()),
    )
    if broker_status is not None:
        conn.execute(
            "INSERT INTO broker_execution_records (broker_execution_record_id, order_intent_id, "
            "execution_packet_id, execution_profile_id, account_alias, submitted_at, ticker, "
            "side, status, broker_order_id, record_json) VALUES "
            "(?, ?, ?, 'codex', 'codex-agentic', ?, 'NVDA', 'SELL', 'SUBMITTED', ?, '{}')",
            (
                "ber_" + decision_id,
                "oi_" + decision_id,
                "ep_" + decision_id,
                at.isoformat(),
                "rh-" + decision_id,
            ),
        )
        conn.execute(
            "INSERT INTO broker_execution_events (broker_event_id, broker_execution_record_id, "
            "order_intent_id, execution_packet_id, execution_profile_id, status, occurred_at, "
            "detail, event_json) VALUES (?, ?, ?, ?, 'codex', ?, ?, '', '{}')",
            (
                "bev_" + decision_id,
                "ber_" + decision_id,
                "oi_" + decision_id,
                "ep_" + decision_id,
                broker_status,
                at.isoformat(),
            ),
        )


@pytest.mark.parametrize("challenged", [True, False])
def test_an_earlier_pending_sale_answers_the_invalidation_and_no_purchase_reuses_its_holding(
    tmp_path: Path, challenged: bool
) -> None:
    from tests.reason.test_thesis_review_gate import _earlier_order
    from tests.storage.test_holding_reviews import snapshot_at

    # Round 2 #66: held since 15:00; $4 of cash; at 16:00 an earlier review paired an AVGO
    # purchase of $5 with an NVDA sale, both still pending. This review invalidates NVDA,
    # authors an NVDA SELL, and may challenge NVDA with AMD.
    conn = connect(tmp_path / "boustrategy.db")
    snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY - timedelta(hours=2), FULLY_INVESTED)
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    _earlier_order(conn, "d_avgo", "AVGO", "BUY", 0.05)
    _sale(conn, "d_sell", "SELL", 0.0, WEDNESDAY_MIDDAY - timedelta(hours=1))
    conn.execute(
        "INSERT INTO swap_pairs (buy_decision_id, sell_decision_id, created_at, required_exit) "
        "VALUES ('d_avgo', 'd_sell', ?, 0)",
        ((WEDNESDAY_MIDDAY - timedelta(hours=1)).isoformat(),),
    )
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=2)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        sale = decision(namespace, "NVDA", "SELL", 0.0)
        return AuthoredOutput(
            decisions=[sale, decision(namespace, "AMD", "BUY", 0.05)] if challenged else [sale],
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"]).model_copy(
                    update={"state": "invalidated"}
                ),
                complete_review(episodes["MU"]["episode_id"], "MU", 73),
            ],
            challenger_reviews=[
                AuthoredChallenger(
                    candidate="AMD",
                    incumbent="NVDA",
                    incumbent_episode_id=episodes["NVDA"]["episode_id"],
                    why_weakest="Lowest conviction.",
                    verdict="swap",
                    reasoning="More upside.",
                )
            ]
            if challenged
            else [],
            candidates_considered=[amd_clears_the_bar()] if challenged else [],
            public_summary="Sold NVDA.",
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

    # The pending NVDA sale already answers the invalidation (decisions 6 and 9), so the new
    # SELL is suppressed (decision 10); AMD can't take a holding the AVGO pair owns.
    assert attempt.status == "completed"
    assert (
        conn.execute(
            "SELECT ticker, side FROM order_intents WHERE order_intent_id NOT IN "
            "('oi_d_avgo', 'oi_d_sell')"
        ).fetchall()
        == []
    )
    assert conn.execute(
        "SELECT COUNT(*) FROM thesis_reviews WHERE episode_id = ?",
        (episodes["NVDA"]["episode_id"],),
    ).fetchone() == (1,)
    conn.close()


def test_a_required_exit_still_goes_when_the_purchase_it_would_have_funded_is_rejected(
    tmp_path: Path,
) -> None:
    # Round 2 #66, required-exit control: NVDA is invalidated with no earlier sale; AMD
    # challenges NVDA and is rejected for its regime, so it funds nothing.
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=2)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                decision(namespace, "NVDA", "SELL", 0.0),
                decision(namespace, "AMD", "BUY", 0.05).model_copy(
                    update={"regime_state": RegimeState.RED}
                ),
            ],
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"]).model_copy(
                    update={"state": "invalidated"}
                ),
                complete_review(episodes["MU"]["episode_id"], "MU", 73),
            ],
            challenger_reviews=[
                AuthoredChallenger(
                    candidate="AMD",
                    incumbent="NVDA",
                    incumbent_episode_id=episodes["NVDA"]["episode_id"],
                    why_weakest="Lowest conviction.",
                    verdict="swap",
                    reasoning="More upside.",
                )
            ],
            candidates_considered=[amd_clears_the_bar()],
            public_summary="Sold NVDA.",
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

    assert attempt.status == "completed"
    assert ("AMD", "BUY", "policy_rejected") in _dispositions(conn)
    assert conn.execute("SELECT ticker, side FROM order_intents").fetchall() == [("NVDA", "SELL")]
    conn.close()


@pytest.mark.parametrize(
    "earlier",
    [
        "pending_in_its_own_session",
        "open_broker_order_from_an_earlier_session",
        "sale_of_an_earlier_episode",
        "canceled_order",
        "expired_unsubmitted_intent",
        "order_of_unknown_state",
    ],
)
def test_an_earlier_sale_answers_a_later_invalidation_only_while_it_is_known_to_be_open(
    tmp_path: Path, earlier: str
) -> None:
    from tests.storage.test_holding_reviews import snapshot_at

    # Maintainer decisions 6 and 9: NVDA has been held since yesterday; an earlier NVDA sale
    # exists in some state when this review invalidates NVDA and buys AMD with free cash.
    conn = connect(tmp_path / "boustrategy.db")
    yesterday = WEDNESDAY_MIDDAY - timedelta(days=1)
    snapshot_at(conn, tmp_path, yesterday - timedelta(hours=1), {"NVDA": (0.1, 200, 230)})
    if earlier == "sale_of_an_earlier_episode":
        _sale(conn, "d_sell", "SELL", 0.0, WEDNESDAY_MIDDAY - timedelta(hours=2))
        snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY - timedelta(minutes=90), {})
    elif earlier == "pending_in_its_own_session":
        _sale(conn, "d_sell", "SELL", 0.0, WEDNESDAY_MIDDAY - timedelta(hours=1))
    elif earlier == "open_broker_order_from_an_earlier_session":
        _sale(conn, "d_sell", "SELL", 0.0, yesterday, broker_status="SUBMITTED")
    elif earlier == "canceled_order":
        _sale(conn, "d_sell", "SELL", 0.0, WEDNESDAY_MIDDAY - timedelta(hours=1), "CANCELED")
    elif earlier == "expired_unsubmitted_intent":
        _sale(conn, "d_sell", "SELL", 0.0, yesterday)
    else:
        _sale(conn, "d_sell", "SELL", 0.0, yesterday, broker_status="REVIEWED")
    conn.commit()
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "AMD", "BUY", 0.05)],
            thesis_reviews=[complete_review(episode).model_copy(update={"state": "invalidated"})],
            candidates_considered=[amd_clears_the_bar()],
            public_summary="NVDA's thesis broke; its sale is already open. Bought AMD.",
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
    new = conn.execute(
        "SELECT ticker, side FROM order_intents WHERE order_intent_id != 'oi_d_sell' "
        "ORDER BY ticker"
    ).fetchall()

    if earlier in {"pending_in_its_own_session", "open_broker_order_from_an_earlier_session"}:
        assert attempt.status == "completed"
        assert new == [("AMD", "BUY")]
    else:
        assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
        assert new == []
    conn.close()


@pytest.mark.parametrize(
    ("earlier", "state", "same_episode"),
    [
        ("pending_in_its_own_session", "pending", True),
        ("open_broker_order_from_an_earlier_session", "open", True),
        ("sale_of_an_earlier_episode", "pending", False),
        ("canceled_order", "none", True),
        ("expired_unsubmitted_intent", "none", True),
        ("order_of_unknown_state", "none", True),
    ],
)
def test_the_observed_account_records_each_earlier_sale_with_its_episode_and_state(
    tmp_path: Path, earlier: str, state: str, same_episode: bool
) -> None:
    from app.reason.worker import account_facts
    from tests.storage.test_holding_reviews import snapshot_at

    # Maintainer decision 9, read where authorization reads it: the same earlier NVDA sales as
    # the matrix above, observed at 17:00.
    conn = connect(tmp_path / "boustrategy.db")
    yesterday = WEDNESDAY_MIDDAY - timedelta(days=1)
    snapshot_at(conn, tmp_path, yesterday - timedelta(hours=1), {"NVDA": (0.1, 200, 230)})
    if earlier == "sale_of_an_earlier_episode":
        _sale(conn, "d_sell", "SELL", 0.0, WEDNESDAY_MIDDAY - timedelta(hours=2))
        snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY - timedelta(minutes=90), {})
    elif earlier == "pending_in_its_own_session":
        _sale(conn, "d_sell", "SELL", 0.0, WEDNESDAY_MIDDAY - timedelta(hours=1))
    elif earlier == "open_broker_order_from_an_earlier_session":
        _sale(conn, "d_sell", "SELL", 0.0, yesterday, broker_status="SUBMITTED")
    elif earlier == "canceled_order":
        _sale(conn, "d_sell", "SELL", 0.0, WEDNESDAY_MIDDAY - timedelta(hours=1), "CANCELED")
    elif earlier == "expired_unsubmitted_intent":
        _sale(conn, "d_sell", "SELL", 0.0, yesterday)
    else:
        _sale(conn, "d_sell", "SELL", 0.0, yesterday, broker_status="REVIEWED")
    conn.commit()
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    conn.commit()

    facts = account_facts(conn, run, lambda: WEDNESDAY_MIDDAY)

    (sale,) = facts.sales
    assert (sale.decision_id, sale.state, sale.outright) == ("d_sell", state, True)
    assert (sale.episode_id == facts.holdings["NVDA"].episode_id) is same_episode
    assert not conn.in_transaction
    conn.close()


def test_an_earlier_open_trim_never_answers_a_breach_that_came_after_it(tmp_path: Path) -> None:
    from tests.storage.test_holding_reviews import snapshot_at

    # Maintainer decision 9: NVDA's floor is $240; at 16:00, still at $250, an earlier review
    # trimmed it, and that trim is still pending when NVDA trades at $230 at 17:00.
    conn = connect(tmp_path / "boustrategy.db")
    snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY - timedelta(hours=3), {"NVDA": (0.1, 200, 250)})
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY - timedelta(hours=3))["NVDA"][
        "episode_id"
    ]
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY - timedelta(hours=3), prices=(300, 340, 240))
    snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY - timedelta(hours=1), {"NVDA": (0.1, 200, 250)})
    _sale(conn, "d_trim", "TRIM", 0.05, WEDNESDAY_MIDDAY - timedelta(hours=1))
    conn.commit()
    run = live_review(conn, tmp_path)
    save_run(conn, run)

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "AMD", "BUY", 0.05)],
            thesis_reviews=[
                complete_review(episode).model_copy(
                    update={
                        "realization_price_low": 300.0,
                        "realization_price_high": 340.0,
                        "invalidation_price": 240.0,
                    }
                )
            ],
            candidates_considered=[amd_clears_the_bar()],
            public_summary="Bought AMD.",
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

    assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
    assert conn.execute(
        "SELECT COUNT(*) FROM order_intents WHERE order_intent_id != 'oi_d_trim'"
    ).fetchone() == (0,)
    conn.close()


@pytest.mark.parametrize(
    ("resold", "broker_status"),
    [
        (True, None),
        (False, None),
        (False, "CANCELED"),
    ],
)
def test_an_earlier_open_outright_sale_answers_a_breach_that_came_after_it(
    tmp_path: Path, resold: bool, broker_status: str | None
) -> None:
    from tests.storage.test_holding_reviews import snapshot_at

    # Maintainer decision 12: as above, but the earlier sale sells all of NVDA and is still
    # pending when NVDA trades at $230. It answers the breach, so a purchase may go, and a
    # second NVDA sale authored now is suppressed. A canceled one answers nothing.
    conn = connect(tmp_path / "boustrategy.db")
    snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY - timedelta(hours=3), {"NVDA": (0.1, 200, 250)})
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY - timedelta(hours=3))["NVDA"][
        "episode_id"
    ]
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY - timedelta(hours=3), prices=(300, 340, 240))
    snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY - timedelta(hours=1), {"NVDA": (0.1, 200, 250)})
    _sale(conn, "d_exit", "SELL", 0.0, WEDNESDAY_MIDDAY - timedelta(hours=1), broker_status)
    conn.commit()
    run = live_review(conn, tmp_path)
    save_run(conn, run)

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "NVDA", "SELL", 0.0)]
            if resold
            else [decision(namespace, "AMD", "BUY", 0.05)],
            thesis_reviews=[
                complete_review(episode).model_copy(
                    update={
                        "realization_price_low": 300.0,
                        "realization_price_high": 340.0,
                        "invalidation_price": 240.0,
                    }
                )
            ],
            candidates_considered=[] if resold else [amd_clears_the_bar()],
            public_summary="Sold NVDA." if resold else "Bought AMD.",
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

    new_intents = conn.execute(
        "SELECT ticker, side FROM order_intents WHERE order_intent_id != 'oi_d_exit'"
    ).fetchall()
    if broker_status == "CANCELED":
        assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
        assert new_intents == []
    else:
        assert (attempt.status, attempt.reason) == ("completed", None)
        assert new_intents == ([] if resold else [("AMD", "BUY")])
    conn.close()


@pytest.mark.parametrize(
    "case",
    ["repeat", "omit", "future", "filled", "drift", "deficit", "fill", "old", "cancel"],
)
def test_implementation_round_1_reproductions(
    tmp_path: Path, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.reason.worker as worker
    from app.reason.worker import account_facts
    from tests.reason.test_thesis_review_gate import _earlier_order
    from tests.storage.test_holding_reviews import snapshot_at

    # Astra's 049b implementation round 1 (I1-I8, I10). NVDA's floor is $240 and it trades at
    # $230, or the account holds NVDA and MU with $4 of cash and an earlier AVGO purchase open.
    # - repeat: an earlier pending outright NVDA SELL answers the breach; the review restates
    #   the range and sells NVDA again (I5, I10).
    # - omit: as repeat, but with no thesis review (I4).
    # - future: the only NVDA SELL is dated an hour after the review (I3).
    # - filled: the outright SELL filled before NVDA crossed its floor (I6).
    # - drift: a later snapshot, with MU added and no cash, becomes current just after Bind (I1).
    # - deficit: the open AVGO purchase alone needs $6; AMD is fully funded by NVDA's required
    #   exit (I7).
    # - fill: the $3 AVGO purchase filled a second after the latest snapshot; AMD needs $2
    #   beyond NVDA's required exit (I8).
    # - old, cancel: the AVGO purchase is paired with an NVDA sale of a closed episode, or one
    #   that was canceled; AMD swaps against a partial MU sale (I2).
    conn = connect(tmp_path / "boustrategy.db")
    hour = timedelta(hours=1)
    later = WEDNESDAY_MIDDAY + timedelta(seconds=1)
    cash = case in {"deficit", "fill", "old", "cancel"}
    snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY - 3 * hour, {"NVDA": (0.1, 200, 250)})
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY, "codex")["NVDA"]["episode_id"]
    if not cash:
        review(conn, episode, "NVDA", WEDNESDAY_MIDDAY - 3 * hour, prices=(300, 340, 240))
        _sale(
            conn,
            "s",
            "SELL",
            0.0,
            WEDNESDAY_MIDDAY + hour if case == "future" else WEDNESDAY_MIDDAY - hour,
            "FILLED" if case == "filled" else None,
        )
    else:
        _earlier_order(conn, "a", "AVGO", "BUY", 0.06 if case == "deficit" else 0.03)
    if case in {"old", "cancel"}:
        _sale(
            conn,
            "s",
            "SELL",
            0.0,
            WEDNESDAY_MIDDAY - hour,
            "CANCELED" if case == "cancel" else None,
        )
        conn.execute(
            "INSERT INTO swap_pairs (buy_decision_id, sell_decision_id, created_at, "
            "required_exit) VALUES ('a', 's', ?, 0)",
            ((WEDNESDAY_MIDDAY - hour).isoformat(),),
        )
        if case == "old":
            snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY - hour / 2, {})
    conn.commit()
    run = live_review(conn, tmp_path, FULLY_INVESTED if cash else None)
    save_run(conn, run)
    now = WEDNESDAY_MIDDAY
    if case == "drift":
        snapshot_at(conn, tmp_path, later, {"NVDA": (0.1, 200, 230), "MU": (1, 75, 75)})
        observe = worker.account_facts
        observations = 0

        def observe_then_advance(*args: Any, **kwargs: Any) -> Any:
            # The second observation is Bind's; the later snapshot becomes current right after.
            nonlocal now, observations
            facts = observe(*args, **kwargs)
            observations += 1
            if observations == 2:
                now = later
            return facts

        monkeypatch.setattr(worker, "account_facts", observe_then_advance)
    if case == "fill":
        now = later
        conn.execute(
            "INSERT INTO broker_execution_records VALUES ('r', 'oi_a', 'ep', 'codex', "
            "'codex-agentic', ?, 'AVGO', 'BUY', 'SUBMITTED', 'rh', '{}')",
            ((WEDNESDAY_MIDDAY - hour).isoformat(),),
        )
        conn.execute(
            "INSERT INTO broker_execution_events VALUES ('b', 'r', 'oi_a', 'ep', 'codex', "
            "'FILLED', ?, '', '{}')",
            (later.isoformat(),),
        )
        conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=2)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY, "codex")
        if case in {"old", "cancel"}:
            swapped: AuthoredOutput = swap_author(
                episodes,
                [("AMD", "BUY", 0.05), ("MU", "SELL", 0.70)],
                [("AMD", "MU", episodes["MU"]["episode_id"])],
            )(prompt, **kwargs)
            return swapped
        if cash:
            swapped = swap_author(
                episodes,
                [("AMD", "BUY", 0.05), ("NVDA", "SELL", 0.20 if case == "fill" else 0.0)],
                [("AMD", "NVDA", episodes["NVDA"]["episode_id"])],
            )(prompt, **kwargs)
            swapped.thesis_reviews[0] = swapped.thesis_reviews[0].model_copy(
                update={"state": "invalidated"}
            )
            return swapped
        sells = case in {"repeat", "omit"}
        return AuthoredOutput(
            decisions=[
                decision(namespace, "NVDA", "SELL", 0.0)
                if sells
                else decision(namespace, "AMD", "BUY", 0.05)
            ],
            candidates_considered=[] if sells else [amd_clears_the_bar()],
            thesis_reviews=[
                complete_review(episode).model_copy(
                    update={
                        "realization_price_low": 300.0,
                        "realization_price_high": 340.0,
                        "invalidation_price": 240.0,
                    }
                )
            ]
            if case in {"repeat", "drift"}
            else [],
            public_summary="Reviewed NVDA.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: now,
        log_root=tmp_path / "logs",
    )
    new = conn.execute(
        "SELECT ticker, side FROM order_intents WHERE decision_id NOT IN ('a', 's') ORDER BY ticker"
    ).fetchall()

    expected: dict[str, tuple[tuple[str, str | None], list[tuple[str, str]]]] = {
        "repeat": (("completed", None), []),
        "omit": (("completed", None), []),
        "future": (("failed", "insufficient_research"), []),
        "filled": (("failed", "insufficient_research"), []),
        "drift": (("blocked", "snapshot_stale"), []),
        "deficit": (("completed", None), [("NVDA", "SELL")]),
        "fill": (("completed", None), [("NVDA", "SELL")]),
        "old": (("completed", None), []),
        "cancel": (("completed", None), []),
    }
    assert ((attempt.status, attempt.reason), new) == expected[case]
    if case == "repeat":
        observed = account_facts(conn, run, lambda: WEDNESDAY_MIDDAY)
        assert [holding["reasons"] for holding in observed.due] == []
        (ledger,) = conn.execute("SELECT ledger_json FROM review_ledgers").fetchone()
        answered = json.loads(ledger)["answered_by_earlier_sale"]
        assert [(item["ticker"], item["cause"], item["answered_by"]) for item in answered] == [
            ("NVDA", "breach", "oi_s")
        ]
    conn.close()


@pytest.mark.parametrize(
    "case",
    [
        "invalid",
        "broker",
        "new",
        "trim",
        "control",
        "short-now",
        "short-future",
        "cancel",
        "old",
    ],
)
def test_implementation_round_2_reproductions(
    tmp_path: Path, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.reason.worker as worker
    from app.reason.worker import account_facts
    from app.schemas.order_intent import ExecutionMode
    from app.state.pipeline import process_decision
    from tests.storage.test_holding_reviews import decided_order, snapshot_at
    from tests.storage.test_short_watchlist import short_call

    # Astra's 049b implementation round 2 (R2-1 to R2-7). NVDA is held from three hours before
    # the review, with an earlier NVDA sale or trim two hours before it.
    # - invalid: an operator invalidation answered by a pending SELL; the review sells again
    #   (R2-3).
    # - broker: the pending SELL's broker submission is dated an hour after the review (R2-5).
    # - new: NVDA at $230 was above its $200 floor when the trim was made; a $240 floor stated
    #   an hour before the review creates the breach after it (R2-2).
    # - trim: a pending trim made after NVDA fell below its $240 floor answers the breach; the
    #   review restates the unchanged range and sells again (R2-4). control: the same without
    #   the restatement.
    # - short-now, short-future: a TSLA short call due today, and the same with a removal
    #   dated tomorrow (R2-6).
    # - cancel: the trim's stored cancellation becomes current just after Bind (R2-7).
    # - old: a pending outright SELL of an episode that closed; an earlier ADD reopened NVDA,
    #   which now trades above its range (R2-1).
    conn = connect(tmp_path / "boustrategy.db")
    hour = timedelta(hours=1)
    later = WEDNESDAY_MIDDAY + timedelta(seconds=1)
    low = case in {"trim", "new", "control", "cancel"}
    snapshot_at(
        conn, tmp_path, WEDNESDAY_MIDDAY - 3 * hour, {"NVDA": (0.1, 200, 230 if low else 250)}
    )
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY, "codex")["NVDA"]["episode_id"]
    invalid = case == "invalid"
    review(
        conn,
        episode,
        "NVDA",
        WEDNESDAY_MIDDAY - 3 * hour,
        state="invalidated" if invalid else "intact",
        prices=(300, 340, 200 if invalid or case == "new" else 240),
    )
    _sale(
        conn,
        "s",
        "TRIM" if low else "SELL",
        0.15 if low else 0.0,
        WEDNESDAY_MIDDAY - 2 * hour,
        "SUBMITTED" if case == "broker" else None,
    )
    if case == "broker":
        conn.execute(
            "UPDATE broker_execution_records SET submitted_at=?",
            ((WEDNESDAY_MIDDAY + hour).isoformat(),),
        )
        conn.execute(
            "UPDATE broker_execution_events SET occurred_at=?",
            ((WEDNESDAY_MIDDAY + hour).isoformat(),),
        )
    if case == "new":
        review(conn, episode, "NVDA", WEDNESDAY_MIDDAY - hour, prices=(300, 340, 240))
    if case == "cancel":
        conn.execute(
            "INSERT INTO broker_execution_records VALUES ('r', 'oi_s', 'ep', 'codex', "
            "'codex-agentic', ?, 'NVDA', 'SELL', 'SUBMITTED', 'rh', '{}')",
            ((WEDNESDAY_MIDDAY - hour).isoformat(),),
        )
        for status, at in [("SUBMITTED", WEDNESDAY_MIDDAY - hour), ("CANCELED", later)]:
            conn.execute(
                "INSERT INTO broker_execution_events VALUES "
                "(?, 'r', 'oi_s', 'ep', 'codex', ?, ?, '', '{}')",
                (status, status, at.isoformat()),
            )
    if case.startswith("short"):
        for day, side in [(21, "SHORT_WATCHLIST"), (24, "SHORT_WATCHLIST_REMOVE")][
            : 2 if case == "short-future" else 1
        ]:
            call = short_call("id" + str(day), side, day, 120.0, ticker="TSLA")
            if day == 21:
                call["short_removal_conditions"]["review_by"] = "2026-09-23"
            process_decision(
                conn,
                call,
                received_at=call["created_at"],
                execution_mode=ExecutionMode.LIVE,
                execution_profile_id="codex",
            )
    if case == "old":
        decided_order(conn, "add", "ADD", WEDNESDAY_MIDDAY - 2.5 * hour, low=180, target=0.23)
        conn.execute(
            "UPDATE broker_execution_events SET occurred_at=? WHERE order_intent_id='add'",
            ((WEDNESDAY_MIDDAY - hour).isoformat(),),
        )
        snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY - 1.5 * hour, {})
        snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY - hour / 2, {"NVDA": (0.1, 200, 210)})
        episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY, "codex")["NVDA"][
            "episode_id"
        ]
        review(conn, episode, "NVDA", WEDNESDAY_MIDDAY - hour / 2, prices=(180, 220, 1))
    conn.commit()
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    now = WEDNESDAY_MIDDAY
    buys = case in {"new", "cancel", "old"} or case.startswith("short")

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                decision(namespace, "AMD", "BUY", 0.05)
                if buys
                else decision(namespace, "NVDA", "SELL", 0.0)
            ],
            candidates_considered=[amd_clears_the_bar()] if buys else [],
            thesis_reviews=[
                complete_review(episode).model_copy(
                    update={
                        "realization_price_low": 300.0,
                        "realization_price_high": 340.0,
                        "invalidation_price": 240.0,
                    }
                )
            ]
            if case == "trim"
            else [],
            public_summary="Reviewed.",
        )

    if case == "cancel":
        observe = worker.account_facts

        def observe_then_advance(*args: Any, **kwargs: Any) -> Any:
            # Bind observes inside its write transaction; the cancellation is current after it.
            nonlocal now
            facts = observe(*args, **kwargs)
            if args[0].in_transaction:
                now = later
            return facts

        monkeypatch.setattr(worker, "account_facts", observe_then_advance)

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: now,
        log_root=tmp_path / "logs",
    )

    new = conn.execute(
        "SELECT ticker, side FROM order_intents WHERE decision_id NOT IN ('s', 'add') "
        "ORDER BY ticker"
    ).fetchall()
    research = ("failed", "insufficient_research")
    expected: dict[str, tuple[str, str | None]] = {
        "invalid": ("completed", None),
        "broker": ("completed", None),
        "new": research,
        "trim": ("completed", None),
        "control": ("completed", None),
        "short-now": research,
        "short-future": research,
        "cancel": ("blocked", "snapshot_stale"),
        "old": research,
    }
    assert ((attempt.status, attempt.reason), new) == (expected[case], [])
    if case == "cancel":
        assert [holding["reasons"] for holding in account_facts(conn, run, lambda: later).due] == [
            ["below_invalidation_price"]
        ]
    conn.close()


def test_a_working_sale_answers_a_breach_ahead_of_a_filled_one(tmp_path: Path) -> None:
    from tests.storage.test_holding_reviews import snapshot_at

    # NVDA fell below its $240 floor; a trim filled, then a second trim was left pending when
    # the broker session failed. A further NVDA sale is redundant while that one is working.
    conn = connect(tmp_path / "boustrategy.db")
    hour = timedelta(hours=1)
    snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY - 3 * hour, {"NVDA": (0.1, 200, 230)})
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY, "codex")["NVDA"]["episode_id"]
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY - 3 * hour, prices=(300, 340, 240))
    _sale(conn, "filled", "TRIM", 0.15, WEDNESDAY_MIDDAY - 2 * hour, "FILLED")
    _sale(conn, "working", "TRIM", 0.1, WEDNESDAY_MIDDAY - hour)
    conn.commit()
    run = live_review(conn, tmp_path)
    save_run(conn, run)

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "NVDA", "SELL", 0.0)],
            public_summary="Sold NVDA.",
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

    new = conn.execute(
        "SELECT ticker FROM order_intents WHERE decision_id NOT IN ('filled', 'working')"
    ).fetchall()
    (ledger,) = conn.execute("SELECT ledger_json FROM review_ledgers").fetchone()
    answered = json.loads(ledger)["answered_by_earlier_sale"]
    assert (attempt.status, new) == ("completed", [])
    assert [(item["cause"], item["answered_by"]) for item in answered] == [("breach", "oi_working")]
    conn.close()


@pytest.mark.parametrize("prior", ["intact", "invalidated"])
def test_a_filled_trim_never_answers_a_fresh_invalidation(
    tmp_path: Path, prior: Literal["intact", "invalidated"]
) -> None:
    from tests.storage.test_holding_reviews import snapshot_at

    # Astra's 049b implementation round 3 (R3-1). A morning review judged NVDA intact or
    # invalidated and its trim filled; the midday review invalidates NVDA again, sells nothing
    # and buys AMD. The filled trim answered the morning, not this new invalidation.
    conn = connect(tmp_path / "boustrategy.db")
    hour = timedelta(hours=1)
    snapshot_at(conn, tmp_path, WEDNESDAY_MIDDAY - 3 * hour, {"NVDA": (0.08, 200, 230)})
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY, "codex")["NVDA"]["episode_id"]
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY - 2 * hour, state=prior, prices=(299, 345, 161))
    _sale(conn, "trim", "TRIM", 0.115, WEDNESDAY_MIDDAY - hour, "FILLED")
    run = live_review(conn, tmp_path, {"NVDA": (0.05, 200, 230)})
    save_run(conn, run)

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=4)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "AMD", "BUY", 0.05)],
            candidates_considered=[amd_clears_the_bar(), candidate("TSM"), candidate("AVGO")],
            thesis_reviews=[
                complete_review(episode).model_copy(
                    update={"state": "invalidated", "summary": "The thesis has broken."}
                )
            ],
            public_summary="Bought AMD.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=author,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
        hunt_minimum=3,
    )

    new = conn.execute("SELECT ticker FROM order_intents WHERE decision_id != 'trim'").fetchall()
    assert ((attempt.status, attempt.reason), new) == (("failed", "insufficient_research"), [])
    conn.close()
