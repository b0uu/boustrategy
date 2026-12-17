import hashlib
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest

from app.reason import scheduler
from app.reason.codex_runner import RunnerFailure
from app.reason.run import PreparationResult
from app.schemas.runtime import AuthoredOutput, ScheduleRevision, SchedulerObservation
from app.storage.database import connect
from app.storage.schedules import observe, record_due, save_schedule
from tests.reason.test_runtime import NOW, paper_run


def test_scheduled_restart_reuses_prepared_occurrence_and_duplicate_workers_do_not_rerun(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source.db"
    conn = connect(source, wal=True)
    schedule = ScheduleRevision(
        schedule_id="close",
        revision=1,
        mode="paper",
        account_id="paper",
        schedule_mode="scheduled",
        enabled=True,
        configured_at=NOW - timedelta(hours=2),
    )
    save_schedule(conn, schedule)
    observe(
        conn,
        SchedulerObservation(
            schedule_id="close",
            revision=1,
            observed_at=NOW,
            observer="worker",
            configured=True,
            enabled=True,
        ),
    )
    occurrence = record_due(conn, "close", NOW)[0]
    prepared = paper_run(conn, tmp_path, origin="scheduled", occurrence_id=occurrence)
    receipt = PreparationResult(
        session_date=NOW.date(),
        prepared_at=NOW,
        digest_path="digest.md",
        completed_digest_runs=["digest"],
        refreshed_price_bars={},
        refreshed_calendar_events={},
        fills_created=0,
        intents_awaiting_price=0,
        trigger_counts={},
        regime="GREEN",
        raw_regime="GREEN",
        regime_score=5,
        bundle_path=prepared.intake_path,
    )
    receipt_path = tmp_path / "preparation.json"
    receipt_path.write_text(receipt.model_dump_json(), encoding="utf-8")
    conn.close()
    monkeypatch.setattr(scheduler, "_completed_digest_runs", lambda *args, **kwargs: ["digest"])
    barrier = Barrier(2)

    def synchronized_due(*args: object) -> list[str]:
        with closing(connect(source)) as db, db:
            result = record_due(db, "close", NOW)
        barrier.wait(timeout=10)
        return result

    monkeypatch.setattr(scheduler, "record_due", synchronized_due)
    calls: list[str] = []

    def author(prompt: str, **kwargs: object) -> AuthoredOutput:
        calls.append(prompt)
        return AuthoredOutput(public_summary="No action after review.")

    def worker(index: int) -> list[dict[str, object]]:
        db = connect(source)
        try:
            return scheduler.execute_due(
                db,
                "close",
                "model",
                NOW,
                output_dir=tmp_path / "intakes",
                log_root=tmp_path / "logs",
                digest_dir=tmp_path,
                paper_intake=receipt_path,
                runner=author,
                clock=lambda: NOW,
            )
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(worker, range(2)))
    assert len(calls) == 1
    assert any(item["status"] == "no_action" for rows in outcomes for item in rows)
    conn = connect(source)
    assert conn.execute("SELECT COUNT(*) FROM runtime_runs").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM runtime_attempts").fetchone()[0] == 1
    assert (
        hashlib.sha256(Path(prepared.intake_path).read_bytes()).hexdigest()
        == prepared.intake_sha256
    )
    conn.close()


def test_missing_dependency_keeps_private_diagnostics_then_grace_skips(tmp_path: Path) -> None:
    conn = connect(tmp_path / "source.db")
    schedule = ScheduleRevision(
        schedule_id="private-close",
        revision=1,
        mode="paper",
        account_id="paper",
        schedule_mode="scheduled",
        enabled=True,
        configured_at=NOW - timedelta(hours=2),
    )
    save_schedule(conn, schedule)
    result = scheduler.execute_due(
        conn,
        schedule.schedule_id,
        "model",
        NOW,
        output_dir=tmp_path / "intakes",
        log_root=tmp_path / "logs",
        digest_dir=tmp_path / "missing",
    )
    assert result == [{"status": "waiting", "reason": "dependency_missing"}]
    logs = list((tmp_path / "logs").rglob("dependency.txt"))
    assert len(logs) == 1 and "missing same-day digest" in logs[0].read_text(encoding="utf-8")
    late = NOW + timedelta(hours=1)
    assert (
        scheduler.execute_due(
            conn,
            schedule.schedule_id,
            "model",
            late,
            output_dir=tmp_path / "intakes",
            log_root=tmp_path / "logs",
            digest_dir=tmp_path,
        )
        == []
    )
    assert conn.execute(
        "SELECT status, reason, waited_on FROM schedule_occurrences"
    ).fetchone() == ("skipped", "grace_expired", "digest")
    assert conn.execute("SELECT COUNT(*) FROM runtime_attempts").fetchone()[0] == 0
    conn.close()


def test_an_oversized_intake_waits_on_record_instead_of_crashing_the_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(tmp_path / "oversized.db")
    schedule = ScheduleRevision(
        schedule_id="oversized-close",
        revision=1,
        mode="paper",
        account_id="paper",
        schedule_mode="scheduled",
        enabled=True,
        configured_at=NOW - timedelta(hours=2),
    )
    save_schedule(conn, schedule)
    prepared = paper_run(conn, tmp_path, origin="manual")
    receipt = PreparationResult(
        session_date=NOW.date(),
        prepared_at=NOW,
        digest_path="digest.md",
        completed_digest_runs=["digest"],
        refreshed_price_bars={},
        refreshed_calendar_events={},
        fills_created=0,
        intents_awaiting_price=0,
        trigger_counts={},
        regime="GREEN",
        raw_regime="GREEN",
        regime_score=5,
        bundle_path=prepared.intake_path,
    )
    receipt_path = tmp_path / "oversized-preparation.json"
    receipt_path.write_text(receipt.model_dump_json(), encoding="utf-8")
    monkeypatch.setattr(scheduler, "_completed_digest_runs", lambda *args, **kwargs: ["digest"])

    def oversized(*args: object) -> None:
        raise ValueError("intake_too_large")

    monkeypatch.setattr(scheduler, "assemble_intake", oversized)

    result = scheduler.execute_due(
        conn,
        schedule.schedule_id,
        "model",
        NOW,
        output_dir=tmp_path / "oversized-intakes",
        log_root=tmp_path / "oversized-logs",
        digest_dir=tmp_path,
        paper_intake=receipt_path,
    )

    assert result == [{"status": "waiting", "reason": "intake_too_large"}]
    assert conn.execute(
        "SELECT status, reason, waited_on FROM schedule_occurrences"
    ).fetchone() == ("waiting", "intake_too_large", "intake_size")
    conn.close()


def test_grace_window_crossing_et_midnight_skips_instead_of_crashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "midnight.db"
    conn = connect(source)
    schedule = ScheduleRevision(
        schedule_id="midnight-close",
        revision=1,
        mode="paper",
        account_id="paper",
        schedule_mode="scheduled",
        enabled=True,
        configured_at=NOW - timedelta(hours=2),
        grace_seconds=8 * 3600,
    )
    save_schedule(conn, schedule)
    prepared = paper_run(conn, tmp_path, origin="manual")
    receipt = PreparationResult(
        session_date=NOW.date(),
        prepared_at=NOW,
        digest_path="digest.md",
        completed_digest_runs=["digest"],
        refreshed_price_bars={},
        refreshed_calendar_events={},
        fills_created=0,
        intents_awaiting_price=0,
        trigger_counts={},
        regime="GREEN",
        raw_regime="GREEN",
        regime_score=5,
        bundle_path=prepared.intake_path,
    )
    receipt_path = tmp_path / "midnight-preparation.json"
    receipt_path.write_text(receipt.model_dump_json(), encoding="utf-8")
    monkeypatch.setattr(scheduler, "_completed_digest_runs", lambda *args, **kwargs: ["digest"])

    late = NOW + timedelta(hours=7)
    result = scheduler.execute_due(
        conn,
        schedule.schedule_id,
        "model",
        late,
        output_dir=tmp_path / "midnight-intakes",
        log_root=tmp_path / "midnight-logs",
        digest_dir=tmp_path,
        paper_intake=receipt_path,
    )

    assert result == []
    assert conn.execute(
        "SELECT session_date, status, reason FROM schedule_occurrences"
    ).fetchone() == ("2026-06-10", "skipped", "grace_expired")
    assert conn.execute("SELECT COUNT(*) FROM runtime_attempts").fetchone()[0] == 0
    conn.close()

    same_day_conn = connect(tmp_path / "same-day.db")
    same_day_schedule = schedule.model_copy(update={"schedule_id": "same-day-close"})
    save_schedule(same_day_conn, same_day_schedule)
    same_day = NOW + timedelta(hours=5)
    same_day_result = scheduler.execute_due(
        same_day_conn,
        same_day_schedule.schedule_id,
        "model",
        same_day,
        output_dir=tmp_path / "same-day-intakes",
        log_root=tmp_path / "same-day-logs",
        digest_dir=tmp_path / "missing",
    )
    assert same_day_result == [{"status": "waiting", "reason": "dependency_missing"}]
    assert same_day_conn.execute("SELECT status, reason FROM schedule_occurrences").fetchone() == (
        "waiting",
        "dependency_missing",
    )
    same_day_conn.close()


def _scheduled_paper(
    conn: sqlite3.Connection, tmp_path: Path, schedule_id: str
) -> tuple[str, Path]:
    schedule = ScheduleRevision(
        schedule_id=schedule_id,
        revision=1,
        mode="paper",
        account_id="paper",
        schedule_mode="scheduled",
        enabled=True,
        configured_at=NOW - timedelta(hours=2),
    )
    save_schedule(conn, schedule)
    observe(
        conn,
        SchedulerObservation(
            schedule_id=schedule_id,
            revision=1,
            observed_at=NOW,
            observer="worker",
            configured=True,
            enabled=True,
        ),
    )
    occurrence = record_due(conn, schedule_id, NOW)[0]
    prepared = paper_run(conn, tmp_path, origin="scheduled", occurrence_id=occurrence)
    receipt = PreparationResult(
        session_date=NOW.date(),
        prepared_at=NOW,
        digest_path="digest.md",
        completed_digest_runs=["digest"],
        refreshed_price_bars={},
        refreshed_calendar_events={},
        fills_created=0,
        intents_awaiting_price=0,
        trigger_counts={},
        regime="GREEN",
        raw_regime="GREEN",
        regime_score=5,
        bundle_path=prepared.intake_path,
    )
    receipt_path = tmp_path / f"{schedule_id}-preparation.json"
    receipt_path.write_text(receipt.model_dump_json(), encoding="utf-8")
    return occurrence, receipt_path


def test_a_transient_runner_failure_before_submitting_auto_retries_once_inside_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(tmp_path / "retry.db")
    _, receipt_path = _scheduled_paper(conn, tmp_path, "retry-close")
    monkeypatch.setattr(scheduler, "_completed_digest_runs", lambda *args, **kwargs: ["digest"])
    prompts: list[str] = []

    def flaky(prompt: str, **kwargs: object) -> AuthoredOutput:
        prompts.append(prompt)
        if len(prompts) == 1:
            raise RunnerFailure("runner_failed")
        return AuthoredOutput(public_summary="No action after review.")

    def tick(moment: datetime) -> list[dict[str, object]]:
        return scheduler.execute_due(
            conn,
            "retry-close",
            "model",
            moment,
            output_dir=tmp_path / "retry-intakes",
            log_root=tmp_path / "retry-logs",
            digest_dir=tmp_path,
            paper_intake=receipt_path,
            runner=flaky,
            clock=lambda: moment,
        )

    assert [item["status"] for item in tick(NOW)] == ["failed"]
    assert [item["status"] for item in tick(NOW + timedelta(minutes=5))] == ["no_action"]
    assert len(prompts) == 2
    assert conn.execute(
        "SELECT attempt_number, status, reason FROM runtime_attempts ORDER BY attempt_number"
    ).fetchall() == [(1, "failed", "runner_failed"), (2, "no_action", None)]
    assert tick(NOW + timedelta(minutes=10)) == []
    assert conn.execute("SELECT COUNT(*) FROM runtime_runs").fetchone()[0] == 1
    conn.close()


def test_a_scheduled_attempt_authors_and_records_at_the_requested_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(tmp_path / "effort.db")
    _, receipt_path = _scheduled_paper(conn, tmp_path, "effort-close")
    monkeypatch.setattr(scheduler, "_completed_digest_runs", lambda *args, **kwargs: ["digest"])
    efforts: list[object] = []

    def author(prompt: str, **kwargs: object) -> AuthoredOutput:
        efforts.append(kwargs["reasoning_effort"])
        return AuthoredOutput(public_summary="No action after review.")

    outcomes = scheduler.execute_due(
        conn,
        "effort-close",
        "model",
        NOW,
        output_dir=tmp_path / "effort-intakes",
        log_root=tmp_path / "effort-logs",
        digest_dir=tmp_path,
        paper_intake=receipt_path,
        runner=author,
        clock=lambda: NOW,
        reasoning_effort="medium",
    )

    assert [item["status"] for item in outcomes] == ["no_action"]
    assert efforts == ["medium"]
    assert conn.execute("SELECT reasoning_effort FROM runtime_attempts").fetchall() == [("medium",)]
    conn.close()


@pytest.mark.parametrize(
    "blocker",
    [
        "submitting_stage",
        "persisted_decision",
        "grace_expired",
        "log_write_failed",
        "second_failure",
    ],
)
def test_a_failed_scheduled_attempt_never_auto_retries_once_any_fence_is_unmet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocker: str
) -> None:
    conn = connect(tmp_path / f"{blocker}.db")
    _, receipt_path = _scheduled_paper(conn, tmp_path, f"{blocker}-close")
    monkeypatch.setattr(scheduler, "_completed_digest_runs", lambda *args, **kwargs: ["digest"])
    prompts: list[str] = []

    def failing(prompt: str, **kwargs: object) -> AuthoredOutput:
        prompts.append(prompt)
        raise RunnerFailure(
            "log_write_failed" if blocker == "log_write_failed" else "runner_failed"
        )

    def tick(moment: datetime) -> list[dict[str, object]]:
        return scheduler.execute_due(
            conn,
            f"{blocker}-close",
            "model",
            moment,
            output_dir=tmp_path / f"{blocker}-intakes",
            log_root=tmp_path / f"{blocker}-logs",
            digest_dir=tmp_path,
            paper_intake=receipt_path,
            runner=failing,
            clock=lambda: moment,
        )

    assert [item["status"] for item in tick(NOW)] == ["failed"]
    attempt_id = conn.execute("SELECT attempt_id FROM runtime_attempts").fetchone()[0]
    if blocker == "submitting_stage":
        conn.execute(
            "UPDATE runtime_attempts SET failed_stage='submitting' WHERE attempt_id=?",
            (attempt_id,),
        )
        conn.commit()
    if blocker == "persisted_decision":
        conn.execute(
            "INSERT INTO decision_records (decision_id, created_at, ticker, decision, "
            "record_json, runtime_attempt_id) VALUES ('d1', ?, 'AAPL', 'BUY', '{}', ?)",
            (NOW.isoformat(), attempt_id),
        )
        conn.commit()

    if blocker == "second_failure":
        assert [item["status"] for item in tick(NOW + timedelta(minutes=5))] == ["failed"]
    attempts = 2 if blocker == "second_failure" else 1

    later = NOW + timedelta(minutes=45 if blocker == "grace_expired" else 10)
    assert tick(later) == []
    assert len(prompts) == attempts
    assert conn.execute("SELECT COUNT(*) FROM runtime_attempts").fetchone()[0] == attempts
    conn.close()


def test_a_live_retry_reuses_its_prepared_run_after_the_legacy_record_failed(
    tmp_path: Path,
) -> None:
    from tests.reason.test_live_submit import _profile
    from tests.reason.test_runtime import live_run

    conn = connect(tmp_path / "live-retry.db")
    live_run(conn, tmp_path)
    save_schedule(
        conn,
        ScheduleRevision(
            schedule_id="live-close",
            revision=1,
            mode="live",
            account_id="0" * 16,
            execution_profile_id="codex",
            schedule_mode="scheduled",
            enabled=True,
            configured_at=NOW - timedelta(hours=2),
        ),
        _profile(),
    )
    observe(
        conn,
        SchedulerObservation(
            schedule_id="live-close",
            revision=1,
            observed_at=NOW,
            observer="worker",
            configured=True,
            enabled=True,
        ),
    )
    prompts: list[str] = []

    def flaky(prompt: str, **kwargs: object) -> AuthoredOutput:
        prompts.append(prompt)
        if len(prompts) == 1:
            raise RunnerFailure("runner_failed")
        return AuthoredOutput(public_summary="No action after review.")

    def tick(moment: datetime) -> list[dict[str, object]]:
        return scheduler.execute_due(
            conn,
            "live-close",
            "model",
            moment,
            output_dir=tmp_path / "live-intakes",
            log_root=tmp_path / "live-logs",
            digest_dir=tmp_path / "live-digests",
            profile=_profile(),
            runner=flaky,
            clock=lambda: moment,
        )

    assert [item["status"] for item in tick(NOW)] == ["failed"]
    assert conn.execute("SELECT result FROM reasoning_runs").fetchone()[0] == "FAILED"
    assert [item["status"] for item in tick(NOW + timedelta(minutes=5))] == ["no_action"]
    assert len(prompts) == 2
    assert conn.execute("SELECT COUNT(*) FROM runtime_runs").fetchone()[0] == 1
    conn.close()


def test_a_live_review_proceeds_on_a_dead_x_day_but_still_waits_on_a_digest_in_flight(
    tmp_path: Path,
) -> None:
    from tests.reason.test_live_submit import _profile
    from tests.reason.test_runtime import live_run

    conn = connect(tmp_path / "degraded-live.db")
    live_run(conn, tmp_path)
    schedule = ScheduleRevision(
        schedule_id="live-close",
        revision=1,
        mode="live",
        account_id="0" * 16,
        execution_profile_id="codex",
        schedule_mode="scheduled",
        enabled=True,
        configured_at=NOW - timedelta(hours=2),
    )
    save_schedule(conn, schedule, _profile())
    observe(
        conn,
        SchedulerObservation(
            schedule_id="live-close",
            revision=1,
            observed_at=NOW,
            observer="worker",
            configured=True,
            enabled=True,
        ),
    )
    conn.execute(
        "INSERT INTO x_runs (run_id, slot, started_at, status) VALUES "
        "('2026-06-10-midday', 'midday', ?, 'started')",
        ((NOW - timedelta(minutes=20)).isoformat(),),
    )
    conn.commit()

    def author(prompt: str, **kwargs: object) -> AuthoredOutput:
        return AuthoredOutput(public_summary="No action after review.")

    def tick(moment: datetime) -> list[dict[str, object]]:
        return scheduler.execute_due(
            conn,
            "live-close",
            "model",
            moment,
            output_dir=tmp_path / "live-intakes",
            log_root=tmp_path / "live-logs",
            digest_dir=tmp_path / "live-digests",
            profile=_profile(),
            runner=author,
            clock=lambda: moment,
        )

    assert tick(NOW) == [{"status": "waiting", "reason": "dependency_missing"}]
    assert conn.execute("SELECT COUNT(*) FROM runtime_runs").fetchone()[0] == 0

    conn.execute("UPDATE x_runs SET status='failed'")
    conn.commit()

    assert [item["status"] for item in tick(NOW + timedelta(minutes=1))] == ["no_action"]
    conn.close()


@pytest.mark.parametrize("change", ["other_worker_retried", "decision_persisted", "lock_delay"])
def test_an_automatic_retry_rechecks_its_admission_when_it_claims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    database = tmp_path / f"{change}.db"
    conn = connect(database)
    _, receipt_path = _scheduled_paper(conn, tmp_path, f"{change}-close")
    monkeypatch.setattr(scheduler, "_completed_digest_runs", lambda *args, **kwargs: ["digest"])

    def failing(prompt: str, **kwargs: object) -> AuthoredOutput:
        raise RunnerFailure("runner_failed")

    def tick(
        target: sqlite3.Connection,
        moment: datetime,
        clock: Callable[[], datetime] | None = None,
    ) -> list[dict[str, object]]:
        return scheduler.execute_due(
            target,
            f"{change}-close",
            "model",
            moment,
            output_dir=tmp_path / "intakes",
            log_root=tmp_path / "logs",
            digest_dir=tmp_path,
            paper_intake=receipt_path,
            runner=failing,
            clock=clock or (lambda: moment),
        )

    assert [item["status"] for item in tick(conn, NOW)] == ["failed"]
    first = conn.execute("SELECT attempt_id FROM runtime_attempts").fetchone()[0]
    select = scheduler._retryable_occurrences
    interleaved: list[str] = []

    def select_then_interleave(*args: object) -> list[str]:
        selected = select(*args)  # type: ignore[arg-type]
        if interleaved:
            return selected
        interleaved.append(change)
        with closing(connect(database)) as other:
            if change == "other_worker_retried":
                assert [item["status"] for item in tick(other, NOW + timedelta(minutes=6))] == [
                    "failed"
                ]
            if change == "decision_persisted":
                other.execute(
                    "INSERT INTO decision_records (decision_id, created_at, ticker, decision, "
                    "record_json, runtime_attempt_id) VALUES ('d1', ?, 'AAPL', 'BUY', '{}', ?)",
                    (NOW.isoformat(), first),
                )
                other.commit()
        return selected

    monkeypatch.setattr(scheduler, "_retryable_occurrences", select_then_interleave)
    deadline = NOW + timedelta(minutes=30)
    readings = iter([deadline - timedelta(seconds=1)])
    late = change == "lock_delay"

    def delayed() -> datetime:
        return next(readings, deadline + timedelta(seconds=1))

    moment = deadline - timedelta(seconds=1) if late else NOW + timedelta(minutes=6)
    outcome = tick(conn, moment, delayed if late else None)

    attempts = 2 if change == "other_worker_retried" else 1
    assert conn.execute("SELECT COUNT(*) FROM runtime_attempts").fetchone()[0] == attempts
    assert [item["status"] for item in outcome] == ["not_claimed"]
    conn.close()


def test_a_prepared_paper_occurrence_still_waits_on_its_digest_when_it_restarts(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "paper-restart.db")
    _, receipt_path = _scheduled_paper(conn, tmp_path, "restart-close")
    conn.execute(
        "INSERT INTO x_runs (run_id, slot, started_at, status) VALUES (?, 'close', ?, 'started')",
        (f"{NOW.date()}-close", (NOW - timedelta(minutes=5)).isoformat()),
    )
    conn.commit()
    prompts: list[str] = []

    def author(prompt: str, **kwargs: object) -> AuthoredOutput:
        prompts.append(prompt)
        return AuthoredOutput(public_summary="No action after review.")

    outcome = scheduler.execute_due(
        conn,
        "restart-close",
        "model",
        NOW,
        output_dir=tmp_path / "intakes",
        log_root=tmp_path / "logs",
        digest_dir=tmp_path,
        paper_intake=receipt_path,
        runner=author,
        clock=lambda: NOW,
    )

    assert outcome == [{"status": "waiting", "reason": "dependency_missing"}]
    assert prompts == []
    conn.close()


def test_a_dead_x_day_reaches_live_authoring_through_the_production_preparation_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from app.reason import run as reason_run
    from app.regime.rules import Component, RegimeScore
    from app.schemas.decision_record import RegimeState
    from app.schemas.live_execution import LivePortfolioSnapshot
    from app.storage.records import save_live_portfolio_snapshot
    from tests.reason.test_live_submit import _profile

    database = tmp_path / "dead-x.db"
    digests = tmp_path / "digests"
    digests.mkdir()
    watchlist = tmp_path / "watchlist.md"
    watchlist.write_text("- NVDA \N{EM DASH} approved\n", encoding="utf-8")
    with closing(connect(database)) as setup:
        setup.execute(
            "INSERT INTO x_runs (run_id, slot, started_at, status) VALUES "
            "('2026-06-10-morning', 'morning', '2026-06-10T13:45:00+00:00', 'failed')"
        )
        setup.execute(
            "INSERT INTO regime_snapshots VALUES "
            "('2026-06-10','GREEN','GREEN',5,'{}','2026-06-10T20:00:00+00:00')"
        )
        setup.commit()
    score = RegimeScore(RegimeState.GREEN, 4, {"test": Component(1.0, 4)})
    monkeypatch.setattr(reason_run, "refresh_ticker", lambda *args: 0)
    monkeypatch.setattr(reason_run, "settle", lambda conn, through_date: (0, 0))
    monkeypatch.setattr(reason_run, "refresh_earnings", lambda conn, ticker, today: 0)
    monkeypatch.setattr(reason_run, "sync_fomc", lambda conn, through: 0)
    monkeypatch.setattr(reason_run, "evaluate_triggers", lambda conn, tickers, on_date: {})
    monkeypatch.setattr(reason_run, "score_date", lambda conn, on_date: (RegimeState.GREEN, score))
    market = [
        "app.reason.run",
        "--db",
        str(database),
        "prepare",
        "--date",
        "2026-06-10",
        "--out",
        str(tmp_path / "market"),
        "--digest-dir",
        str(digests),
        "--watchlist",
        str(watchlist),
    ]

    monkeypatch.setattr(sys, "argv", market)
    with pytest.raises(FileNotFoundError, match="missing same-day digest"):
        reason_run.main()
    monkeypatch.setattr(sys, "argv", [*market, "--allow-missing-digest"])
    reason_run.main()

    conn = connect(database)
    save_live_portfolio_snapshot(
        conn,
        LivePortfolioSnapshot(
            portfolio_snapshot_id="starting",
            execution_profile_id="codex",
            broker_account_fingerprint="0" * 16,
            captured_at=NOW,
            account_equity=100,
            buying_power=100,
        ),
        _profile(),
    )
    reason_run.prepare_live_runs(
        conn,
        NOW.date(),
        "close",
        tmp_path / "live",
        [("codex", "model", "starting")],
        digest_dir=digests,
        started_at=NOW,
    )
    save_schedule(
        conn,
        ScheduleRevision(
            schedule_id="live-close",
            revision=1,
            mode="live",
            account_id="0" * 16,
            execution_profile_id="codex",
            schedule_mode="scheduled",
            enabled=True,
            configured_at=NOW - timedelta(hours=2),
        ),
        _profile(),
    )
    observe(
        conn,
        SchedulerObservation(
            schedule_id="live-close",
            revision=1,
            observed_at=NOW,
            observer="worker",
            configured=True,
            enabled=True,
        ),
    )
    prompts: list[str] = []

    def author(prompt: str, **kwargs: object) -> AuthoredOutput:
        prompts.append(prompt)
        return AuthoredOutput(public_summary="No action after review.")

    outcome = scheduler.execute_due(
        conn,
        "live-close",
        "model",
        NOW,
        output_dir=tmp_path / "intakes",
        log_root=tmp_path / "logs",
        digest_dir=digests,
        profile=_profile(),
        runner=author,
        clock=lambda: NOW,
    )

    assert [item["status"] for item in outcome] == ["no_action"]
    assert "X digest unavailable for 2026-06-10" in prompts[0]
    conn.close()


def test_an_oversized_but_trimmable_source_intake_reaches_authoring_within_the_prompt_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.reason.codex_runner import MAX_PROMPT_BYTES
    from app.reason.intake import build_intake

    conn = connect(tmp_path / "trimmable.db")
    digests = tmp_path / "digests"
    digests.mkdir()
    (digests / f"{NOW.date()}.md").write_text(
        "# digest\n\n## Actionable\n\n- keep this headline\n\n## Context\n\n"
        + "\n".join(f"- context {index:05d} " + "c" * 190 for index in range(3_000))
        + "\n\n## Synthesis\n\nkeep this synthesis\n",
        encoding="utf-8",
    )
    bundle = build_intake(conn, NOW.date(), tmp_path / "bundle", digests)
    assert bundle.stat().st_size > MAX_PROMPT_BYTES
    save_schedule(
        conn,
        ScheduleRevision(
            schedule_id="trimmable-close",
            revision=1,
            mode="paper",
            account_id="paper",
            schedule_mode="scheduled",
            enabled=True,
            configured_at=NOW - timedelta(hours=2),
        ),
    )
    observe(
        conn,
        SchedulerObservation(
            schedule_id="trimmable-close",
            revision=1,
            observed_at=NOW,
            observer="worker",
            configured=True,
            enabled=True,
        ),
    )
    receipt = PreparationResult(
        session_date=NOW.date(),
        prepared_at=NOW,
        digest_path="digest.md",
        completed_digest_runs=["digest"],
        refreshed_price_bars={},
        refreshed_calendar_events={},
        fills_created=0,
        intents_awaiting_price=0,
        trigger_counts={},
        regime="GREEN",
        raw_regime="GREEN",
        regime_score=5,
        bundle_path=str(bundle),
    )
    receipt_path = tmp_path / "receipt.json"
    receipt_path.write_text(receipt.model_dump_json(), encoding="utf-8")
    monkeypatch.setattr(scheduler, "_completed_digest_runs", lambda *args, **kwargs: ["digest"])
    prompts: list[str] = []

    def author(prompt: str, **kwargs: object) -> AuthoredOutput:
        prompts.append(prompt)
        return AuthoredOutput(public_summary="No action after review.")

    outcome = scheduler.execute_due(
        conn,
        "trimmable-close",
        "model",
        NOW,
        output_dir=tmp_path / "intakes",
        log_root=tmp_path / "logs",
        digest_dir=digests,
        paper_intake=receipt_path,
        runner=author,
        clock=lambda: NOW,
    )

    assert [item["status"] for item in outcome] == ["no_action"]
    assert len(prompts[0].encode()) <= MAX_PROMPT_BYTES
    assert "from digest Context to stay within prompt budget]" in prompts[0]
    assert "keep this headline" in prompts[0] and "keep this synthesis" in prompts[0]
    conn.close()


@pytest.mark.parametrize("scenario", ["restart", "retry"])
@pytest.mark.parametrize("x_status", ["started", "exported"])
def test_a_prepared_live_review_waits_on_a_newer_digest_in_flight_before_authoring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str, x_status: str
) -> None:
    from tests.reason.test_live_submit import _profile
    from tests.reason.test_runtime import live_run

    conn = connect(tmp_path / "live-race.db")
    live_run(conn, tmp_path)
    save_schedule(
        conn,
        ScheduleRevision(
            schedule_id="live-close",
            revision=1,
            mode="live",
            account_id="0" * 16,
            execution_profile_id="codex",
            schedule_mode="scheduled",
            enabled=True,
            configured_at=NOW - timedelta(hours=2),
        ),
        _profile(),
    )
    observe(
        conn,
        SchedulerObservation(
            schedule_id="live-close",
            revision=1,
            observed_at=NOW,
            observer="worker",
            configured=True,
            enabled=True,
        ),
    )
    prompts: list[str] = []

    def author(prompt: str, **kwargs: object) -> AuthoredOutput:
        prompts.append(prompt)
        if scenario == "retry" and len(prompts) == 1:
            raise RunnerFailure("runner_failed")
        return AuthoredOutput(public_summary="No action after review.")

    def tick(moment: datetime) -> list[dict[str, object]]:
        return scheduler.execute_due(
            conn,
            "live-close",
            "model",
            moment,
            output_dir=tmp_path / "live-intakes",
            log_root=tmp_path / "live-logs",
            digest_dir=tmp_path / "live-digests",
            profile=_profile(),
            runner=author,
            clock=lambda: moment,
        )

    if scenario == "restart":
        with monkeypatch.context() as interrupted:

            def crash(*args: object, **kwargs: object) -> object:
                raise ValueError("overlap")

            interrupted.setattr(scheduler, "execute_attempt", crash)
            assert [item["status"] for item in tick(NOW)] == ["not_claimed"]
    else:
        assert [item["status"] for item in tick(NOW)] == ["failed"]
    assert conn.execute("SELECT COUNT(*) FROM runtime_runs").fetchone()[0] == 1
    authored = len(prompts)
    conn.execute(
        "INSERT INTO x_runs (run_id, slot, started_at, activity_at, status) "
        "VALUES ('2026-06-10-close', 'close', ?, ?, ?)",
        (
            (NOW - timedelta(minutes=5)).isoformat(),
            (NOW - timedelta(minutes=5)).isoformat(),
            x_status,
        ),
    )
    conn.commit()

    assert tick(NOW + timedelta(minutes=2)) == [
        {"status": "waiting", "reason": "dependency_missing"}
    ]
    assert len(prompts) == authored

    conn.execute("UPDATE x_runs SET status='failed'")
    conn.commit()
    assert [item["status"] for item in tick(NOW + timedelta(minutes=3))] == ["no_action"]
    conn.close()


def test_a_review_that_hits_the_codex_usage_limit_is_recorded_so_and_never_auto_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(tmp_path / "limit.db")
    _, receipt_path = _scheduled_paper(conn, tmp_path, "limit-close")
    monkeypatch.setattr(scheduler, "_completed_digest_runs", lambda *args, **kwargs: ["digest"])
    prompts: list[str] = []

    def exhausted(prompt: str, **kwargs: object) -> AuthoredOutput:
        prompts.append(prompt)
        raise RunnerFailure("runner_usage_limit")

    def tick(moment: datetime) -> list[dict[str, object]]:
        return scheduler.execute_due(
            conn,
            "limit-close",
            "model",
            moment,
            output_dir=tmp_path / "limit-intakes",
            log_root=tmp_path / "limit-logs",
            digest_dir=tmp_path,
            paper_intake=receipt_path,
            runner=exhausted,
            clock=lambda: moment,
        )

    assert [item["status"] for item in tick(NOW)] == ["failed"]
    assert tick(NOW + timedelta(minutes=5)) == []
    assert len(prompts) == 1
    assert conn.execute(
        "SELECT attempt_number, status, reason FROM runtime_attempts"
    ).fetchall() == [(1, "failed", "usage_limit")]
    conn.close()
