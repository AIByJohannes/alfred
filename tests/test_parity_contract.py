"""Shared deterministic scenarios; these never send a paid model request."""

import json
from pathlib import Path

import pytest

NATIVE_BINARY = Path(__file__).resolve().parents[1] / "cli/target/debug/alfred"


def test_gradio_fork_uses_new_backend_identity_and_workspace(monkeypatch, tmp_path):
    from app.app import ConversationMessages, _fork_session

    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    calls = []

    def command(*args):
        calls.append(args)
        if args[0] == "fork":
            return {"id": "new-fork", "forked_from": "original"}
        if args[0] == "show":
            return {
                "messages": [{"role": "user", "content": "Keep this context"}],
                "workspace_id": "general",
                "revision": "rev-2",
            }
        return []

    monkeypatch.setattr("app.app.session_command", command)
    messages = ConversationMessages(
        [{"role": "user", "content": "Keep this context"}], "original", "rev-1"
    )
    result = _fork_session(messages, [], "general", "original")
    assert calls[0] == ("fork", "original", "--workspace", "general", "--revision", "rev-1")
    assert result[1] == "new-fork"
    assert [item["content"] for item in result[0]] == ["Keep this context"]


def test_gradio_full_trace_preserves_original_unicode_and_backticks(monkeypatch, tmp_path):
    from app.app import _inspect_trace

    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setattr(
        "app.app.session_command", lambda *args: {"messages": [], "workspace_id": "general"}
    )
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
    loaded = _load_session_into_state("source")
    assert loaded[2] == "source"
    result = _fork_session(loaded[0], [], "general", "source")
    target = result[1]
    assert target != "source"
    assert [
        json.loads(line) for line in (model_root / f"{target}.jsonl").read_text().splitlines()
    ] == messages
    reopened = _load_session_into_state(target)
    assert [item["content"] for item in reopened[0]] == [item["content"] for item in messages]
    assert (model_root / "source.jsonl").read_text() == original


def test_gradio_failed_navigation_preserves_prior_selection(tmp_path, monkeypatch):
    import gradio as gr

    from app.app import _load_session_into_state, _switch_workspace

    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path / "runtime"))
    # Seed a valid legacy session A and a corrupt session B.
    session_a = tmp_path / "runtime" / "sessions" / "chat-a"
    session_a.mkdir(parents=True)
    (session_a / "request.json").write_text(json.dumps({"prompt": "Hello A"}))
    (session_a / "messages.ndjson").write_text(
        json.dumps({"role": "user", "content": "Hello A"}) + "\n"
    )

    session_b = tmp_path / "runtime" / "sessions" / "chat-corrupt"
    session_b.mkdir(parents=True)
    (session_b / "request.json").write_text(json.dumps({"prompt": "Broken"}))
    (session_b / "messages.ndjson").write_text("{not valid json\n")

    def fake_session_cmd(*args):
        if args[0] == "list":
            return []
        if args[0] == "show" and args[1] == "chat-deleted":
            raise RuntimeError("Conversation is deleted; restore it first")
        if args[0] == "show" and args[1] == "chat-other-ws":
            raise RuntimeError("Conversation belongs to another workspace")
        raise RuntimeError("Conversation does not exist")

    monkeypatch.setattr("app.app.session_command", fake_session_cmd)
    monkeypatch.setattr(
        "app.app.workspace_command", lambda *args: {"general": {"name": "General", "sessions": []}}
    )

    for bad_sid in ["../escape", "missing-id", "chat-deleted", "chat-other-ws", "chat-corrupt"]:
        result = _load_session_into_state(bad_sid, "general", current_sid="chat-a")
        assert result[0] == gr.skip()  # messages preserved
        assert result[1] == gr.skip()  # artifacts preserved
        assert result[2] == gr.skip()  # session_id preserved
        assert result[3] == "error"
        assert "preserved" in result[4].lower()
        assert result[8]["value"] == "chat-a"  # radio reverted to prior selection
        assert result[9] == gr.skip()  # chatbot preserved

    ws_result = _switch_workspace("missing-workspace", "general")
    assert ws_result[0] == gr.skip()
    assert ws_result[3] == "error"
    assert ws_result[12]["value"] == "general"
    assert ws_result[13] == gr.skip()


def test_new_chat_ensure_session_never_collides_with_model_history(tmp_path, monkeypatch):
    from scripts.common import ensure_session

    runtime_root = tmp_path / "runtime"
    model_root = tmp_path / "model-sessions"
    model_root.mkdir(parents=True)
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(runtime_root))
    monkeypatch.setenv("ALFRED_SESSIONS_ROOT", str(model_root))

    sid1, _ = ensure_session()
    (model_root / f"{sid1}.jsonl").write_text(
        json.dumps({"role": "user", "content": "Keep"}) + "\n"
    )
    sid2, _ = ensure_session()
    assert sid1 != sid2
    assert (model_root / f"{sid1}.jsonl").exists()


@pytest.mark.skipif(
    not NATIVE_BINARY.exists(),
    reason="Build the Rust CLI for the native cross-interface contract scenario",
)
def test_native_cross_interface_shared_history_tool_metadata_rename_and_recoverable_delete(
    tmp_path, monkeypatch
):
    import subprocess

    import gradio as gr

    from app.app import (
        _clear_state,
        _delete_chat,
        _load_session_into_state,
        _rename_chat,
        _restore_chat,
        get_deleted_sessions,
        get_sessions,
    )

    model_root = tmp_path / "model-sessions"
    runtime_root = tmp_path / "runtime"
    model_root.mkdir(exist_ok=True)
    monkeypatch.setenv("ALFRED_SESSIONS_ROOT", str(model_root))
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(runtime_root))

    def native_cmd(group, *args):
        result = subprocess.run([str(NATIVE_BINARY), group, *args], capture_output=True, text=True)
        payload = json.loads(result.stdout)
        if result.returncode:
            raise RuntimeError(payload["error"])
        return payload

    monkeypatch.setattr("app.app.session_command", lambda *args: native_cmd("session", *args))
    monkeypatch.setattr("app.app.workspace_command", lambda *args: native_cmd("workspace", *args))

    # 1. Seed Turn 1 in stale Gradio runtime files and authoritative backend transcript,
    #    then add Turn 2 with tool_use + tool_result + metadata only in backend (like Rust TUI).
    stale_dir = runtime_root / "sessions" / "shared-1"
    stale_dir.mkdir(parents=True)
    (stale_dir / "request.json").write_text(json.dumps({"prompt": "Turn 1 from Gradio"}))
    (stale_dir / "messages.ndjson").write_text(
        json.dumps({"role": "user", "content": "Turn 1 from Gradio"})
        + "\n"
        + json.dumps({"role": "assistant", "content": "Reply 1", "status": "done"})
        + "\n"
    )
    (stale_dir / "events.ndjson").write_text(
        json.dumps({"type": "artifact", "label": "Report", "path": "/tmp/report.md"}) + "\n"
    )

    authoritative_messages = [
        {"role": "user", "content": "Turn 1 from Gradio"},
        {"role": "assistant", "content": "Reply 1"},
        {"role": "user", "content": "Turn 2 from Rust TUI"},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Running check."},
                {
                    "type": "tool_use",
                    "id": "call_99",
                    "name": "Bash",
                    "input": {"command": "git status"},
                },
            ],
            "metadata": {"model": "openrouter/test", "stop_reason": "tool_use"},
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "call_99",
                    "content": "clean tree",
                    "is_error": False,
                }
            ],
        },
        {"role": "assistant", "content": "All clean after TUI turn."},
    ]
    authoritative_jsonl = "".join(json.dumps(m) + "\n" for m in authoritative_messages)
    (model_root / "shared-1.jsonl").write_text(authoritative_jsonl)
    raw_events = b'{"type":"tool_request","tool_use_id":"call_99"}\n\xff'
    event_path = model_root / "shared-1.events.ndjson"
    event_path.write_bytes(raw_events)

    # 2. Gradio browses and reopens shared-1 after restart: authoritative backend must win.
    listed = get_sessions("general")
    assert [s["id"] for s in listed] == ["shared-1"]
    loaded = _load_session_into_state("shared-1", "general")
    msgs, arts, sid = loaded[0], loaded[1], loaded[2]
    assert sid == "shared-1"
    assert len(arts) == 1 and arts[0]["label"] == "Report"
    # Tool result must render as assistant tool activity (never a user bubble) with tool name.
    assert [m["role"] for m in msgs if m.get("kind") != "tool"] == [
        "user",
        "assistant",
        "user",
        "assistant",
        "assistant",
    ]
    tool_msgs = [m for m in msgs if m.get("kind") == "tool"]
    assert len(tool_msgs) == 2
    assert tool_msgs[0]["tool_name"] == "Bash"
    assert "git status" in tool_msgs[0]["content"]
    assert tool_msgs[1]["tool_name"] == "Bash"
    assert "clean tree" in tool_msgs[1]["content"]
    assert "✅" in tool_msgs[1]["content"]
    assert msgs[-1]["content"] == "All clean after TUI turn."
    assert "Malformed tool event" in loaded[4]
    assert event_path.read_bytes() == raw_events

    # 3. Rename in Gradio is immediately authoritative in Rust CLI (and preserves .jsonl verbatim).
    _rename_chat("shared-1", "Shared Cross-Interface Chat", "general")
    assert native_cmd("session", "show", "shared-1")["title"] == "Shared Cross-Interface Chat"
    assert get_sessions("general")[0]["prompt"] == "Shared Cross-Interface Chat"
    assert (model_root / "shared-1.jsonl").read_text() == authoritative_jsonl

    # 4. New Chat clears UI state without deleting or modifying shared-1.
    cleared = _clear_state("Session ready.", "general")
    assert cleared[0] == [] and cleared[1] is None
    assert [s["id"] for s in get_sessions("general")] == ["shared-1"]
    assert (model_root / "shared-1.jsonl").read_text() == authoritative_jsonl

    # 5. Recoverable delete in Gradio hides from both UIs, keeps .jsonl, and can be restored.
    deleted_result = _delete_chat("shared-1", "general")
    assert deleted_result[0] == [] and deleted_result[1] is None
    assert get_sessions("general") == []
    assert native_cmd("session", "list") == []
    assert [s["id"] for s in get_deleted_sessions("general")] == ["shared-1"]
    assert (model_root / "shared-1.jsonl").read_text() == authoritative_jsonl

    # Failed navigation to deleted chat while another chat is open preserves prior selection!
    (model_root / "other-chat.jsonl").write_text(
        json.dumps({"role": "user", "content": "Other"}) + "\n"
    )
    failed = _load_session_into_state("shared-1", "general", current_sid="other-chat")
    assert failed[0] == gr.skip()
    assert failed[2] == gr.skip()
    assert failed[3] == "error"
    assert failed[8]["value"] == "other-chat"

    # 6. Restore in Gradio recovers shared-1 with identical title, messages, and tool metadata!
    _restore_chat("shared-1", "general", current_sid="other-chat")
    assert get_deleted_sessions("general") == []
    assert any(s["id"] == "shared-1" for s in get_sessions("general"))
    reopened = _load_session_into_state("shared-1", "general", current_sid="other-chat")
    assert reopened[2] == "shared-1"
    assert reopened[0][-1]["content"] == "All clean after TUI turn."
    assert (model_root / "shared-1.jsonl").read_text() == authoritative_jsonl


def test_navigation_keeps_native_only_selection_when_backend_unavailable(tmp_path, monkeypatch):
    import gradio as gr

    from app.app import _load_session_into_state

    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))

    def unavailable(*_args):
        raise RuntimeError("The Alfred CLI did not respond. Rebuild it for shared history.")

    monkeypatch.setattr("app.app.session_command", unavailable)
    monkeypatch.setattr("app.app.workspace_command", unavailable)
    result = _load_session_into_state("other-chat", "general", "selected-native-chat")
    assert result[:3] == (gr.skip(), gr.skip(), gr.skip())
    assert result[8]["value"] == "selected-native-chat"
    assert ("selected-native-chat", "selected-native-chat") in result[8]["choices"]


@pytest.mark.asyncio
async def test_legacy_gradio_turn_is_blocked_before_launch_and_keeps_raw_data(
    tmp_path, monkeypatch
):
    from app.app import _handle_send_stream, _load_session_into_state
    from scripts import common

    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    directory = tmp_path / "sessions" / "legacy-chat"
    directory.mkdir(parents=True)
    request = directory / "request.json"
    request.write_text('{"prompt":"Legacy prompt"}')
    messages = directory / "messages.ndjson"
    messages.write_text('{"role":"user","content":"Legacy prompt"}\n')
    events = directory / "events.ndjson"
    events.write_text(
        '{"type":"tool_request","name":"Read","arguments":{"file_path":"old.md"}}\n'
        '{"type":"tool_result","name":"Read","output":"Old output","is_error":false}\n'
    )
    originals = {path: path.read_bytes() for path in (request, messages, events)}

    def missing(*args):
        if args[0] == "show":
            return {"legacy": True, "workspace_id": "general", "messages": []}
        return []

    async def never_launch(*args, **kwargs):
        raise AssertionError("a legacy conversation must not launch an agent")

    monkeypatch.setattr("app.app.session_command", missing)
    monkeypatch.setattr("app.app.workspace_command", lambda *_: {"general": {"sessions": []}})
    monkeypatch.setattr(common.asyncio, "create_subprocess_exec", never_launch)
    loaded = _load_session_into_state("legacy-chat")
    assert "read-only" in loaded[4]
    assert any("Old output" in message["content"] for message in loaded[0])
    updates = [
        update
        async for update in _handle_send_stream(
            "new turn", loaded[0], None, None, "auto", [], "legacy-chat", None, "general"
        )
    ]
    assert updates[-1][0] == loaded[0]
    assert updates[-1][3] == "error"
    assert "read-only" in updates[-1][4]
    assert updates[-1][5] == "legacy-chat"
    assert {path: path.read_bytes() for path in originals} == originals
    assert not (common.get_model_sessions_root() / "legacy-chat.jsonl").exists()


@pytest.mark.skipif(not NATIVE_BINARY.exists(), reason="Build the Rust CLI to run native ACP.")
def test_native_acp_uses_saved_tool_directory_and_rejects_unsafe_resume(tmp_path, monkeypatch):
    import os
    import subprocess

    sessions = tmp_path / "model"
    sessions.mkdir()
    launch = tmp_path / "launch"
    launch.mkdir()
    original = tmp_path / "original"
    original.mkdir()
    runtime = tmp_path / "runtime"
    legacy = runtime / "sessions" / "legacy"
    legacy.mkdir(parents=True)
    (legacy / "request.json").write_text('{"prompt":"Legacy"}')
    (sessions / "old-native.jsonl").write_text('{"role":"user","content":"Old native"}\n')
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(runtime))
    monkeypatch.setenv("ALFRED_SESSIONS_ROOT", str(sessions))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-handshake-only")

    def start(session_id, cwd=None):
        args = {"type": "session.start", "session_id": session_id}
        if cwd is not None:
            args["cwd"] = str(cwd)
        process = subprocess.run(
            [str(NATIVE_BINARY), "acp"],
            input=json.dumps(args) + '\n{"type":"session.close"}\n',
            cwd=launch,
            env=os.environ.copy(),
            text=True,
            capture_output=True,
            check=True,
            timeout=5,
        )
        return [json.loads(line) for line in process.stdout.splitlines()]

    legacy_attempt = start("legacy")
    assert any("read-only" in event.get("message", "") for event in legacy_attempt)
    assert not (sessions / "legacy.meta.json").exists()
    assert any("explicitly" in event.get("message", "") for event in start("old-native"))
    assert any(
        event.get("cwd") == str(original) and event.get("version") == "4"
        for event in start("old-native", original)
    )
    assert any(event.get("cwd") == str(original) for event in start("old-native"))
    assert any(event["type"] == "error" for event in start("old-native", launch))
    original.rmdir()
    assert any("unavailable" in event.get("message", "") for event in start("old-native"))


@pytest.mark.skipif(not NATIVE_BINARY.exists(), reason="Build the Rust CLI to run native history.")
def test_python_reservation_and_native_fork_share_collision_domain(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from uuid import UUID

    from scripts import common

    root = common.get_model_sessions_root()
    root.mkdir()
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path / "runtime"))
    monkeypatch.setenv("ALFRED_CLI_BIN", str(NATIVE_BINARY))
    (root / "source.jsonl").write_text('{"role":"user","content":"Keep source"}\n')
    collision = UUID(int=1)
    fallback = UUID(int=2)
    candidate = f"fixed-{collision.hex}"
    monkeypatch.setattr(common, "timestamp", lambda: "fixed")
    calls = iter([collision, fallback])
    monkeypatch.setattr(common, "uuid4", lambda: next(calls))
    barrier = Barrier(2)

    def reserve_gradio():
        barrier.wait()
        return common.ensure_session()[0]

    def fork_native():
        barrier.wait()
        try:
            return common.session_command("fork", "source", candidate)["id"]
        except RuntimeError:
            return None

    with ThreadPoolExecutor(2) as pool:
        gradio = pool.submit(reserve_gradio)
        native = pool.submit(fork_native)
        python_id, rust_id = gradio.result(timeout=10), native.result(timeout=10)
    assert (python_id == candidate) != (rust_id == candidate)
    assert (root / f"{candidate}.reserved").is_file()
    assert (root / f"{candidate}.jsonl").exists() == (rust_id == candidate)
    assert (root / "source.jsonl").read_text() == '{"role":"user","content":"Keep source"}\n'


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["1", "2", "3", "4"])
async def test_gradio_sends_prompt_only_to_shared_history_acp(tmp_path, monkeypatch, version):
    import sys

    from scripts.common import ensure_session, relay_acp_subprocess

    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path / "runtime"))
    session_id, session_dir = ensure_session()
    fake = tmp_path / "fake_acp.py"
    fake.write_text(
        """
import json
import sys
from pathlib import Path

for line in sys.stdin:
    message = json.loads(line)
    if message["type"] == "session.start":
        print(json.dumps({"type": "meta", "version": sys.argv[1],
                          "session_id": message["session_id"], "revision": "fixture"}), flush=True)
    elif message["type"] == "prompt.send":
        assert message["revision"] == "fixture"
        Path(sys.argv[2]).write_text(message["prompt"])
        print(json.dumps({"type": "turn_accepted"}), flush=True)
        print(json.dumps({"type": "done", "result": "completed"}), flush=True)
    elif message["type"] == "session.close":
        break
""".lstrip()
    )
    received = tmp_path / "received.txt"
    events = [
        event
        async for event in relay_acp_subprocess(
            [sys.executable, str(fake), version, str(received)],
            request_payload={"prompt": "synthetic prompt"},
            session_dir=session_dir,
            require_shared_history=True,
        )
    ]
    if version == "4":
        assert events[-1]["type"] == "done"
        assert received.read_text() == "synthetic prompt"
        (bundle,) = (session_dir / "turns").glob("*.json")
        saved = json.loads(bundle.read_text())
        assert saved["request"]["prompt"] == "synthetic prompt"
        assert saved["result"]["result"] == "completed"
        assert [item["type"] for item in saved["events"]] == ["meta", "turn_accepted", "done"]
    else:
        assert events[-1]["type"] == "error"
        assert "Rebuild" in events[-1]["message"]
        assert not received.exists()
        assert not (session_dir / "request.json").exists()
    assert all(event["session_id"] == session_id for event in events)


def test_backend_ownership_survives_catalog_failure_and_runtime_fallback_fails_closed(
    tmp_path, monkeypatch
):
    import gradio as gr

    from app.app import _load_session_into_state, get_sessions

    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    private = tmp_path / "sessions" / "private"
    private.mkdir(parents=True)
    (private / "request.json").write_text('{"prompt":"private runtime copy"}')
    (tmp_path / "workspaces.json").write_text(
        '{"general":{"name":"General","sessions":["private"]}}'
    )

    def catalog_failure(*_args):
        raise RuntimeError("Catalog unreadable")

    def backend(*args):
        if args[0] == "list":
            return [
                {"id": "private", "workspace_id": "research"},
                {"id": "public", "workspace_id": "general"},
                {"id": "hidden", "workspace_id": "general", "deleted": True},
            ]
        raise RuntimeError("The Alfred CLI did not respond")

    monkeypatch.setattr("app.app.workspace_command", catalog_failure)
    monkeypatch.setattr("app.app.session_command", backend)
    assert [row["id"] for row in get_sessions("general")] == ["public"]
    assert [row["id"] for row in get_sessions("research")] == ["private"]
    result = _load_session_into_state("private", current_sid="public")
    assert result[0] == gr.skip()
    assert result[8]["value"] == "public"
    monkeypatch.setattr("app.app.session_command", catalog_failure)
    assert get_sessions("general") == []


def test_committed_attempt_is_rendered_once_after_terminal_event_loss(tmp_path, monkeypatch):
    from app.app import _load_session_into_state

    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    shown = {
        "workspace_id": "general",
        "messages": [
            {"role": "user", "content": "saved prompt"},
            {"role": "assistant", "content": "saved reply"},
        ],
        "attempts": [
            {"id": "saved", "prompt": "saved prompt", "status": "completed", "events": []},
            {"id": "lost", "prompt": "lost prompt", "status": "interrupted", "events": []},
        ],
    }
    monkeypatch.setattr("app.app.session_command", lambda *args: shown if args[0] == "show" else [])
    loaded = _load_session_into_state("fixture")[0]
    assert [message["content"] for message in loaded] == [
        "saved prompt",
        "saved reply",
        "lost prompt",
        "Turn interrupted.",
    ]


def test_legacy_malformed_event_keeps_valid_events(tmp_path, monkeypatch):
    from app.app import _load_session_into_state

    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    directory = tmp_path / "sessions" / "legacy"
    directory.mkdir(parents=True)
    (directory / "request.json").write_text('{"prompt":"Legacy prompt"}')
    events = directory / "events.ndjson"
    records = [
        {"type": "delta", "content": "Hello"},
        {"type": "tool_request", "name": "fixture_tool", "arguments": {}},
    ]
    raw = f"{json.dumps(records[0])}\n42\n{json.dumps(records[1])}\n"
    events.write_text(raw)
    monkeypatch.setattr(
        "app.app.session_command",
        lambda *args: []
        if args[0] == "list"
        else {
            "legacy": True,
            "workspace_id": "general",
            "messages": [],
            "events": records,
            "events_warning": "Malformed tool event on line 2",
        },
    )
    result = _load_session_into_state("legacy", current_sid="previous")
    assert result[8]["value"] == "legacy"
    assert "Malformed tool event on line 2" in result[4]
    assert any(item["content"] == "Hello" for item in result[0])
    assert any("fixture_tool" in str(item) for item in result[0])
    assert events.read_text() == raw


@pytest.mark.skipif(not NATIVE_BINARY.exists(), reason="Build the Rust CLI to run native ACP.")
@pytest.mark.asyncio
async def test_native_acp_rejects_busy_prompt_without_gradio_sidecars(tmp_path, monkeypatch):
    from scripts import common

    fcntl = pytest.importorskip("fcntl")

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path / "runtime"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-lock-test")
    session_id, directory = common.ensure_session()
    lock_path = common.get_model_sessions_root() / f"{session_id}.lock"
    with lock_path.open("a") as lock:
        stream = common.relay_acp_subprocess(
            [str(NATIVE_BINARY), "acp"],
            request_payload={"prompt": "must not be accepted"},
            session_dir=directory,
            require_shared_history=True,
        )
        try:
            assert (await anext(stream))["type"] == "meta"
            # The handshake has released its lock. The worker must acquire it again.
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            events = [item async for item in stream]
        finally:
            await stream.aclose()
    assert any("busy" in item.get("message", "") for item in events)
    assert not (directory / "request.json").exists()
    assert not (directory / "messages.ndjson").exists()
    assert not (directory / "events.ndjson").exists()


@pytest.mark.skipif(not NATIVE_BINARY.exists(), reason="Build the Rust CLI to run native ACP.")
@pytest.mark.asyncio
async def test_native_acp_rejects_newer_transcript_after_handshake(tmp_path, monkeypatch):
    from scripts import common

    fcntl = pytest.importorskip("fcntl")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path / "runtime"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-stale-revision")
    monkeypatch.setenv("OPENROUTER_BASE_URL", "https://127.0.0.1:1")
    session_id, directory = common.ensure_session()
    model = common.get_model_sessions_root()
    stream = common.relay_acp_subprocess(
        [str(NATIVE_BINARY), "acp"],
        request_payload={"prompt": "must not be accepted"},
        session_dir=directory,
        require_shared_history=True,
    )
    try:
        selected = await anext(stream)
        assert selected["type"] == "meta"
        assert isinstance(selected["revision"], str)
        # A different writer finishes and releases its lock before prompt.send.
        with (model / f"{session_id}.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            (model / f"{session_id}.jsonl").write_text(
                '{"role":"user","content":"other client"}\n'
                '{"role":"assistant","content":"other reply"}\n'
            )
        events = [item async for item in stream]
    finally:
        await stream.aclose()
    assert any("changed after selection" in item.get("message", "") for item in events)
    assert not any(item["type"] == "turn_accepted" for item in events)
    assert not (directory / "request.json").exists()
    assert not (model / f"{session_id}.events.ndjson").exists()


@pytest.mark.skipif(not NATIVE_BINARY.exists(), reason="Build the Rust CLI to run native history.")
def test_pending_shared_turn_and_unimported_legacy_block_workspace_deletion(tmp_path, monkeypatch):
    import subprocess

    from scripts import common

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path / "runtime"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-handshake-only")
    monkeypatch.setenv("ALFRED_CLI_BIN", str(NATIVE_BINARY))
    common.workspace_command("create", "pending", "Pending")
    common.workspace_command("create", "legacy-space", "Legacy")
    session_id, directory = common.ensure_session()
    request = directory / "request.json"

    def handshake():
        process = subprocess.run(
            [str(NATIVE_BINARY), "acp"],
            input=json.dumps(
                {"type": "session.start", "session_id": session_id, "workspace_id": "pending"}
            )
            + '\n{"type":"session.close"}\n',
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
        assert json.loads(process.stdout.splitlines()[0])["type"] == "meta"

    handshake()
    with pytest.raises(RuntimeError, match="Workspace contains conversations"):
        common.workspace_command("delete", "pending")
    # Simulate a previously accepted first turn that failed before native storage.
    request.write_text('{"prompt":"failed first turn","workspace_id":"pending"}')
    (directory / "messages.ndjson").write_text('{"role":"user","content":"failed first turn"}\n')
    assert not common.is_legacy_session(session_id)
    assert not (common.get_model_sessions_root() / f"{session_id}.jsonl").exists()
    (directory / "events.ndjson").write_text('{"type":"error","message":"old failure"}\n')
    rows = common.session_command("list", "--workspace", "pending")
    assert [row["id"] for row in rows] == [session_id]
    shown = common.session_command("show", session_id, "--workspace", "pending")
    assert shown["messages"] == []
    assert shown["attempts"][0]["status"] == "failed"
    assert shown["attempts"][0]["prompt"] == "failed first turn"
    handshake()
    assert "failed first turn" in request.read_text()

    legacy = directory.parent / "legacy"
    legacy.mkdir()
    (legacy / "request.json").write_text('{"prompt":"original","workspace_id":"legacy-space"}')
    assert common.is_legacy_session("legacy")
    with pytest.raises(RuntimeError, match="Workspace contains legacy conversations"):
        common.workspace_command("delete", "legacy-space")


def test_history_selection_updates_directory_only_after_validating_target(tmp_path, monkeypatch):
    from app.app import _select_history

    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path / "runtime"))
    saved = tmp_path / "work"
    saved.mkdir()

    def backend(operation, *args):
        if operation == "list":
            return []
        return {
            "messages": [],
            "workspace_id": "general",
            "working_dir": {"saved": str(saved), "missing": str(tmp_path / "missing")}.get(args[0]),
        }

    monkeypatch.setattr("app.app.session_command", backend)
    assert _select_history("saved", "general", "old")[-1] == str(saved)
    rejected = _select_history("missing", "general", "old")
    # An unavailable directory leaves the history readable, but no active cwd.
    assert rejected[-1] == ""
    assert rejected[2] == "missing"
    assert rejected[3] == "error"
    assert "read-only" in rejected[4]
    assert rejected[8]["value"] == "missing"
    assert _select_history("unbound", "general", "old")[-1] == ""


def test_trace_rejects_symlinked_runtime_entries(tmp_path, monkeypatch):
    import gradio as gr

    from app.app import _inspect_trace

    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path / "runtime"))
    monkeypatch.setattr(
        "app.app.session_command", lambda *args: {"messages": [], "workspace_id": "general"}
    )
    directory = tmp_path / "runtime" / "sessions" / "trace"
    directory.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "full-trace.json"
    sentinel.write_text("synthetic sentinel")
    (directory / "events.ndjson").symlink_to(sentinel)
    with pytest.raises(gr.Error):
        _inspect_trace("trace")
    (directory / "events.ndjson").unlink()
    (directory / "artifacts").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        _inspect_trace("trace")
    assert sentinel.read_text() == "synthetic sentinel"


@pytest.mark.skipif(not NATIVE_BINARY.exists(), reason="Build the Rust CLI to run native history.")
def test_legacy_archive_catalog_and_recoverable_metadata(tmp_path, monkeypatch):
    from app.app import _load_session_into_state, get_deleted_sessions, get_sessions
    from scripts import common

    runtime = tmp_path / "runtime"
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(runtime))
    monkeypatch.setenv("ALFRED_SESSIONS_ROOT", str(tmp_path / "model"))
    monkeypatch.setenv("ALFRED_CLI_BIN", str(NATIVE_BINARY))
    archive = runtime / "sessions" / "archive"
    archive.mkdir(parents=True)
    request = archive / "request.json"
    original = '{"prompt":"Old conversation"}'
    request.write_text(original)
    (runtime / "workspaces.json").write_text(
        json.dumps({"work": {"name": "Work", "sessions": ["archive"]}})
    )
    assert not get_sessions("general")
    assert get_sessions("work")[0]["id"] == "archive"
    assert "Original model context is unavailable" in _load_session_into_state("archive", "work")[4]
    common.session_command("rename", "archive", "Saved archive", "--workspace", "work")
    assert get_sessions("work")[0]["prompt"] == "Saved archive"
    common.session_command("delete", "archive", "--workspace", "work")
    assert [item["id"] for item in get_deleted_sessions("work")] == ["archive"]
    assert not get_sessions("work")
    common.session_command("restore", "archive", "--workspace", "work")
    assert request.read_text() == original

    monkeypatch.setattr(common, "resolve_alfred_binary", lambda: None)
    assert get_sessions("work")[0]["prompt"] == "Saved archive"
    assert "Original model context is unavailable" in _load_session_into_state("archive", "work")[4]
