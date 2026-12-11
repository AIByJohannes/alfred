import asyncio
import base64
import html
import json
import mimetypes
import os
import re
import shutil
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import gradio as gr

from models import FsAgentBackend
from scripts.common import (
    answer_question,
    cancel_run,
    ensure_session,
    get_default_cwd,
    get_runtime_root,
    get_sessions_root,
    is_run_active,
    pending_question,
    session_command,
    workspace_command,
)
from scripts.fs_agent import stream_filesystem_agent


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


def decode_voice_audio_data(payload: dict) -> tuple[bytes, str]:
    mime = payload.get("mimeType", "audio/webm")
    ext = mime.split("/")[-1].split(";")[0]
    data_b64 = payload.get("data", "")
    audio_bytes = base64.b64decode(data_b64)
    filename = f"voice.{ext}"
    return audio_bytes, filename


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


def _render_status(st: str, dt: str) -> str:
    if st in {"idle", "done"}:
        # Quiet defaults: no banner noise when idle or after a turn completes.
        return ""
    if st in {"running", "waiting", "cancelling"}:
        icon = '<span class="status-spinner" aria-hidden="true"></span>'
        cls = "status-running"
    else:
        icon = ""
        cls = "status-error"
    label = html.escape("Stopping Alfred…" if st == "cancelling" else str(dt or ""))
    return (
        f'<div class="status-banner {cls}">{icon}'
        f'<span id="status-indicator">{label}</span></div>'
    )


def _render_artifacts(arts: list[dict]) -> str:
    if not arts:
        return ""
    h = (
        '<h4 style="font-weight:600;margin-bottom:0.75rem;'
        'font-size:0.95rem;color:var(--text-muted)">Artifacts</h4>'
    )
    parts = [f"<div>{h}"]
    for art in arts:
        label = html.escape(str(art.get("label", "artifact")))
        path = art.get("path") or art.get("url") or "pending"
        name = html.escape(Path(path).name if path != "pending" else "pending")
        parts.append(
            '<div class="artifact-card">'
            f'<span style="font-weight:500">📦 {label}</span>'
            f'<span style="font-size:0.75rem;color:var(--text-muted);word-break:break-all;'
            f'margin-top:2px">{name}</span></div>'
        )
    parts.append("</div>")
    return "".join(parts)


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
    text, raw_files = _parse_prompt_payload(payload)
    files: list[str] = []
    for entry in raw_files:
        path = _attachment_path(entry)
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
    if not session_dir.exists() or not (session_dir / "messages.ndjson").exists():
        if backend_messages is not None:
            loaded = _render_backend_messages(backend_messages)
            choices, _ = _build_history_choices(sid, workspace_id)
            updated_drafts = _store_draft(drafts, current_sid, current_prompt)
            restored_draft = _pop_draft(updated_drafts, sid)
            active = is_run_active(sid)
            return (
                loaded,
                [],
                sid,
                "running" if active else "idle",
                "Alfred is still working…" if active else "Session loaded.",
                None,
                None,
                None,
                gr.update(choices=choices, value=sid),
                loaded,
                gr.update(value=restored_draft),
                updated_drafts,
            )
        return _failed_navigation_result(
            "Conversation could not be loaded; previous selection is preserved.",
            current_sid,
            workspace_id,
        )

    req_file = session_dir / "request.json"
    events_file = session_dir / "events.ndjson"
    messages_file = session_dir / "messages.ndjson"

    meta = {}
    if req_file.exists():
        try:
            meta = json.loads(req_file.read_text())
        except Exception:
            pass

    events = []
    if events_file.exists():
        try:
            for line in events_file.read_text().splitlines():
                if line.strip():
                    events.append(json.loads(line))
        except Exception:
            pass

    messages_list = None
    if messages_file.exists():
        try:
            messages_list = []
            for line in messages_file.read_text().splitlines():
                if line.strip():
                    messages_list.append(json.loads(line))
        except Exception:
            pass

    new_msgs: list[dict] = []
    new_artifacts: list[dict] = [ev for ev in events if ev.get("type") == "artifact"]
    run_failed = any(ev.get("type") == "error" for ev in events)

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
                    media_type = _IMAGE_MIME_TYPES.get(img_path.suffix.lower(), "image/png")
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
                    event_type = ev.get("type")
                    if event_type == "delta":
                        text = read_text(ev)
                        if text:
                            new_msgs = _append_assistant_delta(new_msgs, text)
                            had_delta = True
                    elif event_type in {"tool_request", "tool_result"}:
                        phase = "request" if event_type == "tool_request" else "result"
                        new_msgs = new_msgs + [_tool_event_message(ev, phase)]

                segment_failed = any(ev.get("type") == "error" for ev in segment)
                if not had_delta and index < len(assistants):
                    assistant_message = history_message(assistants[index])
                    if assistant_message:
                        assistant_message["status"] = "error" if segment_failed else "done"
                        new_msgs.append(assistant_message)
                _mark_last_assistant(new_msgs, "error" if segment_failed else "done", segment_start)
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
                            "status": "error" if run_failed else "done",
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
                    "status": "error" if run_failed else "done",
                }
            )
        new_msgs = _insert_tool_activity(new_msgs, _tool_messages_from_events(events))

    new_msgs = _merge_backend_and_local_messages(backend_messages, new_msgs)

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


def _render_backend_messages(backend_messages: list[dict]) -> list[dict]:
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
                        _tool_event_message(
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
                    tool_msg = _tool_event_message(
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


def _backend_message(message: dict) -> dict | None:
    rendered = _render_backend_messages([message])
    return rendered[0] if rendered else None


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


def _merge_backend_and_local_messages(
    backend_messages: list[dict] | None,
    local_messages: list[dict],
) -> list[dict]:
    if not backend_messages:
        return local_messages
    rendered_backend = _render_backend_messages(backend_messages)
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


def _parse_prompt_payload(payload: Any) -> tuple[str, list]:
    """Accept a plain string (legacy Textbox) or a MultimodalTextbox dict."""
    if payload is None:
        return "", []
    if isinstance(payload, str):
        return payload, []
    if isinstance(payload, dict):
        text = payload.get("text") or ""
        files = payload.get("files") or payload.get("data") or []
        if not isinstance(files, list):
            files = [files]
        return (text if isinstance(text, str) else str(text)), files
    return str(payload), []


def _file_to_b64(entry: Any) -> tuple[str | None, str | None]:
    try:
        if isinstance(entry, dict):
            raw = entry.get("path") or entry.get("url")
            name = entry.get("orig_name") or entry.get("name") or "upload"
        else:
            raw = entry
            name = "upload"
        if raw is None:
            return None, None
        candidate = Path(str(raw))
        if not candidate.exists():
            return None, None
        return base64.b64encode(candidate.read_bytes()).decode("utf-8"), candidate.name or str(name)
    except Exception:
        return None, None


_IMAGE_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}


def _is_image_attachment(entry: Any) -> bool:
    if isinstance(entry, dict):
        mime = str(entry.get("mime_type") or "").lower()
        if mime.startswith("image/"):
            return True
    path = _attachment_path(entry)
    return path is not None and path.suffix.lower() in _IMAGE_MIME_TYPES


def _attachment_display_name(entry: Any, fallback: str = "attachment") -> str:
    raw_name: Any = None
    if isinstance(entry, dict):
        raw_name = entry.get("orig_name") or entry.get("name")
    path = _attachment_path(entry)
    candidate = str(raw_name or (path.name if path is not None else "") or fallback)
    cleaned = Path(candidate).name.strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", cleaned).strip("._")
    return cleaned or fallback


def _attachment_mime_type(entry: Any, path: Path) -> str:
    if isinstance(entry, dict):
        mime = str(entry.get("mime_type") or "").strip().lower()
        if mime:
            return mime
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _stage_workspace_file(entry: Any, workspace_cwd: Path, batch_id: str) -> dict[str, Any] | None:
    """Copy a non-image/non-audio attachment into the agent's workspace attachments dir."""
    source = _attachment_path(entry)
    if source is None or not source.is_file():
        return None
    name = _attachment_display_name(entry, fallback=source.name or "attachment.txt")
    mime_type = _attachment_mime_type(entry, source)
    attachments_root = workspace_cwd / "alfred-attachments"
    batch_dir = attachments_root / batch_id
    try:
        attachments_root.mkdir(parents=True, exist_ok=True)
        batch_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            os.chmod(batch_dir, 0o700)
        dest = batch_dir / name
        counter = 1
        stem = dest.stem
        suffix = dest.suffix
        while dest.exists():
            dest = batch_dir / f"{stem}_{counter}{suffix}"
            counter += 1
        shutil.copy2(source, dest)
        if os.name == "posix":
            os.chmod(dest, 0o600)
        size = dest.stat().st_size
    except OSError:
        return None
    return {
        "name": name,
        "path": str(dest),
        "mime_type": mime_type,
        "size": size,
    }


def _file_to_image(entry: Any) -> dict[str, str] | None:
    """Read an uploaded image into the ACP attachment shape."""
    data, name = _file_to_b64(entry)
    if not data:
        return None
    suffix = Path(str(name or "")).suffix.lower()
    media_type = _IMAGE_MIME_TYPES.get(suffix)
    if media_type is None:
        return None
    return {"media_type": media_type, "data": data}


def _fence(value: str, language: str = "text") -> str:
    safe = value.replace("```", "'''")
    return f"```{language}\n{safe}\n```"


def _truncate(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit] + "\n… (truncated)"


def _tool_event_message(event: dict, phase: str) -> dict:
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


def _tool_messages_from_events(events: list[dict]) -> list[dict]:
    messages: list[dict] = []
    for event in events:
        event_type = event.get("type")
        if event_type == "tool_request":
            messages.append(_tool_event_message(event, "request"))
        elif event_type == "tool_result":
            messages.append(_tool_event_message(event, "result"))
    return messages


def _insert_tool_activity(messages: list[dict], tool_messages: list[dict]) -> list[dict]:
    if not tool_messages:
        return messages
    for index in range(len(messages) - 1, -1, -1):
        if messages[index].get("role") == "assistant":
            return messages[:index] + tool_messages + messages[index:]
    return messages + tool_messages


def _mark_last_assistant(messages: list[dict], status: str, start: int = 0) -> None:
    for message in reversed(messages[start:]):
        if message.get("role") == "assistant" and message.get("kind") != "tool":
            message["status"] = status
            return


def _append_assistant_delta(messages: list[dict], text: str) -> list[dict]:
    if messages and messages[-1].get("role") == "assistant" and messages[-1].get("kind") != "tool":
        updated = {**messages[-1], "content": str(messages[-1].get("content", "")) + text}
        return [*messages[:-1], updated]
    return messages + [{"role": "assistant", "content": text, "status": "running"}]


_AUDIO_EXTENSIONS = {
    ".wav",
    ".webm",
    ".mp3",
    ".m4a",
    ".ogg",
    ".oga",
    ".opus",
    ".flac",
    ".aac",
    ".mp4",
}


def _attachment_path(entry: Any) -> Path | None:
    raw = entry.get("path") or entry.get("url") if isinstance(entry, dict) else entry
    if not raw:
        return None
    return Path(str(raw))


def _is_audio_attachment(entry: Any) -> bool:
    if isinstance(entry, dict):
        mime = str(entry.get("mime_type") or "").lower()
        if mime.startswith("audio/"):
            return True
    path = _attachment_path(entry)
    return path is not None and path.suffix.lower() in _AUDIO_EXTENSIONS


def _split_attachments(files: list[Any]) -> tuple[list[Any], list[Any]]:
    audio_files: list[Any] = []
    other_files: list[Any] = []
    for entry in files:
        if _is_audio_attachment(entry):
            audio_files.append(entry)
        else:
            other_files.append(entry)
    return audio_files, other_files


async def _transcribe_audio_entries(entries: list[Any]) -> tuple[str, str | None]:
    parts: list[str] = []
    try:
        from transcription.service import get_transcription_service

        service = get_transcription_service()
        loop = asyncio.get_running_loop()
        for entry in entries:
            path = _attachment_path(entry)
            if path is None or not path.exists():
                return "", "Recorded audio file could not be read."
            audio_bytes = path.read_bytes()
            filename = path.name or "speech.webm"
            result = await loop.run_in_executor(
                None,
                lambda b=audio_bytes, f=filename: service.transcribe_file(audio_data=b, filename=f),
            )
            text = (result.text or "").strip()
            if text:
                parts.append(text)
    except Exception as e:
        return "", str(e)
    return " ".join(parts).strip(), None


_SEND_OUTPUT_COUNT = 11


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
    prompt_str, attached_files = _parse_prompt_payload(prompt_text)
    audio_files, other_files = _split_attachments(attached_files)
    if not audio_files:
        # Gradio maps a zero-yield async generator to None for every output,
        # which clears the composer state and breaks subsequent text submits.
        yield tuple(gr.skip() for _ in range(_SEND_OUTPUT_COUNT))
        return
    if is_run_active(current_sid):
        gr.Warning("This conversation is still running. Press Stop before recording voice.")
        skip = gr.skip()
        yield (skip,) * 9 + (gr.update(value={"text": prompt_str, "files": other_files}), skip)
        return

    choices, val = _build_history_choices(current_sid, workspace_id)
    yield (
        current_msgs,
        current_msgs,
        current_artifacts,
        "running",
        "Transcribing voice…",
        current_sid,
        current_res,
        None,
        None,
        gr.update(value={"text": prompt_str, "files": other_files}),
        gr.update(choices=choices, value=val),
    )

    transcript, error = await _transcribe_audio_entries(audio_files)
    if error:
        yield (
            current_msgs,
            current_msgs,
            current_artifacts,
            "error",
            f"Transcription error: {error}",
            current_sid,
            current_res,
            None,
            None,
            gr.update(value={"text": prompt_str, "files": other_files}),
            gr.update(choices=choices, value=val),
        )
        return
    if not transcript:
        yield (
            current_msgs,
            current_msgs,
            current_artifacts,
            "idle",
            "Audio transcription empty.",
            current_sid,
            current_res,
            None,
            None,
            gr.update(value={"text": prompt_str, "files": other_files}),
            gr.update(choices=choices, value=val),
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


def _delta_stream_update(msgs: list[dict]) -> tuple[Any, ...]:
    """Update only the Chatbot component during token deltas to avoid UI churn and flashing."""
    skip = gr.skip()
    return (
        skip,
        msgs,
        skip,
        skip,
        skip,
        skip,
        skip,
        skip,
        skip,
        skip,
        skip,
    )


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
        yield tuple(gr.skip() for _ in range(_SEND_OUTPUT_COUNT))
        return
    prompt_str, attached_files = _parse_prompt_payload(prompt_text)
    audio_files, other_files = _split_attachments(attached_files)
    if audio_files:
        transcript, error = await _transcribe_audio_entries(audio_files)
        if error:
            choices, val = _build_history_choices(current_sid, workspace_id)
            yield (
                current_msgs,
                current_msgs,
                current_artifacts,
                "error",
                f"Transcription error: {error}",
                current_sid,
                current_res,
                None,
                None,
                gr.update(value={"text": prompt_str, "files": other_files}),
                gr.update(choices=choices, value=val),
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
        if _is_image_attachment(entry):
            image = _file_to_image(entry)
            if image is None:
                unreadable_count += 1
            else:
                images.append(image)
        else:
            staged = _stage_workspace_file(entry, effective_cwd, batch_id)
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
        yield (
            current_msgs,
            current_msgs,
            current_artifacts,
            "error",
            detail,
            current_sid,
            current_res,
            None,
            None,
            gr.update(),
            gr.update(choices=choices, value=val),
        )
        return
    if not prompt_str.strip() and not staged_files and not images:
        choices, val = _build_history_choices(current_sid, workspace_id)
        yield (
            current_msgs,
            current_msgs,
            current_artifacts,
            "idle",
            "Standing by.",
            current_sid,
            current_res,
            None,
            None,
            gr.update(),
            gr.update(choices=choices, value=val),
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
        skip = gr.skip()
        yield (
            skip,
            skip,
            skip,
            "error",
            f"Could not prepare the conversation: {error}",
            skip,
            skip,
            skip,
            skip,
            gr.update(interactive=True, submit_btn=True, stop_btn=False),
            skip,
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
        yield (
            new_msgs,
            new_msgs,
            current_artifacts,
            "running",
            detail,
            new_sid,
            current_res,
            None,
            None,
            gr.update(
                value={"text": "", "files": []}, interactive=False, submit_btn=False, stop_btn=True
            ),
            gr.update(choices=choices, value=val),
        )
        while True:
            ready, _ = await asyncio.wait({next_event}, timeout=_RUN_HEARTBEAT_INTERVAL)
            if not ready:
                skip = gr.skip()
                elapsed = int(time.monotonic() - started_at)
                yield (skip,) * 4 + (f"{detail} ({elapsed}s elapsed)",) + (skip,) * 6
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
                text = read_text(event)
                if text:
                    new_msgs = _append_assistant_delta(new_msgs, text)
                    now = time.monotonic()
                    if (
                        last_delta_flush is None
                        or (now - last_delta_flush) >= _STREAM_FLUSH_INTERVAL
                    ):
                        last_delta_flush = now
                        yield _delta_stream_update(new_msgs)
                continue

            last_delta_flush = None
            if et == "meta":
                new_sid = str(event.get("session_id") or new_sid)
                res_b = str(event.get("backend") or res_b)
                if new_sid:
                    _add_session_to_workspace(workspace_id, new_sid)
                choices, val = _build_history_choices(new_sid, workspace_id)
                skip = gr.skip()
                yield (
                    new_msgs,
                    new_msgs,
                    skip,
                    skip,
                    skip,
                    new_sid,
                    res_b,
                    skip,
                    skip,
                    skip,
                    gr.update(choices=choices, value=val),
                )
            elif et in {"question", "question_error"}:
                skip = gr.skip()
                detail = event.get("message") or "Alfred needs your answer."
                yield (
                    new_msgs,
                    new_msgs,
                    skip,
                    "waiting",
                    detail,
                    skip,
                    skip,
                    skip,
                    skip,
                    skip,
                    skip,
                )
            elif et == "tool_request":
                new_msgs = new_msgs + [_tool_event_message(event, "request")]
                skip = gr.skip()
                detail = f"Running {event.get('name', 'tool')}..."
                yield (
                    new_msgs,
                    new_msgs,
                    skip,
                    "running",
                    detail,
                    skip,
                    skip,
                    skip,
                    skip,
                    skip,
                    skip,
                )
            elif et == "tool_result":
                new_msgs = new_msgs + [_tool_event_message(event, "result")]
                is_error = str(event.get("is_error", "false")).lower() == "true"
                skip = gr.skip()
                detail = (
                    f"{event.get('name', 'tool')} failed; Alfred is continuing..."
                    if is_error
                    else _WORKING_DETAIL
                )
                yield (
                    new_msgs,
                    new_msgs,
                    skip,
                    "running",
                    detail,
                    skip,
                    skip,
                    skip,
                    skip,
                    skip,
                    skip,
                )
            elif et == "artifact":
                new_arts = new_arts + [event]
                skip = gr.skip()
                yield (
                    new_msgs,
                    new_msgs,
                    new_arts,
                    skip,
                    skip,
                    skip,
                    skip,
                    skip,
                    skip,
                    skip,
                    skip,
                )
    except Exception as e:
        msg = f"Error: {e}"
    finally:
        if not next_event.done():
            next_event.cancel()
        await asyncio.gather(next_event, return_exceptions=True)
        await gen.aclose()

    _mark_last_assistant(new_msgs, final_status)
    choices, val = _build_history_choices(new_sid, workspace_id)
    yield (
        new_msgs,
        new_msgs,
        new_arts,
        final_status,
        msg,
        new_sid,
        res_b,
        None,
        None,
        gr.update(interactive=True, submit_btn=True, stop_btn=False),
        gr.update(choices=choices, value=val),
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


def _view_updates(target: str) -> tuple[str, Any, Any, Any]:
    normalized = "settings" if target == "settings" else "chat"
    in_settings = normalized == "settings"
    return (
        normalized,
        gr.update(visible=not in_settings),
        gr.update(visible=in_settings),
        gr.update(
            elem_classes=(
                ["settings-nav-btn", "settings-nav-btn-active"]
                if in_settings
                else ["settings-nav-btn"]
            )
        ),
    )


def _toggle_settings_view(current_view: str) -> tuple[str, Any, Any, Any]:
    return _view_updates("chat" if current_view == "settings" else "settings")


def _show_chat_view() -> tuple[str, Any, Any, Any]:
    return _view_updates("chat")


with gr.Blocks(
    title="Alfred",
    fill_height=True,
) as demo:
    messages = gr.State([])
    session_id = gr.State(None)
    artifacts = gr.State([])
    status = gr.State("idle")
    status_detail = gr.State("Standing by.")
    resolved_backend = gr.State(None)
    pending_image = gr.State(None)
    pending_image_name = gr.State(None)
    drafts = gr.State({})
    active_view = gr.State("chat")

    with gr.Sidebar(width=280, position="left", open=False, elem_id="sidebar"):
        gr.Markdown("## Alfred", elem_id="brand")
        new_session_btn = gr.Button(
            "New chat",
            variant="secondary",
            elem_id="new_session_btn",
            elem_classes=["w-100"],
        )
        gr.Markdown("### Recents", elem_classes=["sidebar-section-title"])
        history_radio = gr.Radio(
            label="Session history",
            show_label=False,
            container=False,
            choices=[],
            interactive=True,
            elem_classes=["history-radio"],
        )
        workspace_selector = gr.Dropdown(
            choices=_workspace_choices(),
            value=DEFAULT_WORKSPACE_ID,
            label="Workspace",
            elem_id="workspace-selector",
            elem_classes=["agent-settings-card"],
        )
        artifacts_html = gr.HTML(elem_classes=["artifacts-panel"])
        settings_nav_btn = gr.Button(
            "Settings & tools",
            variant="secondary",
            elem_id="settings-nav-btn",
            elem_classes=["settings-nav-btn"],
        )

    with gr.Column(elem_id="main-chat"):
        with gr.Column(visible=True, elem_id="chat-view") as chat_view:
            with gr.Row(elem_classes=["header-row"]):
                gr.Markdown("# Alfred", elem_classes=["header-title"])
                fork_btn = gr.Button(
                    "Fork",
                    size="sm",
                    visible=False,
                    scale=0,
                    min_width=0,
                    elem_classes=["btn-secondary-custom", "header-action-btn"],
                )
                header_new_btn = gr.Button(
                    "+ New",
                    size="sm",
                    scale=0,
                    min_width=0,
                    elem_classes=["btn-secondary-custom", "header-action-btn"],
                )

            with gr.Column(elem_classes=["chat-center-wrapper"]):
                placeholder = "## Hello! I'm A.L.F.R.E.D."
                chatbot = gr.Chatbot(
                    placeholder=placeholder,
                    elem_id="chatbot",
                    container=False,
                    show_label=False,
                    buttons=["copy"],
                    allow_tags=False,
                    avatar_images=(None, None),
                    autoscroll=True,
                )

                status_html = gr.HTML(
                    value="",
                    elem_classes=["status-slot"],
                )

                clarification_id = gr.State(None)
                with gr.Group(
                    visible=False, elem_classes=["clarification-card"]
                ) as clarification_panel:
                    clarification_text = gr.Markdown()
                    clarification_choice = gr.Radio(label="Choose an answer", choices=[])
                    clarification_custom = gr.Textbox(label="Or write your own answer")
                    with gr.Row(elem_classes=["inline-action-row"]):
                        clarification_submit = gr.Button(
                            "Submit answer", variant="primary", size="sm", min_width=0
                        )
                        clarification_cancel = gr.Button("Cancel question", size="sm", min_width=0)

                prompt = gr.MultimodalTextbox(
                    placeholder="Ask Alfred",
                    file_types=None,
                    file_count="multiple",
                    sources=["upload", "microphone"],
                    lines=1,
                    max_lines=7,
                    show_label=False,
                    container=False,
                    autofocus=True,
                    elem_id="input-container",
                    submit_btn=True,
                    stop_btn=False,
                )

        with gr.Column(visible=False, elem_id="settings-view") as settings_view:
            with gr.Row(elem_classes=["header-row"]):
                gr.Markdown("# Settings & tools", elem_classes=["header-title"])
                settings_back_btn = gr.Button(
                    "← Back to chat",
                    size="sm",
                    scale=0,
                    min_width=0,
                    elem_id="settings-back-btn",
                    elem_classes=["btn-secondary-custom", "header-action-btn"],
                )

            with gr.Column(elem_classes=["settings-page-wrapper"]):
                with gr.Column(elem_classes=["settings-section"]):
                    gr.Markdown("### Agent & runtime", elem_classes=["settings-section-heading"])
                    with gr.Row(elem_classes=["settings-grid-row"]):
                        cwd = gr.Textbox(
                            label="Working Directory (optional)",
                            placeholder=str(get_default_cwd()),
                            min_width=0,
                            elem_classes=["agent-settings-card", "settings-field"],
                        )
                        fs_backend = gr.Dropdown(
                            choices=["auto", "alfred-cli"],
                            value="auto",
                            label="Agent Backend",
                            min_width=0,
                            elem_classes=["agent-settings-card", "settings-field"],
                        )

                with gr.Column(elem_classes=["settings-section"]):
                    gr.Markdown("### Workspaces", elem_classes=["settings-section-heading"])
                    with gr.Row(elem_classes=["settings-input-action-row", "workspace-create-row"]):
                        workspace_name = gr.Textbox(
                            label="New workspace",
                            placeholder="Enter workspace name",
                            min_width=0,
                            elem_classes=["workspace-name-input", "settings-field"],
                        )
                        create_workspace_btn = gr.Button(
                            "Create",
                            size="sm",
                            scale=0,
                            elem_id="create_workspace_btn",
                            min_width=0,
                            elem_classes=["settings-btn", "settings-inline-btn-sm"],
                        )
                    with gr.Row(elem_classes=["settings-input-action-row"]):
                        workspace_title = gr.Textbox(
                            label="Workspace name",
                            placeholder="Rename selected workspace",
                            min_width=0,
                            elem_classes=["settings-field"],
                        )
                        rename_workspace_btn = gr.Button(
                            "Rename",
                            size="sm",
                            scale=0,
                            min_width=0,
                            elem_classes=["settings-btn", "settings-inline-btn-sm"],
                        )
                    with gr.Row(
                        elem_classes=["settings-action-row", "settings-action-row-divider"]
                    ):
                        delete_workspace_btn = gr.Button(
                            "Delete empty",
                            size="sm",
                            scale=0,
                            min_width=0,
                            elem_classes=["settings-btn", "settings-btn-danger"],
                        )

                with gr.Column(elem_classes=["settings-section"]):
                    gr.Markdown(
                        "### Current conversation",
                        elem_classes=["settings-section-heading"],
                    )
                    with gr.Row(elem_classes=["settings-input-action-row"]):
                        conversation_title = gr.Textbox(
                            label="Conversation title",
                            placeholder="Rename active conversation",
                            min_width=0,
                            elem_classes=["settings-field"],
                        )
                        rename_chat_btn = gr.Button(
                            "Rename conversation",
                            size="sm",
                            scale=0,
                            min_width=0,
                            elem_classes=["settings-btn", "settings-inline-btn-md"],
                        )
                    with gr.Row(elem_classes=["settings-input-action-row"]):
                        deleted_chats_dropdown = gr.Dropdown(
                            label="Deleted conversations",
                            choices=[],
                            value=None,
                            interactive=True,
                            min_width=0,
                            elem_classes=["agent-settings-card", "settings-field"],
                        )
                        restore_chat_btn = gr.Button(
                            "Restore conversation",
                            size="sm",
                            scale=0,
                            min_width=0,
                            elem_classes=["settings-btn", "settings-inline-btn-md"],
                        )
                    with gr.Row(
                        elem_classes=["settings-action-row", "settings-action-row-divider"]
                    ):
                        delete_chat_btn = gr.Button(
                            "Delete conversation",
                            size="sm",
                            scale=0,
                            min_width=0,
                            elem_classes=["settings-btn", "settings-btn-danger"],
                        )
                        clear_btn = gr.Button(
                            "Reset transcript",
                            size="sm",
                            scale=0,
                            min_width=0,
                            elem_classes=["settings-btn", "settings-btn-danger"],
                        )

                with gr.Column(elem_classes=["settings-section"]):
                    gr.Markdown("### Full tool trace", elem_classes=["settings-section-heading"])
                    with gr.Row(elem_classes=["settings-action-row"]):
                        inspect_trace_btn = gr.Button(
                            "Refresh",
                            size="sm",
                            scale=0,
                            min_width=0,
                            elem_classes=["settings-btn", "settings-inline-btn-sm"],
                        )
                        trace_download = gr.DownloadButton(
                            "Download",
                            size="sm",
                            scale=0,
                            min_width=0,
                            elem_classes=["settings-btn", "settings-inline-btn-sm"],
                        )
                    trace_code = gr.Code(
                        language="json",
                        label="Exact recorded payloads",
                        interactive=False,
                        elem_classes=["settings-code-block"],
                    )

    def _refresh_deleted(workspace_id):
        choices, _ = _build_deleted_choices(workspace_id)
        return gr.update(choices=choices, value=None)

    _view_outputs = [active_view, chat_view, settings_view, settings_nav_btn]
    settings_nav_btn.click(
        _toggle_settings_view,
        inputs=[active_view],
        outputs=_view_outputs,
        queue=False,
        show_progress="hidden",
        api_visibility="private",
    ).then(
        _refresh_deleted,
        inputs=[workspace_selector],
        outputs=[deleted_chats_dropdown],
        show_progress="hidden",
        api_visibility="private",
    )
    settings_back_btn.click(
        _show_chat_view,
        outputs=_view_outputs,
        queue=False,
        show_progress="hidden",
        api_visibility="private",
    )

    inspect_trace_btn.click(
        _inspect_trace,
        inputs=[session_id],
        outputs=[trace_code, trace_download],
        api_visibility="private",
    )

    rename_chat_btn.click(
        _rename_chat,
        inputs=[session_id, conversation_title, workspace_selector, status],
        outputs=[history_radio],
        api_visibility="private",
    )
    delete_chat_btn.click(
        _delete_chat,
        inputs=[session_id, workspace_selector, status, prompt, drafts],
        outputs=[
            messages,
            session_id,
            artifacts,
            status,
            status_detail,
            resolved_backend,
            pending_image,
            pending_image_name,
            prompt,
            history_radio,
            drafts,
            chatbot,
            deleted_chats_dropdown,
        ],
        show_progress="hidden",
        api_visibility="private",
    )
    restore_chat_btn.click(
        _restore_chat,
        inputs=[deleted_chats_dropdown, session_id, workspace_selector, status],
        outputs=[history_radio, deleted_chats_dropdown, status, status_detail],
        api_visibility="private",
    )
    rename_workspace_btn.click(
        _rename_workspace,
        inputs=[workspace_selector, workspace_title],
        outputs=[workspace_selector],
        api_visibility="private",
    )
    delete_workspace_btn.click(
        _delete_workspace,
        inputs=[workspace_selector],
        outputs=[workspace_selector],
        api_visibility="private",
    )

    def _show_question(sid, run_status):
        question = pending_question(sid) if run_status == "waiting" else None
        if not question:
            return gr.update(visible=False), "", gr.update(choices=[], value=None), "", None
        return (
            gr.update(visible=True),
            question["question"],
            gr.update(choices=question.get("choices", []), value=None),
            "",
            question["question_id"],
        )

    def _answer_question(sid, qid, selected, custom):
        answer = custom if custom and custom.strip() else selected
        if answer is None or not answer_question(sid, qid, answer):
            raise gr.Error("Supply an answer to the current question before submitting.")
        return gr.update(visible=False)

    def _cancel_question(sid, qid):
        if not answer_question(sid, qid, None):
            raise gr.Error("This question is no longer pending.")
        return gr.update(visible=False)

    status.change(
        _show_question,
        inputs=[session_id, status],
        outputs=[
            clarification_panel,
            clarification_text,
            clarification_choice,
            clarification_custom,
            clarification_id,
        ],
        queue=False,
        show_progress="hidden",
        api_visibility="private",
    )
    clarification_submit.click(
        _answer_question,
        inputs=[session_id, clarification_id, clarification_choice, clarification_custom],
        outputs=[clarification_panel],
        queue=False,
        api_visibility="private",
    )
    clarification_cancel.click(
        _cancel_question,
        inputs=[session_id, clarification_id],
        outputs=[clarification_panel],
        queue=False,
        api_visibility="private",
    )

    # Derived renders
    artifacts.change(
        _render_artifacts,
        inputs=[artifacts],
        outputs=[artifacts_html],
        queue=False,
        show_progress="hidden",
        api_visibility="private",
    )

    def _refresh_history(sid, workspace_id):
        choices, val = _build_history_choices(sid, workspace_id)
        return gr.update(choices=choices, value=val)

    def _change_workspace(workspace_id):
        choices, _ = _build_history_choices(None, workspace_id)
        return gr.update(choices=choices, value=None)

    create_workspace_btn.click(
        _create_workspace,
        inputs=[workspace_name],
        outputs=[workspace_selector],
        api_visibility="private",
    ).then(
        lambda: gr.update(value=""),
        outputs=[workspace_name],
        api_visibility="private",
    )
    workspace_selector.change(
        lambda workspace_id, sid, run_status, current_prompt, current_drafts: _clear_state(
            "Workspace ready.", workspace_id, sid, run_status, current_prompt, current_drafts
        ),
        inputs=[workspace_selector, session_id, status, prompt, drafts],
        outputs=[
            messages,
            session_id,
            artifacts,
            status,
            status_detail,
            resolved_backend,
            pending_image,
            pending_image_name,
            prompt,
            history_radio,
            drafts,
            chatbot,
        ],
        show_progress="hidden",
        api_visibility="private",
    ).then(
        _refresh_deleted,
        inputs=[workspace_selector],
        outputs=[deleted_chats_dropdown],
        show_progress="hidden",
        api_visibility="private",
    )

    # New / Clear
    for new_btn in (new_session_btn, header_new_btn):
        new_btn.click(
            lambda workspace_id, sid, run_status, current_prompt, current_drafts: _clear_state(
                "Session ready.", workspace_id, sid, run_status, current_prompt, current_drafts
            ),
            inputs=[workspace_selector, session_id, status, prompt, drafts],
            outputs=[
                messages,
                session_id,
                artifacts,
                status,
                status_detail,
                resolved_backend,
                pending_image,
                pending_image_name,
                prompt,
                history_radio,
                drafts,
                chatbot,
            ],
            show_progress="hidden",
            api_visibility="private",
        ).success(
            _show_chat_view,
            outputs=_view_outputs,
            queue=False,
            show_progress="hidden",
            api_visibility="private",
        )
    clear_btn.click(
        lambda workspace_id, sid, run_status, current_prompt, current_drafts: _clear_state(
            "Workbench cleared.",
            workspace_id,
            sid,
            run_status,
            current_prompt,
            current_drafts,
            preserve_draft=False,
        ),
        inputs=[workspace_selector, session_id, status, prompt, drafts],
        outputs=[
            messages,
            session_id,
            artifacts,
            status,
            status_detail,
            resolved_backend,
            pending_image,
            pending_image_name,
            prompt,
            history_radio,
            drafts,
            chatbot,
        ],
        show_progress="hidden",
        api_visibility="private",
    )
    fork_btn.click(
        _fork_session,
        inputs=[messages, artifacts, workspace_selector, session_id, status, prompt, drafts],
        outputs=[
            messages,
            session_id,
            artifacts,
            status,
            status_detail,
            resolved_backend,
            pending_image,
            pending_image_name,
            prompt,
            history_radio,
            drafts,
            chatbot,
        ],
        show_progress="hidden",
        api_visibility="private",
    )

    # History load (user-initiated only; programmatic updates during streaming must not reset state)
    history_radio.input(
        _load_session_into_state,
        inputs=[history_radio, workspace_selector, session_id, status, prompt, drafts],
        outputs=[
            messages,
            artifacts,
            session_id,
            status,
            status_detail,
            resolved_backend,
            pending_image,
            pending_image_name,
            history_radio,
            chatbot,
            prompt,
            drafts,
        ],
        show_progress="hidden",
        api_visibility="private",
    ).success(
        _show_chat_view,
        outputs=_view_outputs,
        queue=False,
        show_progress="hidden",
        api_visibility="private",
    )

    def _stop_run(sid):
        if cancel_run(sid):
            return "cancelling", "Stopping Alfred…"
        if not is_run_active(sid):
            return "idle", "Run already ended."
        return gr.skip(), gr.skip()

    prompt.stop(
        _stop_run,
        inputs=[session_id],
        outputs=[status, status_detail],
        queue=False,
        show_progress="hidden",
        api_visibility="private",
    )

    _send_inputs = [
        prompt,
        messages,
        pending_image,
        cwd,
        fs_backend,
        artifacts,
        session_id,
        resolved_backend,
        workspace_selector,
    ]
    _send_outputs = [
        messages,
        chatbot,
        artifacts,
        status,
        status_detail,
        session_id,
        resolved_backend,
        pending_image,
        pending_image_name,
        prompt,
        history_radio,
    ]

    # Tap inline mic to record, tap again to auto-transcribe and send
    prompt.change(
        _handle_voice_prompt_change,
        inputs=_send_inputs,
        outputs=_send_outputs,
        show_progress="hidden",
        api_visibility="private",
    )

    # Send (MultimodalTextbox has its own submit/stop button)
    prompt.submit(
        _handle_send_stream,
        inputs=_send_inputs,
        outputs=_send_outputs,
        show_progress="hidden",
        api_visibility="private",
    )

    def _navigation_state(value):
        active = value in _ACTIVE_RUN_STATUSES
        enabled = not active
        return (
            gr.update(interactive=enabled),
            gr.update(interactive=enabled),
            gr.update(interactive=enabled),
            gr.update(interactive=enabled),
            gr.update(interactive=enabled),
            gr.update(interactive=enabled),
            gr.update(interactive=enabled),
            gr.update(interactive=enabled),
            gr.update(interactive=enabled),
            gr.update(interactive=enabled),
            gr.update(interactive=enabled),
            gr.update(interactive=enabled, submit_btn=enabled, stop_btn=active),
        )

    def _action_controls_state(run_status, msgs):
        active = run_status in _ACTIVE_RUN_STATUSES
        return gr.update(visible=bool(msgs), interactive=not active)

    status.change(
        _navigation_state,
        inputs=[status],
        outputs=[
            workspace_selector,
            history_radio,
            new_session_btn,
            header_new_btn,
            clear_btn,
            fork_btn,
            create_workspace_btn,
            rename_chat_btn,
            delete_chat_btn,
            deleted_chats_dropdown,
            restore_chat_btn,
            prompt,
        ],
        queue=False,
        show_progress="hidden",
        api_visibility="private",
    )
    for ev in (status, messages):
        ev.change(
            _action_controls_state,
            inputs=[status, messages],
            outputs=[fork_btn],
            queue=False,
            show_progress="hidden",
            api_visibility="private",
        )

    # Keep the visible status banner in sync with run state
    gr.on(
        [status.change, status_detail.change],
        _render_status,
        inputs=[status, status_detail],
        outputs=[status_html],
        queue=False,
        show_progress="hidden",
        api_visibility="private",
    )

    # After any major action that may create new sessions, refresh history choices
    for ev in (status, session_id):
        ev.change(
            _refresh_history,
            inputs=[session_id, workspace_selector],
            outputs=[history_radio],
            show_progress="hidden",
            api_visibility="private",
        )

    # Initial history load
    demo.load(
        _refresh_history,
        inputs=[session_id, workspace_selector],
        outputs=[history_radio],
        show_progress="hidden",
        api_visibility="private",
    ).then(
        _refresh_deleted,
        inputs=[workspace_selector],
        outputs=[deleted_chats_dropdown],
        show_progress="hidden",
        api_visibility="private",
    )


app = demo

# Alfred is dark-first. Gradio selects light/dark from the system preference or
# the documented `__theme` query parameter, so set that parameter once on load.
# This avoids hardcoding a palette and keeps native theme variables authoritative.
_FORCE_DARK_HEAD = """
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
<link rel="icon" type="image/png" href="/favicon.ico" />
<link rel="apple-touch-icon" href="/pwa_icon/192" />
<script>
(function () {
  var url = new URL(window.location.href);
  if (!url.searchParams.has("__theme")) {
    url.searchParams.set("__theme", "dark");
    window.location.replace(url.toString());
  }
})();
</script>
"""

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _parse_web_auth(raw: str | None) -> list[tuple[str, str]] | None:
    if raw is None or not raw.strip():
        return None
    credentials: list[tuple[str, str]] = []
    for chunk in raw.replace("\n", ",").split(","):
        entry = chunk.strip()
        if not entry:
            continue
        if ":" not in entry:
            msg = "ALFRED_WEB_AUTH entries must be formatted as username:password"
            raise ValueError(msg)
        username, password = entry.split(":", 1)
        username = username.strip()
        if not username or not password:
            msg = "ALFRED_WEB_AUTH entries must include non-empty username and password"
            raise ValueError(msg)
        credentials.append((username, password))
    if not credentials:
        msg = "ALFRED_WEB_AUTH must contain at least one username:password entry"
        raise ValueError(msg)
    return credentials


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    msg = f"{name} must be a boolean (true/false), got {raw!r}"
    raise ValueError(msg)


def get_launch_config() -> dict[str, Any]:
    raw_host = os.getenv("ALFRED_WEB_HOST") or os.getenv("GRADIO_SERVER_NAME") or "127.0.0.1"
    server_name = raw_host.strip() or "127.0.0.1"

    raw_port = os.getenv("ALFRED_WEB_PORT") or os.getenv("GRADIO_SERVER_PORT") or "8501"
    try:
        server_port = int(raw_port.strip())
    except ValueError as error:
        msg = f"Invalid web port: {raw_port!r}"
        raise ValueError(msg) from error
    if not (1 <= server_port <= 65535):
        msg = f"Web port must be between 1 and 65535, got {server_port}"
        raise ValueError(msg)

    auth = _parse_web_auth(os.getenv("ALFRED_WEB_AUTH"))

    raw_cert = (os.getenv("ALFRED_WEB_SSL_CERTFILE") or "").strip() or None
    raw_key = (os.getenv("ALFRED_WEB_SSL_KEYFILE") or "").strip() or None
    if bool(raw_cert) != bool(raw_key):
        msg = "Both ALFRED_WEB_SSL_CERTFILE and ALFRED_WEB_SSL_KEYFILE must be set together"
        raise ValueError(msg)
    if raw_cert and not Path(raw_cert).is_file():
        msg = f"ALFRED_WEB_SSL_CERTFILE does not exist: {raw_cert}"
        raise ValueError(msg)
    if raw_key and not Path(raw_key).is_file():
        msg = f"ALFRED_WEB_SSL_KEYFILE does not exist: {raw_key}"
        raise ValueError(msg)
    ssl_verify = _parse_bool_env("ALFRED_WEB_SSL_VERIFY", default=True)

    return {
        "server_name": server_name,
        "server_port": server_port,
        "auth": auth,
        "auth_message": "Sign in to access Alfred." if auth else None,
        "pwa": True,
        "favicon_path": str(Path(__file__).parent / "favicon.png"),
        "ssl_certfile": raw_cert,
        "ssl_keyfile": raw_key,
        "ssl_verify": ssl_verify,
    }


def _build_theme() -> gr.Theme:
    theme = gr.themes.Base().set(
        body_background_fill_dark="#282c34",
        background_fill_primary_dark="#282c34",
        background_fill_secondary_dark="#21252b",
        body_text_color_dark="#abb2bf",
        body_text_color_subdued_dark="#7f848e",
        block_background_fill_dark="#2c313c",
        block_border_color_dark="rgba(171, 178, 191, 0.14)",
        block_border_width="1px",
        block_radius="14px",
        block_title_text_color_dark="#abb2bf",
        container_radius="14px",
        border_color_primary_dark="rgba(171, 178, 191, 0.15)",
        code_background_fill_dark="#21252b",
        input_background_fill_dark="#2c313a",
        input_background_fill_focus_dark="#323842",
        input_border_color_dark="rgba(171, 178, 191, 0.18)",
        input_border_color_hover_dark="rgba(171, 178, 191, 0.30)",
        input_border_color_focus_dark="rgba(97, 175, 239, 0.60)",
        input_radius="18px",
        input_shadow_dark="0 2px 12px rgba(0, 0, 0, 0.25)",
        input_shadow_focus_dark="0 0 0 2px rgba(97, 175, 239, 0.24)",
        button_large_radius="12px",
        button_medium_radius="10px",
        button_small_radius="10px",
        button_primary_background_fill_dark="#61afef",
        button_primary_background_fill_hover_dark="#74baf2",
        button_primary_border_color_dark="transparent",
        button_primary_text_color_dark="#181a1f",
        button_secondary_background_fill_dark="#323842",
        button_secondary_background_fill_hover_dark="#3a404c",
        button_secondary_border_color_dark="rgba(171, 178, 191, 0.16)",
        button_secondary_text_color_dark="#d7dae0",
    )
    theme.font = (
        "'Inter', ui-sans-serif, system-ui, -apple-system, "
        "BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif"
    )
    theme.font_mono = "'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"
    theme._stylesheets = []
    return theme


if __name__ == "__main__":
    launch_config = get_launch_config()
    if launch_config["server_name"] not in _LOOPBACK_HOSTS and launch_config["auth"] is None:
        print(
            "Warning: Alfred web UI is bound to a non-loopback host without ALFRED_WEB_AUTH.",
            file=sys.stderr,
        )
    demo.launch(
        server_name=launch_config["server_name"],
        server_port=launch_config["server_port"],
        auth=launch_config["auth"],
        auth_message=launch_config["auth_message"],
        pwa=launch_config["pwa"],
        favicon_path=launch_config["favicon_path"],
        ssl_certfile=launch_config["ssl_certfile"],
        ssl_keyfile=launch_config["ssl_keyfile"],
        ssl_verify=launch_config["ssl_verify"],
        theme=_build_theme(),
        css=Path(__file__).parent.joinpath("style.css").read_text(),
        head=_FORCE_DARK_HEAD,
        footer_links=[],
    )
