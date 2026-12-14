import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from models import FS_AGENT_BACKEND_ALFRED
from scripts.common import (
    append_message,
    build_alfred_acp_command,
    build_alfred_run_command,
    ensure_session,
    format_sse_event,
    get_alfred_home,
    get_backend_sessions_root,
    get_default_cwd,
    get_messages_path,
    get_repo_root,
    get_runtime_root,
    parse_cli_event,
    relay_acp_subprocess,
    select_fs_agent_backend,
)


def test_ensure_session_creates_runtime_tree(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))

    session_id, session_dir = ensure_session()

    assert session_id
    assert session_dir == tmp_path / "sessions" / session_id
    assert (session_dir / "artifacts").is_dir()


def test_alfred_home_defaults_runtime_sessions_and_models(tmp_path, monkeypatch):
    from transcription.config import TranscriptionConfig

    alfred_home = tmp_path / "dot-alfred"
    monkeypatch.setenv("ALFRED_HOME", str(alfred_home))
    monkeypatch.delenv("ALFRED_RUNTIME_ROOT", raising=False)
    monkeypatch.delenv("ALFRED_SESSIONS_ROOT", raising=False)

    assert get_alfred_home() == alfred_home
    assert get_runtime_root() == alfred_home / "runtime"
    assert get_backend_sessions_root() == alfred_home / "sessions"
    assert TranscriptionConfig().cache_dir == str(alfred_home / "models" / "transcription")

    monkeypatch.delenv("ALFRED_HOME", raising=False)
    assert get_alfred_home() == Path.home() / ".alfred"


def test_default_cwd_uses_tmpdir_instead_of_repo_root(tmp_path, monkeypatch):
    custom_tmp = tmp_path / "custom-tmp"
    custom_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(custom_tmp))

    assert get_default_cwd() == custom_tmp
    assert get_default_cwd() != get_repo_root()


@pytest.mark.anyio
async def test_relay_acp_subprocess_defaults_cwd_to_tmpdir(tmp_path, monkeypatch):
    custom_tmp = tmp_path / "default-workspace"
    custom_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(custom_tmp))
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path / "runtime"))

    session_id, session_dir = ensure_session("acp-default-cwd")
    fake_server = tmp_path / "fake_acp_cwd.py"
    fake_server.write_text(
        """
import json
import os
import sys

for raw_line in sys.stdin:
    message = json.loads(raw_line)
    if message["type"] == "session.start":
        print(json.dumps({
            "type": "meta",
            "session_id": message["session_id"],
            "cwd": message["cwd"],
            "process_cwd": os.getcwd(),
            "backend": "fake",
            "transport": "acp",
            "version": "1",
        }), flush=True)
    elif message["type"] == "prompt.send":
        print(json.dumps({"type": "done", "result": "completed"}), flush=True)
    elif message["type"] == "session.close":
        break
""".lstrip(),
        encoding="utf-8",
    )

    events = []
    async for payload in relay_acp_subprocess(
        [sys.executable, str(fake_server)],
        session_dir=session_dir,
        request_payload={"type": "fs-agent", "prompt": "hi", "session_id": session_id},
        cwd=None,
    ):
        events.append(payload)

    meta = events[0]
    assert meta["type"] == "meta"
    assert Path(meta["cwd"]).resolve() == custom_tmp.resolve()
    assert Path(meta["process_cwd"]).resolve() == custom_tmp.resolve()


def test_format_sse_event_uses_event_name():
    payload = {"type": "delta", "content": "hello"}

    formatted = format_sse_event(payload)

    assert formatted.startswith("event: delta")
    assert '"content": "hello"' in formatted


def test_parse_cli_event_falls_back_to_delta():
    payload = parse_cli_event("plain text line")

    assert payload == {"type": "delta", "content": "plain text line"}


def test_build_alfred_run_command_prefers_env_override(tmp_path, monkeypatch):
    binary = tmp_path / "alfred"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setenv("ALFRED_CLI_BIN", str(binary))

    command = build_alfred_run_command("ship it", cwd="/tmp/repo")

    assert command[:3] == [str(binary), "run", "--jsonl"]
    assert command[3:5] == ["--prompt", "ship it"]
    assert command[-2:] == ["--cwd", "/tmp/repo"]


def test_build_alfred_run_command_errors_when_missing(monkeypatch):
    monkeypatch.setattr("scripts.common.resolve_alfred_binary", lambda: None)

    with pytest.raises(FileNotFoundError):
        build_alfred_run_command("ship it")


def test_build_alfred_run_command_omits_cwd_when_none(tmp_path, monkeypatch):
    binary = tmp_path / "alfred"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setenv("ALFRED_CLI_BIN", str(binary))

    command = build_alfred_run_command("do it")

    assert command[:3] == [str(binary), "run", "--jsonl"]
    assert command[3:5] == ["--prompt", "do it"]
    assert "--cwd" not in command


def test_build_alfred_acp_command_uses_binary_and_cwd(tmp_path, monkeypatch):
    binary = tmp_path / "alfred"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setenv("ALFRED_CLI_BIN", str(binary))

    command = build_alfred_acp_command(cwd="/tmp/repo")

    assert command == [str(binary), "acp", "--cwd", "/tmp/repo"]


def test_build_alfred_acp_command_omits_cwd_when_none(tmp_path, monkeypatch):
    binary = tmp_path / "alfred"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setenv("ALFRED_CLI_BIN", str(binary))

    assert build_alfred_acp_command() == [str(binary), "acp"]


def test_build_alfred_run_command_includes_session_id(tmp_path, monkeypatch):
    binary = tmp_path / "alfred"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setenv("ALFRED_CLI_BIN", str(binary))

    command = build_alfred_run_command(
        "ship it",
        cwd="/tmp/repo",
        session_id="test-session-123",
    )

    assert command[:3] == [str(binary), "run", "--jsonl"]
    assert "--session-id" in command
    session_idx = command.index("--session-id")
    assert command[session_idx + 1] == "test-session-123"


def test_select_fs_agent_backend_auto_prefers_cli(monkeypatch):
    fake_binary = Path("/usr/bin/alfred")
    monkeypatch.setattr("scripts.common.resolve_alfred_binary", lambda: fake_binary)

    backend, resolved = select_fs_agent_backend("auto")

    assert backend == FS_AGENT_BACKEND_ALFRED
    assert resolved == fake_binary


def test_select_fs_agent_backend_auto_reports_missing_cli(monkeypatch):
    monkeypatch.setattr("scripts.common.resolve_alfred_binary", lambda: None)

    backend, resolved = select_fs_agent_backend("auto")

    assert backend == FS_AGENT_BACKEND_ALFRED
    assert resolved is None


def test_select_fs_agent_backend_explicit_alfred_reports_missing_cli(monkeypatch):
    monkeypatch.setattr("scripts.common.resolve_alfred_binary", lambda: None)

    backend, resolved = select_fs_agent_backend(FS_AGENT_BACKEND_ALFRED)

    assert backend == FS_AGENT_BACKEND_ALFRED
    assert resolved is None


@pytest.mark.asyncio
async def test_relay_acp_subprocess_streams_and_persists_protocol_events(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    session_id, session_dir = ensure_session("acp-test")
    fake_server = tmp_path / "fake_acp_server.py"
    fake_server.write_text(
        """
import json
import sys

active_session = None

for raw_line in sys.stdin:
    message = json.loads(raw_line)
    if message["type"] == "session.start":
        active_session = message["session_id"]
        print(json.dumps({
            "type": "meta",
            "session_id": active_session,
            "cwd": message["cwd"],
            "backend": "fake",
            "transport": "acp",
            "version": "1",
        }), flush=True)
    elif message["type"] == "prompt.send":
        print(json.dumps({
            "type": "delta",
            "content": f"echo: {message['prompt']}",
        }), flush=True)
        print(json.dumps({"type": "done", "result": "completed"}), flush=True)
    elif message["type"] == "session.close":
        break
""".lstrip(),
        encoding="utf-8",
    )

    request_payload = {
        "type": "fs-agent",
        "prompt": "test prompt",
        "cwd": str(tmp_path),
        "session_id": session_id,
        "backend": "alfred-cli",
        "transport": "acp",
    }

    events = []
    async for payload in relay_acp_subprocess(
        [sys.executable, str(fake_server)],
        session_dir=session_dir,
        request_payload=request_payload,
        cwd=str(tmp_path),
    ):
        events.append(payload)

    assert [payload["type"] for payload in events] == ["meta", "delta", "done"]
    assert events[0]["session_id"] == session_id
    assert events[1]["content"] == "echo: test prompt"
    assert json.loads((session_dir / "result.json").read_text()) == {
        "type": "done",
        "result": "completed",
        "session_id": session_id,
    }
    assert (session_dir / "request.json").exists()


def test_append_message_persists_to_file(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    session_id, session_dir = ensure_session()
    messages_path = get_messages_path(session_dir)

    assert not messages_path.exists()

    append_message(session_dir, "user", "Hello Alfred")
    assert messages_path.exists()

    with open(messages_path) as f:
        msgs = [json.loads(line) for line in f if line.strip()]

    assert len(msgs) == 1
    assert msgs[0]["role"] == "user"
    assert msgs[0]["content"] == "Hello Alfred"


@pytest.mark.asyncio
async def test_relay_acp_subprocess_forwards_images(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    session_id, session_dir = ensure_session("acp-images")
    fake_server = tmp_path / "fake_acp_images.py"
    fake_server.write_text(
        """
import json
import sys

for raw_line in sys.stdin:
    message = json.loads(raw_line)
    if message["type"] == "session.start":
        print(json.dumps({"type": "meta", "session_id": message["session_id"]}), flush=True)
    elif message["type"] == "prompt.send":
        print(json.dumps({
            "type": "delta",
            "content": f"images={len(message.get('images', []))}",
        }), flush=True)
        print(json.dumps({"type": "done", "result": "completed"}), flush=True)
    elif message["type"] == "session.close":
        break
""".lstrip(),
        encoding="utf-8",
    )

    request_payload = {
        "type": "fs-agent",
        "prompt": "describe",
        "session_id": session_id,
        "images": [{"media_type": "image/png", "data": "YWJj"}],
    }

    events = []
    async for payload in relay_acp_subprocess(
        [sys.executable, str(fake_server)],
        session_dir=session_dir,
        request_payload=request_payload,
        cwd=str(tmp_path),
    ):
        events.append(payload)

    assert any(
        payload.get("content") == "images=1" for payload in events if payload["type"] == "delta"
    )


@pytest.mark.asyncio
async def test_relay_acp_ignores_stderr_on_success_and_persists_reply(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    _, session_dir = ensure_session("acp-stderr")
    fake_server = tmp_path / "fake_acp_stderr.py"
    fake_server.write_text(
        """
import json
import sys

print("diagnostic noise", file=sys.stderr, flush=True)
for raw_line in sys.stdin:
    message = json.loads(raw_line)
    if message["type"] == "session.start":
        print(json.dumps({"type": "meta", "session_id": message["session_id"]}), flush=True)
    elif message["type"] == "prompt.send":
        print(json.dumps({"type": "delta", "content": "hello"}), flush=True)
        print(json.dumps({"type": "done", "result": "completed"}), flush=True)
    elif message["type"] == "session.close":
        break
""".lstrip(),
        encoding="utf-8",
    )

    events = [
        payload
        async for payload in relay_acp_subprocess(
            [sys.executable, str(fake_server)],
            session_dir=session_dir,
            request_payload={
                "type": "fs-agent",
                "prompt": "say hello",
                "session_id": "acp-stderr",
            },
            cwd=str(tmp_path),
        )
    ]

    assert not any(payload["type"] == "error" for payload in events)
    messages = [
        json.loads(line)
        for line in get_messages_path(session_dir).read_text().splitlines()
        if line.strip()
    ]
    assert messages[-1] == {
        "role": "assistant",
        "content": "hello",
        "status": "done",
    }


@pytest.mark.asyncio
async def test_relay_acp_subprocess_cleans_up_on_cancellation(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    _, session_dir = ensure_session("acp-cancel")
    fake_server = tmp_path / "fake_acp_cancel.py"
    pid_file = tmp_path / "server.pid"
    fake_server.write_text(
        f"""
import json
import os
import sys
import time

with open({str(pid_file)!r}, "w", encoding="utf-8") as handle:
    handle.write(str(os.getpid()))
    handle.flush()

print(json.dumps({{"type": "meta", "session_id": "acp-cancel"}}), flush=True)
time.sleep(30)
""".lstrip(),
        encoding="utf-8",
    )

    stream = relay_acp_subprocess(
        [sys.executable, str(fake_server)],
        session_dir=session_dir,
        request_payload={"type": "fs-agent", "prompt": "wait", "session_id": "acp-cancel"},
        cwd=str(tmp_path),
    )
    first = await anext(stream)
    assert first["type"] == "meta"
    await stream.aclose()

    pid = int(pid_file.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("second_turn", [False, True])
async def test_acp_eof_is_failure_even_after_an_earlier_success(tmp_path, monkeypatch, second_turn):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    _, session_dir = ensure_session("broken-stream")
    if second_turn:
        (session_dir / "result.json").write_text('{"type":"done","result":"completed"}')
    server = tmp_path / "broken.py"
    server.write_text(
        'import json; print(json.dumps({"type":"delta","content":"partial"}), flush=True)'
    )
    events = [
        item
        async for item in relay_acp_subprocess(
            [sys.executable, str(server)],
            session_dir=session_dir,
            request_payload={"prompt": "hello"},
            cwd=str(tmp_path),
        )
    ]
    assert events[-1]["type"] == "error"
    assert not any(item["type"] == "done" for item in events)
    assert json.loads((session_dir / "result.json").read_text())["type"] == "error"
    messages = [
        json.loads(line) for line in get_messages_path(session_dir).read_text().splitlines()
    ]
    assert messages[-1]["content"] == "partial"
    assert messages[-1]["status"] == "error"


@pytest.mark.asyncio
async def test_acp_stop_keeps_stdin_open_and_prevents_overlapping_turns(tmp_path, monkeypatch):
    from scripts.common import cancel_run

    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    _, session_dir = ensure_session("live-stop")
    server = tmp_path / "live.py"
    server.write_text(
        """
import json, sys
for line in sys.stdin:
    message = json.loads(line)
    if message['type'] == 'prompt.send':
        print(json.dumps({'type':'delta', 'content':'partial'}), flush=True)
    elif message['type'] == 'session.cancel':
        print(json.dumps({'type':'done', 'result':'cancelled'}), flush=True)
    elif message['type'] == 'session.close':
        break
"""
    )
    stream = relay_acp_subprocess(
        [sys.executable, str(server)],
        session_dir=session_dir,
        request_payload={"prompt": "wait"},
        cwd=str(tmp_path),
    )
    assert (await anext(stream))["content"] == "partial"
    duplicate = [
        item
        async for item in relay_acp_subprocess(
            [sys.executable, str(server)],
            session_dir=session_dir,
            request_payload={"prompt": "overlap"},
            cwd=str(tmp_path),
        )
    ]
    assert duplicate[0]["type"] == "error"
    assert cancel_run("live-stop")
    events = await asyncio.wait_for(_collect_events(stream), timeout=3)
    assert events[-1]["result"] == "cancelled"
    assert not cancel_run("live-stop")
    messages = [
        json.loads(line) for line in get_messages_path(session_dir).read_text().splitlines()
    ]
    assert len(messages) == 2
    assert messages[-1] == {"role": "assistant", "content": "partial", "status": "cancelled"}


async def _collect_events(stream):
    return [item async for item in stream]


@pytest.mark.parametrize("session_id", ["../escape", "/absolute", "a/b", "..", "x" * 129])
def test_session_identity_cannot_escape_storage(tmp_path, monkeypatch, session_id):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    with pytest.raises(ValueError, match="identity"):
        ensure_session(session_id)


@pytest.mark.asyncio
async def test_clarification_answers_resume_the_same_acp_process(tmp_path, monkeypatch):
    from scripts.common import answer_question, pending_question

    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    _, session_dir = ensure_session("question-run")
    server = tmp_path / "question.py"
    server.write_text(
        """
import json, sys
for line in sys.stdin:
    message = json.loads(line)
    if message['type'] == 'prompt.send':
        print(json.dumps({'type':'question','question_id':'q1',
                          'question':'Which?','choices':['A','B']}), flush=True)
    elif message['type'] == 'question.answer':
        print(json.dumps({'type':'tool_result','name':'ask_user',
                          'output':json.dumps(message),'is_error':False}), flush=True)
        print(json.dumps({'type':'done','result':'completed'}), flush=True)
    elif message['type'] == 'session.close':
        break
"""
    )
    stream = relay_acp_subprocess(
        [sys.executable, str(server)],
        session_dir=session_dir,
        request_payload={"prompt": "choose"},
        cwd=str(tmp_path),
    )
    assert (await anext(stream))["type"] == "question"
    question = pending_question("question-run")
    assert question is not None
    assert question["question_id"] == "q1"
    assert not answer_question("question-run", "wrong-id", "B")
    assert not answer_question("question-run", "q1", "  ")
    assert answer_question("question-run", "q1", "Exact custom answer\nλ")
    result = await asyncio.wait_for(_collect_events(stream), 3)
    sent = json.loads(result[0]["output"])
    assert sent == {
        "type": "question.answer",
        "question_id": "q1",
        "answer": "Exact custom answer\nλ",
    }
    assert result[-1]["result"] == "completed"
    assert pending_question("question-run") is None


def test_ensure_session_avoids_backend_session_collision(tmp_path, monkeypatch):
    import uuid

    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path / "runtime"))
    backend_root = tmp_path / "backend-sessions"
    backend_root.mkdir(parents=True)
    monkeypatch.setenv("ALFRED_SESSIONS_ROOT", str(backend_root))
    monkeypatch.setattr("scripts.common.timestamp", lambda: "20261207T120000Z")

    colliding = uuid.UUID("11111111-1111-1111-1111-111111111111")
    fresh = uuid.UUID("22222222-2222-2222-2222-222222222222")
    (backend_root / f"20261207T120000Z-{colliding.hex[:8]}.jsonl").write_text(
        '{"role":"user","content":"Keep me"}\n', encoding="utf-8"
    )
    generated = iter([colliding, fresh])
    monkeypatch.setattr("scripts.common.uuid4", lambda: next(generated))

    session_id, session_dir = ensure_session()
    assert session_id == f"20261207T120000Z-{fresh.hex[:8]}"
    assert session_dir.is_dir()
    assert (backend_root / f"20261207T120000Z-{colliding.hex[:8]}.jsonl").read_text(
        encoding="utf-8"
    ) == '{"role":"user","content":"Keep me"}\n'


@pytest.mark.asyncio
async def test_acp_stop_uses_single_deadline_while_subprocess_keeps_streaming(
    tmp_path, monkeypatch
):
    import os
    import time

    from scripts.common import cancel_run

    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setattr("scripts.common._CANCEL_TIMEOUT_SECONDS", 0.25)
    _, session_dir = ensure_session("streaming-stop")
    pid_file = tmp_path / "child.pid"
    server = tmp_path / "keep_streaming.py"
    server.write_text(
        f"""
import json, os, sys, time
from pathlib import Path

Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
for line in sys.stdin:
    message = json.loads(line)
    if message["type"] == "prompt.send":
        print(json.dumps({{"type": "delta", "content": "start"}}), flush=True)
    elif message["type"] == "session.cancel":
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            print(json.dumps({{"type": "delta", "content": "."}}), flush=True)
            time.sleep(0.03)
        print(json.dumps({{"type": "done", "result": "completed"}}), flush=True)
        break
""",
        encoding="utf-8",
    )
    stream = relay_acp_subprocess(
        [sys.executable, str(server)],
        session_dir=session_dir,
        request_payload={"prompt": "stream forever"},
        cwd=str(tmp_path),
    )
    first = await anext(stream)
    assert first["type"] == "delta"
    assert first["content"] == "start"

    started = time.monotonic()
    assert cancel_run("streaming-stop")
    events = await asyncio.wait_for(_collect_events(stream), timeout=1.5)
    elapsed = time.monotonic() - started

    assert elapsed < 1.2
    assert any(ev.get("type") == "state" and ev.get("status") == "cancelling" for ev in events)
    assert events[-1]["type"] == "done"
    assert events[-1]["result"] == "cancelled"
    assert not cancel_run("streaming-stop")

    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)

    messages = [
        json.loads(line) for line in get_messages_path(session_dir).read_text().splitlines()
    ]
    assert messages[-1]["role"] == "assistant"
    assert messages[-1]["content"].startswith("start")
    assert messages[-1]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_acp_stop_preserves_genuine_child_completion_before_deadline(tmp_path, monkeypatch):
    from scripts.common import cancel_run

    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setattr("scripts.common._CANCEL_TIMEOUT_SECONDS", 2.0)
    _, session_dir = ensure_session("completes-after-stop")
    server = tmp_path / "finish_fast.py"
    server.write_text(
        """
import json, sys
for line in sys.stdin:
    message = json.loads(line)
    if message["type"] == "prompt.send":
        print(json.dumps({"type": "delta", "content": "partial"}), flush=True)
    elif message["type"] == "session.cancel":
        print(json.dumps({"type": "delta", "content": " finished"}), flush=True)
        print(json.dumps({"type": "done", "result": "completed"}), flush=True)
    elif message["type"] == "session.close":
        break
""",
        encoding="utf-8",
    )
    stream = relay_acp_subprocess(
        [sys.executable, str(server)],
        session_dir=session_dir,
        request_payload={"prompt": "almost done"},
        cwd=str(tmp_path),
    )
    assert (await anext(stream))["content"] == "partial"
    assert cancel_run("completes-after-stop")
    events = await asyncio.wait_for(_collect_events(stream), timeout=2.0)

    assert events[-1]["type"] == "done"
    assert events[-1]["result"] == "completed"
    result_record = json.loads((session_dir / "result.json").read_text(encoding="utf-8"))
    assert result_record["result"] == "completed"
    messages = [
        json.loads(line) for line in get_messages_path(session_dir).read_text().splitlines()
    ]
    assert messages[-1] == {
        "role": "assistant",
        "content": "partial finished",
        "status": "done",
    }
