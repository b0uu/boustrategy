from datetime import UTC, datetime

import pytest

from app.policy.decision_policy import PortfolioContext, evaluate_decision_policy
from app.schemas.decision_record import InvestmentDecisionRecord, RegimeState
from tests.fixtures.decision_records import decision_record_with, valid_decision_record


def portfolio_context(**overrides: object) -> PortfolioContext:
    data: dict[str, object] = {
        "holdings_count": 5,
        "buy_add_trades_today": 0,
        "sell_trim_trades_today": 0,
    }
    data.update(overrides)
    return PortfolioContext.model_validate(data)


def test_a_listed_ticker_is_only_restated_with_a_different_entry_bound():
    record = decision_record_with(decision="WATCHLIST", entry_price_max=105.0)

    same = evaluate_decision_policy(record, portfolio_context(watchlist_entries={"NVDA": 105.0}))
    moved = evaluate_decision_policy(record, portfolio_context(watchlist_entries={"NVDA": 98.0}))
    fresh = evaluate_decision_policy(record, portfolio_context(watchlist_entries={"AMD": 50.0}))
    unknown = evaluate_decision_policy(record, portfolio_context())

    assert same.reasons == ["watchlist_entry_restated"]
    assert moved.approved and fresh.approved and unknown.approved


def test_valid_buy_in_green_is_approved():
    record = valid_decision_record()

    result = evaluate_decision_policy(record)

    assert result.approved
    assert result.reasons == []


def test_rejects_buy_in_red_regime():
    record = decision_record_with(regime_state="RED")

    result = evaluate_decision_policy(record)

    assert not result.approved
    assert "buy_or_add_in_red_requires_extraordinary_opportunity" in result.reasons


def test_rejects_buy_in_derisking_mode():
    record = decision_record_with(operating_mode="DE_RISKING")

    result = evaluate_decision_policy(record)

    assert not result.approved
    assert "buy_or_add_in_derisking_requires_extraordinary_opportunity" in result.reasons


def test_rejects_buy_without_invalidation_criteria():
    record = decision_record_with(thesis_invalidation_criteria=[])

    result = evaluate_decision_policy(record)

    assert not result.approved
    assert "missing_invalidation_criteria" in result.reasons


def test_rejects_buy_without_source_claims():
    record = decision_record_with(source_claims=[])

    result = evaluate_decision_policy(record)

    assert not result.approved
    assert "missing_source_claims" in result.reasons


def short_watchlist(**overrides: object) -> InvestmentDecisionRecord:
    data: dict[str, object] = {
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
    data.update(overrides)
    return decision_record_with(**data)


def test_evidenced_short_watchlist_is_approved():
    result = evaluate_decision_policy(short_watchlist())

    assert result.approved


def test_rejects_short_watchlist_without_evidence():
    result = evaluate_decision_policy(
        short_watchlist(source_claims=[], thesis_invalidation_criteria=[])
    )

    assert not result.approved
    assert {"missing_source_claims", "missing_invalidation_criteria"} <= set(result.reasons)


def test_rejects_a_short_call_whose_review_sits_beyond_the_horizon():
    # The price conditions are the live triggers; this backstop stops a forgotten call running on.
    result = evaluate_decision_policy(
        short_watchlist(
            short_removal_conditions={
                "cover_below": 150.0,
                "stop_above": 260.0,
                "review_by": "2026-09-30",
            }
        )
    )

    assert not result.approved
    assert "short_review_horizon_exceeded" in result.reasons


def test_a_short_calls_review_horizon_counts_from_its_new_york_day():
    # 02:00 UTC on 2026-06-02 is still 2026-06-01 in New York: 31 days before the review date.
    created_at = datetime(2026, 6, 2, 2, 0, tzinfo=UTC)
    record = short_watchlist(
        created_at=created_at,
        short_removal_conditions={
            "cover_below": 150.0,
            "stop_above": 260.0,
            "review_by": "2026-07-02",
        },
    )

    result = evaluate_decision_policy(record)

    assert "short_review_horizon_exceeded" in result.reasons


def test_short_removal_requires_the_ticker_on_the_short_watchlist():
    removal = decision_record_with(
        decision="SHORT_WATCHLIST_REMOVE", proposed_target_weight=0.0, final_target_weight=0.0
    )

    listed = evaluate_decision_policy(removal, portfolio_context(short_watchlist_tickers=["NVDA"]))
    unlisted = evaluate_decision_policy(removal, portfolio_context(short_watchlist_tickers=["AMD"]))

    assert listed.approved
    assert unlisted.reasons == ["short_watchlist_entry_missing"]


def test_rejects_equity_target_weight_above_twenty_percent():
    record = decision_record_with(
        proposed_target_weight=0.25,
        final_target_weight=0.25,
    )

    result = evaluate_decision_policy(record)

    assert not result.approved
    assert "equity_target_weight_exceeds_limit" in result.reasons


def test_rejects_etf_target_weight_above_fifty_percent():
    record = decision_record_with(
        asset_type="ETF",
        proposed_target_weight=0.60,
        final_target_weight=0.60,
    )

    result = evaluate_decision_policy(record)

    assert not result.approved
    assert "etf_target_weight_exceeds_limit" in result.reasons


def test_rejects_buy_without_strategy_belief_mapping():
    record = decision_record_with(strategy_belief_ids=[])

    result = evaluate_decision_policy(record)

    assert not result.approved
    assert "missing_strategy_belief_mapping" in result.reasons


def test_rejects_x_used_without_outside_confirmation():
    record = decision_record_with(
        x_signal_usage={
            "used": True,
            "usage_type": "IDEA_SOURCE",
            "summary": "Curated X accounts flagged narrative acceleration.",
            "confirmed_outside_x": False,
        }
    )

    result = evaluate_decision_policy(record)

    assert not result.approved
    assert "x_signal_not_confirmed_outside_x" in result.reasons


def test_rejects_add_in_red_regime_without_escalation():
    record = decision_record_with(decision="ADD", regime_state="RED")

    result = evaluate_decision_policy(record)

    assert not result.approved
    assert "buy_or_add_in_red_requires_extraordinary_opportunity" in result.reasons


def test_rejects_add_in_derisking_mode_without_escalation():
    record = decision_record_with(decision="ADD", operating_mode="DE_RISKING")

    result = evaluate_decision_policy(record)

    assert not result.approved
    assert "buy_or_add_in_derisking_requires_extraordinary_opportunity" in result.reasons


def test_allows_extraordinary_buy_in_red_regime():
    record = decision_record_with(
        regime_state="RED",
        extraordinary_opportunity=True,
        extraordinary_justification=(
            "Panic selloff has disconnected price from intact AI capex evidence."
        ),
    )

    result = evaluate_decision_policy(record)

    assert result.approved


def test_allows_extraordinary_add_in_derisking_mode():
    record = decision_record_with(
        decision="ADD",
        operating_mode="DE_RISKING",
        extraordinary_opportunity=True,
        extraordinary_justification=(
            "Panic selloff has disconnected price from intact AI capex evidence."
        ),
    )

    result = evaluate_decision_policy(record)

    assert result.approved


def test_allows_hold_above_equity_weight_cap():
    record = decision_record_with(
        decision="HOLD",
        proposed_target_weight=0.25,
        final_target_weight=0.25,
    )

    result = evaluate_decision_policy(record)

    assert result.approved


def test_allows_buy_at_exact_equity_weight_cap():
    record = decision_record_with(
        proposed_target_weight=0.20,
        final_target_weight=0.20,
    )

    result = evaluate_decision_policy(record)

    assert result.approved


def test_allows_counter_thesis_x_usage_without_outside_confirmation():
    record = decision_record_with(
        decision="TRIM",
        x_signal_usage={
            "used": True,
            "usage_type": "COUNTER_THESIS",
            "summary": "skeptics flagged crowding",
            "confirmed_outside_x": False,
        },
    )

    result = evaluate_decision_policy(record)

    assert result.approved


def test_allows_unconfirmed_x_on_non_actionable_decision():
    record = decision_record_with(
        decision="PASS",
        x_signal_usage={
            "used": True,
            "usage_type": "IDEA_SOURCE",
            "summary": "narrative velocity spike",
            "confirmed_outside_x": False,
        },
    )

    result = evaluate_decision_policy(record)

    assert result.approved


def test_rejects_buy_with_unconfirmed_x_confirmation_usage():
    record = decision_record_with(
        x_signal_usage={
            "used": True,
            "usage_type": "CONFIRMATION",
            "summary": "X confirmed the demand narrative",
            "confirmed_outside_x": False,
        },
    )

    result = evaluate_decision_policy(record)

    assert not result.approved
    assert "x_signal_not_confirmed_outside_x" in result.reasons


def test_rejects_buy_when_daily_buy_add_limit_reached():
    record = valid_decision_record()
    portfolio = portfolio_context(buy_add_trades_today=2)

    result = evaluate_decision_policy(record, portfolio)

    assert not result.approved
    assert "daily_buy_add_limit_reached" in result.reasons


def test_a_swap_buy_funded_by_a_sale_in_the_same_review_is_outside_the_daily_limit():
    record = valid_decision_record()
    portfolio = portfolio_context(buy_add_trades_today=2, funded_by_same_review_sale=True)

    result = evaluate_decision_policy(record, portfolio)

    assert "daily_buy_add_limit_reached" not in result.reasons


def test_earlier_swap_buys_skip_the_daily_limit_but_still_count_toward_the_breaker():
    record = valid_decision_record()

    under_limit = evaluate_decision_policy(
        record, portfolio_context(buy_add_trades_today=3, swap_buy_trades_today=2)
    )
    braked = evaluate_decision_policy(
        record,
        portfolio_context(
            buy_add_trades_today=5, swap_buy_trades_today=4, funded_by_same_review_sale=True
        ),
    )

    assert "daily_buy_add_limit_reached" not in under_limit.reasons
    assert "buy_add_circuit_breaker_tripped" in braked.reasons


def test_rejects_add_when_daily_buy_add_limit_reached():
    record = decision_record_with(decision="ADD")
    portfolio = portfolio_context(buy_add_trades_today=2)

    result = evaluate_decision_policy(record, portfolio)

    assert not result.approved
    assert "daily_buy_add_limit_reached" in result.reasons


def test_allows_third_buy_when_extraordinary_opportunity_is_justified():
    record = decision_record_with(
        extraordinary_opportunity=True,
        extraordinary_justification="A time-sensitive catalyst creates an unusual entry window.",
    )
    portfolio = portfolio_context(buy_add_trades_today=2)

    result = evaluate_decision_policy(record, portfolio)

    assert result.approved


def test_rejects_extraordinary_buy_at_absolute_brake():
    record = decision_record_with(
        extraordinary_opportunity=True,
        extraordinary_justification="A time-sensitive catalyst creates an unusual entry window.",
    )
    portfolio = portfolio_context(buy_add_trades_today=5)

    result = evaluate_decision_policy(record, portfolio)

    assert not result.approved
    assert "buy_add_circuit_breaker_tripped" in result.reasons


def test_red_extraordinary_buy_over_brake_only_trips_brake():
    record = decision_record_with(
        regime_state="RED",
        extraordinary_opportunity=True,
        extraordinary_justification="A time-sensitive catalyst creates an unusual entry window.",
    )
    portfolio = portfolio_context(buy_add_trades_today=5)

    result = evaluate_decision_policy(record, portfolio)

    assert not result.approved
    assert "buy_add_circuit_breaker_tripped" in result.reasons
    assert "buy_or_add_in_red_requires_extraordinary_opportunity" not in result.reasons


def test_allows_sell_when_buy_add_limit_reached():
    record = decision_record_with(decision="SELL")
    portfolio = portfolio_context(buy_add_trades_today=2, sell_trim_trades_today=0)

    result = evaluate_decision_policy(record, portfolio)

    assert result.approved


def test_rejects_sell_when_circuit_breaker_tripped():
    record = decision_record_with(decision="SELL")
    portfolio = portfolio_context(sell_trim_trades_today=10)

    result = evaluate_decision_policy(record, portfolio)

    assert not result.approved
    assert "sell_trim_circuit_breaker_tripped" in result.reasons


def test_allows_hold_when_all_limits_reached():
    record = decision_record_with(decision="HOLD")
    portfolio = portfolio_context(
        buy_add_trades_today=2,
        sell_trim_trades_today=10,
        holdings_count=10,
    )

    result = evaluate_decision_policy(record, portfolio)

    assert result.approved


def test_rejects_buy_at_max_holdings():
    record = valid_decision_record()
    portfolio = portfolio_context(holdings_count=10)

    result = evaluate_decision_policy(record, portfolio)

    assert not result.approved
    assert "max_holdings_reached" in result.reasons


def test_a_swap_buy_at_max_holdings_takes_the_slot_its_full_sale_frees():
    record = valid_decision_record()
    portfolio = portfolio_context(
        holdings_count=10,
        funded_by_same_review_sale=True,
        holding_freed_by_same_review_sale=True,
    )

    result = evaluate_decision_policy(record, portfolio)

    assert "max_holdings_reached" not in result.reasons


def test_allows_add_at_max_holdings():
    record = decision_record_with(decision="ADD")
    portfolio = portfolio_context(holdings_count=10)

    result = evaluate_decision_policy(record, portfolio)

    assert result.approved


def test_rejects_buy_exceeding_primary_theme_cap():
    record = valid_decision_record()
    portfolio = portfolio_context(primary_theme_weights={"ai_semiconductors": 0.55})

    result = evaluate_decision_policy(record, portfolio)

    assert not result.approved
    assert "primary_theme_concentration_exceeded" in result.reasons


def test_allows_buy_within_primary_theme_cap():
    record = valid_decision_record()
    portfolio = portfolio_context(primary_theme_weights={"ai_semiconductors": 0.40})

    result = evaluate_decision_policy(record, portfolio)

    assert result.approved


def test_portfolio_rules_skipped_without_context():
    record = valid_decision_record()

    result = evaluate_decision_policy(record)

    assert result.approved


def test_regime_check_skipped_without_true_regime():
    record = decision_record_with(regime_state="RED", operating_mode="DE_RISKING")

    result = evaluate_decision_policy(record)

    assert "regime_state_mismatch" not in result.reasons


def test_rejects_self_reported_regime_mismatch():
    record = valid_decision_record()

    result = evaluate_decision_policy(record, true_regime_state=RegimeState.RED)

    assert not result.approved
    assert "regime_state_mismatch" in result.reasons


def test_approves_when_self_reported_regime_matches_truth():
    record = decision_record_with(
        regime_state="RED",
        extraordinary_opportunity=True,
        extraordinary_justification="Panic selloff disconnected from evidence.",
    )

    result = evaluate_decision_policy(record, true_regime_state=RegimeState.RED)

    assert result.approved


def test_regime_mismatch_reported_even_when_underlying_decision_would_pass():
    record = decision_record_with(decision="SELL")

    result = evaluate_decision_policy(record, true_regime_state=RegimeState.RED)

    assert not result.approved
    assert result.reasons == ["regime_state_mismatch"]


def test_rejects_buy_with_no_upside_left_to_its_fully_priced_price():
    from datetime import UTC, datetime

    read_at = datetime(2026, 7, 1, 14, tzinfo=UTC)
    priced_in = decision_record_with(reference_price=265.0, reference_price_at=read_at)
    room_left = decision_record_with(reference_price=200.0, reference_price_at=read_at)

    rejected = evaluate_decision_policy(priced_in, portfolio_context())
    approved = evaluate_decision_policy(room_left, portfolio_context())

    assert "no_upside_to_realization" in rejected.reasons
    assert "no_upside_to_realization" not in approved.reasons


def test_a_buy_in_crisis_mode_needs_the_extraordinary_flag():
    record = valid_decision_record()

    ordinary = evaluate_decision_policy(record, portfolio_context(crisis_mode=True))
    extraordinary = evaluate_decision_policy(
        decision_record_with(
            extraordinary_opportunity=True, extraordinary_justification="A rare dislocation."
        ),
        portfolio_context(crisis_mode=True),
    )

    assert "buy_or_add_in_crisis_requires_extraordinary_opportunity" in ordinary.reasons
    assert "buy_or_add_in_crisis_requires_extraordinary_opportunity" not in extraordinary.reasons


@pytest.mark.xfail(strict=True, reason="049b")
def test_buys_already_pending_today_take_holding_slots():
    record = valid_decision_record()

    full = evaluate_decision_policy(
        record, portfolio_context(holdings_count=8, pending_buy_tickers=["AMD", "AVGO"])
    )
    own_pending = evaluate_decision_policy(
        record, portfolio_context(holdings_count=8, pending_buy_tickers=["AMD", "NVDA"])
    )

    assert "max_holdings_reached" in full.reasons
    assert own_pending.approved


@pytest.mark.xfail(strict=True, reason="049b")
def test_an_add_of_a_ticker_not_held_is_a_new_holding():
    record = decision_record_with(decision="ADD")
    others = [f"T{index}" for index in range(10)]

    unheld = evaluate_decision_policy(
        record, portfolio_context(holdings_count=10, held_tickers=others)
    )
    held = evaluate_decision_policy(
        record, portfolio_context(holdings_count=10, held_tickers=[*others[:9], "NVDA"])
    )

    assert "max_holdings_reached" in unheld.reasons
    assert held.approved


@pytest.mark.xfail(strict=True, reason="049b")
def test_theme_weight_counts_pending_buys_and_nets_out_a_same_theme_swap_sale():
    record = valid_decision_record()
    observed = {"ai_semiconductors": 0.40}

    pending = evaluate_decision_policy(
        record,
        portfolio_context(
            primary_theme_weights=observed,
            pending_primary_theme_weights={"ai_semiconductors": 0.15},
        ),
    )
    swapped = evaluate_decision_policy(
        record,
        portfolio_context(
            primary_theme_weights=observed,
            pending_primary_theme_weights={"ai_semiconductors": 0.15},
            swap_sold_theme_weights={"ai_semiconductors": 0.10},
        ),
    )

    assert "primary_theme_concentration_exceeded" in pending.reasons
    assert swapped.approved


@pytest.mark.xfail(strict=True, reason="049b")
def test_an_unvetted_emergent_theme_cannot_raise_exposure_but_never_blocks_an_exit():
    buy = decision_record_with(theme_ids=["emergent_theme"], primary_theme_id="emergent_theme")
    tagged = decision_record_with(theme_ids=["ai_semiconductors", "emergent_theme"])
    sale = decision_record_with(
        decision="SELL",
        theme_ids=["emergent_theme"],
        primary_theme_id="emergent_theme",
        proposed_target_weight=0.0,
        final_target_weight=0.0,
    )

    rejected = evaluate_decision_policy(buy)
    also_rejected = evaluate_decision_policy(tagged)
    exit_result = evaluate_decision_policy(sale)

    assert "emergent_theme_not_vetted" in rejected.reasons
    assert "emergent_theme_not_vetted" in also_rejected.reasons
    assert exit_result.approved


@pytest.mark.xfail(strict=True, reason="049b")
def test_the_crisis_rule_reports_a_missing_portfolio_instead_of_skipping():
    result = evaluate_decision_policy(valid_decision_record())

    crisis = next(
        check
        for check in result.checks
        if check.rule_id == "buy_or_add_in_crisis_requires_extraordinary_opportunity"
    )

    assert crisis.result == "missing_input"


def test_a_short_call_horizon_counts_from_its_new_york_day():
    # 22:00 in New York on June 10 is already June 11 in UTC.
    evening = short_watchlist(
        created_at="2026-06-11T02:00:00+00:00",
        short_removal_conditions={
            "cover_below": 150.0,
            "stop_above": 260.0,
            "review_by": "2026-07-11",
        },
    )

    result = evaluate_decision_policy(evening)

    assert "short_review_horizon_exceeded" in result.reasons


def test_every_catalogued_rule_is_evaluated_and_every_evaluated_rule_is_catalogued():
    from app.policy.catalog import RULE_LABELS, RULES

    result = evaluate_decision_policy(valid_decision_record(), portfolio_context())

    assert {check.rule_id for check in result.checks} == set(RULES) == set(RULE_LABELS)


@pytest.mark.xfail(strict=True, reason="049b")
def test_a_second_swap_at_the_holding_limit_counts_the_slot_the_first_swaps_sale_frees():
    record = valid_decision_record()
    # Ten held; AMD is pending, paired with an outright sale of a held line; this BUY's own sale
    # frees another slot.
    first_freed = portfolio_context(
        holdings_count=10,
        pending_buy_tickers=["AMD"],
        pending_freed_holdings=1,
        funded_by_same_review_sale=True,
        holding_freed_by_same_review_sale=True,
    )
    unpaired = portfolio_context(
        holdings_count=10,
        pending_buy_tickers=["AMD"],
        funded_by_same_review_sale=True,
        holding_freed_by_same_review_sale=True,
    )

    second = evaluate_decision_policy(record, first_freed)
    over = evaluate_decision_policy(record, unpaired)

    assert "max_holdings_reached" not in second.reasons
    assert "max_holdings_reached" in over.reasons
