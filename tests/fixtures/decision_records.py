from datetime import UTC, datetime
from typing import Any

from app.schemas.decision_record import InvestmentDecisionRecord


def valid_decision_record_data() -> dict[str, Any]:
    return {
        "decision_id": "dec_001",
        "created_at": datetime(2026, 6, 10, 12, 0, tzinfo=UTC),
        "ticker": "nvda",
        "asset_type": "EQUITY",
        "decision": "BUY",
        "theme_ids": ["ai_semiconductors"],
        "primary_theme_id": "ai_semiconductors",
        "strategy_belief_ids": ["SB-002"],
        "trigger_id": "trig_001",
        "operating_mode": "CAPITAL_DEPLOYMENT",
        "regime_state": "GREEN",
        "source_pack_id": "sp_001",
        "initial_thesis": "AI infrastructure demand supports further upside.",
        "counter_thesis": "The market may already price in strong demand.",
        "adversarial_refinement": "Position size should respect valuation risk.",
        "refined_thesis": "NVDA remains a direct AI infrastructure exposure with strong momentum.",
        "what_is_priced_in": "Continued AI capex strength.",
        "thesis_invalidation_criteria": ["AI capex guidance weakens materially."],
        "add_conditions": ["Evidence improves while regime remains GREEN."],
        "trim_conditions": ["Position exceeds target weight."],
        "exit_conditions": ["Thesis is invalidated."],
        "proposed_target_weight": 0.12,
        "final_target_weight": 0.12,
        "entry_price_max": 210.0,
        "realization_price_low": 260.0,
        "realization_price_high": 300.0,
        "invalidation_price": 150.0,
        "range_basis": "FY27 EPS $8.00 x 32.5 = $260 fully priced; x 37.5 = $300 overpriced.",
        "source_claims": [
            {
                "claim": "Company demand is linked to AI infrastructure spending.",
                "source_ids": ["src_001"],
                "source_type": "COMPANY_IR",
                "source_timestamp": datetime(2026, 6, 10, 10, 0, tzinfo=UTC),
                "confidence": 0.8,
                "public_safe": True,
            }
        ],
        "x_signal_usage": {
            "used": False,
            "usage_type": "IRRELEVANT",
            "summary": "",
            "confirmed_outside_x": False,
        },
        "public_summary": "BUY decision passed schema validation.",
        "internal_notes": "",
        "order_intent_id": None,
        "broker_execution_record_id": None,
    }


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


def submittable_decision_record_data() -> dict[str, Any]:
    """The fixture BUY as the trusted worker submits it: priced from a quote page, publicly told."""
    return {
        **valid_decision_record_data(),
        "reference_price": 200.0,
        "reference_price_at": datetime(2026, 6, 10, 11, 55, tzinfo=UTC),
        "public_narrative": public_story(),
    }


def watchlist_decision_record_data() -> dict[str, Any]:
    """The fixture idea put on the watchlist, as a live review after the close records it."""
    return {
        **submittable_decision_record_data(),
        "decision": "WATCHLIST",
        "proposed_target_weight": 0.0,
        "final_target_weight": 0.0,
    }


def valid_decision_record() -> InvestmentDecisionRecord:
    return InvestmentDecisionRecord.model_validate(valid_decision_record_data())


def decision_record_with(**overrides: object) -> InvestmentDecisionRecord:
    data = valid_decision_record_data()
    data.update(overrides)
    return InvestmentDecisionRecord.model_validate(data)
