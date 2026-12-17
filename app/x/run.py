import argparse
import sqlite3
from collections.abc import Callable
from contextlib import closing, nullcontext
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from app.events.store import parse_watchlist
from app.schemas.live_execution import LivePortfolioSnapshot
from app.storage.database import connect
from app.x.accounts import (
    excludes_replies,
    list_active_accounts,
    seed_from_manual_readme,
    upsert_account,
)
from app.x.calendar import slot_should_run
from app.x.client import (
    FetchResult,
    UsageResult,
    XApiQuotaError,
    fetch_post_usage,
    fetch_posts_by_ids,
    fetch_user_posts,
    resolve_user_ids,
)
from app.x.pipeline import (
    X_LOCK_WAIT_SECONDS,
    cycle,
    download_media,
    render_digest,
    render_weekly,
    route_predictions,
    stamp_note_provenance,
    store_note,
    x_lock,
)
from app.x.posts import (
    BUDGET_FLOOR,
    MAX_MONTHLY_POST_READS,
    POST_READ_WARNING_THRESHOLD,
    insert_new_posts,
    mark_reviewed,
    reads_remaining,
    record_post_reads,
    set_post_reads,
    unreviewed_posts,
    update_post_enrichment,
)
from app.x.signals import CapturedSignal, ClaimType, Horizon, ScrutinyVerdict, Stance, save_signal

DEFAULT_DB_PATH = "data/boustrategy.db"
MANUAL_README_PATH = "docs/x_manual/README.md"
_RECOVERY_WINDOW = timedelta(days=4)


def _cmd_seed(conn: sqlite3.Connection) -> None:
    count = seed_from_manual_readme(conn, MANUAL_README_PATH)
    print(f"seed: {count} accounts added or changed")


def _cmd_status(conn: sqlite3.Connection) -> None:
    active = len(list_active_accounts(conn))
    unreviewed = conn.execute(
        "SELECT COUNT(*) FROM x_posts WHERE review_status = 'unreviewed'"
    ).fetchone()[0]
    captured = conn.execute(
        "SELECT COUNT(*) FROM x_posts WHERE review_status = 'captured'"
    ).fetchone()[0]
    skipped = conn.execute(
        "SELECT COUNT(*) FROM x_posts WHERE review_status = 'skipped'"
    ).fetchone()[0]
    significant = conn.execute(
        "SELECT COUNT(*) FROM x_posts WHERE review_status = 'significant'"
    ).fetchone()[0]
    remaining = reads_remaining(conn)
    used = MAX_MONTHLY_POST_READS - remaining
    print(f"active accounts: {active}")
    print(
        f"posts: unreviewed={unreviewed} captured={captured} "
        f"significant={significant} skipped={skipped}"
    )
    print(f"reads this month: used={used} remaining={remaining}")
    if used >= POST_READ_WARNING_THRESHOLD:
        print(f"budget warning: {used} Post reads used; monthly cap is {MAX_MONTHLY_POST_READS}")


def _cmd_usage_sync(
    conn: sqlite3.Connection,
    fetch_usage: Callable[[], UsageResult] = fetch_post_usage,
) -> None:
    usage = fetch_usage()
    set_post_reads(conn, usage.post_reads)
    remaining = reads_remaining(conn)
    print(
        f"usage sync: used={usage.post_reads} remaining={remaining} "
        f"x_project_cap={usage.project_cap} reset_day={usage.cap_reset_day}"
    )
    if usage.post_reads >= POST_READ_WARNING_THRESHOLD:
        print(
            f"budget warning: {usage.post_reads} Post reads used; "
            f"monthly cap is {MAX_MONTHLY_POST_READS}"
        )


def _cmd_fetch(
    conn: sqlite3.Connection,
    resolve_ids: Callable[[list[str]], dict[str, str]] = resolve_user_ids,
    fetch_posts: Callable[..., FetchResult] = fetch_user_posts,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    accounts = list_active_accounts(conn)

    missing_handles = [account.handle for account in accounts if account.user_id is None]
    if missing_handles:
        resolved = resolve_ids(missing_handles)
        for account in accounts:
            if account.user_id is None and account.handle in resolved:
                account.user_id = resolved[account.handle]
                upsert_account(conn, account)

    for account in accounts:
        if account.user_id is None:
            print(f"{account.handle}: no user_id resolved, skipping")
            continue

        remaining = reads_remaining(conn)
        if remaining <= BUDGET_FLOOR:
            print(f"budget guard: only {remaining} reads remaining this month, stopping fetch")
            return

        # post_id is TEXT with varying length; CAST forces numeric MAX so a short
        # old ID (e.g. '99999999999') never lexicographically beats a 19-digit one.
        since_row = conn.execute(
            """
            SELECT MAX(CAST(post_id AS INTEGER)), MAX(posted_at)
            FROM x_posts WHERE handle = ?
            """,
            (account.handle,),
        ).fetchone()
        max_post_id = since_row[0] if since_row is not None else None
        newest_posted_at = (
            datetime.fromisoformat(since_row[1].replace("Z", "+00:00"))
            if since_row is not None and since_row[1] is not None
            else None
        )
        recovery_start = now() - _RECOVERY_WINDOW
        use_since_id = newest_posted_at is not None and newest_posted_at >= recovery_start
        since_id = str(max_post_id) if max_post_id is not None and use_since_id else None
        start_time = None if use_since_id else recovery_start

        checkpoint = conn.execute(
            "SELECT since_id, start_time, next_token FROM x_fetch_checkpoints WHERE handle=?",
            (account.handle,),
        ).fetchone()
        token = None
        if checkpoint:
            since_id, start_text, token = checkpoint
            start_time = datetime.fromisoformat(start_text) if start_text else None
        else:
            conn.execute(
                "INSERT INTO x_fetch_checkpoints VALUES (?, ?, ?, NULL)",
                (account.handle, since_id, start_time.isoformat() if start_time else None),
            )
            conn.commit()
        exclude_replies = excludes_replies(account.categories)
        result = (
            fetch_posts(
                account.user_id,
                account.handle,
                since_id,
                start_time,
                pagination_token=token,
                exclude_replies=exclude_replies,
            )
            if token
            else fetch_posts(
                account.user_id,
                account.handle,
                since_id,
                start_time,
                exclude_replies=exclude_replies,
            )
        )
        record_post_reads(conn, result.billed_reads)
        new_count = insert_new_posts(conn, result.posts)
        if result.next_token:
            conn.execute(
                "UPDATE x_fetch_checkpoints SET next_token=? WHERE handle=?",
                (result.next_token, account.handle),
            )
            print(f"{account.handle}: pagination incomplete; continuation saved")
        else:
            conn.execute("DELETE FROM x_fetch_checkpoints WHERE handle=?", (account.handle,))
        conn.commit()
        print(f"{account.handle}: {new_count} new posts, {reads_remaining(conn)} reads remaining")


def _cmd_rehydrate(
    conn: sqlite3.Connection,
    fetch_by_ids: Callable[[list[str]], FetchResult] = fetch_posts_by_ids,
) -> None:
    """Backfill conversation and media context for older unreviewed posts by ID."""
    rows = conn.execute(
        """
        SELECT post_id FROM x_posts
        WHERE review_status = 'unreviewed' AND conversation_id = ''
        ORDER BY posted_at ASC
        """
    ).fetchall()
    post_ids = [row[0] for row in rows]

    requested = 0
    returned = 0
    updated = 0
    for start in range(0, len(post_ids), 100):
        batch = post_ids[start : start + 100]

        remaining = reads_remaining(conn)
        if remaining <= len(batch) + BUDGET_FLOOR:
            print(f"budget guard: only {remaining} reads remaining this month, stopping rehydrate")
            break

        requested += len(batch)
        result = fetch_by_ids(batch)
        record_post_reads(conn, result.billed_reads)
        returned += len(result.posts)

        batch_updated = 0
        for post in result.posts:
            if update_post_enrichment(conn, post):
                batch_updated += 1
        updated += batch_updated

        print(
            f"batch {start // 100 + 1}: {batch_updated} updated, "
            f"{reads_remaining(conn)} reads remaining"
        )

    missing = requested - returned
    remaining = reads_remaining(conn)
    used = MAX_MONTHLY_POST_READS - remaining
    print(f"rehydrate: updated={updated} missing={missing} reads_used={used} remaining={remaining}")


def _cmd_review(conn: sqlite3.Connection) -> None:
    for post in unreviewed_posts(conn):
        print(f"\n@{post.handle} ({post.posted_at.isoformat()})")
        print(post.text)
        choice = input("[c]apture / [s]kip / [q]uit: ").strip().lower()
        if choice == "q":
            break
        if choice == "s":
            mark_reviewed(conn, post.post_id, "skipped")
            continue
        if choice != "c":
            continue

        primary_theme_id = input("primary_theme_id: ").strip()
        tickers = [t.strip() for t in input("tickers (comma separated): ").split(",") if t.strip()]
        claim = input("claim: ").strip()
        claim_type = ClaimType(input(f"claim_type {[e.value for e in ClaimType]}: ").strip())
        stance = Stance(input(f"stance {[e.value for e in Stance]}: ").strip())
        horizon = Horizon(input(f"horizon {[e.value for e in Horizon]}: ").strip())
        scrutiny_verdict = ScrutinyVerdict(
            input(f"scrutiny_verdict {[e.value for e in ScrutinyVerdict]}: ").strip()
        )
        why_it_matters = input("why_it_matters: ").strip()

        signal = CapturedSignal(
            entry_id=f"xs_{post.post_id}",
            post_id=post.post_id,
            captured_at=datetime.now(UTC),
            post_url=post.url,
            handle=post.handle,
            posted_at=post.posted_at,
            primary_theme_id=primary_theme_id,
            tickers=tickers,
            claim=claim,
            claim_type=claim_type,
            stance=stance,
            horizon=horizon,
            scrutiny_verdict=scrutiny_verdict,
            why_it_matters=why_it_matters,
        )
        save_signal(conn, signal)


def _cmd_verify(
    conn: sqlite3.Connection, slot: str, run_date: date, digest_dir: str = "data/digests"
) -> None:
    if slot_should_run(run_date, slot) is None:
        print(f"{run_date.isoformat()} {slot}: verified calendar no-op")
        return
    run_id = f"{run_date.isoformat()}-{slot}"
    digest = Path(digest_dir) / f"{run_date.isoformat()}.md"
    # Status and digest are read as one snapshot, so a reroute can't slip between them; the lock is
    # released before any render, which takes it itself.
    with x_lock(conn, X_LOCK_WAIT_SECONDS) as acquired:
        if not acquired:
            raise RuntimeError(
                f"X lock still held after {X_LOCK_WAIT_SECONDS:.0f}s; {run_id} not verified"
            )
        row = conn.execute("SELECT status FROM x_runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None or row[0] not in ("routed", "digested"):
            status = "missing" if row is None else row[0]
            raise RuntimeError(f"{run_id} didn't complete; status={status}")
        # A routed daily run is rendered again whatever the file holds, so only a digested run's
        # file is read: an unreadable one must not block that repair.
        published = (
            digest.read_text(encoding="utf-8")
            if row[0] == "digested" and slot != "weekly" and digest.is_file()
            else ""
        )
        # Only post lines in the ranked sections count: a URL in the synthesis, or one that merely
        # begins another post's URL, isn't that post rendered.
        rendered = {
            line.rsplit(" | ", 1)[-1]
            for line in published.split("\n## Synthesis", 1)[0].splitlines()
            if line.startswith("- @")
        }
        missing = slot != "weekly" and any(
            url not in rendered
            for (url,) in conn.execute(
                "SELECT p.url FROM x_route_decisions r JOIN x_posts p ON p.post_id = r.post_id "
                "WHERE r.run_id = ? AND r.route = 'digest'",
                (run_id,),
            )
        )
    # Routing again after rendering puts a run back to routed, and review preparation waits for
    # every run of the day to be digested. Rendering here leaves the day's digest current.
    if row[0] == "routed" and slot != "weekly":
        render_digest(conn, run_date, f"{digest_dir}/{run_date.isoformat()}.md")
        print(f"{run_id}: rendered the digest it was missing; verified status=digested")
        return
    # A run is only certified once the day's digest file actually holds every post it routed.
    if missing:
        render_digest(conn, run_date, digest)
        print(f"{run_id}: re-rendered a digest that lacked its routed posts; verified")
        return
    print(f"{run_id}: verified status={row[0]}")


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.x.run")
    parser.add_argument("--db", default=DEFAULT_DB_PATH)
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in ("seed", "fetch", "review", "status", "usage-sync", "rehydrate"):
        subparsers.add_parser(command)

    cycle_parser = subparsers.add_parser("cycle")
    cycle_parser.add_argument(
        "--slot", choices=("morning", "midday", "afternoon", "close", "weekly"), required=True
    )
    cycle_parser.add_argument("--date", dest="run_date")
    cycle_parser.add_argument("--out")

    subparsers.add_parser("holdings")

    route_parser = subparsers.add_parser("route")
    route_parser.add_argument("--run", dest="run_id", required=True)
    route_parser.add_argument("--predictor", required=True)
    route_parser.add_argument("--in", dest="in_path", required=True)

    note_parser = subparsers.add_parser("note")
    note_parser.add_argument("--date", dest="note_date", required=True)
    note_parser.add_argument(
        "--slot", choices=("morning", "midday", "afternoon", "close", "weekly"), required=True
    )
    note_parser.add_argument("--author", required=True)
    note_parser.add_argument("--in", dest="in_path", required=True)

    digest_parser = subparsers.add_parser("digest-render")
    digest_parser.add_argument("--date", dest="digest_date", required=True)
    digest_parser.add_argument("--out")

    weekly_parser = subparsers.add_parser("weekly-render")
    weekly_parser.add_argument("--date", dest="weekly_date", required=True)
    weekly_parser.add_argument("--out")

    media_parser = subparsers.add_parser("media")
    media_parser.add_argument("--run", dest="run_id", required=True)
    media_parser.add_argument("--dir")

    provenance_parser = subparsers.add_parser("note-provenance")
    provenance_parser.add_argument(
        "--slot", choices=("morning", "midday", "afternoon", "close", "weekly"), required=True
    )
    provenance_parser.add_argument("--date", dest="note_date")
    provenance_parser.add_argument("--model", required=True)
    provenance_parser.add_argument("--reasoning-effort", dest="reasoning_effort", required=True)

    verify_parser = subparsers.add_parser("verify")
    verify_parser.add_argument(
        "--slot", choices=("morning", "midday", "afternoon", "close", "weekly"), required=True
    )
    verify_parser.add_argument("--date", dest="run_date")

    for command_parser in subparsers.choices.values():
        command_parser.add_argument("--db", default=argparse.SUPPRESS)

    args = parser.parse_args()

    with closing(connect(args.db)) as conn:
        handlers: dict[str, Callable[[sqlite3.Connection], None]] = {
            "seed": _cmd_seed,
            "fetch": _cmd_fetch,
            "review": _cmd_review,
            "status": _cmd_status,
            "usage-sync": _cmd_usage_sync,
            "rehydrate": _cmd_rehydrate,
        }
        if args.command in handlers:
            # fetch and rehydrate read X into the tables a cycle writes, so they take the cycle's
            # lock and stand aside while one runs.
            with (
                x_lock(conn, 0) if args.command in ("fetch", "rehydrate") else nullcontext(True)
            ) as acquired:
                if not acquired:
                    print(f"{args.command}: another X cycle is running")
                    return
                # Everything read before X refused for billing or rate limiting is already
                # committed, so the command stops there as cycle() does rather than crashing.
                try:
                    handlers[args.command](conn)
                except XApiQuotaError as error:
                    print(
                        f"budget warning: X API returned HTTP {error.status_code}; stopped fetching"
                    )
        elif args.command == "cycle":
            run_date = (
                date.fromisoformat(args.run_date)
                if args.run_date
                else datetime.now(ZoneInfo("America/New_York")).date()
            )
            run_id = f"{run_date.isoformat()}-{args.slot}"
            out = args.out or f"data/x_runs/{run_id}"
            cycle(conn, args.slot, run_date, out, _cmd_fetch)
        elif args.command == "holdings":
            held = sorted(
                {
                    position.ticker
                    for (snapshot_json,) in conn.execute(
                        "SELECT snapshot_json FROM live_portfolio_snapshots s WHERE "
                        "julianday(captured_at)=(SELECT MAX(julianday(captured_at)) FROM "
                        "live_portfolio_snapshots "
                        "WHERE execution_profile_id=s.execution_profile_id)"
                    )
                    for position in LivePortfolioSnapshot.model_validate_json(
                        snapshot_json
                    ).positions
                }
            )
            print("holdings: " + (", ".join(held) or "none"))
            print("watchlist: " + (", ".join(parse_watchlist("docs/watchlist.md")) or "none"))
        elif args.command == "route":
            route_predictions(conn, args.run_id, args.predictor, args.in_path)
        elif args.command == "note":
            synthesis = Path(args.in_path).read_text(encoding="utf-8")
            store_note(conn, date.fromisoformat(args.note_date), args.slot, args.author, synthesis)
            print(f"stored note for {args.note_date}-{args.slot}")
        elif args.command == "digest-render":
            digest_date = date.fromisoformat(args.digest_date)
            canonical = Path(f"data/digests/{digest_date.isoformat()}.md")
            out = Path(args.out) if args.out else canonical
            # Reviews read only the canonical digest, so a render anywhere else is a preview.
            certify = out.resolve() == canonical.resolve()
            render_digest(conn, digest_date, out, certify=certify)
            print(f"rendered {out}" if certify else f"rendered {out} (preview; runs not certified)")
        elif args.command == "weekly-render":
            weekly_date = date.fromisoformat(args.weekly_date)
            canonical = Path(f"data/digests/weekly-{weekly_date.isoformat()}.md")
            out = Path(args.out) if args.out else canonical
            certify = out.resolve() == canonical.resolve()
            render_weekly(conn, weekly_date, out, certify=certify)
            print(f"rendered {out}" if certify else f"rendered {out} (preview; runs not certified)")
        elif args.command == "media":
            download_media(args.dir or f"data/x_runs/{args.run_id}")
        elif args.command == "note-provenance":
            note_date = (
                date.fromisoformat(args.note_date)
                if args.note_date
                else datetime.now(ZoneInfo("America/New_York")).date()
            )
            if stamp_note_provenance(conn, note_date, args.slot, args.model, args.reasoning_effort):
                print(
                    f"stamped {note_date}-{args.slot} with {args.model} ({args.reasoning_effort})"
                )
            else:
                print(f"no note for {note_date}-{args.slot}; nothing stamped")
        elif args.command == "verify":
            run_date = (
                date.fromisoformat(args.run_date)
                if args.run_date
                else datetime.now(ZoneInfo("America/New_York")).date()
            )
            _cmd_verify(conn, args.slot, run_date)


if __name__ == "__main__":
    main()
