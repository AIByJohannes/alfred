"""Render Android-aligned Settings card headers, status chips, and model options."""

from __future__ import annotations

import html
import os
import tomllib

from scripts.common import get_alfred_home, get_default_cwd
from scripts.sandbox import get_sandbox_config

DEFAULT_MODEL_ID = "z-ai/glm-5.3-flash"

SUPPORTED_MODEL_CHOICES: tuple[tuple[str, str], ...] = (
    ("GLM 5.3 Flash (Default)", "z-ai/glm-5.3-flash"),
    ("GPT-6 Luna", "openai/gpt-6-luna"),
    ("DeepSeek V4.1 Flash", "deepseek/deepseek-v4.1-flash"),
)

_CARD_ICONS: dict[str, str] = {
    "key": (
        '<path d="M21 2l-2 2m-7.61 7.61a5.5 5.5 0 1 1-7.778 7.778 '
        '5.5 5.5 0 0 1 7.777-7.777zm0 0L15.5 7.5m0 0l3 3L22 7l-3-3m-3.5 3.5L19 4"/>'
    ),
    "brain": (
        '<path d="M9.5 2A2.5 2.5 0 0 1 12 4.5v15a2.5 2.5 0 0 1-4.96.44 '
        "2.5 2.5 0 0 1-2.96-3.08 3 3 0 0 1-.34-5.58 2.5 2.5 0 0 1 1.32-4.24 "
        '2.5 2.5 0 0 1 4.44-2.04z"/>'
        '<path d="M14.5 2A2.5 2.5 0 0 0 12 4.5v15a2.5 2.5 0 0 0 4.96.44 '
        "2.5 2.5 0 0 0 2.96-3.08 3 3 0 0 0 .34-5.58 2.5 2.5 0 0 0-1.32-4.24 "
        '2.5 2.5 0 0 0-4.44-2.04z"/>'
    ),
    "mic": (
        '<path d="M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z"/>'
        '<path d="M19 10v2a7 7 0 0 1-14 0v-2"/>'
        '<line x1="12" y1="19" x2="12" y2="23"/>'
        '<line x1="8" y1="23" x2="16" y2="23"/>'
    ),
    "shield": '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>',
    "folder": (
        '<path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/>'
    ),
    "chat": '<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>',
    "code": '<polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/>',
}


def _read_config_strings() -> dict[str, str]:
    config_path = get_alfred_home() / "config.toml"
    if not config_path.is_file():
        return {}
    try:
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def is_openrouter_key_configured() -> bool:
    if (os.getenv("OPENROUTER_API_KEY") or "").strip():
        return True
    configured = _read_config_strings().get("openrouter_api_key", "")
    return bool(configured.strip())


def get_default_model() -> str:
    env_model = (os.getenv("OPENROUTER_MODEL") or "").strip()
    if env_model:
        return env_model
    configured = _read_config_strings().get("openrouter_model", "").strip()
    return configured or DEFAULT_MODEL_ID


def get_model_choices() -> list[tuple[str, str]]:
    choices = list(SUPPORTED_MODEL_CHOICES)
    known_ids = {model_id for _, model_id in choices}
    active = get_default_model()
    if active and active not in known_ids:
        choices.insert(0, (f"{active} (Configured)", active))
    return choices


def get_cwd_placeholder() -> str:
    sandbox = get_sandbox_config()
    return str(sandbox.root) if sandbox.enabled else str(get_default_cwd())


def render_card_header(
    icon: str,
    title: str,
    description: str,
    *,
    badge_text: str | None = None,
    badge_tone: str = "neutral",
) -> str:
    svg_body = _CARD_ICONS.get(icon, _CARD_ICONS["code"])
    icon_html = (
        '<span class="settings-card-icon" aria-hidden="true">'
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        'stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        f"{svg_body}</svg></span>"
    )
    badge_html = ""
    if badge_text:
        safe_tone = html.escape(badge_tone)
        safe_badge = html.escape(badge_text)
        badge_html = f'<span class="settings-chip settings-chip--{safe_tone}">{safe_badge}</span>'
    safe_title = html.escape(title)
    safe_desc = html.escape(description)
    return (
        '<div class="settings-card-header">'
        f'<div class="settings-card-header-top">{icon_html}'
        f'<div class="settings-card-title-group">'
        f'<h3 class="settings-card-title">{safe_title}</h3>'
        f"{badge_html}</div></div>"
        f'<p class="settings-card-description">{safe_desc}</p>'
        "</div>"
    )


def render_api_credentials_html() -> str:
    configured = is_openrouter_key_configured()
    badge_text = "API key configured" if configured else "No API key configured"
    badge_tone = "ok" if configured else "error"
    header = render_card_header(
        "key",
        "API Credentials",
        "Get an API key at openrouter.ai. Host credentials are stored locally via "
        "OPENROUTER_API_KEY or ~/.alfred/.env and are never exposed to the browser.",
        badge_text=badge_text,
        badge_tone=badge_tone,
    )
    return f'<div class="settings-status-card">{header}</div>'


def render_audio_header_html() -> str:
    stt_model = (os.getenv("ALFRED_TRANSCRIBE_MODEL") or "base").strip() or "base"
    return render_card_header(
        "mic",
        "Audio & Voice",
        "Choose the microphone for voice input in chat. Speech-to-text runs locally on this host.",
        badge_text=f"Local STT: whisper-{stt_model}",
        badge_tone="info",
    )


def render_runtime_header_html() -> str:
    sandbox = get_sandbox_config()
    badge_text = "LAN sandbox active" if sandbox.enabled else "Localhost mode"
    badge_tone = "ok" if sandbox.enabled else "neutral"
    return render_card_header(
        "shield",
        "Agent & Runtime",
        "Configure the working directory and CLI backend used for agent runs.",
        badge_text=badge_text,
        badge_tone=badge_tone,
    )
