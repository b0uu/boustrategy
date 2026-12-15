import json
import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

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
    assert crisis.status == "no_action"
    assert "The account refresh failed" in prompts[-1]
    assert conn.execute("SELECT COUNT(*) FROM decision_records").fetchone()[0] == 0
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


@pytest.mark.xfail(strict=True, reason="049b")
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


@pytest.mark.xfail(strict=True, reason="049b")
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


@pytest.mark.xfail(strict=True, reason="049b")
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


@pytest.mark.xfail(strict=True, reason="049b")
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


@pytest.mark.xfail(strict=True, reason="049b")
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


@pytest.mark.xfail(strict=True, reason="049b")
def test_an_unsupported_range_change_cannot_clear_a_breach_or_be_saved(tmp_path: Path) -> None:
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
            "move_attribution": "thesis",
        }
    )
    with_buy: list[bool] = []

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=1)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[decision(namespace, "AMD", "BUY", 0.05)] if with_buy else [],
            thesis_reviews=[lowered],
            public_summary="Lowered the floor.",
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
            retry=with_buy == [True],
        )

    alone = attempt()
    with_buy.append(True)
    beside_a_buy = attempt()
    floors = [
        json.loads(row[0])["invalidation_price"]
        for row in conn.execute(
            "SELECT record_json FROM thesis_reviews ORDER BY julianday(reviewed_at), rowid"
        )
    ]

    # A breach the review neither answers nor supportably moves fails it, buy or no buy: the
    # held-back buy can't stand in for the exit.
    assert (alone.status, alone.reason) == ("failed", "insufficient_research")
    assert (beside_a_buy.status, beside_a_buy.reason) == ("failed", "insufficient_research")
    assert floors == [240.0]
    conn.close()


@pytest.mark.xfail(strict=True, reason="049b")
def test_thesis_reviews_without_their_own_opened_pages_are_not_saved(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED, slot="preclose")
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        return AuthoredOutput(
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"]),
                complete_review(episodes["MU"]["episode_id"], "MU", 73),
            ],
            public_summary="Reviewed both holdings.",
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

    assert attempt.status == "no_action"
    assert conn.execute("SELECT COUNT(*) FROM thesis_reviews").fetchone() == (0,)
    conn.close()


@pytest.mark.xfail(strict=True, reason="049b")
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


@pytest.mark.xfail(strict=True, reason="049b")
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


@pytest.mark.xfail(strict=True, reason="049b")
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


@pytest.mark.xfail(strict=True, reason="049b")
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


@pytest.mark.xfail(strict=True, reason="049b")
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

    assert "AMD is challenged more than once" in research["passes"][0]["review_gap"]
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


@pytest.mark.xfail(strict=True, reason="049b")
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


@pytest.mark.xfail(strict=True, reason="049b")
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
    outstanding = conn.execute(
        "SELECT ticker FROM held_back_buys WHERE decided_at IS NULL ORDER BY ticker"
    ).fetchall()

    assert attempt.status == "completed"
    assert [(item["ticker"], item["outcome"]) for item in ledger["candidates"]] == [
        ("AMD", "WATCHLIST"),
        ("AVGO", "PASS"),
    ]
    # AMD's earlier holdback is answered by a new one; AVGO's stays open.
    assert outstanding == [("AMD",), ("AVGO",)]
    conn.close()


@pytest.mark.xfail(strict=True, reason="049b")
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


@pytest.mark.xfail(strict=True, reason="049b")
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


@pytest.mark.xfail(strict=True, reason="049b")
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


@pytest.mark.xfail(strict=True, reason="049b")
def test_a_holding_whose_quantity_changes_while_the_review_is_written_authorizes_no_trade(
    tmp_path: Path,
) -> None:
    from tests.storage.test_holding_reviews import snapshot_at

    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path, FULLY_INVESTED)
    save_run(conn, run)
    episodes = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)
    current = WEDNESDAY_MIDDAY

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        nonlocal current
        for _ in range(4):
            current += timedelta(seconds=30)
            kwargs["pulse"]()
        # Most of MU was sold elsewhere while the review was written; the tickers didn't change.
        snapshot_at(
            conn,
            tmp_path,
            current - timedelta(minutes=1),
            {"NVDA": (0.1, 200.0, 230.0), "MU": (0.25, 73.0, 73.0)},
        )
        swapped: AuthoredOutput = swap_author(
            episodes,
            [("AMD", "BUY", 0.08), ("MU", "SELL", 0.0)],
            [("AMD", "MU", episodes["MU"]["episode_id"])],
        )(prompt, **kwargs)
        return swapped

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


@pytest.mark.xfail(strict=True, reason="049b")
def test_a_statement_recorded_after_preparation_binds_the_review(tmp_path: Path) -> None:
    from tests.storage.test_holding_reviews import snapshot_at

    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    # After preparation a statement sets a $240 floor; NVDA still trades at $230.
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY + timedelta(minutes=1), prices=(300, 340, 240))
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


@pytest.mark.xfail(strict=True, reason="049b")
def test_two_swaps_that_each_fit_alone_cannot_spend_the_same_cash_twice(tmp_path: Path) -> None:
    from app.reason.worker import unfunded_purchases  # type: ignore[attr-defined]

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


@pytest.mark.xfail(strict=True, reason="049b")
def test_a_holding_already_funding_an_open_swap_cant_fund_another(tmp_path: Path) -> None:
    from app.reason.worker import unfunded_purchases  # type: ignore[attr-defined]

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


@pytest.mark.xfail(strict=True, reason="049b")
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


@pytest.mark.xfail(strict=True, reason="049b")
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


@pytest.mark.xfail(strict=True, reason="049b")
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


@pytest.mark.xfail(strict=True, reason="049b")
def test_a_rejected_rotation_cant_leave_a_reduce_answer_with_only_a_purchase(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    # $91 of $100 invested in a YELLOW regime: the review owes an exposure answer.
    run = live_review(conn, tmp_path, {"MU": (1, 73.0, 73.0), "NVDA": (0.08, 225.0, 225.0)})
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
                # Down from 73%: with the buys, the review as authored reduces exposure by 5 points.
                decision(namespace, "MU", "SELL", 0.60).model_copy(update=yellow),
                decision(namespace, "INTC", "BUY", 0.05).model_copy(update=extraordinary),
            ],
            thesis_reviews=[
                complete_review(episodes["NVDA"]["episode_id"], "NVDA", 225),
                complete_review(episodes["MU"]["episode_id"], "MU", 73),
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

    assert attempt.status != "completed"
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


@pytest.mark.xfail(strict=True, reason="049b")
def test_a_funding_holding_that_loses_value_while_the_review_is_written_authorizes_no_trade(
    tmp_path: Path,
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
        # Same shares, but MU is worth $2 now: its sale no longer covers the AMD buy.
        snapshot_at(
            conn,
            tmp_path,
            current - timedelta(minutes=1),
            {"NVDA": (0.4, 225.0, 225.0), "MU": (1, 4.0, 2.0), "TSM": (1, 4.0, 4.0)},
        )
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


@pytest.mark.xfail(strict=True, reason="049b")
def test_a_swap_and_an_ordinary_purchase_share_the_same_cash(tmp_path: Path) -> None:
    from app.reason.worker import unfunded_purchases  # type: ignore[attr-defined]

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


@pytest.mark.xfail(strict=True, reason="049b")
def test_one_sales_surplus_never_pays_for_another_purchase(tmp_path: Path) -> None:
    from app.reason.worker import unfunded_purchases  # type: ignore[attr-defined]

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


@pytest.mark.xfail(strict=True, reason="049b")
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


@pytest.mark.xfail(strict=True, reason="049b")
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


@pytest.mark.xfail(strict=True, reason="049b")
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


@pytest.mark.xfail(strict=True, reason="049b")
@pytest.mark.parametrize("rejected_exit", [False, True])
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


@pytest.mark.xfail(strict=True, reason="049b")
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
        events(kwargs["log_dir"], opens=3)
        output: AuthoredOutput = author(prompt, **kwargs)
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

    execute_attempt(
        conn,
        run.run_id,
        "review-model",
        profile=_profile(),
        runner=obsolete,
        clock=lambda: WEDNESDAY_MIDDAY,
        log_root=tmp_path / "logs",
    )

    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


@pytest.mark.xfail(strict=True, reason="049b")
def test_a_statement_recorded_while_the_review_is_written_binds_it(tmp_path: Path) -> None:
    from tests.storage.test_holding_reviews import snapshot_at

    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path)
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    current = WEDNESDAY_MIDDAY

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        nonlocal current
        # 17:00:20 an operator sets a $240 floor; 17:00:30 the account still shows $230.
        review(
            conn, episode, "NVDA", WEDNESDAY_MIDDAY + timedelta(seconds=20), prices=(300, 340, 240)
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
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


@pytest.mark.xfail(strict=True, reason="049b")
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
    assert decided == [("AMD", "BUY", 0), ("INTC", "WATCHLIST", 1)]
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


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

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=0)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        # Policy rejects the AMD purchase, so MU's sale only goes if MU must be exited.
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
                    verdict="swap",
                    reasoning="More upside at today's price.",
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

    intents = conn.execute(
        "SELECT d.ticker, d.decision FROM order_intents i "
        "JOIN decision_records d ON d.decision_id = i.decision_id"
    ).fetchall()
    # Only an invalidation of MU's own current episode makes its sale a required exit.
    assert intents == ([("MU", "SELL")] if named_episode == "MU" else [])
    conn.close()


@pytest.mark.xfail(strict=True, reason="049b")
def test_a_purchase_rejected_before_pruning_never_goes_in_beside_an_unanswered_invalidation(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    run = live_review(conn, tmp_path).model_copy(
        update={"prepared_at": WEDNESDAY_MIDDAY + timedelta(minutes=5)}
    )
    save_run(conn, run)
    episode = live_holding_episodes(conn, ACCOUNT, WEDNESDAY_MIDDAY)["NVDA"]["episode_id"]
    review(conn, episode, "NVDA", WEDNESDAY_MIDDAY)
    conn.commit()

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        events(kwargs["log_dir"], opens=0)
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        # The third ordinary purchase is rejected for the daily limit until the first two are
        # held back, which would make it approvable.
        return AuthoredOutput(
            decisions=[
                decision(namespace, ticker, "BUY", 0.05) for ticker in ("AMD", "INTC", "AVGO")
            ],
            thesis_reviews=[complete_review(episode).model_copy(update={"state": "invalidated"})],
            candidates_considered=[
                amd_clears_the_bar().model_copy(update={"ticker": ticker})
                for ticker in ("AMD", "INTC", "AVGO")
            ],
            public_summary="NVDA's thesis broke; bought three ideas.",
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

    assert attempt.status != "completed"
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone() == (0,)
    conn.close()


@pytest.mark.xfail(strict=True, reason="049b")
def test_a_price_free_invalidation_recorded_while_the_review_is_written_binds_it(
    tmp_path: Path,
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
        # 17:00:20 an operator invalidates NVDA without stating prices; 17:00:30 the account
        # still shows the same holding.
        at = WEDNESDAY_MIDDAY + timedelta(seconds=20)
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
