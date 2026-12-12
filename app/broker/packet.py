from datetime import UTC, datetime, time, timedelta
from decimal import ROUND_DOWN, Decimal

from app.orders.create_order_intent import INTENT_SIDES
from app.schemas.decision_record import AssetType, InvestmentDecisionRecord
from app.schemas.live_execution import BrokerPreflight, ExecutionProfile, LiveExecutionPacket
from app.schemas.order_intent import ExecutionMode, OrderIntent, OrderSide, OrderType
from app.x.calendar import NEW_YORK, is_session, session_close

# The packet's limit_price is the price guard: the worst price this order may fill at. It sits
# LIMIT_ALLOWANCE (1%, maintainer setting 2026-09-11) from an anchor, never past the decision's
# own entry bound. Fractional orders go to Robinhood as dollar-sized market orders, which it
# requires, so the executor re-reads the quote and refuses to place once it has drifted outside
# this guard. A buy anchors on the price the review read, so a price that ran away while the
# review reasoned stops it instead of being chased. A sell anchors on the executor's own fresh bid
# (maintainer decision 2026-09-24): the review reads its price minutes before submitting, and in a
# falling market a guard anchored there refused every exit exactly when it mattered.
LIMIT_ALLOWANCE = 0.01
# Quotes and spreads are least reliable in the first and last minutes of the session, and an
# order sent just before the close may not fill in it. A crisis sale may still go out late.
SESSION_EDGE_BUFFER = timedelta(minutes=15)
# Robinhood's smallest fractional order.
MIN_FRACTIONAL_NOTIONAL = Decimal("1.00")


def allowed_price(
    intent: OrderIntent, decision: InvestmentDecisionRecord, preflight: BrokerPreflight
) -> float | None:
    """The guard price, or None for a buy with no review price to anchor it."""
    if intent.side == OrderSide.BUY:
        if decision.reference_price is None:
            return None
        limit = round(decision.reference_price * (1 + LIMIT_ALLOWANCE), 2)
        bound = decision.entry_price_max
        return min(limit, bound) if bound is not None else limit
    limit = round(preflight.bid * (1 - LIMIT_ALLOWANCE), 2)
    floor = decision.entry_price_min
    return max(limit, floor) if floor is not None else limit


def build_execution_packet(
    intent: OrderIntent,
    decision: InvestmentDecisionRecord,
    profile: ExecutionProfile,
    preflight: BrokerPreflight,
    *,
    created_at: datetime | None = None,
    crisis: bool = False,
) -> LiveExecutionPacket:
    now = created_at or datetime.now(UTC)
    reasons: list[str] = []
    if not profile.enabled:
        reasons.append("live_profile_disabled")
    if intent.execution_mode != ExecutionMode.LIVE:
        reasons.append("intent_is_not_live")
    if (
        not intent.execution_profile_id
        or intent.execution_profile_id != profile.execution_profile_id
    ):
        reasons.append("intent_profile_mismatch")
    if preflight.execution_profile_id != profile.execution_profile_id:
        reasons.append("preflight_profile_mismatch")
    if preflight.broker_account_fingerprint != profile.broker_account_fingerprint:
        reasons.append("broker_account_mismatch")
    if intent.decision_id != decision.decision_id or intent.ticker != decision.ticker:
        reasons.append("decision_intent_mismatch")
    expected_side = INTENT_SIDES.get(decision.decision)
    if intent.side != expected_side or intent.target_weight != decision.final_target_weight:
        reasons.append("decision_intent_mismatch")
    if preflight.ticker != intent.ticker:
        reasons.append("preflight_ticker_mismatch")
    if decision.asset_type != AssetType.EQUITY:
        reasons.append("live_asset_type_not_allowed")
    if intent.order_type != OrderType.LIMIT:
        reasons.append("live_order_type_not_allowed")
    if not preflight.tradable:
        reasons.append("ticker_not_tradable")
    if not preflight.fractionable:
        reasons.append("ticker_not_fractionable")
    local = now.astimezone(NEW_YORK)
    close = session_close(local.date()) if is_session(local.date()) else None
    opened = datetime.combine(local.date(), time(9, 30), NEW_YORK)
    if not preflight.regular_market_hours or close is None or not opened <= local < close:
        reasons.append("outside_regular_market_hours")
    elif local < opened + SESSION_EDGE_BUFFER or (
        local > close - SESSION_EDGE_BUFFER and not (crisis and intent.side == OrderSide.SELL)
    ):
        reasons.append("near_session_open_or_close")
    # In a crisis the account only buys what the review called extraordinary.
    if crisis and intent.side == OrderSide.BUY and not decision.extraordinary_opportunity:
        reasons.append("crisis_blocks_ordinary_buy")
    if preflight.quote_at > now:
        reasons.append("quote_timestamp_in_future")
    quote_age = (now - preflight.quote_at).total_seconds()
    if quote_age >= profile.max_quote_age_seconds:
        reasons.append("stale_quote")

    midpoint = (preflight.bid + preflight.ask) / 2
    spread_bps = (preflight.ask - preflight.bid) / midpoint * 10_000
    # Spreads widen in a panic; getting out may cost more of one than getting in ever should.
    spread_cap = (
        profile.crisis_max_spread_bps
        if crisis and intent.side == OrderSide.SELL
        else profile.max_spread_bps
    )
    if spread_bps > spread_cap:
        reasons.append("spread_too_wide")

    guard = allowed_price(intent, decision, preflight)
    if intent.side == OrderSide.BUY:
        if decision.reference_price is None:
            reasons.append("missing_reference_price")
        if decision.entry_price_max is None:
            reasons.append("missing_entry_price_band")
        elif preflight.ask > decision.entry_price_max:
            reasons.append("price_above_entry_band")
        elif guard is not None and preflight.ask > guard:
            reasons.append("price_above_allowed_range")
    elif decision.entry_price_min is not None and preflight.bid < decision.entry_price_min:
        reasons.append("price_below_exit_band")
    elif guard is not None and preflight.bid < guard:
        reasons.append("price_below_allowed_range")

    target_value = Decimal(str(intent.target_weight)) * Decimal(str(preflight.account_equity))
    delta_value = target_value - Decimal(str(preflight.current_position_value))
    # Every check runs on the cents the order will carry, rounded toward the smaller order, so a
    # fraction of a cent can neither make an order nor round it past the cash or the brake.
    notional = abs(delta_value).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    if intent.side == OrderSide.BUY and (delta_value <= 0 or notional == 0):
        reasons.append("buy_has_non_positive_delta")
    if intent.side == OrderSide.SELL and (delta_value >= 0 or notional == 0):
        reasons.append("sell_has_non_negative_delta")
    if notional > Decimal(str(profile.max_order_notional)):
        reasons.append("max_order_notional_exceeded")
    if intent.side == OrderSide.BUY and notional > Decimal(str(preflight.buying_power)):
        reasons.append("insufficient_buying_power")
    # A full exit may sell whatever is left; any other order under $1 that isn't a whole share
    # at the guard is one the broker refuses.
    if (
        0 < notional < MIN_FRACTIONAL_NOTIONAL
        and intent.target_weight > 0
        and (guard is None or notional < Decimal(str(guard)))
    ):
        reasons.append("notional_below_minimum")

    if reasons or guard is None:
        raise ValueError(",".join(reasons))

    return LiveExecutionPacket(
        execution_packet_id=(
            f"ep_{profile.execution_profile_id}_{intent.order_intent_id}_"
            f"{now.strftime('%Y%m%dT%H%M%S%fZ')}"
        ),
        order_intent_id=intent.order_intent_id,
        decision_id=intent.decision_id,
        execution_profile_id=profile.execution_profile_id,
        agent_provider=profile.agent_provider,
        account_alias=profile.account_alias,
        created_at=now,
        expires_at=preflight.quote_at + timedelta(seconds=profile.max_quote_age_seconds),
        ticker=intent.ticker,
        side=intent.side,
        order_type=intent.order_type,
        target_weight=intent.target_weight,
        account_equity=preflight.account_equity,
        current_position_value=preflight.current_position_value,
        notional=float(notional),
        limit_price=guard,
        quote_at=preflight.quote_at,
        spread_bps=spread_bps,
        require_human_approval=profile.require_human_approval,
    )
