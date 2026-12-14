"""Render and reconcile Alfred's live and saved conversation transcripts."""

import base64
import json
import re
from pathlib import Path
from typing import Any

from app.attachments import IMAGE_MIME_TYPES


def read_text(data: Any) -> str:
    if isinstance(data, str):
        return data
    if isinstance(data, dict):
        return str(
            data.get("text")
            or data.get("delta")
            or data.get("message")
            or data.get("content")
            or data.get("result")
            or ""
        )
    return str(data) if data else ""


def _fence(value: str, language: str = "text") -> str:
    safe = value.replace("```", "'''")
    return f"```{language}\n{safe}\n```"


def _truncate(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit] + "\n… (truncated)"


def tool_event_message(event: dict, phase: str) -> dict:
    name = str(event.get("name") or "tool")
    if phase == "request":
        arguments = event.get("arguments", "")
        if not isinstance(arguments, str):
            try:
                arguments = json.dumps(arguments, indent=2, ensure_ascii=False)
            except (TypeError, ValueError):
                arguments = str(arguments)
        content = f"🔧 **{name}**\n\n{_fence(_truncate(arguments, 2000), 'json')}"
        return {
            "role": "assistant",
            "kind": "tool",
            "content": content,
            "status": "running",
        }

    is_error = str(event.get("is_error", "false")).lower() == "true"
    output = str(event.get("output", ""))
    marker = "❌" if is_error else "✅"
    content = f"{marker} **{name}**\n\n{_fence(_truncate(output, 4000))}"
    return {
        "role": "assistant",
        "kind": "tool",
        "content": content,
        "status": "error" if is_error else "done",
    }


_TOOL_PHASES = {"tool_request": "request", "tool_result": "result"}


def _tool_messages_from_events(events: list[dict]) -> list[dict]:
    return [
        tool_event_message(event, phase)
        for event in events
        if (phase := _TOOL_PHASES.get(event.get("type"))) is not None
    ]


def _insert_tool_activity(messages: list[dict], tool_messages: list[dict]) -> list[dict]:
    if not tool_messages:
        return messages
    for index in range(len(messages) - 1, -1, -1):
        if messages[index].get("role") == "assistant":
            return messages[:index] + tool_messages + messages[index:]
    return messages + tool_messages


def mark_last_assistant(messages: list[dict], status: str, start: int = 0) -> None:
    for message in reversed(messages[start:]):
        if message.get("role") == "assistant" and message.get("kind") != "tool":
            message["status"] = status
            return


def append_assistant_delta(messages: list[dict], text: str) -> list[dict]:
    if messages and messages[-1].get("role") == "assistant" and messages[-1].get("kind") != "tool":
        updated = {**messages[-1], "content": str(messages[-1].get("content", "")) + text}
        return [*messages[:-1], updated]
    return messages + [{"role": "assistant", "content": text, "status": "running"}]


def apply_transcript_event(messages: list[dict], event: dict) -> list[dict]:
    """Apply a visible ACP event without mutating an already published transcript."""
    event_type = event.get("type")
    if event_type == "delta":
        text = read_text(event)
        return append_assistant_delta(messages, text) if text else messages
    if phase := _TOOL_PHASES.get(event_type):
        return [*messages, tool_event_message(event, phase)]
    return messages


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


def render_backend_messages(backend_messages: list[dict]) -> list[dict]:
    """Render Cersei's authoritative JSONL transcript in original turn/tool order."""
    rendered: list[dict] = []
    tool_names: dict[str, str] = {}
    pending_image_only_user = False

    def flush_user(previews: list[str], texts: list[str]) -> None:
        nonlocal pending_image_only_user
        text = "\n".join(t for t in texts if t)
        if not previews and not text:
            return
        if (
            pending_image_only_user
            and not previews
            and text
            and rendered
            and rendered[-1].get("role") == "user"
        ):
            rendered[-1]["content"] = str(rendered[-1].get("content", "")) + text
            pending_image_only_user = False
            return
        body = "".join(previews) + text
        rendered.append({"role": "user", "content": body})
        pending_image_only_user = bool(previews) and not text

    for message in backend_messages:
        role = message.get("role", "assistant")
        if role == "system":
            continue
        content = message.get("content", "")

        if role == "tool" or message.get("tool_calls"):
            pending_image_only_user = False
            rendered.append(
                {
                    "role": "assistant",
                    "content": _fence(json.dumps(message, ensure_ascii=False), "json"),
                    "kind": "tool",
                    "status": "done",
                }
            )
            continue

        if isinstance(content, str):
            if role == "user":
                flush_user([], [content])
            elif content:
                pending_image_only_user = False
                rendered.append({"role": "assistant", "content": content, "status": "done"})
            continue

        if not isinstance(content, list):
            continue

        if role == "user":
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
                    flush_user(previews, texts)
                    previews.clear()
                    texts.clear()
                    pending_image_only_user = False
                    tool_use_id = str(block.get("tool_use_id") or "")
                    name = tool_names.get(tool_use_id, "tool")
                    output = _tool_result_output(block.get("content", ""))
                    is_error = bool(block.get("is_error", False))
                    rendered.append(
                        tool_event_message(
                            {"name": name, "output": output, "is_error": is_error},
                            "result",
                        )
                    )
            flush_user(previews, texts)
        else:
            pending_image_only_user = False
            asst_parts: list[str] = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    text = str(block.get("text", ""))
                    if text:
                        asst_parts.append(text)
                elif btype == "tool_use":
                    if asst_parts:
                        rendered.append(
                            {
                                "role": "assistant",
                                "content": "".join(asst_parts),
                                "status": "done",
                            }
                        )
                        asst_parts.clear()
                    tool_id = str(block.get("id") or "")
                    name = str(block.get("name") or "tool")
                    if tool_id:
                        tool_names[tool_id] = name
                    tool_msg = tool_event_message(
                        {"name": name, "arguments": block.get("input", {})},
                        "request",
                    )
                    tool_msg["status"] = "done"
                    rendered.append(tool_msg)
            if asst_parts:
                rendered.append(
                    {
                        "role": "assistant",
                        "content": "".join(asst_parts),
                        "status": "done",
                    }
                )

    return rendered


_IMAGE_MARKDOWN_RE = re.compile(r"!\[image\]\(data:[^)]+\)\s*")


def _normalize_turn_text(text: str) -> str:
    cleaned = _IMAGE_MARKDOWN_RE.sub("", str(text or ""))
    return re.sub(r"\s+", " ", cleaned).strip()


def _group_messages_into_turns(messages: list[dict]) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for msg in messages:
        role = msg.get("role")
        content = str(msg.get("content", ""))
        if role == "user":
            text = _normalize_turn_text(content)
            # ACP stores image-only user blocks right before the text user prompt.
            if (
                current is not None
                and not current["user_text"]
                and all(m.get("role") == "user" for m in current["messages"])
            ):
                current["messages"].append(msg)
                current["user_text"] = text
            else:
                current = {
                    "messages": [msg],
                    "user_text": text,
                    "assistant_parts": [],
                }
                turns.append(current)
        else:
            if current is None:
                current = {
                    "messages": [msg],
                    "user_text": "",
                    "assistant_parts": [],
                }
                turns.append(current)
            else:
                current["messages"].append(msg)
            if msg.get("kind") != "tool":
                part = _normalize_turn_text(content)
                if part:
                    current["assistant_parts"].append(part)
    for turn in turns:
        turn["assistant_text"] = " ".join(turn["assistant_parts"]).strip()
    return turns


def _turns_match(backend_turn: dict[str, Any], local_turn: dict[str, Any]) -> bool:
    b_user = str(backend_turn["user_text"])
    l_user = str(local_turn["user_text"])
    if not b_user or b_user != l_user:
        return False
    b_asst = str(backend_turn["assistant_text"])
    l_asst = str(local_turn["assistant_text"])
    if b_asst and l_asst:
        return b_asst == l_asst
    return True


def merge_backend_and_local_messages(
    backend_messages: list[dict] | None,
    local_messages: list[dict],
) -> list[dict]:
    if not backend_messages:
        return local_messages
    rendered_backend = render_backend_messages(backend_messages)
    if not rendered_backend:
        return local_messages
    if not local_messages:
        return rendered_backend

    backend_turns = _group_messages_into_turns(rendered_backend)
    local_turns = _group_messages_into_turns(local_messages)

    matched: dict[int, int] = {}
    unmatched_local: list[int] = []
    search_end = len(backend_turns) - 1
    for li in range(len(local_turns) - 1, -1, -1):
        found = None
        for bi in range(search_end, -1, -1):
            if _turns_match(backend_turns[bi], local_turns[li]):
                found = bi
                break
        if found is not None:
            matched[found] = li
            search_end = found - 1
        else:
            unmatched_local.append(li)

    merged: list[dict] = []
    for bi, turn in enumerate(backend_turns):
        if bi in matched:
            merged.extend(local_turns[matched[bi]]["messages"])
        else:
            merged.extend(turn["messages"])
    for li in reversed(unmatched_local):
        merged.extend(local_turns[li]["messages"])
    return merged


def _terminal_status(events: list[dict]) -> str:
    if any(ev.get("type") == "error" for ev in events):
        return "error"
    for ev in reversed(events):
        if ev.get("type") == "done":
            outcome = str(ev.get("result", ""))
            return {"completed": "done", "cancelled": "cancelled"}.get(outcome, "error")
    return "done"


def replay_local_messages(
    session_dir: Path, meta: dict, events: list[dict], messages_list: list[dict]
) -> list[dict]:
    """Render a saved ACP turn or fall back to older workbench records."""
    new_msgs: list[dict] = []
    run_status = _terminal_status(events)

    def history_message(msg: dict) -> dict | None:
        refs: list[str] = []
        if isinstance(msg.get("image_refs"), list):
            refs.extend(str(ref) for ref in msg["image_refs"] if ref)
        if msg.get("image_ref") and str(msg["image_ref"]) not in refs:
            refs.insert(0, str(msg["image_ref"]))
        previews: list[str] = []
        resolved_root = session_dir.resolve()
        for ref in refs:
            img_path = (session_dir / ref).resolve()
            try:
                img_path.relative_to(resolved_root)
            except ValueError:
                continue
            if img_path.exists():
                try:
                    image_b64 = base64.b64encode(img_path.read_bytes()).decode("utf-8")
                    media_type = IMAGE_MIME_TYPES.get(img_path.suffix.lower(), "image/png")
                    previews.append(f"![image](data:{media_type};base64,{image_b64})\n\n")
                except Exception:
                    pass
        content = str(msg.get("content", ""))
        if previews:
            content = "".join(previews) + content
        if not content.strip():
            return None
        return {
            "role": msg["role"],
            "content": content,
            "status": msg.get("status"),
        }

    def event_segments() -> list[list[dict]]:
        segments: list[list[dict]] = []
        current: list[dict] = []
        for ev in events:
            event_type = ev.get("type")
            if event_type == "meta" and current:
                segments.append(current)
                current = []
            current.append(ev)
            if event_type == "done":
                segments.append(current)
                current = []
        if current:
            segments.append(current)
        return segments

    if messages_list:
        users = [msg for msg in messages_list if msg.get("role") == "user"]
        assistants = [msg for msg in messages_list if msg.get("role") == "assistant"]
        segments = event_segments()

        if users and len(users) == len(segments):
            # Replay each run in event order so tool activity stays between the
            # assistant deltas that actually preceded and followed it.
            for index, (user, segment) in enumerate(zip(users, segments, strict=True)):
                segment_start = len(new_msgs)
                user_message = history_message(user)
                if user_message:
                    new_msgs.append(user_message)

                had_delta = False
                for ev in segment:
                    updated = apply_transcript_event(new_msgs, ev)
                    had_delta |= ev.get("type") == "delta" and updated is not new_msgs
                    new_msgs = updated

                segment_status = _terminal_status(segment)
                if not had_delta and index < len(assistants):
                    assistant_message = history_message(assistants[index])
                    if assistant_message:
                        assistant_message["status"] = segment_status
                        new_msgs.append(assistant_message)
                mark_last_assistant(new_msgs, segment_status, segment_start)
        else:
            for msg in messages_list:
                message = history_message(msg)
                if message:
                    new_msgs.append(message)
            if not any(message.get("role") == "assistant" for message in new_msgs):
                assistant_content = "".join(
                    read_text(ev) for ev in events if ev.get("type") == "delta"
                )
                if assistant_content.strip():
                    new_msgs.append(
                        {
                            "role": "assistant",
                            "content": assistant_content,
                            "status": run_status,
                        }
                    )
            new_msgs.extend(_tool_messages_from_events(events))
    else:
        user_prompt = meta.get("prompt", "Loaded session")
        assistant_content = ""
        for ev in events:
            if ev.get("type") == "delta":
                assistant_content += read_text(ev)

        image_b64 = None
        upload_path = session_dir / "upload.png"
        if upload_path.exists():
            try:
                image_b64 = base64.b64encode(upload_path.read_bytes()).decode("utf-8")
            except Exception:
                pass

        if image_b64:
            user_prompt = f"![image](data:image/png;base64,{image_b64})\n\n{user_prompt}"
        new_msgs.append({"role": "user", "content": user_prompt})
        if assistant_content.strip():
            new_msgs.append(
                {
                    "role": "assistant",
                    "content": assistant_content,
                    "status": run_status,
                }
            )
        new_msgs = _insert_tool_activity(new_msgs, _tool_messages_from_events(events))
    return new_msgs
