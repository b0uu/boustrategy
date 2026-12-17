"""Live holding episodes read from broker snapshots, and the holdings due a thesis review."""

import json
import re
import sqlite3
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any

from app.schemas.live_execution import LivePortfolioSnapshot
from app.x.calendar import NEW_YORK

# Monday, Wednesday and Friday at 12:00, so the 13:00 midday review re-underwrites every holding
# on settled prices, with the morning's news and the midday digest in hand (maintainer decision
# 2026-09-24). A review that morning covers the point; the previous afternoon's doesn't, so an
# overnight shock can't slip past a point day.
REVIEW_POINTS = ((0, time(12)), (2, time(12)), (4, time(12)))
REVIEW_POINT_GRACE = timedelta(hours=12)
SIGNIFICANT_WEIGHT = 0.02
# risk_posture.md's minimum initial position. With less buying power than this, no new
# position can be opened without a sale, so a strong candidate faces a holding instead.
MIN_INITIAL_POSITION = 0.05
MAX_HEADLINES_TO_TRIAGE = 10
# In crisis mode holdings come first, so fewer headlines compete for the review's time.
CRISIS_HEADLINES_TO_TRIAGE = 3
PRICE_MOVE_PERCENT = 5.0
TRIGGER_COOLDOWN = timedelta(days=3)
DRAWDOWN_TRIGGER_PERCENT = -15.0
MANDATORY_REVIEW_RETURN_PERCENT = -40.0
TRIGGER_REASONS = frozenset(
    {
        "price_move",
        "volume_spike",
        "earnings_reported",
        "x_digest",
        "down_15_percent_from_cost",
        "realization_reached",
        "moved_since_review",
    }
)
# No cooldown holds these back: the mandate requires the first four the same day, a
# holding with no stated range can't be ranked until a review states one, and a report is new
# information rather than the same move.
MANDATORY_REASONS = frozenset(
    {
        "down_40_percent_from_cost",
        "invalidated_without_exit",
        "above_realization_range",
        "below_invalidation_price",
        "range_missing",
        "earnings_reported",
    }
)
PRICE_FIELDS = ("realization_price_low", "realization_price_high", "invalidation_price")
STATEMENT_FIELDS = (*PRICE_FIELDS, "range_basis")


def live_holding_episodes(
    conn: sqlite3.Connection,
    account_id: str,
    as_of: datetime,
    execution_profile_id: str | None = None,
) -> dict[str, dict[str, str]]:
    """Open episodes by ticker, of one execution profile or, for presentation, the account.

    An episode opens at the first snapshot that holds a ticker after one that didn't. A sale
    and rebuy between two snapshots reads as one episode. Each profile holds its own book, so
    another profile's snapshot never opens or closes one of this profile's episodes.
    """
    opened: dict[str, datetime] = {}
    # Every snapshot the account ever took is read here, so only the fields an episode needs are
    # pulled out of the stored JSON, which the snapshot schema validated when it was saved.
    for captured_at, positions in conn.execute(
        "SELECT json_extract(snapshot_json, '$.captured_at'), "
        "json_extract(snapshot_json, '$.positions') FROM live_portfolio_snapshots "
        "WHERE json_extract(snapshot_json, '$.broker_account_fingerprint')=? "
        "AND (? IS NULL OR execution_profile_id=?) "
        "AND julianday(captured_at)<=julianday(?) ORDER BY julianday(captured_at)",
        (account_id, execution_profile_id, execution_profile_id, as_of.isoformat()),
    ):
        captured = datetime.fromisoformat(captured_at)
        opened = {
            position["ticker"]: opened.get(position["ticker"], captured)
            for position in json.loads(positions)
            if position["market_value"] > 0
        }
    return {
        ticker: {
            "episode_id": f"live:{account_id}:{ticker}:{at.isoformat()}",
            "ticker": ticker,
            "opened_at": at.isoformat(),
        }
        for ticker, at in sorted(opened.items())
    }


def attached_reviews(
    conn: sqlite3.Connection,
    account_id: str,
    execution_profile_id: str,
    ticker: str,
    episode_id: str,
    as_of: datetime,
) -> list[dict[str, Any]]:
    """The live thesis reviews that bind this profile's episode of a ticker, newest first.

    Two profiles can open an episode at the same instant and so share its name, which therefore
    can't say whose a review is. An agent's review binds the profile its run executed for, read
    from its attempt's run or else its reasoning run and that run's bound snapshot, and only the
    episode it names; links that disagree bind nothing. An operator's review has no profile: it
    binds every profile that held the ticker when it was made, whatever episode it was saved
    under.
    """
    opened_at = episode_id.split(":", 3)[3]
    attached = []
    for (
        saved_episode,
        record_json,
        attempt_link,
        attempt_profile,
        run_link,
        run_profile,
    ) in conn.execute(
        "SELECT t.episode_id, t.record_json, "
        "json_extract(t.record_json, '$.runtime_attempt_id'), "
        "(SELECT rr.execution_profile_id FROM runtime_attempts a JOIN runtime_runs rr "
        "ON rr.run_id=a.run_id WHERE a.attempt_id="
        "json_extract(t.record_json, '$.runtime_attempt_id')), "
        "json_extract(t.record_json, '$.reasoning_run_id'), "
        "(SELECT r.execution_profile_id FROM reasoning_runs r JOIN live_portfolio_snapshots s "
        "ON s.portfolio_snapshot_id=r.portfolio_snapshot_id WHERE r.reasoning_run_id="
        "json_extract(t.record_json, '$.reasoning_run_id') "
        "AND s.execution_profile_id=r.execution_profile_id) "
        "FROM thesis_reviews t WHERE t.mode='live' AND t.account_id=? "
        "AND json_extract(t.record_json, '$.ticker')=? "
        "AND julianday(t.reviewed_at)>=julianday(?) AND julianday(t.reviewed_at)<=julianday(?) "
        "ORDER BY julianday(t.reviewed_at) DESC",
        (account_id, ticker, opened_at, as_of.isoformat()),
    ):
        record = json.loads(record_json)
        if record["author"] != "operator":
            profiles = {
                profile
                for link, profile in ((attempt_link, attempt_profile), (run_link, run_profile))
                if link is not None
            }
            if saved_episode != episode_id or profiles != {execution_profile_id}:
                continue
        attached.append(record)
    return attached


def thesis_prices(
    conn: sqlite3.Connection,
    account_id: str,
    execution_profile_id: str,
    ticker: str,
    episode_id: str,
    as_of: datetime,
) -> dict[str, Any] | None:
    """A holding's current realization range and invalidation price, and when they were set.

    The latest statement wins: a thesis review of this episode, or a BUY or ADD of the ticker
    with a fill recorded by ``as_of``. A partial fill counts: it opened or added to the
    position all the same. The fill decides the episode: the buy that opened this one filled
    after the last snapshot before it, which didn't hold the ticker, and no outright sale (a
    SELL to zero) filled between that fill and the episode's opening. Whether
    that statement was approved for publication rides along, so a public page can hold back a
    withheld range without falling back to an older approved one.
    """
    opened_at = episode_id.split(":", 3)[3]
    statements = [
        (
            datetime.fromisoformat(review["reviewed_at"]),
            review,
            bool(review.get("approved_for_publication")),
        )
        for review in attached_reviews(
            conn, account_id, execution_profile_id, ticker, episode_id, as_of
        )
        if review.get("realization_price_low") is not None
    ] + [
        (
            datetime.fromisoformat(created_at),
            record,
            bool((record.get("public_narrative") or {}).get("approved_for_publication")),
        )
        for record, created_at in (
            (json.loads(record_json), created_at)
            for record_json, created_at in conn.execute(
                "SELECT d.record_json, o.created_at FROM decision_records d JOIN order_intents o "
                "ON o.decision_id=d.decision_id WHERE o.execution_mode='LIVE' "
                "AND o.execution_profile_id=? AND o.ticker=? AND d.decision IN ('BUY', 'ADD') "
                "AND julianday(o.created_at)<=julianday(?) "
                "AND json_extract(d.record_json, '$.realization_price_low') IS NOT NULL "
                "AND EXISTS (SELECT 1 FROM broker_execution_events e "
                "WHERE e.order_intent_id=o.order_intent_id "
                "AND e.status IN ('FILLED', 'PARTIALLY_FILLED') "
                "AND julianday(e.occurred_at)<=julianday(?) "
                "AND julianday(e.occurred_at)>COALESCE(julianday((SELECT MAX(captured_at) "
                "FROM live_portfolio_snapshots WHERE execution_profile_id=o.execution_profile_id "
                "AND captured_at<?)), 0) "
                "AND NOT EXISTS (SELECT 1 FROM order_intents x JOIN decision_records xd "
                "ON xd.decision_id=x.decision_id JOIN broker_execution_events xe "
                "ON xe.order_intent_id=x.order_intent_id WHERE x.execution_mode='LIVE' "
                "AND x.execution_profile_id=o.execution_profile_id AND x.ticker=o.ticker "
                "AND xd.decision='SELL' AND xe.status='FILLED' "
                "AND json_extract(xd.record_json, '$.final_target_weight')=0 "
                "AND julianday(xe.occurred_at)>julianday(e.occurred_at) "
                "AND julianday(xe.occurred_at)<=julianday(?) "
                "AND julianday(xe.occurred_at)<=julianday(?))) "
                "ORDER BY julianday(o.created_at) DESC",
                (
                    execution_profile_id,
                    ticker,
                    as_of.isoformat(),
                    as_of.isoformat(),
                    opened_at,
                    opened_at,
                    as_of.isoformat(),
                ),
            )
        )
    ]
    if not statements:
        return None
    statements.sort(key=lambda item: item[0], reverse=True)
    set_at, statement, approved = statements[0]
    # A boundary restated unchanged is as old as the statement that first set it, so a sale
    # made since then still answers its breach.
    bound_set_at = {}
    for field in PRICE_FIELDS:
        established = set_at
        for earlier, record, _ in statements[1:]:
            if record.get(field) != statement.get(field):
                break
            established = earlier
        bound_set_at[field] = established.isoformat()
    return {
        **{field: statement.get(field) for field in STATEMENT_FIELDS},
        "set_at": set_at.isoformat(),
        "bound_set_at": bound_set_at,
        "approved_for_publication": approved,
    }


def reward_to_risk(
    stated: dict[str, Any] | None, price: float | None
) -> tuple[float | None, float | None, float | None]:
    """Upside to fully priced and downside to invalidation, in percent, and their ratio.

    A holding already at or below its invalidation price ranks below every other.
    """
    if stated is None or not price:
        return None, None, None
    upside = (stated["realization_price_low"] / price - 1) * 100
    if stated["invalidation_price"] is None:
        return upside, None, None
    downside = (1 - stated["invalidation_price"] / price) * 100
    return upside, downside, upside / downside if downside > 0 else float("-inf")


def _stretch_start(
    history: list[tuple[datetime, float]], after: datetime, *, limit: float, above: bool
) -> datetime | None:
    """When the latest unbroken stretch at or past a limit began, if the last value is there."""
    start = None
    for at, value in history:
        if at < after:
            continue
        if not (value >= limit if above else value <= limit):
            start = None
        elif start is None:
            start = at
    return start


def _sold_since(
    conn: sqlite3.Connection,
    execution_profile_id: str,
    ticker: str,
    since: str,
    until: datetime,
    session_open: datetime,
    *,
    outright: bool = False,
) -> str | None:
    """The intent of a sale made between ``since`` and ``until`` that answers an obligation, as
    of ``until``.

    A sale counts while it is known to be able to fill: open at the broker, or not yet
    attempted in the session it was decided in (maintainer decisions 9 and 12). A failed,
    canceled or expired one doesn't, nor one whose submission was never reported. One that has
    filled answers an obligation that arose before it, but not, through the ``outright``
    exception, a crossing that came after it.
    """
    # A sale still working is preferred to one that filled, so that it is the answer a further
    # sale is judged redundant against.
    row = conn.execute(
        "SELECT intent_id FROM (SELECT o.order_intent_id AS intent_id, o.created_at, "
        "COALESCE((SELECT e.status FROM broker_execution_events e "
        "WHERE e.order_intent_id=o.order_intent_id AND julianday(e.occurred_at)<=julianday(?) "
        "ORDER BY julianday(e.occurred_at) DESC, e.rowid DESC LIMIT 1), "
        "CASE WHEN EXISTS (SELECT 1 FROM broker_execution_records r "
        "WHERE r.order_intent_id=o.order_intent_id "
        "AND julianday(r.submitted_at)<=julianday(?)) THEN 'UNKNOWN' "
        "WHEN julianday(o.created_at)>=julianday(?) THEN 'PENDING' END) AS status "
        "FROM order_intents o LEFT JOIN decision_records d "
        "ON d.decision_id=o.decision_id WHERE o.execution_mode='LIVE' "
        "AND o.execution_profile_id=? AND o.ticker=? AND o.side='SELL' "
        "AND (? OR (d.decision='SELL' "
        "AND json_extract(d.record_json, '$.final_target_weight')=0)) "
        "AND julianday(o.created_at)>=julianday(?) AND julianday(o.created_at)<=julianday(?)) "
        "WHERE status IN ('PENDING', 'SUBMITTED', 'PARTIALLY_FILLED', ?) "
        "ORDER BY status='FILLED', julianday(created_at), intent_id LIMIT 1",
        (
            until.isoformat(),
            until.isoformat(),
            session_open.isoformat(),
            execution_profile_id,
            ticker,
            not outright,
            since,
            until.isoformat(),
            "PENDING" if outright else "FILLED",
        ),
    ).fetchone()
    return str(row[0]) if row else None


def latest_review_point(moment: datetime) -> datetime:
    local = moment.astimezone(NEW_YORK)
    for days_back in range(8):
        day = local.date() - timedelta(days=days_back)
        for weekday, at in REVIEW_POINTS:
            point = datetime.combine(day, at, NEW_YORK)
            if day.weekday() == weekday and point <= local:
                return point
    raise AssertionError("every week has a review point")


def holdings_due(
    conn: sqlite3.Connection,
    snapshot: LivePortfolioSnapshot,
    prepared_at: datetime,
    *,
    crisis: bool = False,
    answers: dict[tuple[str, str], str] | None = None,
) -> list[dict[str, Any]]:
    """Name every holding a review prepared at this instant must answer for, and why.

    A significant holding is due at each review point unless a review recorded after, or in the
    12 hours before, that point covers its episode; a missed point carries to the next review
    that runs. A price move,
    volume spike, reported earnings or a first close below 15% under cost since its last review
    also makes it due. X headlines bearing on it since then are listed for the review to triage
    instead: only the agent, holding the thesis, can judge whether one could change it. For three
    days after a review that a trigger caused, neither the schedule nor another trigger makes it
    due and no headline is listed, unless the price has moved 5% from where the last review saw
    it. Falling 40% under cost, or an invalidated verdict with no sale
    since, makes it due regardless. A holding is returned when it is due or has headlines to
    triage.
    """
    account_id = snapshot.broker_account_fingerprint
    point = latest_review_point(prepared_at)
    session_day = prepared_at.astimezone(NEW_YORK).date()
    session_open = datetime.combine(session_day, time(9, 30), NEW_YORK)
    returns: dict[str, list[tuple[datetime, float]]] = {}
    prices: dict[str, list[tuple[datetime, float]]] = {}
    # One pass over the account's snapshot history yields both the episodes, opened as
    # live_holding_episodes opens them, and the price and return series.
    opened: dict[str, datetime] = {}
    for captured_at, positions, reported in conn.execute(
        "SELECT json_extract(snapshot_json, '$.captured_at'), "
        "json_extract(snapshot_json, '$.positions'), "
        "json_extract(snapshot_json, '$.reporting.positions') FROM live_portfolio_snapshots "
        "WHERE json_extract(snapshot_json, '$.broker_account_fingerprint')=? "
        "AND execution_profile_id=? "
        "AND julianday(captured_at)<=julianday(?) ORDER BY julianday(captured_at)",
        (account_id, snapshot.execution_profile_id, snapshot.captured_at.isoformat()),
    ):
        captured = datetime.fromisoformat(captured_at)
        opened = {
            position["ticker"]: opened.get(position["ticker"], captured)
            for position in json.loads(positions)
            if position["market_value"] > 0
        }
        for held in json.loads(reported) if reported else []:
            held_price = Decimal(held["price"]) if held.get("price") is not None else None
            held_cost = (
                Decimal(held["average_cost"]) if held.get("average_cost") is not None else None
            )
            if held_price is not None:
                prices.setdefault(held["ticker"], []).append((captured, float(held_price)))
            if held_cost and held_price is not None:
                returns.setdefault(held["ticker"], []).append(
                    (captured, float(held_price / held_cost - 1) * 100)
                )
    due = []
    for position in snapshot.positions:
        # A line the broker still lists at no value isn't a holding to review.
        if position.market_value <= 0:
            continue
        ticker = position.ticker
        opened_at = opened[ticker]
        episode = {
            "episode_id": f"live:{account_id}:{ticker}:{opened_at.isoformat()}",
            "ticker": ticker,
            "opened_at": opened_at.isoformat(),
        }
        reviews = attached_reviews(
            conn,
            account_id,
            snapshot.execution_profile_id,
            ticker,
            episode["episode_id"],
            prepared_at,
        )
        last_reviewed = datetime.fromisoformat(reviews[0]["reviewed_at"]) if reviews else None
        since = last_reviewed or opened_at
        reasons = []
        if position.market_value / snapshot.account_equity >= SIGNIFICANT_WEIGHT and (
            last_reviewed is None or last_reviewed < point - REVIEW_POINT_GRACE
        ):
            reasons.append("scheduled_review")
        for trigger_type, fired_on in conn.execute(
            "SELECT DISTINCT trigger_type, fired_at FROM trigger_events WHERE subject=? "
            "AND trigger_type IN ('price_move', 'volume_spike') ORDER BY trigger_type",
            (ticker,),
        ):
            # A trigger dated for a session reflects that session's close.
            close = datetime.combine(datetime.fromisoformat(fired_on).date(), time(16), NEW_YORK)
            if since < close <= prepared_at and trigger_type not in reasons:
                reasons.append(trigger_type)
        # A confirmed date the agent read from a source outranks a feed estimate within a month.
        # A report counts once it can have happened: a confirmed date at that day's open, as
        # companies report before it, any other at the end of its day, as it may come after the
        # close. Any review of the holding from then on has seen it.
        reported = [
            datetime.combine(event_date, time(9, 30), NEW_YORK)
            if label == "confirmed"
            else datetime.combine(event_date + timedelta(days=1), time(), NEW_YORK)
            for event_date, label in (
                (datetime.fromisoformat(row[0]).date(), row[1])
                for row in conn.execute(
                    "SELECT event_date, label FROM calendar_events e "
                    "WHERE event_type='earnings' AND ticker=? AND event_date>=? "
                    "AND event_date<=? AND (source='agent' OR NOT EXISTS ("
                    "SELECT 1 FROM calendar_events a WHERE a.event_type='earnings' "
                    "AND a.ticker=e.ticker AND a.source='agent' AND a.label='confirmed' "
                    "AND abs(julianday(a.event_date)-julianday(e.event_date))<=30))",
                    (
                        ticker,
                        (since.astimezone(NEW_YORK).date() - timedelta(days=1)).isoformat(),
                        session_day.isoformat(),
                    ),
                )
            )
        ]
        if any(since < at <= prepared_at for at in reported):
            reasons.append("earnings_reported")
        # The digester tags each post with the tickers it bears on, named or implied. Posts
        # routed before tagging existed only match on the symbol itself.
        mention = re.compile(rf"(?<![A-Za-z0-9])\$?{re.escape(ticker)}(?![A-Za-z0-9])")
        headlines = [
            {
                "post_id": post_id,
                "handle": handle,
                "url": url,
                "text": text,
                "digest_reason": reason,
            }
            for post_id, handle, url, text, reason, tickers in conn.execute(
                "SELECT p.post_id, p.handle, p.url, p.text, r.reason, r.tickers "
                "FROM x_route_decisions r JOIN x_posts p ON p.post_id=r.post_id "
                "WHERE r.rank='headline' AND julianday(r.decided_at)>julianday(?) "
                "AND julianday(r.decided_at)<=julianday(?) AND NOT EXISTS ("
                "SELECT 1 FROM x_triage t WHERE t.post_id=r.post_id AND t.ticker=? "
                "AND t.account_id=?) ORDER BY julianday(r.decided_at) DESC",
                (since.isoformat(), prepared_at.isoformat(), ticker, account_id),
            )
            if ticker in json.loads(tickers) or mention.search(text) or mention.search(reason)
        ][: CRISIS_HEADLINES_TO_TRIAGE if crisis else MAX_HEADLINES_TO_TRIAGE]
        for threshold, reason in (
            (DRAWDOWN_TRIGGER_PERCENT, "down_15_percent_from_cost"),
            (MANDATORY_REVIEW_RETURN_PERCENT, "down_40_percent_from_cost"),
        ):
            crossed = _stretch_start(
                returns.get(ticker, []), opened_at, limit=threshold, above=False
            )
            if crossed is not None and since < crossed:
                reasons.append(reason)
        stated = thesis_prices(
            conn,
            account_id,
            snapshot.execution_profile_id,
            ticker,
            episode["episode_id"],
            prepared_at,
        )
        history = prices.get(ticker, [])
        # A 5% move from the last close counts the same day, from snapshots, rather than only once
        # the day's bar closes.
        prior_close = conn.execute(
            "SELECT close FROM daily_prices WHERE ticker=? AND bar_date<? "
            "ORDER BY bar_date DESC LIMIT 1",
            (ticker, session_day.isoformat()),
        ).fetchone()
        if prior_close and "price_move" not in reasons:
            today = [
                (at, (price / prior_close[0] - 1) * 100)
                for at, price in history
                if at >= session_open
            ]
            for limit, above in ((PRICE_MOVE_PERCENT, True), (-PRICE_MOVE_PERCENT, False)):
                moved = _stretch_start(today, session_open, limit=limit, above=above)
                if moved is not None and since < moved:
                    reasons.append("price_move")
                    break
        # Holdings bought before ranges existed have none until a review states one.
        if stated is None:
            reasons.append("range_missing")
        if stated is not None and history:
            reached = _stretch_start(
                history, opened_at, limit=stated["realization_price_low"], above=True
            )
            if reached is not None and since < reached:
                reasons.append("realization_reached")
            # Only a sale since the price crossed the line answers it, or an outright sale
            # since the range was set: a trim made before the breach answered something else.
            for limit, above, reason in (
                (stated["realization_price_high"], True, "above_realization_range"),
                (stated["invalidation_price"], False, "below_invalidation_price"),
            ):
                if limit is None:
                    continue
                # A boundary breaches from when it was stated, never earlier, and a sale made
                # before this episode opened answers nothing in it.
                set_at = max(
                    opened_at,
                    datetime.fromisoformat(
                        stated["bound_set_at"][
                            "realization_price_high" if above else "invalidation_price"
                        ]
                    ),
                )
                breached = _stretch_start(history, set_at, limit=limit, above=above)
                if breached is None:
                    continue
                answer = _sold_since(
                    conn,
                    snapshot.execution_profile_id,
                    ticker,
                    breached.isoformat(),
                    prepared_at,
                    session_open,
                ) or _sold_since(
                    conn,
                    snapshot.execution_profile_id,
                    ticker,
                    set_at.isoformat(),
                    prepared_at,
                    session_open,
                    outright=True,
                )
                if answer is None:
                    reasons.append(reason)
                elif answers is not None:
                    answers[(ticker, reason)] = answer
        # A thesis judged invalidated owes its exit until a sale answers it; a later intact
        # verdict doesn't lift that.
        invalidated = next((review for review in reviews if review["state"] == "invalidated"), None)
        if invalidated is not None:
            answer = _sold_since(
                conn,
                snapshot.execution_profile_id,
                ticker,
                invalidated["reviewed_at"],
                prepared_at,
                session_open,
            )
            if answer is None:
                reasons.append("invalidated_without_exit")
            elif answers is not None:
                answers[(ticker, "invalidated_without_exit")] = answer
        triggered = next(
            (
                datetime.fromisoformat(review["reviewed_at"])
                for review in reviews
                if TRIGGER_REASONS.intersection(review.get("review_reasons", []))
            ),
            None,
        )
        if triggered is not None and prepared_at < triggered + TRIGGER_COOLDOWN:
            reasons = [reason for reason in reasons if reason in MANDATORY_REASONS]
            # The cooldown stops one move from calling a review again, not a new move: 5% more
            # from the price the last review saw breaks it.
            at_review = [price for at, price in history if last_reviewed and at <= last_reviewed]
            if at_review and abs(history[-1][1] / at_review[-1] - 1) * 100 >= PRICE_MOVE_PERCENT:
                reasons.append("moved_since_review")
            else:
                headlines = []
        if reasons or headlines:
            due.append(
                {
                    **episode,
                    "last_reviewed_at": last_reviewed.isoformat() if last_reviewed else None,
                    "reasons": reasons,
                    "x_headlines": headlines,
                }
            )
    return due
