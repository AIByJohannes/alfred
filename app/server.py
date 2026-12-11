"""Configure and launch the Alfred web service."""

import os
import sys
from pathlib import Path
from typing import Any

import gradio as gr
from starlette.middleware import Middleware

from app.navigation import SETTINGS_PATH, SettingsPage

# Alfred is dark-first. Gradio selects light/dark from the system preference or
# the documented `__theme` query parameter, so set that parameter once on load.
# This avoids hardcoding a palette and keeps native theme variables authoritative.
_FORCE_DARK_HEAD = """
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
<link rel="icon" type="image/png" href="/favicon.ico" />
<link rel="apple-touch-icon" href="/pwa_icon/192" />
<script>
(function () {
  var url = new URL(window.location.href);
  if (!url.searchParams.has("__theme")) {
    url.searchParams.set("__theme", "dark");
    window.location.replace(url.toString());
  }
})();
</script>
"""

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _parse_web_auth(raw: str | None) -> list[tuple[str, str]] | None:
    if raw is None or not raw.strip():
        return None
    credentials: list[tuple[str, str]] = []
    for chunk in raw.replace("\n", ",").split(","):
        entry = chunk.strip()
        if not entry:
            continue
        if ":" not in entry:
            msg = "ALFRED_WEB_AUTH entries must be formatted as username:password"
            raise ValueError(msg)
        username, password = entry.split(":", 1)
        username = username.strip()
        if not username or not password:
            msg = "ALFRED_WEB_AUTH entries must include non-empty username and password"
            raise ValueError(msg)
        credentials.append((username, password))
    if not credentials:
        msg = "ALFRED_WEB_AUTH must contain at least one username:password entry"
        raise ValueError(msg)
    return credentials


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    msg = f"{name} must be a boolean (true/false), got {raw!r}"
    raise ValueError(msg)


def get_launch_config() -> dict[str, Any]:
    raw_host = os.getenv("ALFRED_WEB_HOST") or os.getenv("GRADIO_SERVER_NAME") or "127.0.0.1"
    server_name = raw_host.strip() or "127.0.0.1"

    raw_port = os.getenv("ALFRED_WEB_PORT") or os.getenv("GRADIO_SERVER_PORT") or "8501"
    try:
        server_port = int(raw_port.strip())
    except ValueError as error:
        msg = f"Invalid web port: {raw_port!r}"
        raise ValueError(msg) from error
    if not (1 <= server_port <= 65535):
        msg = f"Web port must be between 1 and 65535, got {server_port}"
        raise ValueError(msg)

    auth = _parse_web_auth(os.getenv("ALFRED_WEB_AUTH"))

    raw_cert = (os.getenv("ALFRED_WEB_SSL_CERTFILE") or "").strip() or None
    raw_key = (os.getenv("ALFRED_WEB_SSL_KEYFILE") or "").strip() or None
    if bool(raw_cert) != bool(raw_key):
        msg = "Both ALFRED_WEB_SSL_CERTFILE and ALFRED_WEB_SSL_KEYFILE must be set together"
        raise ValueError(msg)
    if raw_cert and not Path(raw_cert).is_file():
        msg = f"ALFRED_WEB_SSL_CERTFILE does not exist: {raw_cert}"
        raise ValueError(msg)
    if raw_key and not Path(raw_key).is_file():
        msg = f"ALFRED_WEB_SSL_KEYFILE does not exist: {raw_key}"
        raise ValueError(msg)
    ssl_verify = _parse_bool_env("ALFRED_WEB_SSL_VERIFY", default=True)

    return {
        "server_name": server_name,
        "server_port": server_port,
        "auth": auth,
        "auth_message": "Sign in to access Alfred." if auth else None,
        "pwa": True,
        "favicon_path": str(Path(__file__).parent / "favicon.png"),
        "ssl_certfile": raw_cert,
        "ssl_keyfile": raw_key,
        "ssl_verify": ssl_verify,
    }


def _build_theme() -> gr.Theme:
    theme = gr.themes.Base().set(
        body_background_fill_dark="#282c34",
        background_fill_primary_dark="#282c34",
        background_fill_secondary_dark="#21252b",
        body_text_color_dark="#abb2bf",
        body_text_color_subdued_dark="#7f848e",
        block_background_fill_dark="#2c313c",
        block_border_color_dark="rgba(171, 178, 191, 0.14)",
        block_border_width="1px",
        block_radius="14px",
        block_title_text_color_dark="#abb2bf",
        container_radius="14px",
        border_color_primary_dark="rgba(171, 178, 191, 0.15)",
        code_background_fill_dark="#21252b",
        input_background_fill_dark="#2c313a",
        input_background_fill_focus_dark="#323842",
        input_border_color_dark="rgba(171, 178, 191, 0.18)",
        input_border_color_hover_dark="rgba(171, 178, 191, 0.30)",
        input_border_color_focus_dark="rgba(97, 175, 239, 0.60)",
        input_radius="18px",
        input_shadow_dark="0 2px 12px rgba(0, 0, 0, 0.25)",
        input_shadow_focus_dark="0 0 0 2px rgba(97, 175, 239, 0.24)",
        button_large_radius="12px",
        button_medium_radius="10px",
        button_small_radius="10px",
        button_primary_background_fill_dark="#61afef",
        button_primary_background_fill_hover_dark="#74baf2",
        button_primary_border_color_dark="transparent",
        button_primary_text_color_dark="#181a1f",
        button_secondary_background_fill_dark="#323842",
        button_secondary_background_fill_hover_dark="#3a404c",
        button_secondary_border_color_dark="rgba(171, 178, 191, 0.16)",
        button_secondary_text_color_dark="#d7dae0",
    )
    theme.font = (
        "'Inter', ui-sans-serif, system-ui, -apple-system, "
        "BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif"
    )
    theme.font_mono = "'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"
    theme._stylesheets = []
    return theme


def load_styles() -> str:
    root = Path(__file__).parent / "styles"
    return "\n".join(
        (root / f"{section}.css").read_text(encoding="utf-8")
        for section in ("shell", "settings", "chat", "responsive")
    )


def _build_head() -> str:
    navigation = Path(__file__).with_name("navigation.js").read_text(encoding="utf-8")
    navigation = navigation.replace("__ALFRED_SETTINGS_PATH__", SETTINGS_PATH)
    return f"<script>{navigation}</script>\n{_FORCE_DARK_HEAD}"


def serve(demo: gr.Blocks) -> None:
    launch_config = get_launch_config()
    if launch_config["server_name"] not in _LOOPBACK_HOSTS and launch_config["auth"] is None:
        print(
            "Warning: Alfred web UI is bound to a non-loopback host without ALFRED_WEB_AUTH.",
            file=sys.stderr,
        )
    demo.launch(
        server_name=launch_config["server_name"],
        server_port=launch_config["server_port"],
        auth=launch_config["auth"],
        auth_message=launch_config["auth_message"],
        pwa=launch_config["pwa"],
        favicon_path=launch_config["favicon_path"],
        ssl_certfile=launch_config["ssl_certfile"],
        ssl_keyfile=launch_config["ssl_keyfile"],
        ssl_verify=launch_config["ssl_verify"],
        theme=_build_theme(),
        css=load_styles(),
        head=_build_head(),
        app_kwargs={"middleware": [Middleware(SettingsPage)]},
        footer_links=[],
    )
