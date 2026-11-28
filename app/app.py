import asyncio
import base64
import html
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import gradio as gr

from models import FsAgentBackend
from scripts.common import (
    answer_question,
    cancel_run,
    get_model_sessions_root,
    get_runtime_root,
    get_sessions_root,
    is_legacy_session,
    is_run_active,
    list_history_names,
    pending_question,
    read_history_bytes,
    read_history_text,
    session_command,
    workspace_command,
    write_json,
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
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except ValueError:
        return None


def _timestamp_sort_key(value: str) -> float:
    parsed = _parse_session_timestamp(value)
    return parsed.timestamp() if parsed is not None else 0.0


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
        payload = json.loads(read_history_text(_workspace_path()))
        if isinstance(payload, dict) and payload:
            legacy = payload
    except (OSError, json.JSONDecodeError):
        pass
    try:
        if _workspace_path().exists():
            workspace_command("import", str(_workspace_path()))
        return cast(dict[str, dict[str, Any]], workspace_command("list"))
    except (RuntimeError, OSError, ValueError):
        return legacy


def _write_workspaces(workspaces: dict[str, dict[str, Any]]) -> None:
    write_json(_workspace_path(), workspaces)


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


def _unsupported_history_cli(error: Exception) -> bool:
    return any(
        reason in str(error)
        for reason in ("Build the Alfred CLI", "does not support shared history")
    )


def _offline_legacy_entry(sid: str) -> dict[str, Any] | None:
    if not _is_valid_session_id(sid):
        return None
    try:
        if not is_legacy_session(sid):
            return None
        directory = get_sessions_root() / sid
        try:
            request = json.loads(read_history_text(directory / "request.json"))
        except FileNotFoundError:
            read_history_text(directory / "messages.ndjson")
            request = {}
        try:
            metadata = json.loads(read_history_text(get_model_sessions_root() / f"{sid}.meta.json"))
        except FileNotFoundError:
            metadata = {}
        try:
            catalog = json.loads(read_history_text(_workspace_path()))
        except FileNotFoundError:
            catalog = {}
        memberships = [
            workspace for workspace, data in catalog.items() if sid in data.get("sessions", [])
        ]
        if len(memberships) > 1 and "workspace_id" not in metadata:
            return None
        workspace = metadata.get(
            "workspace_id",
            memberships[0] if memberships else request.get("workspace_id", "general"),
        )
        return {
            "id": sid,
            "workspace_id": workspace,
            "deleted": metadata.get("deleted", False),
            "title": metadata.get("title") or request.get("prompt") or sid,
            "timestamp": datetime.fromtimestamp(directory.stat().st_mtime, UTC).isoformat(),
        }
    except (OSError, ValueError, AttributeError, TypeError):
        return None


def get_sessions(workspace_id: str | None = None) -> list[dict]:
    try:
        args = ["--workspace", workspace_id] if workspace_id is not None else []
        rows = session_command("list", *args)
    except (RuntimeError, OSError, ValueError) as error:
        if not _unsupported_history_cli(error):
            return []
        try:
            rows = [
                entry
                for name in list_history_names(get_sessions_root())
                if (entry := _offline_legacy_entry(name)) is not None
            ]
        except OSError:
            return []
    if not isinstance(rows, list):
        return []
    sessions = [
        {
            "id": item["id"],
            "prompt": item.get("title") or item.get("prompt", ""),
            "timestamp": item.get("timestamp", ""),
            "workspace_id": item["workspace_id"],
        }
        for item in rows
        if isinstance(item, dict)
        and _is_valid_session_id(str(item.get("id", "")))
        and isinstance(item.get("workspace_id"), str)
        and not item.get("deleted")
        and (workspace_id is None or item["workspace_id"] == workspace_id)
    ]
    sessions.sort(
        key=lambda item: (_timestamp_sort_key(str(item.get("timestamp", ""))), str(item["id"])),
        reverse=True,
    )
    return sessions


def get_deleted_sessions(workspace_id: str | None = DEFAULT_WORKSPACE_ID) -> list[dict]:
    args = ["list", "--deleted"]
    if workspace_id is not None:
        args.extend(["--workspace", workspace_id])
    try:
        items = session_command(*args)
    except (RuntimeError, OSError, ValueError):
        return []
    deleted = [
        {
            "id": item["id"],
            "prompt": item.get("title") or item.get("prompt", ""),
            "timestamp": item.get("timestamp", ""),
            "workspace_id": item["workspace_id"],
        }
        for item in items
        if isinstance(item, dict)
        and item.get("id")
        and isinstance(item.get("workspace_id"), str)
        and (workspace_id is None or item["workspace_id"] == workspace_id)
    ]
    deleted.sort(
        key=lambda item: (_timestamp_sort_key(str(item.get("timestamp", ""))), str(item["id"])),
        reverse=True,
    )
    return deleted


def _build_deleted_choices(
    workspace_id: str | None = DEFAULT_WORKSPACE_ID,
) -> tuple[list[tuple[str, str]], None]:
    choices: list[tuple[str, str]] = []
    for s in get_deleted_sessions(workspace_id):
        lbl = s["prompt"][:40] or "Empty session"
        if len(s["prompt"]) > 40:
            lbl += "..."
        lbl += f" ({_format_session_timestamp(s['timestamp'])})"
        choices.append((lbl, s["id"]))
    return choices, None


def _render_status(st: str, dt: str) -> str:
    if st == "idle":
        # Idle is the quiet default: no banner noise.
        return ""
    if st in {"running", "waiting", "cancelling"}:
        icon = '<i class="fas fa-spinner fa-spin"></i> '
        cls = "status-running"
    elif st == "done":
        icon = '<i class="fas fa-check-circle"></i> '
        cls = "status-done"
    else:
        icon = '<i class="fas fa-exclamation-triangle"></i> '
        cls = "status-error"
    label = html.escape(str(dt or ""))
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


def _render_pending(name: str | None) -> str:
    if not name:
        return ""
    safe = html.escape(str(name))
    return (
        '<span style="color:var(--success);font-size:0.85rem;padding:0.25rem 0.5rem;'
        "background:rgba(152,195,121,0.1);border-radius:4px;"
        'border:1px solid rgba(152,195,121,0.3)">'
        f"📷 {safe}</span>"
    )


def _build_history_choices(
    sid: str | None, workspace_id: str | None = DEFAULT_WORKSPACE_ID
) -> tuple[list[tuple[str, str]], str | None]:
    sessions = get_sessions(workspace_id)
    choices: list[tuple[str, str]] = []
    for s in sessions:
        lbl = s["prompt"][:40] or "Empty session"
        if len(s["prompt"]) > 40:
            lbl += "..."
        lbl += f"\n{_format_session_timestamp(s['timestamp'])}"
        choices.append((lbl, s["id"]))
    if sid and not any(choice[1] == sid for choice in choices):
        choices.append((sid, sid))
    return choices, sid


def _is_valid_session_id(sid: str) -> bool:
    return bool(
        sid
        and len(sid) <= 128
        and all(char.isascii() and (char.isalnum() or char in "-_") for char in sid)
    )


def _preserve_navigation_on_error(
    reason: str,
    current_sid: str | None,
    workspace_id: str,
) -> tuple[Any, ...]:
    choices, restored = _build_history_choices(current_sid, workspace_id)
    detail = f"Could not open conversation: {reason} Previous selection preserved."
    return (
        gr.skip(),
        gr.skip(),
        gr.skip(),
        "error",
        detail,
        gr.skip(),
        gr.skip(),
        gr.skip(),
        gr.update(choices=choices, value=restored),
        gr.skip(),
    )


def _read_session_artifacts(session_dir: Path) -> list[dict]:
    events_file = session_dir / "events.ndjson"
    if not events_file.exists():
        return []
    artifacts: list[dict] = []
    try:
        for line in read_history_text(events_file).splitlines():
            if not line.strip():
                continue
            ev = json.loads(line)
            if isinstance(ev, dict) and ev.get("type") == "artifact":
                artifacts.append(ev)
    except Exception:
        pass
    return artifacts


class ConversationMessages(list[dict]):
    """Gradio state carrying the revision of the transcript rendered in this tab."""

    def __init__(self, messages: list[dict], session_id: str, revision: str | None):
        super().__init__(messages)
        self.session_id = session_id
        self.revision = revision


def _load_session_into_state(
    sid: str | None,
    workspace_id: str = DEFAULT_WORKSPACE_ID,
    current_sid: str | None = None,
    *,
    directory_output: list[str] | None = None,
) -> tuple[Any, ...]:
    if not sid:
        return (gr.skip(),) * 10
    if not _is_valid_session_id(sid):
        return _preserve_navigation_on_error("Invalid session identity.", current_sid, workspace_id)
    session_dir = get_sessions_root() / sid
    backend_data: dict[str, Any] | None = None
    legacy_data: dict[str, Any] | None = None
    try:
        raw_backend = session_command("show", sid, "--workspace", workspace_id)
        if not isinstance(raw_backend, dict) or not isinstance(raw_backend.get("messages"), list):
            return _preserve_navigation_on_error(
                "Conversation payload is malformed.", current_sid, workspace_id
            )
        if raw_backend.get("workspace_id") != workspace_id or raw_backend.get("deleted"):
            return _preserve_navigation_on_error(
                "Conversation is unavailable in this workspace.", current_sid, workspace_id
            )
        if raw_backend.get("legacy"):
            legacy_data = raw_backend
        else:
            backend_data = raw_backend
    except (RuntimeError, OSError, ValueError) as error:
        legacy = _offline_legacy_entry(sid) if _unsupported_history_cli(error) else None
        if not legacy or legacy["workspace_id"] != workspace_id or legacy["deleted"]:
            return _preserve_navigation_on_error(str(error), current_sid, workspace_id)

    # Authoritative backend transcript always wins when present, preventing UI/model divergence.
    if backend_data is not None:
        saved_directory = backend_data.get("working_dir")
        directory_warning = None
        if saved_directory is not None:
            if not isinstance(saved_directory, str):
                return _preserve_navigation_on_error(
                    "Invalid saved working directory.", current_sid, workspace_id
                )
            directory = Path(saved_directory)
            try:
                available = (
                    directory.is_absolute()
                    and directory.resolve(strict=True) == directory
                    and directory.is_dir()
                )
            except (OSError, RuntimeError, ValueError):
                available = False
            if not available:
                directory_warning = (
                    "Saved working directory is unavailable. Conversation opened read-only."
                )
        if directory_output is not None:
            # Never offer an unavailable saved path as the active directory; the
            # user must choose one explicitly before the next turn can run.
            directory_output.append(
                saved_directory if saved_directory and not directory_warning else ""
            )
        loaded = _messages_from_backend(backend_data["messages"])
        for attempt in backend_data.get("attempts", []):
            if attempt.get("status") == "completed":
                continue
            loaded.append({"role": "user", "content": attempt.get("prompt", "")})
            loaded.extend(_tool_messages_from_events(attempt.get("events", [])))
            status = attempt.get("status", "interrupted")
            loaded.append({"role": "assistant", "content": f"Turn {status}."})
        revision = backend_data.get("revision")
        loaded = ConversationMessages(loaded, sid, revision if isinstance(revision, str) else None)
        warning = directory_warning or backend_data.get("events_warning")
        new_artifacts = _read_session_artifacts(session_dir) if session_dir.exists() else []
        choices, _ = _build_history_choices(sid, workspace_id)
        return (
            loaded,
            new_artifacts,
            sid,
            "error" if warning else "idle",
            warning or "Session loaded.",
            None,
            None,
            None,
            gr.update(choices=choices, value=sid),
            loaded,
        )

    req_file = session_dir / "request.json"
    events_file = session_dir / "events.ndjson"
    messages_file = session_dir / "messages.ndjson"
    if any(path.is_symlink() for path in (session_dir, req_file, events_file, messages_file)):
        return _preserve_navigation_on_error(
            "Conversation files must be regular files.", current_sid, workspace_id
        )
    if not session_dir.exists() or (not messages_file.exists() and not req_file.exists()):
        return _preserve_navigation_on_error(
            "Conversation does not exist.", current_sid, workspace_id
        )

    meta: dict[str, Any] = {}
    if req_file.exists():
        try:
            parsed_meta = json.loads(read_history_text(req_file))
            if isinstance(parsed_meta, dict):
                meta = parsed_meta
        except (OSError, json.JSONDecodeError):
            if not messages_file.exists():
                return _preserve_navigation_on_error(
                    "Conversation metadata is unreadable.", current_sid, workspace_id
                )

    events: list[dict[str, Any]] = []
    events_warning = None
    if legacy_data is not None and isinstance(legacy_data.get("events"), list):
        events = legacy_data["events"]
        events_warning = legacy_data.get("events_warning")
    else:
        try:
            raw_events = read_history_bytes(events_file)
        except FileNotFoundError:
            raw_events = b""
        except OSError as error:
            raw_events = b""
            events_warning = str(error)
        for index, line in enumerate(raw_events.split(b"\n"), start=1):
            if not line.strip():
                continue
            try:
                parsed_event = json.loads(line.decode("utf-8"))
                if not isinstance(parsed_event, dict):
                    raise ValueError("Invalid event record")
                events.append(parsed_event)
            except (UnicodeError, ValueError):
                events_warning = events_warning or f"Malformed tool event on line {index}"

    messages_list: list[dict[str, Any]] | None = None
    if messages_file.exists():
        try:
            messages_list = []
            for line in read_history_text(messages_file).splitlines():
                if line.strip():
                    parsed_msg = json.loads(line)
                    if not isinstance(parsed_msg, dict) or "role" not in parsed_msg:
                        raise ValueError("Invalid message record")
                    messages_list.append(parsed_msg)
        except (OSError, json.JSONDecodeError, ValueError):
            return _preserve_navigation_on_error(
                "Conversation transcript is unreadable.", current_sid, workspace_id
            )

    new_msgs: list[dict] = []
    new_artifacts: list[dict] = [ev for ev in events if ev.get("type") == "artifact"]
    run_failed = any(ev.get("type") == "error" for ev in events)

    def history_message(msg: dict) -> dict | None:
        image_b64 = None
        image_ref = msg.get("image_ref")
        if isinstance(image_ref, str) and image_ref == Path(image_ref).name:
            img_path = session_dir / image_ref
            if img_path.exists():
                try:
                    image_b64 = base64.b64encode(read_history_bytes(img_path)).decode("utf-8")
                except Exception:
                    pass
        content = str(msg.get("content", ""))
        if image_b64:
            prefix = f"![image](data:image/png;base64,{image_b64})\n\n"
            content = (prefix + content) if content else prefix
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
                image_b64 = base64.b64encode(read_history_bytes(upload_path)).decode("utf-8")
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

    if directory_output is not None:
        directory_output.append("")
    choices, _ = _build_history_choices(sid, workspace_id)
    return (
        new_msgs,
        new_artifacts,
        sid,
        "error" if events_warning else "idle",
        events_warning
        or "Legacy Gradio conversation opened read-only. Original model context is unavailable.",
        None,
        None,
        None,
        gr.update(choices=choices, value=sid),
        new_msgs,
    )


def _select_history(sid: str | None, workspace_id: str, current_sid: str | None) -> tuple[Any, ...]:
    directory: list[str] = []
    result = _load_session_into_state(sid, workspace_id, current_sid, directory_output=directory)
    return (*result, directory[0] if directory else gr.skip())


def _inspect_trace(
    sid: str | None, workspace_id: str = DEFAULT_WORKSPACE_ID
) -> tuple[str, str | None]:
    if not sid:
        return "", None
    if not all(char.isascii() and (char.isalnum() or char in "-_") for char in sid):
        raise gr.Error("Invalid conversation identity")
    try:
        backend = session_command("show", sid, "--workspace", workspace_id)
    except (RuntimeError, OSError, ValueError) as error:
        raise gr.Error(str(error)) from error
    if backend.get("workspace_id") != workspace_id or backend.get("deleted"):
        raise gr.Error("Conversation is unavailable in this workspace.")
    session_dir = get_sessions_root() / sid
    events_path = session_dir / "events.ndjson"
    if session_dir.is_symlink() or events_path.is_symlink():
        raise gr.Error("Conversation files must be regular files.")
    payload: dict[str, Any] = {"id": sid, "backend": backend}
    if events_path.exists():
        # Preserve the original serialized lines as well as their decoded values.
        payload["raw_events_ndjson"] = read_history_text(events_path)
    raw = json.dumps(payload, indent=2, ensure_ascii=False)
    export_dir = get_sessions_root() / sid / "artifacts"
    export_path = export_dir / "full-trace.json"
    write_json(export_path, payload)
    return raw, str(export_path)


def _extract_tool_result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                parts.append(str(block))
            elif block.get("type") == "text":
                parts.append(str(block.get("text", "")))
            elif block.get("type") == "image":
                parts.append("[image]")
            else:
                parts.append(json.dumps(block, ensure_ascii=False))
        return "\n".join(parts)
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False)


def _format_image_block(block: dict) -> str | None:
    source = block.get("source", {})
    if not isinstance(source, dict):
        return None
    if source.get("type") == "base64" and source.get("data"):
        media_type = source.get("media_type") or "image/png"
        return f"![image](data:{media_type};base64,{source['data']})"
    if source.get("url"):
        return f"![image]({source['url']})"
    return None


def _messages_from_backend(backend_messages: list[dict]) -> list[dict]:
    """Convert authoritative Cersei model messages to Gradio messages with tool metadata."""
    rendered: list[dict] = []
    tool_names_by_id: dict[str, str] = {}

    for message in backend_messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role", "assistant"))
        if role == "system":
            continue
        content = message.get("content", "")

        if role == "tool":
            tool_use_id = str(message.get("tool_call_id") or message.get("tool_use_id") or "")
            name = str(message.get("name") or tool_names_by_id.get(tool_use_id) or "tool")
            tool_msg = _tool_event_message(
                {
                    "name": name,
                    "output": _extract_tool_result_text(content),
                    "is_error": bool(message.get("is_error", False)),
                },
                "result",
            )
            tool_msg["tool_name"] = name
            if tool_use_id:
                tool_msg["tool_use_id"] = tool_use_id
            rendered.append(tool_msg)
            continue

        if isinstance(content, list):
            user_images: list[str] = []
            user_texts: list[str] = []

            def flush_user_parts() -> None:
                if not user_images and not user_texts:
                    return
                prefix = "".join(f"{img}\n\n" for img in user_images)
                body = "\n".join(user_texts)
                combined = (prefix + body) if body else prefix.rstrip()
                if combined.strip():
                    rendered.append({"role": "user", "content": combined})
                user_images.clear()
                user_texts.clear()

            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "tool_use":
                    flush_user_parts()
                    tool_use_id = str(block.get("id") or "")
                    name = str(block.get("name") or "tool")
                    if tool_use_id:
                        tool_names_by_id[tool_use_id] = name
                    req_msg = _tool_event_message(
                        {"name": name, "arguments": block.get("input", {})},
                        "request",
                    )
                    req_msg["status"] = "done"
                    req_msg["tool_name"] = name
                    if tool_use_id:
                        req_msg["tool_use_id"] = tool_use_id
                    rendered.append(req_msg)
                elif btype == "tool_result":
                    flush_user_parts()
                    tool_use_id = str(block.get("tool_use_id") or "")
                    name = str(block.get("name") or tool_names_by_id.get(tool_use_id) or "tool")
                    res_msg = _tool_event_message(
                        {
                            "name": name,
                            "output": _extract_tool_result_text(block.get("content")),
                            "is_error": bool(block.get("is_error", False)),
                        },
                        "result",
                    )
                    res_msg["tool_name"] = name
                    if tool_use_id:
                        res_msg["tool_use_id"] = tool_use_id
                    rendered.append(res_msg)
                elif btype == "thinking":
                    flush_user_parts()
                    thinking = str(block.get("thinking") or "").strip()
                    if thinking:
                        fenced = _fence(_truncate(thinking, 4000))
                        rendered.append(
                            {
                                "role": "assistant",
                                "content": f"💭 **Thinking**\n\n{fenced}",
                                "status": "done",
                            }
                        )
                elif btype == "image":
                    image_md = _format_image_block(block)
                    if image_md:
                        if role == "user":
                            user_images.append(image_md)
                        else:
                            rendered.append(
                                {"role": "assistant", "content": image_md, "status": "done"}
                            )
                elif btype == "text":
                    text = str(block.get("text") or "")
                    if not text:
                        continue
                    if role == "user":
                        user_texts.append(text)
                    else:
                        rendered.append({"role": "assistant", "content": text, "status": "done"})
            flush_user_parts()
        elif isinstance(content, str) and content.strip():
            entry: dict[str, Any] = {
                "role": "user" if role == "user" else "assistant",
                "content": content,
            }
            if entry["role"] == "assistant":
                entry["status"] = "done"
            rendered.append(entry)

        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            for call in tool_calls:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function", {}) if isinstance(call.get("function"), dict) else {}
                tool_use_id = str(call.get("id") or "")
                name = str(fn.get("name") or call.get("name") or "tool")
                arguments = fn.get("arguments", call.get("arguments", {}))
                if tool_use_id:
                    tool_names_by_id[tool_use_id] = name
                req_msg = _tool_event_message({"name": name, "arguments": arguments}, "request")
                req_msg["status"] = "done"
                req_msg["tool_name"] = name
                if tool_use_id:
                    req_msg["tool_use_id"] = tool_use_id
                rendered.append(req_msg)

    return rendered


def _backend_message(message: dict) -> dict | None:
    converted = _messages_from_backend([message])
    return converted[0] if converted else None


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
        messages[-1]["content"] = str(messages[-1].get("content", "")) + text
        return messages
    return messages + [{"role": "assistant", "content": text, "status": "running"}]


def _current_text(payload: Any) -> str:
    text, _ = _parse_prompt_payload(payload)
    return text


async def _transcribe_and_fill(audio_path: str, current_prompt: Any) -> tuple[str, str, str]:
    fallback = _current_text(current_prompt)
    if not audio_path:
        return fallback, "idle", "Standing by."
    p = Path(audio_path)
    if not p.exists():
        return fallback, "idle", "Standing by."
    audio_bytes = p.read_bytes()
    filename = p.name or "speech.webm"

    try:
        from transcription.service import get_transcription_service

        service = get_transcription_service()
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(
            None,
            lambda: service.transcribe_file(audio_data=audio_bytes, filename=filename),
        )
        text = (result.text or "").strip()
        if text:
            return text, "idle", "Transcription ready."
        return fallback, "idle", "Audio transcription empty."
    except Exception as e:
        return fallback, "error", f"Transcription error: {e}"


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
        raise gr.Error("This conversation is still running. Answer its question or press Stop.")
    prompt_str, attached_files = _parse_prompt_payload(prompt_text)
    images = [image for entry in attached_files if (image := _file_to_image(entry))]
    if not images and img_b64:
        images = [{"media_type": "image/png", "data": img_b64}]
    if attached_files and len(images) != len(attached_files):
        choices, val = _build_history_choices(current_sid, workspace_id)
        yield (
            current_msgs,
            current_msgs,
            current_artifacts,
            "error",
            "One or more attachments could not be read. Remove them or use "
            "PNG, JPEG, WebP, GIF, or BMP.",
            current_sid,
            current_res,
            None,
            None,
            gr.update(),
            gr.update(choices=choices, value=val),
        )
        return
    if not prompt_str or not prompt_str.strip():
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

    selected_revision = None
    if isinstance(current_msgs, ConversationMessages) and current_msgs.session_id == current_sid:
        selected_revision = current_msgs.revision
    if current_sid and selected_revision is None:
        choices, val = _build_history_choices(current_sid, workspace_id)
        yield (
            current_msgs,
            current_msgs,
            current_artifacts,
            "error",
            "This conversation is read-only: reload it from the saved history before sending.",
            current_sid,
            current_res,
            None,
            None,
            gr.update(value={"text": "", "files": []}),
            gr.update(choices=choices, value=val),
        )
        return

    user_content = prompt_str
    if images:
        preview = "".join(
            f"![image](data:{image['media_type']};base64,{image['data']})\n\n"
            for image in images[:1]
        )
        user_content = preview + prompt_str

    new_msgs = current_msgs + [{"role": "user", "content": user_content}]
    yield (
        new_msgs,
        new_msgs,
        current_artifacts,
        "running",
        "Alfred is processing your query...",
        current_sid,
        current_res,
        None,
        None,
        gr.update(value={"text": "", "files": []}),
        gr.skip(),
    )

    agent_prompt = prompt_str
    if current_sid is None and current_msgs:
        transcript = "\n".join(
            f"{message.get('role', 'user').title()}: {message.get('content', '')}"
            for message in current_msgs
        )
        agent_prompt = (
            "Continue this forked conversation. Treat the transcript as context, then answer "
            "the final user message.\n\n<conversation>\n"
            f"{transcript}\n</conversation>\n\nFinal user message: {prompt_str}"
        )

    gen = stream_filesystem_agent(
        agent_prompt,
        cwd=cwd_val or None,
        session_id=current_sid,
        backend=cast(FsAgentBackend, backend_val),
        images=images or None,
        workspace_id=workspace_id,
        selected_revision=selected_revision,
    )

    new_arts = list(current_artifacts)
    new_sid = current_sid
    res_b = current_res
    run_started = False
    displayed_revision = selected_revision

    try:
        async for event in gen:
            et = event.get("type", "")
            run_started |= et not in {"error", "state", "meta"}
            if et == "meta":
                new_sid = str(event.get("session_id") or new_sid)
                res_b = str(event.get("backend") or res_b)
                revision = event.get("revision")
                if current_sid is None and isinstance(revision, str):
                    displayed_revision = revision

                yield (
                    new_msgs,
                    new_msgs,
                    new_arts,
                    "running",
                    "Alfred is processing your query...",
                    new_sid,
                    res_b,
                    None,
                    None,
                    gr.update(),
                    gr.skip(),
                )
            elif et in {"question", "question_error"}:
                yield (
                    new_msgs,
                    new_msgs,
                    new_arts,
                    "waiting",
                    event.get("message") or "Alfred needs your answer.",
                    new_sid,
                    res_b,
                    None,
                    None,
                    gr.update(),
                    gr.skip(),
                )
            elif et == "delta":
                text = read_text(event)
                if text:
                    new_msgs = _append_assistant_delta(new_msgs, text)

                    yield (
                        new_msgs,
                        new_msgs,
                        new_arts,
                        "running",
                        "Alfred is processing your query...",
                        new_sid,
                        res_b,
                        None,
                        None,
                        gr.update(),
                        gr.skip(),
                    )
            elif et == "tool_request":
                new_msgs = new_msgs + [_tool_event_message(event, "request")]

                yield (
                    new_msgs,
                    new_msgs,
                    new_arts,
                    "running",
                    f"Running {event.get('name', 'tool')}...",
                    new_sid,
                    res_b,
                    None,
                    None,
                    gr.update(),
                    gr.skip(),
                )
            elif et == "tool_result":
                new_msgs = new_msgs + [_tool_event_message(event, "result")]
                is_error = str(event.get("is_error", "false")).lower() == "true"

                yield (
                    new_msgs,
                    new_msgs,
                    new_arts,
                    "error" if is_error else "running",
                    (
                        f"{event.get('name', 'tool')} failed."
                        if is_error
                        else "Alfred is processing your query..."
                    ),
                    new_sid,
                    res_b,
                    None,
                    None,
                    gr.update(),
                    gr.skip(),
                )
            elif et == "artifact":
                new_arts = new_arts + [event]

                yield (
                    new_msgs,
                    new_msgs,
                    new_arts,
                    "running",
                    "Alfred is processing your query...",
                    new_sid,
                    res_b,
                    None,
                    None,
                    gr.update(),
                    gr.skip(),
                )
            elif et == "done":
                outcome = str(event.get("result", ""))
                final_status = (
                    "done"
                    if outcome == "completed"
                    else ("cancelled" if outcome == "cancelled" else "error")
                )
                msg = event.get("result") or event.get("message") or "Run complete."
                _mark_last_assistant(new_msgs, final_status)
                if final_status == "done":
                    revision = event.get("revision")
                    displayed_revision = revision if isinstance(revision, str) else None
                if new_sid:
                    new_msgs = ConversationMessages(new_msgs, new_sid, displayed_revision)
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
                    gr.update(),
                    gr.update(choices=choices, value=val),
                )
                return
            elif et == "error":
                msg = event.get("message") or "The run failed."
                if run_started:
                    _mark_last_assistant(new_msgs, "error")
                else:
                    new_msgs = current_msgs
                if new_sid:
                    new_msgs = ConversationMessages(new_msgs, new_sid, displayed_revision)
                choices, val = _build_history_choices(new_sid, workspace_id)
                yield (
                    new_msgs,
                    new_msgs,
                    new_arts,
                    "error",
                    msg,
                    new_sid,
                    res_b,
                    None,
                    None,
                    gr.update(),
                    gr.update(choices=choices, value=val),
                )
                return
        _mark_last_assistant(new_msgs, "error")
        if new_sid:
            new_msgs = ConversationMessages(new_msgs, new_sid, displayed_revision)
        choices, val = _build_history_choices(new_sid, workspace_id)
        yield (
            new_msgs,
            new_msgs,
            new_arts,
            "error",
            "Agent stream ended without a terminal result.",
            new_sid,
            res_b,
            None,
            None,
            gr.update(),
            gr.update(choices=choices, value=val),
        )
    except Exception as e:
        _mark_last_assistant(new_msgs, "error")
        if new_sid:
            new_msgs = ConversationMessages(new_msgs, new_sid, displayed_revision)
        choices, val = _build_history_choices(new_sid, workspace_id)
        yield (
            new_msgs,
            new_msgs,
            new_arts,
            "error",
            f"Error: {e}",
            new_sid,
            res_b,
            None,
            None,
            gr.update(),
            gr.update(choices=choices, value=val),
        )
    finally:
        await gen.aclose()


def _clear_state(msg: str, workspace_id: str = DEFAULT_WORKSPACE_ID):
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
        [],
    )


def _fork_session(
    current_msgs: list[dict],
    current_artifacts: list[dict],
    workspace_id: str,
    source_sid: str | None = None,
):
    fork_sid = None
    if source_sid:
        try:
            if (
                not isinstance(current_msgs, ConversationMessages)
                or current_msgs.session_id != source_sid
                or current_msgs.revision is None
            ):
                raise RuntimeError("Reload a resumable conversation before forking.")
            fork_sid = session_command(
                "fork", source_sid, "--workspace", workspace_id, "--revision", current_msgs.revision
            )["id"]
            loaded = _load_session_into_state(fork_sid, workspace_id, source_sid)
            if loaded[2] != fork_sid:
                raise RuntimeError(loaded[4])
            current_msgs, current_artifacts = loaded[0], loaded[1]
        except (RuntimeError, OSError, ValueError) as error:
            raise gr.Error(f"Fork failed; source conversation preserved: {error}") from error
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
        current_msgs,
    )


def _rename_chat(sid: str | None, title: str, workspace_id: str):
    if not sid:
        raise gr.Error("Select a saved conversation to rename.")
    cleaned = (title or "").strip()
    if not cleaned:
        raise gr.Error("Title must contain 1–200 characters")
    try:
        session_command("rename", sid, cleaned, "--workspace", workspace_id)
    except (RuntimeError, OSError, ValueError) as error:
        raise gr.Error(str(error)) from error
    choices, value = _build_history_choices(sid, workspace_id)
    return gr.update(choices=choices, value=value), gr.update(value=""), "idle", "Renamed."


def _delete_chat(sid: str | None, workspace_id: str):
    if not sid:
        raise gr.Error("Select a saved conversation to delete.")
    try:
        session_command("delete", sid, "--workspace", workspace_id)
    except (RuntimeError, OSError, ValueError) as error:
        raise gr.Error(str(error)) from error
    history_choices, _ = _build_history_choices(None, workspace_id)
    deleted_choices, _ = _build_deleted_choices(workspace_id)
    deleted_value = sid if any(choice[1] == sid for choice in deleted_choices) else None
    return (
        [],
        None,
        [],
        "idle",
        "Conversation deleted. Restore it anytime from Deleted conversations.",
        None,
        None,
        None,
        gr.update(value={"text": "", "files": []}),
        gr.update(choices=history_choices, value=None),
        [],
        gr.update(choices=deleted_choices, value=deleted_value),
    )


def _restore_chat(
    deleted_sid: str | None,
    workspace_id: str,
    current_sid: str | None = None,
):
    if not deleted_sid:
        raise gr.Error("Select a deleted conversation to restore.")
    try:
        session_command("restore", deleted_sid, "--workspace", workspace_id)
    except (RuntimeError, OSError, ValueError) as error:
        raise gr.Error(str(error)) from error
    history_choices, history_val = _build_history_choices(current_sid, workspace_id)
    deleted_choices, _ = _build_deleted_choices(workspace_id)
    return (
        gr.update(choices=history_choices, value=history_val),
        gr.update(choices=deleted_choices, value=None),
        "idle",
        "Conversation restored.",
    )


def _switch_workspace(target_workspace_id: str | None, current_workspace_id: str):
    if target_workspace_id == current_workspace_id:
        return (gr.skip(),) * 14
    workspaces = _read_workspaces()
    if not target_workspace_id or target_workspace_id not in workspaces:
        return (
            gr.skip(),
            gr.skip(),
            gr.skip(),
            "error",
            "Workspace not found; previous selection preserved.",
            gr.skip(),
            gr.skip(),
            gr.skip(),
            gr.skip(),
            gr.skip(),
            gr.skip(),
            gr.skip(),
            gr.update(choices=_workspace_choices(), value=current_workspace_id),
            gr.skip(),
        )
    cleared = _clear_state("Workspace ready.", target_workspace_id)
    deleted_choices, _ = _build_deleted_choices(target_workspace_id)
    return (
        *cleared,
        gr.update(choices=deleted_choices, value=None),
        gr.skip(),
        target_workspace_id,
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
    return gr.update(choices=_workspace_choices(), value=DEFAULT_WORKSPACE_ID)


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
    active_workspace_id = gr.State(DEFAULT_WORKSPACE_ID)

    with gr.Sidebar(width=280, position="left", open=True, elem_id="sidebar"):
        gr.Markdown("## A.L.F.R.E.D.", elem_id="brand")
        new_session_btn = gr.Button(
            "New Chat",
            elem_id="new_session_btn",
            elem_classes=["w-100"],
        )
        workspace_selector = gr.Dropdown(
            choices=_workspace_choices(),
            value=DEFAULT_WORKSPACE_ID,
            label="Workspace",
            elem_classes=["agent-settings-card"],
        )
        with gr.Accordion("Manage workspace", open=False):
            workspace_title = gr.Textbox(label="Workspace name")
            rename_workspace_btn = gr.Button("Rename workspace")
            delete_workspace_btn = gr.Button("Delete empty workspace")
        with gr.Accordion("Manage conversation", open=False):
            conversation_title = gr.Textbox(label="Conversation title")
            rename_chat_btn = gr.Button("Rename conversation")
            delete_chat_btn = gr.Button("Delete conversation")
            deleted_history_dropdown = gr.Dropdown(
                choices=[],
                value=None,
                label="Deleted conversations",
                interactive=True,
            )
            restore_chat_btn = gr.Button("Restore conversation")
        gr.Markdown("### History", elem_classes=["sidebar-section-title"])
        history_radio = gr.Radio(
            label="Session history",
            show_label=False,
            choices=[],
            interactive=True,
            elem_classes=["history-radio"],
        )
        artifacts_html = gr.HTML(elem_classes=["artifacts-panel"])
        with gr.Accordion(
            "⚙ Settings",
            open=False,
            elem_id="settings-accordion",
        ):
            cwd = gr.Textbox(
                label="Working Directory (optional)",
                placeholder="/path/to/repo",
                elem_classes=["agent-settings-card"],
            )
            fs_backend = gr.Dropdown(
                choices=["auto", "alfred-cli"],
                value="auto",
                label="Agent Backend",
                elem_classes=["agent-settings-card"],
            )
            with gr.Row(elem_classes=["workspace-create-row"]):
                workspace_name = gr.Textbox(
                    placeholder="New workspace",
                    show_label=False,
                    container=False,
                    min_width=0,
                    elem_classes=["workspace-name-input"],
                )
                create_workspace_btn = gr.Button(
                    "+",
                    size="sm",
                    scale=0,
                    elem_id="create_workspace_btn",
                    min_width=36,
                )
            clear_btn = gr.Button(
                "Reset transcript",
                elem_classes=["btn-secondary-custom", "w-100"],
            )

    with gr.Column(elem_id="main-chat"):
        with gr.Row(elem_classes=["header-row"]):
            gr.Markdown("# Alfred", elem_classes=["header-title"])

        with gr.Column(elem_classes=["chat-center-wrapper"]):
            placeholder = (
                "**Alfred Standing By.**\n\n"
                "Greetings. I am Alfred, your Algorithmic Life-form Feigning "
                "Real Emotional Depth.\n\n"
                "Provide a prompt to begin."
            )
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

            with gr.Accordion("Full tool trace", open=False):
                inspect_trace_btn = gr.Button("Refresh full trace")
                trace_code = gr.Code(
                    language="json", label="Exact recorded payloads", interactive=False
                )
                trace_download = gr.DownloadButton("Download full trace")

            status_html = gr.HTML(
                value="",
                elem_classes=["status-slot"],
            )

            with gr.Accordion(
                "🎤 Voice input",
                open=False,
                elem_classes=["voice-accordion"],
            ):
                with gr.Row(elem_classes=["voice-row"]):
                    audio_upload = gr.UploadButton(
                        "Upload audio",
                        file_types=["audio"],
                        elem_classes=["toolbar-file-upload"],
                    )
                    voice_audio = gr.Audio(
                        sources=["microphone"],
                        type="filepath",
                        label="Record",
                        show_label=True,
                        elem_classes=["voice-audio"],
                    )
                    pending_html = gr.HTML(elem_classes=["pending-upload"])

            with gr.Row(elem_classes=["toolbar-row"]):
                stop_btn = gr.Button("Stop", scale=0)
                fork_btn = gr.Button("Fork", scale=0, elem_classes=["btn-secondary-custom"])

            clarification_id = gr.State(None)
            with gr.Group(visible=False) as clarification_panel:
                clarification_text = gr.Markdown()
                clarification_choice = gr.Radio(label="Choose an answer", choices=[])
                clarification_custom = gr.Textbox(label="Or write your own answer")
                with gr.Row():
                    clarification_submit = gr.Button("Submit answer")
                    clarification_cancel = gr.Button("Cancel question")

            prompt = gr.MultimodalTextbox(
                placeholder="Message Alfred...",
                file_types=["image"],
                sources=["upload"],
                lines=1,
                max_lines=7,
                show_label=False,
                autofocus=True,
                elem_id="input-container",
                submit_btn=True,
            )

    inspect_trace_btn.click(
        _inspect_trace,
        inputs=[session_id, active_workspace_id],
        outputs=[trace_code, trace_download],
        api_visibility="private",
    )

    rename_chat_btn.click(
        _rename_chat,
        inputs=[session_id, conversation_title, workspace_selector],
        outputs=[history_radio, conversation_title, status, status_detail],
        api_visibility="private",
    )
    delete_chat_btn.click(
        _delete_chat,
        inputs=[session_id, workspace_selector],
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
            chatbot,
            deleted_history_dropdown,
        ],
        api_visibility="private",
    )
    restore_chat_btn.click(
        _restore_chat,
        inputs=[deleted_history_dropdown, workspace_selector, session_id],
        outputs=[history_radio, deleted_history_dropdown, status, status_detail],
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
        api_visibility="private",
    )
    pending_image_name.change(
        _render_pending,
        inputs=[pending_image_name],
        outputs=[pending_html],
        api_visibility="private",
    )

    def _refresh_history(sid, workspace_id):
        choices, val = _build_history_choices(sid, workspace_id)
        deleted_choices, _ = _build_deleted_choices(workspace_id)
        return gr.update(choices=choices, value=val), gr.update(choices=deleted_choices)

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
        _switch_workspace,
        inputs=[workspace_selector, active_workspace_id],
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
            chatbot,
            deleted_history_dropdown,
            workspace_selector,
            active_workspace_id,
        ],
        api_visibility="private",
    )

    # New / Clear
    new_session_btn.click(
        lambda workspace_id: _clear_state("Session ready.", workspace_id),
        inputs=[workspace_selector],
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
            chatbot,
        ],
        api_visibility="private",
    )
    clear_btn.click(
        lambda workspace_id: _clear_state("Workbench cleared.", workspace_id),
        inputs=[workspace_selector],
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
            chatbot,
        ],
        api_visibility="private",
    )
    fork_btn.click(
        _fork_session,
        inputs=[messages, artifacts, workspace_selector, session_id],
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
            chatbot,
        ],
        api_visibility="private",
    )

    # History load (user selection only; failed loads revert history_radio without looping)
    history_radio.input(
        _select_history,
        inputs=[history_radio, workspace_selector, session_id],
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
            cwd,
        ],
        api_visibility="private",
    )

    # Audio file upload -> transcribe to prompt
    audio_upload.upload(
        _transcribe_and_fill,
        inputs=[audio_upload, prompt],
        outputs=[prompt, status, status_detail],
        api_visibility="private",
    )

    # Microphone recording -> transcribe to prompt
    voice_audio.stop_recording(
        _transcribe_and_fill,
        inputs=[voice_audio, prompt],
        outputs=[prompt, status, status_detail],
        api_visibility="private",
    )

    def _stop_run(sid):
        if cancel_run(sid):
            return "cancelling", "Stopping Alfred…"
        return gr.skip(), gr.skip()

    stop_btn.click(
        _stop_run,
        inputs=[session_id],
        outputs=[status, status_detail],
        queue=False,
        api_visibility="private",
    )
    prompt.stop(
        _stop_run,
        inputs=[session_id],
        outputs=[status, status_detail],
        queue=False,
        api_visibility="private",
    )

    # Send (MultimodalTextbox has its own submit/stop button)
    prompt.submit(
        _handle_send_stream,
        inputs=[
            prompt,
            messages,
            pending_image,
            cwd,
            fs_backend,
            artifacts,
            session_id,
            resolved_backend,
            workspace_selector,
        ],
        outputs=[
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
        ],
        api_visibility="private",
    )

    def _navigation_state(value):
        enabled = value not in {"running", "waiting", "cancelling"}
        return tuple(gr.update(interactive=enabled) for _ in range(11))

    status.change(
        _navigation_state,
        inputs=[status],
        outputs=[
            workspace_selector,
            history_radio,
            new_session_btn,
            clear_btn,
            fork_btn,
            create_workspace_btn,
            prompt,
            rename_chat_btn,
            delete_chat_btn,
            restore_chat_btn,
            deleted_history_dropdown,
        ],
        api_visibility="private",
    )

    # Keep chatbot in sync with messages state
    messages.change(
        lambda m: m,
        inputs=[messages],
        outputs=[chatbot],
        api_visibility="private",
    )

    # Keep the visible status banner in sync with run state
    status.change(
        _render_status,
        inputs=[status, status_detail],
        outputs=[status_html],
        api_visibility="private",
    )
    status_detail.change(
        _render_status,
        inputs=[status, status_detail],
        outputs=[status_html],
        api_visibility="private",
    )

    # After any major action that may create new sessions, refresh history choices
    for ev in (status, session_id):
        ev.change(
            _refresh_history,
            inputs=[session_id, workspace_selector],
            outputs=[history_radio, deleted_history_dropdown],
            api_visibility="private",
        )

    # Initial history load
    demo.load(
        _refresh_history,
        inputs=[session_id, workspace_selector],
        outputs=[history_radio, deleted_history_dropdown],
        api_visibility="private",
    )


app = demo

# Alfred is dark-first. Gradio selects light/dark from the system preference or
# the documented `__theme` query parameter, so set that parameter once on load.
# This avoids hardcoding a palette and keeps native theme variables authoritative.
_FORCE_DARK_HEAD = """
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

if __name__ == "__main__":
    demo.launch(
        server_port=8501,
        theme=gr.themes.Monochrome(),
        css=Path(__file__).parent.joinpath("style.css").read_text(),
        head=_FORCE_DARK_HEAD,
        footer_links=[],
    )
