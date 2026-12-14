"""Render Cersei's authoritative backend JSONL messages for Gradio."""

import json
from typing import Any

from app.transcript_events import fence_block, tool_event_message


def _tool_result_output(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            elif isinstance(item, dict) and item.get("type") == "image":
                parts.append("[image attachment]")
            else:
                parts.append(json.dumps(item, ensure_ascii=False))
        return "\n".join(parts)
    return json.dumps(content, ensure_ascii=False) if content is not None else ""


def _flush_user_blocks(
    rendered: list[dict],
    previews: list[str],
    texts: list[str],
    pending_image_only_user: bool,
) -> bool:
    text = "\n".join(part for part in texts if part)
    if not previews and not text:
        return pending_image_only_user
    if (
        pending_image_only_user
        and not previews
        and text
        and rendered
        and rendered[-1].get("role") == "user"
    ):
        rendered[-1]["content"] = str(rendered[-1].get("content", "")) + text
        return False
    rendered.append({"role": "user", "content": "".join(previews) + text})
    return bool(previews) and not text


def _render_user_content_blocks(
    rendered: list[dict],
    content: list[Any],
    tool_names: dict[str, str],
    pending_image_only_user: bool,
) -> bool:
    previews: list[str] = []
    texts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text = str(block.get("text", ""))
            if text:
                texts.append(text)
        elif btype == "image":
            source = block.get("source", {})
            if source.get("type") == "base64":
                previews.append(
                    f"![image](data:{source.get('media_type')};base64,{source.get('data')})\n\n"
                )
        elif btype == "tool_result":
            _flush_user_blocks(rendered, previews, texts, pending_image_only_user)
            previews.clear()
            texts.clear()
            pending_image_only_user = False
            tool_use_id = str(block.get("tool_use_id") or "")
            name = tool_names.get(tool_use_id, "tool")
            output = _tool_result_output(block.get("content", ""))
            is_error = bool(block.get("is_error", False))
            rendered.append(
                tool_event_message({"name": name, "output": output, "is_error": is_error}, "result")
            )
    return _flush_user_blocks(rendered, previews, texts, pending_image_only_user)


def _flush_assistant_text(rendered: list[dict], parts: list[str]) -> None:
    if parts:
        rendered.append({"role": "assistant", "content": "".join(parts), "status": "done"})
        parts.clear()


def _render_assistant_content_blocks(
    rendered: list[dict],
    content: list[Any],
    tool_names: dict[str, str],
) -> None:
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text = str(block.get("text", ""))
            if text:
                parts.append(text)
        elif btype == "tool_use":
            _flush_assistant_text(rendered, parts)
            tool_id = str(block.get("id") or "")
            name = str(block.get("name") or "tool")
            if tool_id:
                tool_names[tool_id] = name
            tool_msg = tool_event_message(
                {"name": name, "arguments": block.get("input", {})}, "request"
            )
            tool_msg["status"] = "done"
            rendered.append(tool_msg)
    _flush_assistant_text(rendered, parts)


def _render_legacy_tool_message(message: dict) -> dict:
    return {
        "role": "assistant",
        "content": fence_block(json.dumps(message, ensure_ascii=False), "json"),
        "kind": "tool",
        "status": "done",
    }


def render_backend_messages(backend_messages: list[dict]) -> list[dict]:
    """Render Cersei's authoritative JSONL transcript in original turn/tool order."""
    rendered: list[dict] = []
    tool_names: dict[str, str] = {}
    pending_image_only_user = False

    for message in backend_messages:
        role = message.get("role", "assistant")
        if role == "system":
            continue
        content = message.get("content", "")
        if role == "tool" or message.get("tool_calls"):
            pending_image_only_user = False
            rendered.append(_render_legacy_tool_message(message))
        elif isinstance(content, str):
            if role == "user":
                pending_image_only_user = _flush_user_blocks(
                    rendered, [], [content], pending_image_only_user
                )
            elif content:
                pending_image_only_user = False
                rendered.append({"role": "assistant", "content": content, "status": "done"})
        elif isinstance(content, list):
            if role == "user":
                pending_image_only_user = _render_user_content_blocks(
                    rendered, content, tool_names, pending_image_only_user
                )
            else:
                pending_image_only_user = False
                _render_assistant_content_blocks(rendered, content, tool_names)

    return rendered
