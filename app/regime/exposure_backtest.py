"""Research only: compare exposure-band policies on an ETF proxy. Nothing here is read by a review.

Signals come from a session's close and trade at the next session's open. A policy trades only
when exposure is outside its band, and then to the nearest edge or to the middle.
"""

import argparse
import math
import statistics
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from app.prices.cache import PriceBar, get_daily_prices, refresh_ticker
from app.regime.rules import RegimeScore
from app.regime.run import score_history
from app.schemas.decision_record import RegimeState
from app.storage.crisis import EXPOSURE_BANDS
from app.storage.database import connect

Band = tuple[float, float]
History = Sequence[tuple[date, RegimeState, RegimeScore]]

RED_ENTRY_BAND: Band = (0.30, 0.50)
GAPLESS_BANDS: dict[str, Band] = {"GREEN": (0.70, 1.00), "YELLOW": (0.40, 0.70)}
GAPLESS_RED_ENTRY_BAND: Band = (0.20, 0.40)
DEFAULT_PHASE_SESSIONS = 20
SWEEP_PHASE_SESSIONS = (10, 20, 40, 60)


@dataclass(frozen=True)
class Session:
    """One session's total-return prices for the proxy and the return on cash into its close."""

    day: date
    open: float
    close: float
    cash_return: float


@dataclass(frozen=True)
class Result:
    equity: list[float]
    exposure: list[float]
    trades: int
    turnover: float


def current_bands(history: History) -> list[Band]:
    return [EXPOSURE_BANDS[state.value] for _, state, _ in history]


def raw_capped_bands(history: History) -> list[Band]:
    """Production's over-exposure test: above the published or the raw band is too much."""
    bands = []
    for _, state, score in history:
        low, high = EXPOSURE_BANDS[state.value]
        high = min(high, EXPOSURE_BANDS[score.raw_regime.value][1])
        bands.append((min(low, high), high))
    return bands


def phased_bands(
    history: History,
    phase_sessions: int = DEFAULT_PHASE_SESSIONS,
    bands: dict[str, Band] = EXPOSURE_BANDS,
    entry: Band = RED_ENTRY_BAND,
) -> list[Band]:
    """RED starts at the entry band and takes the full RED band once it is confirmed.

    Confirmed means more than `phase_sessions` sessions of RED, or SPY's 50-day average at or
    below its 200-day. It stays confirmed until the RED spell ends.
    """
    result: list[Band] = []
    age, confirmed = 0, False
    for _, state, score in history:
        if state != RegimeState.RED:
            age, confirmed = 0, False
            result.append(bands[state.value])
            continue
        age += 1
        confirmed = (
            confirmed or age > phase_sessions or score.components["spy_trend_slope"].points < 0
        )
        result.append(EXPOSURE_BANDS["RED"] if confirmed else entry)
    return result


def gapless_bands(history: History, phase_sessions: int = DEFAULT_PHASE_SESSIONS) -> list[Band]:
    return phased_bands(history, phase_sessions, GAPLESS_BANDS, GAPLESS_RED_ENTRY_BAND)


def simulate(
    sessions: Sequence[Session], bands: Sequence[Band], *, cost_bps: float, target: str = "edge"
) -> Result:
    """Trade each session's open against the band the previous close set.

    Every policy starts fully invested at the first close, so the first band applies next open.
    """
    if len(sessions) != len(bands) or not sessions:
        raise ValueError("simulation needs one band per session")
    if target not in {"edge", "middle"}:
        raise ValueError("target must be edge or middle")
    cost = cost_bps / 10_000
    invested, cash = 1.0, 0.0
    equity, exposure = [1.0], [1.0]
    trades, turnover = 0, 0.0
    for index in range(1, len(sessions)):
        session, previous = sessions[index], sessions[index - 1]
        # The session's cash return is earned on what was cash overnight, not on today's sales.
        interest = cash * session.cash_return
        invested *= session.open / previous.close
        total = invested + cash
        weight = invested / total
        low, high = bands[index - 1]
        if weight < low - 1e-9 or weight > high + 1e-9:
            goal = (low + high) / 2 if target == "middle" else (low if weight < low else high)
            # Solve for the trade that lands on the goal after its own cost.
            gap = goal * total - invested
            traded = gap / (1 + goal * cost) if gap > 0 else gap / (1 - goal * cost)
            invested += traded
            cash -= traded + abs(traded) * cost
            trades += 1
            turnover += abs(traded) / total
        invested *= session.close / session.open
        cash += interest
        equity.append(invested + cash)
        exposure.append(invested / (invested + cash))
    return Result(equity, exposure, trades, turnover)


def max_drawdown(equity: Sequence[float]) -> float:
    peak, worst = equity[0], 0.0
    for value in equity:
        peak = max(peak, value)
        worst = min(worst, value / peak - 1)
    return worst


def matched_constant(
    sessions: Sequence[Session], average: float, *, cost_bps: float
) -> tuple[float, Result]:
    """A fixed exposure near `average`, rebalanced only on a 5-point drift.

    It separates what the regime signal adds from what simply holding less adds.
    """
    band = (max(0.0, average - 0.05), min(1.0, average + 0.05))
    bands = [band] * len(sessions)
    return average, simulate(sessions, bands, cost_bps=cost_bps, target="middle")


def total_return_sessions(
    proxy: Sequence[PriceBar], cash: Sequence[PriceBar], dates: Sequence[date]
) -> tuple[list[Session], int]:
    """Adjusted sessions for `dates`, and how many had no cash bar and so earned nothing."""
    proxy_bars = {bar.bar_date: bar for bar in proxy}
    cash_closes = {bar.bar_date: bar.adj_close or bar.close for bar in cash}
    sessions: list[Session] = []
    missing_cash = 0
    for index, day in enumerate(dates):
        bar = proxy_bars.get(day)
        if bar is None or bar.adj_close is None:
            raise ValueError(f"no adjusted proxy bar for {day}")
        before = cash_closes.get(dates[index - 1]) if index else None
        now = cash_closes.get(day)
        if index and (before is None or now is None):
            missing_cash += 1
        cash_return = now / before - 1 if before and now else 0.0
        sessions.append(
            Session(day, bar.open * bar.adj_close / bar.close, bar.adj_close, cash_return)
        )
    return sessions, missing_cash


def red_spells(history: History) -> list[tuple[int, int]]:
    """First RED index and the first index after the spell (or the last session, if still RED)."""
    spells: list[tuple[int, int]] = []
    start: int | None = None
    for index, (_, state, _) in enumerate(history):
        if state == RegimeState.RED and start is None:
            start = index
        elif state != RegimeState.RED and start is not None:
            spells.append((start, index))
            start = None
    if start is not None and start < len(history) - 1:
        spells.append((start, len(history) - 1))
    return spells


def _metrics(name: str, result: Result, sessions: Sequence[Session]) -> str:
    years = (len(sessions) - 1) / 252
    equity = result.equity
    excess = [
        equity[index] / equity[index - 1] - 1 - sessions[index].cash_return
        for index in range(1, len(equity))
    ]
    deviation = statistics.pstdev(excess)
    sharpe = statistics.fmean(excess) / deviation * math.sqrt(252) if deviation else 0.0
    return (
        f"| {name} | {equity[-1] - 1:+.1%} | {equity[-1] ** (1 / years) - 1:+.1%} "
        f"| {max_drawdown(equity):.1%} | {sharpe:.2f} | {statistics.fmean(result.exposure):.0%} "
        f"| {result.trades} | {result.turnover / years:.0%} |"
    )


_HEADER = [
    "| Policy | Total | CAGR | Max drawdown | Sharpe | Avg exposure | Trades | Turnover/yr |",
    "|---|---:|---:|---:|---:|---:|---:|---:|",
]

POLICIES: dict[str, Callable[[History], list[Band]]] = {
    "current": current_bands,
    "current + raw cap": raw_capped_bands,
    "phased RED": phased_bands,
    "phased RED, no gaps": gapless_bands,
}


def render_comparison(
    history: History,
    proxies: dict[str, Sequence[PriceBar]],
    cash: Sequence[PriceBar],
    *,
    cost_bps: float,
) -> str:
    if len(history) < 2:
        raise ValueError("comparison needs at least two scored sessions")
    lines = [
        "# Regime exposure-band comparison (REVIEW-REQUIRED)",
        "",
        "Research only. The proxy is one ETF, so this tests the bands, not the agent's stock",
        "picks, extraordinary buys, or its right to answer a band with `hold`.",
        "",
        f"- Signal at the close, trade at the next open, {cost_bps:g} bps per side, before tax.",
        "- Every policy starts 100% invested and trades only when outside its band.",
        "- `current + raw cap` always sells to the lower of the published and raw caps.",
        f"- `phased RED` holds {RED_ENTRY_BAND[0]:.0%}-{RED_ENTRY_BAND[1]:.0%} until RED passes "
        f"{DEFAULT_PHASE_SESSIONS} sessions or SPY's 50-day falls to its 200-day, then 0-20%.",
        "- `phased RED, no gaps` uses GREEN 70-100%, YELLOW 40-70%, RED 20-40%, then 0-20%.",
        "- `constant` rows hold the average exposure of the policy above them. A policy that "
        "doesn't beat its constant got nothing from the regime signal.",
        "",
    ]
    spells = red_spells(history)
    for ticker, bars in proxies.items():
        available = {bar.bar_date for bar in bars}
        first = next((i for i, row in enumerate(history) if row[0] in available), len(history))
        scoped = history[first:]
        if len(scoped) < 2:
            raise ValueError(f"no scored sessions with {ticker} bars")
        dates = [row[0] for row in scoped]
        sessions, missing_cash = total_return_sessions(bars, cash, dates)
        lines += [f"## {ticker}, {dates[0]} to {dates[-1]}", ""]
        if missing_cash:
            lines += [f"Cash earned 0% on {missing_cash} sessions with no cash-proxy bar.", ""]
        always = simulate(sessions, [(1.0, 1.0)] * len(sessions), cost_bps=cost_bps)
        results = {"always invested": always}
        for target in ("edge", "middle"):
            lines += [f"### Trading to the band's {target}", "", *_HEADER]
            lines.append(_metrics("always invested", always, sessions))
            for name, policy in POLICIES.items():
                result = simulate(sessions, policy(scoped), cost_bps=cost_bps, target=target)
                if target == "edge":
                    results[name] = result
                average, constant = matched_constant(
                    sessions, statistics.fmean(result.exposure), cost_bps=cost_bps
                )
                lines.append(_metrics(name, result, sessions))
                lines.append(_metrics(f"↳ constant {average:.0%}", constant, sessions))
            lines.append("")
        lines += [
            "### RED spells (return from the RED signal to the first non-RED signal, band edge)",
            "",
            "| Spell | Sessions | " + " | ".join(results) + " |",
            "|---|---:|" + "---:|" * len(results),
        ]
        for start, stop in spells:
            if start < first:
                continue
            begin, finish = start - first, stop - first
            cells = " | ".join(
                f"{result.equity[finish] / result.equity[begin] - 1:+.1%}"
                for result in results.values()
            )
            still_red = history[stop][1] == RegimeState.RED
            lines.append(
                f"| {history[start][0]} to {history[stop][0]}{' (still RED)' if still_red else ''} "
                f"| {stop - start + still_red} | {cells} |"
            )
        lines += ["", "### Sensitivity: sessions before full RED (band edge)", "", *_HEADER]
        for count in SWEEP_PHASE_SESSIONS:
            swept = simulate(sessions, phased_bands(scoped, count), cost_bps=cost_bps)
            lines.append(_metrics(f"phased RED, {count}", swept, sessions))
        lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.regime.exposure_backtest")
    parser.add_argument("--db", default="data/regime_research.db")
    parser.add_argument("--start", type=date.fromisoformat, default=date(2002, 1, 2))
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--proxy", nargs="+", default=["QQQ", "SMH"])
    parser.add_argument("--cash", default="BIL")
    parser.add_argument("--cost-bps", type=float, default=5.0, help="per side")
    parser.add_argument("--fetch", action="store_true", help="refresh every ticker's bars first")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    with closing(connect(args.db)) as conn:
        if args.fetch:
            # Scoring needs 504 sessions before the first scored one.
            for ticker in dict.fromkeys(["SPY", "QQQ", *args.proxy, args.cash]):
                refresh_ticker(
                    conn, ticker, args.start - timedelta(days=760), args.end + timedelta(days=1)
                )
        text = render_comparison(
            score_history(conn, args.start, args.end),
            {ticker: get_daily_prices(conn, ticker, end=args.end) for ticker in args.proxy},
            get_daily_prices(conn, args.cash, end=args.end),
            cost_bps=args.cost_bps,
        )
    args.out.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
