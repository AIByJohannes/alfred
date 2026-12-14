"""Replay local session logs and reconcile them with backend transcripts."""

import base64
import re
from pathlib import Path
from typing import Any

from app.attachments import IMAGE_MIME_TYPES
from app.transcript_backend import render_backend_messages
from app.transcript_events import (
    apply_transcript_event,
    insert_tool_activity,
    mark_last_assistant,
    read_text,
    tool_messages_from_events,
)

_IMAGE_MARKDOWN_RE = re.compile(r"!\[image\]\(data:[^)]+\)\s*")


def _normalize_turn_text(text: str) -> str:
    cleaned = _IMAGE_MARKDOWN_RE.sub("", str(text or ""))
    return re.sub(r"\s+", " ", cleaned).strip()


def _append_user_turn_message(
    turns: list[dict[str, Any]],
    current: dict[str, Any] | None,
    msg: dict,
    content: str,
) -> dict[str, Any]:
    text = _normalize_turn_text(content)
    # ACP stores image-only user blocks right before the text user prompt.
    if (
        current is not None
        and not current["user_text"]
        and all(item.get("role") == "user" for item in current["messages"])
    ):
        current["messages"].append(msg)
        current["user_text"] = text
        return current
    new_turn: dict[str, Any] = {"messages": [msg], "user_text": text, "assistant_parts": []}
    turns.append(new_turn)
    return new_turn


def _group_messages_into_turns(messages: list[dict]) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for msg in messages:
        content = str(msg.get("content", ""))
        if msg.get("role") == "user":
            current = _append_user_turn_message(turns, current, msg, content)
            continue
        if current is None:
            current = {"messages": [msg], "user_text": "", "assistant_parts": []}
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


def _match_local_turns(
    backend_turns: list[dict[str, Any]],
    local_turns: list[dict[str, Any]],
) -> tuple[dict[int, int], list[int]]:
    matched: dict[int, int] = {}
    unmatched_local: list[int] = []
    search_end = len(backend_turns) - 1
    for li in range(len(local_turns) - 1, -1, -1):
        found = next(
            (
                bi
                for bi in range(search_end, -1, -1)
                if _turns_match(backend_turns[bi], local_turns[li])
            ),
            None,
        )
        if found is not None:
            matched[found] = li
            search_end = found - 1
        else:
            unmatched_local.append(li)
    return matched, unmatched_local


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
    matched, unmatched_local = _match_local_turns(backend_turns, local_turns)

    merged: list[dict] = []
    for bi, turn in enumerate(backend_turns):
        source = local_turns[matched[bi]] if bi in matched else turn
        merged.extend(source["messages"])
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


def _load_image_previews(session_dir: Path, msg: dict) -> list[str]:
    refs: list[str] = []
    if isinstance(msg.get("image_refs"), list):
        refs.extend(str(ref) for ref in msg["image_refs"] if ref)
    if msg.get("image_ref") and str(msg["image_ref"]) not in refs:
        refs.insert(0, str(msg["image_ref"]))
    previews: list[str] = []
    resolved_root = session_dir.resolve()
    for ref in refs:
        img_path = (session_dir / ref).resolve()
        if not img_path.is_relative_to(resolved_root) or not img_path.exists():
            continue
        try:
            image_b64 = base64.b64encode(img_path.read_bytes()).decode("utf-8")
            media_type = IMAGE_MIME_TYPES.get(img_path.suffix.lower(), "image/png")
            previews.append(f"![image](data:{media_type};base64,{image_b64})\n\n")
        except Exception:
            pass
    return previews


def _history_message(session_dir: Path, msg: dict) -> dict | None:
    previews = _load_image_previews(session_dir, msg)
    content = "".join(previews) + str(msg.get("content", ""))
    if not content.strip():
        return None
    return {"role": msg["role"], "content": content, "status": msg.get("status")}


def _event_segments(events: list[dict]) -> list[list[dict]]:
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


def _replay_segmented_turns(
    session_dir: Path,
    users: list[dict],
    assistants: list[dict],
    segments: list[list[dict]],
) -> list[dict]:
    # Replay each run in event order so tool activity stays between the
    # assistant deltas that actually preceded and followed it.
    replayed: list[dict] = []
    for index, (user, segment) in enumerate(zip(users, segments, strict=True)):
        segment_start = len(replayed)
        user_message = _history_message(session_dir, user)
        if user_message:
            replayed.append(user_message)
        had_delta = False
        for ev in segment:
            updated = apply_transcript_event(replayed, ev)
            had_delta |= ev.get("type") == "delta" and updated is not replayed
            replayed = updated
        segment_status = _terminal_status(segment)
        if not had_delta and index < len(assistants):
            assistant_message = _history_message(session_dir, assistants[index])
            if assistant_message:
                assistant_message["status"] = segment_status
                replayed.append(assistant_message)
        mark_last_assistant(replayed, segment_status, segment_start)
    return replayed


def _replay_flat_messages(
    session_dir: Path,
    events: list[dict],
    messages_list: list[dict],
    run_status: str,
) -> list[dict]:
    replayed: list[dict] = []
    for msg in messages_list:
        message = _history_message(session_dir, msg)
        if message:
            replayed.append(message)
    if not any(message.get("role") == "assistant" for message in replayed):
        assistant_content = "".join(read_text(ev) for ev in events if ev.get("type") == "delta")
        if assistant_content.strip():
            replayed.append(
                {"role": "assistant", "content": assistant_content, "status": run_status}
            )
    replayed.extend(tool_messages_from_events(events))
    return replayed


def _replay_legacy_session(
    session_dir: Path,
    meta: dict,
    events: list[dict],
    run_status: str,
) -> list[dict]:
    user_prompt = meta.get("prompt", "Loaded session")
    assistant_content = "".join(read_text(ev) for ev in events if ev.get("type") == "delta")
    upload_path = session_dir / "upload.png"
    if upload_path.exists():
        try:
            image_b64 = base64.b64encode(upload_path.read_bytes()).decode("utf-8")
            user_prompt = f"![image](data:image/png;base64,{image_b64})\n\n{user_prompt}"
        except Exception:
            pass
    replayed: list[dict] = [{"role": "user", "content": user_prompt}]
    if assistant_content.strip():
        replayed.append({"role": "assistant", "content": assistant_content, "status": run_status})
    return insert_tool_activity(replayed, tool_messages_from_events(events))


def replay_local_messages(
    session_dir: Path, meta: dict, events: list[dict], messages_list: list[dict]
) -> list[dict]:
    """Render a saved ACP turn or fall back to older workbench records."""
    run_status = _terminal_status(events)
    if not messages_list:
        return _replay_legacy_session(session_dir, meta, events, run_status)
    users = [msg for msg in messages_list if msg.get("role") == "user"]
    assistants = [msg for msg in messages_list if msg.get("role") == "assistant"]
    segments = _event_segments(events)
    if users and len(users) == len(segments):
        return _replay_segmented_turns(session_dir, users, assistants, segments)
    return _replay_flat_messages(session_dir, events, messages_list, run_status)
