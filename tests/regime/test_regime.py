from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.prices.cache import PriceBar, upsert_daily_prices
from app.regime.rules import (
    Component,
    RegimeScore,
    drawdown_component,
    publish_regime,
    trend,
    trend_slope,
    volatility_component,
)
from app.regime.run import main, render_backtest, save_snapshot, score_date
from app.schemas.decision_record import RegimeState
from app.storage.database import connect


@pytest.mark.parametrize(
    ("drawdown", "points"),
    [(-0.05, 0), (-0.10, -2), (-0.20, -2), (-0.20001, -4)],
)
def test_drawdown_boundaries(drawdown: float, points: int) -> None:
    assert drawdown_component(drawdown).points == points


@pytest.mark.parametrize(("percentile", "points"), [(59.99, 1), (60, -1), (85, -1), (85.01, -3)])
def test_volatility_percentile_boundaries(percentile: float, points: int) -> None:
    assert volatility_component(percentile).points == points


def test_sma_crossover_boundaries_are_not_positive() -> None:
    assert trend(100, 100).points == -2
    assert trend_slope(100, 100).points == -1
    assert trend(100.01, 100).points == 2
    assert trend_slope(100.01, 100).points == 1


def test_hysteresis_first_snapshot_publishes_directly() -> None:
    assert publish_regime(None, [RegimeState.RED]) == RegimeState.RED


def test_hysteresis_ignores_one_day_blip_then_changes_on_second_day() -> None:
    assert publish_regime(RegimeState.GREEN, [RegimeState.RED]) == RegimeState.GREEN
    assert publish_regime(RegimeState.GREEN, [RegimeState.RED, RegimeState.RED]) == RegimeState.RED


def _score(raw: RegimeState, points: int) -> RegimeScore:
    return RegimeScore(raw, points, {"test": Component(1.0, points)})


def test_snapshot_recompute_is_noop_but_changed_output_crashes(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")
    target = date(2026, 7, 20)
    score = _score(RegimeState.GREEN, 4)

    first = save_snapshot(conn, target, score)
    second = save_snapshot(conn, target, score)

    assert first == second == RegimeState.GREEN
    assert conn.execute("SELECT COUNT(*) FROM regime_snapshots").fetchone()[0] == 1
    with pytest.raises(ValueError, match="different rules output"):
        save_snapshot(conn, target, _score(RegimeState.YELLOW, 0))
    conn.close()


def _bars(ticker: str, count: int) -> list[PriceBar]:
    start = date(2024, 1, 1)
    return [
        PriceBar(
            ticker=ticker,
            bar_date=start + timedelta(days=index),
            open=100,
            high=100,
            low=100,
            close=100,
            adj_close=100,
            volume=100,
            source="test",
            fetched_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        for index in range(count)
    ]


def test_backtest_renders_changes_without_writing_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(tmp_path / "synthetic.db")
    bars = _bars("SPY", 506) + _bars("QQQ", 506)
    upsert_daily_prices(conn, bars)
    scores = iter(
        [
            _score(RegimeState.GREEN, 4),
            _score(RegimeState.RED, -4),
            _score(RegimeState.RED, -4),
        ]
    )
    monkeypatch.setattr("app.regime.run.score_regime", lambda spy, qqq: next(scores))
    start = date(2024, 1, 1) + timedelta(days=503)

    text = render_backtest(conn, start, start + timedelta(days=2))

    assert f"- {start}: GREEN" in text
    assert f"- {start + timedelta(days=2)}: RED" in text
    assert "## Score time series" in text
    assert conn.execute("SELECT COUNT(*) FROM regime_snapshots").fetchone()[0] == 0
    conn.close()


def test_historical_regime_replay_ignores_future_rows() -> None:
    conn = connect(":memory:")
    first = _score(RegimeState.GREEN, 1)
    original = save_snapshot(conn, date(2026, 7, 20), first)
    save_snapshot(conn, date(2026, 7, 22), _score(RegimeState.RED, -4))
    assert save_snapshot(conn, date(2026, 7, 20), first) == original
    with pytest.raises(ValueError, match="future snapshots"):
        save_snapshot(conn, date(2026, 7, 21), first)
    assert conn.execute("SELECT COUNT(*) FROM regime_snapshots").fetchone()[0] == 2
    conn.close()


def _close(ticker: str, day: date, fetched_at: datetime) -> PriceBar:
    return PriceBar(
        ticker=ticker,
        bar_date=day,
        open=100,
        high=100,
        low=100,
        close=100,
        adj_close=100,
        volume=100,
        source="test",
        fetched_at=fetched_at,
    )


AFTER_CLOSE = datetime(2026, 7, 20, 20, 30, tzinfo=UTC)
DURING_SESSION = datetime(2026, 7, 20, 17, 0, tzinfo=UTC)


def test_score_date_scores_bars_fetched_after_the_targets_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = connect(":memory:")
    target = date(2026, 7, 20)
    upsert_daily_prices(
        conn,
        [_close(ticker, target, AFTER_CLOSE) for ticker in ("SPY", "QQQ")]
        + [_close("SPY", date(2026, 7, 17), AFTER_CLOSE)],
    )
    scored: list[tuple[int, int]] = []

    def fake_score(spy: list[PriceBar], qqq: list[PriceBar]) -> RegimeScore:
        scored.append((len(spy), len(qqq)))
        return _score(RegimeState.GREEN, 4)

    monkeypatch.setattr("app.regime.run.score_regime", fake_score)

    published, _ = score_date(conn, target)

    assert published == RegimeState.GREEN
    assert scored == [(1, 1)]
    conn.close()


def test_score_date_rejects_a_bar_cached_while_the_session_was_trading() -> None:
    conn = connect(":memory:")
    target = date(2026, 7, 20)
    upsert_daily_prices(
        conn,
        [_close("SPY", target, AFTER_CLOSE), _close("QQQ", target, DURING_SESSION)],
    )

    with pytest.raises(ValueError, match="stale_or_intraday_regime_bars"):
        score_date(conn, target)

    assert conn.execute("SELECT COUNT(*) FROM regime_snapshots").fetchone()[0] == 0
    conn.close()


def test_score_date_rejects_a_target_without_its_own_close() -> None:
    conn = connect(":memory:")
    upsert_daily_prices(
        conn, [_close(ticker, date(2026, 7, 17), AFTER_CLOSE) for ticker in ("SPY", "QQQ")]
    )

    with pytest.raises(ValueError, match="stale_or_intraday_regime_bars"):
        score_date(conn, date(2026, 7, 20))

    assert conn.execute("SELECT COUNT(*) FROM regime_snapshots").fetchone()[0] == 0
    conn.close()


def test_a_change_confirmed_by_consecutive_sessions_publishes() -> None:
    conn = connect(":memory:")
    save_snapshot(conn, date(2026, 7, 16), _score(RegimeState.GREEN, 4))
    save_snapshot(conn, date(2026, 7, 17), _score(RegimeState.RED, -4))

    published = save_snapshot(conn, date(2026, 7, 20), _score(RegimeState.RED, -4))

    assert published == RegimeState.RED
    conn.close()


def test_readings_separated_by_a_missing_session_do_not_confirm_a_change() -> None:
    conn = connect(":memory:")
    save_snapshot(conn, date(2026, 7, 15), _score(RegimeState.GREEN, 4))
    save_snapshot(conn, date(2026, 7, 16), _score(RegimeState.RED, -4))

    published = save_snapshot(conn, date(2026, 7, 20), _score(RegimeState.RED, -4))

    assert published == RegimeState.GREEN
    conn.close()


@pytest.mark.parametrize(
    ("requested", "before_close", "after_close", "completed"),
    [
        (
            date(2026, 7, 22),
            datetime(2026, 7, 22, 19, 59, tzinfo=UTC),
            datetime(2026, 7, 22, 20, 1, tzinfo=UTC),
            date(2026, 7, 21),
        ),
        (
            date(2026, 11, 27),
            datetime(2026, 11, 27, 17, 59, tzinfo=UTC),
            datetime(2026, 11, 27, 18, 1, tzinfo=UTC),
            date(2026, 11, 25),
        ),
    ],
)
def test_the_score_command_scores_the_session_it_refreshed_when_a_close_passes_mid_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    requested: date,
    before_close: datetime,
    after_close: datetime,
    completed: date,
) -> None:
    clock = iter([before_close])

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> "Clock":
            return cls.fromtimestamp(next(clock, after_close).timestamp(), UTC)

    def refresh(conn: Any, ticker: str, start: date, end: date) -> None:
        bar_date = end - timedelta(days=1)
        upsert_daily_prices(
            conn, [_close(ticker, bar_date, datetime.combine(bar_date, time(23), UTC))]
        )

    monkeypatch.setattr("app.regime.run.datetime", Clock)
    monkeypatch.setattr("app.regime.run.refresh_ticker", refresh)
    monkeypatch.setattr(
        "app.regime.run.score_regime", lambda spy, qqq: _score(RegimeState.GREEN, 4)
    )
    database = tmp_path / "boustrategy.db"
    monkeypatch.setattr(
        "sys.argv", ["run", "score", "--db", str(database), "--date", requested.isoformat()]
    )

    main()

    conn = connect(database)
    assert conn.execute("SELECT snapshot_date FROM regime_snapshots").fetchall() == [
        (completed.isoformat(),)
    ]
    conn.close()
