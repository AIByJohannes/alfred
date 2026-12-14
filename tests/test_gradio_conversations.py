"""Gradio conversations tests."""

import base64
import json

from tests.gradio_support import _write_session


def test_session_timestamp_is_human_readable():
    from app.conversations import _format_session_timestamp

    assert _format_session_timestamp("20260710T185819Z") == "10 Jul 2026, 18:58 UTC"
    assert _format_session_timestamp("unknown") == "unknown"


def test_workspaces_filter_and_remember_session_membership(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.conversations import _add_session_to_workspace, _create_workspace, get_sessions

    session_dir = tmp_path / "sessions" / "session-a"
    session_dir.mkdir(parents=True)
    (session_dir / "request.json").write_text(json.dumps({"prompt": "Workspace test"}))

    workspace_update = _create_workspace("Research")
    workspace_id = workspace_update["value"]
    _add_session_to_workspace(workspace_id, "session-a")

    assert [session["id"] for session in get_sessions(workspace_id)] == ["session-a"]
    assert get_sessions("general") == []


def test_new_chat_clears_view_state_but_keeps_persisted_sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.conversations import _clear_state, get_sessions

    _write_session(tmp_path, "20261019T120000Z-aaa", "Keep me")

    messages, session_id, artifacts, status, detail, *_rest = _clear_state("Session ready.")
    chatbot = _rest[-1]

    assert messages == []
    assert session_id is None
    assert artifacts == []
    assert status == "idle"
    assert detail == "Session ready."
    assert chatbot == []
    assert [s["id"] for s in get_sessions()] == ["20261019T120000Z-aaa"]


def test_fork_detaches_from_session_without_dropping_transcript():
    from app.conversations import _fork_session

    transcript = [{"role": "user", "content": "Hello"}]
    messages, session_id, *_rest = _fork_session(transcript, [], "general")

    assert messages == transcript
    assert session_id is None


def test_loading_history_restores_assistant_reply(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.conversations import _load_session_into_state

    session_dir = _write_session(tmp_path, "20261019T120000Z-bbb", "Hello")
    (session_dir / "messages.ndjson").write_text(
        json.dumps({"role": "user", "content": "Hello"}) + "\n"
    )
    (session_dir / "events.ndjson").write_text(
        "\n".join(
            [
                json.dumps({"type": "delta", "text": "Hi "}),
                json.dumps({"type": "delta", "text": "there"}),
                json.dumps({"type": "done", "result": "completed"}),
            ]
        )
        + "\n"
    )

    messages, *_rest = _load_session_into_state("20261019T120000Z-bbb", "general")

    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[1]["content"] == "Hi there"
    assert messages[1]["status"] == "done"


def test_loading_history_marks_failed_runs(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.conversations import _load_session_into_state

    session_dir = _write_session(tmp_path, "20261019T120000Z-ccc", "Hello")
    (session_dir / "messages.ndjson").write_text(
        json.dumps({"role": "user", "content": "Hello"}) + "\n"
    )
    (session_dir / "events.ndjson").write_text(
        "\n".join(
            [
                json.dumps({"type": "delta", "text": "partial"}),
                json.dumps({"type": "error", "message": "boom"}),
            ]
        )
        + "\n"
    )

    messages, *_rest = _load_session_into_state("20261019T120000Z-ccc", "general")

    assert messages[-1]["role"] == "assistant"
    assert messages[-1]["status"] == "error"


def test_history_restores_tool_activity(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.conversations import _load_session_into_state

    session_dir = _write_session(tmp_path, "20261019T120000Z-ddd", "Hello")
    (session_dir / "messages.ndjson").write_text(
        json.dumps({"role": "user", "content": "Hello"})
        + "\n"
        + json.dumps({"role": "assistant", "content": "Done", "status": "done"})
        + "\n"
    )
    (session_dir / "events.ndjson").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "meta",
                        "session_id": "20261019T120000Z-ddd",
                        "backend": "alfred-cli",
                    }
                ),
                json.dumps(
                    {
                        "type": "tool_request",
                        "name": "Read",
                        "arguments": {"path": "README.md"},
                    }
                ),
                json.dumps(
                    {
                        "type": "tool_result",
                        "name": "Read",
                        "output": "contents",
                        "is_error": False,
                    }
                ),
                json.dumps({"type": "delta", "content": "Done"}),
                json.dumps({"type": "done", "result": "completed"}),
            ]
        )
        + "\n"
    )

    messages, *_rest = _load_session_into_state("20261019T120000Z-ddd", "general")

    assert [message["role"] for message in messages] == [
        "user",
        "assistant",
        "assistant",
        "assistant",
    ]
    assert messages[1]["kind"] == "tool"
    assert messages[2]["kind"] == "tool"
    assert messages[3]["content"] == "Done"


def test_history_preserves_interleaved_deltas_and_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.conversations import _load_session_into_state

    session_dir = _write_session(tmp_path, "20261019T120500Z-eee", "Hello")
    (session_dir / "messages.ndjson").write_text(
        json.dumps({"role": "user", "content": "Hello"})
        + "\n"
        + json.dumps({"role": "assistant", "content": "beforeafter", "status": "done"})
        + "\n"
    )
    (session_dir / "events.ndjson").write_text(
        "\n".join(
            [
                json.dumps({"type": "meta", "session_id": "20261019T120500Z-eee"}),
                json.dumps({"type": "delta", "content": "before"}),
                json.dumps(
                    {
                        "type": "tool_request",
                        "name": "Read",
                        "arguments": {"path": "README.md"},
                    }
                ),
                json.dumps(
                    {
                        "type": "tool_result",
                        "name": "Read",
                        "output": "contents",
                        "is_error": False,
                    }
                ),
                json.dumps({"type": "delta", "content": "after"}),
                json.dumps({"type": "done", "result": "completed"}),
            ]
        )
        + "\n"
    )

    messages, *_rest = _load_session_into_state("20261019T120500Z-eee", "general")

    assert [message["role"] for message in messages] == [
        "user",
        "assistant",
        "assistant",
        "assistant",
        "assistant",
    ]
    assert messages[1]["content"] == "before"
    assert messages[2]["kind"] == "tool"
    assert messages[3]["kind"] == "tool"
    assert messages[4]["content"] == "after"


def test_history_keeps_two_turns_in_order(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.conversations import _load_session_into_state

    session_dir = _write_session(tmp_path, "20261019T121000Z-fff", "First")
    (session_dir / "messages.ndjson").write_text(
        "\n".join(
            [
                json.dumps({"role": "user", "content": "First"}),
                json.dumps({"role": "assistant", "content": "One", "status": "done"}),
                json.dumps({"role": "user", "content": "Second"}),
                json.dumps({"role": "assistant", "content": "Two", "status": "done"}),
            ]
        )
        + "\n"
    )
    (session_dir / "events.ndjson").write_text(
        "\n".join(
            [
                json.dumps({"type": "meta", "session_id": "20261019T121000Z-fff"}),
                json.dumps({"type": "delta", "content": "One"}),
                json.dumps({"type": "done", "result": "completed"}),
                json.dumps({"type": "meta", "session_id": "20261019T121000Z-fff"}),
                json.dumps({"type": "delta", "content": "Two"}),
                json.dumps({"type": "done", "result": "completed"}),
            ]
        )
        + "\n"
    )

    messages, *_rest = _load_session_into_state("20261019T121000Z-fff", "general")

    assert [(message["role"], message["content"]) for message in messages] == [
        ("user", "First"),
        ("assistant", "One"),
        ("user", "Second"),
        ("assistant", "Two"),
    ]


def test_history_handles_failed_startup_without_meta(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.conversations import _load_session_into_state

    session_dir = _write_session(tmp_path, "20261019T121500Z-ggg", "First")
    (session_dir / "messages.ndjson").write_text(
        "\n".join(
            [
                json.dumps({"role": "user", "content": "First"}),
                json.dumps({"role": "assistant", "content": "One", "status": "done"}),
                json.dumps({"role": "user", "content": "Second"}),
                json.dumps({"role": "assistant", "content": "Startup failed", "status": "error"}),
            ]
        )
        + "\n"
    )
    (session_dir / "events.ndjson").write_text(
        "\n".join(
            [
                json.dumps({"type": "meta", "session_id": "20261019T121500Z-ggg"}),
                json.dumps(
                    {
                        "type": "tool_request",
                        "name": "Read",
                        "arguments": {"path": "README.md"},
                    }
                ),
                json.dumps(
                    {
                        "type": "tool_result",
                        "name": "Read",
                        "output": "contents",
                        "is_error": False,
                    }
                ),
                json.dumps({"type": "delta", "content": "One"}),
                json.dumps({"type": "done", "result": "completed"}),
                json.dumps({"type": "error", "message": "failed to start"}),
            ]
        )
        + "\n"
    )

    messages, *_rest = _load_session_into_state("20261019T121500Z-ggg", "general")

    assert [(message["role"], message.get("kind")) for message in messages] == [
        ("user", None),
        ("assistant", "tool"),
        ("assistant", "tool"),
        ("assistant", None),
        ("user", None),
        ("assistant", None),
    ]
    assert [message["content"] for message in messages if message.get("kind") != "tool"] == [
        "First",
        "One",
        "Second",
        "Startup failed",
    ]
    assert "Read" in messages[1]["content"]
    assert "contents" in messages[2]["content"]
    assert messages[5]["status"] == "error"


def test_history_loader_uses_user_input_and_ignores_active_runs(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    import gradio as gr

    from app.app import demo
    from app.conversations import _load_session_into_state

    history_dep = next(
        dep
        for dep in demo.config["dependencies"]
        if (fn := demo.fns.get(dep["id"])) is not None
        and fn.fn
        and getattr(fn.fn, "__name__", "") == "_load_session_into_state"
    )
    assert [event for _target, event in history_dep["targets"]] == ["input"]
    assert history_dep["show_progress"] == "hidden"

    session_dir = _write_session(tmp_path, "20261204T120000Z-active", "Active turn")
    (session_dir / "messages.ndjson").write_text(
        json.dumps({"role": "user", "content": "Active turn"}) + "\n"
    )

    # Active status or active backend run must skip loading instead of resetting status to idle.
    for active_status in ("running", "waiting", "cancelling"):
        skipped = _load_session_into_state(
            "20261204T120000Z-active",
            "general",
            current_sid="20261204T120000Z-active",
            current_status=active_status,
        )
        assert all(item == gr.skip() for item in skipped)

    monkeypatch.setattr(
        "app.conversations.is_run_active", lambda sid: sid == "20261204T120000Z-active"
    )
    skipped_active = _load_session_into_state(
        "20261204T120000Z-active",
        "general",
        current_sid="20261204T120000Z-active",
        current_status="idle",
    )
    assert all(item == gr.skip() for item in skipped_active)
    restored = _load_session_into_state(
        "20261204T120000Z-active",
        "general",
        current_sid=None,
        current_status="idle",
    )
    assert restored[2:4] == ("20261204T120000Z-active", "running")

    # Deliberate selection when idle loads the saved transcript normally.
    monkeypatch.setattr("app.conversations.is_run_active", lambda _sid: False)
    loaded = _load_session_into_state(
        "20261204T120000Z-active",
        "general",
        current_sid=None,
        current_status="idle",
    )
    assert loaded[0] == [{"role": "user", "content": "Active turn", "status": None}]
    assert loaded[3] == "idle"


def test_switching_history_keeps_drafts_and_attachments_with_original_chat(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.conversations import _load_session_into_state

    chat_a = _write_session(tmp_path, "20261204T100000Z-chat-a", "Chat A")
    (chat_a / "messages.ndjson").write_text(
        json.dumps({"role": "user", "content": "Chat A"}) + "\n"
    )
    chat_b = _write_session(tmp_path, "20261204T110000Z-chat-b", "Chat B")
    (chat_b / "messages.ndjson").write_text(
        json.dumps({"role": "user", "content": "Chat B"}) + "\n"
    )
    attachment = tmp_path / "draft.png"
    attachment.write_bytes(b"\x89PNG\r\n\x1a\nfake")

    # Switching A -> B clears B's composer and stashes A's draft (text + attachment) under A.
    loaded_b = _load_session_into_state(
        "20261204T110000Z-chat-b",
        "general",
        current_sid="20261204T100000Z-chat-a",
        current_status="idle",
        current_prompt={"text": "Draft meant for A", "files": [str(attachment)]},
        drafts={},
    )
    prompt_update_b = loaded_b[10]
    drafts_after_b = loaded_b[11]
    assert prompt_update_b["value"] == {"text": "", "files": []}
    assert drafts_after_b == {
        "20261204T100000Z-chat-a": {
            "text": "Draft meant for A",
            "files": [str(attachment)],
        }
    }

    # Switching B -> A restores A's draft and pops it so submitting won't resurrect it later.
    loaded_a = _load_session_into_state(
        "20261204T100000Z-chat-a",
        "general",
        current_sid="20261204T110000Z-chat-b",
        current_status="idle",
        current_prompt={"text": "", "files": []},
        drafts=drafts_after_b,
    )
    assert loaded_a[10]["value"] == {
        "text": "Draft meant for A",
        "files": [str(attachment)],
    }
    assert loaded_a[11] == {}


async def test_reopening_chat_restores_sent_images_after_later_turns(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path / "runtime"))
    import sys

    from app.conversations import _load_session_into_state
    from app.submission import _handle_send_stream

    fake_acp = tmp_path / "fake_acp.py"
    fake_acp.write_text(
        "\n".join(
            [
                "import json, sys",
                "sid = None",
                "for line in sys.stdin:",
                "    msg = json.loads(line)",
                "    if msg.get('type') == 'session.start':",
                "        sid = msg['session_id']",
                "        meta = {'type': 'meta', 'session_id': sid, 'backend': 'alfred-cli'}",
                "        print(json.dumps(meta), flush=True)",
                "    elif msg.get('type') == 'prompt.send':",
                "        n_img = len(msg.get('images') or [])",
                "        text = f'Saw {n_img} img: {msg[\"prompt\"]}'",
                "        print(json.dumps({'type': 'delta', 'content': text}), flush=True)",
                "        print(json.dumps({'type': 'done', 'result': 'completed'}), flush=True)",
                "        break",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "scripts.fs_agent.select_fs_agent_backend",
        lambda _backend: ("alfred-cli", fake_acp),
    )
    monkeypatch.setattr(
        "scripts.fs_agent.build_alfred_acp_command",
        lambda cwd=None, binary_override=None: [sys.executable, str(fake_acp)],
    )
    monkeypatch.setattr(
        "app.conversations.session_command",
        lambda *args: (_ for _ in ()).throw(OSError("no backend cli")),
    )

    png_bytes = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    png_b64 = base64.b64encode(png_bytes).decode("ascii")
    png_path = tmp_path / "pixel.png"
    png_path.write_bytes(png_bytes)

    # Turn 1: send prompt with PNG
    turn1 = [
        item
        async for item in _handle_send_stream(
            {"text": "Describe this PNG", "files": [str(png_path)]},
            [],
            None,
            str(tmp_path),
            "auto",
            [],
            None,
            None,
            "general",
        )
    ]
    sid = turn1[-1][5]
    assert sid is not None
    assert f"data:image/png;base64,{png_b64}" in turn1[-1][0][0]["content"]

    # Turn 2: follow-up text-only turn overwrites request.json
    turn2 = [
        item
        async for item in _handle_send_stream(
            {"text": "Follow-up without image", "files": []},
            turn1[-1][0],
            None,
            str(tmp_path),
            "auto",
            [],
            sid,
            "alfred-cli",
            "general",
        )
    ]
    assert turn2[-1][3] == "done"

    # Reopen conversation and verify Turn 1 still displays the sent PNG alongside its prompt
    reopened_msgs = _load_session_into_state(sid, "general")[0]
    assert [m["role"] for m in reopened_msgs] == ["user", "assistant", "user", "assistant"]
    assert f"![image](data:image/png;base64,{png_b64})" in reopened_msgs[0]["content"]
    assert "Describe this PNG" in reopened_msgs[0]["content"]
    assert reopened_msgs[1]["content"] == "Saw 1 img: Describe this PNG"
    assert reopened_msgs[2]["content"] == "Follow-up without image"
    assert "data:image/" not in reopened_msgs[2]["content"]
    assert reopened_msgs[3]["content"] == "Saw 0 img: Follow-up without image"


def test_reopening_continued_shared_chat_keeps_backend_prefix_without_duplicates(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.conversations import _load_session_into_state

    sid = "20261204T150000Z-shared"
    session_dir = _write_session(tmp_path, sid, "Follow up from Web")
    (session_dir / "messages.ndjson").write_text(
        "\n".join(
            [
                json.dumps({"role": "user", "content": "Follow up from Web"}),
                json.dumps({"role": "assistant", "content": "Still violet", "status": "done"}),
            ]
        )
        + "\n"
    )
    (session_dir / "events.ndjson").write_text(
        "\n".join(
            [
                json.dumps({"type": "meta", "session_id": sid}),
                json.dumps(
                    {"type": "tool_request", "name": "Read", "arguments": {"path": "a.txt"}}
                ),
                json.dumps(
                    {"type": "tool_result", "name": "Read", "output": "ok", "is_error": False}
                ),
                json.dumps({"type": "delta", "content": "Still violet"}),
                json.dumps({"type": "done", "result": "completed"}),
            ]
        )
        + "\n"
    )

    backend_history = [
        {"role": "system", "content": "You are Alfred."},
        {"role": "user", "content": "Remember violet"},
        {"role": "assistant", "content": "Violet remembered"},
        {"role": "user", "content": "Follow up from Web"},
        {"role": "assistant", "content": "Still violet"},
    ]
    monkeypatch.setattr(
        "app.conversations.session_command",
        lambda *args: {"messages": backend_history} if args[0] == "show" else [],
    )

    reopened = _load_session_into_state(sid, "general")[0]
    assert [(m["role"], m.get("kind")) for m in reopened] == [
        ("user", None),
        ("assistant", None),
        ("user", None),
        ("assistant", "tool"),
        ("assistant", "tool"),
        ("assistant", None),
    ]
    assert [m["content"] for m in reopened if m.get("kind") != "tool"] == [
        "Remember violet",
        "Violet remembered",
        "Follow up from Web",
        "Still violet",
    ]


def test_merge_handles_repeated_prompts_and_unpersisted_web_errors():
    from app.transcript import merge_backend_and_local_messages

    # Repeated user prompt across TUI + Web keeps both turns in order without duplication.
    backend = [
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Hi from TUI"},
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Hi from Web"},
    ]
    local = [
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Hi from Web", "status": "done"},
    ]
    merged = merge_backend_and_local_messages(backend, local)
    assert [(m["role"], m["content"]) for m in merged] == [
        ("user", "Hello"),
        ("assistant", "Hi from TUI"),
        ("user", "Hello"),
        ("assistant", "Hi from Web"),
    ]

    # A failed Web turn not persisted to backend is appended after the backend prefix.
    backend_only_prior = [
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Hi from TUI"},
    ]
    local_failed = [
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Startup failed", "status": "error"},
    ]
    merged_failed = merge_backend_and_local_messages(backend_only_prior, local_failed)
    assert [(m["role"], m["content"]) for m in merged_failed] == [
        ("user", "Hello"),
        ("assistant", "Hi from TUI"),
        ("user", "Hello"),
        ("assistant", "Startup failed"),
    ]


def test_backend_message_rendering_preserves_tool_calls_and_results_in_order():
    from app.transcript import render_backend_messages

    backend = [
        {"role": "system", "content": "You are Alfred."},
        {
            "role": "user",
            "content": [
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": "image/png", "data": "YWJj"},
                }
            ],
        },
        {"role": "user", "content": "Inspect README"},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Reading README now."},
                {"type": "tool_use", "id": "call_1", "name": "Read", "input": {"path": "README"}},
            ],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "call_1",
                    "content": "hello world",
                    "is_error": False,
                }
            ],
        },
        {"role": "assistant", "content": "All set."},
    ]

    rendered = render_backend_messages(backend)
    assert [(m["role"], m.get("kind")) for m in rendered] == [
        ("user", None),
        ("assistant", None),
        ("assistant", "tool"),
        ("assistant", "tool"),
        ("assistant", None),
    ]
    assert "![image](data:image/png;base64,YWJj)" in rendered[0]["content"]
    assert "Inspect README" in rendered[0]["content"]
    assert rendered[1]["content"] == "Reading README now."
    assert "🔧 **Read**" in rendered[2]["content"]
    assert "✅ **Read**" in rendered[3]["content"]
    assert "hello world" in rendered[3]["content"]
    assert rendered[4]["content"] == "All set."


def test_failed_navigation_preserves_prior_selection_and_resets_radio(tmp_path, monkeypatch):
    import gradio as gr

    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.conversations import _load_session_into_state

    prior_sid = "20261207T100000Z-keep"
    _write_session(tmp_path, prior_sid, "Keep me")

    def fake_session_command(*args):
        if args[0] == "show":
            if args[1] == "hidden-chat":
                raise RuntimeError("Conversation is deleted; restore it first")
            raise RuntimeError("Conversation does not exist")
        return []

    monkeypatch.setattr("app.conversations.session_command", fake_session_command)

    for bad_sid in ("missing-chat", "../escape"):
        result = _load_session_into_state(
            bad_sid,
            "general",
            current_sid=prior_sid,
            current_status="idle",
            current_prompt={"text": "unsent draft", "files": []},
            drafts={"other": {"text": "x", "files": []}},
        )
        assert result[0] == gr.skip()
        assert result[2] == gr.skip()
        assert result[3] == "error"
        assert "previous selection is preserved" in result[4]
        assert result[8]["value"] == prior_sid
        assert result[9] == gr.skip()
        assert result[10] == gr.skip()
        assert result[11] == gr.skip()

    deleted_result = _load_session_into_state(
        "hidden-chat",
        "general",
        current_sid=prior_sid,
        current_status="idle",
    )
    assert deleted_result[0] == gr.skip()
    assert deleted_result[3] == "error"
    assert "deleted" in deleted_result[4].lower()
    assert deleted_result[8]["value"] == prior_sid


def test_gradio_delete_and_restore_conversation_controls(tmp_path, monkeypatch):
    import gradio as gr
    import pytest

    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.app import demo
    from app.conversations import _delete_chat, _restore_chat

    button_labels = {
        comp.get("props", {}).get("value")
        for comp in demo.config["components"]
        if comp["type"] == "button"
    }
    dropdown_labels = {
        comp.get("props", {}).get("label")
        for comp in demo.config["components"]
        if comp["type"] == "dropdown"
    }
    assert "Delete conversation" in button_labels
    assert "Restore conversation" in button_labels
    assert "Deleted conversations" in dropdown_labels

    state = {
        "chat-1": {
            "id": "chat-1",
            "prompt": "Saved chat",
            "timestamp": "2026-12-07T10:00:00Z",
            "deleted": False,
            "workspace_id": "general",
        }
    }

    def fake_session_command(*args):
        op = args[0]
        if op == "list":
            return list(state.values())
        if op == "delete":
            state[args[1]]["deleted"] = True
            return {"id": args[1], "deleted": True}
        if op == "restore":
            state[args[1]]["deleted"] = False
            return {"id": args[1], "deleted": False}
        raise RuntimeError(f"unexpected {args}")

    monkeypatch.setattr("app.conversations.session_command", fake_session_command)
    monkeypatch.setattr(
        "app.conversations.workspace_command",
        lambda *args: {"general": {"name": "General", "sessions": []}},
    )

    with pytest.raises(gr.Error, match="still running"):
        _delete_chat("chat-1", "general", current_status="running")

    deleted = _delete_chat("chat-1", "general", current_status="idle")
    assert deleted[1] is None
    assert deleted[9]["choices"] == []
    assert [choice[1] for choice in deleted[12]["choices"]] == ["chat-1"]

    restored_hist, restored_deleted, status, detail = _restore_chat(
        "chat-1", None, "general", current_status="idle"
    )
    assert [choice[1] for choice in restored_hist["choices"]] == ["chat-1"]
    assert restored_deleted["choices"] == []
    assert status == "done"
    assert "restored" in detail.lower()


def test_session_timestamp_parses_rfc3339_and_sorts_mixed_sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.conversations import _format_session_timestamp, get_sessions

    assert _format_session_timestamp("2026-12-06T15:30:00Z") == "06 Dec 2026, 15:30 UTC"

    _write_session(tmp_path, "20261205T100000Z-older", "Older web chat")
    monkeypatch.setattr(
        "app.conversations.session_command",
        lambda *args: [
            {
                "id": "tui-newer",
                "prompt": "Newer TUI chat",
                "timestamp": "2026-12-06T15:30:00Z",
                "deleted": False,
                "workspace_id": "general",
            }
        ],
    )
    monkeypatch.setattr(
        "app.conversations.workspace_command",
        lambda *args: {"general": {"name": "General", "sessions": []}},
    )

    sessions = get_sessions("general")
    assert [s["id"] for s in sessions] == ["tui-newer", "20261205T100000Z-older"]


def test_loading_history_preserves_cancelled_partial_reply(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.conversations import _load_session_into_state
    from app.transcript import replay_local_messages

    session_dir = _write_session(tmp_path, "20261211T105600Z-cancelled", "Explain this")
    (session_dir / "messages.ndjson").write_text(
        json.dumps({"role": "user", "content": "Explain this"})
        + "\n"
        + json.dumps({"role": "assistant", "content": "Partial answer", "status": "cancelled"})
        + "\n",
        encoding="utf-8",
    )
    events = [
        {"type": "meta", "session_id": "20261211T105600Z-cancelled", "backend": "alfred-cli"},
        {"type": "delta", "content": "Partial "},
        {"type": "delta", "content": "answer"},
        {"type": "done", "result": "cancelled"},
    ]
    (session_dir / "events.ndjson").write_text(
        "\n".join(json.dumps(ev) for ev in events) + "\n",
        encoding="utf-8",
    )

    messages, *_rest = _load_session_into_state("20261211T105600Z-cancelled", "general")

    assert messages == [
        {"role": "user", "content": "Explain this", "status": None},
        {"role": "assistant", "content": "Partial answer", "status": "cancelled"},
    ]

    # Also verify replay when a session only recorded events (no messages.ndjson entries)
    # and when turn 1 completed before turn 2 was cancelled.
    legacy = replay_local_messages(session_dir, {"prompt": "Explain this"}, events, [])
    assert legacy[-1] == {"role": "assistant", "content": "Partial answer", "status": "cancelled"}

    two_turn_events = [
        {"type": "meta", "session_id": "20261211T105600Z-cancelled"},
        {"type": "delta", "content": "First answer"},
        {"type": "done", "result": "completed"},
        {"type": "meta", "session_id": "20261211T105600Z-cancelled"},
        {"type": "delta", "content": "Second partial"},
        {"type": "done", "result": "cancelled"},
    ]
    two_turn = replay_local_messages(
        session_dir,
        {"prompt": "First"},
        two_turn_events,
        [
            {"role": "user", "content": "First"},
            {"role": "assistant", "content": "First answer", "status": "done"},
            {"role": "user", "content": "Second"},
            {"role": "assistant", "content": "Second partial", "status": "cancelled"},
        ],
    )
    assert [(m["role"], m["content"], m["status"]) for m in two_turn] == [
        ("user", "First", None),
        ("assistant", "First answer", "done"),
        ("user", "Second", None),
        ("assistant", "Second partial", "cancelled"),
    ]
