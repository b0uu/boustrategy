import sqlite3
import zlib
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runtime_runs (
    run_id TEXT PRIMARY KEY, public_id TEXT NOT NULL UNIQUE, scope_key TEXT NOT NULL,
    mode TEXT NOT NULL, account_id TEXT NOT NULL, execution_profile_id TEXT NOT NULL,
    session_date TEXT NOT NULL, slot TEXT NOT NULL, prepared_at TEXT NOT NULL,
    reasoning_run_id TEXT, occurrence_id TEXT UNIQUE, run_json TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS runtime_legacy_identity ON runtime_runs(reasoning_run_id)
    WHERE reasoning_run_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS runtime_attempts (
    attempt_id TEXT PRIMARY KEY, public_id TEXT NOT NULL UNIQUE,
    run_id TEXT NOT NULL REFERENCES runtime_runs(run_id),
    attempt_number INTEGER NOT NULL, fence INTEGER NOT NULL, status TEXT NOT NULL,
    stage TEXT NOT NULL, model TEXT NOT NULL, observed_model TEXT, started_at TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL, finished_at TEXT, reason TEXT, public_summary TEXT,
    failed_stage TEXT, reasoning_effort TEXT,
    UNIQUE(run_id, attempt_number)
);
CREATE TABLE IF NOT EXISTS runtime_leases (
    scope_key TEXT PRIMARY KEY, fence INTEGER NOT NULL, attempt_id TEXT, expires_at TEXT
);
CREATE TABLE IF NOT EXISTS schedule_revisions (
    schedule_id TEXT NOT NULL, revision INTEGER NOT NULL, scope_key TEXT NOT NULL,
    record_json TEXT NOT NULL, PRIMARY KEY(schedule_id, revision)
);
CREATE TABLE IF NOT EXISTS scheduler_observations (
    schedule_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, observed_at TEXT NOT NULL,
    record_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS schedule_occurrences (
    occurrence_id TEXT PRIMARY KEY, public_id TEXT NOT NULL UNIQUE, schedule_id TEXT NOT NULL,
    revision INTEGER NOT NULL, session_date TEXT NOT NULL, due_at TEXT NOT NULL,
    status TEXT NOT NULL, reason TEXT, observed_at TEXT NOT NULL,
    UNIQUE(schedule_id, session_date)
);

CREATE TABLE IF NOT EXISTS public_source_records (
    revision_id TEXT PRIMARY KEY, source_ref TEXT NOT NULL, public_id TEXT NOT NULL,
    supersedes TEXT UNIQUE REFERENCES public_source_records(revision_id),
    record_json TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS source_root ON public_source_records(source_ref)
    WHERE supersedes IS NULL;
CREATE TABLE IF NOT EXISTS thesis_reviews (
    review_id TEXT PRIMARY KEY, mode TEXT NOT NULL, account_id TEXT NOT NULL,
    episode_id TEXT NOT NULL, reviewed_at TEXT NOT NULL, record_json TEXT NOT NULL,
    UNIQUE(mode, account_id, episode_id, reviewed_at)
);

CREATE TABLE IF NOT EXISTS policy_evaluations (
    decision_id TEXT PRIMARY KEY REFERENCES decision_records(decision_id),
    evaluated_at TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    evaluation_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reporting_observations (
    observation_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    account_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    external_event_id TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    supersedes TEXT UNIQUE REFERENCES reporting_observations(observation_id),
    voided INTEGER NOT NULL,
    observation_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS reporting_account_time ON reporting_observations
    (mode, account_id, occurred_at, observation_id);
CREATE UNIQUE INDEX IF NOT EXISTS reporting_external_event ON reporting_observations
    (mode, account_id, kind, external_event_id) WHERE supersedes IS NULL;

CREATE TABLE IF NOT EXISTS decision_records (
    decision_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    ticker TEXT NOT NULL,
    decision TEXT NOT NULL,
    record_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS order_intents (
    order_intent_id TEXT PRIMARY KEY,
    decision_id TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    execution_mode TEXT NOT NULL DEFAULT 'PAPER',
    execution_profile_id TEXT NOT NULL DEFAULT '',
    intent_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS live_execution_packets (
    execution_packet_id TEXT PRIMARY KEY,
    order_intent_id TEXT NOT NULL,
    execution_profile_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    notional REAL NOT NULL,
    limit_price REAL NOT NULL,
    packet_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS broker_execution_records (
    broker_execution_record_id TEXT PRIMARY KEY,
    order_intent_id TEXT NOT NULL UNIQUE,
    execution_packet_id TEXT NOT NULL,
    execution_profile_id TEXT NOT NULL,
    account_alias TEXT NOT NULL,
    submitted_at TEXT NOT NULL,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    status TEXT NOT NULL,
    broker_order_id TEXT NOT NULL UNIQUE,
    record_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS broker_execution_events (
    broker_event_id TEXT PRIMARY KEY,
    broker_execution_record_id TEXT NOT NULL,
    order_intent_id TEXT NOT NULL,
    execution_packet_id TEXT NOT NULL,
    execution_profile_id TEXT NOT NULL,
    status TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    event_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS live_portfolio_snapshots (
    portfolio_snapshot_id TEXT PRIMARY KEY,
    execution_profile_id TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    account_equity REAL NOT NULL,
    snapshot_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reasoning_runs (
    reasoning_run_id TEXT PRIMARY KEY,
    session_date TEXT NOT NULL,
    slot TEXT NOT NULL,
    execution_profile_id TEXT NOT NULL,
    model_label TEXT NOT NULL,
    shared_bundle_sha256 TEXT NOT NULL,
    portfolio_snapshot_id TEXT NOT NULL,
    result TEXT NOT NULL,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    run_json TEXT NOT NULL,
    UNIQUE(session_date, slot, execution_profile_id)
);
CREATE TABLE IF NOT EXISTS reasoning_run_decisions (
    reasoning_run_id TEXT NOT NULL,
    decision_id TEXT NOT NULL UNIQUE,
    submission_snapshot_id TEXT NOT NULL,
    PRIMARY KEY (reasoning_run_id, decision_id)
);
CREATE TABLE IF NOT EXISTS daily_prices (
    ticker TEXT NOT NULL,
    bar_date TEXT NOT NULL,
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    adj_close REAL,
    volume INTEGER NOT NULL,
    source TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (ticker, bar_date)
);
CREATE TABLE IF NOT EXISTS status_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_type TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    status TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS x_accounts (
    handle TEXT PRIMARY KEY,
    user_id TEXT,
    categories TEXT NOT NULL DEFAULT '[]',
    included_reason TEXT NOT NULL DEFAULT '',
    tier TEXT NOT NULL DEFAULT 'core',
    status TEXT NOT NULL DEFAULT 'active'
);
CREATE TABLE IF NOT EXISTS x_account_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    handle TEXT NOT NULL,
    change TEXT NOT NULL,
    occurred_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS x_posts (
    post_id TEXT PRIMARY KEY,
    handle TEXT NOT NULL,
    posted_at TEXT NOT NULL,
    text TEXT NOT NULL,
    url TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    review_status TEXT NOT NULL DEFAULT 'unreviewed',
    conversation_id TEXT NOT NULL DEFAULT '',
    reply_context TEXT NOT NULL DEFAULT '',
    media_json TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS x_post_reads (
    month TEXT PRIMARY KEY,
    post_reads INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS x_signals (
    entry_id TEXT PRIMARY KEY,
    post_id TEXT NOT NULL,
    handle TEXT NOT NULL,
    signal_json TEXT NOT NULL,
    captured_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS x_gate_predictions (
    post_id TEXT NOT NULL,
    predictor TEXT NOT NULL,
    prediction TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    predicted_at TEXT NOT NULL,
    PRIMARY KEY (post_id, predictor)
);
CREATE TABLE IF NOT EXISTS x_adjudications (
    post_id TEXT NOT NULL,
    predictor TEXT NOT NULL,
    verdict TEXT NOT NULL,
    label_before TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    adjudicated_at TEXT NOT NULL,
    PRIMARY KEY (post_id, predictor)
);
CREATE TABLE IF NOT EXISTS x_score_snapshots (
    predictor TEXT NOT NULL,
    label TEXT NOT NULL,
    metrics_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (predictor, label)
);
CREATE TABLE IF NOT EXISTS x_runs (
    run_id TEXT PRIMARY KEY,
    slot TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    posts_fetched INTEGER NOT NULL DEFAULT 0,
    posts_exported INTEGER NOT NULL DEFAULT 0,
    reads_used INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'started',
    activity_at TEXT
);
CREATE TABLE IF NOT EXISTS x_route_decisions (
    post_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    route TEXT NOT NULL,
    rank TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    predictor TEXT NOT NULL,
    decided_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS x_article_queue (
    post_id TEXT PRIMARY KEY,
    queued_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    resolution TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS x_digest_notes (
    note_date TEXT NOT NULL,
    slot TEXT NOT NULL,
    synthesis TEXT NOT NULL,
    author TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (note_date, slot)
);
CREATE TABLE IF NOT EXISTS execution_sessions (
    order_intent_id TEXT NOT NULL,
    attempted_at TEXT NOT NULL,
    model TEXT NOT NULL,
    PRIMARY KEY (order_intent_id, attempted_at)
);
-- A new buy the worker set aside over a process gap, kept as a WATCHLIST record until a later
-- review decides it on its merits.
CREATE TABLE IF NOT EXISTS held_back_buys (
    decision_id TEXT PRIMARY KEY,
    ticker TEXT NOT NULL,
    account_id TEXT NOT NULL,
    cause TEXT NOT NULL,
    held_at TEXT NOT NULL,
    decided_at TEXT
);
-- Every X post a review cited for or against a decision, candidate or thesis review, so an
-- account is credited for context that shaped a judgment, not only for headlines that traded.
CREATE TABLE IF NOT EXISTS x_citations (
    post_id TEXT NOT NULL,
    runtime_attempt_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    ticker TEXT NOT NULL,
    role TEXT NOT NULL,
    cited_at TEXT NOT NULL,
    PRIMARY KEY (post_id, runtime_attempt_id, subject, ticker)
);
-- What a review weighed, published with it: each candidate's outcome and reason, and each
-- challenger verdict. The agent writes these as public prose.
CREATE TABLE IF NOT EXISTS review_ledgers (
    attempt_id TEXT PRIMARY KEY,
    ledger_json TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS swap_pairs (
    buy_decision_id TEXT PRIMARY KEY,
    sell_decision_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS x_triage (
    post_id TEXT NOT NULL,
    ticker TEXT NOT NULL,
    account_id TEXT NOT NULL,
    changes_thesis INTEGER NOT NULL,
    note TEXT NOT NULL,
    runtime_attempt_id TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    PRIMARY KEY (post_id, ticker, account_id)
);
CREATE TABLE IF NOT EXISTS calendar_events (
    event_type TEXT NOT NULL,
    ticker TEXT NOT NULL DEFAULT '',
    event_date TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (event_type, ticker, event_date)
);
CREATE TABLE IF NOT EXISTS trigger_events (
    trigger_id TEXT PRIMARY KEY,
    trigger_type TEXT NOT NULL,
    subject TEXT NOT NULL,
    fired_at TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending'
);
CREATE TABLE IF NOT EXISTS regime_snapshots (
    snapshot_date TEXT PRIMARY KEY,
    regime TEXT NOT NULL,
    raw_regime TEXT NOT NULL,
    score INTEGER NOT NULL,
    components_json TEXT NOT NULL,
    computed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_fills (
    fill_id TEXT PRIMARY KEY,
    order_intent_id TEXT NOT NULL UNIQUE,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    shares REAL NOT NULL,
    price REAL NOT NULL,
    fill_date TEXT NOT NULL,
    filled_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_positions (
    ticker TEXT PRIMARY KEY,
    shares REAL NOT NULL,
    avg_cost REAL NOT NULL,
    opened_at TEXT NOT NULL,
    primary_theme_id TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS x_fetch_checkpoints (
    handle TEXT PRIMARY KEY,
    since_id TEXT,
    start_time TEXT,
    next_token TEXT
);

CREATE TABLE IF NOT EXISTS newsletter_docs (
    doc_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    received_at TEXT NOT NULL,
    archive_path TEXT NOT NULL,
    parse_status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS newsletter_claims (
    claim_id TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL,
    claim TEXT NOT NULL,
    claim_type TEXT NOT NULL,
    stance TEXT NOT NULL,
    horizon TEXT NOT NULL,
    tickers TEXT NOT NULL DEFAULT '[]',
    primary_theme_id TEXT NOT NULL DEFAULT '',
    why_it_matters TEXT NOT NULL DEFAULT '',
    annotated_by TEXT NOT NULL,
    annotated_at TEXT NOT NULL
);
"""


def _ensure_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    for name, ddl in columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


# Columns added after a table first shipped; the live database predates them, and the
# additive ALTER TABLE keeps existing rows intact.
_COLUMNS: dict[str, dict[str, str]] = {
    # Empty-string context is correct for posts fetched before this migration: context is never
    # backfilled.
    "x_posts": {
        "conversation_id": "TEXT NOT NULL DEFAULT ''",
        "reply_context": "TEXT NOT NULL DEFAULT ''",
        "media_json": "TEXT NOT NULL DEFAULT '[]'",
    },
    "order_intents": {
        "execution_mode": "TEXT NOT NULL DEFAULT 'PAPER'",
        "execution_profile_id": "TEXT NOT NULL DEFAULT ''",
    },
    "broker_execution_records": {
        "execution_packet_id": "TEXT NOT NULL DEFAULT ''",
        "execution_profile_id": "TEXT NOT NULL DEFAULT ''",
        "account_alias": "TEXT NOT NULL DEFAULT ''",
    },
    "broker_execution_events": {
        "execution_packet_id": "TEXT NOT NULL DEFAULT ''",
        "execution_profile_id": "TEXT NOT NULL DEFAULT ''",
    },
    "reasoning_run_decisions": {"submission_snapshot_id": "TEXT NOT NULL DEFAULT ''"},
    "x_route_decisions": {"tickers": "TEXT NOT NULL DEFAULT '[]'"},
    # Stamped by the digester wrapper from its own settings; NULL on notes written before.
    "x_digest_notes": {"model": "TEXT", "reasoning_effort": "TEXT"},
    "paper_fills": {"simulation_version": "TEXT NOT NULL DEFAULT 'legacy_close_v1'"},
    "decision_records": {"runtime_attempt_id": "TEXT NOT NULL DEFAULT ''"},
    # The stage an attempt failed in, which 'finished' used to erase; NULL on attempts that
    # finished before this column shipped and on attempts that never failed.
    # reasoning_effort is the effort an attempt requested, NULL on attempts recorded before it.
    "runtime_attempts": {"failed_stage": "TEXT", "reasoning_effort": "TEXT"},
    # When a digester run last (re)started. A resumed run keeps its original started_at as the
    # watermark for the posts it fetched, so its age as a possibly killed run is read from here;
    # NULL on runs recorded before this column shipped, which fall back to started_at.
    "x_runs": {"activity_at": "TEXT"},
    # The input a due review last waited on ("digest", "intake", or "intake_size" when the
    # assembled intake was over the prompt limit). It outlives the grace_expired reason that
    # replaces it, so a skipped review can say what it waited for; NULL means no scheduler tick
    # saw the occurrence while it was due.
    "schedule_occurrences": {"waited_on": "TEXT"},
    # Whether the worker judged the funding sale a required exit, so a reconcile failure that
    # holds the buy doesn't hold that sale. Pairs written before the flag are held, as before.
    "swap_pairs": {"required_exit": "INTEGER NOT NULL DEFAULT 0"},
}

# Created after the added columns, which some of them index on older databases.
_INDEXES = """
CREATE INDEX IF NOT EXISTS status_events_subject
    ON status_events(subject_type, subject_id, event_id);
CREATE INDEX IF NOT EXISTS broker_events_intent ON broker_execution_events(order_intent_id);
CREATE INDEX IF NOT EXISTS execution_packets_intent
    ON live_execution_packets(order_intent_id, execution_profile_id);
CREATE INDEX IF NOT EXISTS x_posts_review ON x_posts(review_status, posted_at);
CREATE INDEX IF NOT EXISTS snapshots_profile_time
    ON live_portfolio_snapshots(execution_profile_id, captured_at);
"""

# Bump for a migration that lives only in code; changes to the DDL above, the added columns,
# the publication change sections or their trigger version alter the fingerprint on their own.
SCHEMA_REVISION = 1


def schema_fingerprint() -> int:
    """The user_version an up-to-date database carries: nonzero, and within SQLite's int32."""
    from app.storage.publication_changes import _TABLE_SECTIONS, TRIGGER_VERSION

    text = repr((SCHEMA_REVISION, _SCHEMA, _COLUMNS, _INDEXES, _TABLE_SECTIONS, TRIGGER_VERSION))
    return zlib.crc32(text.encode("utf-8")) % 0x7FFFFFFF + 1


def table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone()
        is not None
    )


def connect(db_path: str | Path, *, wal: bool = False) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    # The scheduler, the publisher, the executor and reviews share one file; a writer waits for
    # another's transaction instead of failing at the first lock.
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        conn.execute("PRAGMA busy_timeout = 30000")
        if wal:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
        fingerprint = schema_fingerprint()
        if conn.execute("PRAGMA user_version").fetchone()[0] == fingerprint:
            return conn
        conn.executescript(_SCHEMA)
        for table, columns in _COLUMNS.items():
            _ensure_columns(conn, table, columns)
        conn.executescript(_INDEXES)
        from app.storage.publication_changes import initialize_changes

        initialize_changes(conn)
        conn.execute(f"PRAGMA user_version = {fingerprint}")
        conn.commit()
    except BaseException:
        conn.close()
        raise
    return conn
