"""Format and apply live ACP transcript events."""

import json
from typing import Any

_TOOL_PHASES = {"tool_request": "request", "tool_result": "result"}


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


def fence_block(value: str, language: str = "text") -> str:
    safe = value.replace("```", "'''")
    return f"```{language}\n{safe}\n```"


def truncate_text(value: str, limit: int) -> str:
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
        content = f"🔧 **{name}**\n\n{fence_block(truncate_text(arguments, 2000), 'json')}"
        return {
            "role": "assistant",
            "kind": "tool",
            "content": content,
            "status": "running",
        }

    is_error = str(event.get("is_error", "false")).lower() == "true"
    output = str(event.get("output", ""))
    marker = "❌" if is_error else "✅"
    content = f"{marker} **{name}**\n\n{fence_block(truncate_text(output, 4000))}"
    return {
        "role": "assistant",
        "kind": "tool",
        "content": content,
        "status": "error" if is_error else "done",
    }


def tool_messages_from_events(events: list[dict]) -> list[dict]:
    return [
        tool_event_message(event, phase)
        for event in events
        if (phase := _TOOL_PHASES.get(str(event.get("type") or ""))) is not None
    ]


def insert_tool_activity(messages: list[dict], tool_messages: list[dict]) -> list[dict]:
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
    if phase := _TOOL_PHASES.get(str(event_type or "")):
        return [*messages, tool_event_message(event, phase)]
    return messages
