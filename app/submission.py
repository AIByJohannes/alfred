"""Coordinate Gradio prompt submission, transcription, and ACP streaming."""

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Any

import gradio as gr

from app.attachments import parse_prompt_payload, split_attachments
from app.attachments import transcribe_audio_entries as _transcribe_audio_entries
from app.conversations import _add_session_to_workspace, _build_history_choices
from app.drafts import normalize_draft
from app.submission_prep import (
    build_agent_prompt,
    build_stream_kwargs,
    build_user_content,
    combine_transcript,
    prepare_attachments,
    resolve_effective_cwd,
    unreadable_attachment_detail,
)
from app.submission_state import (
    SEND_OUTPUT_COUNT as _SEND_OUTPUT_COUNT,
)
from app.submission_state import (
    StreamRunState,
    apply_delta_event,
    apply_non_delta_event,
    record_terminal_event,
)
from app.submission_state import (
    submission_update as _submission_update,
)
from app.transcript import mark_last_assistant
from scripts.common import ensure_session, is_run_active
from scripts.fs_agent import stream_filesystem_agent

_RUN_HEARTBEAT_INTERVAL = 5.0

__all__ = [
    "_RUN_HEARTBEAT_INTERVAL",
    "_SEND_OUTPUT_COUNT",
    "_build_history_choices",
    "_handle_send_stream",
    "_handle_voice_prompt_change",
    "_submission_update",
    "_transcribe_audio_entries",
    "stream_filesystem_agent",
]


def _state_snapshot_update(
    *,
    status: str,
    detail: str,
    current_msgs: list[dict],
    current_artifacts: list[dict],
    current_sid: str | None,
    current_res: str | None,
    workspace_id: str,
    prompt: Any,
) -> tuple[Any, ...]:
    choices, val = _build_history_choices(current_sid, workspace_id)
    return _submission_update(
        messages=current_msgs,
        artifacts=current_artifacts,
        status=status,
        detail=detail,
        session_id=current_sid,
        backend=current_res,
        clear_image=True,
        prompt=prompt,
        history=gr.update(choices=choices, value=val),
    )


async def _stream_agent_events(
    gen: AsyncIterator[dict[str, Any]],
    state: StreamRunState,
    workspace_id: str,
    initial_choices: list[tuple[str, str]],
    initial_val: str | None,
) -> AsyncIterator[tuple[Any, ...]]:
    started_at = time.monotonic()
    # Start reading before publishing the session ID so Stop can reach the ACP run
    # even while its subprocess is starting and before it sends its first event.
    next_event = asyncio.ensure_future(anext(gen))
    try:
        yield _submission_update(
            messages=state.messages,
            artifacts=state.artifacts,
            status="running",
            detail=state.detail,
            session_id=state.session_id,
            backend=state.backend,
            clear_image=True,
            prompt=gr.update(
                value={"text": "", "files": []}, interactive=False, submit_btn=False, stop_btn=True
            ),
            history=gr.update(choices=initial_choices, value=initial_val),
        )
        while True:
            ready, _ = await asyncio.wait({next_event}, timeout=_RUN_HEARTBEAT_INTERVAL)
            if not ready:
                elapsed = int(time.monotonic() - started_at)
                yield _submission_update(detail=f"{state.detail} ({elapsed}s elapsed)")
                continue
            try:
                event = next_event.result()
            except StopAsyncIteration:
                break
            if record_terminal_event(state, event):
                break
            next_event = asyncio.ensure_future(anext(gen))
            update = (
                apply_delta_event(state, event)
                if event.get("type") == "delta"
                else apply_non_delta_event(
                    state,
                    event,
                    workspace_id,
                    register_session=_add_session_to_workspace,
                    build_history=_build_history_choices,
                )
            )
            if update is not None:
                yield update
    except Exception as exc:
        state.final_message = f"Error: {exc}"
    finally:
        if not next_event.done():
            next_event.cancel()
        await asyncio.gather(next_event, return_exceptions=True)
        aclose = getattr(gen, "aclose", None)
        if aclose is not None:
            await aclose()


async def _handle_voice_prompt_change(
    prompt_text: Any,
    current_msgs: list[dict],
    img_b64: str | None,
    cwd_val: str | None,
    backend_val: str,
    current_artifacts: list[dict],
    current_sid: str | None,
    current_res: str | None,
    workspace_id: str,
    model_val: str | None = None,
):
    prompt_str, attached_files = parse_prompt_payload(prompt_text)
    audio_files, other_files = split_attachments(attached_files)
    if not audio_files:
        # Gradio maps a zero-yield async generator to None for every output,
        # which clears the composer state and breaks subsequent text submits.
        yield _submission_update()
        return
    if is_run_active(current_sid):
        gr.Warning("This conversation is still running. Press Stop before recording voice.")
        yield _submission_update(
            prompt=gr.update(value=normalize_draft({"text": prompt_str, "files": other_files}))
        )
        return

    preserved_prompt = gr.update(value=normalize_draft({"text": prompt_str, "files": other_files}))
    yield _state_snapshot_update(
        status="running",
        detail="Transcribing voice…",
        current_msgs=current_msgs,
        current_artifacts=current_artifacts,
        current_sid=current_sid,
        current_res=current_res,
        workspace_id=workspace_id,
        prompt=preserved_prompt,
    )

    transcript, error = await _transcribe_audio_entries(audio_files)
    if error or not transcript:
        yield _state_snapshot_update(
            status="error" if error else "idle",
            detail=f"Transcription error: {error}" if error else "Audio transcription empty.",
            current_msgs=current_msgs,
            current_artifacts=current_artifacts,
            current_sid=current_sid,
            current_res=current_res,
            workspace_id=workspace_id,
            prompt=preserved_prompt,
        )
        return

    combined = combine_transcript(prompt_str, transcript)
    async for item in _handle_send_stream(
        {"text": combined, "files": other_files},
        current_msgs,
        img_b64,
        cwd_val,
        backend_val,
        current_artifacts,
        current_sid,
        current_res,
        workspace_id,
        model_val,
    ):
        yield item


async def _handle_send_stream(
    prompt_text: Any,
    current_msgs: list[dict],
    img_b64: str | None,
    cwd_val: str | None,
    backend_val: str,
    current_artifacts: list[dict],
    current_sid: str | None,
    current_res: str | None,
    workspace_id: str,
    model_val: str | None = None,
):
    if is_run_active(current_sid):
        gr.Warning("This conversation is still running. Answer its question or press Stop.")
        yield _submission_update()
        return

    prompt_str, attached_files = parse_prompt_payload(prompt_text)
    audio_files, other_files = split_attachments(attached_files)
    if audio_files:
        transcript, error = await _transcribe_audio_entries(audio_files)
        if error:
            yield _state_snapshot_update(
                status="error",
                detail=f"Transcription error: {error}",
                current_msgs=current_msgs,
                current_artifacts=current_artifacts,
                current_sid=current_sid,
                current_res=current_res,
                workspace_id=workspace_id,
                prompt=gr.update(value=normalize_draft({"text": prompt_str, "files": other_files})),
            )
            return
        if transcript:
            prompt_str = combine_transcript(prompt_str, transcript)
        attached_files = other_files

    try:
        effective_cwd = resolve_effective_cwd(cwd_val)
    except PermissionError as error:
        yield _state_snapshot_update(
            status="error",
            detail=str(error),
            current_msgs=current_msgs,
            current_artifacts=current_artifacts,
            current_sid=current_sid,
            current_res=current_res,
            workspace_id=workspace_id,
            prompt=gr.update(),
        )
        return

    prepared = prepare_attachments(attached_files, img_b64, effective_cwd)
    if prepared.unreadable_count:
        yield _state_snapshot_update(
            status="error",
            detail=unreadable_attachment_detail(len(attached_files)),
            current_msgs=current_msgs,
            current_artifacts=current_artifacts,
            current_sid=current_sid,
            current_res=current_res,
            workspace_id=workspace_id,
            prompt=gr.update(),
        )
        return
    if not prompt_str.strip() and not prepared.staged_files and not prepared.images:
        yield _state_snapshot_update(
            status="idle",
            detail="Standing by.",
            current_msgs=current_msgs,
            current_artifacts=current_artifacts,
            current_sid=current_sid,
            current_res=current_res,
            workspace_id=workspace_id,
            prompt=gr.update(),
        )
        return

    user_content = build_user_content(prompt_str, prepared.images, prepared.staged_files)
    new_msgs = current_msgs + [{"role": "user", "content": user_content}]
    turn_start = len(new_msgs)
    agent_prompt = build_agent_prompt(prompt_str, prepared.staged_files, current_sid, current_msgs)
    choices, val = _build_history_choices(current_sid, workspace_id)
    try:
        new_sid, _ = ensure_session(current_sid)
    except (OSError, ValueError) as error:
        yield _submission_update(
            status="error",
            detail=f"Could not prepare the conversation: {error}",
            prompt=gr.update(interactive=True, submit_btn=True, stop_btn=False),
        )
        return

    gen = stream_filesystem_agent(
        agent_prompt,
        **build_stream_kwargs(
            cwd_val=cwd_val,
            session_id=new_sid,
            backend_val=backend_val,
            images=prepared.images,
            workspace_id=workspace_id,
            model_val=model_val,
        ),
    )
    state = StreamRunState(
        messages=new_msgs,
        artifacts=list(current_artifacts),
        session_id=new_sid,
        backend=current_res,
    )
    async for update in _stream_agent_events(gen, state, workspace_id, choices, val):
        yield update

    mark_last_assistant(state.messages, state.final_status, start=turn_start)
    choices, val = _build_history_choices(state.session_id, workspace_id)
    yield _submission_update(
        messages=state.messages,
        artifacts=state.artifacts,
        status=state.final_status,
        detail=state.final_message,
        session_id=state.session_id,
        backend=state.backend,
        clear_image=True,
        prompt=gr.update(interactive=True, submit_btn=True, stop_btn=False),
        history=gr.update(choices=choices, value=val),
    )
