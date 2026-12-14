"""Manage conversation history actions and Gradio navigation state."""

from typing import Any

import gradio as gr

from app.drafts import NEW_CHAT_DRAFT_KEY, pop_draft, store_draft
from app.session_catalog import (
    export_session_trace,
    filter_sessions_by_workspace,
    format_deleted_choices,
    format_history_choices,
    is_valid_session_id,
    load_session_transcript,
    merge_backend_sessions,
    read_local_sessions,
    sort_sessions,
)
from app.session_catalog import format_session_timestamp as _format_session_timestamp
from app.workspaces import DEFAULT_WORKSPACE_ID, read_workspaces
from app.workspaces import add_session_to_workspace as _add_session_to_workspace
from app.workspaces import create_workspace as _create_workspace
from app.workspaces import delete_workspace as _delete_workspace
from app.workspaces import rename_workspace as _rename_workspace
from app.workspaces import workspace_choices as _workspace_choices
from scripts.common import get_sessions_root, is_run_active, session_command

_ACTIVE_RUN_STATUSES = frozenset({"running", "waiting", "cancelling"})
_LOAD_SESSION_OUTPUT_COUNT = 12

__all__ = [
    "DEFAULT_WORKSPACE_ID",
    "_ACTIVE_RUN_STATUSES",
    "_add_session_to_workspace",
    "_build_deleted_choices",
    "_build_history_choices",
    "_clear_state",
    "_create_workspace",
    "_delete_chat",
    "_delete_workspace",
    "_fork_session",
    "_format_session_timestamp",
    "_inspect_trace",
    "_load_session_into_state",
    "_rename_chat",
    "_rename_workspace",
    "_restore_chat",
    "_workspace_choices",
    "get_sessions",
]


def _ensure_not_running(sid: str | None, current_status: str | None, action: str) -> None:
    if current_status in _ACTIVE_RUN_STATUSES or is_run_active(sid):
        raise gr.Error(f"This conversation is still running. Press Stop before {action}.")


def get_sessions(
    workspace_id: str | None = None,
    *,
    include_deleted: bool = False,
    deleted_only: bool = False,
) -> list[dict]:
    sessions = [] if deleted_only else read_local_sessions(get_sessions_root())
    backend_sessions: list[dict] | None = None
    try:
        backend_sessions = session_command("list", "--all")
        sessions = merge_backend_sessions(
            sessions,
            backend_sessions,
            include_deleted=include_deleted,
            deleted_only=deleted_only,
        )
    except (RuntimeError, OSError, ValueError):
        if deleted_only:
            return []
        # Legacy UI-only histories remain available before the CLI is built.
    sessions = sort_sessions(sessions)
    if workspace_id is None:
        return sessions
    workspaces = read_workspaces(backend_sessions=backend_sessions)
    return filter_sessions_by_workspace(sessions, workspace_id, workspaces)


def _build_history_choices(
    sid: str | None, workspace_id: str | None = DEFAULT_WORKSPACE_ID
) -> tuple[list[tuple[str, str]], str | None]:
    return format_history_choices(get_sessions(workspace_id), sid)


def _build_deleted_choices(
    workspace_id: str | None = DEFAULT_WORKSPACE_ID,
) -> tuple[list[tuple[str, str]], None]:
    return format_deleted_choices(get_sessions(workspace_id, deleted_only=True))


def _failed_navigation_result(
    message: str, current_sid: str | None, workspace_id: str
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


def _fetch_backend_messages(sid: str, workspace_id: str) -> tuple[list[dict] | None, str | None]:
    try:
        shown = session_command("show", sid, "--workspace", workspace_id)
        if isinstance(shown, dict) and isinstance(shown.get("messages"), list):
            return shown["messages"], None
    except RuntimeError as error:
        if "another workspace" in str(error) or "deleted" in str(error):
            return None, f"{error}; previous selection is preserved."
    except (OSError, ValueError):
        pass
    return None, None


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
    if not is_valid_session_id(sid):
        return _failed_navigation_result(
            "Invalid session identity; previous selection is preserved.", current_sid, workspace_id
        )
    backend_messages, access_error = _fetch_backend_messages(sid, workspace_id)
    if access_error:
        return _failed_navigation_result(access_error, current_sid, workspace_id)
    loaded = load_session_transcript(get_sessions_root() / sid, backend_messages)
    if loaded is None:
        return _failed_navigation_result(
            "Conversation could not be loaded; previous selection is preserved.",
            current_sid,
            workspace_id,
        )
    new_msgs, new_artifacts = loaded
    choices, _ = _build_history_choices(sid, workspace_id)
    updated_drafts = store_draft(drafts, current_sid, current_prompt)
    restored_draft = pop_draft(updated_drafts, sid)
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
    if not is_valid_session_id(sid):
        raise gr.Error("Invalid conversation identity")
    backend_payload: Any = None
    backend_error: str | None = None
    try:
        backend_payload = session_command("show", sid)
    except (RuntimeError, OSError, ValueError) as error:
        backend_error = str(error)
    return export_session_trace(
        get_sessions_root() / sid,
        sid,
        backend_payload=backend_payload,
        backend_error=backend_error,
    )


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
    _ensure_not_running(current_sid, current_status, "switching chats")
    updated_drafts = dict(drafts or {})
    if preserve_draft and current_sid:
        updated_drafts = store_draft(updated_drafts, current_sid, current_prompt)
    elif current_sid:
        updated_drafts.pop(current_sid, None)
    updated_drafts.pop(NEW_CHAT_DRAFT_KEY, None)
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
    _ensure_not_running(source_sid, current_status, "forking")
    fork_sid = None
    if source_sid:
        try:
            fork_sid = session_command("fork", source_sid, "--workspace", workspace_id)["id"]
        except (RuntimeError, OSError, ValueError) as error:
            raise gr.Error(f"Fork failed; source conversation preserved: {error}") from error
        _add_session_to_workspace(workspace_id, fork_sid)
    updated_drafts = (
        store_draft(drafts, source_sid, current_prompt) if source_sid else dict(drafts or {})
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


def _rename_chat(sid: str | None, title: str, workspace_id: str, current_status: str | None = None):
    _ensure_not_running(sid, current_status, "renaming")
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
    _ensure_not_running(sid, current_status, "deleting")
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
    _ensure_not_running(current_sid, current_status, "restoring")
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
