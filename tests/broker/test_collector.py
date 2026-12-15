import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from app.broker.collector import (
    AccountObservation,
    QuoteObservation,
    collect_preflight,
    collect_snapshot,
    snapshot_prompt,
)
from app.schemas.live_execution import ExecutionProfile
from app.storage.database import connect
from app.storage.records import get_live_portfolio_snapshot

FINGERPRINT = "f00dfeedcafe0001"


def _profile() -> ExecutionProfile:
    return ExecutionProfile(
        execution_profile_id="codex",
        agent_provider="CODEX",
        account_alias="codex-agentic",
        broker_account_fingerprint=FINGERPRINT,
        enabled=True,
        max_order_notional=20,
        max_quote_age_seconds=60,
        max_spread_bps=50,
    )


def _session(payload: dict[str, Any], seen: dict[str, Any]) -> Any:
    def session(prompt: str, *, schema: Any, **kwargs: Any) -> Any:
        seen["prompt"] = prompt
        seen["schema"] = schema
        seen["kwargs"] = kwargs
        return schema.model_validate(payload)

    return session


def test_a_held_position_quoted_during_the_session_does_not_break_the_valuation(
    tmp_path: Path,
) -> None:
    # Regression, 2026-09-11: the first real holding made every snapshot fail because the
    # observation was stamped when the session started, before the broker quoted the position.
    conn = connect(tmp_path / "boustrategy.db")
    started = datetime.now(UTC)
    # The broker quotes the holding while the session runs, after it started.
    quoted = started + timedelta(seconds=2)

    def session(prompt: str, *, schema: Any, **kwargs: Any) -> Any:
        return schema.model_validate(
            {
                "broker_account_fingerprint": FINGERPRINT,
                "account_number_last4": "0001",
                "account_equity": 100.0,
                "buying_power": 80.0,
                "cash": 80.0,
                "positions": [
                    {
                        "ticker": "NVDA",
                        "market_value": 20.0,
                        "quantity": 0.1,
                        "average_cost": 200.0,
                        "price": 200.0,
                        "quote_at": quoted.isoformat(),
                    }
                ],
                "broker_reported_at": "",
            }
        )

    snapshot = collect_snapshot(conn, _profile(), session=session, codex_home=tmp_path)

    assert snapshot.collector_model == "gpt-5.6-luna"
    reporting = snapshot.reporting
    assert reporting is not None
    assert snapshot.captured_at >= started
    assert snapshot.captured_at == reporting.occurred_at
    assert [p.price_quality for p in reporting.positions or []] == ["current"]
    assert all(
        p.quote_at is not None and p.quote_at <= snapshot.captured_at
        for p in reporting.positions or []
    )
    conn.close()


def test_collect_snapshot_saves_fingerprint_checked_snapshot_with_themes(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    for decision_id, created_at, decision, theme, mode, approved in (
        ("bought", "2026-09-01", "BUY", "ai_semiconductors", "LIVE", True),
        ("paper", "2026-09-02", "WATCHLIST", "paper_theme", "PAPER", True),
        ("rejected", "2026-09-03", "ADD", "rejected_theme", "LIVE", False),
    ):
        conn.execute(
            "INSERT INTO decision_records (decision_id, created_at, ticker, decision, record_json) "
            "VALUES (?, ?, 'NVDA', ?, ?)",
            (
                decision_id,
                f"{created_at}T00:00:00+00:00",
                decision,
                json.dumps({"primary_theme_id": theme}),
            ),
        )
        conn.execute(
            "INSERT INTO policy_evaluations VALUES (?, ?, 'test', ?)",
            (
                decision_id,
                f"{created_at}T00:00:00+00:00",
                json.dumps(
                    {"approved": approved, "execution_mode": mode, "execution_profile_id": "codex"}
                ),
            ),
        )
    conn.commit()
    seen: dict[str, Any] = {}
    now = datetime(2026, 9, 10, 22, 5, tzinfo=UTC)
    payload = {
        "broker_account_fingerprint": FINGERPRINT,
        "account_number_last4": "0001",
        "account_equity": 118.5,
        "buying_power": 80.25,
        "cash": 80.25,
        "positions": [
            {
                "ticker": "NVDA",
                "market_value": 38.25,
                "quantity": 0.2,
                "average_cost": 180.0,
                "price": 191.25,
                "quote_at": "2026-09-10T18:04:00+00:00",
            },
            {"ticker": "TSM", "market_value": 0.0, "quantity": 0.0},
        ],
        "broker_reported_at": "",
    }

    snapshot = collect_snapshot(
        conn,
        _profile(),
        now=now,
        session=_session(payload, seen),
        codex_home=tmp_path,
        log_dir=tmp_path / "logs",
    )

    stored = get_live_portfolio_snapshot(conn, snapshot.portfolio_snapshot_id)
    assert stored == snapshot
    assert snapshot.portfolio_snapshot_id == "snap_codex_20260910T220500000000Z"
    assert snapshot.captured_at == now and snapshot.account_equity == 118.5
    assert [(p.ticker, p.market_value, p.primary_theme_id) for p in snapshot.positions] == [
        ("NVDA", 38.25, "ai_semiconductors")
    ]
    reporting = snapshot.reporting
    assert reporting is not None
    assert reporting.complete is True
    assert reporting.cash == Decimal("80.25") and reporting.equity == Decimal("118.50")
    assert [
        (p.ticker, str(p.market_value), p.price_quality) for p in reporting.positions or []
    ] == [("NVDA", "38.25", "current")]
    assert seen["schema"] is AccountObservation
    assert FINGERPRINT in seen["prompt"] and "Never print a full account number" in seen["prompt"]
    assert str(seen["kwargs"]["log_path"]).endswith("snapshot-codex-20260910T220500000000Z.log")
    conn.close()


def test_collect_snapshot_rejects_other_accounts_and_unknown_theme_defaults(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    other = {
        "broker_account_fingerprint": "deadbeefcafebabe",
        "account_number_last4": "0000",
        "account_equity": 1000.0,
        "buying_power": 500.0,
        "positions": [],
        "broker_reported_at": "",
    }

    with pytest.raises(ValueError, match="collector_account_mismatch"):
        collect_snapshot(conn, _profile(), session=_session(other, {}), codex_home=tmp_path)
    assert conn.execute("SELECT COUNT(*) FROM live_portfolio_snapshots").fetchone()[0] == 0

    unknown = {
        **other,
        "broker_account_fingerprint": FINGERPRINT,
        "positions": [{"ticker": "AAPL", "market_value": 10.0, "quantity": 0.05}],
    }
    snapshot = collect_snapshot(
        conn, _profile(), session=_session(unknown, {}), codex_home=tmp_path
    )
    assert snapshot.positions[0].primary_theme_id == "unclassified"
    conn.close()


def test_collect_preflight_maps_quote_observation(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}
    payload = {
        "broker_account_fingerprint": FINGERPRINT,
        "ticker": "nvda",
        "bid": 181.10,
        "ask": 181.16,
        "quote_at": "2026-09-10T13:31:05-04:00",
        "tradable": True,
        "fractionable": True,
        "regular_market_hours": True,
        "account_equity": 100.0,
        "buying_power": 100.0,
        "current_position_value": 0.0,
    }

    preflight = collect_preflight(
        _profile(), "NVDA", session=_session(payload, seen), codex_home=tmp_path
    )

    assert preflight.ticker == "NVDA" and preflight.bid == 181.10 and preflight.ask == 181.16
    assert preflight.quote_at.isoformat() == "2026-09-10T13:31:05-04:00"
    assert preflight.broker_account_fingerprint == FINGERPRINT
    assert seen["schema"] is QuoteObservation
    with pytest.raises(ValueError, match="collector_ticker_mismatch"):
        collect_preflight(_profile(), "TSM", session=_session(payload, {}), codex_home=tmp_path)


def test_snapshot_prompt_forbids_order_tools() -> None:
    prompt = snapshot_prompt(_profile())

    assert "Never call any tool that reviews, places, modifies or cancels an order" in prompt
    assert "get_portfolio" in prompt and "get_equity_positions" in prompt


def test_valuation_is_incomplete_when_a_quote_or_cash_is_missing(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    unpriced = {
        "broker_account_fingerprint": FINGERPRINT,
        "account_number_last4": "0001",
        "account_equity": 118.5,
        "buying_power": 80.25,
        "cash": 80.25,
        "positions": [{"ticker": "NVDA", "market_value": 38.25, "quantity": 0.2}],
        "broker_reported_at": None,
    }

    snapshot = collect_snapshot(
        conn, _profile(), session=_session(unpriced, {}), codex_home=tmp_path
    )

    reporting = snapshot.reporting
    assert reporting is not None
    assert reporting.complete is False
    assert reporting.positions is not None
    assert reporting.positions[0].price_quality == "missing"
    conn.close()


def test_valuation_with_cent_rounding_across_holdings_is_complete(tmp_path: Path) -> None:
    # Regression, 2026-09-15: four holdings rounded to the cent missed broker equity by $0.01,
    # so most valuations were marked incomplete and the public allocation disappeared.
    conn = connect(tmp_path / "boustrategy.db")
    holdings = [
        ("NVDA", 0.091571, 211.87, 19.40),
        ("MU", 0.015901, 929.8, 14.78),
        ("AVGO", 0.028689, 341.145, 9.79),
        ("ETN", 0.037911, 392.93, 14.90),
    ]

    def payload(equity: float, quoted: datetime) -> dict[str, Any]:
        return {
            "broker_account_fingerprint": FINGERPRINT,
            "account_number_last4": "0001",
            "account_equity": equity,
            "buying_power": 40.37,
            "cash": 40.37,
            "positions": [
                {
                    "ticker": ticker,
                    "market_value": value,
                    "quantity": quantity,
                    "average_cost": price,
                    "price": price,
                    "quote_at": quoted.isoformat(),
                }
                for ticker, quantity, price, value in holdings
            ],
            "broker_reported_at": None,
        }

    first = datetime(2026, 9, 15, 14, 52, 43, tzinfo=UTC)
    later = first + timedelta(minutes=15)
    rounded = collect_snapshot(
        conn,
        _profile(),
        now=first,
        session=_session(payload(99.23, first - timedelta(seconds=13)), {}),
        codex_home=tmp_path,
    )
    drifted = collect_snapshot(
        conn,
        _profile(),
        now=later,
        session=_session(payload(99.30, later - timedelta(seconds=13)), {}),
        codex_home=tmp_path,
    )

    assert rounded.reporting is not None and rounded.reporting.complete is True
    assert drifted.reporting is not None and drifted.reporting.complete is False
    assert [p.price_quality for p in drifted.reporting.positions or []] == ["current"] * 4
    conn.close()


def test_valuation_after_the_close_is_recorded_as_a_session_close(tmp_path: Path) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    payload = {
        "broker_account_fingerprint": FINGERPRINT,
        "account_number_last4": "0001",
        "account_equity": 100.0,
        "buying_power": 100.0,
        "cash": 100.0,
        "positions": [],
        "broker_reported_at": None,
    }

    snapshot = collect_snapshot(
        conn,
        _profile(),
        now=datetime(2026, 9, 10, 22, 10, tzinfo=UTC),
        session=_session(payload, {}),
        codex_home=tmp_path,
    )

    reporting = snapshot.reporting
    assert reporting is not None
    assert reporting.phase == "session_close"
    assert reporting.session_date is not None and reporting.session_date.isoformat() == "2026-09-10"
    assert reporting.previous_session_date is not None
    assert reporting.complete is True
    conn.close()


def test_the_first_covered_sessions_close_is_recorded_without_a_previous_session(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    payload = {
        "broker_account_fingerprint": FINGERPRINT,
        "account_number_last4": "0001",
        "account_equity": 100.0,
        "buying_power": 100.0,
        "cash": 100.0,
        "positions": [],
        "broker_reported_at": None,
    }

    snapshot = collect_snapshot(
        conn,
        _profile(),
        now=datetime(2026, 1, 2, 21, 10, tzinfo=UTC),
        session=_session(payload, {}),
        codex_home=tmp_path,
    )

    reporting = snapshot.reporting
    assert reporting is not None
    assert reporting.phase == "session_close"
    assert reporting.session_date == date(2026, 1, 2)
    assert reporting.previous_session_date is None
    conn.close()


def test_a_stalled_account_read_is_tried_once_more_then_given_up(tmp_path: Path) -> None:
    from app.broker.session import BrokerSessionFailure

    conn = connect(tmp_path / "boustrategy.db")
    payload = {
        "broker_account_fingerprint": FINGERPRINT,
        "account_number_last4": "0001",
        "account_equity": 100.0,
        "buying_power": 100.0,
        "cash": 100.0,
        "positions": [],
        "broker_reported_at": "",
    }
    logs: list[str] = []
    replies: list[Any] = [BrokerSessionFailure("session_timeout"), payload]

    def stalls_once(prompt: str, *, schema: Any, **kwargs: Any) -> Any:
        logs.append(kwargs["log_path"].name)
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return schema.model_validate(reply)

    def always_stalls(prompt: str, *, schema: Any, **kwargs: Any) -> Any:
        raise BrokerSessionFailure("session_timeout")

    now = datetime(2026, 10, 6, 13, 40, 15, tzinfo=UTC)
    snapshot = collect_snapshot(
        conn, _profile(), now=now, session=stalls_once, codex_home=tmp_path, log_dir=tmp_path
    )

    assert snapshot.account_equity == 100.0
    assert logs == [
        "snapshot-codex-20261006T134015000000Z.log",
        "snapshot-codex-20261006T134015000000Z-retry.log",
    ]
    with pytest.raises(BrokerSessionFailure, match="session_timeout"):
        collect_snapshot(conn, _profile(), now=now, session=always_stalls, codex_home=tmp_path)
    conn.close()


@pytest.mark.parametrize(
    ("now", "quote_at", "quality"),
    [
        (datetime(2026, 9, 10, 15, 0, tzinfo=UTC), "2026-09-10T14:59:30+00:00", "current"),
        (datetime(2026, 9, 10, 15, 0, tzinfo=UTC), "2026-09-10T14:50:00+00:00", "missing"),
        (datetime(2026, 9, 10, 15, 0, tzinfo=UTC), "2026-09-10T15:10:00+00:00", "missing"),
        (datetime(2026, 9, 10, 20, 1, tzinfo=UTC), "2026-09-09T13:30:00+00:00", "missing"),
        (datetime(2026, 9, 10, 20, 1, tzinfo=UTC), "2026-09-10T14:00:00+00:00", "current"),
        (datetime(2026, 11, 27, 18, 5, tzinfo=UTC), "2026-11-27T17:59:00+00:00", "current"),
        (datetime(2026, 11, 27, 18, 5, tzinfo=UTC), "2026-11-25T20:00:00+00:00", "missing"),
        (datetime(2026, 9, 12, 15, 0, tzinfo=UTC), "2026-09-11T20:00:00+00:00", "current"),
        (datetime(2026, 9, 12, 15, 0, tzinfo=UTC), "2026-09-10T19:00:00+00:00", "missing"),
        (datetime(2026, 9, 11, 12, 0, tzinfo=UTC), "2026-09-10T19:59:00+00:00", "current"),
        (datetime(2026, 9, 11, 12, 0, tzinfo=UTC), "2026-09-09T19:59:00+00:00", "missing"),
    ],
)
def test_a_stale_or_future_quote_does_not_value_a_holding_as_current(
    tmp_path: Path, now: datetime, quote_at: str, quality: str
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    payload = {
        "broker_account_fingerprint": FINGERPRINT,
        "account_number_last4": "0001",
        "account_equity": 118.5,
        "buying_power": 80.25,
        "cash": 80.25,
        "positions": [
            {
                "ticker": "NVDA",
                "market_value": 38.25,
                "quantity": 0.2,
                "average_cost": 180.0,
                "price": 191.25,
                "quote_at": quote_at,
            }
        ],
        "broker_reported_at": "",
    }

    snapshot = collect_snapshot(
        conn, _profile(), now=now, session=_session(payload, {}), codex_home=tmp_path
    )

    assert snapshot.reporting is not None
    assert [p.price_quality for p in snapshot.reporting.positions or []] == [quality]
    conn.close()


def test_future_quotes_are_judged_against_one_clock_and_never_follow_the_snapshot(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    now = datetime(2026, 9, 10, 15, 0, tzinfo=UTC)
    held = {"market_value": 38.25, "quantity": 0.2, "average_cost": 180.0, "price": 191.25}
    payload = {
        "broker_account_fingerprint": FINGERPRINT,
        "account_number_last4": "0001",
        "account_equity": 194.75,
        "buying_power": 80.0,
        "cash": 80.0,
        "positions": [
            {**held, "ticker": "NVDA", "quote_at": (now + timedelta(seconds=4)).isoformat()},
            {**held, "ticker": "AMD", "quote_at": (now + timedelta(seconds=8)).isoformat()},
            {**held, "ticker": "TSM", "quote_at": (now + timedelta(hours=1)).isoformat()},
        ],
        "broker_reported_at": "",
    }

    snapshot = collect_snapshot(
        conn, _profile(), now=now, session=_session(payload, {}), codex_home=tmp_path
    )

    assert snapshot.captured_at == now
    assert snapshot.reporting is not None
    assert [p.price_quality for p in snapshot.reporting.positions or []] == [
        "current",
        "missing",
        "missing",
    ]
    assert [p.quote_at for p in snapshot.reporting.positions or []] == [now, None, None]
    conn.close()


@pytest.mark.parametrize(
    "now",
    [
        datetime(2026, 9, 10, 13, 29, 58, tzinfo=UTC),
        datetime(2026, 9, 10, 19, 59, 58, tzinfo=UTC),
        datetime(2026, 11, 27, 17, 59, 58, tzinfo=UTC),
    ],
)
def test_an_early_broker_clock_cannot_move_a_snapshot_across_the_open_or_close(
    tmp_path: Path, now: datetime
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    held = {"market_value": 38.25, "quantity": 0.2, "average_cost": 180.0, "price": 191.25}
    payload = {
        "broker_account_fingerprint": FINGERPRINT,
        "account_number_last4": "0001",
        "account_equity": 156.5,
        "buying_power": 80.0,
        "cash": 80.0,
        "positions": [
            {**held, "ticker": "NVDA", "quote_at": (now + timedelta(seconds=4)).isoformat()},
            {**held, "ticker": "AMD", "quote_at": (now - timedelta(hours=15)).isoformat()},
        ],
        "broker_reported_at": "",
    }

    snapshot = collect_snapshot(
        conn, _profile(), now=now, session=_session(payload, {}), codex_home=tmp_path
    )

    assert snapshot.captured_at == now
    assert snapshot.reporting is not None
    assert snapshot.reporting.phase == "intraday"
    assert snapshot.reporting.session_date is None
    assert [p.quote_at for p in snapshot.reporting.positions or []][0] == now
    conn.close()


def test_an_in_session_snapshot_does_not_count_an_overnight_quote_as_current(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    now = datetime(2026, 9, 10, 13, 30, 2, tzinfo=UTC)
    payload = {
        "broker_account_fingerprint": FINGERPRINT,
        "account_number_last4": "0001",
        "account_equity": 118.25,
        "buying_power": 80.0,
        "cash": 80.0,
        "positions": [
            {
                "ticker": "AMD",
                "market_value": 38.25,
                "quantity": 0.2,
                "average_cost": 180.0,
                "price": 191.25,
                "quote_at": (now - timedelta(hours=15)).isoformat(),
            }
        ],
        "broker_reported_at": "",
    }

    snapshot = collect_snapshot(
        conn, _profile(), now=now, session=_session(payload, {}), codex_home=tmp_path
    )

    assert snapshot.reporting is not None
    assert [p.price_quality for p in snapshot.reporting.positions or []] == ["missing"]
    assert snapshot.reporting.complete is False
    conn.close()


@pytest.mark.parametrize("closed_first", [True, False])
def test_a_closed_line_does_not_lend_its_quote_to_a_held_line_of_the_same_ticker(
    tmp_path: Path, closed_first: bool
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    now = datetime(2026, 9, 10, 15, 0, tzinfo=UTC)
    closed = {
        "ticker": "NVDA",
        "market_value": 0.0,
        "quantity": 0.0,
        "average_cost": 180.0,
        "price": 191.25,
        "quote_at": now.isoformat(),
    }
    held = {
        "ticker": "NVDA",
        "market_value": 38.25,
        "quantity": 0.2,
        "average_cost": 180.0,
        "price": 191.25,
        "quote_at": (now - timedelta(hours=15)).isoformat(),
    }
    payload = {
        "broker_account_fingerprint": FINGERPRINT,
        "account_number_last4": "0001",
        "account_equity": 118.25,
        "buying_power": 80.0,
        "cash": 80.0,
        "positions": [closed, held] if closed_first else [held, closed],
        "broker_reported_at": "",
    }

    snapshot = collect_snapshot(
        conn, _profile(), now=now, session=_session(payload, {}), codex_home=tmp_path
    )

    assert snapshot.reporting is not None
    reported = snapshot.reporting.positions or []
    assert [(p.ticker, p.price_quality, p.quote_at) for p in reported] == [
        ("NVDA", "missing", None)
    ]
    assert snapshot.reporting.complete is False
    conn.close()


def test_before_the_calendar_covers_a_previous_session_an_empty_account_still_snapshots(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "boustrategy.db")
    now = datetime(2026, 1, 2, 13, 0, tzinfo=UTC)
    empty = {
        "broker_account_fingerprint": FINGERPRINT,
        "account_number_last4": "0001",
        "account_equity": 100.0,
        "buying_power": 100.0,
        "cash": 100.0,
        "positions": [],
        "broker_reported_at": "",
    }
    held = {
        **empty,
        "account_equity": 138.25,
        "positions": [
            {
                "ticker": "NVDA",
                "market_value": 38.25,
                "quantity": 0.2,
                "average_cost": 180.0,
                "price": 191.25,
                "quote_at": "2025-12-31T20:00:00+00:00",
            }
        ],
    }

    bare = collect_snapshot(
        conn, _profile(), now=now, session=_session(empty, {}), codex_home=tmp_path
    )
    holding = collect_snapshot(
        conn,
        _profile(),
        now=now + timedelta(minutes=1),
        session=_session(held, {}),
        codex_home=tmp_path,
    )

    assert bare.account_equity == 100.0
    assert holding.reporting is not None
    assert [p.price_quality for p in holding.reporting.positions or []] == ["missing"]
    conn.close()
