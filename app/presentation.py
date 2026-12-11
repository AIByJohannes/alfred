"""Render status, artifacts, and view changes for the workbench."""

import html
from pathlib import Path


def _render_status(st: str, dt: str) -> str:
    if st in {"idle", "done"}:
        # Quiet defaults: no banner noise when idle or after a turn completes.
        return ""
    if st in {"running", "waiting", "cancelling"}:
        icon = '<span class="status-spinner" aria-hidden="true"></span>'
        cls = "status-running"
    else:
        icon = ""
        cls = "status-error"
    label = html.escape("Stopping Alfred…" if st == "cancelling" else str(dt or ""))
    return (
        f'<div class="status-banner {cls}">{icon}'
        f'<span id="status-indicator">{label}</span></div>'
    )


def _render_artifacts(arts: list[dict]) -> str:
    if not arts:
        return ""
    h = (
        '<h4 style="font-weight:600;margin-bottom:0.75rem;'
        'font-size:0.95rem;color:var(--text-muted)">Artifacts</h4>'
    )
    parts = [f"<div>{h}"]
    for art in arts:
        label = html.escape(str(art.get("label", "artifact")))
        path = art.get("path") or art.get("url") or "pending"
        name = html.escape(Path(path).name if path != "pending" else "pending")
        parts.append(
            '<div class="artifact-card">'
            f'<span style="font-weight:500">📦 {label}</span>'
            f'<span style="font-size:0.75rem;color:var(--text-muted);word-break:break-all;'
            f'margin-top:2px">{name}</span></div>'
        )
    parts.append("</div>")
    return "".join(parts)
