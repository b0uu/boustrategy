import sqlite3
from datetime import UTC, date, datetime, time, timedelta

from app.policy.decision_policy import PortfolioContext
from app.schemas.live_execution import LivePortfolioSnapshot
from app.storage.crisis import crisis_reasons
from app.storage.short_watchlist import short_watchlist_history
from app.storage.watchlist import open_watchlist_entries
from app.x.calendar import NEW_YORK


def live_portfolio_context(
    conn: sqlite3.Connection,
    snapshot: LivePortfolioSnapshot,
    on_date: date,
    exclude_ticker: str | None = None,
    funded_by_sale: bool = False,
    frees_holding: bool = False,
    swap_sale: tuple[str, float] | None = None,
) -> PortfolioContext:
    """The policy's portfolio facts for one decision on ``exclude_ticker``.

    ``swap_sale`` is the ticker and target weight of the same-review sale funding a swap buy.
    """
    positions = [position for position in snapshot.positions if position.market_value > 0]
    missing_themes = [position.ticker for position in positions if not position.primary_theme_id]
    if missing_themes:
        raise ValueError(f"positions missing primary theme: {','.join(missing_themes)}")

    total_position_value = sum(position.market_value for position in positions)
    floating_point_tolerance = max(1e-6, snapshot.account_equity * 1e-9)
    if total_position_value > snapshot.account_equity + floating_point_tolerance:
        raise ValueError("position value exceeds account equity")

    theme_weights: dict[str, float] = {}
    for position in positions:
        if position.ticker != exclude_ticker:
            theme = position.primary_theme_id
            theme_weights[theme] = (
                theme_weights.get(theme, 0.0) + position.market_value / snapshot.account_equity
            )

    start = datetime.combine(on_date, time.min, NEW_YORK).astimezone(UTC)
    end = datetime.combine(on_date + timedelta(days=1), time.min, NEW_YORK).astimezone(UTC)
    counts = dict(
        conn.execute(
            """
            SELECT side, COUNT(*) FROM order_intents
            WHERE execution_mode = 'LIVE' AND execution_profile_id = ?
              AND julianday(created_at) >= julianday(?) AND julianday(created_at) < julianday(?)
            GROUP BY side
            """,
            (snapshot.execution_profile_id, start.isoformat(), end.isoformat()),
        ).fetchall()
    )
    weights = {
        position.ticker: position.market_value / snapshot.account_equity for position in positions
    }
    # A buy counts against capacity until it fails or is canceled: one that filled after this
    # snapshot isn't in it yet. The decision's own ticker is the one being weighed.
    pending_targets: dict[str, tuple[str, float]] = {}
    # Held lines that an open swap buy is paired to sell outright, by that buy's ticker.
    outgoing: dict[str, set[str]] = {}
    for ticker, theme, target, sold, sale_decision, sale_target, sale_order in conn.execute(
        """
        SELECT o.ticker, json_extract(d.record_json, '$.primary_theme_id'),
               json_extract(d.record_json, '$.final_target_weight'), sd.ticker, sd.decision,
               json_extract(sd.record_json, '$.final_target_weight'), so.order_intent_id
        FROM order_intents o JOIN decision_records d ON d.decision_id = o.decision_id
        LEFT JOIN swap_pairs s ON s.buy_decision_id = o.decision_id
        LEFT JOIN decision_records sd ON sd.decision_id = s.sell_decision_id
        LEFT JOIN order_intents so ON so.decision_id = s.sell_decision_id
        LEFT JOIN broker_execution_records r ON r.order_intent_id = o.order_intent_id
        WHERE o.execution_mode = 'LIVE' AND o.execution_profile_id = ? AND o.side = 'BUY'
          AND julianday(o.created_at) >= julianday(?) AND julianday(o.created_at) < julianday(?)
          AND (r.broker_execution_record_id IS NULL OR COALESCE((
              SELECT e.status FROM broker_execution_events e
              WHERE e.broker_execution_record_id = r.broker_execution_record_id
              ORDER BY julianday(e.occurred_at) DESC, e.rowid DESC LIMIT 1), '')
              NOT IN ('FAILED', 'CANCELED'))
        """,
        (snapshot.execution_profile_id, start.isoformat(), end.isoformat()),
    ):
        if ticker != exclude_ticker and target > pending_targets.get(ticker, ("", 0.0))[1]:
            pending_targets[ticker] = (theme, target)
        if (
            ticker != exclude_ticker
            and ticker not in weights
            and sold in weights
            and sale_decision == "SELL"
            and sale_target == 0
            and sale_order is not None
        ):
            outgoing.setdefault(ticker, set()).add(sold)
    # Each credited slot offsets one distinct incoming holding, so repeated buys of one ticker
    # can't free more slots than they take, and no other buy can spend an unfilled sale's slot.
    credited: set[str] = set()
    for incoming in sorted(outgoing):
        free = sorted(outgoing[incoming] - credited)
        if free:
            credited.add(free[0])
    pending_theme_weights: dict[str, float] = {}
    for ticker, (theme, target) in pending_targets.items():
        pending_theme_weights[theme] = pending_theme_weights.get(theme, 0.0) + max(
            0.0, target - weights.get(ticker, 0.0)
        )
    themes = {position.ticker: position.primary_theme_id for position in positions}
    swap_sold_theme_weights = (
        {themes[swap_sale[0]]: max(0.0, weights[swap_sale[0]] - swap_sale[1])}
        if swap_sale is not None and swap_sale[0] in weights
        else {}
    )
    swap_buys = conn.execute(
        """
        SELECT COUNT(*) FROM order_intents o JOIN swap_pairs s ON s.buy_decision_id = o.decision_id
        WHERE o.execution_mode = 'LIVE' AND o.execution_profile_id = ?
          AND julianday(o.created_at) >= julianday(?) AND julianday(o.created_at) < julianday(?)
        """,
        (snapshot.execution_profile_id, start.isoformat(), end.isoformat()),
    ).fetchone()[0]
    return PortfolioContext(
        holdings_count=len(positions),
        buy_add_trades_today=counts.get("BUY", 0),
        swap_buy_trades_today=swap_buys,
        funded_by_same_review_sale=funded_by_sale,
        # A holding already on its way out for an open swap frees no second slot.
        holding_freed_by_same_review_sale=frees_holding
        and not (swap_sale is not None and any(swap_sale[0] in sold for sold in outgoing.values())),
        crisis_mode=bool(crisis_reasons(conn, snapshot, snapshot.captured_at)),
        sell_trim_trades_today=counts.get("SELL", 0),
        primary_theme_weights=theme_weights,
        pending_buy_tickers=sorted(pending_targets.keys() - weights.keys()),
        pending_freed_holdings=len(credited),
        pending_primary_theme_weights=pending_theme_weights,
        swap_sold_theme_weights=swap_sold_theme_weights,
        held_tickers=sorted(weights),
        short_watchlist_tickers=sorted(
            call.ticker
            for call in short_watchlist_history(conn, "LIVE", snapshot.execution_profile_id)
            if call.removed_at is None
        ),
        watchlist_entries={
            ticker: entry.entry_price_max
            for ticker, entry in open_watchlist_entries(
                conn, "LIVE", snapshot.execution_profile_id
            ).items()
        },
    )
