import base64
import inspect
import json
from pathlib import Path

# ===================== TDD CONTRACTS FOR GRADIO MIGRATION =====================
# These tests are written FIRST (TDD). They must fail against the old PyShiny
# implementation and pass after the full Gradio replacement with:
#   import gradio as gr
#   with gr.Blocks(theme=gr.Theme.from_hub("d8ahazard/rd_blue")) as demo:
# No PyShiny symbols may remain in app/app.py or other tracked files.
# Local caches (.venv, .alfred-runtime) will be cleaned to eliminate all traces.


def test_app_exports_gradio_blocks():
    from app.app import app, demo

    assert demo is not None
    # app should be the same launchable object for convenience/compat
    assert app is demo or app is not None

    import gradio as gr

    # demo must be (or wrap) a Gradio Blocks interface
    assert isinstance(demo, gr.Blocks) or hasattr(demo, "launch")


def test_app_uses_required_theme():
    import app.app as appmod

    src = inspect.getsource(appmod)
    assert "gr.themes.Monochrome()" in src or "gr.themes.Base()" in src


def test_app_has_core_controls():
    import app.app as appmod

    src = inspect.getsource(appmod)

    # Essential control names / labels must be present in the Gradio UI definition
    # (MultimodalTextbox now provides text + image attach + submit natively,
    # so separate image_upload / send_btn controls were removed.)
    required = [
        "prompt",
        "cwd",
        "fs_backend",
        "multimodal",
        "clear_btn",
        "new_session_btn",
        "history_radio",
        "status",
        "messages",
        "artifacts",
        "chatbot",
    ]
    lower_src = src.lower()
    for name in required:
        assert name in lower_src or name in src


def test_send_prompt_is_async():
    import app.app as appmod

    src = inspect.getsource(appmod)
    assert "stream_filesystem_agent" in src
    # There must be an async handler that performs the streaming send
    assert "async def" in src and ("send" in src or "_send" in src or "handle_send" in src)


def test_audio_file_transcription_helper():
    import app.app as appmod

    src = inspect.getsource(appmod)
    assert "get_transcription_service" in src
    assert "transcribe_file" in src


def test_decode_voice_audio_data():
    from app.app import decode_voice_audio_data

    sample = b"fake audio bytes"
    b64 = base64.b64encode(sample).decode()
    payload = {"mimeType": "audio/webm", "data": b64}
    audio_bytes, filename = decode_voice_audio_data(payload)
    assert audio_bytes == sample
    assert filename == "voice.webm"


def test_decode_voice_audio_data_default_mime():
    from app.app import decode_voice_audio_data

    b64 = base64.b64encode(b"test").decode()
    payload = {"data": b64}
    audio_bytes, filename = decode_voice_audio_data(payload)
    assert audio_bytes == b"test"
    assert filename == "voice.webm"


def test_session_timestamp_is_human_readable():
    from app.app import _format_session_timestamp

    assert _format_session_timestamp("20260710T185819Z") == "10 Jul 2026, 18:58 UTC"
    assert _format_session_timestamp("unknown") == "unknown"


def test_no_pyshiny_symbols_in_app():
    src = Path("app/app.py").read_text(encoding="utf-8").lower()
    forbidden = [
        "from shiny",
        "import shiny",
        "shiny.",
        "app_ui",
        "page_sidebar",
        "shiny.setinputvalue",
        "reactive.value",
        "render.ui",
        "@output",
        "@render.ui",
    ]
    for token in forbidden:
        assert token not in src, f"Found PyShiny trace: {token}"


def test_no_pyshiny_references_in_tracked_source():
    """Scan product source/docs/config (excluding tests, which must name the forbidden tokens)
    for any remaining PyShiny references. This is the final gate for 'no traces left'.
    Local caches (.venv, .alfred-runtime, etc.) were cleaned as part of the strict scope.
    """
    import subprocess

    # Product roots we care about (no tests/ — test file legitimately contains policing tokens)
    tracked = subprocess.check_output(
        [
            "git",
            "ls-files",
            "--",
            "app/*",
            "llm/*",
            "prompts/*",
            "scripts/*",
            "transcription/*",
            "models.py",
            "pyproject.toml",
            "Justfile",
            "*.md",
            "docs/*",
            "AGENTS.md",
            "uv.lock",
        ],
        cwd=".",
        text=True,
    ).splitlines()

    extra = [
        "app/app.py",
        "app/style.css",
        "app/README.md",
        "pyproject.toml",
        "Justfile",
        "README.md",
        "AGENTS.md",
        "docs/architecture.md",
        "uv.lock",
    ]
    files_to_scan = sorted(set(tracked + extra))

    # Explicitly drop anything that is test code
    files_to_scan = [
        f
        for f in files_to_scan
        if not f.startswith("tests/") and "/tests/" not in f and "test_" not in Path(f).name
    ]

    forbidden_patterns = [
        "pyshiny",
        "PyShiny",
        "from shiny import",
        "import shiny",
        "shiny>=1.6.0",
        "shiny run",
        "Shiny.setInputValue",
        "ui.page_sidebar",
        "page_sidebar",
        ".shiny-input",
        ".shiny-options",
    ]

    hits = []
    for f in files_to_scan:
        p = Path(f)
        if not p.exists():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        for pat in forbidden_patterns:
            if pat.lower() in text.lower():
                hits.append((f, pat))

    assert not hits, f"PyShiny references remain: {hits}"


def test_pyproject_uses_gradio_not_shiny():
    text = Path("pyproject.toml").read_text(encoding="utf-8")
    assert "gradio" in text.lower()
    # shiny may still appear in lock comments until we refresh, but the requires must not list it
    # After `uv lock` it must be absent from the project metadata.
    # We assert the source dependency declaration here.
    if "dependencies" in text.lower():
        section = text.lower().split("dependencies")[1].split("]")[0]
        assert "shiny" not in section
    else:
        assert True  # no dependencies section at all -> vacuously ok for this gate


def test_gradio_app_constructs():
    from app.app import demo

    # Basic smoke: constructing the module must not raise and demo must be usable
    assert demo is not None


def test_workspaces_filter_and_remember_session_membership(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.app import _add_session_to_workspace, _create_workspace, get_sessions

    session_dir = tmp_path / "sessions" / "session-a"
    session_dir.mkdir(parents=True)
    (session_dir / "request.json").write_text(json.dumps({"prompt": "Workspace test"}))

    workspace_update = _create_workspace("Research")
    workspace_id = workspace_update["value"]
    _add_session_to_workspace(workspace_id, "session-a")

    assert [session["id"] for session in get_sessions(workspace_id)] == ["session-a"]
    assert get_sessions("general") == []


# ===================== CHAT-FIRST LAYOUT CONTRACTS =====================


def _write_session(root: Path, name: str, prompt: str) -> Path:
    session_dir = root / "sessions" / name
    session_dir.mkdir(parents=True)
    (session_dir / "request.json").write_text(json.dumps({"prompt": prompt}))
    return session_dir


def test_idle_run_state_shows_no_status_banner():
    from app.app import _render_status

    assert _render_status("idle", "Standing by.") == ""
    assert _render_status("done", "completed") == ""
    assert "status-running" in _render_status("running", "Working")
    assert "status-error" in _render_status("error", "Boom")


def test_status_detail_is_html_escaped():
    from app.app import _render_status

    out = _render_status("error", "<script>alert(1)</script>")
    assert "<script>" not in out
    assert "&lt;script&gt;" in out


def test_artifact_labels_are_html_escaped():
    from app.app import _render_artifacts

    artifacts = _render_artifacts([{"label": "<img src=x>", "path": "/tmp/<b>.txt"}])
    assert "<img" not in artifacts
    assert "<b>" not in artifacts


def test_new_chat_clears_view_state_but_keeps_persisted_sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.app import _clear_state, get_sessions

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
    from app.app import _fork_session

    transcript = [{"role": "user", "content": "Hello"}]
    messages, session_id, *_rest = _fork_session(transcript, [], "general")

    assert messages == transcript
    assert session_id is None


def test_loading_history_restores_assistant_reply(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.app import _load_session_into_state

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
    from app.app import _load_session_into_state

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


def test_voice_uses_inline_composer_without_legacy_fallback_accordion():
    from app.app import demo

    css = Path("app/style.css").read_text(encoding="utf-8")
    assert ".voice-audio" not in css
    assert ".voice-accordion" not in css
    assert ".settings-voice-accordion" not in css

    by_elem_id = {comp.get("props", {}).get("elem_id"): comp for comp in demo.config["components"]}
    prompt_props = by_elem_id["input-container"]["props"]
    assert "microphone" in prompt_props["sources"]
    assert prompt_props.get("file_types") is None
    assert not any(
        comp.get("props", {}).get("label") == "Voice upload & fallback"
        for comp in demo.config["components"]
    )


def test_style_has_no_external_font_requests():
    css = Path("app/style.css").read_text(encoding="utf-8")
    assert "fonts.googleapis.com" not in css
    assert "@import" not in css


# ===================== TOOL ACTIVITY & ATTACHMENTS =====================


def test_tool_events_render_as_activity_messages():
    from app.app import _tool_event_message

    request = _tool_event_message(
        {
            "type": "tool_request",
            "name": "Bash",
            "arguments": {"command": "ls -la"},
        },
        "request",
    )
    assert request["kind"] == "tool"
    assert request["status"] == "running"
    assert "Bash" in request["content"]
    assert "ls -la" in request["content"]

    failure = _tool_event_message(
        {
            "type": "tool_result",
            "name": "Bash",
            "output": "permission denied",
            "is_error": True,
        },
        "result",
    )
    assert failure["status"] == "error"
    assert "permission denied" in failure["content"]


def test_assistant_delta_starts_new_message_after_tool_activity():
    from app.app import _append_assistant_delta, _tool_event_message

    messages = [{"role": "user", "content": "hello"}]
    messages = _append_assistant_delta(messages, "thinking")
    messages.append(
        _tool_event_message(
            {"type": "tool_request", "name": "Read", "arguments": {"path": "x"}},
            "request",
        )
    )
    messages = _append_assistant_delta(messages, "done")

    assert [message["role"] for message in messages] == [
        "user",
        "assistant",
        "assistant",
        "assistant",
    ]
    assert messages[1]["content"] == "thinking"
    assert messages[2]["kind"] == "tool"
    assert messages[3]["content"] == "done"


async def test_send_forwards_image_attachment_to_agent(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.app import _handle_send_stream

    image = tmp_path / "diagram.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    captured = {}

    async def fake_stream(prompt, **kwargs):
        captured["prompt"] = prompt
        captured.update(kwargs)
        yield {"type": "meta", "session_id": "s-image", "backend": "alfred-cli"}
        yield {"type": "done", "result": "completed"}

    monkeypatch.setattr("app.app.stream_filesystem_agent", fake_stream)

    payload = {"text": "Describe this", "files": [str(image)]}
    outputs = [
        item
        async for item in _handle_send_stream(
            payload,
            [],
            None,
            None,
            "auto",
            [],
            None,
            None,
            "general",
        )
    ]

    assert captured["images"] == [
        {
            "media_type": "image/png",
            "data": "iVBORw0KGgpmYWtl",
        }
    ]
    assert outputs[-1][3] == "done"


async def test_send_rejects_unreadable_attachment(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.app import _handle_send_stream

    monkeypatch.setattr(
        "app.app.stream_filesystem_agent",
        lambda *args, **kwargs: None,
    )

    payload = {"text": "Describe this", "files": [str(tmp_path / "missing.png")]}
    outputs = [
        item
        async for item in _handle_send_stream(
            payload,
            [],
            None,
            None,
            "auto",
            [],
            None,
            None,
            "general",
        )
    ]

    assert outputs[-1][3] == "error"
    assert "attachment" in outputs[-1][4].lower()


def test_history_restores_tool_activity(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.app import _load_session_into_state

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
    from app.app import _load_session_into_state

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
    from app.app import _load_session_into_state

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
    from app.app import _load_session_into_state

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


async def test_send_rejects_mixed_valid_and_invalid_attachments(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.app import _handle_send_stream

    image = tmp_path / "good.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    called = False

    async def fake_stream(prompt, **kwargs):
        nonlocal called
        called = True
        yield {"type": "done", "result": "completed"}

    monkeypatch.setattr("app.app.stream_filesystem_agent", fake_stream)
    payload = {
        "text": "Describe these",
        "files": [str(image), str(tmp_path / "missing.png")],
    }

    outputs = [
        item
        async for item in _handle_send_stream(
            payload,
            [],
            None,
            None,
            "auto",
            [],
            None,
            None,
            "general",
        )
    ]

    assert outputs[-1][3] == "error"
    assert "attachments" in outputs[-1][4].lower()
    assert called is False


# ===================== LAUNCH & LAN / AUTH CONFIGURATION =====================


def test_launch_config_defaults_to_localhost_without_auth(monkeypatch):
    for var in (
        "ALFRED_WEB_HOST",
        "GRADIO_SERVER_NAME",
        "ALFRED_WEB_PORT",
        "GRADIO_SERVER_PORT",
        "ALFRED_WEB_AUTH",
    ):
        monkeypatch.delenv(var, raising=False)

    from app.app import get_launch_config

    config = get_launch_config()
    assert config["server_name"] == "127.0.0.1"
    assert config["server_port"] == 8501
    assert config["auth"] is None
    assert config["auth_message"] is None
    assert config["pwa"] is True
    favicon_path = Path(config["favicon_path"])
    assert favicon_path.name == "favicon.png"
    assert favicon_path.is_file()
    assert favicon_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


def test_launch_config_supports_lan_host_port_and_multi_user_auth(monkeypatch):
    monkeypatch.setenv("ALFRED_WEB_HOST", "0.0.0.0")
    monkeypatch.setenv("ALFRED_WEB_PORT", "9001")
    monkeypatch.setenv("ALFRED_WEB_AUTH", "alice:s3cr:et, bob:pass2")

    from app.app import get_launch_config

    config = get_launch_config()
    assert config["server_name"] == "0.0.0.0"
    assert config["server_port"] == 9001
    assert config["auth"] == [("alice", "s3cr:et"), ("bob", "pass2")]
    assert config["auth_message"]


def test_launch_config_falls_back_to_gradio_env_vars(monkeypatch):
    for var in ("ALFRED_WEB_HOST", "ALFRED_WEB_PORT", "ALFRED_WEB_AUTH"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GRADIO_SERVER_NAME", "0.0.0.0")
    monkeypatch.setenv("GRADIO_SERVER_PORT", "8510")

    from app.app import get_launch_config

    config = get_launch_config()
    assert config["server_name"] == "0.0.0.0"
    assert config["server_port"] == 8510


def test_launch_config_rejects_malformed_auth_and_invalid_port(monkeypatch):
    import pytest

    from app.app import get_launch_config

    monkeypatch.delenv("ALFRED_WEB_PORT", raising=False)
    monkeypatch.delenv("GRADIO_SERVER_PORT", raising=False)

    for bad_auth in ("missingcolon", ":nopassuser", "nouser:", "alice:ok,badentry"):
        monkeypatch.setenv("ALFRED_WEB_AUTH", bad_auth)
        with pytest.raises(ValueError, match="ALFRED_WEB_AUTH"):
            get_launch_config()

    monkeypatch.delenv("ALFRED_WEB_AUTH", raising=False)
    for bad_port in ("not-a-port", "0", "70000"):
        monkeypatch.setenv("ALFRED_WEB_PORT", bad_port)
        with pytest.raises(ValueError, match="port"):
            get_launch_config()


def test_mobile_css_keeps_sidebar_bounded_and_safe_area_aware():
    css = Path("app/style.css").read_text(encoding="utf-8")
    assert "max-width: 85vw" in css
    assert "left: -85vw" in css
    assert "safe-area-inset-bottom" in css


def test_theme_uses_local_inter_fonts_without_external_stylesheets():
    from app.app import _build_theme

    theme = _build_theme()
    css = theme._get_theme_css()
    assert "Inter" in css
    assert "Lora" not in css
    assert theme._stylesheets == []


def test_theme_and_css_use_atom_one_dark_palette():
    from app.app import _build_theme

    theme_css = _build_theme()._get_theme_css().lower()
    style_css = Path("app/style.css").read_text(encoding="utf-8").lower()
    for token in ("#282c34", "#21252b", "#2c313c", "#abb2bf", "#61afef"):
        assert token in theme_css
    for token in (
        "--bg: #282c34",
        "--sidebar-bg: #21252b",
        "--panel: #2c313c",
        "--accent: #61afef",
    ):
        assert token in style_css


def test_header_and_inline_rows_prevent_button_wrapping():
    css = Path("app/style.css").read_text(encoding="utf-8")
    assert ".header-row" in css
    assert "flex-wrap: nowrap" in css
    assert "#input-container .stop-button" in css
    assert ".inline-action-row" in css


def test_settings_nav_button_and_dedicated_page_view():
    from app.app import _show_chat_view, _toggle_settings_view, demo

    css = Path("app/style.css").read_text(encoding="utf-8")
    assert "#settings-nav-btn" in css
    assert "#settings-nav-btn::before" in css
    assert "#settings-nav-btn::after" in css
    assert "#settings-nav-btn.settings-nav-btn-active" in css
    assert "#settings-view:not(.hide)" in css
    assert ".settings-page-wrapper" in css
    assert "#settings-accordion" not in css

    elem_ids = {
        getattr(block, "elem_id", None)
        for block in demo.blocks.values()
        if getattr(block, "elem_id", None)
    }
    assert {"settings-nav-btn", "settings-back-btn", "chat-view", "settings-view"} <= elem_ids
    assert "settings-accordion" not in elem_ids

    view, chat_upd, settings_upd, nav_upd = _toggle_settings_view("chat")
    assert view == "settings"
    assert chat_upd["visible"] is False
    assert settings_upd["visible"] is True
    assert "settings-nav-btn-active" in nav_upd["elem_classes"]

    view, chat_upd, settings_upd, nav_upd = _toggle_settings_view("settings")
    assert view == "chat"
    assert chat_upd["visible"] is True
    assert settings_upd["visible"] is False
    assert nav_upd["elem_classes"] == ["settings-nav-btn"]

    view, chat_upd, settings_upd, nav_upd = _show_chat_view()
    assert view == "chat"
    assert chat_upd["visible"] is True
    assert settings_upd["visible"] is False
    assert nav_upd["elem_classes"] == ["settings-nav-btn"]


def test_settings_controls_share_uniform_button_and_field_classes():
    from app.app import demo

    css = Path("app/style.css").read_text(encoding="utf-8")
    for selector in (
        ".settings-input-action-row",
        ".settings-action-row",
        ".settings-action-row-divider",
        ".settings-section .settings-field .wrap-inner",
        ".settings-section button.settings-btn",
        ".settings-section button.settings-btn-danger",
    ):
        assert selector in css

    components_by_id = {comp["id"]: comp for comp in demo.config["components"]}
    settings_view = next(
        comp
        for comp in demo.config["components"]
        if comp.get("props", {}).get("elem_id") == "settings-view"
    )

    def walk_layout(node: dict) -> list[int]:
        ids: list[int] = [int(node["id"])]
        for child in node.get("children", []):
            ids.extend(walk_layout(child))
        return ids

    def find_layout_node(node: dict, target_id: int) -> dict | None:
        if node["id"] == target_id:
            return node
        for child in node.get("children", []):
            found = find_layout_node(child, target_id)
            if found is not None:
                return found
        return None

    settings_node = find_layout_node(demo.config["layout"], settings_view["id"])
    assert settings_node is not None
    settings_ids = set(walk_layout(settings_node))

    settings_buttons = {
        (comp.get("props", {}).get("value") or comp.get("props", {}).get("label")): set(
            comp.get("props", {}).get("elem_classes") or []
        )
        for cid, comp in components_by_id.items()
        if cid in settings_ids
        and comp["type"] in {"button", "downloadbutton"}
        and comp.get("props", {}).get("elem_id") != "settings-back-btn"
    }
    assert set(settings_buttons) == {
        "Create",
        "Rename",
        "Delete empty",
        "Rename conversation",
        "Restore conversation",
        "Delete conversation",
        "Reset transcript",
        "Refresh",
        "Download",
    }
    for label, classes in settings_buttons.items():
        assert "settings-btn" in classes, f"{label} missing settings-btn"
        assert "btn-secondary-custom" not in classes, f"{label} should use unified settings-btn"

    for destructive_label in ("Delete empty", "Delete conversation", "Reset transcript"):
        assert "settings-btn-danger" in settings_buttons[destructive_label]

    settings_fields = [
        comp
        for cid, comp in components_by_id.items()
        if cid in settings_ids and comp["type"] in {"textbox", "dropdown"}
    ]
    assert len(settings_fields) == 6
    for comp in settings_fields:
        classes = set(comp.get("props", {}).get("elem_classes") or [])
        assert "settings-field" in classes


def test_workspace_selector_matches_sidebar_accordion_styling():
    css = Path("app/style.css").read_text(encoding="utf-8")
    assert "#workspace-selector .wrap-inner" in css
    assert "#workspace-selector .secondary-wrap::before" in css
    assert "#workspace-selector .icon-wrap::after" in css
    assert "#workspace-selector .options" in css


def test_starting_screen_uses_native_gradio_components_and_chatgpt_layout(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.app import _build_history_choices, demo

    _write_session(tmp_path, "20261208T100000Z-start", "Summarize RAG papers\nwith bullets")
    monkeypatch.setattr("app.app.session_command", lambda *args: [])
    monkeypatch.setattr(
        "app.app.workspace_command",
        lambda *args: {"general": {"name": "General", "sessions": []}},
    )

    choices, _ = _build_history_choices(None, "general")
    assert choices == [("Summarize RAG papers with bullets", "20261208T100000Z-start")]
    assert "\n" not in choices[0][0]

    by_elem_id = {comp.get("props", {}).get("elem_id"): comp for comp in demo.config["components"]}
    chatbot_props = by_elem_id["chatbot"]["props"]
    assert chatbot_props["placeholder"] == "## Hello! I'm A.L.F.R.E.D."
    assert chatbot_props["container"] is False

    prompt_props = by_elem_id["input-container"]["props"]
    assert prompt_props["placeholder"] == "Ask Alfred"
    assert prompt_props["container"] is False

    history_comp = next(
        comp
        for comp in demo.config["components"]
        if "history-radio" in (comp.get("props", {}).get("elem_classes") or [])
    )
    assert history_comp["props"]["container"] is False

    css = Path("app/style.css").read_text(encoding="utf-8")
    assert ".chat-center-wrapper::before" in css
    assert ".chat-center-wrapper:has(#chatbot .placeholder-content)" in css
    assert ".chat-center-wrapper:has(#chatbot .placeholder-content)::before" in css
    assert "@keyframes alfred-orb-breathe" in css
    assert "--orb-cyan: #56b6c2;" in css
    assert "--orb-blue: #61afef;" in css
    assert "#input-container .input-wrapper" in css
    assert "#chat-view .header-row" in css


def test_launch_config_supports_tls_and_validates_pairs(tmp_path, monkeypatch):
    import pytest

    from app.app import get_launch_config

    for var in (
        "ALFRED_WEB_SSL_CERTFILE",
        "ALFRED_WEB_SSL_KEYFILE",
        "ALFRED_WEB_SSL_VERIFY",
        "ALFRED_WEB_AUTH",
    ):
        monkeypatch.delenv(var, raising=False)

    default_cfg = get_launch_config()
    assert default_cfg["ssl_certfile"] is None
    assert default_cfg["ssl_keyfile"] is None
    assert default_cfg["ssl_verify"] is True

    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    cert.write_text("cert")
    key.write_text("key")

    monkeypatch.setenv("ALFRED_WEB_SSL_CERTFILE", str(cert))
    with pytest.raises(ValueError, match="together"):
        get_launch_config()

    monkeypatch.setenv("ALFRED_WEB_SSL_KEYFILE", str(tmp_path / "missing.pem"))
    with pytest.raises(ValueError, match="does not exist"):
        get_launch_config()

    monkeypatch.setenv("ALFRED_WEB_SSL_KEYFILE", str(key))
    monkeypatch.setenv("ALFRED_WEB_SSL_VERIFY", "false")
    tls_cfg = get_launch_config()
    assert tls_cfg["ssl_certfile"] == str(cert)
    assert tls_cfg["ssl_keyfile"] == str(key)
    assert tls_cfg["ssl_verify"] is False

    monkeypatch.setenv("ALFRED_WEB_SSL_VERIFY", "maybe")
    with pytest.raises(ValueError, match="boolean"):
        get_launch_config()


async def test_voice_prompt_change_auto_transcribes_and_sends(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.app import _handle_voice_prompt_change

    audio = tmp_path / "clip.webm"
    audio.write_bytes(b"fake-webm")
    image = tmp_path / "photo.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nfake")

    async def fake_transcribe(entries):
        assert entries == [str(audio)]
        return "describe this photo", None

    captured = {}

    async def fake_stream(prompt, **kwargs):
        captured["prompt"] = prompt
        captured.update(kwargs)
        yield {"type": "meta", "session_id": "s-voice", "backend": "alfred-cli"}
        yield {"type": "delta", "text": "Looks great!"}
        yield {"type": "done", "result": "completed"}

    monkeypatch.setattr("app.app._transcribe_audio_entries", fake_transcribe)
    monkeypatch.setattr("app.app.stream_filesystem_agent", fake_stream)

    # Plain text without audio yields skip updates so Gradio does not overwrite outputs with None
    import gradio as gr

    from app.app import _SEND_OUTPUT_COUNT

    noop = [
        item
        async for item in _handle_voice_prompt_change(
            {"text": "just typing", "files": []},
            [],
            None,
            None,
            "auto",
            [],
            None,
            None,
            "general",
        )
    ]
    assert noop == [tuple(gr.skip() for _ in range(_SEND_OUTPUT_COUNT))]

    outputs = [
        item
        async for item in _handle_voice_prompt_change(
            {"text": "Please", "files": [str(image), str(audio)]},
            [],
            None,
            None,
            "auto",
            [],
            None,
            None,
            "general",
        )
    ]

    assert outputs[0][3] == "running"
    assert "transcribing" in outputs[0][4].lower()
    assert captured["prompt"] == "Please describe this photo"
    assert len(captured["images"]) == 1
    assert outputs[-1][3] == "done"


async def test_voice_prompt_change_preserves_draft_on_error(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.app import _handle_voice_prompt_change

    audio = tmp_path / "clip.wav"
    audio.write_bytes(b"fake-wav")

    async def fake_transcribe(entries):
        return "", "whisper backend offline"

    monkeypatch.setattr("app.app._transcribe_audio_entries", fake_transcribe)

    outputs = [
        item
        async for item in _handle_voice_prompt_change(
            {"text": "keep draft", "files": [str(audio)]},
            [],
            None,
            None,
            "auto",
            [],
            None,
            None,
            "general",
        )
    ]

    assert outputs[-1][3] == "error"
    assert "whisper backend offline" in outputs[-1][4]
    assert outputs[-1][9]["value"] == {"text": "keep draft", "files": []}


async def test_prompt_change_without_audio_preserves_composer_and_allows_submit(
    tmp_path, monkeypatch
):
    """Exercise Gradio's real process_api generator loop for prompt.change + prompt.submit."""
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from gradio.state_holder import SessionState

    from app.app import _SEND_OUTPUT_COUNT, demo

    voice_fn = next(
        fn
        for fn in demo.fns.values()
        if fn.fn and getattr(fn.fn, "__name__", "") == "_handle_voice_prompt_change"
    )
    submit_fn = next(
        fn
        for fn in demo.fns.values()
        if fn.fn and getattr(fn.fn, "__name__", "") == "_handle_send_stream"
    )
    assert len(voice_fn.outputs) == _SEND_OUTPUT_COUNT
    assert len(submit_fn.outputs) == _SEND_OUTPUT_COUNT

    state = SessionState(demo)
    existing_messages = [{"role": "user", "content": "Prior turn"}]
    state[voice_fn.outputs[0]._id] = existing_messages  # messages
    state[voice_fn.outputs[3]._id] = "done"  # status
    state[voice_fn.outputs[4]._id] = "Ready."  # status_detail
    state[voice_fn.outputs[5]._id] = "session-existing"  # session_id

    async def run_generator_fn(block_fn, inputs, *, event_id: str):
        results = []
        iterator = None
        while True:
            result = await demo.process_api(
                block_fn=block_fn,
                inputs=inputs if iterator is None else [],
                state=state,
                iterator=iterator,
                session_hash="test-session",
                event_id=event_id,
            )
            results.append(result)
            iterator = result["iterator"]
            if not result["is_generating"]:
                break
        return results

    image = tmp_path / "note.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nfake")

    for idx, prompt_payload in enumerate(
        [
            {"text": "Hello Alfred", "files": []},
            {
                "text": "Hello Alfred!",
                "files": [{"path": str(image), "meta": {"_type": "gradio.FileData"}}],
            },
        ]
    ):
        chunks = await run_generator_fn(
            voice_fn,
            [prompt_payload, None, None, "", "auto", None, None, None, "general"],
            event_id=f"change-{idx}",
        )
        assert len(chunks) == 2
        assert chunks[0]["is_generating"] is True
        assert chunks[1]["is_generating"] is False
        for chunk in chunks:
            for out_idx, block in enumerate(voice_fn.outputs):
                if not block.stateful:
                    assert chunk["data"][out_idx] == {"__type__": "update"}

        # Existing session state must not be wiped to None by typing/pausing.
        assert state[voice_fn.outputs[0]._id] == existing_messages
        assert state[voice_fn.outputs[3]._id] == "done"
        assert state[voice_fn.outputs[4]._id] == "Ready."
        assert state[voice_fn.outputs[5]._id] == "session-existing"

    captured_prompts = []

    async def fake_stream(prompt, **kwargs):
        captured_prompts.append(prompt)
        yield {"type": "meta", "session_id": "session-existing", "backend": "alfred-cli"}
        yield {"type": "delta", "text": "Reply"}
        yield {"type": "done", "result": "completed"}

    monkeypatch.setattr("app.app.stream_filesystem_agent", fake_stream)

    submit_chunks = await run_generator_fn(
        submit_fn,
        [
            {"text": "Hello Alfred!", "files": []},
            None,
            None,
            "",
            "auto",
            None,
            None,
            None,
            "general",
        ],
        event_id="submit-1",
    )
    assert captured_prompts == ["Hello Alfred!"]
    assert state[submit_fn.outputs[3]._id] == "done"
    assert state[submit_fn.outputs[0]._id][-2]["content"] == "Hello Alfred!"
    assert state[submit_fn.outputs[0]._id][-1]["content"] == "Reply"
    assert submit_chunks[-1]["is_generating"] is False


def test_history_loader_uses_user_input_and_ignores_active_runs(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    import gradio as gr

    from app.app import _load_session_into_state, demo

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

    monkeypatch.setattr("app.app.is_run_active", lambda sid: sid == "20261204T120000Z-active")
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
    monkeypatch.setattr("app.app.is_run_active", lambda _sid: False)
    loaded = _load_session_into_state(
        "20261204T120000Z-active",
        "general",
        current_sid=None,
        current_status="idle",
    )
    assert loaded[0] == [{"role": "user", "content": "Active turn", "status": None}]
    assert loaded[3] == "idle"


async def test_recoverable_tool_error_keeps_run_active_and_blocks_chat_switch(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    import gradio as gr
    import pytest

    from app.app import _clear_state, _fork_session, _handle_send_stream

    async def fake_stream(prompt, **kwargs):
        yield {"type": "meta", "session_id": "s-tool-err", "backend": "alfred-cli"}
        yield {"type": "tool_request", "name": "Bash", "arguments": {"command": "false"}}
        yield {
            "type": "tool_result",
            "name": "Bash",
            "output": "exit status 1",
            "is_error": True,
        }
        yield {"type": "delta", "content": "Recovered after error."}
        yield {"type": "done", "result": "completed"}

    monkeypatch.setattr("app.app.stream_filesystem_agent", fake_stream)

    outputs = [
        item
        async for item in _handle_send_stream(
            {"text": "Run check", "files": []},
            [],
            None,
            None,
            "auto",
            [],
            None,
            None,
            "general",
        )
    ]

    # Yield 0: initial running; 1: meta; 2: tool_request; 3: tool_result (is_error=True)
    tool_err_yield = outputs[3]
    assert tool_err_yield[3] == "running"
    assert "bash failed" in tool_err_yield[4].lower()
    tool_msg = tool_err_yield[0][-1]
    assert tool_msg["kind"] == "tool"
    assert tool_msg["status"] == "error"
    assert "exit status 1" in tool_msg["content"]

    # Terminal yield completes cleanly with recovered text preserved alongside the tool error.
    assert outputs[-1][3] == "done"
    assert outputs[-1][0][-1]["content"] == "Recovered after error."

    # Navigation guards refuse clearing or forking while a run is active.
    with pytest.raises(gr.Error, match="still running"):
        _clear_state("Session ready.", "general", "s-tool-err", "running")
    with pytest.raises(gr.Error, match="still running"):
        _fork_session([], [], "general", "s-tool-err", "running")


def test_switching_history_keeps_drafts_and_attachments_with_original_chat(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.app import _load_session_into_state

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

    from app.app import _handle_send_stream, _load_session_into_state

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
        "app.app.session_command",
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
    from app.app import _load_session_into_state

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
        "app.app.session_command",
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
    from app.app import _merge_backend_and_local_messages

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
    merged = _merge_backend_and_local_messages(backend, local)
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
    merged_failed = _merge_backend_and_local_messages(backend_only_prior, local_failed)
    assert [(m["role"], m["content"]) for m in merged_failed] == [
        ("user", "Hello"),
        ("assistant", "Hi from TUI"),
        ("user", "Hello"),
        ("assistant", "Startup failed"),
    ]


def test_backend_message_rendering_preserves_tool_calls_and_results_in_order():
    from app.app import _render_backend_messages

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

    rendered = _render_backend_messages(backend)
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
    from app.app import _load_session_into_state

    prior_sid = "20261207T100000Z-keep"
    _write_session(tmp_path, prior_sid, "Keep me")

    def fake_session_command(*args):
        if args[0] == "show":
            if args[1] == "hidden-chat":
                raise RuntimeError("Conversation is deleted; restore it first")
            raise RuntimeError("Conversation does not exist")
        return []

    monkeypatch.setattr("app.app.session_command", fake_session_command)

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
    from app.app import _delete_chat, _restore_chat, demo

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

    monkeypatch.setattr("app.app.session_command", fake_session_command)
    monkeypatch.setattr(
        "app.app.workspace_command",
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
    from app.app import _format_session_timestamp, get_sessions

    assert _format_session_timestamp("2026-12-06T15:30:00Z") == "06 Dec 2026, 15:30 UTC"

    _write_session(tmp_path, "20261205T100000Z-older", "Older web chat")
    monkeypatch.setattr(
        "app.app.session_command",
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
        "app.app.workspace_command",
        lambda *args: {"general": {"name": "General", "sessions": []}},
    )

    sessions = get_sessions("general")
    assert [s["id"] for s in sessions] == ["tui-newer", "20261205T100000Z-older"]


async def test_streaming_avoids_progress_flash_duplicate_sync_and_per_token_churn(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    import gradio as gr

    from app.app import _handle_send_stream, demo

    submit_fn = next(
        fn
        for fn in demo.fns.values()
        if fn.fn and getattr(fn.fn, "__name__", "") == "_handle_send_stream"
    )
    assert submit_fn.show_progress == "hidden"

    by_elem_id = {comp.get("props", {}).get("elem_id"): comp for comp in demo.config["components"]}
    chatbot_id = by_elem_id["chatbot"]["id"]
    messages_state_id = submit_fn.outputs[0]._id
    duplicate_sync = [
        dep
        for dep in demo.config["dependencies"]
        if dep["inputs"] == [messages_state_id]
        and dep["outputs"] == [chatbot_id]
        and any(t[0] == messages_state_id and t[1] == "change" for t in dep["targets"])
    ]
    assert duplicate_sync == []

    history_calls = 0

    def counting_history(*args, **kwargs):
        nonlocal history_calls
        history_calls += 1
        return [], None

    monkeypatch.setattr("app.app._build_history_choices", counting_history)

    async def fake_stream(prompt, **kwargs):
        yield {"type": "meta", "session_id": "s-smooth", "backend": "alfred-cli"}
        for idx in range(20):
            yield {"type": "delta", "content": f"tok{idx} "}
        yield {"type": "done", "result": "completed"}

    monkeypatch.setattr("app.app.stream_filesystem_agent", fake_stream)

    outputs = [
        item
        async for item in _handle_send_stream(
            {"text": "Stream smoothly", "files": []},
            [],
            None,
            None,
            "auto",
            [],
            None,
            None,
            "general",
        )
    ]

    # Yield 0: initial user message; 1: meta; 2: first delta (coalesces rapid burst); -1: done
    assert len(outputs) < 10
    delta_yield = outputs[2]
    skip = gr.skip()
    assert delta_yield[0] == skip  # messages state skipped during delta
    assert delta_yield[1][-1]["content"].startswith("tok0 ")
    assert all(delta_yield[idx] == skip for idx in range(2, len(delta_yield)))
    # History should only refresh on initial submit, meta, and done (never per token).
    assert history_calls == 3

    expected_text = "".join(f"tok{idx} " for idx in range(20))
    assert outputs[-1][3] == "done"
    assert outputs[-1][0][-1]["content"] == expected_text
    assert outputs[-1][1][-1]["content"] == expected_text


async def test_silent_agent_keeps_stop_available_and_releases_run_before_error(
    tmp_path, monkeypatch
):
    import asyncio

    import gradio as gr

    from app.app import _handle_send_stream

    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setattr("app.app._RUN_HEARTBEAT_INTERVAL", 0.01)
    received_session = None
    ready = asyncio.Event()
    disconnected = asyncio.Event()
    cleaned_up = False

    async def fake_stream(prompt, *, session_id, **kwargs):
        nonlocal received_session, cleaned_up
        received_session = session_id
        ready.set()
        try:
            await disconnected.wait()
            yield {"type": "error", "message": "ACP connection closed"}
        finally:
            cleaned_up = True

    monkeypatch.setattr("app.app.stream_filesystem_agent", fake_stream)
    stream = _handle_send_stream("hello", [], None, None, "auto", [], None, None, "general")
    try:
        initial = await anext(stream)
        sid = initial[5]
        assert sid and initial[3] == "running"
        assert initial[9]["stop_btn"] is True
        assert initial[9]["submit_btn"] is False
        await ready.wait()
        assert received_session == sid

        heartbeat = await anext(stream)
        assert "elapsed" in heartbeat[4]
        assert all(value == gr.skip() for index, value in enumerate(heartbeat) if index != 4)

        disconnected.set()
        terminal = await anext(stream)
        assert cleaned_up
        assert terminal[3:6] == ("error", "ACP connection closed", sid)
        assert terminal[9]["interactive"] is True
        assert terminal[9]["submit_btn"] is True
        assert terminal[9]["stop_btn"] is False
    finally:
        await stream.aclose()


async def test_send_stages_text_and_generic_files_into_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path / "runtime"))
    from app.app import _handle_send_stream

    workspace_cwd = tmp_path / "workspace"
    workspace_cwd.mkdir()

    upload_dir = tmp_path / "gradio-uploads"
    upload_dir.mkdir()
    pasted_txt = upload_dir / "pasted.txt"
    pasted_body = "Long pasted text block\n" * 60
    pasted_txt.write_text(pasted_body, encoding="utf-8")

    png_file = upload_dir / "diagram.png"
    png_file.write_bytes(b"\x89PNG\r\n\x1a\nfake")

    captured: list[dict] = []

    async def fake_stream(prompt, **kwargs):
        captured.append({"prompt": prompt, **kwargs})
        yield {"type": "meta", "session_id": "s-text-upload", "backend": "alfred-cli"}
        yield {"type": "done", "result": "completed"}

    monkeypatch.setattr("app.app.stream_filesystem_agent", fake_stream)

    # 1. File-only submit (e.g. >1000-char paste converted to text/plain file with empty textbox)
    outputs = [
        item
        async for item in _handle_send_stream(
            {
                "text": "",
                "files": [
                    {
                        "path": str(pasted_txt),
                        "orig_name": "../../pasted.txt",
                        "mime_type": "text/plain",
                    }
                ],
            },
            [],
            None,
            str(workspace_cwd),
            "auto",
            [],
            None,
            None,
            "general",
        )
    ]

    assert outputs[-1][3] == "done"
    assert len(captured) == 1
    assert captured[0]["images"] is None
    assert "text/plain" in captured[0]["prompt"]
    staged_matches = list((workspace_cwd / "alfred-attachments").rglob("pasted.txt"))
    assert len(staged_matches) == 1
    staged_path = staged_matches[0]
    assert staged_path.read_text(encoding="utf-8") == pasted_body
    assert str(staged_path) in captured[0]["prompt"]
    assert "pasted.txt" in outputs[-1][0][0]["content"]

    # 2. Mixed image + text file routes image via ACP images and stages text file into workspace
    outputs2 = [
        item
        async for item in _handle_send_stream(
            {
                "text": "Compare these",
                "files": [
                    str(png_file),
                    {"path": str(pasted_txt), "orig_name": "notes.txt", "mime_type": "text/plain"},
                ],
            },
            [],
            None,
            str(workspace_cwd),
            "auto",
            [],
            None,
            None,
            "general",
        )
    ]

    assert outputs2[-1][3] == "done"
    assert len(captured) == 2
    assert len(captured[1]["images"]) == 1
    assert captured[1]["images"][0]["media_type"] == "image/png"
    staged_notes = list((workspace_cwd / "alfred-attachments").rglob("notes.txt"))
    assert len(staged_notes) == 1
    assert str(staged_notes[0]) in captured[1]["prompt"]
    assert "Compare these" in captured[1]["prompt"]
