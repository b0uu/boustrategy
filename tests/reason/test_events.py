import sqlite3
import sys
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.reason import events
from app.schemas.live_execution import LivePortfolioSnapshot
from app.schemas.runtime import ScheduleRevision
from app.storage.database import connect
from app.storage.records import save_live_portfolio_snapshot
from app.storage.schedules import save_schedule
from app.triggers.store import insert_trigger, trigger_id
from app.x.calendar import NEW_YORK
from tests.reason.test_live_submit import _profile

# 2026-11-27 is the NYSE half day after Thanksgiving; the session closes at 13:00 ET.
HALF_DAY = datetime(2026, 11, 27, tzinfo=NEW_YORK).date()
REGULAR_DAY = datetime(2026, 12, 2, tzinfo=NEW_YORK).date()


def _snapshot(conn: sqlite3.Connection, captured_at: datetime) -> LivePortfolioSnapshot:
    snapshot = LivePortfolioSnapshot(
        portfolio_snapshot_id="snap_codex",
        execution_profile_id="codex",
        broker_account_fingerprint="0" * 16,
        captured_at=captured_at,
        account_equity=100,
        buying_power=100,
    )
    save_live_portfolio_snapshot(conn, snapshot, _profile())
    return snapshot


def _in_crisis(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(events, "crisis_reasons", lambda *args: ["index_drawdown"])
    monkeypatch.setattr(events, "holdings_due", lambda *args, **kwargs: [])


def _at(day: Any, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), NEW_YORK).astimezone(UTC)


def test_a_half_day_alert_fires_before_its_early_cutoff_without_waiting_on_a_midday_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(tmp_path / "half-day.db")
    _in_crisis(monkeypatch)
    snapshot = _snapshot(conn, _at(HALF_DAY, 12))

    before_cutoff = events.event_review_cause(conn, snapshot, _at(HALF_DAY, 12, 40))
    after_cutoff = events.event_review_cause(conn, snapshot, _at(HALF_DAY, 12, 50))
    regular_preclose = events.event_review_cause(conn, snapshot, _at(REGULAR_DAY, 15, 50))

    assert before_cutoff == "crisis"
    assert after_cutoff is None
    assert regular_preclose is None
    conn.close()


def test_the_quiet_window_follows_the_profile_s_configured_review_times(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(tmp_path / "schedules.db")
    _in_crisis(monkeypatch)
    snapshot = _snapshot(conn, _at(REGULAR_DAY, 11))
    save_schedule(
        conn,
        ScheduleRevision(
            schedule_id="live-late-morning",
            revision=1,
            mode="live",
            account_id="0" * 16,
            execution_profile_id="codex",
            schedule_mode="scheduled",
            enabled=True,
            slot="late-morning",
            due_local=time(11),
            early_close_due_local=None,
            configured_at=_at(REGULAR_DAY, 8),
        ),
        _profile(),
    )

    near_configured = events.event_review_cause(conn, snapshot, _at(REGULAR_DAY, 11, 10))
    near_unconfigured = events.event_review_cause(conn, snapshot, _at(REGULAR_DAY, 13, 10))

    assert near_configured is None
    assert near_unconfigured == "crisis"
    conn.close()


@pytest.mark.parametrize("failing", ["collect_snapshot", "prepare_live_runs"])
def test_a_failed_event_review_start_releases_its_cause_and_daily_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    database = tmp_path / "event.db"
    now = _at(REGULAR_DAY, 11, 40)
    setup = connect(database)
    fresh = _snapshot(setup, now - timedelta(minutes=5))
    setup.close()

    def broken(*args: object, **kwargs: object) -> object:
        raise RuntimeError(f"{failing} failed")

    monkeypatch.setattr(events, "datetime", _Frozen(now))
    monkeypatch.setattr(events, "load_live_profiles", lambda path: [])
    monkeypatch.setattr(events, "get_live_profile", lambda profiles, name: _profile())
    monkeypatch.setattr(events, "default_codex_home", lambda: tmp_path)
    monkeypatch.setattr(events, "event_review_cause", lambda *args: "crisis")
    monkeypatch.setattr(events, failing, broken)
    if failing == "prepare_live_runs":
        monkeypatch.setattr(events, "collect_snapshot", lambda *args, **kwargs: fresh)
    monkeypatch.setattr(
        sys,
        "argv",
        ["events", "--db", str(database), "--profile", "codex", "--model", "model"],
    )

    with pytest.raises(RuntimeError, match=f"{failing} failed"):
        events.main()

    conn = connect(database)
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM trigger_events WHERE trigger_type='event_review'"
        ).fetchone()[0]
        == 0
    )
    conn.close()


def test_an_event_review_another_check_already_started_is_not_started_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database = tmp_path / "event.db"
    now = _at(REGULAR_DAY, 11, 40)
    setup = connect(database)
    _snapshot(setup, now - timedelta(minutes=5))
    insert_trigger(setup, "event_review", "crisis", REGULAR_DAY, REGULAR_DAY, {})
    setup.close()
    collected: list[object] = []

    monkeypatch.setattr(events, "datetime", _Frozen(now))
    monkeypatch.setattr(events, "load_live_profiles", lambda path: [])
    monkeypatch.setattr(events, "get_live_profile", lambda profiles, name: _profile())
    monkeypatch.setattr(events, "default_codex_home", lambda: tmp_path)
    monkeypatch.setattr(events, "event_review_cause", lambda *args: "crisis")
    monkeypatch.setattr(events, "collect_snapshot", lambda *args, **kwargs: collected.append(1))
    monkeypatch.setattr(
        sys,
        "argv",
        ["events", "--db", str(database), "--profile", "codex", "--model", "model"],
    )

    events.main()

    assert collected == []
    assert capsys.readouterr().out.strip() == '{"cause": null}'
    conn = connect(database)
    assert conn.execute(
        "SELECT trigger_id FROM trigger_events WHERE trigger_type='event_review'"
    ).fetchall() == [(trigger_id("event_review", "crisis", REGULAR_DAY),)]
    conn.close()


class _Frozen:
    """Stands in for the datetime class inside app.reason.events, pinning now()."""

    def __init__(self, now: datetime) -> None:
        self._now = now

    def now(self, tz: object = None) -> datetime:
        return self._now


def test_an_event_review_whose_intake_assembly_fails_releases_its_slot_and_retries_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "event.db"
    now = _at(REGULAR_DAY, 11, 40)
    setup = connect(database)
    fresh = _snapshot(setup, datetime.now(UTC) - timedelta(minutes=1))
    setup.close()

    def broken(*args: object, **kwargs: object) -> object:
        raise ValueError("assembly failed")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(events, "datetime", _Frozen(now))
    monkeypatch.setattr(events, "load_live_profiles", lambda path: [])
    monkeypatch.setattr(events, "get_live_profile", lambda profiles, name: _profile())
    monkeypatch.setattr(events, "default_codex_home", lambda: tmp_path)
    monkeypatch.setattr(events, "event_review_cause", lambda *args: "crisis")
    monkeypatch.setattr(events, "collect_snapshot", lambda *args, **kwargs: fresh)
    monkeypatch.setattr(events, "assemble_intake", broken)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "events",
            "--db",
            str(database),
            "--profile",
            "codex",
            "--model",
            "model",
            "--digest-dir",
            str(tmp_path / "digests"),
        ],
    )

    for _ in range(2):
        with pytest.raises(ValueError, match="assembly failed"):
            events.main()

    conn = connect(database)
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM trigger_events WHERE trigger_type='event_review'"
        ).fetchone()[0]
        == 0
    )
    assert conn.execute("SELECT slot, result FROM reasoning_runs ORDER BY slot").fetchall() == [
        ("event-1", "FAILED"),
        ("event-2", "FAILED"),
    ]
    conn.close()


@pytest.mark.parametrize("inactive", ["manual", "disabled", "paused"])
def test_only_active_automatic_review_times_quiet_alerts_once_schedules_are_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inactive: str
) -> None:
    conn = connect(tmp_path / f"{inactive}.db")
    _in_crisis(monkeypatch)
    snapshot = _snapshot(conn, _at(REGULAR_DAY, 11))
    save_schedule(
        conn,
        ScheduleRevision(
            schedule_id="live-midday",
            revision=1,
            mode="live",
            account_id="0" * 16,
            execution_profile_id="codex",
            schedule_mode="manual" if inactive == "manual" else "scheduled",
            enabled=inactive != "disabled",
            paused=inactive == "paused",
            slot="midday",
            due_local=time(13),
            early_close_due_local=None,
            configured_at=_at(REGULAR_DAY, 8),
        ),
        _profile(),
    )

    near_inactive = events.event_review_cause(conn, snapshot, _at(REGULAR_DAY, 13, 10))

    assert near_inactive == "crisis"
    conn.close()


def test_an_event_review_authors_at_the_requested_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "event.db"
    now = _at(REGULAR_DAY, 11, 40)
    setup = connect(database)
    fresh = _snapshot(setup, datetime.now(UTC) - timedelta(minutes=1))
    setup.close()
    forwarded: list[object] = []

    def capture(*args: object, **kwargs: object) -> object:
        forwarded.append(kwargs["reasoning_effort"])
        return type("Attempt", (), {"status": "no_action"})()

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(events, "datetime", _Frozen(now))
    monkeypatch.setattr(events, "load_live_profiles", lambda path: [])
    monkeypatch.setattr(events, "get_live_profile", lambda profiles, name: _profile())
    monkeypatch.setattr(events, "default_codex_home", lambda: tmp_path)
    monkeypatch.setattr(events, "event_review_cause", lambda *args: "crisis")
    monkeypatch.setattr(events, "collect_snapshot", lambda *args, **kwargs: fresh)
    monkeypatch.setattr(events, "assemble_intake", lambda conn, run, out, profile: run)
    monkeypatch.setattr(events, "execute_attempt", capture)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "events",
            "--db",
            str(database),
            "--profile",
            "codex",
            "--model",
            "model",
            "--digest-dir",
            str(tmp_path / "digests"),
            "--reasoning-effort",
            "high",
        ],
    )

    events.main()

    assert forwarded == ["high"]
