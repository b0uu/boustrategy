import json
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from app.policy.decision_policy import PortfolioContext
from app.prices.cache import PricesUnavailable, upsert_daily_prices
from app.reason.intake import build_intake
from app.reason.run import (
    _completed_digest_runs,
    _pending_intent_dates,
    main,
    prepare_live_runs,
    prepare_session,
    submit_decision,
)
from app.regime.rules import Component, RegimeScore
from app.schemas.decision_record import RegimeState
from app.schemas.live_execution import ExecutionProfile, LivePortfolioSnapshot, LivePosition
from app.schemas.order_intent import ExecutionMode
from app.state.pipeline import DecisionStatus, ProcessOutcome
from app.storage.database import connect
from app.storage.records import save_live_portfolio_snapshot
from app.triggers.store import insert_trigger
from tests.fixtures.decision_records import valid_decision_record_data
from tests.paper.test_paper import _intent
from tests.prices.test_cache import price_bar


def test_pending_intent_refresh_starts_on_new_york_session_date(tmp_path: Path) -> None:
    conn = connect(tmp_path / "test.db")
    _intent(
        conn,
        "buy",
        "BUY",
        0.10,
        date(2026, 7, 20),
        created_at=datetime(2026, 7, 21, 1, 30, tzinfo=UTC),
    )

    pending = _pending_intent_dates(conn)

    assert pending == {"NVDA": date(2026, 7, 20)}
    conn.close()


def test_intake_renders_every_section_and_does_not_mutate_database(tmp_path: Path) -> None:
    conn = connect(tmp_path / "test.db")
    conn.execute(
        """
        INSERT INTO regime_snapshots VALUES
        ('2026-06-10', 'GREEN', 'GREEN', 3, '{"trend": 1}', '2026-06-10T10:00:00Z')
        """
    )
    insert_trigger(
        conn, "price_move", "NVDA", date(2026, 6, 10), date(2026, 6, 10), {"move": "large"}
    )
    conn.execute(
        """
        INSERT INTO x_posts (post_id, handle, posted_at, text, url, fetched_at)
        VALUES ('post-1', 'analyst', '2026-06-10', 'Long-form item',
                'https://example.com/post-1', '2026-06-10')
        """
    )
    conn.execute("INSERT INTO x_article_queue (post_id, queued_at) VALUES ('post-1', '2026-06-10')")
    conn.execute(
        """
        INSERT INTO paper_positions VALUES
        ('NVDA', 10, 100, '2026-06-01', 'ai_semiconductors')
        """
    )
    conn.execute(
        """
        INSERT INTO daily_prices VALUES
        ('NVDA', '2026-06-10', 110, 115, 108, 112, 112, 1000, 'test', '2026-06-10')
        """
    )
    conn.execute(
        """
        INSERT INTO calendar_events VALUES
        ('earnings', 'NVDA', '2026-06-12', 'estimated', 'test', '2026-06-10')
        """
    )
    conn.commit()
    digest_dir = tmp_path / "digests"
    digest_dir.mkdir()
    for day in ("2026-06-08", "2026-06-09", "2026-06-10"):
        (digest_dir / f"{day}.md").write_text(
            f"# {day}\n\n## Actionable\n\n- Headline {day}\n\n## Other\n", encoding="utf-8"
        )
    before = "\n".join(conn.iterdump())

    bundle_path = build_intake(conn, date(2026, 6, 10), tmp_path / "out", digest_dir)

    assert "\n".join(conn.iterdump()) == before
    bundle = bundle_path.read_text(encoding="utf-8")
    for section in (
        "## Regime",
        "## Pending triggers",
        "## Recent daily digests",
        "## Pending article queue",
        "## Paper portfolio",
        "## Today's intake quota state",
        "## Upcoming calendar (7 days)",
        "## Short watchlist",
        "## Required runtime reading",
    ):
        assert section in bundle
    assert "RULES NOT YET SIGNED OFF" not in bundle
    assert "Headline 2026-06-10" in bundle
    assert json.loads((tmp_path / "out" / "portfolio.json").read_text())["equity"] == 6_120
    assert json.loads((tmp_path / "out" / "triggers.json").read_text())[0]["subject"] == "NVDA"
    conn.close()


def test_the_latest_digest_reaches_the_review_whole_and_earlier_days_as_headlines(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "test.db")
    digest_dir = tmp_path / "digests"
    digest_dir.mkdir()
    for day in ("2026-06-09", "2026-06-10"):
        (digest_dir / f"{day}.md").write_text(
            "\n\n".join(
                [
                    f"# {day}",
                    f"## Actionable\n\n- Headline {day}",
                    f"## Notable\n\n- Notable {day}",
                    f"## Context\n\n- Context {day}",
                    f"## Synthesis\n\nSynthesis {day}",
                    f"## Ops\n\n- ops {day}",
                ]
            ),
            encoding="utf-8",
        )

    bundle = build_intake(conn, date(2026, 6, 10), tmp_path / "out", digest_dir).read_text(
        encoding="utf-8"
    )

    for text in ("Headline 2026-06-10", "Notable 2026-06-10", "Context 2026-06-10"):
        assert text in bundle
    assert "Synthesis 2026-06-10" in bundle and "Headline 2026-06-09" in bundle
    for text in ("Notable 2026-06-09", "Context 2026-06-09", "ops 2026-06-10"):
        assert text not in bundle
    conn.close()


def test_intake_shows_regime_banner_before_signoff(tmp_path: Path) -> None:
    conn = connect(tmp_path / "test.db")

    bundle = build_intake(
        conn, date(2026, 6, 10), tmp_path / "out", rules_signed_off=False
    ).read_text(encoding="utf-8")

    assert "RULES NOT YET SIGNED OFF" in bundle
    conn.close()


def test_live_runs_share_exact_intake_and_keep_separate_snapshots(tmp_path: Path) -> None:
    conn = connect(tmp_path / "test.db")
    profiles = []
    run_inputs = []
    for profile_id, provider in (("codex", "CODEX"), ("claude", "CLAUDE")):
        profile = ExecutionProfile(
            execution_profile_id=profile_id,
            agent_provider=provider,
            account_alias=f"{profile_id}-agentic",
            broker_account_fingerprint=("0" if profile_id == "codex" else "1") * 16,
            enabled=True,
            max_order_notional=20,
            max_quote_age_seconds=60,
            max_spread_bps=50,
        )
        snapshot = LivePortfolioSnapshot(
            portfolio_snapshot_id=f"snap_{profile_id}",
            execution_profile_id=profile_id,
            broker_account_fingerprint=profile.broker_account_fingerprint,
            captured_at=datetime(2026, 8, 27, 20, tzinfo=UTC),
            account_equity=100,
            buying_power=100,
        )
        save_live_portfolio_snapshot(conn, snapshot, profile)
        profiles.append(profile)
        run_inputs.append((profile_id, provider.title(), snapshot.portfolio_snapshot_id))

    runs = prepare_live_runs(
        conn,
        date(2026, 8, 27),
        "close",
        tmp_path / "out",
        run_inputs,
        digest_dir=tmp_path / "digests",
        started_at=datetime(2026, 8, 27, 20, 1, tzinfo=UTC),
    )

    assert runs[0].shared_bundle_path == runs[1].shared_bundle_path
    assert runs[0].shared_bundle_sha256 == runs[1].shared_bundle_sha256
    assert runs[0].portfolio_snapshot_id != runs[1].portfolio_snapshot_id
    bundle = Path(runs[0].shared_bundle_path).read_text(encoding="utf-8")
    assert "Paper portfolio" not in bundle
    assert "intake quota state" not in bundle
    assert not (tmp_path / "out" / "portfolio.json").exists()
    conn.close()


def test_live_run_preparation_rejects_stale_initial_snapshot(tmp_path: Path) -> None:
    conn = connect(tmp_path / "test.db")
    profile = ExecutionProfile(
        execution_profile_id="codex",
        agent_provider="CODEX",
        account_alias="codex-agentic",
        broker_account_fingerprint="0" * 16,
        enabled=True,
        max_order_notional=20,
        max_quote_age_seconds=60,
        max_spread_bps=50,
    )
    start = datetime(2026, 8, 27, 20, tzinfo=UTC)
    snapshot = LivePortfolioSnapshot(
        portfolio_snapshot_id="snap_codex",
        execution_profile_id="codex",
        broker_account_fingerprint=profile.broker_account_fingerprint,
        captured_at=start - timedelta(minutes=6),
        account_equity=100,
        buying_power=100,
    )
    save_live_portfolio_snapshot(conn, snapshot, profile)

    with pytest.raises(ValueError, match="initial portfolio snapshot is stale"):
        prepare_live_runs(
            conn,
            date(2026, 8, 27),
            "close",
            tmp_path / "out",
            [("codex", "Codex", snapshot.portfolio_snapshot_id)],
            digest_dir=tmp_path / "digests",
            started_at=start,
        )
    conn.close()


def test_intake_excludes_nonpending_future_and_stale_queue_items(tmp_path: Path) -> None:
    conn = connect(tmp_path / "test.db")
    for post_id in ("current", "resolved", "future", "stale"):
        conn.execute(
            """
            INSERT INTO x_posts (post_id, handle, posted_at, text, url, fetched_at)
            VALUES (?, 'analyst', '2026-06-10', ?, ?, '2026-06-10')
            """,
            (post_id, post_id, f"https://example.com/{post_id}"),
        )
    conn.executemany(
        "INSERT INTO x_article_queue (post_id, queued_at, status) VALUES (?, ?, ?)",
        [
            ("current", "2026-06-10T10:00:00Z", "pending"),
            ("resolved", "2026-06-10T10:00:00Z", "summarized"),
            ("future", "2026-06-11T10:00:00Z", "pending"),
            ("stale", "2026-06-05T10:00:00Z", "pending"),
        ],
    )
    digest_dir = tmp_path / "digests"
    digest_dir.mkdir()
    for day in ("2026-06-08", "2026-06-09", "2026-06-10"):
        (digest_dir / f"{day}.md").write_text(f"# {day}\n", encoding="utf-8")
    conn.executemany(
        """
        INSERT INTO trigger_events
            (trigger_id, trigger_type, subject, fired_at, details_json, status)
        VALUES (?, 'manual', ?, ?, '{}', ?)
        """,
        [
            ("current", "CURRENT", "2026-06-10", "pending"),
            ("consumed", "CONSUMED", "2026-06-10", "consumed"),
            ("future", "FUTURE", "2026-06-11", "pending"),
        ],
    )
    conn.commit()

    build_intake(conn, date(2026, 6, 10), tmp_path / "out", digest_dir)

    articles = (tmp_path / "out" / "bundle.md").read_text(encoding="utf-8")
    triggers = json.loads((tmp_path / "out" / "triggers.json").read_text(encoding="utf-8"))
    assert "https://example.com/current" in articles
    assert "https://example.com/resolved" not in articles
    assert "https://example.com/future" not in articles
    assert "https://example.com/stale" not in articles
    assert "Left out as older than 2026-06-08: 1 queued articles." in articles
    assert [item["trigger_id"] for item in triggers] == ["current"]
    conn.close()


def test_prepare_requires_completed_same_day_digest_before_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(tmp_path / "test.db")
    refreshed = False

    def fake_refresh(*args: object, **kwargs: object) -> int:
        nonlocal refreshed
        refreshed = True
        return 0

    monkeypatch.setattr("app.reason.run.refresh_ticker", fake_refresh)

    with pytest.raises(FileNotFoundError, match="missing same-day digest"):
        prepare_session(
            conn,
            date(2026, 6, 10),
            tmp_path / "out",
            digest_dir=tmp_path / "digests",
            watchlist_path=tmp_path / "watchlist.md",
        )

    assert refreshed is False
    conn.close()


def test_a_failed_digester_run_does_not_hold_back_reviews_but_one_in_progress_does(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "test.db")
    digest = tmp_path / "2026-06-10.md"
    digest.write_text("# digest\n", encoding="utf-8")
    conn.executemany(
        "INSERT INTO x_runs (run_id, slot, started_at, status) VALUES (?, ?, '2026-06-10', ?)",
        [
            ("2026-06-10-morning", "morning", "digested"),
            ("2026-06-10-afternoon", "afternoon", "failed"),
        ],
    )
    conn.commit()

    # Both runs started at the top of 2026-06-10, so the clock is pinned here: a run still
    # 'started' 45 minutes on counts as killed, not as a digest in progress.
    now = datetime(2026, 6, 10, 0, 30, tzinfo=UTC)
    completed = _completed_digest_runs(conn, date(2026, 6, 10), digest, now=now)
    conn.execute("UPDATE x_runs SET status='started' WHERE run_id='2026-06-10-afternoon'")
    conn.commit()

    assert completed == ["2026-06-10-morning"]
    with pytest.raises(ValueError, match="aren't complete"):
        _completed_digest_runs(conn, date(2026, 6, 10), digest, now=now)
    conn.close()


def test_superseded_earlier_exported_run_does_not_block_reviews_but_latest_exported_does(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "test.db")
    digest = tmp_path / "2026-06-10.md"
    digest.write_text("# digest\n", encoding="utf-8")
    conn.executemany(
        "INSERT INTO x_runs (run_id, slot, started_at, status) VALUES (?, ?, ?, ?)",
        [
            ("2026-06-10-morning", "morning", "2026-06-10T12:45:00+00:00", "digested"),
            ("2026-06-10-midday", "midday", "2026-06-10T16:30:00+00:00", "exported"),
        ],
    )
    conn.commit()

    with pytest.raises(ValueError, match="2026-06-10-midday:exported"):
        _completed_digest_runs(conn, date(2026, 6, 10), digest)

    conn.execute(
        """
        INSERT INTO x_runs (run_id, slot, started_at, status)
        VALUES ('2026-06-10-afternoon', 'afternoon', '2026-06-10T18:15:00+00:00', 'digested')
        """
    )
    conn.commit()
    assert _completed_digest_runs(conn, date(2026, 6, 10), digest) == [
        "2026-06-10-morning",
        "2026-06-10-afternoon",
    ]

    conn.execute(
        """
        INSERT INTO x_runs (run_id, slot, started_at, status)
        VALUES ('2026-06-10-close', 'close', '2026-06-10T21:45:00+00:00', 'exported')
        """
    )
    conn.commit()
    with pytest.raises(ValueError, match="2026-06-10-close:exported"):
        _completed_digest_runs(conn, date(2026, 6, 10), digest)
    conn.close()


def test_prepare_refreshes_pending_intents_and_writes_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(tmp_path / "test.db")
    target = date(2026, 6, 10)
    conn.execute(
        """
        INSERT INTO x_runs (run_id, slot, started_at, finished_at, status)
        VALUES ('2026-06-10-morning', 'morning', '2026-06-10', '2026-06-10', 'digested')
        """
    )
    conn.execute(
        """
        INSERT INTO order_intents
            (order_intent_id, decision_id, created_at, ticker, side, intent_json)
        VALUES ('oi_pending', 'dec_pending', '2026-04-01T12:00:00Z', 'AMD', 'BUY', '{}')
        """
    )
    conn.commit()
    digest_dir = tmp_path / "digests"
    digest_dir.mkdir()
    (digest_dir / "2026-06-10.md").write_text("# digest\n", encoding="utf-8")
    watchlist = tmp_path / "watchlist.md"
    watchlist.write_text("- NVDA \N{EM DASH} approved\n", encoding="utf-8")
    refreshed: dict[str, tuple[date, date]] = {}

    def fake_refresh(conn: object, ticker: str, start: date, end: date) -> int:
        refreshed[ticker] = (start, end)
        return 2

    def fake_build(
        conn: object,
        on_date: date,
        out_dir: str | Path,
        digest_dir: str | Path,
        **kwargs: object,
    ) -> Path:
        path = Path(out_dir) / "bundle.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# bundle\n", encoding="utf-8")
        return path

    score = RegimeScore(RegimeState.GREEN, 4, {"test": Component(1.0, 4)})
    monkeypatch.setattr("app.reason.run.refresh_ticker", fake_refresh)
    monkeypatch.setattr("app.reason.run.settle", lambda conn, through_date: (1, 0))
    monkeypatch.setattr("app.reason.run.refresh_earnings", lambda conn, ticker, today: 1)
    monkeypatch.setattr("app.reason.run.sync_fomc", lambda conn, through: 8)
    monkeypatch.setattr(
        "app.reason.run.evaluate_triggers", lambda conn, tickers, on_date: {"price_move": 1}
    )
    monkeypatch.setattr(
        "app.reason.run.score_date", lambda conn, on_date: (RegimeState.GREEN, score)
    )
    monkeypatch.setattr("app.reason.run.build_intake", fake_build)
    monkeypatch.setattr(
        "app.reason.run.completed_through", lambda day, observed_at: date(2026, 6, 9)
    )

    result = prepare_session(
        conn,
        target,
        tmp_path / "out",
        digest_dir=digest_dir,
        watchlist_path=watchlist,
    )

    assert set(refreshed) == {"AMD", "NVDA", "QQQ", "SMH", "SPY"}
    assert refreshed["AMD"][0] == date(2026, 3, 2)
    assert refreshed["NVDA"][0] == date(2026, 3, 2)
    assert refreshed["SMH"][0] == refreshed["SPY"][0] == date(2024, 5, 11)
    assert {end for _, end in refreshed.values()} == {date(2026, 6, 10)}
    assert result.fills_created == 1
    assert result.completed_digest_runs == ["2026-06-10-morning"]
    receipt = json.loads((tmp_path / "out" / "preparation.json").read_text(encoding="utf-8"))
    assert receipt["bundle_path"].endswith("bundle.md")
    conn.close()


def _seed_exited_and_passed_tickers(conn: sqlite3.Connection, tmp_path: Path) -> Path:
    from tests.reason.test_live_submit import _profile

    conn.execute(
        "INSERT INTO x_runs (run_id, slot, started_at, finished_at, status) VALUES "
        "('2026-06-10-morning', 'morning', '2026-06-10', '2026-06-10', 'digested')"
    )
    for snapshot_id, captured_at, tickers in (
        ("snap_before_exit", datetime(2026, 6, 1, 15, tzinfo=UTC), ["COHR", "NVDA"]),
        ("snap_after_exit", datetime(2026, 6, 8, 15, tzinfo=UTC), ["NVDA"]),
    ):
        save_live_portfolio_snapshot(
            conn,
            LivePortfolioSnapshot(
                portfolio_snapshot_id=snapshot_id,
                execution_profile_id="codex",
                broker_account_fingerprint="0" * 16,
                captured_at=captured_at,
                account_equity=100,
                buying_power=50,
                positions=[LivePosition(ticker=ticker, market_value=25) for ticker in tickers],
            ),
            _profile(),
        )
    conn.execute(
        "INSERT INTO decision_records (decision_id, created_at, ticker, decision, record_json) "
        "VALUES ('dec_avgo', '2026-05-01T14:00:00+00:00', 'AVGO', 'PASS', '{}')"
    )
    conn.execute(
        "INSERT INTO review_ledgers VALUES (?, ?, ?)",
        (
            "attempt_hunt",
            json.dumps(
                {
                    "candidates": [
                        {"ticker": "PLTR", "outcome": "PASS"},
                        {"ticker": "MRVL", "outcome": "WATCHLIST"},
                    ]
                }
            ),
            "2026-06-05T15:00:00+00:00",
        ),
    )
    conn.commit()
    upsert_daily_prices(conn, [price_bar("COHR", date(2026, 6, 1))])
    digest_dir = tmp_path / "digests"
    digest_dir.mkdir()
    (digest_dir / "2026-06-10.md").write_text("# digest\n", encoding="utf-8")
    watchlist = tmp_path / "watchlist.md"
    watchlist.write_text("- NVDA \N{EM DASH} approved\n", encoding="utf-8")
    return watchlist


def test_prepare_keeps_pricing_exited_and_passed_tickers_without_triggering_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(tmp_path / "test.db")
    watchlist = _seed_exited_and_passed_tickers(conn, tmp_path)
    refreshed: dict[str, tuple[date, date]] = {}
    earnings_tickers: list[str] = []
    trigger_tickers: list[str] = []

    def fake_refresh(conn: object, ticker: str, start: date, end: date) -> int:
        refreshed[ticker] = (start, end)
        return 1

    def fake_earnings(conn: object, ticker: str, today: date) -> int:
        earnings_tickers.append(ticker)
        return 0

    def fake_triggers(conn: object, tickers: list[str], on_date: date) -> dict[str, int]:
        trigger_tickers.extend(tickers)
        return {}

    def fake_build(
        conn: object, on_date: date, out_dir: str | Path, digest_dir: str | Path, **kwargs: object
    ) -> Path:
        path = Path(out_dir) / "bundle.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# bundle\n", encoding="utf-8")
        return path

    score = RegimeScore(RegimeState.GREEN, 4, {"test": Component(1.0, 4)})
    monkeypatch.setattr("app.reason.run.refresh_ticker", fake_refresh)
    monkeypatch.setattr("app.reason.run.settle", lambda conn, through_date: (0, 0))
    monkeypatch.setattr("app.reason.run.refresh_earnings", fake_earnings)
    monkeypatch.setattr("app.reason.run.sync_fomc", lambda conn, through: 0)
    monkeypatch.setattr("app.reason.run.evaluate_triggers", fake_triggers)
    monkeypatch.setattr(
        "app.reason.run.score_date", lambda conn, on_date: (RegimeState.GREEN, score)
    )
    monkeypatch.setattr("app.reason.run.build_intake", fake_build)
    monkeypatch.setattr(
        "app.reason.run.completed_through", lambda day, observed_at: date(2026, 6, 9)
    )

    result = prepare_session(
        conn,
        date(2026, 6, 10),
        tmp_path / "out",
        digest_dir=tmp_path / "digests",
        watchlist_path=watchlist,
    )

    assert set(refreshed) == {"AVGO", "COHR", "MRVL", "NVDA", "PLTR", "QQQ", "SMH", "SPY"}
    assert refreshed["COHR"] == (date(2026, 5, 27), date(2026, 6, 10))
    assert refreshed["PLTR"] == refreshed["AVGO"] == (date(2026, 3, 2), date(2026, 6, 10))
    assert earnings_tickers == trigger_tickers == ["NVDA"]
    assert result.counterfactual_prices_unavailable == []
    conn.close()


def test_prepare_skips_historical_tickers_whose_bars_reach_the_completed_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(tmp_path / "test.db")
    watchlist = _seed_exited_and_passed_tickers(conn, tmp_path)
    closing_bar = price_bar("PLTR", date(2026, 6, 9)).model_copy(
        update={"fetched_at": datetime(2026, 6, 9, 21, 0, tzinfo=UTC)}
    )
    upsert_daily_prices(conn, [closing_bar])
    refreshed: dict[str, tuple[date, date]] = {}

    def fake_refresh(conn: object, ticker: str, start: date, end: date) -> int:
        refreshed[ticker] = (start, end)
        return 1

    def fake_build(
        conn: object, on_date: date, out_dir: str | Path, digest_dir: str | Path, **kwargs: object
    ) -> Path:
        path = Path(out_dir) / "bundle.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# bundle\n", encoding="utf-8")
        return path

    score = RegimeScore(RegimeState.GREEN, 4, {"test": Component(1.0, 4)})
    monkeypatch.setattr("app.reason.run.refresh_ticker", fake_refresh)
    monkeypatch.setattr("app.reason.run.settle", lambda conn, through_date: (0, 0))
    monkeypatch.setattr("app.reason.run.refresh_earnings", lambda conn, ticker, today: 0)
    monkeypatch.setattr("app.reason.run.sync_fomc", lambda conn, through: 0)
    monkeypatch.setattr("app.reason.run.evaluate_triggers", lambda conn, tickers, on_date: {})
    monkeypatch.setattr(
        "app.reason.run.score_date", lambda conn, on_date: (RegimeState.GREEN, score)
    )
    monkeypatch.setattr("app.reason.run.build_intake", fake_build)
    monkeypatch.setattr(
        "app.reason.run.completed_through", lambda day, observed_at: date(2026, 6, 9)
    )

    result = prepare_session(
        conn,
        date(2026, 6, 10),
        tmp_path / "out",
        digest_dir=tmp_path / "digests",
        watchlist_path=watchlist,
    )

    assert "PLTR" not in refreshed
    assert "PLTR" not in result.refreshed_price_bars
    assert result.counterfactual_prices_unavailable == []
    assert refreshed["COHR"] == (date(2026, 5, 27), date(2026, 6, 10))
    conn.close()


def test_prepare_refreshes_a_historical_ticker_whose_latest_bar_was_fetched_intraday(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(tmp_path / "test.db")
    watchlist = _seed_exited_and_passed_tickers(conn, tmp_path)
    # Fetched at 11:00 ET by a manual trigger run, while the June 9 session still traded.
    intraday_bar = price_bar("PLTR", date(2026, 6, 9)).model_copy(
        update={"fetched_at": datetime(2026, 6, 9, 15, 0, tzinfo=UTC)}
    )
    upsert_daily_prices(conn, [intraday_bar])
    refreshed: dict[str, tuple[date, date]] = {}

    def fake_refresh(conn: object, ticker: str, start: date, end: date) -> int:
        refreshed[ticker] = (start, end)
        return 1

    def fake_build(
        conn: object, on_date: date, out_dir: str | Path, digest_dir: str | Path, **kwargs: object
    ) -> Path:
        path = Path(out_dir) / "bundle.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# bundle\n", encoding="utf-8")
        return path

    score = RegimeScore(RegimeState.GREEN, 4, {"test": Component(1.0, 4)})
    monkeypatch.setattr("app.reason.run.refresh_ticker", fake_refresh)
    monkeypatch.setattr("app.reason.run.settle", lambda conn, through_date: (0, 0))
    monkeypatch.setattr("app.reason.run.refresh_earnings", lambda conn, ticker, today: 0)
    monkeypatch.setattr("app.reason.run.sync_fomc", lambda conn, through: 0)
    monkeypatch.setattr("app.reason.run.evaluate_triggers", lambda conn, tickers, on_date: {})
    monkeypatch.setattr(
        "app.reason.run.score_date", lambda conn, on_date: (RegimeState.GREEN, score)
    )
    monkeypatch.setattr("app.reason.run.build_intake", fake_build)
    monkeypatch.setattr(
        "app.reason.run.completed_through", lambda day, observed_at: date(2026, 6, 9)
    )

    result = prepare_session(
        conn,
        date(2026, 6, 10),
        tmp_path / "out",
        digest_dir=tmp_path / "digests",
        watchlist_path=watchlist,
    )

    assert refreshed["PLTR"] == (date(2026, 6, 4), date(2026, 6, 10))
    assert result.counterfactual_prices_unavailable == []
    conn.close()


def test_a_failing_counterfactual_ticker_is_recorded_while_a_failing_tracked_ticker_aborts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(tmp_path / "test.db")
    watchlist = _seed_exited_and_passed_tickers(conn, tmp_path)
    failing = {"COHR"}

    def fake_refresh(conn: object, ticker: str, start: date, end: date) -> int:
        if ticker in failing:
            raise PricesUnavailable(f"daily bars unavailable for {ticker}")
        return 1

    def fake_build(
        conn: object, on_date: date, out_dir: str | Path, digest_dir: str | Path, **kwargs: object
    ) -> Path:
        path = Path(out_dir) / "bundle.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# bundle\n", encoding="utf-8")
        return path

    score = RegimeScore(RegimeState.GREEN, 4, {"test": Component(1.0, 4)})
    monkeypatch.setattr("app.reason.run.refresh_ticker", fake_refresh)
    monkeypatch.setattr("app.reason.run.settle", lambda conn, through_date: (0, 0))
    monkeypatch.setattr("app.reason.run.refresh_earnings", lambda conn, ticker, today: 0)
    monkeypatch.setattr("app.reason.run.sync_fomc", lambda conn, through: 0)
    monkeypatch.setattr("app.reason.run.evaluate_triggers", lambda conn, tickers, on_date: {})
    monkeypatch.setattr(
        "app.reason.run.score_date", lambda conn, on_date: (RegimeState.GREEN, score)
    )
    monkeypatch.setattr("app.reason.run.build_intake", fake_build)
    monkeypatch.setattr(
        "app.reason.run.completed_through", lambda day, observed_at: date(2026, 6, 9)
    )

    result = prepare_session(
        conn,
        date(2026, 6, 10),
        tmp_path / "out",
        digest_dir=tmp_path / "digests",
        watchlist_path=watchlist,
    )
    failing.add("NVDA")

    assert result.counterfactual_prices_unavailable == ["COHR"]
    assert "COHR" not in result.refreshed_price_bars
    receipt = json.loads((tmp_path / "out" / "preparation.json").read_text(encoding="utf-8"))
    assert receipt["counterfactual_prices_unavailable"] == ["COHR"]
    with pytest.raises(PricesUnavailable, match="NVDA"):
        prepare_session(
            conn,
            date(2026, 6, 10),
            tmp_path / "again",
            digest_dir=tmp_path / "digests",
            watchlist_path=watchlist,
        )
    conn.close()


def test_backfill_prices_fills_every_historical_ticker_and_the_regime_indexes_from_since(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = connect(tmp_path / "test.db")
    _seed_exited_and_passed_tickers(conn, tmp_path)
    conn.close()
    refreshed: dict[str, tuple[date, date]] = {}

    def fake_refresh(conn: object, ticker: str, start: date, end: date) -> int:
        if ticker == "MRVL":
            raise PricesUnavailable(f"daily bars unavailable for {ticker}")
        refreshed[ticker] = (start, end)
        return 3

    monkeypatch.setattr("app.reason.run.refresh_ticker", fake_refresh)
    monkeypatch.setattr(
        "app.reason.run.completed_through", lambda day, observed_at: date(2026, 6, 9)
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "app.reason.run",
            "backfill-prices",
            "--db",
            str(tmp_path / "test.db"),
            "--since",
            "2026-05-01",
            "--date",
            "2026-06-10",
        ],
    )

    main()

    summary = json.loads(capsys.readouterr().out)
    assert summary == {
        "refreshed_price_bars": {
            ticker: 3 for ticker in ("AVGO", "COHR", "NVDA", "PLTR", "QQQ", "SMH", "SPY")
        },
        "unavailable": ["MRVL"],
    }
    assert set(refreshed.values()) == {(date(2026, 5, 1), date(2026, 6, 10))}


def test_backfill_prices_refuses_a_since_after_the_last_completed_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    connect(tmp_path / "test.db").close()
    refreshed: list[str] = []

    def fake_refresh(conn: object, ticker: str, start: date, end: date) -> int:
        refreshed.append(ticker)
        return 1

    monkeypatch.setattr("app.reason.run.refresh_ticker", fake_refresh)
    monkeypatch.setattr(
        "app.reason.run.completed_through", lambda day, observed_at: date(2026, 8, 14)
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "app.reason.run",
            "backfill-prices",
            "--db",
            str(tmp_path / "test.db"),
            "--since",
            "2026-09-01",
            "--date",
            "2026-08-15",
        ],
    )

    with pytest.raises(SystemExit) as exited:
        main()

    assert exited.value.code == 2
    assert refreshed == []
    assert "--since 2026-09-01 is after the last completed session 2026-08-14" in (
        capsys.readouterr().err
    )


def test_backfill_prices_accepts_a_since_on_the_last_completed_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    connect(tmp_path / "test.db").close()
    refreshed: dict[str, tuple[date, date]] = {}

    def fake_refresh(conn: object, ticker: str, start: date, end: date) -> int:
        refreshed[ticker] = (start, end)
        return 1

    monkeypatch.setattr("app.reason.run.refresh_ticker", fake_refresh)
    monkeypatch.setattr(
        "app.reason.run.completed_through", lambda day, observed_at: date(2026, 8, 14)
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "app.reason.run",
            "backfill-prices",
            "--db",
            str(tmp_path / "test.db"),
            "--since",
            "2026-08-14",
            "--date",
            "2026-08-15",
        ],
    )

    main()

    assert json.loads(capsys.readouterr().out)["unavailable"] == []
    assert refreshed == {
        ticker: (date(2026, 8, 14), date(2026, 8, 15)) for ticker in ("QQQ", "SMH", "SPY")
    }


@pytest.mark.parametrize(
    ("kind", "expected_status", "consumed"),
    [
        ("approved", DecisionStatus.ORDER_INTENT_CREATED, True),
        ("rejected", DecisionStatus.POLICY_REJECTED, True),
        ("schema_failed", DecisionStatus.SCHEMA_FAILED, False),
    ],
)
def test_submit_trigger_consumption_matrix(
    tmp_path: Path, kind: str, expected_status: DecisionStatus, consumed: bool
) -> None:
    conn = connect(tmp_path / f"{kind}.db")
    trigger = "manual:NVDA:2026-06-10"
    insert_trigger(conn, "manual", "NVDA", date(2026, 6, 10), date(2026, 6, 10), {})
    record = valid_decision_record_data()
    if kind == "rejected":
        record["proposed_target_weight"] = 0.3
        record["final_target_weight"] = 0.3
    elif kind == "schema_failed":
        record.pop("ticker")

    outcome = submit_decision(conn, record, date(2026, 6, 10), [trigger])

    assert outcome.final_status == expected_status
    status = conn.execute(
        "SELECT status FROM trigger_events WHERE trigger_id = ?", (trigger,)
    ).fetchone()[0]
    assert status == ("consumed" if consumed else "pending")
    conn.close()


def test_intake_extracts_headlines_from_a_real_rendered_digest(tmp_path: Path) -> None:
    from app.x.accounts import Account, upsert_account
    from app.x.pipeline import render_digest
    from app.x.posts import XPost, insert_new_posts

    conn = connect(tmp_path / "test.db")
    now = datetime.now(UTC)
    upsert_account(conn, Account(handle="analyst", user_id="1"))
    insert_new_posts(
        conn,
        [
            XPost(
                post_id="1",
                handle="analyst",
                posted_at=now,
                text="CoWoS capacity\noversubscribed through 2027",
                url="https://x.com/analyst/status/1",
                fetched_at=now,
            )
        ],
    )
    conn.execute(
        """
        INSERT INTO x_runs (run_id, slot, started_at, finished_at, status)
        VALUES ('2026-06-10-morning', 'morning', ?, ?, 'routed')
        """,
        (now.isoformat(), now.isoformat()),
    )
    conn.execute(
        """
        INSERT INTO x_route_decisions
            (post_id, run_id, route, rank, reason, predictor, decided_at)
        VALUES ('1', '2026-06-10-morning', 'digest', 'headline', 'supply signal', 'judge', ?)
        """,
        (now.isoformat(),),
    )
    conn.commit()
    digest_dir = tmp_path / "digests"
    digest_dir.mkdir()
    render_digest(conn, date(2026, 6, 10), digest_dir / "2026-06-10.md")

    bundle_path = build_intake(conn, date(2026, 6, 10), tmp_path / "out", digest_dir)

    bundle = bundle_path.read_text(encoding="utf-8")
    assert (
        "CoWoS capacity oversubscribed through 2027 | supply signal | "
        "https://x.com/analyst/status/1"
    ) in bundle
    assert "No ACTIONABLE headline items." not in bundle
    conn.close()


def test_submit_rejects_self_reported_regime_mismatch(tmp_path: Path) -> None:
    conn = connect(tmp_path / "test.db")
    conn.execute(
        """
        INSERT INTO regime_snapshots VALUES
        ('2026-06-10', 'RED', 'RED', -5, '{"trend": -1}', '2026-06-10T10:00:00Z')
        """
    )
    conn.commit()
    record = valid_decision_record_data()  # fixture's regime_state defaults to GREEN

    outcome = submit_decision(conn, record, date(2026, 6, 10))

    assert outcome.final_status == DecisionStatus.POLICY_REJECTED
    assert "regime_state_mismatch" in outcome.policy_reasons
    conn.close()


def test_submit_uses_latest_snapshot_on_or_before_the_submit_date(tmp_path: Path) -> None:
    conn = connect(tmp_path / "test.db")
    conn.execute(
        """
        INSERT INTO regime_snapshots VALUES
        ('2026-06-01', 'GREEN', 'GREEN', 5, '{"trend": 1}', '2026-06-01T10:00:00Z')
        """
    )
    conn.commit()
    record = valid_decision_record_data()  # regime_state GREEN matches the only snapshot

    outcome = submit_decision(conn, record, date(2026, 6, 10))

    assert outcome.final_status == DecisionStatus.ORDER_INTENT_CREATED
    assert "regime_state_mismatch" not in outcome.policy_reasons
    conn.close()


def test_submit_passes_record_ticker_to_portfolio_context(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}
    expected_portfolio = PortfolioContext(
        holdings_count=0, buy_add_trades_today=0, sell_trim_trades_today=0
    )

    def fake_context(
        conn: object, on_date: date, exclude_ticker: str | None = None
    ) -> PortfolioContext:
        captured["ticker"] = exclude_ticker
        return expected_portfolio

    def fake_process(
        conn: object,
        record: object,
        portfolio: PortfolioContext,
        true_regime_state: object,
        *,
        execution_mode: ExecutionMode,
        execution_profile_id: str,
        received_at: datetime,
        input_identity: object,
        commit: bool,
        recorded_rejection: object,
    ) -> ProcessOutcome:
        captured["portfolio"] = portfolio
        captured["execution_mode"] = execution_mode
        captured["execution_profile_id"] = execution_profile_id
        return ProcessOutcome(decision_id=None, final_status=DecisionStatus.SCHEMA_FAILED)

    monkeypatch.setattr("app.reason.run.portfolio_context", fake_context)
    monkeypatch.setattr("app.reason.run.process_decision", fake_process)

    with closing(connect(":memory:")) as conn:
        submit_decision(conn, {"ticker": "nvda"}, date(2026, 6, 10))

    assert captured == {
        "ticker": "nvda",
        "portfolio": expected_portfolio,
        "execution_mode": ExecutionMode.PAPER,
        "execution_profile_id": "",
    }


def test_submit_cli_prints_full_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    input_path = tmp_path / "decision.json"
    record = valid_decision_record_data()
    input_path.write_text(json.dumps(record, default=str), encoding="utf-8")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "app.reason.run",
            "--db",
            str(tmp_path / "test.db"),
            "submit",
            "--in",
            str(input_path),
            "--date",
            "2026-06-10",
        ],
    )

    main()

    outcome = json.loads(capsys.readouterr().out)
    assert outcome["final_status"] == "order_intent_created"
    assert outcome["policy_reasons"] == []
    assert outcome["order_intent_id"] == "oi_dec_001"


def test_a_started_digester_run_past_the_task_kill_limit_stops_blocking_reviews(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "stale-started.db")
    digest = tmp_path / "2026-06-10.md"
    digest.write_text("# digest\n", encoding="utf-8")
    conn.executemany(
        "INSERT INTO x_runs (run_id, slot, started_at, status) VALUES (?, ?, ?, ?)",
        [
            ("2026-06-10-morning", "morning", "2026-06-10T13:45:00+00:00", "digested"),
            ("2026-06-10-midday", "midday", "2026-06-10T16:30:00+00:00", "started"),
        ],
    )
    conn.commit()

    with pytest.raises(ValueError, match="aren't complete"):
        _completed_digest_runs(
            conn, date(2026, 6, 10), digest, now=datetime(2026, 6, 10, 17, tzinfo=UTC)
        )

    assert _completed_digest_runs(
        conn, date(2026, 6, 10), digest, now=datetime(2026, 6, 10, 17, 20, tzinfo=UTC)
    ) == ["2026-06-10-morning"]
    conn.close()


def test_an_all_failed_x_day_only_waives_the_digest_for_a_caller_that_asks(tmp_path: Path) -> None:
    conn = connect(tmp_path / "all-failed.db")
    digest = tmp_path / "2026-06-10.md"
    conn.execute(
        "INSERT INTO x_runs (run_id, slot, started_at, status) VALUES "
        "('2026-06-10-morning', 'morning', '2026-06-10T13:45:00+00:00', 'failed')"
    )
    conn.commit()
    now = datetime(2026, 6, 10, 21, 45, tzinfo=UTC)

    with pytest.raises(FileNotFoundError, match="missing same-day digest"):
        _completed_digest_runs(conn, date(2026, 6, 10), digest, now=now)

    assert (
        _completed_digest_runs(conn, date(2026, 6, 10), digest, allow_missing_digest=True, now=now)
        == []
    )

    conn.execute("UPDATE x_runs SET status='started', started_at=?", (now.isoformat(),))
    conn.commit()
    with pytest.raises(ValueError, match="aren't complete"):
        _completed_digest_runs(conn, date(2026, 6, 10), digest, allow_missing_digest=True, now=now)
    conn.close()


def test_live_preparation_banners_an_unavailable_x_digest_and_stays_quiet_once_one_lands(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "live-digest.db")
    profile = ExecutionProfile(
        execution_profile_id="codex",
        agent_provider="CODEX",
        account_alias="codex-agentic",
        broker_account_fingerprint="0" * 16,
        enabled=True,
        max_order_notional=20,
        max_quote_age_seconds=60,
        max_spread_bps=50,
    )
    snapshot = LivePortfolioSnapshot(
        portfolio_snapshot_id="snap_codex",
        execution_profile_id="codex",
        broker_account_fingerprint=profile.broker_account_fingerprint,
        captured_at=datetime(2026, 8, 27, 20, tzinfo=UTC),
        account_equity=100,
        buying_power=100,
    )
    save_live_portfolio_snapshot(conn, snapshot, profile)
    conn.execute(
        "INSERT INTO x_runs (run_id, slot, started_at, status) VALUES "
        "('2026-08-27-midday', 'midday', '2026-08-27T16:30:00+00:00', 'failed')"
    )
    conn.commit()
    digests = tmp_path / "digests"
    digests.mkdir()
    start = datetime(2026, 8, 27, 20, 1, tzinfo=UTC)

    degraded = prepare_live_runs(
        conn,
        date(2026, 8, 27),
        "close",
        tmp_path / "degraded",
        [("codex", "Codex", "snap_codex")],
        digest_dir=digests,
        started_at=start,
    )
    bundle = Path(degraded[0].shared_bundle_path).read_text(encoding="utf-8")
    assert "X digest unavailable for 2026-08-27" in bundle
    assert "independently fresh broker and market data" in bundle

    (digests / "2026-08-27.md").write_text(
        "# digest\n\n## Actionable\n\n- A headline.\n", encoding="utf-8"
    )
    conn.execute("UPDATE x_runs SET status='digested'")
    conn.commit()
    healthy = prepare_live_runs(
        conn,
        date(2026, 8, 27),
        "midday",
        tmp_path / "healthy",
        [("codex", "Codex", "snap_codex")],
        digest_dir=digests,
        started_at=start,
    )
    assert "X digest unavailable" not in Path(healthy[0].shared_bundle_path).read_text(
        encoding="utf-8"
    )
    conn.close()


def test_paper_preparation_only_waives_a_missing_x_digest_when_explicitly_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(tmp_path / "paper-degraded.db")
    conn.execute(
        "INSERT INTO x_runs (run_id, slot, started_at, status) VALUES "
        "('2026-06-10-morning', 'morning', '2026-06-10T13:45:00+00:00', 'failed')"
    )
    conn.commit()
    digest_dir = tmp_path / "digests"
    digest_dir.mkdir()
    watchlist = tmp_path / "watchlist.md"
    watchlist.write_text("- NVDA \N{EM DASH} approved\n", encoding="utf-8")
    banners: list[object] = []

    def fake_build(
        conn: object, on_date: date, out_dir: str | Path, digest_dir: str | Path, **kwargs: object
    ) -> Path:
        banners.append(kwargs.get("digest_banner"))
        path = Path(out_dir) / "bundle.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# bundle\n", encoding="utf-8")
        return path

    score = RegimeScore(RegimeState.GREEN, 4, {"test": Component(1.0, 4)})
    monkeypatch.setattr("app.reason.run.refresh_ticker", lambda *args: 0)
    monkeypatch.setattr("app.reason.run.settle", lambda conn, through_date: (0, 0))
    monkeypatch.setattr("app.reason.run.refresh_earnings", lambda conn, ticker, today: 0)
    monkeypatch.setattr("app.reason.run.sync_fomc", lambda conn, through: 0)
    monkeypatch.setattr("app.reason.run.evaluate_triggers", lambda conn, tickers, on_date: {})
    monkeypatch.setattr(
        "app.reason.run.score_date", lambda conn, on_date: (RegimeState.GREEN, score)
    )
    monkeypatch.setattr("app.reason.run.build_intake", fake_build)

    with pytest.raises(FileNotFoundError, match="missing same-day digest"):
        prepare_session(
            conn,
            date(2026, 6, 10),
            tmp_path / "strict",
            digest_dir=digest_dir,
            watchlist_path=watchlist,
        )

    result = prepare_session(
        conn,
        date(2026, 6, 10),
        tmp_path / "allowed",
        digest_dir=digest_dir,
        watchlist_path=watchlist,
        allow_missing_digest=True,
    )

    assert result.completed_digest_runs == []
    assert len(banners) == 1
    assert "X digest unavailable for 2026-06-10" in str(banners[0])
    conn.close()


def test_pending_headline_triggers_skip_what_the_digests_print_and_anything_two_sessions_old(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "test.db")
    today, stale = date(2026, 6, 10), date(2026, 6, 5)
    insert_trigger(
        conn,
        "digest_headline",
        "printed",
        today,
        today,
        {"handle": "a", "reason": "r", "url": "https://x.com/a/status/printed"},
    )
    insert_trigger(
        conn,
        "digest_headline",
        "unprinted",
        today,
        today,
        {"handle": "b", "reason": "r", "url": "https://x.com/b/status/unprinted"},
    )
    insert_trigger(
        conn,
        "digest_headline",
        "old",
        stale,
        stale,
        {"handle": "c", "reason": "r", "url": "https://x.com/c/status/old"},
    )
    insert_trigger(conn, "price_move", "NVDA", stale, stale, {"move": "large"})
    digest_dir = tmp_path / "digests"
    digest_dir.mkdir()
    (digest_dir / "2026-06-10.md").write_text(
        "# 2026-06-10\n\n## Actionable\n\n- @a | 2026-06-10 | Chips | r | "
        "https://x.com/a/status/printed\n",
        encoding="utf-8",
    )

    bundle = build_intake(conn, today, tmp_path / "out", digest_dir).read_text(encoding="utf-8")
    pending = bundle.split("## Pending triggers")[1].split("## Recent daily digests")[0]

    assert "unprinted" in pending
    assert "price_move / NVDA" in pending
    assert "status/printed" not in pending
    assert "status/old" not in pending
    assert "2 digest headline triggers" in pending
    assert len(json.loads((tmp_path / "out" / "triggers.json").read_text())) == 4
    conn.close()


def _live_snapshot(conn: object, captured_at: datetime) -> None:
    from tests.reason.test_live_submit import _profile

    save_live_portfolio_snapshot(
        conn,  # type: ignore[arg-type]
        LivePortfolioSnapshot(
            portfolio_snapshot_id="snap_codex",
            execution_profile_id="codex",
            broker_account_fingerprint="0" * 16,
            captured_at=captured_at,
            account_equity=100,
            buying_power=100,
        ),
        _profile(),
    )


def test_live_preparation_waits_on_a_newer_digest_in_flight_and_banners_a_lost_digest_file(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "digest-state.db")
    start = datetime(2026, 8, 27, 20, 1, tzinfo=UTC)
    _live_snapshot(conn, start - timedelta(minutes=1))
    digests = tmp_path / "digests"
    digests.mkdir()
    (digests / "2026-08-27.md").write_text("# digest\n\n## Actionable\n\n- A.\n", encoding="utf-8")
    conn.executemany(
        "INSERT INTO x_runs (run_id, slot, started_at, status) VALUES (?, ?, ?, ?)",
        [
            ("2026-08-27-morning", "morning", "2026-08-27T13:45:00+00:00", "digested"),
            ("2026-08-27-close", "close", (start - timedelta(minutes=10)).isoformat(), "started"),
        ],
    )
    conn.commit()

    def prepare(slot: str) -> str:
        runs = prepare_live_runs(
            conn,
            date(2026, 8, 27),
            slot,
            tmp_path / slot,
            [("codex", "Codex", "snap_codex")],
            digest_dir=digests,
            started_at=start,
        )
        return Path(runs[0].shared_bundle_path).read_text(encoding="utf-8")

    with pytest.raises(ValueError, match="aren't complete"):
        prepare("close")
    conn.execute("UPDATE x_runs SET status='failed' WHERE run_id='2026-08-27-close'")
    conn.commit()
    (digests / "2026-08-27.md").unlink()

    assert "X digest unavailable for 2026-08-27 (status: digest file missing)" in prepare("close")
    assert (
        _completed_digest_runs(
            conn,
            date(2026, 8, 27),
            digests / "2026-08-27.md",
            allow_missing_digest=True,
            now=start,
        )
        == []
    )
    with pytest.raises(FileNotFoundError):
        _completed_digest_runs(conn, date(2026, 8, 27), digests / "2026-08-27.md", now=start)
    conn.close()


def test_an_intake_near_the_start_of_calendar_coverage_still_renders_its_triggers(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "coverage.db")
    day = date(2026, 1, 5)
    insert_trigger(
        conn,
        "digest_headline",
        "early",
        day,
        day,
        {"handle": "a", "reason": "r", "url": "https://x.com/a/status/early"},
    )

    bundle = build_intake(conn, day, tmp_path / "out", tmp_path / "digests").read_text(
        encoding="utf-8"
    )

    assert "status/early" in bundle
    conn.close()


def test_a_digest_with_only_a_synthesis_still_reaches_the_review(tmp_path: Path) -> None:
    conn = connect(tmp_path / "synthesis.db")
    digests = tmp_path / "digests"
    digests.mkdir()
    (digests / "2026-06-10.md").write_text(
        "# 2026-06-10\n\n## Actionable\n\n## Synthesis\n\nQuiet tape; nothing new on holdings.\n",
        encoding="utf-8",
    )

    bundle = build_intake(conn, date(2026, 6, 10), tmp_path / "out", digests).read_text(
        encoding="utf-8"
    )

    assert "Quiet tape; nothing new on holdings." in bundle
    assert "No ACTIONABLE headline items." in bundle
    conn.close()


def test_a_resumed_digester_run_exported_after_a_later_slot_completed_is_not_superseded(
    tmp_path: Path,
) -> None:
    from app.x.pipeline import render_digest

    conn = connect(tmp_path / "resumed-export.db")
    digest = tmp_path / "2026-06-10.md"
    digest.write_text("# digest\n", encoding="utf-8")
    conn.executemany(
        "INSERT INTO x_runs (run_id, slot, started_at, activity_at, status) VALUES (?, ?, ?, ?, ?)",
        [
            (
                "2026-06-10-morning",
                "morning",
                "2026-06-10T13:45:00+00:00",
                "2026-06-10T21:45:00+00:00",
                "exported",
            ),
            (
                "2026-06-10-midday",
                "midday",
                "2026-06-10T17:45:00+00:00",
                "2026-06-10T17:45:00+00:00",
                "digested",
            ),
        ],
    )
    conn.commit()
    now = datetime(2026, 6, 10, 22, tzinfo=UTC)

    with pytest.raises(ValueError, match="aren't complete"):
        _completed_digest_runs(conn, date(2026, 6, 10), digest, allow_missing_digest=True, now=now)
    render_digest(conn, date(2026, 6, 10), digest)
    assert conn.execute(
        "SELECT status FROM x_runs WHERE run_id='2026-06-10-morning'"
    ).fetchone() == ("exported",)

    conn.execute("UPDATE x_runs SET status='routed' WHERE run_id='2026-06-10-morning'")
    conn.commit()
    render_digest(conn, date(2026, 6, 10), digest)
    assert sorted(_completed_digest_runs(conn, date(2026, 6, 10), digest, now=now)) == [
        "2026-06-10-midday",
        "2026-06-10-morning",
    ]
    conn.close()
