import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from app.broker.session import (
    BrokerSessionFailure,
    run_broker_session,
    run_in_job,
    strict_json_schema,
)

_SLEEPING_GRANDCHILD = (
    "import subprocess, sys; subprocess.run([sys.executable, '-c', 'import time; time.sleep(60)'])"
)


def _run_in_job(code: str, timeout: float) -> subprocess.CompletedProcess[bytes]:
    return run_in_job(
        [sys.executable, "-c", code],
        input=b"",
        timeout=timeout,
        env=dict(os.environ),
        cwd=".",
        creationflags=0,
    )


def test_a_session_runner_returns_its_output() -> None:
    completed = _run_in_job("import sys; sys.stdout.write('ok')", timeout=30)

    assert (completed.returncode, completed.stdout) == (0, b"ok")


def test_a_timed_out_session_ends_its_grandchildren_instead_of_hanging() -> None:
    # The grandchild holds the output pipes, as Codex does under codex.cmd.
    started = time.monotonic()

    with pytest.raises(subprocess.TimeoutExpired):
        _run_in_job(_SLEEPING_GRANDCHILD, timeout=2)

    assert time.monotonic() - started < 20


class Reply(BaseModel):
    answer: str
    count: int = 0


def _fake_run(payload: str | None, returncode: int = 0, *, seen: dict[str, Any]) -> Any:
    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        if payload is not None:
            Path(argv[argv.index("--output-last-message") + 1]).write_text(
                payload, encoding="utf-8"
            )
        return subprocess.CompletedProcess(argv, returncode, b"stdout", b"stderr")

    return run


def test_session_returns_validated_output_and_isolates_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("X_BEARER_TOKEN", "secret")
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    seen: dict[str, Any] = {}
    log = tmp_path / "session.log"

    reply = run_broker_session(
        "hello",
        schema=Reply,
        model="gpt-5.6-luna",
        codex_home=tmp_path / "home",
        run=_fake_run(json.dumps({"answer": "ok", "count": 2}), seen=seen),
        log_path=log,
    )

    argv = seen["argv"]
    env = seen["kwargs"]["env"]
    assert reply == Reply(answer="ok", count=2)
    assert argv[1:3] == ["exec", "--sandbox"] and argv[3] == "read-only"
    assert "mcp_servers.robinhood-trading.enabled=true" in argv
    assert "--ignore-user-config" not in argv
    assert env["CODEX_HOME"] == str(tmp_path / "home")
    assert "X_BEARER_TOKEN" not in env and "OPENAI_API_KEY" not in env
    assert seen["kwargs"]["input"] == b"hello"
    assert "stdout" in log.read_text(encoding="utf-8") and "exit 0" in log.read_text()
    schema = (
        json.loads(Path(argv[argv.index("--output-schema") + 1]).read_text())
        if Path(argv[argv.index("--output-schema") + 1]).exists()
        else strict_json_schema(Reply)
    )
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"answer", "count"}
    # A session that names no tools gets no approval overrides: order tools stay gated.
    assert not any("approval_mode" in part for part in argv)
    assert argv[-1] == "-"


def test_only_named_tools_are_approved_and_names_are_validated(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    run_broker_session(
        "execute",
        schema=Reply,
        model="gpt-5.6-sol",
        codex_home=tmp_path / "home",
        run=_fake_run(json.dumps({"answer": "ok"}), seen=seen),
        approved_tools=("review_equity_order", "place_equity_order"),
    )

    argv = seen["argv"]
    overrides = [argv[i + 1] for i, part in enumerate(argv) if part == "-c"]
    assert (
        "mcp_servers.robinhood-trading.tools.review_equity_order.approval_mode=approve" in overrides
    )
    assert (
        "mcp_servers.robinhood-trading.tools.place_equity_order.approval_mode=approve" in overrides
    )
    assert sum("approval_mode" in item for item in overrides) == 2
    assert argv[-1] == "-"
    with pytest.raises(ValueError, match="tool name"):
        run_broker_session(
            "x",
            schema=Reply,
            model="m",
            codex_home=tmp_path,
            run=_fake_run("{}", seen={}),
            approved_tools=("place_equity_order.approval_mode=approve -c x",),
        )


def test_executor_approves_exactly_review_and_place() -> None:
    from app.broker.executor import EXECUTION_TOOLS

    assert EXECUTION_TOOLS == ("review_equity_order", "place_equity_order")


def test_session_failures_are_named(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    with pytest.raises(BrokerSessionFailure, match="session_exit_3"):
        run_broker_session(
            "x",
            schema=Reply,
            model="m",
            codex_home=tmp_path,
            run=_fake_run('{"answer":"a"}', 3, seen=seen),
        )
    with pytest.raises(BrokerSessionFailure, match="session_no_output"):
        run_broker_session(
            "x", schema=Reply, model="m", codex_home=tmp_path, run=_fake_run(None, seen=seen)
        )
    with pytest.raises(BrokerSessionFailure, match="session_invalid_output"):
        run_broker_session(
            "x",
            schema=Reply,
            model="m",
            codex_home=tmp_path,
            run=_fake_run('{"count":"x"}', seen=seen),
        )
    with pytest.raises(BrokerSessionFailure, match="prompt_too_large"):
        run_broker_session(
            "x" * 300_000,
            schema=Reply,
            model="m",
            codex_home=tmp_path,
            run=_fake_run(None, seen=seen),
        )

    def timing_out(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.TimeoutExpired(argv, 1, output=b"partial", stderr=b"")

    with pytest.raises(BrokerSessionFailure, match="session_timeout"):
        run_broker_session("x", schema=Reply, model="m", codex_home=tmp_path, run=timing_out)
    with pytest.raises(ValueError, match="sandbox"):
        run_broker_session(
            "x", schema=Reply, model="m", codex_home=tmp_path, sandbox="danger-full-access"
        )


def test_every_session_states_its_reasoning_effort_instead_of_inheriting_codex_config(
    tmp_path: Path,
) -> None:
    default_seen: dict[str, Any] = {}
    override_seen: dict[str, Any] = {}

    run_broker_session(
        "collect",
        schema=Reply,
        model="gpt-5.6-luna",
        codex_home=tmp_path / "home",
        run=_fake_run(json.dumps({"answer": "ok"}), seen=default_seen),
    )
    run_broker_session(
        "collect",
        schema=Reply,
        model="gpt-5.6-luna",
        codex_home=tmp_path / "home",
        run=_fake_run(json.dumps({"answer": "ok"}), seen=override_seen),
        reasoning_effort="persistent",
    )

    default_argv, override_argv = default_seen["argv"], override_seen["argv"]
    assert default_argv[default_argv.index("model_reasoning_effort=low") - 1] == "-c"
    assert override_argv[override_argv.index("model_reasoning_effort=persistent") - 1] == "-c"
    assert not any(part == "model_reasoning_effort=low" for part in override_argv)
    with pytest.raises(ValueError, match="reasoning effort"):
        run_broker_session(
            "collect",
            schema=Reply,
            model="gpt-5.6-luna",
            codex_home=tmp_path / "home",
            run=_fake_run(json.dumps({"answer": "ok"}), seen={}),
            reasoning_effort="maximal",
        )


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_a_session_that_hits_the_codex_usage_limit_says_so(tmp_path: Path, stream: str) -> None:
    message = (
        "ERROR: You’ve hit your usage limit. Upgrade to Pro or try again at Dec 19th, 2026 4:50 AM."
    ).encode()

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(
            argv,
            1,
            message if stream == "stdout" else b"",
            message if stream == "stderr" else b"other trouble",
        )

    with pytest.raises(BrokerSessionFailure, match="^session_usage_limit$"):
        run_broker_session("x", schema=Reply, model="m", codex_home=tmp_path, run=run)


def test_a_session_failure_beside_text_about_usage_limits_is_not_called_one(
    tmp_path: Path,
) -> None:
    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(
            argv, 1, b"Robinhood API usage limits apply; hit your usage ", b"limit"
        )

    with pytest.raises(BrokerSessionFailure, match="^session_exit_1$"):
        run_broker_session("x", schema=Reply, model="m", codex_home=tmp_path, run=run)
