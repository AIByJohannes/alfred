"""Coordinate Gradio prompt submission, transcription, and ACP streaming."""

import asyncio
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import gradio as gr

from app.attachments import (
    file_to_image,
    is_image_attachment,
    parse_prompt_payload,
    split_attachments,
    stage_workspace_file,
)
from app.attachments import transcribe_audio_entries as _transcribe_audio_entries
from app.conversations import _add_session_to_workspace, _build_history_choices
from app.transcript import apply_transcript_event, mark_last_assistant
from models import FsAgentBackend
from scripts.common import ensure_session, get_default_cwd, is_run_active
from scripts.fs_agent import stream_filesystem_agent

_UNCHANGED = object()


def _submission_update(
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


_SEND_OUTPUT_COUNT = len(_submission_update())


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
        yield _submission_update(prompt=gr.update(value={"text": prompt_str, "files": other_files}))
        return

    choices, val = _build_history_choices(current_sid, workspace_id)
    voice_update = {
        "messages": current_msgs,
        "artifacts": current_artifacts,
        "session_id": current_sid,
        "backend": current_res,
        "clear_image": True,
        "prompt": gr.update(value={"text": prompt_str, "files": other_files}),
        "history": gr.update(choices=choices, value=val),
    }
    yield _submission_update(status="running", detail="Transcribing voice…", **voice_update)

    transcript, error = await _transcribe_audio_entries(audio_files)
    if error or not transcript:
        yield _submission_update(
            status="error" if error else "idle",
            detail=f"Transcription error: {error}" if error else "Audio transcription empty.",
            **voice_update,
        )
        return

    combined = f"{prompt_str.strip()} {transcript}".strip() if prompt_str.strip() else transcript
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
    ):
        yield item


_STREAM_FLUSH_INTERVAL = 0.045
_RUN_HEARTBEAT_INTERVAL = 5.0
_WORKING_DETAIL = "Alfred is processing your query..."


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
            choices, val = _build_history_choices(current_sid, workspace_id)
            yield _submission_update(
                messages=current_msgs,
                artifacts=current_artifacts,
                status="error",
                detail=f"Transcription error: {error}",
                session_id=current_sid,
                backend=current_res,
                clear_image=True,
                prompt=gr.update(value={"text": prompt_str, "files": other_files}),
                history=gr.update(choices=choices, value=val),
            )
            return
        if transcript:
            prompt_str = (
                f"{prompt_str.strip()} {transcript}".strip() if prompt_str.strip() else transcript
            )
        attached_files = other_files
    effective_cwd = (
        Path((cwd_val or "").strip()).expanduser() if (cwd_val or "").strip() else get_default_cwd()
    )
    images: list[dict[str, str]] = []
    staged_files: list[dict[str, Any]] = []
    unreadable_count = 0
    batch_id = f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{uuid4().hex[:8]}"
    for entry in attached_files:
        if is_image_attachment(entry):
            image = file_to_image(entry)
            if image is None:
                unreadable_count += 1
            else:
                images.append(image)
        else:
            staged = stage_workspace_file(entry, effective_cwd, batch_id)
            if staged is None:
                unreadable_count += 1
            else:
                staged_files.append(staged)
    if not images and img_b64:
        images = [{"media_type": "image/png", "data": img_b64}]
    if unreadable_count:
        choices, val = _build_history_choices(current_sid, workspace_id)
        detail = (
            "One or more attachments could not be read. Remove them and try again."
            if len(attached_files) > 1
            else "The attachment could not be read. Remove it and try again."
        )
        yield _submission_update(
            messages=current_msgs,
            artifacts=current_artifacts,
            status="error",
            detail=detail,
            session_id=current_sid,
            backend=current_res,
            clear_image=True,
            prompt=gr.update(),
            history=gr.update(choices=choices, value=val),
        )
        return
    if not prompt_str.strip() and not staged_files and not images:
        choices, val = _build_history_choices(current_sid, workspace_id)
        yield _submission_update(
            messages=current_msgs,
            artifacts=current_artifacts,
            status="idle",
            detail="Standing by.",
            session_id=current_sid,
            backend=current_res,
            clear_image=True,
            prompt=gr.update(),
            history=gr.update(choices=choices, value=val),
        )
        return

    user_parts: list[str] = []
    if images:
        user_parts.append(
            "\n\n".join(
                f"![image](data:{image['media_type']};base64,{image['data']})" for image in images
            )
        )
    if staged_files:
        user_parts.append(
            "\n".join(f"📎 `{item['name']}` ({item['size']} bytes)" for item in staged_files)
        )
    if prompt_str.strip():
        user_parts.append(prompt_str)
    user_content = "\n\n".join(user_parts)

    new_msgs = current_msgs + [{"role": "user", "content": user_content}]
    turn_start = len(new_msgs)

    agent_prompt = prompt_str.strip() or (
        "Inspect and respond to the attached file(s)."
        if staged_files
        else "Inspect and respond to the attached image(s)."
    )
    if staged_files:
        file_lines = "\n".join(
            f"- `{item['name']}` (`{item['mime_type']}`, {item['size']} bytes): `{item['path']}`"
            for item in staged_files
        )
        agent_prompt = (
            f"{agent_prompt}\n\n"
            "Attached files staged in the workspace (read them with your filesystem tools):\n"
            f"{file_lines}"
        )
    if current_sid is None and current_msgs:
        transcript = "\n".join(
            f"{message.get('role', 'user').title()}: {message.get('content', '')}"
            for message in current_msgs
        )
        agent_prompt = (
            "Continue this forked conversation. Treat the transcript as context, then answer "
            "the final user message.\n\n<conversation>\n"
            f"{transcript}\n</conversation>\n\nFinal user message: {agent_prompt}"
        )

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
        cwd=cwd_val or None,
        session_id=new_sid,
        backend=cast(FsAgentBackend, backend_val),
        images=images or None,
        workspace_id=workspace_id,
    )

    new_arts = list(current_artifacts)
    res_b = current_res
    last_delta_flush: float | None = None
    started_at = time.monotonic()
    detail = _WORKING_DETAIL
    final_status = "error"
    msg = "Agent stream ended without a terminal result."
    # Start reading before publishing the session ID so Stop can reach the ACP run
    # even while its subprocess is starting and before it sends its first event.
    next_event = asyncio.ensure_future(anext(gen))
    try:
        yield _submission_update(
            messages=new_msgs,
            artifacts=current_artifacts,
            status="running",
            detail=detail,
            session_id=new_sid,
            backend=current_res,
            clear_image=True,
            prompt=gr.update(
                value={"text": "", "files": []}, interactive=False, submit_btn=False, stop_btn=True
            ),
            history=gr.update(choices=choices, value=val),
        )
        while True:
            ready, _ = await asyncio.wait({next_event}, timeout=_RUN_HEARTBEAT_INTERVAL)
            if not ready:
                elapsed = int(time.monotonic() - started_at)
                yield _submission_update(detail=f"{detail} ({elapsed}s elapsed)")
                continue
            try:
                event = next_event.result()
            except StopAsyncIteration:
                break
            et = event.get("type", "")
            if et == "done":
                outcome = str(event.get("result", ""))
                final_status = {"completed": "done", "cancelled": "cancelled"}.get(outcome, "error")
                msg = event.get("result") or event.get("message") or "Run complete."
                break
            if et == "error":
                msg = event.get("message") or "The run failed."
                break

            next_event = asyncio.ensure_future(anext(gen))
            if et == "delta":
                updated = apply_transcript_event(new_msgs, event)
                if updated is not new_msgs:
                    new_msgs = updated
                    now = time.monotonic()
                    if (
                        last_delta_flush is None
                        or (now - last_delta_flush) >= _STREAM_FLUSH_INTERVAL
                    ):
                        last_delta_flush = now
                        yield _submission_update(visible_messages=new_msgs)
                continue

            last_delta_flush = None
            if et == "meta":
                new_sid = str(event.get("session_id") or new_sid)
                res_b = str(event.get("backend") or res_b)
                if new_sid:
                    _add_session_to_workspace(workspace_id, new_sid)
                choices, val = _build_history_choices(new_sid, workspace_id)
                yield _submission_update(
                    messages=new_msgs,
                    session_id=new_sid,
                    backend=res_b,
                    history=gr.update(choices=choices, value=val),
                )
            elif et in {"question", "question_error"}:
                detail = event.get("message") or "Alfred needs your answer."
                yield _submission_update(
                    messages=new_msgs,
                    status="waiting",
                    detail=detail,
                )
            elif et in {"tool_request", "tool_result"}:
                new_msgs = apply_transcript_event(new_msgs, event)
                tool_name = event.get("name", "tool")
                if et == "tool_request":
                    detail = f"Running {tool_name}..."
                elif new_msgs[-1]["status"] == "error":
                    detail = f"{tool_name} failed; Alfred is continuing..."
                else:
                    detail = _WORKING_DETAIL
                yield _submission_update(
                    messages=new_msgs,
                    status="running",
                    detail=detail,
                )
            elif et == "artifact":
                new_arts = new_arts + [event]
                yield _submission_update(
                    messages=new_msgs,
                    artifacts=new_arts,
                )
    except Exception as e:
        msg = f"Error: {e}"
    finally:
        if not next_event.done():
            next_event.cancel()
        await asyncio.gather(next_event, return_exceptions=True)
        await gen.aclose()

    mark_last_assistant(new_msgs, final_status, start=turn_start)
    choices, val = _build_history_choices(new_sid, workspace_id)
    yield _submission_update(
        messages=new_msgs,
        artifacts=new_arts,
        status=final_status,
        detail=msg,
        session_id=new_sid,
        backend=res_b,
        clear_image=True,
        prompt=gr.update(interactive=True, submit_btn=True, stop_btn=False),
        history=gr.update(choices=choices, value=val),
    )
