import math
from datetime import UTC, date, datetime, timedelta

import pytest

from app.prices.cache import PriceBar
from app.regime.exposure_backtest import (
    Session,
    current_bands,
    max_drawdown,
    phased_bands,
    raw_capped_bands,
    red_spells,
    render_comparison,
    simulate,
    total_return_sessions,
)
from app.regime.rules import Component, RegimeScore
from app.schemas.decision_record import RegimeState

G, Y, R = RegimeState.GREEN, RegimeState.YELLOW, RegimeState.RED
DAY = date(2026, 1, 1)


def _history(
    states: list[RegimeState], raw: list[RegimeState] | None = None, slopes: list[int] | None = None
) -> list[tuple[date, RegimeState, RegimeScore]]:
    raw = raw or states
    slopes = slopes or [1] * len(states)
    return [
        (
            DAY + timedelta(days=i),
            state,
            RegimeScore(raw[i], 0, {"spy_trend_slope": Component(0.0, slopes[i])}),
        )
        for i, state in enumerate(states)
    ]


def _sessions(prices: list[tuple[float, float]], cash_return: float = 0.0) -> list[Session]:
    return [
        Session(DAY + timedelta(days=i), open_, close, cash_return)
        for i, (open_, close) in enumerate(prices)
    ]


def _bar(ticker: str, day: date, open_: float, close: float, adj_close: float) -> PriceBar:
    return PriceBar(
        ticker=ticker,
        bar_date=day,
        open=open_,
        high=max(open_, close),
        low=min(open_, close),
        close=close,
        adj_close=adj_close,
        volume=1,
        source="test",
        fetched_at=datetime(2026, 7, 1, tzinfo=UTC),
    )


def test_a_signal_trades_at_the_next_open_not_its_own_close() -> None:
    # RED is known at the second close, so the third session's gap down is still suffered in
    # full and only its intraday fall is cushioned.
    sessions = _sessions([(100, 100), (100, 100), (80, 40)])
    result = simulate(sessions, [(0.8, 1.0), (0.0, 0.2), (0.0, 0.2)], cost_bps=0)
    assert result.exposure[1] == 1.0
    assert result.equity[2] == pytest.approx(0.8 * (0.8 + 0.2 * 0.5))
    assert result.trades == 1


def test_no_trade_inside_the_band_and_edge_or_middle_outside_it() -> None:
    sessions = _sessions([(100, 100)] * 4)
    bands = [(0.4, 0.7), (0.4, 0.7), (0.8, 1.0), (0.8, 1.0)]
    edge = simulate(sessions, bands, cost_bps=0)
    assert edge.exposure == pytest.approx([1.0, 0.7, 0.7, 0.8])
    assert edge.trades == 2
    assert edge.turnover == pytest.approx(0.4)
    middle = simulate(sessions, bands, cost_bps=0, target="middle")
    assert middle.exposure == pytest.approx([1.0, 0.55, 0.55, 0.9])


def test_costs_are_paid_and_the_trade_still_lands_on_target() -> None:
    result = simulate(_sessions([(100, 100)] * 2), [(0.0, 0.2)] * 2, cost_bps=100)
    assert result.exposure[1] == pytest.approx(0.2)
    assert result.equity[1] == pytest.approx(1 - 0.01 * result.turnover)
    full = simulate(_sessions([(100, 100)] * 3), [(0.0, 0.2), (1.0, 1.0), (1.0, 1.0)], cost_bps=100)
    assert full.exposure[2] == pytest.approx(1.0)


def test_cash_earns_only_on_balances_held_overnight() -> None:
    result = simulate(_sessions([(100, 100)] * 3, 0.01), [(0.0, 0.0)] * 3, cost_bps=0)
    assert result.equity == pytest.approx([1.0, 1.0, 1.01])


def test_raw_cap_lowers_both_edges() -> None:
    history = _history([G, G, Y], raw=[G, R, G])
    assert raw_capped_bands(history) == [(0.8, 1.0), (0.2, 0.2), (0.4, 0.7)]
    assert current_bands(history) == [(0.8, 1.0), (0.8, 1.0), (0.4, 0.7)]


def test_phased_red_confirms_by_age_and_resets_after_the_spell() -> None:
    bands = phased_bands(_history([R, R, R, Y, R]), phase_sessions=2)
    assert bands == [(0.3, 0.5), (0.3, 0.5), (0.0, 0.2), (0.4, 0.7), (0.3, 0.5)]


def test_phased_red_confirms_by_slope_and_stays_confirmed() -> None:
    bands = phased_bands(_history([R, R, R], slopes=[1, -1, 1]))
    assert bands == [(0.3, 0.5), (0.0, 0.2), (0.0, 0.2)]


def test_red_spells_cover_closed_and_open_spells() -> None:
    assert red_spells(_history([G, R, R, Y, R, R])) == [(1, 3), (4, 5)]
    assert red_spells(_history([G, R])) == []


def test_drawdown_and_adjusted_prices() -> None:
    assert max_drawdown([1.0, 2.0, 1.0, 3.0]) == -0.5
    days = [DAY, DAY + timedelta(days=1)]
    # A 2-for-1 adjustment applies to the open as well as the close.
    bars = [_bar("QQQ", days[0], 90, 100, 50), _bar("QQQ", days[1], 55, 60, 60)]
    sessions, missing = total_return_sessions(bars, [], days)
    assert (sessions[0].open, sessions[0].close) == (45, 50)
    assert missing == 1
    with pytest.raises(ValueError, match="no adjusted proxy bar"):
        total_return_sessions(bars[:1], [], days)


def test_report_renders_every_policy() -> None:
    history = _history([G] * 10 + [R] * 30 + [Y] * 5 + [G] * 15)
    bars = []
    for i, row in enumerate(history):
        price = 100 + 10 * math.sin(i / 5)
        bars.append(_bar("QQQ", row[0], price, price, price))
    text = render_comparison(history, {"QQQ": bars}, [], cost_bps=5)
    for expected in ("always invested", "current + raw cap", "phased RED, no gaps", "constant"):
        assert expected in text
    assert "| 2026-01-11 to 2026-02-10 | 30 |" in text
    assert "Cash earned 0% on 59 sessions" in text
