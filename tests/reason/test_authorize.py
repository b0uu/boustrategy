from collections.abc import Mapping
from datetime import UTC, datetime

import pytest

from app.reason.codex_runner import RunnerFailure
from app.reason.live_context import PortfolioBaseline, Reservation
from app.reason.worker import (
    AccountFacts,
    Holding,
    NormalizedReview,
    Obligation,
    SettledReview,
    authorize,
)
from app.schemas.decision_record import InvestmentDecisionRecord
from app.schemas.live_execution import LivePortfolioSnapshot
from app.schemas.runtime import AuthoredOutput
from app.state.pipeline import DecisionStatus
from tests.reason.test_thesis_review_gate import decision

ACCOUNT = "0" * 16
AT = datetime(2026, 9, 23, 17, 0, tzinfo=UTC)


def _facts(
    holdings: Mapping[str, tuple[float, str]],
    reservations: tuple[Reservation, ...] = (),
) -> AccountFacts:
    """An observed account of $100 whose holdings map ticker to (weight, primary theme); the
    rest is cash."""
    snapshot = LivePortfolioSnapshot(
        portfolio_snapshot_id="snapshot",
        execution_profile_id="codex",
        broker_account_fingerprint=ACCOUNT,
        captured_at=AT,
        account_equity=100.0,
        buying_power=round(100.0 - sum(weight for weight, _ in holdings.values()) * 100, 2),
        positions=[
            {"ticker": ticker, "market_value": weight * 100, "primary_theme_id": theme}
            for ticker, (weight, theme) in holdings.items()
        ],
    )
    return AccountFacts(
        observed_at=AT,
        snapshot=snapshot,
        holdings={
            ticker: Holding(
                ticker=ticker,
                episode_id=f"live:{ACCOUNT}:{ticker}:{AT.isoformat()}",
                quantity=None,
                market_value=weight * 100,
                price=None,
                weight=weight,
                primary_theme_id=theme,
            )
            for ticker, (weight, theme) in holdings.items()
        },
        statements={},
        stated={},
        due=(),
        fills=(),
        sales=(),
        baseline=PortfolioBaseline(0, 0, 0, reservations),
        crisis=False,
        exposure={"over_exposed": False},
        market_moves={},
        holdbacks=(),
        short_calls=(),
    )


def _order(ticker: str, action: str, weight: float, theme: str = "t") -> InvestmentDecisionRecord:
    return decision("", ticker, action, weight).model_copy(
        update={"primary_theme_id": theme, "theme_ids": [theme]}
    )


def _settled(
    orders: list[InvestmentDecisionRecord],
    funding: Mapping[str, str] | None = None,
    rejected: frozenset[str] = frozenset(),
) -> SettledReview:
    """Policy approved every order and gave it an intent, unless ``rejected`` names it."""
    return SettledReview(
        final=AuthoredOutput(decisions=orders, public_summary="x"),
        outcomes={
            order.decision_id: (DecisionStatus.POLICY_REJECTED.value, (), False, None)
            if order.decision_id in rejected
            else (DecisionStatus.ORDER_INTENT_CREATED.value, (), True, None)
            for order in orders
        },
        excluded={},
        rejected={},
        funding=funding or {},
        holdback_closures=frozenset(),
    )


def _normalized(
    edges: Mapping[str, str] | None = None,
    owned: frozenset[str] = frozenset(),
    obligations: tuple[Obligation, ...] = (),
) -> NormalizedReview:
    return NormalizedReview(
        outcomes={},
        misdirected={},
        answered=frozenset(),
        suppressed={},
        owned=owned,
        obligations=obligations,
        edges=edges or {},
        funding_sales=frozenset((edges or {}).values()),
    )


# Ten holdings of 9% each, every one in its own theme, and 10% cash.
FULL_BOOK = {f"H{index}": (0.09, f"theme_{index}") for index in range(10)}


def _paired(incoming: str, outgoing: str) -> Reservation:
    """An open purchase of this session paired with an outright sale of a holding."""
    return Reservation(
        decision_id=f"open_{incoming.lower()}_{outgoing.lower()}",
        ticker=incoming,
        primary_theme_id="t",
        target=0.05,
        sale_decision_id=f"open_sell_{outgoing.lower()}",
        sale_ticker=outgoing,
        sale_target=0.0,
        full_sale=True,
    )


def test_an_eleventh_holding_without_a_freed_slot_is_blocked() -> None:
    # Finding 67: ten holdings, and an approved AMD purchase that frees nothing.
    buy = _order("AMD", "BUY", 0.05)

    with pytest.raises(ValueError, match="authorization failed"):
        authorize(_facts(FULL_BOOK), _normalized(), _settled([buy]))


def test_a_pending_entrant_paired_with_an_outright_sale_keeps_the_book_at_ten() -> None:
    # Ten holdings, an open AMD purchase paired with H0's outright sale, and a new ADD of H1, so
    # the capacity arithmetic runs.
    add = _order("H1", "ADD", 0.10)

    authorize(_facts(FULL_BOOK, (_paired("AMD", "H0"),)), _normalized(), _settled([add]))


def test_one_outgoing_holding_cannot_free_a_slot_for_two_entrants() -> None:
    # H0's outright sale is already paired with an open AMD purchase; a new INTC purchase
    # names it too.
    buy, sale = _order("INTC", "BUY", 0.05), _order("H0", "SELL", 0.0)

    with pytest.raises(ValueError, match="authorization failed"):
        authorize(
            _facts(FULL_BOOK, (_paired("AMD", "H0"),)),
            _normalized({buy.decision_id: sale.decision_id}, owned=frozenset({"H0"})),
            _settled([buy, sale], {buy.decision_id: sale.decision_id}),
        )


def test_two_reservations_for_one_incoming_ticker_free_one_slot() -> None:
    # Two open AMD purchases, each paired with an outright sale; a new INTC purchase would need
    # the second sale's slot, which AMD can't hand on.
    buy = _order("INTC", "BUY", 0.05)

    with pytest.raises(ValueError, match="authorization failed"):
        authorize(
            _facts(FULL_BOOK, (_paired("AMD", "H0"), _paired("AMD", "H1"))),
            _normalized(),
            _settled([buy]),
        )


def test_a_partial_trim_frees_no_slot() -> None:
    buy, trim = _order("AMD", "BUY", 0.05), _order("H0", "TRIM", 0.02)

    with pytest.raises(ValueError, match="authorization failed"):
        authorize(
            _facts(FULL_BOOK),
            _normalized({buy.decision_id: trim.decision_id}),
            _settled([buy, trim], {buy.decision_id: trim.decision_id}),
        )


@pytest.mark.parametrize(("theme", "authorized"), [("chips", False), ("cloud", True)])
def test_a_purchase_cannot_take_its_theme_past_the_limit(theme: str, authorized: bool) -> None:
    # Six chip holdings at 9% (54%), two others, 28% cash: an 8% chips purchase reaches 62%.
    holdings = {f"C{index}": (0.09, "chips") for index in range(6)} | {
        "O1": (0.09, "other"),
        "O2": (0.09, "other"),
    }
    buy = _order("AMD", "BUY", 0.08, theme)

    if authorized:
        authorize(_facts(holdings), _normalized(), _settled([buy]))
    else:
        with pytest.raises(ValueError, match="authorization failed"):
            authorize(_facts(holdings), _normalized(), _settled([buy]))


def test_an_inherited_cash_deficit_never_blocks_a_required_exit() -> None:
    # Open purchases already need 30% against 10% of cash; this review only sells H0, which its
    # invalidation requires.
    deficit = Reservation(
        decision_id="open_amd",
        ticker="AMD",
        primary_theme_id="t",
        target=0.30,
        sale_decision_id=None,
        sale_ticker=None,
        sale_target=None,
        full_sale=False,
    )
    sale = _order("H0", "SELL", 0.0)
    exit_owed = Obligation(
        kind="exit",
        ticker="H0",
        cause="invalidation",
        eligible=frozenset({sale.decision_id}),
        episode_id=f"live:{ACCOUNT}:H0:{AT.isoformat()}",
    )

    authorize(
        _facts(FULL_BOOK, (deficit,)), _normalized(obligations=(exit_owed,)), _settled([sale])
    )


def test_a_purchase_without_the_sale_its_dependency_names_is_blocked() -> None:
    nine = {ticker: value for ticker, value in FULL_BOOK.items() if ticker != "H9"}
    buy, sale = _order("AMD", "BUY", 0.05), _order("H0", "SELL", 0.0)

    with pytest.raises(ValueError, match="authorization failed"):
        authorize(_facts(nine), _normalized({buy.decision_id: sale.decision_id}), _settled([buy]))


def test_an_exit_answered_only_by_a_rejected_sale_is_insufficient_research() -> None:
    sale = _order("H0", "SELL", 0.0)
    exit_owed = Obligation(
        kind="exit",
        ticker="H0",
        cause="invalidation",
        eligible=frozenset({sale.decision_id}),
        episode_id=f"live:{ACCOUNT}:H0:{AT.isoformat()}",
    )

    with pytest.raises(RunnerFailure, match="insufficient_research"):
        authorize(
            _facts(FULL_BOOK),
            _normalized(obligations=(exit_owed,)),
            _settled([sale], rejected=frozenset({sale.decision_id})),
        )


def test_a_funding_relationship_the_normalized_review_never_validated_is_blocked() -> None:
    # Astra round 1, I9: a settled AMD -> H0 pairing with no normalized dependency would credit
    # H0's slot.
    buy, sale = _order("AMD", "BUY", 0.05), _order("H0", "SELL", 0.0)

    with pytest.raises(ValueError, match="authorization failed"):
        authorize(
            _facts(FULL_BOOK),
            _normalized(),
            _settled([buy, sale], {buy.decision_id: sale.decision_id}),
        )
