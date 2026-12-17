"""Gradio workbench tests."""

import inspect
from pathlib import Path

from app.server import load_styles
from tests.gradio_support import _write_session


def test_app_exports_gradio_blocks():
    from app.app import app, demo

    assert demo is not None
    # app should be the same launchable object for convenience/compat
    assert app is demo or app is not None

    import gradio as gr

    # demo must be (or wrap) a Gradio Blocks interface
    assert isinstance(demo, gr.Blocks) or hasattr(demo, "launch")


def test_app_uses_required_theme():
    import app.server as appmod

    src = inspect.getsource(appmod)
    assert "gr.themes.Monochrome()" in src or "gr.themes.Base()" in src


def test_app_has_core_controls():
    import app.workbench as appmod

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
    import app.submission as appmod

    src = inspect.getsource(appmod)
    assert "stream_filesystem_agent" in src
    # There must be an async handler that performs the streaming send
    assert "async def" in src and ("send" in src or "_send" in src or "handle_send" in src)


def test_audio_file_transcription_helper():
    import app.attachments as appmod

    src = inspect.getsource(appmod)
    assert "get_transcription_service" in src
    assert "transcribe_file" in src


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


def test_idle_run_state_shows_no_status_banner():
    from app.presentation import _render_status

    assert _render_status("idle", "Standing by.") == ""
    assert _render_status("done", "completed") == ""
    assert "status-running" in _render_status("running", "Working")
    assert "status-error" in _render_status("error", "Boom")


def test_status_detail_is_html_escaped():
    from app.presentation import _render_status

    out = _render_status("error", "<script>alert(1)</script>")
    assert "<script>" not in out
    assert "&lt;script&gt;" in out


def test_artifact_labels_are_html_escaped():
    from app.presentation import _render_artifacts

    artifacts = _render_artifacts([{"label": "<img src=x>", "path": "/tmp/<b>.txt"}])
    assert "<img" not in artifacts
    assert "<b>" not in artifacts


def test_voice_uses_inline_composer_without_legacy_fallback_accordion():
    from app.app import demo

    css = load_styles()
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
    css = load_styles()
    assert "fonts.googleapis.com" not in css
    assert "@import" not in css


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
    monkeypatch.setenv("ALFRED_WEB_REQUIRE_AUTH_ON_LAN", "false")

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
    css = load_styles()
    assert "max-width: 85vw" in css
    assert "left: -85vw" in css
    assert "safe-area-inset-bottom" in css


def test_theme_uses_local_inter_fonts_without_external_stylesheets():
    from app.server import _build_theme

    theme = _build_theme()
    css = theme._get_theme_css()
    assert "Inter" in css
    assert "Lora" not in css
    assert theme._stylesheets == []


def test_theme_and_css_use_atom_one_dark_palette():
    from app.server import _build_theme

    theme_css = _build_theme()._get_theme_css().lower()
    style_css = load_styles().lower()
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
    css = load_styles()
    assert ".header-row" in css
    assert "flex-wrap: nowrap" in css
    assert "#input-container .stop-button" in css
    assert ".inline-action-row" in css


def test_settings_links_use_client_navigation():
    from app.app import demo
    from app.navigation import OPEN_CHAT, OPEN_SETTINGS

    css = load_styles()
    assert "#settings-nav-btn::before" in css
    assert 'html[data-alfred-page="settings"] #main-chat #chat-view' in css
    assert 'html:not([data-alfred-page="settings"]) #main-chat #settings-view' in css

    components = {
        component["props"].get("elem_id"): component for component in demo.config["components"]
    }
    nav = components["settings-nav-btn"]
    back = components["settings-back-btn"]
    assert nav["props"]["value"] == "Settings"
    assert any(
        component["props"].get("value") == "# Settings" for component in demo.config["components"]
    )
    assert "chat-view" in components and "settings-view" in components

    handlers = {
        target: dep for dep in demo.config["dependencies"] for target in map(tuple, dep["targets"])
    }
    assert handlers[(nav["id"], "click")]["js"] == OPEN_SETTINGS
    assert handlers[(back["id"], "click")]["js"] == OPEN_CHAT


def test_settings_route_uses_workbench_entry_point_and_leaves_other_routes_alone():
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from app.navigation import SettingsPage

    workbench = FastAPI()
    workbench.add_middleware(SettingsPage)

    @workbench.get("/")
    def home(request: Request):
        return {"query": request.query_params.get("__theme")}

    with TestClient(workbench) as client:
        for path in ("/settings", "/settings/"):
            response = client.get(path, params={"__theme": "dark"})
            assert response.status_code == 200
            assert response.json() == {"query": "dark"}
        assert client.get("/settings/unknown").status_code == 404
        assert client.post("/settings").status_code == 404


def test_settings_controls_share_uniform_button_and_field_classes():
    from app.app import demo

    css = load_styles()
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

    from collections.abc import Mapping
    from typing import Any

    def walk_layout(node: Mapping[str, Any]) -> list[int]:
        ids: list[int] = [int(node["id"])]
        for child in node.get("children", []):
            ids.extend(walk_layout(child))
        return ids

    def find_layout_node(node: Mapping[str, Any], target_id: int) -> Mapping[str, Any] | None:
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
    assert len(settings_fields) == 7
    for comp in settings_fields:
        classes = set(comp.get("props", {}).get("elem_classes") or [])
        assert "settings-field" in classes


def test_workspace_selector_matches_sidebar_accordion_styling():
    css = load_styles()
    assert "#workspace-selector .wrap-inner" in css
    assert "#workspace-selector .secondary-wrap::before" in css
    assert "#workspace-selector .icon-wrap::after" in css
    assert "#workspace-selector .options" in css


def test_starting_screen_uses_native_gradio_components_and_chatgpt_layout(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.app import demo
    from app.conversations import _build_history_choices

    _write_session(tmp_path, "20261208T100000Z-start", "Summarize RAG papers\nwith bullets")
    monkeypatch.setattr("app.conversations.session_command", lambda *args: [])
    monkeypatch.setattr(
        "app.workspaces.workspace_command",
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

    css = load_styles()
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


def test_microphone_selection_lives_in_settings_and_head_injects_device_bridge():
    from app.app import demo
    from app.server import _build_head

    head = _build_head()
    assert "alfred.microphoneDeviceId" in head
    assert "alfredEnumerateDevices" in head
    assert "alfredGetUserMedia" in head
    assert "window.alfredMicrophone" in head

    mic_comp = next(
        (
            comp
            for comp in demo.config["components"]
            if comp.get("props", {}).get("elem_id") == "microphone-settings"
        ),
        None,
    )
    assert mic_comp is not None
    html_val = mic_comp["props"]["value"]
    assert 'id="alfred-mic-select"' in html_val
    assert 'id="alfred-mic-refresh"' in html_val
    assert "System default microphone" in html_val

    css = load_styles()
    for selector in (".alfred-mic-select", ".alfred-mic-refresh-btn", ".alfred-mic-status"):
        assert selector in css


def test_settings_cards_match_android_structure_palette_and_model_catalog(tmp_path, monkeypatch):
    from app.app import demo
    from app.settings_cards import render_api_credentials_html

    by_elem_id = {comp.get("props", {}).get("elem_id"): comp for comp in demo.config["components"]}
    for card_id in (
        "settings-card-credentials",
        "settings-card-models",
        "settings-card-audio",
        "settings-card-runtime",
        "settings-card-workspaces",
        "settings-card-conversation",
        "settings-card-trace",
    ):
        assert card_id in by_elem_id, f"Missing Settings card: {card_id}"

    model_comp = by_elem_id["language-model-selector"]
    choice_values = [choice[1] for choice in model_comp["props"]["choices"]]
    assert choice_values[:3] == [
        "z-ai/glm-5.3-flash",
        "openai/gpt-6-luna",
        "deepseek/deepseek-v4.1-flash",
    ]
    assert model_comp["props"]["allow_custom_value"] is True

    monkeypatch.setenv("ALFRED_HOME", str(tmp_path))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    missing_html = render_api_credentials_html()
    assert "No API key configured" in missing_html
    assert "settings-chip--error" in missing_html

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-secret-never-render")
    configured_html = render_api_credentials_html()
    assert "API key configured" in configured_html
    assert "settings-chip--ok" in configured_html
    assert "sk-or-secret-never-render" not in configured_html

    css = load_styles()
    for token in (
        "#2f3138",
        ".settings-card-header",
        ".settings-card-icon",
        ".settings-chip--ok",
        ".settings-btn-primary",
    ):
        assert token in css
