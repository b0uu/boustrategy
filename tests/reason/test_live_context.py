import json
from contextlib import closing
from datetime import UTC, date, datetime

import pytest

from app.reason.live_context import live_portfolio_context
from app.schemas.live_execution import LivePortfolioSnapshot
from app.storage.database import connect


def _snapshot(profile_id: str, positions: list[dict[str, object]]) -> LivePortfolioSnapshot:
    return LivePortfolioSnapshot(
        portfolio_snapshot_id=f"snap_{profile_id}",
        execution_profile_id=profile_id,
        broker_account_fingerprint="0" * 16,
        captured_at=datetime(2026, 8, 27, 20, tzinfo=UTC),
        account_equity=100,
        buying_power=50,
        positions=positions,
    )


def test_live_context_isolates_profile_quotas_and_positions() -> None:
    conn = connect(":memory:")
    conn.executemany(
        """
        INSERT INTO order_intents
            (order_intent_id, decision_id, created_at, ticker, side, execution_mode,
             execution_profile_id, intent_json)
        VALUES (?, ?, '2026-08-27T20:00:00Z', 'NVDA', 'BUY', 'LIVE', ?, '{}')
        """,
        [
            ("oi_codex_1", "d_codex_1", "codex"),
            ("oi_codex_2", "d_codex_2", "codex"),
            ("oi_claude", "d_claude", "claude"),
        ],
    )
    codex = _snapshot(
        "codex", [{"ticker": "NVDA", "market_value": 20, "primary_theme_id": "chips"}]
    )
    claude = _snapshot(
        "claude", [{"ticker": "MSFT", "market_value": 30, "primary_theme_id": "cloud"}]
    )

    codex_context = live_portfolio_context(conn, codex, date(2026, 8, 27))
    claude_context = live_portfolio_context(conn, claude, date(2026, 8, 27))

    assert codex_context.buy_add_trades_today == 2
    assert claude_context.buy_add_trades_today == 1
    assert codex_context.primary_theme_weights == {"chips": 0.2}
    assert claude_context.primary_theme_weights == {"cloud": 0.3}
    conn.close()


def test_live_context_fails_closed_for_unknown_holding() -> None:
    snapshot = _snapshot("codex", [{"ticker": "NVDA", "market_value": 20, "primary_theme_id": ""}])

    with pytest.raises(ValueError, match="missing primary theme"):
        with closing(connect(":memory:")) as conn:
            live_portfolio_context(conn, snapshot, date(2026, 8, 27))


def test_live_context_rejects_position_value_above_equity() -> None:
    snapshot = _snapshot(
        "codex", [{"ticker": "NVDA", "market_value": 101, "primary_theme_id": "chips"}]
    )

    with pytest.raises(ValueError, match="exceeds account equity"):
        with closing(connect(":memory:")) as conn:
            live_portfolio_context(conn, snapshot, date(2026, 8, 27))


@pytest.mark.xfail(strict=True, reason="049b")
def test_live_context_reserves_open_buys_and_a_swap_sale_apart_from_the_snapshot() -> None:
    conn = connect(":memory:")
    for ticker, decision, target in (
        ("AMD", "BUY", 0.12),
        ("NVDA", "ADD", 0.25),
        ("AVGO", "BUY", 0.10),
        ("TSM", "BUY", 0.10),
    ):
        conn.execute(
            "INSERT INTO decision_records (decision_id, created_at, ticker, decision, record_json) "
            "VALUES (?, '2026-08-27T15:00:00Z', ?, ?, ?)",
            (
                f"d_{ticker}",
                ticker,
                decision,
                json.dumps({"primary_theme_id": "chips", "final_target_weight": target}),
            ),
        )
        conn.execute(
            "INSERT INTO order_intents (order_intent_id, decision_id, created_at, ticker, side, "
            "execution_mode, execution_profile_id, intent_json) "
            "VALUES (?, ?, '2026-08-27T15:00:00Z', ?, 'BUY', 'LIVE', 'codex', '{}')",
            (f"oi_{ticker}", f"d_{ticker}", ticker),
        )
    # AVGO's order failed at the broker, so it holds no capacity.
    conn.execute(
        "INSERT INTO broker_execution_records VALUES ('ber_avgo', 'oi_AVGO', 'pkt', 'codex', "
        "'main', '2026-08-27T15:01:00Z', 'AVGO', 'BUY', 'FAILED', 'bo_avgo', '{}')"
    )
    conn.execute(
        "INSERT INTO broker_execution_events VALUES ('bee_avgo', 'ber_avgo', 'oi_AVGO', 'pkt', "
        "'codex', 'FAILED', '2026-08-27T15:02:00Z', '', '{}')"
    )
    snapshot = _snapshot(
        "codex",
        [
            {"ticker": "NVDA", "market_value": 20, "primary_theme_id": "chips"},
            {"ticker": "MU", "market_value": 10, "primary_theme_id": "memory"},
        ],
    )

    context = live_portfolio_context(  # type: ignore[call-arg]
        conn, snapshot, date(2026, 8, 27), exclude_ticker="TSM", swap_sale=("MU", 0.0)
    )

    assert context.holdings_count == 2
    assert context.primary_theme_weights == {"chips": 0.2, "memory": 0.1}
    assert context.pending_buy_tickers == ["AMD"]  # type: ignore[attr-defined]
    assert context.pending_primary_theme_weights == pytest.approx({"chips": 0.17})  # type: ignore[attr-defined]
    assert context.swap_sold_theme_weights == pytest.approx({"memory": 0.1})  # type: ignore[attr-defined]
    assert context.held_tickers == ["MU", "NVDA"]  # type: ignore[attr-defined]
    conn.close()


@pytest.mark.xfail(strict=True, reason="049b")
def test_live_context_counts_held_lines_a_pending_swap_buy_sells_outright() -> None:
    conn = connect(":memory:")
    for decision_id, ticker, decision, target, side in (
        ("d_amd", "AMD", "BUY", 0.1, "BUY"),
        ("d_mu", "MU", "SELL", 0.0, "SELL"),
        ("d_avgo", "AVGO", "BUY", 0.1, "BUY"),
        ("d_nvda", "NVDA", "SELL", 0.05, "SELL"),
    ):
        conn.execute(
            "INSERT INTO decision_records (decision_id, created_at, ticker, decision, record_json) "
            "VALUES (?, '2026-08-27T15:00:00Z', ?, ?, ?)",
            (
                decision_id,
                ticker,
                decision,
                json.dumps({"primary_theme_id": "chips", "final_target_weight": target}),
            ),
        )
        conn.execute(
            "INSERT INTO order_intents (order_intent_id, decision_id, created_at, ticker, side, "
            "execution_mode, execution_profile_id, intent_json) "
            "VALUES (?, ?, '2026-08-27T15:00:00Z', ?, ?, 'LIVE', 'codex', '{}')",
            (f"oi_{decision_id}", decision_id, ticker, side),
        )
    # AMD waits on an outright sale of MU; AVGO on a partial sale of NVDA, which frees no slot.
    conn.executemany(
        "INSERT INTO swap_pairs (buy_decision_id, sell_decision_id, created_at) "
        "VALUES (?, ?, '2026-08-27T15:00:00Z')",
        [("d_amd", "d_mu"), ("d_avgo", "d_nvda")],
    )
    snapshot = _snapshot(
        "codex",
        [
            {"ticker": "NVDA", "market_value": 20, "primary_theme_id": "chips"},
            {"ticker": "MU", "market_value": 10, "primary_theme_id": "memory"},
        ],
    )

    context = live_portfolio_context(conn, snapshot, date(2026, 8, 27), exclude_ticker="TSM")

    assert context.pending_buy_tickers == ["AMD", "AVGO"]  # type: ignore[attr-defined]
    assert context.pending_freed_holdings == 1  # type: ignore[attr-defined]
    conn.close()


@pytest.mark.xfail(strict=True, reason="049b")
def test_one_pending_holding_offsets_one_outgoing_slot_however_many_sales_pair_with_it() -> None:
    conn = connect(":memory:")
    for decision_id, ticker, decision, target, side in (
        ("d_amd_1", "AMD", "BUY", 0.1, "BUY"),
        ("d_amd_2", "AMD", "BUY", 0.1, "BUY"),
        ("d_mu", "MU", "SELL", 0.0, "SELL"),
        ("d_tsm", "TSM", "SELL", 0.0, "SELL"),
    ):
        conn.execute(
            "INSERT INTO decision_records (decision_id, created_at, ticker, decision, record_json) "
            "VALUES (?, '2026-08-27T15:00:00Z', ?, ?, ?)",
            (
                decision_id,
                ticker,
                decision,
                json.dumps({"primary_theme_id": "chips", "final_target_weight": target}),
            ),
        )
        conn.execute(
            "INSERT INTO order_intents (order_intent_id, decision_id, created_at, ticker, side, "
            "execution_mode, execution_profile_id, intent_json) "
            "VALUES (?, ?, '2026-08-27T15:00:00Z', ?, ?, 'LIVE', 'codex', '{}')",
            (f"oi_{decision_id}", decision_id, ticker, side),
        )
    conn.executemany(
        "INSERT INTO swap_pairs (buy_decision_id, sell_decision_id, created_at) "
        "VALUES (?, ?, '2026-08-27T15:00:00Z')",
        [("d_amd_1", "d_mu"), ("d_amd_2", "d_tsm")],
    )
    snapshot = _snapshot(
        "codex",
        [
            {"ticker": "MU", "market_value": 10, "primary_theme_id": "memory"},
            {"ticker": "TSM", "market_value": 10, "primary_theme_id": "foundry"},
        ],
    )

    context = live_portfolio_context(conn, snapshot, date(2026, 8, 27), exclude_ticker="INTC")

    assert (context.pending_buy_tickers, context.pending_freed_holdings) == (["AMD"], 1)  # type: ignore[attr-defined]
    conn.close()


@pytest.mark.xfail(strict=True, reason="049b")
def test_a_paired_sale_frees_no_slot_until_it_has_an_order() -> None:
    conn = connect(":memory:")
    for decision_id, ticker, decision, target in (
        ("d_amd", "AMD", "BUY", 0.1),
        ("d_mu", "MU", "SELL", 0.0),
    ):
        conn.execute(
            "INSERT INTO decision_records (decision_id, created_at, ticker, decision, record_json) "
            "VALUES (?, '2026-08-27T15:00:00Z', ?, ?, ?)",
            (
                decision_id,
                ticker,
                decision,
                json.dumps({"primary_theme_id": "chips", "final_target_weight": target}),
            ),
        )
    conn.execute(
        "INSERT INTO order_intents (order_intent_id, decision_id, created_at, ticker, side, "
        "execution_mode, execution_profile_id, intent_json) "
        "VALUES ('oi_amd', 'd_amd', '2026-08-27T15:00:00Z', 'AMD', 'BUY', 'LIVE', 'codex', '{}')"
    )
    conn.execute(
        "INSERT INTO swap_pairs (buy_decision_id, sell_decision_id, created_at) "
        "VALUES ('d_amd', 'd_mu', '2026-08-27T15:00:00Z')"
    )
    snapshot = _snapshot(
        "codex", [{"ticker": "MU", "market_value": 10, "primary_theme_id": "memory"}]
    )

    context = live_portfolio_context(conn, snapshot, date(2026, 8, 27), exclude_ticker="INTC")

    assert context.pending_freed_holdings == 0  # type: ignore[attr-defined]
    conn.close()


@pytest.mark.xfail(strict=True, reason="049b")
def test_a_sale_already_freeing_a_slot_for_an_open_swap_frees_none_for_another() -> None:
    conn = connect(":memory:")
    for decision_id, ticker, decision, target, side in (
        ("d_avgo", "AVGO", "BUY", 0.1, "BUY"),
        ("d_mu", "MU", "SELL", 0.0, "SELL"),
    ):
        conn.execute(
            "INSERT INTO decision_records (decision_id, created_at, ticker, decision, record_json) "
            "VALUES (?, '2026-08-27T15:00:00Z', ?, ?, ?)",
            (
                decision_id,
                ticker,
                decision,
                json.dumps({"primary_theme_id": "chips", "final_target_weight": target}),
            ),
        )
        conn.execute(
            "INSERT INTO order_intents (order_intent_id, decision_id, created_at, ticker, side, "
            "execution_mode, execution_profile_id, intent_json) "
            "VALUES (?, ?, '2026-08-27T15:00:00Z', ?, ?, 'LIVE', 'codex', '{}')",
            (f"oi_{decision_id}", decision_id, ticker, side),
        )
    conn.execute(
        "INSERT INTO swap_pairs (buy_decision_id, sell_decision_id, created_at) "
        "VALUES ('d_avgo', 'd_mu', '2026-08-27T15:00:00Z')"
    )
    snapshot = _snapshot(
        "codex", [{"ticker": "MU", "market_value": 10, "primary_theme_id": "memory"}]
    )

    context = live_portfolio_context(  # type: ignore[call-arg]
        conn,
        snapshot,
        date(2026, 8, 27),
        exclude_ticker="AMD",
        funded_by_sale=True,
        frees_holding=True,
        swap_sale=("MU", 0.0),
    )

    assert context.pending_freed_holdings == 1  # type: ignore[attr-defined]
    assert context.holding_freed_by_same_review_sale is False
    conn.close()
