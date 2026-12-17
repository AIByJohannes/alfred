"""Track ACP streaming run state and construct Gradio submission updates."""

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import gradio as gr

from app.transcript import apply_transcript_event
from scripts.common import pending_question

_UNCHANGED = object()
STREAM_FLUSH_INTERVAL = 0.045
WORKING_DETAIL = "Alfred is processing your query..."

HistoryBuilder = Callable[[str | None, str | None], tuple[list[tuple[str, str]], str | None]]
WorkspaceRegistrar = Callable[[str, str], None]


def submission_update(
    *,
    messages: Any = _UNCHANGED,
    visible_messages: Any = _UNCHANGED,
    artifacts: Any = _UNCHANGED,
    status: Any = _UNCHANGED,
    detail: Any = _UNCHANGED,
    session_id: Any = _UNCHANGED,
    backend: Any = _UNCHANGED,
    clear_image: bool = False,
    prompt: Any = _UNCHANGED,
    history: Any = _UNCHANGED,
) -> tuple[Any, ...]:
    """Build the workbench submit outputs in component order."""
    pending_image = None if clear_image else _UNCHANGED
    values = (
        messages,
        messages if visible_messages is _UNCHANGED else visible_messages,
        artifacts,
        status,
        detail,
        session_id,
        backend,
        pending_image,
        pending_image,
        prompt,
        history,
    )
    return tuple(gr.skip() if value is _UNCHANGED else value for value in values)


SEND_OUTPUT_COUNT = len(submission_update())


@dataclass
class StreamRunState:
    messages: list[dict]
    artifacts: list[dict]
    session_id: str
    backend: str | None
    detail: str = WORKING_DETAIL
    final_status: str = "error"
    final_message: str = "Agent stream ended without a terminal result."
    last_delta_flush: float | None = None
    awaiting_question: bool = False


def apply_delta_event(state: StreamRunState, event: dict) -> tuple[Any, ...] | None:
    updated = apply_transcript_event(state.messages, event)
    if updated is state.messages:
        return None
    state.messages = updated
    now = time.monotonic()
    if state.last_delta_flush is None or (now - state.last_delta_flush) >= STREAM_FLUSH_INTERVAL:
        state.last_delta_flush = now
        return submission_update(visible_messages=state.messages)
    return None


def _apply_tool_event(state: StreamRunState, event: dict, event_type: str) -> tuple[Any, ...]:
    state.messages = apply_transcript_event(state.messages, event)
    tool_name = event.get("name", "tool")
    if event_type == "tool_result" and tool_name == "ask_user":
        # A concurrent ask_user can fail while the first question still awaits input.
        state.awaiting_question = pending_question(state.session_id) is not None
    if state.awaiting_question:
        return submission_update(messages=state.messages, status="waiting", detail=state.detail)
    if event_type == "tool_request":
        state.detail = f"Running {tool_name}..."
    elif state.messages[-1]["status"] == "error":
        state.detail = f"{tool_name} failed; Alfred is continuing..."
    else:
        state.detail = WORKING_DETAIL
    return submission_update(messages=state.messages, status="running", detail=state.detail)


def apply_non_delta_event(
    state: StreamRunState,
    event: dict,
    workspace_id: str,
    *,
    register_session: WorkspaceRegistrar,
    build_history: HistoryBuilder,
) -> tuple[Any, ...] | None:
    et = event.get("type", "")
    state.last_delta_flush = None
    if et == "meta":
        state.session_id = str(event.get("session_id") or state.session_id)
        state.backend = str(event.get("backend") or state.backend)
        if state.session_id:
            register_session(workspace_id, state.session_id)
        choices, val = build_history(state.session_id, workspace_id)
        return submission_update(
            messages=state.messages,
            session_id=state.session_id,
            backend=state.backend,
            history=gr.update(choices=choices, value=val),
        )
    if et in {"question", "question_error"}:
        state.awaiting_question = True
        state.detail = event.get("message") or "Alfred needs your answer."
        return submission_update(messages=state.messages, status="waiting", detail=state.detail)
    if et in {"tool_request", "tool_result"}:
        return _apply_tool_event(state, event, et)
    if et == "artifact":
        state.artifacts = state.artifacts + [event]
        return submission_update(messages=state.messages, artifacts=state.artifacts)
    return None


def record_terminal_event(state: StreamRunState, event: dict) -> bool:
    et = event.get("type", "")
    if et == "done":
        outcome = str(event.get("result", ""))
        state.final_status = {"completed": "done", "cancelled": "cancelled"}.get(outcome, "error")
        state.final_message = event.get("result") or event.get("message") or "Run complete."
        return True
    if et == "error":
        state.final_message = event.get("message") or "The run failed."
        return True
    return False
