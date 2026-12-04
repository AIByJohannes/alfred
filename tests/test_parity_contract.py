"""Shared deterministic scenarios; these never send a paid model request."""

import json
from pathlib import Path

import pytest

NATIVE_BINARY = Path(__file__).resolve().parents[1] / "cli/target/debug/alfred"


def test_gradio_fork_uses_new_backend_identity_and_workspace(monkeypatch, tmp_path):
    from app.app import _fork_session

    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    calls = []

    def command(*args):
        calls.append(args)
        if args[0] == "fork":
            return {"id": "new-fork", "forked_from": "original"}
        return []

    monkeypatch.setattr("app.app.session_command", command)
    messages = [{"role": "user", "content": "Keep this context"}]
    result = _fork_session(messages, [], "general", "original")
    assert calls[0] == ("fork", "original", "--workspace", "general")
    assert result[1] == "new-fork"
    assert result[0] == messages


def test_gradio_full_trace_preserves_original_unicode_and_backticks(monkeypatch, tmp_path):
    from app.app import _inspect_trace

    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setattr("app.app.session_command", lambda *args: {"messages": []})
    directory = tmp_path / "sessions" / "trace-chat"
    directory.mkdir(parents=True)
    output = "λ\n```\n" * 4000
    raw = json.dumps({"type": "tool_result", "output": output}, ensure_ascii=False) + "\n"
    (directory / "events.ndjson").write_text(raw)
    rendered, path = _inspect_trace("trace-chat")
    payload = json.loads(rendered)
    assert payload["raw_events_ndjson"] == raw
    assert json.loads(payload["raw_events_ndjson"])["output"] == output
    assert path is not None
    assert json.loads(open(path, encoding="utf-8").read()) == payload


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome, expected", [("cancelled", "cancelled"), ("failed", "error")])
async def test_gradio_never_displays_non_success_as_done(monkeypatch, tmp_path, outcome, expected):
    from app.app import _handle_send_stream

    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))

    async def stream(*args, **kwargs):
        yield {"type": "done", "result": outcome}

    monkeypatch.setattr("app.app.stream_filesystem_agent", stream)
    outputs = [
        item
        async for item in _handle_send_stream(
            "hello", [], None, "", "auto", [], None, None, "general"
        )
    ]
    assert outputs[-1][3] == expected


@pytest.mark.skipif(
    not NATIVE_BINARY.exists(),
    reason="Build the Rust CLI for the native cross-interface contract scenario",
)
def test_native_backend_fork_reopens_in_gradio_without_a_model_request(tmp_path, monkeypatch):
    import subprocess

    from app.app import _fork_session, _load_session_into_state

    model_root = tmp_path / "model-sessions"
    model_root.mkdir(exist_ok=True)
    monkeypatch.setenv("ALFRED_SESSIONS_ROOT", str(model_root))
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path / "runtime"))
    messages = [
        {"role": "user", "content": "Remember violet"},
        {"role": "assistant", "content": "Violet remembered"},
    ]
    original = "".join(json.dumps(item) + "\n" for item in messages)
    (model_root / "source.jsonl").write_text(original)

    def command(group, *args):
        result = subprocess.run([str(NATIVE_BINARY), group, *args], capture_output=True, text=True)
        payload = json.loads(result.stdout)
        if result.returncode:
            raise RuntimeError(payload["error"])
        return payload

    monkeypatch.setattr("app.app.session_command", lambda *args: command("session", *args))
    monkeypatch.setattr("app.app.workspace_command", lambda *args: command("workspace", *args))
    result = _fork_session(messages, [], "general", "source")
    target = result[1]
    assert target != "source"
    assert [
        json.loads(line) for line in (model_root / f"{target}.jsonl").read_text().splitlines()
    ] == messages
    reopened = _load_session_into_state(target)
    assert [item["content"] for item in reopened[0]] == [item["content"] for item in messages]
    assert (model_root / "source.jsonl").read_text() == original

    # Simulate a Web follow-up turn on the fork: both backend history and local runtime logs grow.
    local_dir = tmp_path / "runtime" / "sessions" / target
    local_dir.mkdir(parents=True, exist_ok=True)
    (local_dir / "request.json").write_text(json.dumps({"prompt": "Name the color"}))
    (local_dir / "messages.ndjson").write_text(
        json.dumps({"role": "user", "content": "Name the color"})
        + "\n"
        + json.dumps({"role": "assistant", "content": "Violet", "status": "done"})
        + "\n"
    )
    (local_dir / "events.ndjson").write_text(
        "\n".join(
            [
                json.dumps({"type": "meta", "session_id": target}),
                json.dumps({"type": "delta", "content": "Violet"}),
                json.dumps({"type": "done", "result": "completed"}),
            ]
        )
        + "\n"
    )
    with (model_root / f"{target}.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"role": "user", "content": "Name the color"}) + "\n")
        handle.write(json.dumps({"role": "assistant", "content": "Violet"}) + "\n")

    reopened_after_web = _load_session_into_state(target)
    assert [(item["role"], item["content"]) for item in reopened_after_web[0]] == [
        ("user", "Remember violet"),
        ("assistant", "Violet remembered"),
        ("user", "Name the color"),
        ("assistant", "Violet"),
    ]
