import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.reason.codex_runner import RunnerFailure, research_activity, run_codex
from app.reason.worker import (
    HUNT_MINIMUM,
    execute_attempt,
    hunt_shortfall,
    public_narrative_gap,
    review_sources_gap,
)
from app.schemas.decision_record import InvestmentDecisionRecord
from app.schemas.public_authoring import PublicNarrative
from app.schemas.runtime import AuthoredOutput, AuthoredThesisReview, CandidateConsidered
from app.storage.database import connect
from tests.fixtures.decision_records import (
    submittable_decision_record_data,
    valid_decision_record_data,
)
from tests.reason.test_runtime import paper_run

NOW = datetime(2026, 6, 10, 21, 45, tzinfo=UTC)


def events(folder: Path, *, searches: int = 0, opens: int = 0, reasoning: int = 0) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    lines: list[dict[str, Any]] = [{"type": "thread.started"}]
    for index in range(searches):
        lines.append(
            {
                "type": "item.completed",
                "item": {
                    "type": "web_search",
                    "action": {"type": "search", "queries": [f"q{index}"]},
                },
            }
        )
    # Codex logs a page open as an "other" action with an empty query, as real logs show.
    opened = {"type": "web_search", "query": "", "action": {"type": "other"}}
    for _ in range(opens):
        lines.append({"type": "item.started", "item": opened})
        lines.append({"type": "item.completed", "item": opened})
    lines.append(
        {
            "type": "turn.completed",
            "usage": {"reasoning_output_tokens": reasoning, "output_tokens": 50},
        }
    )
    (folder / "events.jsonl").write_text(
        "\n".join(json.dumps(line) for line in lines), encoding="utf-8"
    )


def candidate(
    ticker: str, outcome: str = "PASS", url: str = "https://investor.example.com/q2"
) -> CandidateConsidered:
    return CandidateConsidered.model_validate(
        {
            "ticker": ticker,
            "idea_source": "digest headline",
            "sources_opened": [url] if url else [],
            "outcome": outcome,
            "reason": "Primary filing did not confirm the claimed demand inflection.",
        }
    )


def public_story() -> dict[str, Any]:
    """A complete, approved public narrative that the dashboard would publish in full."""
    return {
        "approved_for_publication": True,
        "company_name": "NVIDIA Corporation",
        "stages": [
            {"stage": stage, "summary": f"Public summary of the {stage.replace('_', ' ')}."}
            for stage in (
                "initial_thesis",
                "counter_thesis",
                "adversarial_refinement",
                "refined_thesis",
                "what_is_priced_in",
            )
        ],
        "conviction_rationale": "Filed results confirm the demand the thesis depends on.",
        "conditions": {"invalidation": ["Next-quarter guidance falls below $100B."]},
    }


HUNTED = AuthoredOutput(
    candidates_considered=[candidate("NVDA", "WATCHLIST"), candidate("TSM"), candidate("MSFT")],
    public_summary="Researched three candidates; none cleared the bar today.",
)


def test_research_activity_counts_searches_opens_and_tokens(tmp_path: Path) -> None:
    events(tmp_path, searches=2, opens=4, reasoning=811)

    assert research_activity(tmp_path) == {
        "searches": 2,
        "opens": 4,
        "reasoning_tokens": 811,
        "output_tokens": 50,
    }
    assert research_activity(tmp_path / "missing")["opens"] == 0


def test_only_a_logged_page_open_counts_as_a_page_opened(tmp_path: Path) -> None:
    def web(kind: str, query: str) -> dict[str, Any]:
        return {
            "type": "item.completed",
            "item": {"type": "web_search", "query": query, "action": {"type": kind}},
        }

    lines = [
        web("open_page", ""),
        web("other", ""),
        web("other", "https://ir.amd.com/"),
        web("find_in_page", "'Long-term debt'"),
        web("other", "'Market Open'"),
        web("scroll", "https://ir.amd.com/"),
        {"type": "item.completed", "item": {"type": "web_search", "query": ""}},
        {"type": "item.completed", "item": {"type": "web_search", "action": {"type": "other"}}},
        web("search", "AMD MI400 orders"),
    ]
    (tmp_path / "events.jsonl").write_text(
        "\n".join(json.dumps(line) for line in lines), encoding="utf-8"
    )

    activity = research_activity(tmp_path)

    assert (activity["searches"], activity["opens"]) == (1, 3)


def test_holdings_do_not_count_toward_the_hunt() -> None:
    result = AuthoredOutput(
        candidates_considered=[candidate("NVDA"), candidate("MU"), candidate("AMD")],
        public_summary="Holdings and one idea.",
    )

    shortfall = hunt_shortfall(result, {"opens": 5}, HUNT_MINIMUM, held=frozenset({"NVDA", "MU"}))

    assert shortfall and "1 distinct candidates you don't already hold" in shortfall


def test_each_thesis_review_needs_its_own_opened_page() -> None:
    reviews = [
        AuthoredThesisReview(
            episode_id=f"episode-{ticker}",
            ticker=ticker,
            state="intact",
            summary="Still worth owning.",
            sources_opened=["https://investor.example.com/q2"],
        )
        for ticker in ("NVDA", "MU")
    ]
    result = AuthoredOutput(thesis_reviews=reviews, public_summary="Two reviews.")

    short = review_sources_gap(result, {"opens": 4}, HUNT_MINIMUM)
    enough = review_sources_gap(result, {"opens": 5}, HUNT_MINIMUM)

    assert short and "open at least 5" in short
    assert enough is None


def test_hunt_shortfall_names_each_missing_piece() -> None:
    enough = {"opens": 3}

    assert hunt_shortfall(HUNTED, enough, 3) is None
    assert hunt_shortfall(AuthoredOutput(public_summary="No action."), {"opens": 0}, 0) is None

    empty = hunt_shortfall(AuthoredOutput(public_summary="No action."), {"opens": 0}, 3)
    assert empty is not None
    assert "0 distinct candidates" in empty and "0 pages were opened" in empty

    snippets = AuthoredOutput(
        candidates_considered=[candidate("NVDA"), candidate("TSM", url=""), candidate("NVDA")],
        public_summary="Thin.",
    )
    thin = hunt_shortfall(snippets, enough, 3)
    assert thin is not None and "2 distinct" in thin and "for TSM" in thin

    record = InvestmentDecisionRecord.model_validate(valid_decision_record_data())
    unledgered = hunt_shortfall(HUNTED.model_copy(update={"decisions": [record]}), enough, 3)
    assert unledgered is not None and f"{record.ticker} is not recorded" in unledgered


def test_production_runner_enforces_the_hunt_by_default(tmp_path: Path, monkeypatch: Any) -> None:
    conn = connect(tmp_path / "source.db")
    run = paper_run(conn, tmp_path)

    def lazy(prompt: str, **kwargs: Any) -> AuthoredOutput:
        return AuthoredOutput(public_summary="No action.")

    # An injected test runner is exempt unless it opts in, so existing fakes keep working.
    exempt = execute_attempt(
        conn, run.run_id, "m", log_root=tmp_path / "logs", runner=lazy, clock=lambda: NOW
    )
    assert exempt.status == "no_action"

    # The production runner is enforced without anyone passing hunt_minimum.
    assert (execute_attempt.__kwdefaults__ or {})["runner"] is run_codex
    monkeypatch.setattr("app.reason.worker.run_codex", lazy)
    (tmp_path / "second").mkdir()
    second = paper_run(conn, tmp_path / "second", run_id="research-enforced")
    enforced = execute_attempt(
        conn,
        second.run_id,
        "m",
        log_root=tmp_path / "logs",
        runner=lazy,
        clock=lambda: NOW,
    )
    assert (enforced.status, enforced.reason) == ("failed", "insufficient_research")
    assert HUNT_MINIMUM == 3
    conn.close()


def test_a_skipped_hunt_is_retried_once_with_the_reason(tmp_path: Path) -> None:
    conn = connect(tmp_path / "source.db")
    run = paper_run(conn, tmp_path)
    prompts: list[str] = []

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        prompts.append(prompt)
        log_dir: Path = kwargs["log_dir"]
        if len(prompts) == 1:
            events(log_dir, searches=1, reasoning=174)
            return AuthoredOutput(public_summary="No action.")
        events(log_dir, searches=4, opens=6, reasoning=2400)
        return HUNTED

    attempt = execute_attempt(
        conn,
        run.run_id,
        "m",
        log_root=tmp_path / "logs",
        runner=author,
        clock=lambda: NOW,
        hunt_minimum=3,
    )

    assert attempt.status == "no_action"
    assert len(prompts) == 2
    assert "REJECTED BY THE TRUSTED WORKER" in prompts[1] and "0 distinct candidates" in prompts[1]
    research = json.loads(
        (tmp_path / "logs" / attempt.attempt_id / "research.json").read_text(encoding="utf-8")
    )
    assert [item["activity"]["opens"] for item in research["passes"]] == [0, 6]
    assert research["passes"][1]["shortfall"] is None
    assert [item["ticker"] for item in research["candidates"]] == ["NVDA", "TSM", "MSFT"]
    assert (tmp_path / "logs" / attempt.attempt_id / "second-pass" / "events.jsonl").is_file()
    conn.close()


def test_a_retry_counts_the_pages_both_passes_opened(tmp_path: Path) -> None:
    conn = connect(tmp_path / "source.db")
    run = paper_run(conn, tmp_path)
    prompts: list[str] = []

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        prompts.append(prompt)
        events(kwargs["log_dir"], searches=2, opens=2, reasoning=900)
        return HUNTED

    attempt = execute_attempt(
        conn,
        run.run_id,
        "m",
        log_root=tmp_path / "logs",
        runner=author,
        clock=lambda: NOW,
        hunt_minimum=3,
    )

    research = json.loads(
        (tmp_path / "logs" / attempt.attempt_id / "research.json").read_text(encoding="utf-8")
    )
    assert "2 pages were opened" in prompts[1]
    assert [item["activity"]["opens"] for item in research["passes"]] == [2, 2]
    assert research["passes"][1]["shortfall"] is None
    assert attempt.status == "no_action"
    conn.close()


def test_a_review_that_never_hunts_fails_loudly_and_submits_nothing(tmp_path: Path) -> None:
    conn = connect(tmp_path / "source.db")
    run = paper_run(conn, tmp_path)
    calls = 0

    def stubborn(prompt: str, **kwargs: Any) -> AuthoredOutput:
        nonlocal calls
        calls += 1
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        record = InvestmentDecisionRecord.model_validate(
            {**valid_decision_record_data(), "decision_id": namespace + "x"}
        )
        events(kwargs["log_dir"], opens=5)
        return AuthoredOutput(decisions=[record], public_summary="One unresearched buy.")

    attempt = execute_attempt(
        conn,
        run.run_id,
        "m",
        log_root=tmp_path / "logs",
        runner=stubborn,
        clock=lambda: NOW,
        hunt_minimum=3,
    )

    assert (attempt.status, attempt.reason) == ("failed", "insufficient_research")
    assert calls == 2
    assert conn.execute("SELECT COUNT(*) FROM decision_records").fetchone()[0] == 0
    conn.close()


def test_no_retry_when_the_time_budget_is_spent(tmp_path: Path, monkeypatch: Any) -> None:
    conn = connect(tmp_path / "source.db")
    run = paper_run(conn, tmp_path)
    ticks = iter([0.0, 1790.0, 1790.0])
    monkeypatch.setattr("app.reason.worker.time", SimpleNamespace(monotonic=lambda: next(ticks)))
    calls = 0

    def slow(prompt: str, **kwargs: Any) -> AuthoredOutput:
        nonlocal calls
        calls += 1
        return AuthoredOutput(public_summary="No action.")

    attempt = execute_attempt(
        conn,
        run.run_id,
        "m",
        log_root=tmp_path / "logs",
        runner=slow,
        clock=lambda: NOW,
        hunt_minimum=3,
        timeout_seconds=1800,
    )

    assert (attempt.status, attempt.reason, calls) == ("failed", "insufficient_research", 1)
    conn.close()


def test_an_actionable_decision_must_carry_the_price_the_review_read() -> None:
    record = InvestmentDecisionRecord.model_validate(valid_decision_record_data())
    ledger = [candidate(record.ticker, str(record.decision)), candidate("TSM"), candidate("MSFT")]
    unpriced = AuthoredOutput(
        decisions=[record], candidates_considered=ledger, public_summary="One buy."
    )

    shortfall = hunt_shortfall(unpriced, {"opens": 3}, 3)
    assert shortfall is not None and "has no reference_price" in shortfall

    priced = unpriced.model_copy(
        update={
            "decisions": [
                record.model_copy(
                    update={
                        "reference_price": 200.0,
                        "reference_price_at": datetime(2026, 9, 11, 19, 0, tzinfo=UTC),
                        "public_narrative": PublicNarrative.model_validate(public_story()),
                    }
                )
            ]
        }
    )
    assert hunt_shortfall(priced, {"opens": 3}, 3) is None


def test_a_review_while_the_market_is_closed_puts_ideas_on_the_watchlist() -> None:
    record = InvestmentDecisionRecord.model_validate(valid_decision_record_data()).model_copy(
        update={
            "reference_price": 200.0,
            "reference_price_at": datetime(2026, 9, 11, 22, 15, tzinfo=UTC),
            "public_narrative": PublicNarrative.model_validate(public_story()),
        }
    )
    ledger = [candidate(record.ticker, str(record.decision)), candidate("TSM"), candidate("MSFT")]
    buy = AuthoredOutput(decisions=[record], candidates_considered=ledger, public_summary="Buy.")

    closed = hunt_shortfall(buy, {"opens": 3}, 3, trading_open=False)
    assert closed is not None and "while the market is closed" in closed and "WATCHLIST" in closed
    assert hunt_shortfall(buy, {"opens": 3}, 3, trading_open=True) is None

    watch = [candidate(record.ticker, "WATCHLIST"), candidate("TSM"), candidate("MSFT")]
    researched = AuthoredOutput(candidates_considered=watch, public_summary="Watchlist.")
    assert hunt_shortfall(researched, {"opens": 3}, 3, trading_open=False) is None


def test_a_short_call_carries_its_price_and_story_and_may_be_made_while_closed() -> None:
    record = InvestmentDecisionRecord.model_validate(
        {
            **valid_decision_record_data(),
            "decision": "SHORT_WATCHLIST",
            "counter_thesis": "Bull case: backlog could re-accelerate.",
            "what_is_priced_in": "Consensus still prices a second-half recovery.",
            "proposed_target_weight": 0.0,
            "final_target_weight": 0.0,
            "short_removal_conditions": {
                "cover_below": 150.0,
                "stop_above": 260.0,
                "review_by": "2026-06-30",
            },
        }
    )
    ledger = [candidate(record.ticker, "SHORT_WATCHLIST"), candidate("TSM"), candidate("MSFT")]
    unpriced = AuthoredOutput(
        decisions=[record], candidates_considered=ledger, public_summary="One short idea."
    )

    shortfall = hunt_shortfall(unpriced, {"opens": 3}, 3)
    assert shortfall is not None and "has no reference_price" in shortfall
    assert "public_narrative" in shortfall

    priced = unpriced.model_copy(
        update={
            "decisions": [
                record.model_copy(
                    update={
                        "reference_price": 200.0,
                        "reference_price_at": datetime(2026, 9, 11, 22, 15, tzinfo=UTC),
                        "public_narrative": PublicNarrative.model_validate(public_story()),
                    }
                )
            ]
        }
    )
    assert hunt_shortfall(priced, {"opens": 3}, 3, trading_open=False) is None


def test_a_short_removal_records_its_price_without_a_public_story() -> None:
    record = InvestmentDecisionRecord.model_validate(
        {
            **valid_decision_record_data(),
            "decision": "SHORT_WATCHLIST_REMOVE",
            "proposed_target_weight": 0.0,
            "final_target_weight": 0.0,
        }
    )
    ledger = [
        candidate(record.ticker, "SHORT_WATCHLIST_REMOVE"),
        candidate("TSM"),
        candidate("MSFT"),
    ]
    output = AuthoredOutput(
        decisions=[record], candidates_considered=ledger, public_summary="Removed a short."
    )

    shortfall = hunt_shortfall(output, {"opens": 3}, 3, trading_open=False)
    assert shortfall is not None and "has no reference_price" in shortfall
    assert "public_narrative" not in shortfall

    priced = output.model_copy(
        update={
            "decisions": [
                record.model_copy(
                    update={
                        "reference_price": 95.0,
                        "reference_price_at": datetime(2026, 9, 11, 22, 15, tzinfo=UTC),
                    }
                )
            ]
        }
    )
    assert hunt_shortfall(priced, {"opens": 3}, 3, trading_open=False) is None


def test_an_order_needs_a_public_narrative_the_dashboard_would_show_in_full() -> None:
    base = InvestmentDecisionRecord.model_validate(valid_decision_record_data()).model_copy(
        update={
            "reference_price": 200.0,
            "reference_price_at": datetime(2026, 9, 11, 19, 0, tzinfo=UTC),
        }
    )

    def gap(story: dict[str, Any] | None) -> str | None:
        narrative = PublicNarrative.model_validate(story) if story is not None else None
        return public_narrative_gap(base.model_copy(update={"public_narrative": narrative}))

    assert gap(public_story()) is None
    # Empty, as today's NVDA and ORCL reviews left it: nothing reaches the public trace.
    assert "no approved public_narrative" in str(gap({}))
    assert "no approved public_narrative" in str(
        gap({**public_story(), "approved_for_publication": False})
    )
    # A required source the worker hasn't registered would withdraw the whole narrative.
    assert "no approved public_narrative" in str(
        gap({**public_story(), "required_source_refs": ["sec_10q"]})
    )
    four = {**public_story(), "stages": public_story()["stages"][:4]}
    assert "would not publish stages: what_is_priced_in" in str(gap(four))
    # A stage citing a claim with an unregistered source is suppressed, so it counts as missing.
    cited = public_story()
    cited["claims"] = [
        {
            "claim_id": "c1",
            "text": "Revenue grew.",
            "source_refs": ["sec_10q"],
            "approved_for_publication": True,
        }
    ]
    cited["stages"][3] = {**cited["stages"][3], "claim_ids": ["c1"]}
    assert "would not publish stages: refined_thesis" in str(gap(cited))
    assert "conviction_rationale" in str(gap({**public_story(), "conviction_rationale": None}))
    assert "invalidation" in str(gap({**public_story(), "conditions": {"invalidation": []}}))


def test_a_decision_that_used_x_must_link_its_posts() -> None:
    record = InvestmentDecisionRecord.model_validate(
        {
            **valid_decision_record_data(),
            "x_signal_usage": {
                "used": True,
                "usage_type": "IDEA_SOURCE",
                "summary": "A curated post prompted the review.",
                "confirmed_outside_x": True,
            },
        }
    )
    without = record.model_copy(
        update={"public_narrative": PublicNarrative.model_validate(public_story())}
    )
    assert "lists no x_posts" in str(public_narrative_gap(without))

    story = {
        **public_story(),
        "x_posts": [
            {
                "url": "https://x.com/examplefeed/status/1000000000000000000",
                "role": "idea_source",
                "summary": "Flagged the results the review examined.",
            }
        ],
    }
    linked = record.model_copy(update={"public_narrative": PublicNarrative.model_validate(story)})
    assert public_narrative_gap(linked) is None


def test_a_buy_shows_its_range_arithmetic_and_an_entry_bound_below_fully_priced() -> None:
    def shortfall(**overrides: object) -> str:
        record = InvestmentDecisionRecord.model_validate(
            {**valid_decision_record_data(), **overrides}
        )
        output = AuthoredOutput(
            decisions=[record],
            candidates_considered=[candidate("NVDA", "BUY")],
            public_summary="Buy.",
        )
        return hunt_shortfall(output, {"opens": 3}, HUNT_MINIMUM) or ""

    unexplained = shortfall(range_basis=None)
    chasing = shortfall(entry_price_max=265.0)
    sound = shortfall()

    assert "with the arithmetic in range_basis" in unexplained
    assert "entry_price_max must sit below its realization_price_low" in chasing
    assert "range_basis" not in sound and "entry_price_max must" not in sound


def report_model(folder: Path, model: str) -> None:
    with (folder / "events.jsonl").open("a", encoding="utf-8") as log:
        log.write("\n" + json.dumps({"type": "turn.started", "model": model}) + "\n")


def test_a_corrected_review_records_the_model_that_wrote_the_accepted_answer(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "source.db")
    run = paper_run(conn, tmp_path)
    calls = 0

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        nonlocal calls
        calls += 1
        log_dir: Path = kwargs["log_dir"]
        if calls == 1:
            events(log_dir, searches=1)
            report_model(log_dir, "first-model")
            return AuthoredOutput(public_summary="No action.")
        events(log_dir, searches=4, opens=6)
        report_model(log_dir, "second-model")
        return HUNTED

    attempt = execute_attempt(
        conn,
        run.run_id,
        "m",
        log_root=tmp_path / "logs",
        runner=author,
        clock=lambda: NOW,
        hunt_minimum=3,
    )

    assert (attempt.status, attempt.observed_model, calls) == ("no_action", "second-model", 2)
    conn.close()


def test_a_failed_correction_records_only_what_the_correcting_session_reported(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "source.db")
    reported = paper_run(conn, tmp_path, run_id="reported")
    silent = paper_run(conn, tmp_path, run_id="silent")
    calls = 0

    def stubborn(prompt: str, **kwargs: Any) -> AuthoredOutput:
        nonlocal calls
        calls += 1
        log_dir: Path = kwargs["log_dir"]
        events(log_dir, searches=1)
        report_model(log_dir, "first-model" if calls % 2 else "second-model")
        return AuthoredOutput(public_summary="No action.")

    def crashing(prompt: str, **kwargs: Any) -> AuthoredOutput:
        nonlocal calls
        calls += 1
        log_dir: Path = kwargs["log_dir"]
        if calls % 2:
            events(log_dir, searches=1)
            report_model(log_dir, "first-model")
            return AuthoredOutput(public_summary="No action.")
        raise RunnerFailure("runner_failed")

    insufficient = execute_attempt(
        conn,
        reported.run_id,
        "m",
        log_root=tmp_path / "logs",
        runner=stubborn,
        clock=lambda: NOW,
        hunt_minimum=3,
    )
    crashed = execute_attempt(
        conn,
        silent.run_id,
        "m",
        log_root=tmp_path / "logs",
        runner=crashing,
        clock=lambda: NOW,
        hunt_minimum=3,
    )

    assert (insufficient.status, insufficient.reason, insufficient.observed_model) == (
        "failed",
        "insufficient_research",
        "second-model",
    )
    assert (crashed.status, crashed.reason, crashed.observed_model) == (
        "failed",
        "runner_failed",
        None,
    )
    assert calls == 4
    conn.close()


@pytest.mark.xfail(strict=True, reason="049b")
def test_a_review_exempt_from_the_hunt_still_needs_a_market_a_price_a_range_and_a_story() -> None:
    from app.reason.worker import unsubmittable_calls  # type: ignore[attr-defined]

    record = InvestmentDecisionRecord.model_validate(submittable_decision_record_data())

    def problems(trading_open: bool = True, **changes: object) -> str:
        output = AuthoredOutput(
            decisions=[record.model_copy(update=changes)], public_summary="Pre-close buy."
        )
        exempt = hunt_shortfall(output, {"opens": 0}, 0, trading_open=trading_open)
        assert exempt is None
        return unsubmittable_calls(output, trading_open=trading_open).get(record.decision_id, "")  # type: ignore[no-any-return]

    sound = problems()
    closed = problems(trading_open=False)
    unpriced = problems(reference_price=None, reference_price_at=None)
    unranged = problems(range_basis=None)
    untold = problems(public_narrative=None)

    assert sound == ""
    assert "while the market is closed" in closed
    assert "has no reference_price" in unpriced
    assert "with the arithmetic in range_basis" in unranged
    assert "public_narrative" in untold


@pytest.mark.xfail(strict=True, reason="049b")
def test_an_exit_is_never_held_up_over_its_public_story() -> None:
    sale = InvestmentDecisionRecord.model_validate(
        {
            **valid_decision_record_data(),
            "decision": "SELL",
            "proposed_target_weight": 0.0,
            "final_target_weight": 0.0,
            "reference_price": 140.0,
            "reference_price_at": datetime(2026, 6, 10, 11, 55, tzinfo=UTC),
        }
    )
    urgent = AuthoredOutput(decisions=[sale], public_summary="Crisis exit.")
    hunted = HUNTED.model_copy(
        update={
            "decisions": [sale],
            "candidates_considered": [*HUNTED.candidates_considered, candidate("NVDA", "SELL")],
        }
    )

    exempt = hunt_shortfall(urgent, {"opens": 0}, 0)
    hunting = hunt_shortfall(hunted, {"opens": 3}, 3)

    assert exempt is None
    assert hunting is None


@pytest.mark.xfail(strict=True, reason="049b")
def test_a_review_exempt_from_the_hunt_still_opens_a_page_per_thesis_review() -> None:
    reviews = [
        AuthoredThesisReview(
            episode_id=f"episode-{ticker}",
            ticker=ticker,
            state="intact",
            summary="Still worth owning.",
            sources_opened=["https://investor.example.com/q2"],
        )
        for ticker in ("NVDA", "MU")
    ]
    result = AuthoredOutput(thesis_reviews=reviews, public_summary="Two reviews.")

    short = review_sources_gap(result, {"opens": 1}, 0)
    enough = review_sources_gap(result, {"opens": 2}, 0)
    none_due = review_sources_gap(AuthoredOutput(public_summary="Nothing."), {"opens": 0}, 0)

    assert short and "open at least 2" in short
    assert enough is None
    assert none_due is None


def test_a_find_in_page_is_not_a_page_opened(tmp_path: Path) -> None:
    def web(action: str, query: str) -> dict[str, Any]:
        return {
            "type": "item.completed",
            "item": {"type": "web_search", "query": query, "action": {"type": action}},
        }

    lines = [
        web("other", "https://www.sec.gov/Archives/edgar/data/2488/amd-20260926.htm"),
        web("other", ""),
        web("open_page", "https://ir.amd.com/"),
        web("other", "'Market Open'"),
        web("find_in_page", "'Long-term debt'"),
        web("search", "AMD MI400 orders"),
        web("other", "Long-term debt"),
        web("scroll", "https://ir.amd.com/"),
        {"type": "item.completed", "item": {"type": "web_search", "query": ""}},
        {"type": "item.completed", "item": {"type": "web_search", "action": {"type": "other"}}},
    ]
    (tmp_path / "events.jsonl").write_text(
        "\n".join(json.dumps(line) for line in lines), encoding="utf-8"
    )

    activity = research_activity(tmp_path)

    assert (activity["opens"], activity["searches"]) == (3, 1)


@pytest.mark.xfail(strict=True, reason="049b")
def test_one_ticker_gets_one_actionable_record() -> None:
    trim = InvestmentDecisionRecord.model_validate(
        {
            **submittable_decision_record_data(),
            "ticker": "MU",
            "decision": "TRIM",
            "proposed_target_weight": 0.66,
            "final_target_weight": 0.66,
        }
    )
    twice = AuthoredOutput(
        decisions=[trim, trim.model_copy(update={"decision_id": "dec_002"})],
        public_summary="Trimmed MU twice.",
    )

    shortfall = hunt_shortfall(twice, {"opens": 0}, 0)

    assert shortfall and "MU has more than one BUY, ADD, TRIM or SELL record" in shortfall


@pytest.mark.xfail(strict=True, reason="049b")
def test_two_records_cannot_share_a_decision_id() -> None:
    sale = InvestmentDecisionRecord.model_validate(
        {
            **submittable_decision_record_data(),
            "decision": "SELL",
            "proposed_target_weight": 0.0,
            "final_target_weight": 0.0,
        }
    )
    buy = InvestmentDecisionRecord.model_validate(
        {**submittable_decision_record_data(), "ticker": "AMD", "public_narrative": None}
    )
    shared = AuthoredOutput(decisions=[sale, buy], public_summary="Sold NVDA, bought AMD.")

    shortfall = hunt_shortfall(shared, {"opens": 0}, 0)

    assert shortfall and "decision_id dec_001 is used by more than one record" in shortfall
