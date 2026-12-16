"""Prepare prompt text, staged files, and image payloads before an ACP run."""

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from app.attachments import file_to_image, is_image_attachment, stage_workspace_file
from models import FsAgentBackend
from scripts.sandbox import resolve_sandbox_cwd


@dataclass
class PreparedAttachments:
    images: list[dict[str, str]]
    staged_files: list[dict[str, Any]]
    unreadable_count: int


def combine_transcript(prompt_str: str, transcript: str) -> str:
    return f"{prompt_str.strip()} {transcript}".strip() if prompt_str.strip() else transcript


def resolve_effective_cwd(cwd_val: str | None) -> Path:
    return resolve_sandbox_cwd(cwd_val)


def prepare_attachments(
    attached_files: list[Any],
    img_b64: str | None,
    effective_cwd: Path,
) -> PreparedAttachments:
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
    return PreparedAttachments(
        images=images,
        staged_files=staged_files,
        unreadable_count=unreadable_count,
    )


def unreadable_attachment_detail(attached_count: int) -> str:
    if attached_count > 1:
        return "One or more attachments could not be read. Remove them and try again."
    return "The attachment could not be read. Remove it and try again."


def build_user_content(
    prompt_str: str,
    images: list[dict[str, str]],
    staged_files: list[dict[str, Any]],
) -> str:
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
    return "\n\n".join(user_parts)


def build_agent_prompt(
    prompt_str: str,
    staged_files: list[dict[str, Any]],
    current_sid: str | None,
    current_msgs: list[dict],
) -> str:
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
    return agent_prompt


def build_stream_kwargs(
    *,
    cwd_val: str | None,
    session_id: str,
    backend_val: str,
    images: list[dict[str, str]],
    workspace_id: str,
    model_val: str | None,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "cwd": cwd_val or None,
        "session_id": session_id,
        "backend": cast(FsAgentBackend, backend_val),
        "images": images or None,
        "workspace_id": workspace_id,
    }
    selected_model = (model_val or "").strip()
    if selected_model:
        kwargs["model"] = selected_model
    return kwargs
