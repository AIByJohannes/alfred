"""Manage per-conversation composer drafts."""

from typing import Any

from app.attachments import attachment_path, parse_prompt_payload

NEW_CHAT_DRAFT_KEY = "__new__"


def draft_key(sid: str | None) -> str:
    return sid or NEW_CHAT_DRAFT_KEY


def normalize_draft(payload: Any) -> dict[str, Any]:
    text, raw_files = parse_prompt_payload(payload)
    files: list[str] = []
    for entry in raw_files:
        path = attachment_path(entry)
        if path is not None and path.exists():
            files.append(str(path))
    return {"text": text, "files": files}


def store_draft(
    drafts: dict[str, dict[str, Any]] | None,
    sid: str | None,
    payload: Any,
) -> dict[str, dict[str, Any]]:
    updated = dict(drafts or {})
    normalized = normalize_draft(payload)
    key = draft_key(sid)
    if normalized["text"] or normalized["files"]:
        updated[key] = normalized
    else:
        updated.pop(key, None)
    return updated


def pop_draft(
    drafts: dict[str, dict[str, Any]],
    sid: str | None,
) -> dict[str, Any]:
    saved = drafts.pop(draft_key(sid), None)
    if not saved:
        return {"text": "", "files": []}
    return normalize_draft(saved)
