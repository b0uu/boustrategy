import argparse
import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from app.prices.cache import get_daily_prices, refresh_ticker
from app.regime.rules import RegimeScore, publish_regime, score_regime
from app.schemas.decision_record import RegimeState
from app.storage.database import connect
from app.x.calendar import completed_through, previous_session, session_close


def _components_json(score: RegimeScore) -> str:
    return json.dumps(
        {
            name: {"value": component.value, "points": component.points}
            for name, component in score.components.items()
        },
        sort_keys=True,
    )


def save_snapshot(conn: sqlite3.Connection, snapshot_date: date, score: RegimeScore) -> RegimeState:
    prior = conn.execute(
        "SELECT snapshot_date, regime, raw_regime FROM regime_snapshots WHERE snapshot_date < ? "
        "ORDER BY snapshot_date DESC LIMIT 1",
        (snapshot_date.isoformat(),),
    ).fetchone()
    previous = RegimeState(prior[1]) if prior else None
    # Two raw readings confirm a change only when they come from consecutive sessions; a
    # snapshot left behind by an outage starts a new streak instead of completing an old one.
    consecutive = prior is not None and prior[0] == previous_session(snapshot_date).isoformat()
    raw_history = ([RegimeState(prior[2])] if consecutive else []) + [score.raw_regime]
    published = publish_regime(previous, raw_history)
    components_json = _components_json(score)
    existing = conn.execute(
        """
        SELECT regime, raw_regime, score, components_json FROM regime_snapshots
        WHERE snapshot_date = ?
        """,
        (snapshot_date.isoformat(),),
    ).fetchone()
    values = (published.value, score.raw_regime.value, score.score, components_json)
    if existing is not None:
        if existing == values:
            return published
        raise ValueError(f"snapshot {snapshot_date} already exists with different rules output")
    if conn.execute(
        "SELECT 1 FROM regime_snapshots WHERE snapshot_date > ?", (snapshot_date.isoformat(),)
    ).fetchone():
        raise ValueError("cannot insert regime history before existing future snapshots")
    conn.execute(
        """
        INSERT INTO regime_snapshots
            (snapshot_date, regime, raw_regime, score, components_json, computed_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (snapshot_date.isoformat(), *values, datetime.now(UTC).isoformat()),
    )
    conn.commit()
    return published


def score_date(conn: sqlite3.Connection, target: date) -> tuple[RegimeState, RegimeScore]:
    target = completed_through(target, datetime.now(UTC))
    spy = get_daily_prices(conn, "SPY", end=target)
    qqq = get_daily_prices(conn, "QQQ", end=target)
    shared = {bar.bar_date for bar in spy} & {bar.bar_date for bar in qqq}
    spy = [bar for bar in spy if bar.bar_date in shared]
    qqq = [bar for bar in qqq if bar.bar_date in shared]
    close = session_close(target)
    # A snapshot is immutable once saved, so it must be scored on the target's final close: a
    # bar cached while the session was still trading, or an older bar standing in for a failed
    # refresh, would lock in a regime the close never produced.
    if (
        not spy
        or close is None
        or spy[-1].bar_date != target
        or qqq[-1].bar_date != target
        or spy[-1].fetched_at < close
        or qqq[-1].fetched_at < close
    ):
        raise ValueError("stale_or_intraday_regime_bars")
    score = score_regime(spy, qqq)
    return save_snapshot(conn, target, score), score


def score_history(
    conn: sqlite3.Connection, start: date, end: date
) -> list[tuple[date, RegimeState, RegimeScore]]:
    """Each session's published state and score, seen only through that session's close."""
    spy = get_daily_prices(conn, "SPY", end=end)
    qqq = get_daily_prices(conn, "QQQ", end=end)
    spy_by_date = {bar.bar_date: index for index, bar in enumerate(spy)}
    qqq_by_date = {bar.bar_date: index for index, bar in enumerate(qqq)}
    dates = sorted(set(spy_by_date) & set(qqq_by_date))
    rows: list[tuple[date, RegimeState, RegimeScore]] = []
    published: RegimeState | None = None
    raw_history: list[RegimeState] = []
    for current in dates:
        if current < start or current > end:
            continue
        spy_slice = spy[: spy_by_date[current] + 1]
        qqq_slice = qqq[: qqq_by_date[current] + 1]
        if len(spy_slice) < 504 or len(qqq_slice) < 504:
            continue
        # Scoring reads at most the last 504 sessions.
        score = score_regime(spy_slice[-504:], qqq_slice[-504:])
        raw_history.append(score.raw_regime)
        published = publish_regime(published, raw_history)
        rows.append((current, published, score))
    return rows


def render_backtest(conn: sqlite3.Connection, start: date, end: date) -> str:
    rows = score_history(conn, start, end)
    if not rows:
        raise ValueError("backtest range has no dates with 504 sessions of shared history")
    state_counts = {state: sum(row[1] == state for row in rows) for state in RegimeState}
    lines = [
        "# Regime scorer v0 backtest (REVIEW-REQUIRED)",
        "",
        f"Range: {start} through {end}",
        "",
        "## Days per published state",
        "",
    ]
    lines += [f"- {state.value}: {state_counts[state]}" for state in RegimeState]
    lines += ["", "## State changes", ""]
    previous: RegimeState | None = None
    for current, state, score in rows:
        if state != previous:
            lines.append(
                f"- {current}: {state.value} (score {score.score}) `{_components_json(score)}`"
            )
            previous = state
    lines += [
        "",
        "## Score time series",
        "",
        "| Date | Published | Raw | Score |",
        "|---|---|---|---:|",
    ]
    lines += [
        f"| {current} | {state.value} | {score.raw_regime.value} | {score.score} |"
        for current, state, score in rows
    ]
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.regime.run")
    parser.add_argument("command", choices=("score", "backtest"))
    parser.add_argument("--db", default="data/boustrategy.db")
    parser.add_argument("--date")
    parser.add_argument("--start")
    parser.add_argument("--end")
    parser.add_argument("--out")
    args = parser.parse_args()
    with closing(connect(args.db)) as conn:
        if args.command == "score":
            target = date.fromisoformat(args.date) if args.date else date.today()
            completed = completed_through(target, datetime.now(UTC))
            for ticker in ("SPY", "QQQ"):
                refresh_ticker(
                    conn, ticker, completed - timedelta(days=760), completed + timedelta(days=1)
                )
            published, score = score_date(conn, completed)
            print(f"regime={published.value} raw={score.raw_regime.value} score={score.score}")
            print(_components_json(score))
        else:
            if not args.start or not args.end or not args.out:
                raise ValueError("backtest requires --start, --end, and --out")
            text = render_backtest(
                conn, date.fromisoformat(args.start), date.fromisoformat(args.end)
            )
            Path(args.out).write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
