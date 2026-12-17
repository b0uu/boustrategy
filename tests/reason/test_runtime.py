import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.reason.codex_runner import RunnerFailure
from app.reason.run import submit_decision
from app.reason.worker import execute_attempt
from app.schemas.decision_record import InvestmentDecisionRecord
from app.schemas.runtime import AuthoredOutput, RuntimeRun, ScheduleRevision, SchedulerObservation
from app.storage.database import connect
from app.storage.runtime import (
    LeaseLost,
    claim,
    expire,
    finish,
    get_attempt,
    heartbeat,
    immediate,
    save_run,
)
from app.storage.schedules import observe, planned_preview, preview, record_due, save_schedule
from tests.fixtures.decision_records import (
    submittable_decision_record_data,
    valid_decision_record_data,
    watchlist_decision_record_data,
)

NOW = datetime(2026, 6, 10, 21, 45, tzinfo=UTC)


def paper_run(conn: sqlite3.Connection, folder: Path, **changes: object) -> RuntimeRun:
    path = folder / "intake.md"
    path.write_text("Deliberate intake", encoding="utf-8")
    run = RuntimeRun.model_validate(
        {
            "run_id": "research",
            "mode": "paper",
            "account_id": "paper",
            "session_date": NOW.date(),
            "slot": "close",
            "prepared_at": NOW,
            "intake_path": str(path),
            "intake_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            **changes,
        }
    )
    save_run(conn, run)
    return run


def test_duplicate_claim_fencing_expiry_and_late_completion_across_connections(
    tmp_path: Path,
) -> None:
    path = tmp_path / "source.db"
    conn, other = connect(path), connect(path)
    run = paper_run(conn, tmp_path)
    first = claim(conn, run.run_id, "first-model", NOW, lease_seconds=10)
    with pytest.raises(ValueError, match="overlap"):
        claim(other, run.run_id, "second-model", NOW)
    with immediate(other):
        assert expire(other, NOW + timedelta(seconds=11)) == 1
    second = claim(other, run.run_id, "second-model", NOW + timedelta(seconds=11), retry=True)
    assert second.fence > first.fence
    with pytest.raises(LeaseLost):
        heartbeat(conn, first.attempt_id, first.fence, NOW + timedelta(seconds=12))
    with pytest.raises(LeaseLost):
        finish(conn, first.attempt_id, first.fence, NOW + timedelta(seconds=12), status="no_action")
    assert get_attempt(conn, first.attempt_id).status == "expired"
    finish(other, second.attempt_id, second.fence, NOW + timedelta(seconds=13), status="no_action")
    conn.close()
    other.close()


def test_a_failure_mid_submission_rolls_back_the_whole_review_and_a_retry_starts_clean(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "source.db")
    run = paper_run(conn, tmp_path)

    def first_runner(prompt: str, **kwargs: object) -> AuthoredOutput:
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        first = InvestmentDecisionRecord.model_validate(
            {**submittable_decision_record_data(), "decision_id": namespace + "one"}
        )
        second = first.model_copy(
            update={
                "ticker": "AMD",
                "decision_id": "elsewhere_two",
                "public_summary": "Outside its namespace",
            }
        )
        return AuthoredOutput(decisions=[first, second], public_summary="Two candidates reviewed.")

    failed = execute_attempt(
        conn,
        run.run_id,
        "first-model",
        log_root=tmp_path / "logs",
        runner=first_runner,
        clock=lambda: NOW,
    )
    assert failed.status == "blocked"
    assert conn.execute("SELECT COUNT(*) FROM decision_records").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM review_ledgers").fetchone()[0] == 0
    with pytest.raises(ValueError, match="retry"):
        execute_attempt(
            conn, run.run_id, "second-model", log_root=tmp_path / "logs", clock=lambda: NOW
        )

    def second_runner(prompt: str, **kwargs: object) -> AuthoredOutput:
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        record = InvestmentDecisionRecord.model_validate(
            {**submittable_decision_record_data(), "decision_id": namespace + "two"}
        )
        return AuthoredOutput(decisions=[record], public_summary="One new candidate reviewed.")

    completed = execute_attempt(
        conn,
        run.run_id,
        "second-model",
        log_root=tmp_path / "logs",
        runner=second_runner,
        clock=lambda: NOW + timedelta(seconds=1),
        retry=True,
    )
    assert completed.status == "completed" and completed.attempt_number == 2
    assert get_attempt(conn, failed.attempt_id).status == "blocked"
    assert conn.execute(
        "SELECT d.created_at, a.model FROM decision_records d JOIN runtime_attempts a ON "
        "a.attempt_id=d.runtime_attempt_id"
    ).fetchall() == [((NOW + timedelta(seconds=1)).isoformat(), "second-model")]
    conn.close()


def test_worker_records_cleanup_failure_and_finishes_attempt(tmp_path: Path) -> None:
    conn = connect(tmp_path / "source.db")
    run = paper_run(conn, tmp_path)

    def runner(prompt: str, **kwargs: object) -> AuthoredOutput:
        raise RunnerFailure("subprocess_pipe_cleanup_failed")

    failed = execute_attempt(
        conn,
        run.run_id,
        "model",
        log_root=tmp_path / "logs",
        runner=runner,
        clock=lambda: NOW,
    )

    assert failed.status == "failed"
    assert failed.reason == "subprocess_pipe_cleanup_failed"
    assert conn.execute("SELECT attempt_id FROM runtime_leases").fetchone() == (None,)
    conn.close()


def test_preview_keeps_the_next_review_between_scheduler_windows(tmp_path: Path) -> None:
    # The scheduler task only observes inside a review window. Between windows its observation
    # ages out, which used to hide the next review behind "observation is out of date".
    conn = connect(tmp_path / "source.db")
    schedule = ScheduleRevision(
        schedule_id="paper-close",
        revision=1,
        mode="paper",
        account_id="paper",
        configured_at=NOW - timedelta(hours=3),
        schedule_mode="scheduled",
        enabled=True,
    )
    save_schedule(conn, schedule)
    observe(
        conn,
        SchedulerObservation(
            schedule_id=schedule.schedule_id,
            revision=1,
            observed_at=NOW - timedelta(hours=2),
            observer="worker",
            configured=True,
            enabled=True,
        ),
    )

    between_windows = preview(conn, schedule, NOW - timedelta(minutes=30))
    due_without_observer = preview(conn, schedule, NOW + timedelta(minutes=1))

    assert datetime.fromisoformat(between_windows["next_due_at"]) == NOW
    assert between_windows["reason"] is None
    assert datetime.fromisoformat(due_without_observer["next_due_at"]) == NOW
    assert due_without_observer["reason"] == "observer_stale"
    conn.close()


def test_inactive_preview_observation_pause_and_revised_waiting_occurrence(tmp_path: Path) -> None:
    conn = connect(tmp_path / "source.db")
    schedule = ScheduleRevision(
        schedule_id="paper-close",
        revision=1,
        mode="paper",
        account_id="paper",
        configured_at=NOW - timedelta(hours=2),
    )
    save_schedule(conn, schedule)
    assert planned_preview(schedule, NOW)["items"]
    assert preview(conn, schedule, NOW)["next_due_at"] is None
    enabled = schedule.model_copy(
        update={"revision": 2, "schedule_mode": "scheduled", "enabled": True}
    )
    save_schedule(conn, enabled)
    observe(
        conn,
        SchedulerObservation(
            schedule_id=enabled.schedule_id,
            revision=2,
            observed_at=NOW,
            observer="windows_task",
            configured=True,
            enabled=False,
            next_run_at=NOW + timedelta(days=1),
        ),
    )
    assert preview(conn, enabled, NOW)["reason"] == "observer_disabled"
    observe(
        conn,
        SchedulerObservation(
            schedule_id=enabled.schedule_id,
            revision=2,
            observed_at=NOW,
            observer="worker",
            configured=True,
            enabled=True,
        ),
    )
    occurrence = record_due(conn, enabled.schedule_id, NOW)[0]
    run = paper_run(conn, tmp_path, origin="scheduled", occurrence_id=occurrence)
    first = claim(conn, run.run_id, "model", NOW)
    paused = enabled.model_copy(update={"revision": 3, "paused": True, "configured_at": NOW})
    save_schedule(conn, paused)
    heartbeat(conn, first.attempt_id, first.fence, NOW + timedelta(seconds=1))
    finish(conn, first.attempt_id, first.fence, NOW + timedelta(seconds=2), status="no_action")
    assert preview(conn, paused, NOW)["reason"] == "paused"
    with pytest.raises(sqlite3.IntegrityError):
        paper_run(conn, tmp_path, run_id="duplicate", origin="scheduled", occurrence_id=occurrence)
    conn.close()


def test_waiting_revision_can_move_due_and_remove_early_close_eligibility(tmp_path: Path) -> None:
    from datetime import date, time

    conn = connect(tmp_path / "source.db")
    now = datetime(2026, 11, 27, 19, 45, tzinfo=UTC)
    schedule = ScheduleRevision(
        schedule_id="paper-close",
        revision=1,
        mode="paper",
        account_id="paper",
        configured_at=now - timedelta(hours=2),
        enabled=True,
        schedule_mode="scheduled",
    )
    save_schedule(conn, schedule)
    observe(
        conn,
        SchedulerObservation(
            schedule_id=schedule.schedule_id,
            revision=1,
            observed_at=now,
            observer="worker",
            configured=True,
            enabled=True,
        ),
    )
    occurrence = record_due(conn, schedule.schedule_id, now)[0]
    moved = schedule.model_copy(
        update={
            "revision": 2,
            "configured_at": now,
            "early_close_due_local": time(15, 0),
        }
    )
    save_schedule(conn, moved)
    row = conn.execute("SELECT revision, due_at, status FROM schedule_occurrences").fetchone()
    assert row == (2, "2026-11-27T15:00:00-05:00", "waiting")
    disabled = moved.model_copy(
        update={
            "revision": 3,
            "configured_at": now,
            "early_close_due_local": None,
        }
    )
    save_schedule(conn, disabled)
    row = conn.execute(
        "SELECT revision, due_at, status, reason FROM schedule_occurrences"
    ).fetchone()
    assert row == (3, "2026-11-27T15:00:00-05:00", "skipped", "schedule_ineligible")
    observe(
        conn,
        SchedulerObservation(
            schedule_id=schedule.schedule_id,
            revision=3,
            observed_at=now,
            observer="worker",
            configured=True,
            enabled=True,
        ),
    )
    run = paper_run(
        conn,
        tmp_path,
        session_date=date(2026, 11, 27),
        prepared_at=now,
        origin="scheduled",
        occurrence_id=occurrence,
    )
    with pytest.raises(ValueError, match="occurrence_not_eligible"):
        claim(conn, run.run_id, "model", now)
    assert record_due(conn, schedule.schedule_id, now) == []
    conn.close()


@pytest.mark.parametrize(
    "changes",
    [
        {"reasoning_run_id": "live-run"},
        {"occurrence_id": "reserved"},
        {"origin": "scheduled"},
        {"origin": "event"},
        {"origin": "manual", "trigger_ids": ["trigger"]},
    ],
)
def test_runtime_scope_rejects_invented_identity(
    tmp_path: Path, changes: dict[str, object]
) -> None:
    conn = connect(tmp_path / "source.db")
    with pytest.raises(ValueError):
        paper_run(conn, tmp_path, **changes)
    assert conn.execute("SELECT COUNT(*) FROM runtime_runs").fetchone()[0] == 0
    conn.close()


def test_assembled_intake_supplies_current_episode_and_orders_review_instants(
    tmp_path: Path,
) -> None:
    import json

    from app.performance.report import holding_episodes
    from app.performance.storage import ingest
    from app.reason.runtime_prepare import assemble_intake
    from app.schemas.public_authoring import ThesisReview
    from app.schemas.reporting import CoverageObservation
    from app.storage.public_records import save_thesis_review
    from tests.performance.test_reporting import position, valuation

    conn = connect(tmp_path / "source.db")
    conn.execute("INSERT INTO paper_positions VALUES ('NVDA',1,100,'2026-06-10','ai')")
    start = valuation(
        "opening",
        10,
        "100",
        mode="paper",
        account_id="paper",
        cash="0",
        positions=[position("1", "100")],
    )
    end = valuation(
        "latest",
        10,
        "100",
        mode="paper",
        account_id="paper",
        cash="0",
        positions=[position("1", "100")],
        occurred_at=NOW - timedelta(minutes=45),
        recorded_at=NOW - timedelta(minutes=45),
    )
    covered = CoverageObservation(
        observation_id="coverage",
        external_event_id="coverage",
        mode="paper",
        account_id="paper",
        occurred_at=end.occurred_at,
        recorded_at=end.recorded_at,
        start_at=start.occurred_at,
        end_at=end.occurred_at,
        external_flows_complete=True,
        activity_complete=True,
    )
    for fact in (start, end, covered):
        ingest(conn, fact)
    conn.commit()
    episode = holding_episodes([start, end], [start, end, covered], [covered])["items"][0][
        "episode_id"
    ]
    for identity, instant, summary in (
        ("older", "2026-06-10T22:10:00+02:00", "OLDER_REVIEW"),
        ("latest", "2026-06-10T20:30:00+00:00", "LATEST_REVIEW"),
        ("future", "2026-06-10T23:00:00+00:00", "FUTURE_REVIEW"),
    ):
        at = datetime.fromisoformat(instant)
        save_thesis_review(
            conn,
            ThesisReview(
                review_id=identity,
                mode="paper",
                account_id="paper",
                episode_id=episode,
                ticker="NVDA",
                reviewed_at=at,
                recorded_at=at,
                author="operator",
                state="under_review",
                summary=summary,
            ),
        )
    conn.execute(
        "INSERT INTO decision_records VALUES ('prior', '2026-06-09T20:00:00+00:00', 'NVDA', "
        "'BUY', ?, '')",
        (json.dumps({"refined_thesis": "PRIOR_THESIS", "public_narrative": "PRIOR_STORY"}),),
    )
    conn.execute(
        "INSERT INTO order_intents (order_intent_id, decision_id, created_at, ticker, side, "
        "intent_json, execution_mode, execution_profile_id) VALUES ('intent', 'prior', "
        "'2026-06-09T20:00:00+00:00', 'NVDA', 'BUY', '{}', 'PAPER', '')"
    )
    conn.commit()
    path = tmp_path / "input.md"
    path.write_text("Supplied research", encoding="utf-8")
    run = RuntimeRun(
        run_id="assembled",
        mode="paper",
        account_id="paper",
        session_date=NOW.date(),
        slot="close",
        prepared_at=NOW,
        intake_path=str(path),
        intake_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
    )
    prepared = assemble_intake(conn, run, tmp_path / "out")
    text = Path(prepared.intake_path).read_text(encoding="utf-8")
    assert episode in text and "LATEST_REVIEW" in text
    assert "OLDER_REVIEW" not in text and "FUTURE_REVIEW" not in text
    prior = text.split("# Prior authored context for current holdings\n\n")[1].split("\n\n", 1)[0]
    assert "PRIOR_THESIS" in prior and "PRIOR_STORY" not in text, prior
    sections = text.split("# Current observed holding episodes\n\n")[1].split("\n\n", 1)[0]
    assert json.loads(sections)["items"][0]["episode_id"] == episode
    conn.close()


def live_run(conn: sqlite3.Connection, folder: Path) -> RuntimeRun:
    from app.schemas.live_execution import LivePortfolioSnapshot
    from app.schemas.reasoning_run import ReasoningRun
    from app.storage.records import save_live_portfolio_snapshot, save_reasoning_run
    from tests.reason.test_live_submit import _profile

    path = folder / "live-intake.md"
    path.write_text("Deliberate live intake", encoding="utf-8")
    checksum = hashlib.sha256(path.read_bytes()).hexdigest()
    snapshot = LivePortfolioSnapshot(
        portfolio_snapshot_id="starting",
        execution_profile_id="codex",
        broker_account_fingerprint="0" * 16,
        captured_at=NOW,
        account_equity=100,
        buying_power=100,
    )
    save_live_portfolio_snapshot(conn, snapshot, _profile())
    legacy = ReasoningRun(
        reasoning_run_id="legacy-live",
        session_date=NOW.date(),
        slot="close",
        execution_profile_id="codex",
        model_label="original-model",
        shared_bundle_path=str(path),
        shared_bundle_sha256=checksum,
        portfolio_snapshot_id="starting",
        started_at=NOW,
    )
    save_reasoning_run(conn, legacy)
    conn.execute(
        "INSERT INTO regime_snapshots VALUES "
        "('2026-06-10','GREEN','GREEN',5,'{}','2026-06-10T20:00:00+00:00')"
    )
    conn.commit()
    return RuntimeRun(
        run_id="live-runtime",
        mode="live",
        account_id="0" * 16,
        execution_profile_id="codex",
        session_date=NOW.date(),
        slot="close",
        prepared_at=NOW,
        intake_path=str(path),
        intake_sha256=checksum,
        reasoning_run_id=legacy.reasoning_run_id,
    )


@pytest.mark.parametrize("failure", ["stale", "partial"])
def test_live_attempt_rechecks_snapshot_after_authoring_and_preserves_failed_retry(
    tmp_path: Path,
    failure: str,
) -> None:
    from typing import Any

    from app.schemas.live_execution import LivePortfolioSnapshot
    from app.storage.records import get_reasoning_run, save_live_portfolio_snapshot
    from tests.reason.test_live_submit import _profile

    conn = connect(tmp_path / "source.db")
    run = live_run(conn, tmp_path)
    save_run(conn, run)
    current = NOW

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        nonlocal current
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        record = InvestmentDecisionRecord.model_validate(
            {**watchlist_decision_record_data(), "decision_id": namespace + "one"}
        )
        if failure == "stale":
            for _ in range(12):
                current += timedelta(seconds=30)
                kwargs["pulse"]()
            return AuthoredOutput(decisions=[record], public_summary="Candidate reviewed.")
        conflict = record.model_copy(
            update={"decision_id": "elsewhere_one", "public_summary": "Outside its namespace"}
        )
        return AuthoredOutput(decisions=[record, conflict], public_summary="Two outputs.")

    first = execute_attempt(
        conn,
        run.run_id,
        "first-model",
        profile=_profile(),
        runner=author,
        clock=lambda: current,
        log_root=tmp_path / "logs",
    )
    assert first.status == "blocked"
    assert first.reason == ("snapshot_stale" if failure == "stale" else "submission_blocked")
    assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone()[0] == 0
    failed_legacy = get_reasoning_run(conn, run.reasoning_run_id or "")
    assert failed_legacy and failed_legacy.result == "FAILED"
    current += timedelta(seconds=1)
    fresh = LivePortfolioSnapshot(
        portfolio_snapshot_id="fresh",
        execution_profile_id="codex",
        broker_account_fingerprint="0" * 16,
        captured_at=current,
        account_equity=100,
        buying_power=100,
    )
    save_live_portfolio_snapshot(conn, fresh, _profile())

    def retry_author(prompt: str, **kwargs: object) -> AuthoredOutput:
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        record = InvestmentDecisionRecord.model_validate(
            {**watchlist_decision_record_data(), "decision_id": namespace + "retry"}
        )
        return AuthoredOutput(decisions=[record], public_summary="Fresh snapshot review.")

    retried = execute_attempt(
        conn,
        run.run_id,
        "retry-model",
        profile=_profile(),
        runner=retry_author,
        retry=True,
        clock=lambda: current,
        log_root=tmp_path / "logs",
    )
    assert retried.status == "completed" and retried.attempt_number == 2
    assert get_reasoning_run(conn, run.reasoning_run_id or "") == failed_legacy
    assert get_attempt(conn, first.attempt_id).status == "blocked"
    assert conn.execute("SELECT COUNT(*) FROM decision_records").fetchone()[0] == 1
    assert conn.execute(
        "SELECT a.model,l.submission_snapshot_id FROM decision_records d "
        "JOIN runtime_attempts a ON a.attempt_id=d.runtime_attempt_id "
        "JOIN reasoning_run_decisions l USING(decision_id) WHERE a.attempt_id=?",
        (retried.attempt_id,),
    ).fetchone() == ("retry-model", "fresh")
    conn.close()


def test_live_assembly_rejects_a_changed_prepared_bundle(tmp_path: Path) -> None:
    from app.reason.runtime_prepare import assemble_intake
    from tests.reason.test_live_submit import _profile

    conn = connect(tmp_path / "source.db")
    run = live_run(conn, tmp_path)
    Path(run.intake_path).write_text("Changed after preparation", encoding="utf-8")
    changed = run.model_copy(
        update={"intake_sha256": hashlib.sha256(Path(run.intake_path).read_bytes()).hexdigest()}
    )
    with pytest.raises(ValueError, match="bundle identity changed"):
        assemble_intake(conn, changed, tmp_path / "out", _profile())
    assert conn.execute("SELECT COUNT(*) FROM runtime_runs").fetchone()[0] == 0
    conn.close()


def test_live_attempt_refreshes_snapshot_through_collector(tmp_path: Path) -> None:
    from typing import Any

    from app.schemas.live_execution import LivePortfolioSnapshot
    from app.storage.records import save_live_portfolio_snapshot
    from tests.reason.test_live_submit import _profile

    conn = connect(tmp_path / "source.db")
    run = live_run(conn, tmp_path)
    save_run(conn, run)
    current = NOW + timedelta(minutes=10)
    collected: list[str] = []

    def collector() -> LivePortfolioSnapshot:
        snapshot = LivePortfolioSnapshot(
            portfolio_snapshot_id=f"collected-{len(collected) + 1}",
            execution_profile_id="codex",
            broker_account_fingerprint="0" * 16,
            captured_at=current,
            account_equity=100,
            buying_power=100,
        )
        save_live_portfolio_snapshot(conn, snapshot, _profile())
        collected.append(snapshot.portfolio_snapshot_id)
        return snapshot

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        nonlocal current
        for _ in range(12):
            current += timedelta(seconds=30)
            kwargs["pulse"]()
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        record = InvestmentDecisionRecord.model_validate(
            {**watchlist_decision_record_data(), "decision_id": namespace + "one"}
        )
        return AuthoredOutput(decisions=[record], public_summary="Collected review.")

    attempt = execute_attempt(
        conn,
        run.run_id,
        "model",
        profile=_profile(),
        runner=author,
        clock=lambda: current,
        log_root=tmp_path / "logs",
        snapshot_collector=collector,
    )

    assert attempt.status == "completed"
    assert collected == ["collected-1", "collected-2"]
    assert conn.execute(
        "SELECT submission_snapshot_id FROM reasoning_run_decisions"
    ).fetchone() == ("collected-2",)
    conn.close()


def test_live_attempt_blocks_when_collector_fails(tmp_path: Path) -> None:
    from app.broker.session import BrokerSessionFailure
    from tests.reason.test_live_submit import _profile

    conn = connect(tmp_path / "source.db")
    run = live_run(conn, tmp_path)
    save_run(conn, run)
    current = NOW + timedelta(minutes=10)
    authored: list[str] = []

    def collector() -> None:
        raise BrokerSessionFailure("session_timeout")

    def author(prompt: str, **kwargs: object) -> AuthoredOutput:
        authored.append(prompt)
        return AuthoredOutput(public_summary="unreachable")

    attempt = execute_attempt(
        conn,
        run.run_id,
        "model",
        profile=_profile(),
        runner=author,
        clock=lambda: current,
        log_root=tmp_path / "logs",
        snapshot_collector=collector,
    )

    assert (attempt.status, attempt.reason) == ("blocked", "snapshot_stale")
    assert authored == []
    conn.close()


def test_a_refresh_that_spends_two_collector_sessions_keeps_the_lease(tmp_path: Path) -> None:
    from app.schemas.live_execution import LivePortfolioSnapshot
    from app.storage.records import save_live_portfolio_snapshot
    from tests.reason.test_live_submit import _profile

    conn = connect(tmp_path / "source.db")
    run = live_run(conn, tmp_path)
    save_run(conn, run)
    current = NOW + timedelta(minutes=10)

    # The collector stalls through one session and retries, as the morning reads of October 5
    # and 6 would have: nine minutes for one read, far past the ordinary two-minute lease.
    def collector() -> LivePortfolioSnapshot:
        nonlocal current
        current += timedelta(minutes=9)
        snapshot = LivePortfolioSnapshot(
            portfolio_snapshot_id="collected",
            execution_profile_id="codex",
            broker_account_fingerprint="0" * 16,
            captured_at=current,
            account_equity=100,
            buying_power=100,
        )
        save_live_portfolio_snapshot(conn, snapshot, _profile())
        return snapshot

    attempt = execute_attempt(
        conn,
        run.run_id,
        "model",
        profile=_profile(),
        runner=lambda prompt, **kwargs: AuthoredOutput(
            public_summary="Reviewed after a slow read."
        ),
        clock=lambda: current,
        log_root=tmp_path / "logs",
        snapshot_collector=collector,
    )

    assert attempt.status == "no_action"
    conn.close()


def test_an_uncommitted_submission_joins_the_callers_transaction_and_leaves_it_open() -> None:
    conn = connect(":memory:")
    conn.execute("BEGIN IMMEDIATE")

    submit_decision(conn, valid_decision_record_data(), NOW.date(), commit=False)
    still_open = conn.in_transaction
    conn.rollback()

    assert still_open
    assert conn.execute("SELECT COUNT(*) FROM decision_records").fetchone()[0] == 0
    conn.close()


def test_an_uncommitted_submission_needs_an_open_transaction() -> None:
    conn = connect(":memory:")

    with pytest.raises(ValueError, match="caller's transaction"):
        submit_decision(conn, valid_decision_record_data(), NOW.date(), commit=False)

    assert conn.execute("SELECT COUNT(*) FROM decision_records").fetchone()[0] == 0
    conn.close()


def test_an_uncommitted_submission_cannot_consume_triggers() -> None:
    conn = connect(":memory:")
    conn.execute("BEGIN IMMEDIATE")

    with pytest.raises(ValueError, match="caller's transaction"):
        submit_decision(conn, valid_decision_record_data(), NOW.date(), ["trigger_1"], commit=False)
    conn.rollback()

    assert conn.execute("SELECT COUNT(*) FROM decision_records").fetchone()[0] == 0
    conn.close()


def test_a_failed_attempt_keeps_the_stage_it_failed_in_and_a_log_write_failure_is_its_own_cause(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "stage.db")
    transient_run = paper_run(conn, tmp_path, run_id="transient")

    def transient(prompt: str, **kwargs: object) -> AuthoredOutput:
        raise RunnerFailure("runner_failed")

    transient_attempt = execute_attempt(
        conn,
        transient_run.run_id,
        "model",
        log_root=tmp_path / "logs",
        runner=transient,
        clock=lambda: NOW,
    )

    assert (transient_attempt.status, transient_attempt.reason) == ("failed", "runner_failed")
    assert transient_attempt.stage == "finished"
    assert transient_attempt.failed_stage == "authoring"

    disk_run = paper_run(conn, tmp_path, run_id="disk")

    def log_write_failure(prompt: str, **kwargs: object) -> AuthoredOutput:
        raise RunnerFailure("log_write_failed")

    disk_attempt = execute_attempt(
        conn,
        disk_run.run_id,
        "model",
        log_root=tmp_path / "logs",
        runner=log_write_failure,
        clock=lambda: NOW,
    )

    assert (disk_attempt.status, disk_attempt.reason) == ("failed", "log_write_failed")
    assert disk_attempt.failed_stage == "authoring"

    def no_action(prompt: str, **kwargs: object) -> AuthoredOutput:
        return AuthoredOutput(public_summary="No action after review.")

    quiet_run = paper_run(conn, tmp_path, run_id="quiet")
    quiet_attempt = execute_attempt(
        conn,
        quiet_run.run_id,
        "model",
        log_root=tmp_path / "logs",
        runner=no_action,
        clock=lambda: NOW,
    )

    assert quiet_attempt.status == "no_action"
    assert quiet_attempt.failed_stage is None
    conn.close()


def _sectioned_intake(context_lines: int = 200) -> str:
    prior = [
        {"ticker": ticker, "created_at": f"2026-06-0{day}T15:00:00+00:00", "thesis": "t" * 1000}
        for ticker, day in (("AMD", 3), ("MU", 1), ("NVDA", 2))
    ]
    return "\n".join(
        [
            "# Reasoning intake bundle",
            "",
            "## Pending triggers",
            "",
            "- `price_move:NVDA:2026-06-01`: price_move / NVDA / {}",
            *(
                f"- `digest_headline:p{index}:2026-06-0{index}`: digest_headline / p{index} / "
                + "h" * 300
                for index in range(1, 4)
            ),
            "",
            "## Recent daily digests",
            "",
            "### `data/digests/2026-06-10.md`",
            "",
            "#### Actionable",
            "- keep the actionable headline",
            "",
            "#### Notable",
            *(f"- notable {index} " + "n" * 200 for index in range(20)),
            "",
            "#### Context",
            *(f"- context {index} " + "c" * 200 for index in range(context_lines)),
            "",
            "#### Synthesis",
            "keep the synthesis",
            "",
            "# Prior authored context for current holdings",
            "",
            json.dumps(prior, sort_keys=True),
            "",
            "These are prior decision records.",
        ]
    )


def test_an_oversized_prompt_gives_up_low_priority_intake_in_order_and_says_so() -> None:
    from app.reason.codex_runner import MAX_PROMPT_BYTES
    from app.reason.runtime_prepare import fit_prompt

    intake = _sectioned_intake()
    tail = "\nfacts"

    def head(over: int) -> str:
        return "H" * (MAX_PROMPT_BYTES - len(intake.encode()) - len(tail) + over)

    trimmable = sum(
        len(line.encode()) + 1
        for line in intake.split("\n")
        if line.startswith(("- context", "- notable", "- `digest_headline"))
    )

    untouched = fit_prompt(head(0), intake, tail)
    light = fit_prompt(head(5_000), intake, tail)
    heavy = fit_prompt(head(trimmable + 1_500), intake, tail)

    assert untouched == head(0) + intake + tail
    assert "from digest Context" in fit_prompt(head(5_000), intake.replace("\n", "\r\n"), tail)
    assert len(light.encode()) <= MAX_PROMPT_BYTES
    assert "from digest Context to stay within prompt budget]" in light
    assert "- context 0 " not in light and "- context 199 " in light
    assert "- notable 19 " in light and "from digest Notable" not in light
    assert len(heavy.encode()) <= MAX_PROMPT_BYTES
    for section in (
        "digest Context",
        "digest Notable",
        "older digest_headline pending triggers",
        "older prior context",
    ):
        assert f"from {section} to stay within prompt budget]" in heavy
    for kept in ("keep the actionable headline", "keep the synthesis", "price_move / NVDA"):
        assert kept in heavy
    assert "digest_headline / p" not in heavy
    prior = heavy.split("# Prior authored context for current holdings\n\n")[1]
    assert [item["ticker"] for item in json.loads(prior.split("\n")[0])] == ["AMD"]
    with pytest.raises(RunnerFailure, match="intake_too_large"):
        fit_prompt(head(200_000), intake, tail)


@pytest.mark.parametrize("overflow", ["first_pass", "second_pass"])
def test_an_oversized_intake_is_trimmed_on_both_authoring_passes_instead_of_blocking(
    tmp_path: Path, overflow: str
) -> None:
    from app.reason.codex_runner import MAX_PROMPT_BYTES

    conn = connect(tmp_path / "budget.db")
    prompts: list[str] = []

    def author(prompt: str, **kwargs: object) -> AuthoredOutput:
        if len(prompt.encode()) > MAX_PROMPT_BYTES:
            raise RunnerFailure("intake_too_large")
        prompts.append(prompt)
        return AuthoredOutput(public_summary="No action.")

    probe = paper_run(conn, tmp_path, run_id="probe-a")
    execute_attempt(
        conn, probe.run_id, "m", log_root=tmp_path / "logs", runner=author, clock=lambda: NOW
    )
    head = len(prompts.pop().encode()) - len(b"Deliberate intake")
    target = MAX_PROMPT_BYTES - head + (1_000 if overflow == "first_pass" else -100)
    base = _sectioned_intake(context_lines=0)
    filler = [
        f"- context {index:05d} " + "c" * 194
        for index in range((target - len(base.encode())) // 211)
    ]
    text = base.replace("#### Context", "\n".join(["#### Context", *filler]))
    text += "x" * (target - len(text.encode()))
    path = tmp_path / "oversized.md"
    path.write_text(text, encoding="utf-8", newline="")
    assert path.stat().st_size == target
    run = paper_run(
        conn,
        tmp_path,
        run_id="probe-b",
        intake_path=str(path),
        intake_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
    )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "m",
        log_root=tmp_path / "logs",
        runner=author,
        clock=lambda: NOW,
        hunt_minimum=3,
    )

    assert attempt.reason != "intake_too_large"
    assert len(prompts) == 2
    assert all(len(prompt.encode()) <= MAX_PROMPT_BYTES for prompt in prompts)
    assert "REJECTED BY THE TRUSTED WORKER" in prompts[1]
    assert "from digest Context to stay within prompt budget]" in prompts[1]
    assert ("from digest Context" in prompts[0]) == (overflow == "first_pass")
    conn.close()


def test_a_crlf_intake_that_fits_once_its_line_ends_are_normalized_loses_nothing() -> None:
    from app.reason.codex_runner import MAX_PROMPT_BYTES
    from app.reason.runtime_prepare import fit_prompt

    intake = _sectioned_intake()
    crlf = intake.replace("\n", "\r\n")
    spare = crlf.count("\r\n") // 2
    head = "H" * (MAX_PROMPT_BYTES - len(crlf.encode()) + spare)

    fitted = fit_prompt(head, crlf, "")

    assert len(fitted.encode()) <= MAX_PROMPT_BYTES
    assert "Truncated" not in fitted
    assert "- context 0 " in fitted


def test_an_attempt_records_the_effort_it_requested_and_only_a_model_the_cli_reported(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "source.db")
    reported_run = paper_run(conn, tmp_path, run_id="reported")
    silent_run = paper_run(conn, tmp_path, run_id="silent")
    efforts: list[object] = []

    def reporting(prompt: str, **kwargs: object) -> AuthoredOutput:
        efforts.append(kwargs["reasoning_effort"])
        log_dir = kwargs["log_dir"]
        assert isinstance(log_dir, Path)
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "events.jsonl").write_text(
            '{"type":"turn.started","model":"reported-model"}\n', encoding="utf-8"
        )
        return AuthoredOutput(public_summary="No action after review.")

    def silent(prompt: str, **kwargs: object) -> AuthoredOutput:
        efforts.append(kwargs["reasoning_effort"])
        raise RunnerFailure("runner_failed")

    reported = execute_attempt(
        conn,
        reported_run.run_id,
        "requested-model",
        log_root=tmp_path / "logs",
        runner=reporting,
        clock=lambda: NOW,
        reasoning_effort="high",
    )
    unreported = execute_attempt(
        conn,
        silent_run.run_id,
        "requested-model",
        log_root=tmp_path / "logs",
        runner=silent,
        clock=lambda: NOW,
    )

    assert efforts == ["high", "xhigh"]
    assert (reported.status, reported.reasoning_effort, reported.observed_model) == (
        "no_action",
        "high",
        "reported-model",
    )
    assert (unreported.status, unreported.reasoning_effort, unreported.observed_model) == (
        "failed",
        "xhigh",
        None,
    )
    assert conn.execute(
        "SELECT run_id, model, reasoning_effort, observed_model FROM runtime_attempts "
        "ORDER BY run_id"
    ).fetchall() == [
        ("reported", "requested-model", "high", "reported-model"),
        ("silent", "requested-model", "xhigh", None),
    ]
    conn.close()


def test_a_lone_surrogate_model_report_neither_strands_the_attempt_nor_replaces_the_earlier_model(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "source.db")
    answered_run = paper_run(conn, tmp_path, run_id="answered")
    failed_run = paper_run(conn, tmp_path, run_id="failed")

    events = (
        '{"type":"turn.started","model":"reported-model"}\n{"type":"response","model":"\\ud800"}\n'
    )

    def answering(prompt: str, **kwargs: object) -> AuthoredOutput:
        log_dir = kwargs["log_dir"]
        assert isinstance(log_dir, Path)
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "events.jsonl").write_text(events, encoding="utf-8")
        return AuthoredOutput(public_summary="No action after review.")

    def failing(prompt: str, **kwargs: object) -> AuthoredOutput:
        log_dir = kwargs["log_dir"]
        assert isinstance(log_dir, Path)
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "events.jsonl").write_text(events, encoding="utf-8")
        raise RunnerFailure("runner_failed")

    answered = execute_attempt(
        conn,
        answered_run.run_id,
        "requested-model",
        log_root=tmp_path / "logs",
        runner=answering,
        clock=lambda: NOW,
    )
    failed = execute_attempt(
        conn,
        failed_run.run_id,
        "requested-model",
        log_root=tmp_path / "logs",
        runner=failing,
        clock=lambda: NOW,
    )

    assert (answered.status, answered.observed_model) == ("no_action", "reported-model")
    assert (failed.status, failed.observed_model) == ("failed", "reported-model")
    assert set(conn.execute("SELECT attempt_id FROM runtime_leases").fetchall()) == {(None,)}
    conn.close()


def test_an_unsupported_effort_is_refused_before_any_attempt_is_claimed(tmp_path: Path) -> None:
    conn = connect(tmp_path / "source.db")
    run = paper_run(conn, tmp_path)

    with pytest.raises(ValueError, match="reasoning effort"):
        execute_attempt(
            conn,
            run.run_id,
            "model",
            log_root=tmp_path / "logs",
            runner=lambda prompt, **kwargs: AuthoredOutput(public_summary="Unreached."),
            clock=lambda: NOW,
            reasoning_effort="maximal",
        )

    assert conn.execute("SELECT COUNT(*) FROM runtime_attempts").fetchone()[0] == 0
    conn.close()


@pytest.mark.parametrize("command", ["start", "retry"])
def test_the_runtime_cli_forwards_the_requested_effort_to_the_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    from app.reason import runtime

    database = tmp_path / "source.db"
    conn = connect(database)
    paper_run(conn, tmp_path)
    conn.close()
    forwarded: list[object] = []

    def capture(conn: sqlite3.Connection, run_id: str, model: str, **kwargs: object) -> object:
        forwarded.append(kwargs["reasoning_effort"])
        return AuthoredOutput(public_summary="Stand-in printed by the CLI.")

    monkeypatch.setattr(runtime, "execute_attempt", capture)
    base = ["runtime", "--db", str(database), command, "--run", "research", "--model", "m"]
    monkeypatch.setattr("sys.argv", base)
    runtime.main()
    monkeypatch.setattr("sys.argv", [*base, "--reasoning-effort", "medium"])
    runtime.main()

    assert forwarded == ["xhigh", "medium"]


def test_manual_prepare_uses_the_shared_source_intake_ceiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.reason import runtime
    from app.reason.intake import MAX_SOURCE_INTAKE_BYTES

    database = tmp_path / "source.db"
    connect(database).close()
    prepared: list[RuntimeRun] = []

    def record(
        conn: sqlite3.Connection, run: RuntimeRun, output_dir: Path, profile: object
    ) -> RuntimeRun:
        prepared.append(run)
        return run

    monkeypatch.setattr(runtime, "assemble_intake", record)
    within = tmp_path / "within.md"
    within.write_text("x" * 600_000, encoding="utf-8")
    over = tmp_path / "over.md"
    over.write_text("x" * (MAX_SOURCE_INTAKE_BYTES + 1), encoding="utf-8")
    base = ["runtime", "--db", str(database), "prepare", "--out", str(tmp_path / "out")]

    monkeypatch.setattr("sys.argv", [*base, "--intake", str(within)])
    runtime.main()
    monkeypatch.setattr("sys.argv", [*base, "--intake", str(over)])
    with pytest.raises(ValueError, match="intake_too_large"):
        runtime.main()

    assert len(prepared) == 1


def test_the_scheduled_cli_forwards_the_requested_effort_to_the_scheduler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.reason import runtime, scheduler

    database = tmp_path / "source.db"
    conn = connect(database)
    save_schedule(
        conn,
        ScheduleRevision(
            schedule_id="close",
            revision=1,
            mode="paper",
            account_id="paper",
            schedule_mode="scheduled",
            enabled=True,
            configured_at=NOW - timedelta(hours=2),
        ),
    )
    conn.close()
    forwarded: list[object] = []

    def capture(*args: object, **kwargs: object) -> list[object]:
        forwarded.append(kwargs["reasoning_effort"])
        return []

    monkeypatch.setattr(scheduler, "execute_due", capture)
    base = ["runtime", "--db", str(database), "scheduled", "--schedule", "close", "--model", "m"]
    monkeypatch.setattr("sys.argv", base)
    runtime.main()
    monkeypatch.setattr("sys.argv", [*base, "--reasoning-effort", "persistent"])
    runtime.main()

    assert forwarded == ["xhigh", "persistent"]


@pytest.mark.parametrize(
    "log",
    [
        b'{"type":"item.completed","item":{"text":"\xe2\x82',
        b'{"type":["turn.started"],"model":"m"}\n',
    ],
)
def test_a_failed_attempt_with_a_malformed_event_log_still_finishes_as_it_failed(
    tmp_path: Path, log: bytes
) -> None:
    conn = connect(tmp_path / "source.db")
    run = paper_run(conn, tmp_path)

    def broken(prompt: str, **kwargs: object) -> AuthoredOutput:
        log_dir = kwargs["log_dir"]
        assert isinstance(log_dir, Path)
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "events.jsonl").write_bytes(log)
        raise RunnerFailure("runner_failed")

    failed = execute_attempt(
        conn, run.run_id, "model", log_root=tmp_path / "logs", runner=broken, clock=lambda: NOW
    )

    assert (failed.status, failed.reason, failed.failed_stage, failed.observed_model) == (
        "failed",
        "runner_failed",
        "authoring",
        None,
    )
    assert conn.execute("SELECT attempt_id FROM runtime_leases").fetchall() == [(None,)]
    conn.close()


def test_a_runner_written_before_reasoning_effort_still_authors_and_records_no_effort(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "source.db")
    run = paper_run(conn, tmp_path)

    def legacy(
        prompt: str,
        *,
        model: str,
        log_dir: Path,
        timeout_seconds: float,
        pulse: object,
        cancelled: object,
    ) -> AuthoredOutput:
        return AuthoredOutput(public_summary="No action after review.")

    attempt = execute_attempt(
        conn, run.run_id, "model", log_root=tmp_path / "logs", runner=legacy, clock=lambda: NOW
    )

    assert (attempt.status, attempt.reasoning_effort) == ("no_action", None)
    assert conn.execute("SELECT attempt_id FROM runtime_leases").fetchall() == [(None,)]
    conn.close()


def test_a_runner_with_a_positional_only_reasoning_effort_authors_and_records_no_effort(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "source.db")
    run = paper_run(conn, tmp_path)

    def positional(
        prompt: str,
        reasoning_effort: str = "unused",
        /,
        *,
        model: str,
        log_dir: Path,
        timeout_seconds: float,
        pulse: object,
        cancelled: object,
    ) -> AuthoredOutput:
        return AuthoredOutput(public_summary="No action after review.")

    attempt = execute_attempt(
        conn, run.run_id, "model", log_root=tmp_path / "logs", runner=positional, clock=lambda: NOW
    )

    assert (attempt.status, attempt.reasoning_effort) == ("no_action", None)
    assert conn.execute("SELECT attempt_id FROM runtime_leases").fetchall() == [(None,)]
    conn.close()


def test_a_policy_outcome_that_differs_from_its_rehearsal_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.policy import decision_policy
    from app.state import pipeline

    conn = connect(tmp_path / "source.db")
    run = paper_run(conn, tmp_path)
    evaluated: list[str] = []

    def drifting(record: Any, *args: Any, **kwargs: Any) -> decision_policy.PolicyResult:
        outcome = decision_policy.evaluate_decision_policy(record, *args, **kwargs)
        evaluated.append(record.decision_id)
        # Approved when rehearsed, rejected when submitted for real.
        if evaluated.count(record.decision_id) == 2:
            return outcome.model_copy(update={"approved": False, "reasons": ["injected"]})
        return outcome

    monkeypatch.setattr(pipeline, "evaluate_decision_policy", drifting)

    def author(prompt: str, **kwargs: object) -> AuthoredOutput:
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        watch = InvestmentDecisionRecord.model_validate(
            {**watchlist_decision_record_data(), "decision_id": namespace + "watch"}
        )
        return AuthoredOutput(decisions=[watch], public_summary="Watching NVDA.")

    attempt = execute_attempt(
        conn, run.run_id, "model", log_root=tmp_path / "logs", runner=author, clock=lambda: NOW
    )

    assert (attempt.status, attempt.reason) == ("blocked", "submission_blocked")
    assert conn.execute("SELECT COUNT(*) FROM decision_records").fetchone() == (0,)
    conn.close()


def test_a_paper_swap_sells_its_holding_beside_its_purchase(tmp_path: Path) -> None:
    from datetime import date

    from app.paper.broker import settle
    from app.prices.cache import upsert_daily_prices
    from app.schemas.runtime import AuthoredChallenger
    from tests.paper.test_paper import _bar, _intent

    # Round 1 #58: a paper MU position, sold to fund an AMD buy the review swaps it for.
    conn = connect(tmp_path / "source.db")
    run = paper_run(conn, tmp_path)
    _intent(conn, "mu", "BUY", 0.10, date(2026, 6, 8), ticker="MU")
    upsert_daily_prices(conn, [_bar("MU", date(2026, 6, 8), 50), _bar("MU", date(2026, 6, 9), 50)])
    settle(conn)

    def author(prompt: str, **kwargs: Any) -> AuthoredOutput:
        namespace = prompt.split("Decision namespace: ")[1].splitlines()[0]
        return AuthoredOutput(
            decisions=[
                InvestmentDecisionRecord.model_validate(
                    {
                        **submittable_decision_record_data(),
                        "decision_id": namespace + "amd",
                        "ticker": "AMD",
                        "final_target_weight": 0.10,
                        "proposed_target_weight": 0.10,
                    }
                ),
                InvestmentDecisionRecord.model_validate(
                    {
                        **submittable_decision_record_data(),
                        "decision_id": namespace + "mu",
                        "ticker": "MU",
                        "decision": "SELL",
                        "final_target_weight": 0.0,
                        "proposed_target_weight": 0.0,
                    }
                ),
            ],
            challenger_reviews=[
                AuthoredChallenger(
                    candidate="AMD",
                    incumbent="MU",
                    incumbent_episode_id="paper",
                    why_weakest="The weakest holding.",
                    verdict="swap",
                    reasoning="More upside at today's price.",
                )
            ],
            public_summary="Swapped MU for AMD.",
        )

    attempt = execute_attempt(
        conn,
        run.run_id,
        "model",
        log_root=tmp_path / "logs",
        runner=author,
        clock=lambda: NOW,
    )

    assert attempt.status == "completed"
    assert sorted(
        row[0]
        for row in conn.execute(
            "SELECT ticker FROM order_intents WHERE decision_id LIKE ?", (run.run_id + "%",)
        )
    ) == ["AMD", "MU"]
    conn.close()
