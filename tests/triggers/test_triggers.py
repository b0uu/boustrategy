import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from app.prices.cache import PriceBar, upsert_daily_prices
from app.schemas.order_intent import ExecutionMode
from app.state.pipeline import process_decision
from app.storage.database import connect
from app.triggers.evaluate import evaluate_triggers
from app.triggers.store import insert_trigger, mark_triggers, trigger_id
from app.x.posts import XPost, insert_new_posts
from tests.storage.test_short_watchlist import RECEIVED, paper_context, short_call


def _bars(count: int, final_close: float = 100.0, final_volume: int = 100) -> list[PriceBar]:
    start = date(2026, 6, 22)
    bars = []
    for index in range(count):
        bar_date = start + timedelta(days=index)
        close = final_close if index == count - 1 else 100.0
        volume = final_volume if index == count - 1 else 100
        bars.append(
            PriceBar(
                ticker="NVDA",
                bar_date=bar_date,
                open=close,
                high=close,
                low=close,
                close=close,
                adj_close=close,
                volume=volume,
                source="test",
                fetched_at=datetime(2026, 7, 1, tzinfo=UTC),
            )
        )
    return bars


def test_price_threshold_boundary_fires_idempotently(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")
    bars = _bars(2, final_close=105.0)
    upsert_daily_prices(conn, bars)
    evaluation_date = bars[-1].bar_date

    first = evaluate_triggers(conn, ["NVDA"], evaluation_date)
    second = evaluate_triggers(conn, ["NVDA"], evaluation_date)

    assert first["price_move"] == 1
    assert second["price_move"] == 0
    assert conn.execute("SELECT COUNT(*) FROM trigger_events").fetchone()[0] == 1
    conn.close()


def test_consumed_trigger_is_not_resurrected(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")
    bars = _bars(2, final_close=105.0)
    upsert_daily_prices(conn, bars)
    evaluation_date = bars[-1].bar_date
    evaluate_triggers(conn, ["NVDA"], evaluation_date)
    item = trigger_id("price_move", "NVDA", evaluation_date)
    mark_triggers(conn, [item], "consumed")

    evaluate_triggers(conn, ["NVDA"], evaluation_date)

    assert (
        conn.execute("SELECT status FROM trigger_events WHERE trigger_id = ?", (item,)).fetchone()[
            0
        ]
        == "consumed"
    )
    conn.close()


def june_short(decision_id: str) -> dict[str, object]:
    """A short call declared before the synthetic bars, covering below 96."""
    return short_call(
        decision_id,
        "SHORT_WATCHLIST",
        1,
        120.0,
        created_at=datetime(2026, 6, 20, 15, tzinfo=UTC),
        reference_price_at=datetime(2026, 6, 20, 14, 55, tzinfo=UTC),
        short_removal_conditions={
            "cover_below": 96.0,
            "stop_above": 144.0,
            "review_by": "2026-07-15",
        },
    )


def test_a_short_call_whose_cover_price_is_reached_raises_one_trigger(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")
    # The call covers below 96; the last close of 95 has met that condition.
    bars = _bars(2, final_close=95.0)
    upsert_daily_prices(conn, bars)
    process_decision(conn, june_short("s1"), paper_context(conn), received_at=RECEIVED)

    first = evaluate_triggers(conn, ["NVDA"], bars[-1].bar_date)
    second = evaluate_triggers(conn, ["NVDA"], bars[-1].bar_date)
    details = conn.execute(
        "SELECT details_json FROM trigger_events WHERE trigger_type = 'short_removal_due'"
    ).fetchone()

    assert first["short_removal_due"] == 1
    assert second.get("short_removal_due", 0) == 0
    assert json.loads(details[0])["due"] == ["cover_below_hit"]
    conn.close()


def test_volume_requires_twenty_prior_bars(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")
    bars = _bars(20, final_volume=300)
    upsert_daily_prices(conn, bars)

    counts = evaluate_triggers(conn, ["NVDA"], bars[-1].bar_date)

    assert counts["volume_spike"] == 0
    conn.close()


def test_volume_boundary_fires_with_twenty_prior_bars(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")
    bars = _bars(21, final_volume=300)
    upsert_daily_prices(conn, bars)

    counts = evaluate_triggers(conn, ["NVDA"], bars[-1].bar_date)

    assert counts["volume_spike"] == 1
    conn.close()


def test_missing_prior_bar_skips_price_move(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")
    bars = _bars(1, final_close=110)
    upsert_daily_prices(conn, bars)

    counts = evaluate_triggers(conn, ["NVDA"], bars[-1].bar_date)

    assert counts["price_move"] == 0
    conn.close()


def test_calendar_window_fires_once_across_evaluations(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")
    conn.execute(
        """
        INSERT INTO calendar_events
            (event_type, ticker, event_date, label, source, fetched_at)
        VALUES ('earnings', 'NVDA', '2026-07-22', 'estimated', 'test', '2026-07-01')
        """
    )

    first = evaluate_triggers(conn, [], date(2026, 7, 20))
    second = evaluate_triggers(conn, [], date(2026, 7, 21))

    assert first["calendar_upcoming"] == 1
    assert second["calendar_upcoming"] == 0
    conn.close()


def test_only_headline_routes_fire_digest_trigger(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")
    now = datetime(2026, 7, 20, 12, tzinfo=UTC)
    insert_new_posts(
        conn,
        [
            XPost(post_id="1", handle="a", posted_at=now, text="one", url="u1", fetched_at=now),
            XPost(post_id="2", handle="a", posted_at=now, text="two", url="u2", fetched_at=now),
        ],
    )
    conn.executemany(
        """
        INSERT INTO x_route_decisions
            (post_id, run_id, route, rank, reason, predictor, decided_at)
        VALUES (?, 'run', 'digest', ?, 'reason', 'judge', ?)
        """,
        [("1", "headline", now.isoformat()), ("2", "notable", now.isoformat())],
    )
    conn.commit()

    counts = evaluate_triggers(conn, [], date(2026, 7, 20))

    assert counts["digest_headline"] == 1
    assert conn.execute(
        "SELECT subject FROM trigger_events WHERE trigger_type = 'digest_headline'"
    ).fetchall() == [("1",)]
    conn.close()


def test_expiry_boundary_and_mark_validation(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")
    evaluation_date = date(2026, 7, 20)
    old = date(2026, 7, 14)
    boundary = date(2026, 7, 15)
    insert_trigger(conn, "price_move", "OLD", old, old, {})
    insert_trigger(conn, "price_move", "BOUNDARY", boundary, boundary, {})

    counts = evaluate_triggers(conn, [], evaluation_date)

    assert counts["expired"] == 1
    assert (
        conn.execute("SELECT status FROM trigger_events WHERE subject = 'BOUNDARY'").fetchone()[0]
        == "pending"
    )
    item = trigger_id("price_move", "BOUNDARY", boundary)
    with pytest.raises(ValueError, match="invalid target"):
        mark_triggers(conn, [item], "pending")
    mark_triggers(conn, [item], "consumed")
    with pytest.raises(ValueError, match="cannot transition"):
        mark_triggers(conn, [item], "expired")
    conn.close()


def test_zero_volume_baseline_is_skipped(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")
    bars = [bar.model_copy(update={"volume": 0}) for bar in _bars(21)]
    upsert_daily_prices(conn, bars)
    result = evaluate_triggers(conn, ["NVDA"], bars[-1].bar_date)
    assert result["volume_spike"] == 0
    assert result["volume_spike_skipped"] == 1
    conn.close()


def test_paper_and_live_calls_on_one_ticker_each_raise_their_own_trigger(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthetic.db")
    bars = _bars(2, final_close=95.0)
    upsert_daily_prices(conn, bars)
    process_decision(conn, june_short("paper"), paper_context(conn), received_at=RECEIVED)
    for profile in ("codex", "other"):
        process_decision(
            conn,
            june_short(f"live-{profile}"),
            received_at=RECEIVED,
            execution_mode=ExecutionMode.LIVE,
            execution_profile_id=profile,
        )

    counts = evaluate_triggers(conn, ["NVDA"], bars[-1].bar_date)
    subjects = [
        row[0]
        for row in conn.execute(
            "SELECT subject FROM trigger_events WHERE trigger_type = 'short_removal_due' "
            "ORDER BY subject"
        )
    ]

    assert counts["short_removal_due"] == 3
    assert subjects == ["LIVE:codex:NVDA", "LIVE:other:NVDA", "PAPER:NVDA"]
    conn.close()


@pytest.mark.parametrize("day", ["2026-01-01", "2025-12-31"])
def test_evaluate_refuses_a_date_before_the_first_covered_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], day: str
) -> None:
    import sys

    from app.triggers import run as triggers_run

    watchlist = tmp_path / "watchlist.md"
    watchlist.write_text("", encoding="utf-8")

    def must_not_fetch(*args: object) -> int:
        raise AssertionError("must not fetch")

    monkeypatch.setattr(triggers_run, "refresh_ticker", must_not_fetch)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "triggers",
            "evaluate",
            "--db",
            str(tmp_path / "t.db"),
            "--watchlist",
            str(watchlist),
            "--date",
            day,
        ],
    )

    with pytest.raises(SystemExit):
        triggers_run.main()

    assert "2026-01-02" in capsys.readouterr().err


def test_evaluate_accepts_the_first_covered_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from app.triggers import run as triggers_run

    watchlist = tmp_path / "watchlist.md"
    watchlist.write_text("", encoding="utf-8")
    monkeypatch.setattr(triggers_run, "refresh_ticker", lambda *args: 0)
    monkeypatch.setattr(triggers_run, "evaluate_triggers", lambda conn, tickers, on_date: {})
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "triggers",
            "evaluate",
            "--db",
            str(tmp_path / "t.db"),
            "--watchlist",
            str(watchlist),
            "--date",
            "2026-01-02",
        ],
    )

    triggers_run.main()
