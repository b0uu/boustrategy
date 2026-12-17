import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from app.policy.decision_policy import PortfolioContext
from app.schemas.live_execution import LivePortfolioSnapshot
from app.storage.short_watchlist import short_watchlist_history
from app.storage.watchlist import open_watchlist_entries
from app.x.calendar import NEW_YORK


@dataclass(frozen=True)
class Reservation:
    """An open purchase, and the sale its swap pairs it with, if any."""

    decision_id: str
    ticker: str
    primary_theme_id: str | None
    target: float
    sale_decision_id: str | None
    sale_ticker: str | None
    sale_target: float | None
    full_sale: bool


@dataclass(frozen=True)
class PortfolioBaseline:
    """Today's trades and open purchases as a review observed them, before any of its own."""

    buy_trades: int
    sell_trades: int
    swap_buy_trades: int
    reservations: tuple[Reservation, ...]


def open_purchases(
    conn: sqlite3.Connection,
    execution_profile_id: str,
    since: datetime,
    until: datetime,
    captured_at: datetime,
    runtime_attempt_id: str | None = None,
) -> tuple[Reservation, ...]:
    """Purchases created in the window that still reserve cash, a slot and theme weight: until
    they fail or are canceled, or have filled into the snapshot. ``runtime_attempt_id`` keeps
    only that attempt's own."""
    return tuple(
        Reservation(
            decision_id=decision_id,
            ticker=ticker,
            primary_theme_id=theme,
            target=target,
            sale_decision_id=sale_id,
            sale_ticker=sale_ticker,
            sale_target=sale_target,
            full_sale=sale_decision == "SELL" and sale_target == 0 and sale_order is not None,
        )
        for (
            decision_id,
            ticker,
            theme,
            target,
            sale_id,
            sale_ticker,
            sale_decision,
            sale_target,
            sale_order,
        ) in conn.execute(
            """
            SELECT o.decision_id, o.ticker, json_extract(d.record_json, '$.primary_theme_id'),
                   json_extract(d.record_json, '$.final_target_weight'), s.sell_decision_id,
                   sd.ticker, sd.decision, json_extract(sd.record_json, '$.final_target_weight'),
                   (SELECT so.order_intent_id FROM order_intents so
                    WHERE so.decision_id = s.sell_decision_id)
            FROM order_intents o JOIN decision_records d ON d.decision_id = o.decision_id
            LEFT JOIN swap_pairs s ON s.buy_decision_id = o.decision_id
            LEFT JOIN decision_records sd ON sd.decision_id = s.sell_decision_id
            WHERE o.execution_mode = 'LIVE' AND o.execution_profile_id = ? AND o.side = 'BUY'
              AND julianday(o.created_at) >= julianday(?)
              AND julianday(o.created_at) <= julianday(?)
              AND (? IS NULL OR d.runtime_attempt_id = ?)
              AND NOT EXISTS (
                  SELECT 1 FROM broker_execution_events e
                  WHERE e.order_intent_id = o.order_intent_id
                    AND julianday(e.occurred_at) <= julianday(?)
                    AND (e.status IN ('FAILED', 'CANCELED')
                         OR e.status = 'FILLED'
                            AND julianday(e.occurred_at) <= julianday(?)))
            ORDER BY o.decision_id
            """,
            (
                execution_profile_id,
                since.isoformat(),
                until.isoformat(),
                runtime_attempt_id,
                runtime_attempt_id,
                until.isoformat(),
                captured_at.isoformat(),
            ),
        )
    )


def trade_counts(
    conn: sqlite3.Connection,
    execution_profile_id: str,
    since: datetime,
    until: datetime,
    runtime_attempt_id: str | None = None,
) -> tuple[int, int, int]:
    """Orders created in the window as (buys and adds, sales and trims, swap buys)."""
    counts = dict(
        conn.execute(
            """
            SELECT o.side, COUNT(*) FROM order_intents o
            LEFT JOIN decision_records d ON d.decision_id = o.decision_id
            WHERE o.execution_mode = 'LIVE' AND o.execution_profile_id = ?
              AND julianday(o.created_at) >= julianday(?)
              AND julianday(o.created_at) <= julianday(?)
              AND (? IS NULL OR d.runtime_attempt_id = ?)
            GROUP BY o.side
            """,
            (
                execution_profile_id,
                since.isoformat(),
                until.isoformat(),
                runtime_attempt_id,
                runtime_attempt_id,
            ),
        ).fetchall()
    )
    swaps = conn.execute(
        """
        SELECT COUNT(*) FROM order_intents o JOIN swap_pairs s ON s.buy_decision_id = o.decision_id
        LEFT JOIN decision_records d ON d.decision_id = o.decision_id
        WHERE o.execution_mode = 'LIVE' AND o.execution_profile_id = ?
          AND julianday(o.created_at) >= julianday(?) AND julianday(o.created_at) <= julianday(?)
          AND (? IS NULL OR d.runtime_attempt_id = ?)
        """,
        (
            execution_profile_id,
            since.isoformat(),
            until.isoformat(),
            runtime_attempt_id,
            runtime_attempt_id,
        ),
    ).fetchone()[0]
    return counts.get("BUY", 0), counts.get("SELL", 0), swaps


def live_portfolio_context(
    conn: sqlite3.Connection,
    snapshot: LivePortfolioSnapshot,
    on_date: date,
    exclude_ticker: str | None = None,
    funded_by_sale: bool = False,
    frees_holding: bool = False,
    swap_sale: tuple[str, float] | None = None,
    *,
    crisis: bool,
    baseline: PortfolioBaseline | None = None,
    runtime_attempt_id: str | None = None,
) -> PortfolioContext:
    """The policy's portfolio facts for one decision on ``exclude_ticker``.

    ``swap_sale`` is the ticker and target weight of the same-review sale funding a swap buy.
    A runtime review passes the ``baseline`` it observed and is bound to, and only its own
    attempt's orders, made since, are read here and added to it once; ``crisis`` is likewise the
    bound verdict. Without a baseline, every order of the day counts.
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
    own = baseline is not None
    purchases = open_purchases(
        conn,
        snapshot.execution_profile_id,
        start,
        end,
        snapshot.captured_at,
        runtime_attempt_id if own else None,
    )
    buys, sells, swap_buys = trade_counts(
        conn, snapshot.execution_profile_id, start, end, runtime_attempt_id if own else None
    )
    if baseline is not None:
        purchases = baseline.reservations + purchases
        buys += baseline.buy_trades
        sells += baseline.sell_trades
        swap_buys += baseline.swap_buy_trades
    weights = {
        position.ticker: position.market_value / snapshot.account_equity for position in positions
    }
    # A buy counts against capacity until it fails or is canceled, or fills into the snapshot.
    # The decision's own ticker is the one being weighed.
    pending_targets: dict[str, tuple[str, float]] = {}
    # Held lines that an open swap buy is paired to sell outright, by that buy's ticker.
    outgoing: dict[str, set[str]] = {}
    for purchase in purchases:
        ticker = purchase.ticker
        if ticker != exclude_ticker and purchase.target > pending_targets.get(ticker, ("", 0.0))[1]:
            pending_targets[ticker] = (purchase.primary_theme_id or "", purchase.target)
        if (
            ticker != exclude_ticker
            and ticker not in weights
            and purchase.sale_ticker in weights
            and purchase.full_sale
        ):
            outgoing.setdefault(ticker, set()).add(purchase.sale_ticker or "")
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
    return PortfolioContext(
        holdings_count=len(positions),
        buy_add_trades_today=buys,
        swap_buy_trades_today=swap_buys,
        funded_by_same_review_sale=funded_by_sale,
        # A holding already on its way out for an open swap frees no second slot.
        holding_freed_by_same_review_sale=frees_holding
        and not (swap_sale is not None and any(swap_sale[0] in sold for sold in outgoing.values())),
        crisis_mode=crisis,
        sell_trim_trades_today=sells,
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
