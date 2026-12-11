"""Manage workspaces, conversation history, and navigation state."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import gradio as gr

from app.attachments import attachment_path, parse_prompt_payload
from app.transcript import (
    merge_backend_and_local_messages,
    render_backend_messages,
    replay_local_messages,
)
from scripts.common import (
    get_runtime_root,
    get_sessions_root,
    is_run_active,
    session_command,
    workspace_command,
)


def _short(s: str, n: int = 40) -> str:
    return (s[:n] + "...") if len(s) > n else s


def _parse_session_timestamp(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except ValueError:
        return None


def _format_session_timestamp(value: str) -> str:
    parsed = _parse_session_timestamp(value)
    if parsed is None:
        return value
    return parsed.strftime("%d %b %Y, %H:%M UTC")


DEFAULT_WORKSPACE_ID = "general"


def _workspace_path() -> Path:
    return get_runtime_root() / "workspaces.json"


def _read_workspaces() -> dict[str, dict[str, Any]]:
    legacy: dict[str, dict[str, Any]] = {DEFAULT_WORKSPACE_ID: {"name": "General", "sessions": []}}
    try:
        payload = json.loads(_workspace_path().read_text(encoding="utf-8"))
        if isinstance(payload, dict) and payload:
            legacy = payload
    except (OSError, json.JSONDecodeError):
        pass
    try:
        if _workspace_path().exists():
            workspace_command("import", str(_workspace_path()))
        catalog = workspace_command("list")
        for wid, data in legacy.items():
            if wid not in catalog:
                continue  # Already imported or deliberately deleted from the shared catalog.
            catalog[wid]["sessions"] = list(data.get("sessions", []))
        for item in session_command("list", "--all"):
            workspace = item.get("workspace_id", DEFAULT_WORKSPACE_ID)
            if workspace in catalog:
                # The backend owns identity once a model transcript exists.
                for entry in catalog.values():
                    entry["sessions"] = [
                        sid for sid in entry.get("sessions", []) if sid != item["id"]
                    ]
                catalog[workspace].setdefault("sessions", []).append(item["id"])
        return cast(dict[str, dict[str, Any]], catalog)
    except (RuntimeError, OSError, ValueError):
        return legacy


def _write_workspaces(workspaces: dict[str, dict[str, Any]]) -> None:
    _workspace_path().write_text(json.dumps(workspaces, indent=2), encoding="utf-8")


def _workspace_choices() -> list[tuple[str, str]]:
    return [(data["name"], workspace_id) for workspace_id, data in _read_workspaces().items()]


def _create_workspace(name: str) -> dict[str, Any]:
    cleaned = name.strip()
    workspaces = _read_workspaces()
    if not cleaned:
        return gr.update(choices=_workspace_choices(), value=DEFAULT_WORKSPACE_ID)
    workspace_id = f"workspace-{uuid4().hex[:8]}"
    try:
        workspace_command("create", workspace_id, cleaned[:80])
    except (RuntimeError, OSError, ValueError) as error:
        if not any(
            text in str(error)
            for text in ("Build the Alfred CLI", "does not support shared history")
        ):
            raise gr.Error(f"Workspace creation failed: {error}") from error
        # Offline creation remains usable; the one-time import migrates it after a build.
    workspaces[workspace_id] = {"name": cleaned[:80], "sessions": []}
    _write_workspaces(workspaces)
    return gr.update(choices=_workspace_choices(), value=workspace_id)


def _add_session_to_workspace(workspace_id: str, session_id: str) -> None:
    workspaces = _read_workspaces()
    target_id = workspace_id if workspace_id in workspaces else DEFAULT_WORKSPACE_ID
    for data in workspaces.values():
        data["sessions"] = [sid for sid in data.get("sessions", []) if sid != session_id]
    workspaces[target_id].setdefault("sessions", []).append(session_id)
    _write_workspaces(workspaces)


def get_sessions(
    workspace_id: str | None = None,
    *,
    include_deleted: bool = False,
    deleted_only: bool = False,
) -> list[dict]:
    root = get_sessions_root()
    sessions: list[dict] = []
    if not deleted_only and root.exists():
        for d in sorted(root.iterdir(), key=lambda d: d.name, reverse=True):
            if not d.is_dir():
                continue
            req = d / "request.json"
            if not req.exists():
                continue
            try:
                data = json.loads(req.read_text())
                sessions.append(
                    {
                        "id": d.name,
                        "prompt": data.get("prompt", ""),
                        "timestamp": d.name.split("-")[0],
                    }
                )
            except Exception:
                pass
    try:
        all_sessions = session_command("list", "--all")
        if deleted_only:
            sessions = [item for item in all_sessions if item.get("deleted")]
        else:
            hidden_ids = {item["id"] for item in all_sessions if item.get("deleted")}
            if not include_deleted:
                sessions = [item for item in sessions if item["id"] not in hidden_ids]
            visible_backend = (
                all_sessions
                if include_deleted
                else [item for item in all_sessions if not item.get("deleted")]
            )
            by_id = {item["id"]: item for item in visible_backend}
            for item in sessions:
                backend_item = by_id.get(item["id"])
                if backend_item is not None:
                    item["prompt"] = backend_item.get("prompt") or item["prompt"]
                    if backend_item.get("timestamp"):
                        item["timestamp"] = backend_item["timestamp"]
            known_ids = {item["id"] for item in sessions}
            sessions.extend(item for item in visible_backend if item["id"] not in known_ids)
    except (RuntimeError, OSError, ValueError):
        if deleted_only:
            return []
        # Legacy UI-only histories remain available before the CLI is built.
    epoch_min = datetime.min.replace(tzinfo=UTC)
    sessions.sort(
        key=lambda item: (
            _parse_session_timestamp(str(item.get("timestamp", ""))) or epoch_min,
            str(item.get("id", "")),
        ),
        reverse=True,
    )
    if workspace_id is None:
        return sessions
    workspaces = _read_workspaces()
    known_sessions = {sid for item in workspaces.values() for sid in item.get("sessions", [])}
    allowed = set(workspaces.get(workspace_id, {}).get("sessions", []))
    if workspace_id == DEFAULT_WORKSPACE_ID:
        allowed.update(session["id"] for session in sessions if session["id"] not in known_sessions)
    return [session for session in sessions if session["id"] in allowed]


def _build_history_choices(
    sid: str | None, workspace_id: str | None = DEFAULT_WORKSPACE_ID
) -> tuple[list[tuple[str, str]], str | None]:
    sessions = get_sessions(workspace_id)
    choices: list[tuple[str, str]] = []
    for s in sessions:
        raw_prompt = " ".join(str(s.get("prompt") or "").split())
        lbl = _short(raw_prompt, 36) if raw_prompt else "Empty session"
        choices.append((lbl, s["id"]))
    value = sid if any(c[1] == sid for c in choices) else None
    return choices, value


def _build_deleted_choices(
    workspace_id: str | None = DEFAULT_WORKSPACE_ID,
) -> tuple[list[tuple[str, str]], None]:
    sessions = get_sessions(workspace_id, deleted_only=True)
    choices: list[tuple[str, str]] = []
    for s in sessions:
        lbl = _short(str(s.get("prompt") or "Empty session"), 40)
        ts = _format_session_timestamp(str(s.get("timestamp") or ""))
        if ts:
            lbl = f"{lbl} ({ts})"
        choices.append((lbl, s["id"]))
    return choices, None


_ACTIVE_RUN_STATUSES = frozenset({"running", "waiting", "cancelling"})
_NEW_CHAT_DRAFT_KEY = "__new__"
_LOAD_SESSION_OUTPUT_COUNT = 12


def _draft_key(sid: str | None) -> str:
    return sid or _NEW_CHAT_DRAFT_KEY


def _normalize_draft(payload: Any) -> dict[str, Any]:
    text, raw_files = parse_prompt_payload(payload)
    files: list[str] = []
    for entry in raw_files:
        path = attachment_path(entry)
        if path is not None and path.exists():
            files.append(str(path))
    return {"text": text, "files": files}


def _store_draft(
    drafts: dict[str, dict[str, Any]] | None,
    sid: str | None,
    payload: Any,
) -> dict[str, dict[str, Any]]:
    updated = dict(drafts or {})
    normalized = _normalize_draft(payload)
    key = _draft_key(sid)
    if normalized["text"] or normalized["files"]:
        updated[key] = normalized
    else:
        updated.pop(key, None)
    return updated


def _pop_draft(
    drafts: dict[str, dict[str, Any]],
    sid: str | None,
) -> dict[str, Any]:
    saved = drafts.pop(_draft_key(sid), None)
    if not saved:
        return {"text": "", "files": []}
    return _normalize_draft(saved)


def _failed_navigation_result(
    message: str,
    current_sid: str | None,
    workspace_id: str,
) -> tuple[Any, ...]:
    choices, value = _build_history_choices(current_sid, workspace_id)
    return (
        gr.skip(),
        gr.skip(),
        gr.skip(),
        "error",
        message,
        gr.skip(),
        gr.skip(),
        gr.skip(),
        gr.update(choices=choices, value=value),
        gr.skip(),
        gr.skip(),
        gr.skip(),
    )


def _read_ndjson(path: Path) -> list[dict]:
    records: list[dict] = []
    try:
        for line in path.read_text().splitlines():
            if line.strip():
                records.append(json.loads(line))
    except (OSError, ValueError):
        # Keep records read before an incomplete line in an active run.
        pass
    return records


def _load_session_into_state(
    sid: str,
    workspace_id: str = DEFAULT_WORKSPACE_ID,
    current_sid: str | None = None,
    current_status: str | None = None,
    current_prompt: Any = None,
    drafts: dict[str, dict[str, Any]] | None = None,
) -> tuple[Any, ...]:
    if not sid or current_status in _ACTIVE_RUN_STATUSES or is_run_active(current_sid):
        return tuple(gr.skip() for _ in range(_LOAD_SESSION_OUTPUT_COUNT))
    if not all(char.isascii() and (char.isalnum() or char in "-_") for char in sid):
        return _failed_navigation_result(
            "Invalid session identity; previous selection is preserved.",
            current_sid,
            workspace_id,
        )
    session_dir = get_sessions_root() / sid
    backend_messages = None
    try:
        shown = session_command("show", sid, "--workspace", workspace_id)
        if isinstance(shown, dict) and isinstance(shown.get("messages"), list):
            backend_messages = shown["messages"]
    except RuntimeError as error:
        if "another workspace" in str(error) or "deleted" in str(error):
            return _failed_navigation_result(
                f"{error}; previous selection is preserved.",
                current_sid,
                workspace_id,
            )
    except (OSError, ValueError):
        pass
    if (session_dir / "messages.ndjson").exists():
        try:
            meta = json.loads((session_dir / "request.json").read_text())
        except (OSError, ValueError):
            meta = {}
        events = _read_ndjson(session_dir / "events.ndjson")
        messages_list = _read_ndjson(session_dir / "messages.ndjson")
        local_messages = replay_local_messages(session_dir, meta, events, messages_list)
        new_msgs = merge_backend_and_local_messages(backend_messages, local_messages)
        new_artifacts = [event for event in events if event.get("type") == "artifact"]
    elif backend_messages is not None:
        new_msgs = render_backend_messages(backend_messages)
        new_artifacts = []
    else:
        return _failed_navigation_result(
            "Conversation could not be loaded; previous selection is preserved.",
            current_sid,
            workspace_id,
        )

    choices, _ = _build_history_choices(sid, workspace_id)
    updated_drafts = _store_draft(drafts, current_sid, current_prompt)
    restored_draft = _pop_draft(updated_drafts, sid)
    active = is_run_active(sid)
    return (
        new_msgs,
        new_artifacts,
        sid,
        "running" if active else "idle",
        "Alfred is still working…" if active else "Session loaded.",
        None,
        None,
        None,
        gr.update(choices=choices, value=sid),
        new_msgs,
        gr.update(value=restored_draft),
        updated_drafts,
    )


def _inspect_trace(sid: str | None) -> tuple[str, str | None]:
    if not sid:
        return "", None
    if not all(char.isascii() and (char.isalnum() or char in "-_") for char in sid):
        raise gr.Error("Invalid conversation identity")
    events_path = get_sessions_root() / sid / "events.ndjson"
    payload: dict[str, Any] = {"id": sid}
    if events_path.exists():
        # Preserve the original serialized lines as well as their decoded values.
        payload["raw_events_ndjson"] = events_path.read_text(encoding="utf-8")
    try:
        payload["backend"] = session_command("show", sid)
    except (RuntimeError, OSError, ValueError) as error:
        payload["backend_error"] = str(error)
    raw = json.dumps(payload, indent=2, ensure_ascii=False)
    export_dir = get_sessions_root() / sid / "artifacts"
    export_dir.mkdir(parents=True, exist_ok=True)
    export_path = export_dir / "full-trace.json"
    export_path.write_text(raw, encoding="utf-8")
    return raw, str(export_path)


def _clear_state(
    msg: str,
    workspace_id: str = DEFAULT_WORKSPACE_ID,
    current_sid: str | None = None,
    current_status: str | None = None,
    current_prompt: Any = None,
    drafts: dict[str, dict[str, Any]] | None = None,
    *,
    preserve_draft: bool = True,
):
    if current_status in _ACTIVE_RUN_STATUSES or is_run_active(current_sid):
        raise gr.Error("This conversation is still running. Press Stop before switching chats.")
    updated_drafts = dict(drafts or {})
    if preserve_draft and current_sid:
        updated_drafts = _store_draft(updated_drafts, current_sid, current_prompt)
    elif current_sid:
        updated_drafts.pop(current_sid, None)
    updated_drafts.pop(_NEW_CHAT_DRAFT_KEY, None)
    choices, _ = _build_history_choices(None, workspace_id)
    return (
        [],
        None,
        [],
        "idle",
        msg,
        None,
        None,
        None,
        gr.update(value={"text": "", "files": []}),
        gr.update(choices=choices, value=None),
        updated_drafts,
        [],
    )


def _fork_session(
    current_msgs: list[dict],
    current_artifacts: list[dict],
    workspace_id: str,
    source_sid: str | None = None,
    current_status: str | None = None,
    current_prompt: Any = None,
    drafts: dict[str, dict[str, Any]] | None = None,
):
    if current_status in _ACTIVE_RUN_STATUSES or is_run_active(source_sid):
        raise gr.Error("This conversation is still running. Press Stop before forking.")
    fork_sid = None
    if source_sid:
        try:
            fork_sid = session_command("fork", source_sid, "--workspace", workspace_id)["id"]
        except (RuntimeError, OSError, ValueError) as error:
            raise gr.Error(f"Fork failed; source conversation preserved: {error}") from error
        _add_session_to_workspace(workspace_id, fork_sid)
    updated_drafts = (
        _store_draft(drafts, source_sid, current_prompt) if source_sid else dict(drafts or {})
    )
    choices, _ = _build_history_choices(fork_sid, workspace_id)
    return (
        current_msgs,
        fork_sid,
        current_artifacts,
        "idle",
        "Fork ready.",
        None,
        None,
        None,
        gr.update(value={"text": "", "files": []}),
        gr.update(choices=choices, value=fork_sid),
        updated_drafts,
        current_msgs,
    )


def _rename_chat(
    sid: str | None,
    title: str,
    workspace_id: str,
    current_status: str | None = None,
):
    if current_status in _ACTIVE_RUN_STATUSES or is_run_active(sid):
        raise gr.Error("This conversation is still running. Press Stop before renaming.")
    if not sid:
        raise gr.Error("Select a saved conversation before renaming.")
    try:
        session_command("rename", sid, title, "--workspace", workspace_id)
    except (RuntimeError, OSError, ValueError) as error:
        raise gr.Error(str(error)) from error
    choices, value = _build_history_choices(sid, workspace_id)
    return gr.update(choices=choices, value=value)


def _delete_chat(
    sid: str | None,
    workspace_id: str = DEFAULT_WORKSPACE_ID,
    current_status: str | None = None,
    current_prompt: Any = None,
    drafts: dict[str, dict[str, Any]] | None = None,
):
    if current_status in _ACTIVE_RUN_STATUSES or is_run_active(sid):
        raise gr.Error("This conversation is still running. Press Stop before deleting.")
    if not sid:
        raise gr.Error("Select a saved conversation before deleting.")
    try:
        session_command("delete", sid, "--workspace", workspace_id)
    except (RuntimeError, OSError, ValueError) as error:
        raise gr.Error(str(error)) from error
    cleared = _clear_state(
        "Conversation hidden. Restore it from Deleted conversations if needed.",
        workspace_id,
        sid,
        current_status,
        current_prompt,
        drafts,
        preserve_draft=False,
    )
    deleted_choices, _ = _build_deleted_choices(workspace_id)
    return (*cleared, gr.update(choices=deleted_choices, value=None))


def _restore_chat(
    deleted_sid: str | None,
    current_sid: str | None,
    workspace_id: str = DEFAULT_WORKSPACE_ID,
    current_status: str | None = None,
):
    if current_status in _ACTIVE_RUN_STATUSES or is_run_active(current_sid):
        raise gr.Error("This conversation is still running. Press Stop before restoring.")
    if not deleted_sid:
        raise gr.Error("Select a deleted conversation to restore.")
    try:
        session_command("restore", deleted_sid, "--workspace", workspace_id)
    except (RuntimeError, OSError, ValueError) as error:
        raise gr.Error(str(error)) from error
    choices, value = _build_history_choices(current_sid, workspace_id)
    deleted_choices, _ = _build_deleted_choices(workspace_id)
    return (
        gr.update(choices=choices, value=value),
        gr.update(choices=deleted_choices, value=None),
        "done",
        "Conversation restored.",
    )


def _rename_workspace(workspace_id: str, name: str):
    try:
        workspace_command("rename", workspace_id, name)
    except (RuntimeError, OSError, ValueError) as error:
        raise gr.Error(str(error)) from error
    return gr.update(choices=_workspace_choices(), value=workspace_id)


def _delete_workspace(workspace_id: str):
    try:
        workspace_command("delete", workspace_id)
    except (RuntimeError, OSError, ValueError) as error:
        raise gr.Error(str(error)) from error
    # Drop the disposable UI membership only after the backend commits.
    local = _read_workspaces()
    local.pop(workspace_id, None)
    _write_workspaces(local)
    return gr.update(choices=_workspace_choices(), value=DEFAULT_WORKSPACE_ID)
