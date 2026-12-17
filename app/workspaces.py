"""Manage workspace persistence, backend sync, and workspace UI actions."""

import json
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import gradio as gr

from scripts.common import get_runtime_root, session_command, workspace_command
from scripts.sandbox import get_sandbox_config

DEFAULT_WORKSPACE_ID = "general"


def _workspace_path() -> Path:
    return get_runtime_root() / "workspaces.json"


def _read_legacy_workspaces() -> dict[str, dict[str, Any]]:
    legacy: dict[str, dict[str, Any]] = {DEFAULT_WORKSPACE_ID: {"name": "General", "sessions": []}}
    try:
        payload = json.loads(_workspace_path().read_text(encoding="utf-8"))
        if isinstance(payload, dict) and payload:
            return payload
    except (OSError, json.JSONDecodeError):
        pass
    return legacy


def _sync_session_memberships(
    catalog: dict[str, dict[str, Any]],
    sessions: list[dict[str, Any]],
) -> None:
    for item in sessions:
        workspace = item.get("workspace_id", DEFAULT_WORKSPACE_ID)
        if workspace not in catalog:
            continue
        # The backend owns identity once a model transcript exists.
        for entry in catalog.values():
            entry["sessions"] = [sid for sid in entry.get("sessions", []) if sid != item["id"]]
        catalog[workspace].setdefault("sessions", []).append(item["id"])


def read_workspaces(
    *,
    backend_sessions: list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    legacy = _read_legacy_workspaces()
    try:
        # Web state starts with its own catalog. The UI cache is outside bubblewrap.
        if not get_sandbox_config().enabled and _workspace_path().exists():
            workspace_command("import", str(_workspace_path()))
        catalog = cast(dict[str, dict[str, Any]], workspace_command("list"))
        for wid, data in legacy.items():
            if wid in catalog:
                catalog[wid]["sessions"] = list(data.get("sessions", []))
        sessions = (
            backend_sessions if backend_sessions is not None else session_command("list", "--all")
        )
        _sync_session_memberships(catalog, sessions)
        return catalog
    except (RuntimeError, OSError, ValueError):
        return legacy


def write_workspaces(workspaces: dict[str, dict[str, Any]]) -> None:
    _workspace_path().write_text(json.dumps(workspaces, indent=2), encoding="utf-8")


def workspace_choices() -> list[tuple[str, str]]:
    return [(data["name"], workspace_id) for workspace_id, data in read_workspaces().items()]


def add_session_to_workspace(workspace_id: str, session_id: str) -> None:
    workspaces = read_workspaces()
    target_id = workspace_id if workspace_id in workspaces else DEFAULT_WORKSPACE_ID
    for data in workspaces.values():
        data["sessions"] = [sid for sid in data.get("sessions", []) if sid != session_id]
    workspaces[target_id].setdefault("sessions", []).append(session_id)
    write_workspaces(workspaces)


def create_workspace(name: str) -> dict[str, Any]:
    cleaned = name.strip()
    workspaces = read_workspaces()
    if not cleaned:
        return gr.update(choices=workspace_choices(), value=DEFAULT_WORKSPACE_ID)
    workspace_id = f"workspace-{uuid4().hex[:8]}"
    try:
        workspace_command("create", workspace_id, cleaned[:80])
    except (RuntimeError, OSError, ValueError) as error:
        if get_sandbox_config().enabled or not any(
            text in str(error)
            for text in ("Build the Alfred CLI", "does not support shared history")
        ):
            raise gr.Error(f"Workspace creation failed: {error}") from error
        # Offline creation remains usable; the one-time import migrates it after a build.
    workspaces[workspace_id] = {"name": cleaned[:80], "sessions": []}
    write_workspaces(workspaces)
    return gr.update(choices=workspace_choices(), value=workspace_id)


def rename_workspace(workspace_id: str, name: str) -> dict[str, Any]:
    try:
        workspace_command("rename", workspace_id, name)
    except (RuntimeError, OSError, ValueError) as error:
        raise gr.Error(str(error)) from error
    return gr.update(choices=workspace_choices(), value=workspace_id)


def delete_workspace(workspace_id: str) -> dict[str, Any]:
    try:
        workspace_command("delete", workspace_id)
    except (RuntimeError, OSError, ValueError) as error:
        raise gr.Error(str(error)) from error
    # Drop the disposable UI membership only after the backend commits.
    local = read_workspaces()
    local.pop(workspace_id, None)
    write_workspaces(local)
    return gr.update(choices=workspace_choices(), value=DEFAULT_WORKSPACE_ID)
