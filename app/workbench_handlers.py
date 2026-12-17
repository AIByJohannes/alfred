"""Provide UI callback handlers for the Gradio workbench."""

from typing import Any

import gradio as gr

from app.conversations import (
    _ACTIVE_RUN_STATUSES,
    _build_deleted_choices,
    _build_history_choices,
    _clear_state,
)
from scripts.common import answer_question, cancel_run, is_run_active, pending_question


def refresh_deleted(workspace_id: str) -> dict[str, Any]:
    choices, _ = _build_deleted_choices(workspace_id)
    return gr.update(choices=choices, value=None)


def refresh_history(sid: str | None, workspace_id: str) -> dict[str, Any]:
    choices, val = _build_history_choices(sid, workspace_id)
    return gr.update(choices=choices, value=val)


def show_question(sid: str | None, run_status: str) -> tuple[Any, ...]:
    question = pending_question(sid) if run_status == "waiting" else None
    if not question:
        return (
            gr.update(visible=False),
            "",
            gr.update(choices=[], value=None, visible=False),
            gr.update(value="", label="Or write your own answer"),
            None,
        )
    choices = question.get("choices", [])
    return (
        gr.update(visible=True),
        question["question"],
        gr.update(choices=choices, value=None, visible=bool(choices)),
        gr.update(value="", label="Or write your own answer" if choices else "Your answer"),
        question["question_id"],
    )


def answer_question_action(
    sid: str | None,
    qid: str | None,
    selected: str | None,
    custom: str | None,
) -> dict[str, Any]:
    answer = custom if custom and custom.strip() else selected
    if not sid or not qid or answer is None or not answer_question(sid, qid, answer):
        raise gr.Error("Supply an answer to the current question before submitting.")
    return gr.update(visible=False)


def cancel_question_action(sid: str | None, qid: str | None) -> dict[str, Any]:
    if not sid or not qid or not answer_question(sid, qid, None):
        raise gr.Error("This question is no longer pending.")
    return gr.update(visible=False)


def stop_run(sid: str | None) -> tuple[Any, Any]:
    if cancel_run(sid):
        return "cancelling", "Stopping Alfred…"
    if not is_run_active(sid):
        return "idle", "Run already ended."
    return gr.skip(), gr.skip()


def navigation_state(value: str) -> tuple[dict[str, Any], ...]:
    active = value in _ACTIVE_RUN_STATUSES
    enabled = not active
    controls = tuple(gr.update(interactive=enabled) for _ in range(11))
    return (
        *controls,
        gr.update(interactive=enabled, submit_btn=enabled, stop_btn=active),
    )


def action_controls_state(run_status: str, msgs: list[dict]) -> dict[str, Any]:
    active = run_status in _ACTIVE_RUN_STATUSES
    return gr.update(visible=bool(msgs), interactive=not active)


def clear_workspace(
    workspace_id: str,
    sid: str | None,
    run_status: str | None,
    current_prompt: Any,
    current_drafts: dict[str, dict[str, Any]] | None,
):
    return _clear_state(
        "Workspace ready.", workspace_id, sid, run_status, current_prompt, current_drafts
    )


def clear_session(
    workspace_id: str,
    sid: str | None,
    run_status: str | None,
    current_prompt: Any,
    current_drafts: dict[str, dict[str, Any]] | None,
):
    return _clear_state(
        "Session ready.", workspace_id, sid, run_status, current_prompt, current_drafts
    )


def reset_workbench(
    workspace_id: str,
    sid: str | None,
    run_status: str | None,
    current_prompt: Any,
    current_drafts: dict[str, dict[str, Any]] | None,
):
    return _clear_state(
        "Workbench cleared.",
        workspace_id,
        sid,
        run_status,
        current_prompt,
        current_drafts,
        preserve_draft=False,
    )


def clear_workspace_name_input() -> dict[str, Any]:
    return gr.update(value="")
