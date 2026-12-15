import json
import re
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

from app.events.store import upcoming_events
from app.paper.broker import cash_balance
from app.paper.context import _latest_close, portfolio_context
from app.prices.cache import get_daily_prices
from app.reason.codex_runner import MAX_PROMPT_BYTES
from app.storage.short_watchlist import short_removal_status, short_watchlist_history
from app.storage.watchlist import open_watchlist_entries
from app.x.calendar import (
    COVERAGE_START,
    CalendarCoverageError,
    completed_through,
    previous_session,
)

_DAILY_DIGEST = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")
_RULES_BANNER = "RULES NOT YET SIGNED OFF"
# A source intake may run past the prompt limit: its digest posts, headline triggers and prior
# records are cut to fit when the authoring prompt is assembled. Past this bound it is read as
# broken input rather than trimmed.
MAX_SOURCE_INTAKE_BYTES = 2 * MAX_PROMPT_BYTES


def _digest_sections(path: Path, sections: tuple[str, ...]) -> list[str]:
    """The named sections of a daily digest, each under its own heading."""
    lines: list[str] = []
    current: str | None = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            current = next(
                (name for name in sections if line[3:].strip().casefold() == name.casefold()), None
            )
            if current:
                lines.extend(["", f"#### {current}"])
            continue
        if current and line.strip():
            lines.append(line.rstrip())
    return lines


def build_intake(
    conn: sqlite3.Connection,
    on_date: date,
    out_dir: str | Path,
    digest_dir: str | Path = "data/digests",
    *,
    rules_signed_off: bool = True,
    live: bool = False,
    digest_banner: str | None = None,
) -> Path:
    output = Path(out_dir)
    output.mkdir(parents=True, exist_ok=True)

    observed_at = datetime.now(UTC)
    completed_date = completed_through(on_date, observed_at)
    regime = conn.execute(
        """
        SELECT snapshot_date, regime, raw_regime, score, components_json
        FROM regime_snapshots WHERE snapshot_date <= ? AND julianday(computed_at)<=julianday(?)
        ORDER BY snapshot_date DESC LIMIT 1
        """,
        (completed_date.isoformat(), observed_at.isoformat()),
    ).fetchone()
    triggers = [
        {
            "trigger_id": row[0],
            "trigger_type": row[1],
            "subject": row[2],
            "fired_at": row[3],
            "details": json.loads(row[4]),
        }
        for row in conn.execute(
            """
            SELECT trigger_id, trigger_type, subject, fired_at, details_json
            FROM trigger_events
            WHERE status = 'pending' AND substr(fired_at, 1, 10) <= ?
            ORDER BY fired_at, trigger_id
            """,
            (on_date.isoformat(),),
        )
    ]
    articles = [
        {"post_id": row[0], "queued_at": row[1], "url": row[2], "text": row[3]}
        for row in conn.execute(
            """
            SELECT q.post_id, q.queued_at, p.url, p.text
            FROM x_article_queue q JOIN x_posts p ON p.post_id = q.post_id
            WHERE q.status = 'pending' AND substr(q.queued_at, 1, 10) <= ?
            ORDER BY q.queued_at, q.post_id
            """,
            (on_date.isoformat(),),
        )
    ]
    positions = []
    portfolio: dict[str, object] = {}
    quota = None
    if not live:
        positions_value = 0.0
        for ticker, shares, avg_cost, theme in conn.execute(
            "SELECT ticker, shares, avg_cost, primary_theme_id FROM paper_positions ORDER BY ticker"
        ):
            close = _latest_close(conn, ticker, on_date)
            market_value = float(shares) * close
            positions_value += market_value
            positions.append(
                {
                    "ticker": ticker,
                    "shares": shares,
                    "avg_cost": avg_cost,
                    "latest_close": close,
                    "market_value": market_value,
                    "primary_theme_id": theme,
                }
            )
        cash = cash_balance(conn, on_date)
        quota = portfolio_context(conn, on_date)
        portfolio = {
            "as_of": on_date.isoformat(),
            "positions": positions,
            "cash": cash,
            "equity": cash + positions_value,
            "quota_state": quota.model_dump(),
        }
    calendar = upcoming_events(conn, on_date, 7)

    digest_root = Path(digest_dir)
    digest_paths = (
        sorted(
            (
                path
                for path in digest_root.iterdir()
                if path.is_file()
                and _DAILY_DIGEST.fullmatch(path.name)
                and path.stem <= on_date.isoformat()
            ),
            reverse=True,
        )[:3]
        if digest_root.exists()
        else []
    )

    if not live:
        (output / "portfolio.json").write_text(
            json.dumps(portfolio, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    (output / "triggers.json").write_text(
        json.dumps(triggers, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    lines = ["# Reasoning intake bundle", "", f"As of: {on_date.isoformat()}", ""]
    if digest_banner:
        lines.extend([f"> **{digest_banner}**", ""])
    lines.extend(["## Regime", ""])
    if not rules_signed_off:
        lines.extend([f"> **{_RULES_BANNER}**", ""])
    if regime is None:
        lines.append("No published regime snapshot.")
    else:
        lines.extend(
            [
                f"- Published: {regime[0]}",
                f"- Regime: {regime[1]} (raw: {regime[2]})",
                f"- Score: {regime[3]}",
                f"- Components: `{json.dumps(json.loads(regime[4]), sort_keys=True)}`",
            ]
        )
    # The latest day comes whole, notable and context posts and the digester's synthesis
    # included, since a review can build or reject a thesis on any of them. Earlier days keep
    # only their headlines.
    digest_lines: list[str] = []
    for index, path in enumerate(digest_paths):
        digest_lines.append(f"### `{path.as_posix()}`")
        sections = _digest_sections(
            path,
            ("Actionable", "Notable", "Context", "Synthesis") if index == 0 else ("Actionable",),
        )
        if not any(line.startswith(("- ", "* ")) for line in sections):
            # A day without posts can still carry the digester's synthesis.
            written = any(line and not line.startswith("#### ") for line in sections)
            sections = ["- No ACTIONABLE headline items.", *(sections if written else [])]
        digest_lines.extend(sections)
        digest_lines.append("")
    if not digest_paths:
        digest_lines.append("None.")
    # A headline trigger repeats a post the digests below already print, and one from before
    # the last two sessions is no longer news; both stay pending, just out of the prompt.
    printed = "\n".join(digest_lines)
    # The calendar starts on COVERAGE_START, so in its first sessions "two sessions back" is
    # everything it covers.
    try:
        recent_from = previous_session(previous_session(on_date)).isoformat()
    except CalendarCoverageError:
        recent_from = COVERAGE_START.isoformat()
    shown = [
        item
        for item in triggers
        if item["trigger_type"] != "digest_headline"
        or (
            item["fired_at"][:10] >= recent_from
            and not (item["details"].get("url") and item["details"]["url"] in printed)
        )
    ]
    lines.extend(["", "## Pending triggers", ""])
    lines.extend(
        f"- `{item['trigger_id']}`: {item['trigger_type']} / {item['subject']} / "
        f"{json.dumps(item['details'], sort_keys=True)}"
        for item in shown
    )
    if not triggers:
        lines.append("None.")
    if len(shown) < len(triggers):
        lines.append(
            f"Left out: {len(triggers) - len(shown)} digest headline triggers already printed in "
            "the digests below or older than two sessions."
        )
    lines.extend(["", "## Recent daily digests", ""])
    lines.extend(digest_lines)
    # Nothing resolves queued articles, so the queue only grows; a review sees those queued over
    # the days its digests cover, as older links are no longer news.
    since = digest_paths[-1].stem if digest_paths else on_date.isoformat()
    recent = [item for item in articles if item["queued_at"][:10] >= since]
    lines.extend(["", "## Pending article queue", ""])
    lines.extend(
        f"- `{item['post_id']}` ({item['queued_at']}): {item['url']} — {item['text']}"
        for item in recent
    )
    if not recent:
        lines.append("None.")
    if len(recent) < len(articles):
        lines.append(
            f"Left out as older than {since}: {len(articles) - len(recent)} queued articles."
        )
    if not live:
        lines.extend(["", "## Paper portfolio", ""])
        lines.extend(
            f"- {item['ticker']}: {item['shares']} shares, value {item['market_value']:.2f}, "
            f"theme {item['primary_theme_id'] or 'none'}"
            for item in positions
        )
        if not positions:
            lines.append("- No positions.")
        lines.extend([f"- Cash: {cash:.2f}", f"- Equity: {portfolio['equity']:.2f}"])
        lines.extend(["", "## Today's intake quota state", ""])
        assert quota is not None
        for key, value in quota.model_dump().items():
            lines.append(f"- {key}: `{json.dumps(value, sort_keys=True)}`")
    lines.extend(["", "## Upcoming calendar (7 days)", ""])
    lines.extend(
        f"- {event_date}: {event_type} {ticker or 'FOMC'} — {label}"
        for event_date, event_type, ticker, label in calendar
    )
    if not calendar:
        lines.append("None.")
    watchlist = open_watchlist_entries(conn, "LIVE" if live else "PAPER")
    held_back = dict(
        conn.execute("SELECT ticker, cause FROM held_back_buys WHERE decided_at IS NULL").fetchall()
    )
    lines.extend(["", "## Watchlist", ""])
    for ticker, entry in sorted(watchlist.items()):
        bounds = (
            f"{entry.entry_price_min if entry.entry_price_min is not None else 'none'} to "
            f"{entry.entry_price_max if entry.entry_price_max is not None else 'none'}"
        )
        lines.append(
            f"- {ticker}: listed {entry.listed_at.date().isoformat()}, last stated "
            f"{entry.restated_at.date().isoformat()} (`{entry.decision_id}`), stated "
            f"{entry.statements}x, entry band {bounds}"
            + (
                f". HELD BACK: an earlier review's BUY, set aside because {held_back[ticker]}"
                if ticker in held_back
                else ""
            )
        )
    # A held-back buy whose WATCHLIST record didn't go through is still owed a decision.
    lines.extend(
        f"- {ticker}: not listed. HELD BACK: an earlier review's BUY, set aside because {cause}"
        for ticker, cause in sorted(held_back.items())
        if ticker not in watchlist
    )
    if not watchlist and not held_back:
        lines.append("None.")
    lines.append(
        "These are already on the watchlist. Restate one only to change its entry bound; "
        "otherwise act on it, pass on it, or leave it listed."
    )
    shorts = [
        call
        for call in short_watchlist_history(conn, "LIVE" if live else "PAPER")
        if call.removed_at is None
    ]
    lines.extend(["", "## Short watchlist", ""])
    for call in shorts:
        first, latest = call.declarations[0], call.declarations[-1]
        bars = get_daily_prices(conn, call.ticker, end=on_date)
        last_close = bars[-1].close if bars else None
        lines.append(
            f"- {call.ticker}: declared {first.declared_at.date().isoformat()} at "
            f"{first.reference_price if first.reference_price is not None else 'no recorded price'}"
            f", last declared {latest.declared_at.date().isoformat()} (`{latest.decision_id}`)"
            f", last close {last_close if last_close is not None else 'unavailable'}"
        )
        conditions = latest.removal_conditions
        if conditions is not None:
            lines.append(
                f"  - removal conditions: cover below {conditions.cover_below}, stop above "
                f"{conditions.stop_above}, review by {conditions.review_by.isoformat()}"
            )
        due = short_removal_status(
            call, last_close, on_date, close_date=bars[-1].bar_date if bars else None
        )
        if due:
            lines.append(
                f"  - REMOVAL DUE ({', '.join(due)}): remove it or re-underwrite it with new "
                "conditions in this review"
            )
        lines.extend(
            f"  - invalidation: {criterion}" for criterion in latest.thesis_invalidation_criteria
        )
    if not shorts:
        lines.append("None.")
    lines.extend(
        [
            "",
            "## Required runtime reading",
            "",
            "- `docs/mandate.md`",
            "- `docs/strategy_beliefs.md`",
            "- `docs/risk_policy.md`",
            "- `docs/risk_posture.md`",
            "- `docs/source_policy.md`",
            "- `docs/prompts/thesis_chain.md`",
            "- `docs/prompts/daily_management.md`",
        ]
    )
    bundle_path = output / ("shared_bundle.md" if live else "bundle.md")
    bundle_text = "\n".join(lines).rstrip() + "\n"
    if len(bundle_text.encode("utf-8")) > MAX_SOURCE_INTAKE_BYTES:
        raise ValueError("intake_too_large")
    bundle_path.write_text(bundle_text, encoding="utf-8")
    return bundle_path
