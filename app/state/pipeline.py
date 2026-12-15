import sqlite3
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.orders.create_order_intent import create_order_intent
from app.policy.decision_policy import PolicyResult, PortfolioContext, evaluate_decision_policy
from app.schemas.decision_record import Decision, InvestmentDecisionRecord, RegimeState
from app.schemas.order_intent import ExecutionMode
from app.schemas.policy_reporting import PolicyEvaluationRecord, PolicyInputIdentity
from app.storage.policy_records import save_policy_evaluation
from app.storage.records import (
    get_decision_record,
    get_order_intent,
    save_decision_record,
    save_order_intent,
)

_ACTIONABLE_DECISIONS = {Decision.BUY, Decision.ADD, Decision.TRIM, Decision.SELL}


class DecisionStatus(StrEnum):
    DECISION_RECORD_CREATED = "decision_record_created"
    SCHEMA_VALIDATED = "schema_validated"
    SCHEMA_FAILED = "schema_failed"
    POLICY_APPROVED = "policy_approved"
    POLICY_REJECTED = "policy_rejected"
    ORDER_INTENT_CREATED = "order_intent_created"


_LEGAL_TRANSITIONS: dict[DecisionStatus | None, set[DecisionStatus]] = {
    None: {DecisionStatus.DECISION_RECORD_CREATED, DecisionStatus.SCHEMA_FAILED},
    DecisionStatus.DECISION_RECORD_CREATED: {DecisionStatus.SCHEMA_VALIDATED},
    DecisionStatus.SCHEMA_VALIDATED: {
        DecisionStatus.POLICY_APPROVED,
        DecisionStatus.POLICY_REJECTED,
    },
    DecisionStatus.POLICY_APPROVED: {DecisionStatus.ORDER_INTENT_CREATED},
    DecisionStatus.POLICY_REJECTED: set(),
    DecisionStatus.SCHEMA_FAILED: set(),
    DecisionStatus.ORDER_INTENT_CREATED: set(),
}


class ProcessOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision_id: str | None
    final_status: DecisionStatus
    policy_reasons: list[str] = Field(default_factory=list)
    order_intent_id: str | None = None


def latest_status(conn: sqlite3.Connection, subject_id: str) -> DecisionStatus | None:
    row = conn.execute(
        """
        SELECT status FROM status_events
        WHERE subject_type = 'decision' AND subject_id = ?
        ORDER BY event_id DESC LIMIT 1
        """,
        (subject_id,),
    ).fetchone()
    return DecisionStatus(row[0]) if row is not None else None


def append_status(
    conn: sqlite3.Connection,
    subject_id: str,
    status: DecisionStatus,
    detail: str = "",
    *,
    commit: bool = True,
    occurred_at: datetime | None = None,
) -> bool:
    rows = conn.execute(
        """
        SELECT status FROM status_events
        WHERE subject_type = 'decision' AND subject_id = ?
        ORDER BY event_id
        """,
        (subject_id,),
    ).fetchall()
    history = [DecisionStatus(row[0]) for row in rows]
    latest = history[-1] if history else None

    # Idempotent resume: a status already present in this subject's history
    # (whether the latest one or an earlier stage being replayed) is a no-op.
    if status in history:
        return False

    if status not in _LEGAL_TRANSITIONS[latest]:
        raise ValueError(f"illegal status transition from {latest} to {status} for {subject_id}")

    conn.execute(
        """
        INSERT INTO status_events (subject_type, subject_id, status, occurred_at, detail)
        VALUES ('decision', ?, ?, ?, ?)
        """,
        (subject_id, status.value, (occurred_at or datetime.now(UTC)).isoformat(), detail),
    )
    if commit:
        conn.commit()
    return True


def _process_decision(
    conn: sqlite3.Connection,
    record_data: dict[str, Any],
    portfolio: PortfolioContext | None = None,
    true_regime_state: RegimeState | None = None,
    *,
    received_at: datetime | None = None,
    input_identity: PolicyInputIdentity | None = None,
    execution_mode: ExecutionMode = ExecutionMode.PAPER,
    execution_profile_id: str = "",
    recorded_rejection: PolicyEvaluationRecord | None = None,
) -> ProcessOutcome:
    processing_time = received_at or datetime.now(UTC)
    try:
        record = InvestmentDecisionRecord.model_validate(record_data)
    except ValidationError as error:
        raw_decision_id = record_data.get("decision_id")
        decision_id = (
            raw_decision_id if isinstance(raw_decision_id, str) and raw_decision_id else None
        )
        if decision_id is not None:
            append_status(
                conn,
                decision_id,
                DecisionStatus.SCHEMA_FAILED,
                detail=str(error)[:500],
                commit=False,
                occurred_at=processing_time,
            )
        return ProcessOutcome(decision_id=decision_id, final_status=DecisionStatus.SCHEMA_FAILED)

    existing_record = get_decision_record(conn, record.decision_id)
    current_status = latest_status(conn, record.decision_id)
    if existing_record is not None:
        prior = conn.execute(
            "SELECT evaluation_json FROM policy_evaluations WHERE decision_id=?",
            (record.decision_id,),
        ).fetchone()
        if prior:
            evaluation = PolicyEvaluationRecord.model_validate_json(prior[0])
            if (
                evaluation.execution_mode != execution_mode
                or evaluation.execution_profile_id != execution_profile_id
            ):
                raise ValueError("decision replay execution scope mismatch")
        if existing_record != record:
            raise ValueError(
                f"decision record {record.decision_id} already exists with different content"
            )
        if current_status == DecisionStatus.ORDER_INTENT_CREATED:
            intent = get_order_intent(conn, f"oi_{record.decision_id}")
            if intent is None:
                raise ValueError(
                    f"decision {record.decision_id} reached order_intent_created without an intent"
                )
            if (
                intent.execution_mode != execution_mode
                or intent.execution_profile_id != execution_profile_id
            ):
                raise ValueError("decision replay execution scope mismatch")
            return ProcessOutcome(
                decision_id=record.decision_id,
                final_status=current_status,
                order_intent_id=intent.order_intent_id,
            )
        if current_status == DecisionStatus.POLICY_REJECTED:
            row = conn.execute(
                """
                SELECT detail FROM status_events
                WHERE subject_type = 'decision' AND subject_id = ? AND status = ?
                ORDER BY event_id DESC LIMIT 1
                """,
                (record.decision_id, DecisionStatus.POLICY_REJECTED.value),
            ).fetchone()
            reasons = [reason.strip() for reason in row[0].split(",") if reason.strip()]
            return ProcessOutcome(
                decision_id=record.decision_id,
                final_status=current_status,
                policy_reasons=reasons,
            )
        if current_status == DecisionStatus.POLICY_APPROVED:
            if record.decision not in _ACTIONABLE_DECISIONS:
                return ProcessOutcome(
                    decision_id=record.decision_id,
                    final_status=current_status,
                )
            intent = get_order_intent(conn, f"oi_{record.decision_id}")
            if intent is None:
                intent = create_order_intent(
                    record,
                    PolicyResult(approved=True),
                    created_at=processing_time,
                    execution_mode=execution_mode,
                    execution_profile_id=execution_profile_id,
                )
                save_order_intent(conn, intent, commit=False)
            append_status(
                conn,
                record.decision_id,
                DecisionStatus.ORDER_INTENT_CREATED,
                commit=False,
                occurred_at=processing_time,
            )
            return ProcessOutcome(
                decision_id=record.decision_id,
                final_status=DecisionStatus.ORDER_INTENT_CREATED,
                order_intent_id=intent.order_intent_id,
            )

    if record.created_at > processing_time:
        append_status(
            conn,
            record.decision_id,
            DecisionStatus.SCHEMA_FAILED,
            detail="created_at_cannot_be_in_future",
            commit=False,
            occurred_at=processing_time,
        )
        return ProcessOutcome(
            decision_id=record.decision_id,
            final_status=DecisionStatus.SCHEMA_FAILED,
        )

    save_decision_record(conn, record, commit=False)
    append_status(
        conn,
        record.decision_id,
        DecisionStatus.DECISION_RECORD_CREATED,
        commit=False,
        occurred_at=processing_time,
    )
    append_status(
        conn,
        record.decision_id,
        DecisionStatus.SCHEMA_VALIDATED,
        commit=False,
        occurred_at=processing_time,
    )

    if recorded_rejection is not None:
        # A rejection the caller already evaluated is recorded as it was, not evaluated again:
        # the portfolio it saw may since have changed, and that is the record of its rejection.
        if recorded_rejection.decision_id != record.decision_id or recorded_rejection.approved:
            raise ValueError("a recorded rejection must be this decision's rejection")
        conn.execute(
            "INSERT INTO policy_evaluations VALUES (?, ?, ?, ?)",
            (
                record.decision_id,
                recorded_rejection.evaluated_at.isoformat(),
                recorded_rejection.policy_version,
                recorded_rejection.model_dump_json(),
            ),
        )
        append_status(
            conn,
            record.decision_id,
            DecisionStatus.POLICY_REJECTED,
            detail=", ".join(recorded_rejection.reasons),
            commit=False,
            occurred_at=processing_time,
        )
        return ProcessOutcome(
            decision_id=record.decision_id,
            final_status=DecisionStatus.POLICY_REJECTED,
            policy_reasons=recorded_rejection.reasons,
        )
    policy_result = evaluate_decision_policy(record, portfolio, true_regime_state)
    save_policy_evaluation(
        conn,
        record,
        policy_result,
        portfolio,
        true_regime_state,
        processing_time,
        input_identity,
        execution_mode,
        execution_profile_id,
    )
    if not policy_result.approved:
        append_status(
            conn,
            record.decision_id,
            DecisionStatus.POLICY_REJECTED,
            detail=", ".join(policy_result.reasons),
            commit=False,
            occurred_at=processing_time,
        )
        return ProcessOutcome(
            decision_id=record.decision_id,
            final_status=DecisionStatus.POLICY_REJECTED,
            policy_reasons=policy_result.reasons,
        )

    append_status(
        conn,
        record.decision_id,
        DecisionStatus.POLICY_APPROVED,
        commit=False,
        occurred_at=processing_time,
    )

    if record.decision not in _ACTIONABLE_DECISIONS:
        return ProcessOutcome(
            decision_id=record.decision_id,
            final_status=DecisionStatus.POLICY_APPROVED,
        )

    order_intent_id = f"oi_{record.decision_id}"
    intent = get_order_intent(conn, order_intent_id)
    if intent is None:
        intent = create_order_intent(
            record,
            policy_result,
            created_at=processing_time,
            execution_mode=execution_mode,
            execution_profile_id=execution_profile_id,
        )
        save_order_intent(conn, intent, commit=False)

    append_status(
        conn,
        record.decision_id,
        DecisionStatus.ORDER_INTENT_CREATED,
        commit=False,
        occurred_at=processing_time,
    )

    return ProcessOutcome(
        decision_id=record.decision_id,
        final_status=DecisionStatus.ORDER_INTENT_CREATED,
        order_intent_id=intent.order_intent_id,
    )


def process_decision(
    conn: sqlite3.Connection,
    record_data: dict[str, Any],
    portfolio: PortfolioContext | None = None,
    true_regime_state: RegimeState | None = None,
    *,
    received_at: datetime | None = None,
    input_identity: PolicyInputIdentity | None = None,
    execution_mode: ExecutionMode = ExecutionMode.PAPER,
    execution_profile_id: str = "",
    commit: bool = True,
    recorded_rejection: PolicyEvaluationRecord | None = None,
) -> ProcessOutcome:
    started_transaction = not conn.in_transaction
    if started_transaction:
        conn.execute("BEGIN IMMEDIATE")
    conn.execute("SAVEPOINT decision_processing")
    try:
        result = _process_decision(
            conn,
            record_data,
            portfolio,
            true_regime_state,
            received_at=received_at,
            input_identity=input_identity,
            execution_mode=execution_mode,
            execution_profile_id=execution_profile_id,
            recorded_rejection=recorded_rejection,
        )
    except BaseException:
        conn.execute("ROLLBACK TO decision_processing")
        conn.execute("RELEASE decision_processing")
        if started_transaction:
            conn.rollback()
        raise
    conn.execute("RELEASE decision_processing")
    # A caller that opened the transaction owns it, and commits or rolls back with the rest
    # of its own work.
    if started_transaction and commit:
        conn.commit()
    return result
