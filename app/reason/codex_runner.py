"""Bounded noninteractive authoring. This adapter never submits orders."""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO

from app.reason.process_tree import WindowsProcessTree
from app.schemas.runtime import AuthoredOutput

# How Codex words an exhausted account; research and transcripts can mention usage limits.
USAGE_LIMIT = "hit your usage limit"

MAX_PROMPT_BYTES = 512_000
MAX_STREAM_BYTES = 8_000_000
MAX_RESULT_BYTES = 1_000_000
REASONING_EFFORT = "xhigh"
VALID_REASONING_EFFORTS = frozenset(
    {"minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"}
)


class RunnerFailure(ValueError):
    pass


def research_activity(log_dir: Path) -> dict[str, int]:
    """Count what an authoring session actually did, from its own event log.

    Codex records each web tool call as a ``web_search`` item: ``search`` actions are
    queries, and an open is counted only in the forms Codex is seen to log one. Token usage
    comes from the turn summary. A missing or unreadable log counts as no activity.
    """
    activity = {"searches": 0, "opens": 0, "reasoning_tokens": 0, "output_tokens": 0}
    try:
        lines = (log_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return activity
    for line in lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        item = event.get("item")
        if event.get("type") == "item.completed" and isinstance(item, dict):
            if item.get("type") == "web_search":
                action = item.get("action")
                kind = action.get("type") if isinstance(action, dict) else None
                query = item.get("query")
                # Codex logs a page open as "other" with the page's URL or an empty query, and a
                # find within a page as "other" with its quoted pattern. Only an open counts;
                # anything else, or an action it doesn't recognize, isn't a page read.
                opened = kind == "open_page" or (
                    kind == "other"
                    and isinstance(query, str)
                    and (query == "" or query.startswith(("https://", "http://")))
                )
                if kind == "search":
                    activity["searches"] += 1
                elif opened:
                    activity["opens"] += 1
        if event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
            usage = event["usage"]
            activity["reasoning_tokens"] += int(usage.get("reasoning_output_tokens") or 0)
            activity["output_tokens"] += int(usage.get("output_tokens") or 0)
    return activity


def observed_model_from_events(log_dir: Path) -> str | None:
    """The model the CLI itself reported in a session's event log, or None.

    Codex doesn't always name the serving model, and the requested model is no evidence of
    which one answered, so an absent report stays None rather than echoing the request. The log
    is read while a failed attempt is being finished, and its stream may have been cut mid
    character, so any line that isn't a well-formed event is skipped rather than raised on, as is
    a model string SQLite can't store as UTF-8 (JSON lets an escaped lone surrogate through).
    """
    try:
        lines = (log_dir / "events.jsonl").read_bytes().splitlines()
    except OSError:
        return None
    observed = None
    for line in lines:
        try:
            event = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        kind, model = event.get("type"), event.get("model")
        if (
            kind in ("thread.started", "turn.started", "turn.completed", "response")
            and isinstance(model, str)
            and model.strip()
        ):
            try:
                model.encode("utf-8")
            except UnicodeEncodeError:
                continue
            observed = model
    return observed


def strict_output_schema() -> dict[str, Any]:
    schema = AuthoredOutput.model_json_schema()

    def strict(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("type") == "object":
                properties = node.get("properties", {})
                required = set(node.get("required", []))
                node["additionalProperties"] = False
                node["required"] = list(properties)
                for name, prop in properties.items():
                    prop.pop("default", None)
                    if name not in required and not any(
                        item.get("type") == "null" for item in prop.get("anyOf", [])
                    ):
                        properties[name] = {"anyOf": [prop, {"type": "null"}]}
            for child in node.values():
                strict(child)
        elif isinstance(node, list):
            for child in node:
                strict(child)

    strict(schema)
    schema["$defs"]["InvestmentDecisionRecord"]["properties"]["created_at"] = {
        "anyOf": [{"type": "string", "format": "date-time"}, {"type": "null"}]
    }
    return schema


def validate_output(raw: str) -> AuthoredOutput:
    if len(raw.encode()) > MAX_RESULT_BYTES:
        raise RunnerFailure("output_too_large")
    schema = AuthoredOutput.model_json_schema()

    def defaults(value: Any, node: dict[str, Any]) -> Any:
        if "$ref" in node:
            node = schema["$defs"][node["$ref"].split("/")[-1]]
        if "anyOf" in node and value is not None:
            node = next(part for part in node["anyOf"] if part.get("type") != "null")
            return defaults(value, node)
        if isinstance(value, list):
            return [defaults(item, node.get("items", {})) for item in value]
        if isinstance(value, dict):
            properties, required = node.get("properties", {}), node.get("required", [])
            return {
                name: defaults(item, properties.get(name, {}))
                for name, item in value.items()
                if not (
                    item is None
                    and name not in required
                    and name in properties
                    and not any(
                        part.get("type") == "null" for part in properties[name].get("anyOf", [])
                    )
                )
            }
        return value

    parsed = defaults(json.loads(raw), schema)
    if isinstance(parsed, dict) and isinstance(parsed.get("decisions", []), list):
        for decision in parsed.get("decisions", []):
            if isinstance(decision, dict):
                decision["created_at"] = datetime.now(UTC).isoformat()
    return AuthoredOutput.model_validate(parsed)


def run_codex(
    prompt: str,
    *,
    model: str,
    log_dir: Path,
    executable: str = "codex",
    timeout_seconds: float = 1800,
    pulse: Callable[[], None] = lambda: None,
    cancelled: Callable[[], bool] = lambda: False,
    reasoning_effort: str = REASONING_EFFORT,
) -> AuthoredOutput:
    encoded = prompt.encode("utf-8")
    if len(encoded) > MAX_PROMPT_BYTES:
        raise RunnerFailure("intake_too_large")
    if not model.strip() or timeout_seconds <= 0:
        raise ValueError("runner requires explicit model and positive timeout")
    if reasoning_effort not in VALID_REASONING_EFFORTS:
        raise ValueError("unsupported reasoning effort")
    log_dir.mkdir(parents=True, exist_ok=True)
    exceeded = threading.Event()
    reader_errors: list[OSError] = []
    with tempfile.TemporaryDirectory(prefix="bou-authoring-") as folder:
        work = Path(folder)
        schema_path = work / "output-schema.json"
        schema_path.write_text(json.dumps(strict_output_schema()), encoding="utf-8")
        # npm installs Codex on Windows as a .cmd shim, which CreateProcess won't
        # find from a bare name; resolve through PATHEXT and fall back unchanged.
        argv = [
            shutil.which(executable) or executable,
            "exec",
            "--json",
            "--output-schema",
            str(schema_path),
            "--sandbox",
            "read-only",
            "--ignore-user-config",
            "--ephemeral",
            "--skip-git-repo-check",
            "--model",
            model,
            # --ignore-user-config keeps the broker MCP out of authoring, and with it any
            # configured effort, so the review's depth is set here explicitly. A bare value
            # avoids quoting through the Windows .cmd shim; Codex reads it as a string.
            "-c",
            f"model_reasoning_effort={reasoning_effort}",
            "--color",
            "never",
            "-",
        ]
        prompt_path = work / "prompt.txt"
        prompt_path.write_bytes(encoded)
        prompt_stream = prompt_path.open("rb")
        allowed_environment = {
            "SYSTEMROOT",
            "WINDIR",
            "COMSPEC",
            "PATH",
            "PATHEXT",
            "TEMP",
            "TMP",
            "USERPROFILE",
            "HOME",
            "APPDATA",
            "LOCALAPPDATA",
            "CODEX_HOME",
            "OPENAI_API_KEY",
            "LANG",
            "LC_ALL",
        }
        environment = {
            key: value for key, value in os.environ.items() if key.upper() in allowed_environment
        }
        try:
            process = subprocess.Popen(
                argv,
                cwd=work,
                env=environment,
                stdin=prompt_stream,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP
                | subprocess.CREATE_NO_WINDOW
                | 0x00000004
                if os.name == "nt"
                else 0,
                start_new_session=os.name != "nt",
            )
        except OSError:
            prompt_stream.close()
            raise
        assert process.stdout and process.stderr

        def drain(stream: BinaryIO, path: Path) -> None:
            try:
                with path.open("wb") as output:
                    size = 0
                    while chunk := stream.read(4096):
                        remaining = MAX_STREAM_BYTES - size
                        output.write(chunk[:remaining])
                        size += len(chunk)
                        if size > MAX_STREAM_BYTES:
                            exceeded.set()
                            break
            except OSError as error:
                reader_errors.append(error)
                exceeded.set()
            finally:
                stream.close()

        readers = [
            threading.Thread(target=drain, args=(process.stdout, log_dir / "events.jsonl")),
            threading.Thread(target=drain, args=(process.stderr, log_dir / "stderr.log")),
        ]
        for reader in readers:
            reader.start()
        tree = None
        started = time.monotonic()
        last_pulse = started - 10
        cleanup_failure: RunnerFailure | None = None
        exited_with_error = False
        try:
            if sys.platform == "win32":
                tree = WindowsProcessTree(process.pid)
                tree.resume(process.pid)
            while process.poll() is None:
                current = time.monotonic()
                if exceeded.is_set():
                    raise RunnerFailure("output_too_large")
                if cancelled():
                    raise RunnerFailure("runner_canceled")
                if current - started >= timeout_seconds:
                    raise RunnerFailure("runner_timeout")
                if current - last_pulse >= 10:
                    pulse()
                    last_pulse = current
                time.sleep(0.05)
            exited_with_error = process.returncode != 0
        finally:
            if tree is not None:
                tree.close()
            elif sys.platform != "win32":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if process.poll() is None:
                process.kill()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                cleanup_failure = RunnerFailure("subprocess_pipe_cleanup_failed")
            for reader in readers:
                reader.join(timeout=10)
                if reader.is_alive():
                    cleanup_failure = RunnerFailure("subprocess_pipe_cleanup_failed")
            prompt_stream.close()
        if exited_with_error:
            # Codex reports an exhausted account only in its output; every review until the
            # reset would fail the same way, so it's named apart from a transient failure. Only
            # Codex's own error report counts: research can quote the same words.
            exhausted = False
            for path in (log_dir / "events.jsonl", log_dir / "stderr.log"):
                try:
                    lines = path.read_bytes().decode("utf-8", "replace").splitlines()
                except OSError:
                    continue
                for line in lines:
                    if USAGE_LIMIT not in line.lower():
                        continue
                    if path.name == "stderr.log":
                        exhausted = True
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    exhausted = exhausted or (
                        isinstance(event, dict) and event.get("type") in {"error", "turn.failed"}
                    )
            raise RunnerFailure("runner_usage_limit" if exhausted else "runner_failed")
        if cleanup_failure is not None:
            raise cleanup_failure
        if reader_errors:
            raise RunnerFailure("log_write_failed") from reader_errors[0]
        if exceeded.is_set():
            raise RunnerFailure("output_too_large")
        result = None
        with (log_dir / "events.jsonl").open(encoding="utf-8") as events:
            for line in events:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError as error:
                    raise RunnerFailure("invalid_output") from error
                if not isinstance(event, dict):
                    raise RunnerFailure("invalid_output")
                item = event.get("item", {})
                if not isinstance(item, dict):
                    raise RunnerFailure("invalid_output")
                if event.get("type") == "item.completed" and item.get("type") == "agent_message":
                    result = item.get("text")
        if not isinstance(result, str):
            raise RunnerFailure("invalid_output")
        return validate_output(result)
