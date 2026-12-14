"""Gradio submission tests."""

import base64


def test_decode_voice_audio_data():
    from app.attachments import decode_voice_audio_data

    sample = b"fake audio bytes"
    b64 = base64.b64encode(sample).decode()
    payload = {"mimeType": "audio/webm", "data": b64}
    audio_bytes, filename = decode_voice_audio_data(payload)
    assert audio_bytes == sample
    assert filename == "voice.webm"


def test_decode_voice_audio_data_default_mime():
    from app.attachments import decode_voice_audio_data

    b64 = base64.b64encode(b"test").decode()
    payload = {"data": b64}
    audio_bytes, filename = decode_voice_audio_data(payload)
    assert audio_bytes == b"test"
    assert filename == "voice.webm"


def test_tool_events_render_as_activity_messages():
    from app.transcript import tool_event_message

    request = tool_event_message(
        {
            "type": "tool_request",
            "name": "Bash",
            "arguments": {"command": "ls -la"},
        },
        "request",
    )
    assert request["kind"] == "tool"
    assert request["status"] == "running"
    assert "Bash" in request["content"]
    assert "ls -la" in request["content"]

    failure = tool_event_message(
        {
            "type": "tool_result",
            "name": "Bash",
            "output": "permission denied",
            "is_error": True,
        },
        "result",
    )
    assert failure["status"] == "error"
    assert "permission denied" in failure["content"]


def test_assistant_delta_starts_new_message_after_tool_activity():
    from app.transcript import append_assistant_delta, tool_event_message

    messages = [{"role": "user", "content": "hello"}]
    messages = append_assistant_delta(messages, "thinking")
    messages.append(
        tool_event_message(
            {"type": "tool_request", "name": "Read", "arguments": {"path": "x"}},
            "request",
        )
    )
    messages = append_assistant_delta(messages, "done")

    assert [message["role"] for message in messages] == [
        "user",
        "assistant",
        "assistant",
        "assistant",
    ]
    assert messages[1]["content"] == "thinking"
    assert messages[2]["kind"] == "tool"
    assert messages[3]["content"] == "done"


async def test_send_forwards_image_attachment_to_agent(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.submission import _handle_send_stream

    image = tmp_path / "diagram.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    captured = {}

    async def fake_stream(prompt, **kwargs):
        captured["prompt"] = prompt
        captured.update(kwargs)
        yield {"type": "meta", "session_id": "s-image", "backend": "alfred-cli"}
        yield {"type": "done", "result": "completed"}

    monkeypatch.setattr("app.submission.stream_filesystem_agent", fake_stream)

    payload = {"text": "Describe this", "files": [str(image)]}
    outputs = [
        item
        async for item in _handle_send_stream(
            payload,
            [],
            None,
            None,
            "auto",
            [],
            None,
            None,
            "general",
        )
    ]

    assert captured["images"] == [
        {
            "media_type": "image/png",
            "data": "iVBORw0KGgpmYWtl",
        }
    ]
    assert outputs[-1][3] == "done"


async def test_send_rejects_unreadable_attachment(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.submission import _handle_send_stream

    monkeypatch.setattr(
        "app.submission.stream_filesystem_agent",
        lambda *args, **kwargs: None,
    )

    payload = {"text": "Describe this", "files": [str(tmp_path / "missing.png")]}
    outputs = [
        item
        async for item in _handle_send_stream(
            payload,
            [],
            None,
            None,
            "auto",
            [],
            None,
            None,
            "general",
        )
    ]

    assert outputs[-1][3] == "error"
    assert "attachment" in outputs[-1][4].lower()


async def test_send_rejects_mixed_valid_and_invalid_attachments(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.submission import _handle_send_stream

    image = tmp_path / "good.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    called = False

    async def fake_stream(prompt, **kwargs):
        nonlocal called
        called = True
        yield {"type": "done", "result": "completed"}

    monkeypatch.setattr("app.submission.stream_filesystem_agent", fake_stream)
    payload = {
        "text": "Describe these",
        "files": [str(image), str(tmp_path / "missing.png")],
    }

    outputs = [
        item
        async for item in _handle_send_stream(
            payload,
            [],
            None,
            None,
            "auto",
            [],
            None,
            None,
            "general",
        )
    ]

    assert outputs[-1][3] == "error"
    assert "attachments" in outputs[-1][4].lower()
    assert called is False


async def test_voice_prompt_change_auto_transcribes_and_sends(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.submission import _handle_voice_prompt_change

    audio = tmp_path / "clip.webm"
    audio.write_bytes(b"fake-webm")
    image = tmp_path / "photo.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nfake")

    async def fake_transcribe(entries):
        assert entries == [str(audio)]
        return "describe this photo", None

    captured = {}

    async def fake_stream(prompt, **kwargs):
        captured["prompt"] = prompt
        captured.update(kwargs)
        yield {"type": "meta", "session_id": "s-voice", "backend": "alfred-cli"}
        yield {"type": "delta", "text": "Looks great!"}
        yield {"type": "done", "result": "completed"}

    monkeypatch.setattr("app.submission._transcribe_audio_entries", fake_transcribe)
    monkeypatch.setattr("app.submission.stream_filesystem_agent", fake_stream)

    # Plain text without audio yields skip updates so Gradio does not overwrite outputs with None
    import gradio as gr

    from app.submission import _SEND_OUTPUT_COUNT

    noop = [
        item
        async for item in _handle_voice_prompt_change(
            {"text": "just typing", "files": []},
            [],
            None,
            None,
            "auto",
            [],
            None,
            None,
            "general",
        )
    ]
    assert noop == [tuple(gr.skip() for _ in range(_SEND_OUTPUT_COUNT))]

    outputs = [
        item
        async for item in _handle_voice_prompt_change(
            {"text": "Please", "files": [str(image), str(audio)]},
            [],
            None,
            None,
            "auto",
            [],
            None,
            None,
            "general",
        )
    ]

    assert outputs[0][3] == "running"
    assert "transcribing" in outputs[0][4].lower()
    assert captured["prompt"] == "Please describe this photo"
    assert len(captured["images"]) == 1
    assert outputs[-1][3] == "done"


async def test_voice_prompt_change_preserves_draft_on_error(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.submission import _handle_voice_prompt_change

    audio = tmp_path / "clip.wav"
    audio.write_bytes(b"fake-wav")

    async def fake_transcribe(entries):
        return "", "whisper backend offline"

    monkeypatch.setattr("app.submission._transcribe_audio_entries", fake_transcribe)

    outputs = [
        item
        async for item in _handle_voice_prompt_change(
            {"text": "keep draft", "files": [str(audio)]},
            [],
            None,
            None,
            "auto",
            [],
            None,
            None,
            "general",
        )
    ]

    assert outputs[-1][3] == "error"
    assert "whisper backend offline" in outputs[-1][4]
    assert outputs[-1][9]["value"] == {"text": "keep draft", "files": []}


async def test_prompt_change_without_audio_preserves_composer_and_allows_submit(
    tmp_path, monkeypatch
):
    """Exercise Gradio's real process_api generator loop for prompt.change + prompt.submit."""
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from gradio.state_holder import SessionState

    from app.app import demo
    from app.submission import _SEND_OUTPUT_COUNT

    voice_fn = next(
        fn
        for fn in demo.fns.values()
        if fn.fn and getattr(fn.fn, "__name__", "") == "_handle_voice_prompt_change"
    )
    submit_fn = next(
        fn
        for fn in demo.fns.values()
        if fn.fn and getattr(fn.fn, "__name__", "") == "_handle_send_stream"
    )
    assert len(voice_fn.outputs) == _SEND_OUTPUT_COUNT
    assert len(submit_fn.outputs) == _SEND_OUTPUT_COUNT

    state = SessionState(demo)
    existing_messages = [{"role": "user", "content": "Prior turn"}]
    state[voice_fn.outputs[0]._id] = existing_messages  # messages
    state[voice_fn.outputs[3]._id] = "done"  # status
    state[voice_fn.outputs[4]._id] = "Ready."  # status_detail
    state[voice_fn.outputs[5]._id] = "session-existing"  # session_id

    async def run_generator_fn(block_fn, inputs, *, event_id: str):
        results = []
        iterator = None
        while True:
            result = await demo.process_api(
                block_fn=block_fn,
                inputs=inputs if iterator is None else [],
                state=state,
                iterator=iterator,
                session_hash="test-session",
                event_id=event_id,
            )
            results.append(result)
            iterator = result["iterator"]
            if not result["is_generating"]:
                break
        return results

    image = tmp_path / "note.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nfake")

    for idx, prompt_payload in enumerate(
        [
            {"text": "Hello Alfred", "files": []},
            {
                "text": "Hello Alfred!",
                "files": [{"path": str(image), "meta": {"_type": "gradio.FileData"}}],
            },
        ]
    ):
        chunks = await run_generator_fn(
            voice_fn,
            [prompt_payload, None, None, "", "auto", None, None, None, "general"],
            event_id=f"change-{idx}",
        )
        assert len(chunks) == 2
        assert chunks[0]["is_generating"] is True
        assert chunks[1]["is_generating"] is False
        for chunk in chunks:
            for out_idx, block in enumerate(voice_fn.outputs):
                if not block.stateful:
                    assert chunk["data"][out_idx] == {"__type__": "update"}

        # Existing session state must not be wiped to None by typing/pausing.
        assert state[voice_fn.outputs[0]._id] == existing_messages
        assert state[voice_fn.outputs[3]._id] == "done"
        assert state[voice_fn.outputs[4]._id] == "Ready."
        assert state[voice_fn.outputs[5]._id] == "session-existing"

    captured_prompts = []

    async def fake_stream(prompt, **kwargs):
        captured_prompts.append(prompt)
        yield {"type": "meta", "session_id": "session-existing", "backend": "alfred-cli"}
        yield {"type": "delta", "text": "Reply"}
        yield {"type": "done", "result": "completed"}

    monkeypatch.setattr("app.submission.stream_filesystem_agent", fake_stream)

    submit_chunks = await run_generator_fn(
        submit_fn,
        [
            {"text": "Hello Alfred!", "files": []},
            None,
            None,
            "",
            "auto",
            None,
            None,
            None,
            "general",
        ],
        event_id="submit-1",
    )
    assert captured_prompts == ["Hello Alfred!"]
    assert state[submit_fn.outputs[3]._id] == "done"
    assert state[submit_fn.outputs[0]._id][-2]["content"] == "Hello Alfred!"
    assert state[submit_fn.outputs[0]._id][-1]["content"] == "Reply"
    assert submit_chunks[-1]["is_generating"] is False


async def test_recoverable_tool_error_keeps_run_active_and_blocks_chat_switch(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    import gradio as gr
    import pytest

    from app.conversations import _clear_state, _fork_session
    from app.submission import _handle_send_stream

    async def fake_stream(prompt, **kwargs):
        yield {"type": "meta", "session_id": "s-tool-err", "backend": "alfred-cli"}
        yield {"type": "tool_request", "name": "Bash", "arguments": {"command": "false"}}
        yield {
            "type": "tool_result",
            "name": "Bash",
            "output": "exit status 1",
            "is_error": True,
        }
        yield {"type": "delta", "content": "Recovered after error."}
        yield {"type": "done", "result": "completed"}

    monkeypatch.setattr("app.submission.stream_filesystem_agent", fake_stream)

    outputs = [
        item
        async for item in _handle_send_stream(
            {"text": "Run check", "files": []},
            [],
            None,
            None,
            "auto",
            [],
            None,
            None,
            "general",
        )
    ]

    # Yield 0: initial running; 1: meta; 2: tool_request; 3: tool_result (is_error=True)
    tool_err_yield = outputs[3]
    assert tool_err_yield[3] == "running"
    assert "bash failed" in tool_err_yield[4].lower()
    tool_msg = tool_err_yield[0][-1]
    assert tool_msg["kind"] == "tool"
    assert tool_msg["status"] == "error"
    assert "exit status 1" in tool_msg["content"]

    # Terminal yield completes cleanly with recovered text preserved alongside the tool error.
    assert outputs[-1][3] == "done"
    assert outputs[-1][0][-1]["content"] == "Recovered after error."

    # Navigation guards refuse clearing or forking while a run is active.
    with pytest.raises(gr.Error, match="still running"):
        _clear_state("Session ready.", "general", "s-tool-err", "running")
    with pytest.raises(gr.Error, match="still running"):
        _fork_session([], [], "general", "s-tool-err", "running")


async def test_streaming_avoids_progress_flash_duplicate_sync_and_per_token_churn(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    import gradio as gr

    from app.app import demo
    from app.submission import _handle_send_stream

    submit_fn = next(
        fn
        for fn in demo.fns.values()
        if fn.fn and getattr(fn.fn, "__name__", "") == "_handle_send_stream"
    )
    assert submit_fn.show_progress == "hidden"

    by_elem_id = {comp.get("props", {}).get("elem_id"): comp for comp in demo.config["components"]}
    chatbot_id = by_elem_id["chatbot"]["id"]
    messages_state_id = submit_fn.outputs[0]._id
    duplicate_sync = [
        dep
        for dep in demo.config["dependencies"]
        if dep["inputs"] == [messages_state_id]
        and dep["outputs"] == [chatbot_id]
        and any(t[0] == messages_state_id and t[1] == "change" for t in dep["targets"])
    ]
    assert duplicate_sync == []

    history_calls = 0

    def counting_history(*args, **kwargs):
        nonlocal history_calls
        history_calls += 1
        return [], None

    monkeypatch.setattr("app.submission._build_history_choices", counting_history)

    async def fake_stream(prompt, **kwargs):
        yield {"type": "meta", "session_id": "s-smooth", "backend": "alfred-cli"}
        for idx in range(20):
            yield {"type": "delta", "content": f"tok{idx} "}
        yield {"type": "done", "result": "completed"}

    monkeypatch.setattr("app.submission.stream_filesystem_agent", fake_stream)

    outputs = [
        item
        async for item in _handle_send_stream(
            {"text": "Stream smoothly", "files": []},
            [],
            None,
            None,
            "auto",
            [],
            None,
            None,
            "general",
        )
    ]

    # Yield 0: initial user message; 1: meta; 2: first delta (coalesces rapid burst); -1: done
    assert len(outputs) < 10
    delta_yield = outputs[2]
    skip = gr.skip()
    assert delta_yield[0] == skip  # messages state skipped during delta
    assert delta_yield[1][-1]["content"].startswith("tok0 ")
    assert all(delta_yield[idx] == skip for idx in range(2, len(delta_yield)))
    # History should only refresh on initial submit, meta, and done (never per token).
    assert history_calls == 3

    expected_text = "".join(f"tok{idx} " for idx in range(20))
    assert outputs[-1][3] == "done"
    assert outputs[-1][0][-1]["content"] == expected_text
    assert outputs[-1][1][-1]["content"] == expected_text


async def test_silent_agent_keeps_stop_available_and_releases_run_before_error(
    tmp_path, monkeypatch
):
    import asyncio

    import gradio as gr

    from app.submission import _handle_send_stream

    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setattr("app.submission._RUN_HEARTBEAT_INTERVAL", 0.01)
    received_session = None
    ready = asyncio.Event()
    disconnected = asyncio.Event()
    cleaned_up = False

    async def fake_stream(prompt, *, session_id, **kwargs):
        nonlocal received_session, cleaned_up
        received_session = session_id
        ready.set()
        try:
            await disconnected.wait()
            yield {"type": "error", "message": "ACP connection closed"}
        finally:
            cleaned_up = True

    monkeypatch.setattr("app.submission.stream_filesystem_agent", fake_stream)
    stream = _handle_send_stream("hello", [], None, None, "auto", [], None, None, "general")
    try:
        initial = await anext(stream)
        sid = initial[5]
        assert sid and initial[3] == "running"
        assert initial[9]["stop_btn"] is True
        assert initial[9]["submit_btn"] is False
        await ready.wait()
        assert received_session == sid

        heartbeat = await anext(stream)
        assert "elapsed" in heartbeat[4]
        assert all(value == gr.skip() for index, value in enumerate(heartbeat) if index != 4)

        disconnected.set()
        terminal = await anext(stream)
        assert cleaned_up
        assert terminal[3:6] == ("error", "ACP connection closed", sid)
        assert terminal[9]["interactive"] is True
        assert terminal[9]["submit_btn"] is True
        assert terminal[9]["stop_btn"] is False
    finally:
        await stream.aclose()


async def test_send_stages_text_and_generic_files_into_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path / "runtime"))
    from app.submission import _handle_send_stream

    workspace_cwd = tmp_path / "workspace"
    workspace_cwd.mkdir()

    upload_dir = tmp_path / "gradio-uploads"
    upload_dir.mkdir()
    pasted_txt = upload_dir / "pasted.txt"
    pasted_body = "Long pasted text block\n" * 60
    pasted_txt.write_text(pasted_body, encoding="utf-8")

    png_file = upload_dir / "diagram.png"
    png_file.write_bytes(b"\x89PNG\r\n\x1a\nfake")

    captured: list[dict] = []

    async def fake_stream(prompt, **kwargs):
        captured.append({"prompt": prompt, **kwargs})
        yield {"type": "meta", "session_id": "s-text-upload", "backend": "alfred-cli"}
        yield {"type": "done", "result": "completed"}

    monkeypatch.setattr("app.submission.stream_filesystem_agent", fake_stream)

    # 1. File-only submit (e.g. >1000-char paste converted to text/plain file with empty textbox)
    outputs = [
        item
        async for item in _handle_send_stream(
            {
                "text": "",
                "files": [
                    {
                        "path": str(pasted_txt),
                        "orig_name": "../../pasted.txt",
                        "mime_type": "text/plain",
                    }
                ],
            },
            [],
            None,
            str(workspace_cwd),
            "auto",
            [],
            None,
            None,
            "general",
        )
    ]

    assert outputs[-1][3] == "done"
    assert len(captured) == 1
    assert captured[0]["images"] is None
    assert "text/plain" in captured[0]["prompt"]
    staged_matches = list((workspace_cwd / "alfred-attachments").rglob("pasted.txt"))
    assert len(staged_matches) == 1
    staged_path = staged_matches[0]
    assert staged_path.read_text(encoding="utf-8") == pasted_body
    assert str(staged_path) in captured[0]["prompt"]
    assert "pasted.txt" in outputs[-1][0][0]["content"]

    # 2. Mixed image + text file routes image via ACP images and stages text file into workspace
    outputs2 = [
        item
        async for item in _handle_send_stream(
            {
                "text": "Compare these",
                "files": [
                    str(png_file),
                    {"path": str(pasted_txt), "orig_name": "notes.txt", "mime_type": "text/plain"},
                ],
            },
            [],
            None,
            str(workspace_cwd),
            "auto",
            [],
            None,
            None,
            "general",
        )
    ]

    assert outputs2[-1][3] == "done"
    assert len(captured) == 2
    assert len(captured[1]["images"]) == 1
    assert captured[1]["images"][0]["media_type"] == "image/png"
    staged_notes = list((workspace_cwd / "alfred-attachments").rglob("notes.txt"))
    assert len(staged_notes) == 1
    assert str(staged_notes[0]) in captured[1]["prompt"]
    assert "Compare these" in captured[1]["prompt"]


async def test_stopping_second_turn_before_assistant_delta_keeps_first_reply_done(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path))
    from app.submission import _handle_send_stream

    turns = iter(
        [
            [
                {"type": "meta", "session_id": "s-two-turn", "backend": "alfred-cli"},
                {"type": "delta", "content": "First reply"},
                {"type": "done", "result": "completed"},
            ],
            [
                {"type": "meta", "session_id": "s-two-turn", "backend": "alfred-cli"},
                {"type": "done", "result": "cancelled"},
            ],
        ]
    )

    async def fake_stream(prompt, **kwargs):
        for item in next(turns):
            yield item

    monkeypatch.setattr("app.submission.stream_filesystem_agent", fake_stream)

    turn1 = [
        item
        async for item in _handle_send_stream(
            "First question",
            [],
            None,
            None,
            "auto",
            [],
            None,
            None,
            "general",
        )
    ]
    turn1_msgs = turn1[-1][0]
    turn1_sid = turn1[-1][5]
    assert turn1[-1][3] == "done"
    assert turn1_msgs == [
        {"role": "user", "content": "First question"},
        {"role": "assistant", "content": "First reply", "status": "done"},
    ]

    turn2 = [
        item
        async for item in _handle_send_stream(
            "Second question",
            turn1_msgs,
            None,
            None,
            "auto",
            [],
            turn1_sid,
            "alfred-cli",
            "general",
        )
    ]
    turn2_msgs = turn2[-1][0]
    assert turn2[-1][3] == "cancelled"
    assert turn2_msgs == [
        {"role": "user", "content": "First question"},
        {"role": "assistant", "content": "First reply", "status": "done"},
        {"role": "user", "content": "Second question"},
    ]
