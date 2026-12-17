"""Discover, load, filter, sort, and format saved Alfred sessions."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.transcript import (
    merge_backend_and_local_messages,
    render_backend_messages,
    replay_local_messages,
)
from app.workspaces import DEFAULT_WORKSPACE_ID


def short_label(value: str, limit: int = 40) -> str:
    return (value[:limit] + "...") if len(value) > limit else value


def parse_session_timestamp(value: str) -> datetime | None:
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


def format_session_timestamp(value: str) -> str:
    parsed = parse_session_timestamp(value)
    if parsed is None:
        return value
    return parsed.strftime("%d %b %Y, %H:%M UTC")


def is_valid_session_id(sid: str) -> bool:
    return all(char.isascii() and (char.isalnum() or char in "-_") for char in sid)


def read_ndjson(path: Path) -> list[dict]:
    records: list[dict] = []
    try:
        for line in path.read_text().splitlines():
            if line.strip():
                records.append(json.loads(line))
    except (OSError, ValueError):
        # Keep records read before an incomplete line in an active run.
        pass
    return records


def read_local_sessions(root: Path) -> list[dict]:
    if not root.exists():
        return []
    sessions: list[dict] = []
    for directory in sorted(root.iterdir(), key=lambda item: item.name, reverse=True):
        req = directory / "request.json"
        if not directory.is_dir() or not req.exists():
            continue
        try:
            data = json.loads(req.read_text())
        except Exception:
            continue
        sessions.append(
            {
                "id": directory.name,
                "prompt": data.get("prompt", ""),
                "timestamp": directory.name.split("-")[0],
            }
        )
    return sessions


def merge_backend_sessions(
    local_sessions: list[dict],
    backend_sessions: list[dict],
    *,
    include_deleted: bool = False,
    deleted_only: bool = False,
) -> list[dict]:
    if deleted_only:
        return [item for item in backend_sessions if item.get("deleted")]

    hidden_ids = {item["id"] for item in backend_sessions if item.get("deleted")}
    sessions = (
        list(local_sessions)
        if include_deleted
        else [item for item in local_sessions if item["id"] not in hidden_ids]
    )
    visible_backend = (
        backend_sessions
        if include_deleted
        else [item for item in backend_sessions if not item.get("deleted")]
    )
    by_id = {item["id"]: item for item in visible_backend}
    for item in sessions:
        backend_item = by_id.get(item["id"])
        if backend_item is None:
            continue
        item["prompt"] = backend_item.get("prompt") or item["prompt"]
        if backend_item.get("timestamp"):
            item["timestamp"] = backend_item["timestamp"]
    known_ids = {item["id"] for item in sessions}
    sessions.extend(item for item in visible_backend if item["id"] not in known_ids)
    return sessions


def sort_sessions(sessions: list[dict]) -> list[dict]:
    epoch_min = datetime.min.replace(tzinfo=UTC)
    return sorted(
        sessions,
        key=lambda item: (
            parse_session_timestamp(str(item.get("timestamp", ""))) or epoch_min,
            str(item.get("id", "")),
        ),
        reverse=True,
    )


def filter_sessions_by_workspace(
    sessions: list[dict],
    workspace_id: str,
    workspaces: dict[str, dict[str, Any]],
) -> list[dict]:
    known_sessions = {sid for item in workspaces.values() for sid in item.get("sessions", [])}
    allowed = set(workspaces.get(workspace_id, {}).get("sessions", []))
    if workspace_id == DEFAULT_WORKSPACE_ID:
        allowed.update(session["id"] for session in sessions if session["id"] not in known_sessions)
    return [session for session in sessions if session["id"] in allowed]


def format_history_choices(
    sessions: list[dict],
    sid: str | None,
) -> tuple[list[tuple[str, str]], str | None]:
    choices: list[tuple[str, str]] = []
    for session in sessions:
        raw_prompt = " ".join(str(session.get("prompt") or "").split())
        label = short_label(raw_prompt, 36) if raw_prompt else "Empty session"
        choices.append((label, session["id"]))
    value = sid if any(choice[1] == sid for choice in choices) else None
    return choices, value


def format_deleted_choices(sessions: list[dict]) -> tuple[list[tuple[str, str]], None]:
    choices: list[tuple[str, str]] = []
    for session in sessions:
        label = short_label(str(session.get("prompt") or "Empty session"), 40)
        ts = format_session_timestamp(str(session.get("timestamp") or ""))
        if ts:
            label = f"{label} ({ts})"
        choices.append((label, session["id"]))
    return choices, None


def load_session_transcript(
    session_dir: Path,
    backend_messages: list[dict] | None,
) -> tuple[list[dict], list[dict]] | None:
    if (session_dir / "messages.ndjson").exists():
        try:
            meta = json.loads((session_dir / "request.json").read_text())
        except (OSError, ValueError):
            meta = {}
        events = read_ndjson(session_dir / "events.ndjson")
        messages_list = read_ndjson(session_dir / "messages.ndjson")
        local_messages = replay_local_messages(session_dir, meta, events, messages_list)
        new_msgs = merge_backend_and_local_messages(backend_messages, local_messages)
        new_artifacts = [event for event in events if event.get("type") == "artifact"]
        return new_msgs, new_artifacts
    if backend_messages is not None:
        return render_backend_messages(backend_messages), []
    return None


def export_session_trace(
    session_dir: Path,
    sid: str,
    *,
    backend_payload: Any = None,
    backend_error: str | None = None,
) -> tuple[str, str]:
    events_path = session_dir / "events.ndjson"
    payload: dict[str, Any] = {"id": sid}
    if events_path.exists():
        # Preserve the original serialized lines as well as their decoded values.
        payload["raw_events_ndjson"] = events_path.read_text(encoding="utf-8")
    if backend_error is not None:
        payload["backend_error"] = backend_error
    elif backend_payload is not None:
        payload["backend"] = backend_payload
    raw = json.dumps(payload, indent=2, ensure_ascii=False)
    from scripts.sandbox import get_sandbox_config, upload_root

    export_dir = session_dir / "artifacts"
    if get_sandbox_config().enabled:
        from tempfile import mkdtemp

        export_dir = Path(mkdtemp(dir=upload_root()))
    export_dir.mkdir(parents=True, exist_ok=True)
    export_path = export_dir / "full-trace.json"
    export_path.write_text(raw, encoding="utf-8")
    return raw, str(export_path)
