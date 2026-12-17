import subprocess
import sys
from pathlib import Path
from time import perf_counter

import pytest

from app.reason.codex_runner import (
    RunnerFailure,
    observed_model_from_events,
    run_codex,
    strict_output_schema,
    validate_output,
)


def test_strict_schema_has_required_closed_objects_and_nullable_optional_fields() -> None:
    schema = strict_output_schema()
    pending = [schema]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            if node.get("type") == "object":
                assert node["additionalProperties"] is False
                assert set(node["required"]) == set(node["properties"])
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)
    assert (
        validate_output(
            '{"decisions":null,"thesis_reviews":null,"public_summary":"No action."}'
        ).decisions
        == []
    )


@pytest.mark.parametrize("child", [False, True])
def test_real_local_fake_process_exits_and_releases_inherited_pipes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, child: bool
) -> None:
    script = tmp_path / "fake.py"
    script.write_text(
        "import sys,json,subprocess\n"
        "prompt=sys.stdin.read()\n"
        + (
            "subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])\n"
            if child
            else ""
        )
        + "print(json.dumps({'type':'item.completed','item':{'type':'agent_message',"
        "'text':json.dumps({'decisions':[],'thesis_reviews':[],"
        "'public_summary':'No action.'})}}),flush=True)\n",
        encoding="utf-8",
    )
    real_popen = subprocess.Popen
    captured = {}

    def fake(argv: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        captured.update(kwargs)
        captured["argv"] = argv
        return real_popen([sys.executable, str(script)], **kwargs)  # type: ignore[call-overload,no-any-return]

    monkeypatch.setattr("app.reason.codex_runner.subprocess.Popen", fake)
    monkeypatch.setenv("X_BEARER_TOKEN", "PRIVATE_X_TOKEN")
    monkeypatch.setenv("BROKER_API_KEY", "PRIVATE_BROKER_TOKEN")
    started = perf_counter()
    result = run_codex(
        "Deliberate intake", model="explicit-model", log_dir=tmp_path / "logs", timeout_seconds=5
    )
    assert result.public_summary == "No action."
    assert perf_counter() - started < 10
    assert captured["cwd"] != Path.cwd()
    assert "X_BEARER_TOKEN" not in captured["env"] and "BROKER_API_KEY" not in captured["env"]  # type: ignore[operator]
    assert "--ignore-user-config" in captured["argv"]  # type: ignore[operator]
    assert "--sandbox" in captured["argv"]  # type: ignore[operator]
    argv: list[str] = captured["argv"]  # type: ignore[assignment]
    assert argv[argv.index("model_reasoning_effort=xhigh") - 1] == "-c"
    assert not any("robinhood" in part or "mcp_servers" in part for part in argv)


def test_runner_rejects_an_unknown_reasoning_effort(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="reasoning effort"):
        run_codex("intake", model="m", log_dir=tmp_path, reasoning_effort="maximal")


@pytest.mark.parametrize(
    "effort", ["minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"]
)
def test_runner_passes_every_effort_the_cli_supports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, effort: str
) -> None:
    launched: list[list[str]] = []

    def refuse(argv: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        launched.append(argv)
        raise OSError("launch refused in test")

    monkeypatch.setattr("app.reason.codex_runner.subprocess.Popen", refuse)

    with pytest.raises(OSError, match="launch refused"):
        run_codex("intake", model="m", log_dir=tmp_path, reasoning_effort=effort)

    argv = launched[0]
    assert argv[argv.index(f"model_reasoning_effort={effort}") - 1] == "-c"


def test_observed_model_comes_only_from_a_model_the_event_log_reports(tmp_path: Path) -> None:
    reported, silent, malformed = tmp_path / "reported", tmp_path / "silent", tmp_path / "bad"
    for folder in (reported, silent, malformed):
        folder.mkdir()
    (reported / "events.jsonl").write_text(
        '{"type":"thread.started","thread_id":"t"}\n'
        '{"type":"turn.started","model":"reported-model"}\n'
        '{"type":"item.completed","model":"item-model","item":{"type":"agent_message"}}\n'
        '{"type":"turn.completed","usage":{"output_tokens":3}}\n',
        encoding="utf-8",
    )
    (silent / "events.jsonl").write_text(
        '{"type":"thread.started","thread_id":"t"}\n'
        '{"type":"turn.completed","usage":{"output_tokens":3}}\n',
        encoding="utf-8",
    )
    (malformed / "events.jsonl").write_text(
        '{broken\n[]\n{"type":"turn.started","model":""}\n{"type":"response","model":7}\n',
        encoding="utf-8",
    )

    assert observed_model_from_events(reported) == "reported-model"
    assert observed_model_from_events(silent) is None
    assert observed_model_from_events(malformed) is None
    assert observed_model_from_events(tmp_path / "missing") is None


def test_runner_timeout_and_cancel_stop_real_local_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "fake.py"
    script.write_text("import time; time.sleep(60)", encoding="utf-8")
    real_popen = subprocess.Popen

    def fake(argv: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        return real_popen([sys.executable, str(script)], **kwargs)  # type: ignore[call-overload,no-any-return]

    monkeypatch.setattr("app.reason.codex_runner.subprocess.Popen", fake)
    with pytest.raises(RunnerFailure, match="runner_timeout"):
        run_codex("intake", model="model", log_dir=tmp_path / "timeout", timeout_seconds=0.1)
    with pytest.raises(RunnerFailure, match="runner_canceled"):
        run_codex("intake", model="model", log_dir=tmp_path / "cancel", cancelled=lambda: True)


def test_cleanup_failure_does_not_mask_runner_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "fake.py"
    script.write_text("import time; time.sleep(60)", encoding="utf-8")
    real_popen = subprocess.Popen

    def fake(argv: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        process: subprocess.Popen[bytes] = real_popen(  # type: ignore[call-overload]
            [sys.executable, str(script)], **kwargs
        )
        original_wait = process.wait

        def failing_wait(timeout: float | None = None) -> int:
            original_wait(timeout=timeout)
            raise subprocess.TimeoutExpired(argv, timeout or 0)

        process.wait = failing_wait  # type: ignore[method-assign]
        return process

    monkeypatch.setattr("app.reason.codex_runner.subprocess.Popen", fake)
    with pytest.raises(RunnerFailure, match="runner_timeout"):
        run_codex("intake", model="model", log_dir=tmp_path / "logs", timeout_seconds=0.2)


@pytest.mark.parametrize(
    "event", ["{broken", "[]", "null", "42", '{"type":"item.completed","item":[]}']
)
def test_runner_rejects_malformed_protocol_envelope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    event: str,
) -> None:
    script = tmp_path / "fake.py"
    script.write_text("print(" + repr(event) + ", flush=True)", encoding="utf-8")
    real_popen = subprocess.Popen

    def fake(argv: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        return real_popen([sys.executable, str(script)], **kwargs)  # type: ignore[call-overload,no-any-return]

    monkeypatch.setattr("app.reason.codex_runner.subprocess.Popen", fake)
    with pytest.raises(RunnerFailure, match="invalid_output"):
        run_codex("intake", model="model", log_dir=tmp_path / "logs")


def test_observed_model_survives_a_truncated_character_and_non_string_fields(
    tmp_path: Path,
) -> None:
    truncated, odd = tmp_path / "truncated", tmp_path / "odd"
    truncated.mkdir()
    odd.mkdir()
    (truncated / "events.jsonl").write_bytes(
        b'{"type":"turn.started","model":"reported-model"}\n'
        b'{"type":"item.completed","item":{"text":"\xe2\x82'
    )
    (odd / "events.jsonl").write_bytes(
        b'{"type":["turn.started"],"model":"list-type"}\n'
        b'{"type":{"nested":1},"model":"dict-type"}\n'
        b'{"type":"turn.started","model":["list-model"]}\n'
        b'\xff\xfe{"type":"turn.started","model":"undecodable-line"}\n'
    )

    assert observed_model_from_events(truncated) == "reported-model"
    assert observed_model_from_events(odd) is None


def test_observed_model_skips_a_lone_surrogate_and_keeps_the_earlier_report(
    tmp_path: Path,
) -> None:
    earlier, alone = tmp_path / "earlier", tmp_path / "alone"
    earlier.mkdir()
    alone.mkdir()
    surrogate = '{"type":"response","model":"\\ud800"}\n'
    (earlier / "events.jsonl").write_text(
        '{"type":"turn.started","model":"reported-model"}\n' + surrogate, encoding="utf-8"
    )
    (alone / "events.jsonl").write_text(surrogate, encoding="utf-8")

    assert observed_model_from_events(earlier) == "reported-model"
    assert observed_model_from_events(alone) is None


@pytest.mark.parametrize(
    ("stream", "message", "reason"),
    [
        ("stdout", '{"type":"error","message":"You’ve hit your usage limit."}', "usage"),
        ("stderr", "ERROR: You've hit your usage limit. Try again later.", "usage"),
        ("stderr", "ERROR: something else broke", "other"),
    ],
)
def test_a_session_that_hits_the_codex_usage_limit_is_named_apart_from_other_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stream: str, message: str, reason: str
) -> None:
    script = tmp_path / "fake.py"
    script.write_text(
        f"import sys; sys.{stream}.buffer.write({message.encode()!r} + b'\\n'); sys.exit(1)",
        encoding="utf-8",
    )
    real_popen = subprocess.Popen

    def fake(argv: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        return real_popen([sys.executable, str(script)], **kwargs)  # type: ignore[call-overload,no-any-return]

    monkeypatch.setattr("app.reason.codex_runner.subprocess.Popen", fake)
    expected = "^runner_usage_limit$" if reason == "usage" else "^runner_failed$"
    with pytest.raises(RunnerFailure, match=expected):
        run_codex("intake", model="model", log_dir=tmp_path / "logs")


@pytest.mark.parametrize(
    "script",
    [
        # Research that merely mentions usage limits, then an unrelated failure.
        'import sys; print(\'{"type":"item.completed","item":{"type":"agent_message",'
        '"text":"Subscribers hit your usage limit sooner on Plus."}}\'); sys.exit(1)',
        # A malformed event quoting the phrase.
        'import sys; print(\'{"type":[],"message":"hit your usage limit"}\'); sys.exit(1)',
        # The phrase split across the two streams.
        "import sys; sys.stdout.write('hit your usage '); sys.stderr.write('limit'); sys.exit(1)",
    ],
)
def test_a_failure_beside_text_about_usage_limits_is_not_called_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str
) -> None:
    fake_script = tmp_path / "fake.py"
    fake_script.write_text(script, encoding="utf-8")
    real_popen = subprocess.Popen

    def fake(argv: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        return real_popen([sys.executable, str(fake_script)], **kwargs)  # type: ignore[call-overload,no-any-return]

    monkeypatch.setattr("app.reason.codex_runner.subprocess.Popen", fake)
    with pytest.raises(RunnerFailure, match="^runner_failed$"):
        run_codex("intake", model="model", log_dir=tmp_path / "logs")


def test_an_unreadable_event_log_still_lets_stderr_name_the_usage_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_script = tmp_path / "fake.py"
    fake_script.write_text(
        'import sys; sys.stderr.write("ERROR: You\'ve hit your usage limit."); sys.exit(1)',
        encoding="utf-8",
    )
    real_popen = subprocess.Popen
    real_read = Path.read_bytes

    def fake(argv: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        return real_popen([sys.executable, str(fake_script)], **kwargs)  # type: ignore[call-overload,no-any-return]

    def read_bytes(path: Path) -> bytes:
        if path.name == "events.jsonl":
            raise PermissionError("log unavailable")
        return real_read(path)

    monkeypatch.setattr("app.reason.codex_runner.subprocess.Popen", fake)
    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    with pytest.raises(RunnerFailure, match="^runner_usage_limit$"):
        run_codex("intake", model="model", log_dir=tmp_path / "logs")
