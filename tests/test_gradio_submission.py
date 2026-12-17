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
            [
                prompt_payload,
                None,
                None,
                "",
                "auto",
                None,
                None,
                None,
                "general",
                "z-ai/glm-5.3-flash",
            ],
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
            "z-ai/glm-5.3-flash",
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


async def test_question_before_tool_request_keeps_waiting_status_and_resumes_after_answer(
    tmp_path, monkeypatch
):
    """Regression: alfred acp emits `question` before `tool_request(ask_user)`."""
    import sys

    monkeypatch.setenv("ALFRED_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path / "runtime"))

    fake_cli = tmp_path / "fake-alfred"
    fake_cli.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "if len(sys.argv) < 2 or sys.argv[1] != 'acp':\n"
        "    sys.exit(1)\n"
        "for raw in sys.stdin:\n"
        "    line = raw.strip()\n"
        "    if not line:\n"
        "        continue\n"
        "    msg = json.loads(line)\n"
        "    t = msg.get('type')\n"
        "    if t == 'session.start':\n"
        "        print(json.dumps({'type': 'meta', 'session_id': msg['session_id'], "
        "'cwd': msg.get('cwd', '/tmp'), 'backend': 'alfred-cli', 'transport': 'acp', "
        "'version': '1'}), flush=True)\n"
        "    elif t == 'prompt.send':\n"
        "        print(json.dumps({'type': 'question', 'question_id': 'q-1', "
        "'question': 'Which city?', 'choices': []}), flush=True)\n"
        "        print(json.dumps({'type': 'tool_request', 'name': 'ask_user', "
        "'arguments': {'question': 'Which city?'}}), flush=True)\n"
        "    elif t == 'question.answer':\n"
        "        ans = msg.get('answer')\n"
        "        print(json.dumps({'type': 'tool_result', 'name': 'ask_user', "
        "'output': json.dumps({'question_id': msg['question_id'], 'cancelled': ans is None, "
        "'answer': ans}), 'is_error': False}), flush=True)\n"
        "        print(json.dumps({'type': 'delta', 'content': f'Weather in {ans}: sunny!'}), "
        "flush=True)\n"
        "        print(json.dumps({'type': 'done', 'result': 'completed'}), flush=True)\n"
        "    elif t == 'session.close':\n"
        "        break\n",
        encoding="utf-8",
    )
    fake_cli.chmod(0o755)
    monkeypatch.setenv("ALFRED_CLI_BIN", str(fake_cli))

    from app.submission import _handle_send_stream
    from app.workbench_handlers import answer_question_action, show_question

    stream = _handle_send_stream(
        "What is the weather?",
        [],
        None,
        str(tmp_path),
        "auto",
        [],
        "ask-user-order-test",
        None,
        "general",
    )

    seen_tool_request = False
    answered = False
    final_output = None

    async for update in stream:
        final_output = update
        msgs, _, _, status, detail, *_ = update
        if isinstance(msgs, list) and any(
            m.get("kind") == "tool" and "ask_user" in str(m.get("content", "")) for m in msgs
        ):
            if not answered:
                seen_tool_request = True
                assert status == "waiting"
                assert detail == "Alfred needs your answer."
                panel, q_text, choices_upd, custom_upd, qid = show_question(
                    "ask-user-order-test", status
                )
                assert panel["visible"] is True
                assert q_text == "Which city?"
                assert choices_upd["visible"] is False
                assert custom_upd["label"] == "Your answer"
                assert qid == "q-1"

                hide_panel = answer_question_action("ask-user-order-test", qid, None, "Berlin")
                assert hide_panel["visible"] is False
                answered = True

    assert seen_tool_request is True
    assert answered is True
    assert final_output is not None
    assert final_output[3] == "done"
    assert any(
        m.get("role") == "assistant" and "Weather in Berlin: sunny!" in str(m.get("content", ""))
        for m in final_output[0]
    )


def test_parallel_tool_events_do_not_clobber_pending_question(monkeypatch):
    from app.submission_state import StreamRunState, apply_non_delta_event

    state = StreamRunState(messages=[], artifacts=[], session_id="s-q", backend="alfred-cli")

    def noop_reg(_w: str, _s: str) -> None:
        pass

    def noop_hist(_s: str | None, _w: str | None):
        return [], None

    q_upd = apply_non_delta_event(
        state,
        {"type": "question", "question_id": "q1", "question": "Pick one", "choices": ["A", "B"]},
        "general",
        register_session=noop_reg,
        build_history=noop_hist,
    )
    assert q_upd is not None and q_upd[3] == "waiting"
    assert state.awaiting_question is True

    # Interleaved tool_request for ask_user and another tool result keep status="waiting"
    tr_upd = apply_non_delta_event(
        state,
        {"type": "tool_request", "name": "ask_user", "arguments": {"question": "Pick one"}},
        "general",
        register_session=noop_reg,
        build_history=noop_hist,
    )
    assert tr_upd is not None and tr_upd[3] == "waiting"
    assert tr_upd[4] == "Alfred needs your answer."

    other_res = apply_non_delta_event(
        state,
        {"type": "tool_result", "name": "Read", "output": "ok", "is_error": False},
        "general",
        register_session=noop_reg,
        build_history=noop_hist,
    )
    assert other_res is not None and other_res[3] == "waiting"
    assert state.awaiting_question is True

    with monkeypatch.context() as patch:
        patch.setattr("app.submission_state.pending_question", lambda sid: {"question_id": "q1"})
        duplicate = apply_non_delta_event(
            state,
            {
                "type": "tool_result",
                "name": "ask_user",
                "output": "Already pending",
                "is_error": True,
            },
            "general",
            register_session=noop_reg,
            build_history=noop_hist,
        )
        assert duplicate is not None and duplicate[3] == "waiting"

    # After the user answers, the tool result returns the UI to running.
    ask_res = apply_non_delta_event(
        state,
        {"type": "tool_result", "name": "ask_user", "output": '{"answer":"A"}', "is_error": False},
        "general",
        register_session=noop_reg,
        build_history=noop_hist,
    )
    assert ask_res is not None and ask_res[3] == "running"
    assert state.awaiting_question is False


def test_show_question_toggles_choices_and_custom_submit_is_wired(monkeypatch):
    from app.app import demo
    from app.workbench_handlers import show_question

    monkeypatch.setattr(
        "app.workbench_handlers.pending_question",
        lambda sid: (
            {"question_id": "q2", "question": "Choose?", "choices": ["One", "Two"]}
            if sid == "s-choices"
            else None
        ),
    )

    panel, text, choices_upd, custom_upd, qid = show_question("s-choices", "waiting")
    assert panel["visible"] is True
    assert text == "Choose?"
    assert choices_upd["visible"] is True
    assert choices_upd["choices"] == ["One", "Two"]
    assert custom_upd["label"] == "Or write your own answer"
    assert qid == "q2"

    answer_deps = [
        dep
        for dep in demo.config["dependencies"]
        if getattr(demo.fns[dep["id"]].fn, "__name__", "") == "answer_question_action"
    ]
    triggers = {trigger for dep in answer_deps for _, trigger in dep["targets"]}
    assert {"click", "submit"} <= triggers


async def test_selected_language_model_forwards_to_acp_session_start(tmp_path, monkeypatch):
    import sys

    monkeypatch.setenv("ALFRED_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path / "runtime"))

    fake_cli = tmp_path / "fake-model-alfred"
    fake_cli.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "if len(sys.argv) < 2 or sys.argv[1] != 'acp':\n"
        "    sys.exit(1)\n"
        "chosen_model = None\n"
        "for raw in sys.stdin:\n"
        "    msg = json.loads(raw)\n"
        "    t = msg.get('type')\n"
        "    if t == 'session.start':\n"
        "        chosen_model = msg.get('model')\n"
        "        print(json.dumps({'type': 'meta', 'session_id': msg['session_id'], "
        "'cwd': msg.get('cwd', '/tmp'), 'backend': 'alfred-cli', 'transport': 'acp', "
        "'version': '1'}), flush=True)\n"
        "    elif t == 'prompt.send':\n"
        "        print(json.dumps({'type': 'delta', 'content': f'model={chosen_model}'}), "
        "flush=True)\n"
        "        print(json.dumps({'type': 'done', 'result': 'completed'}), flush=True)\n"
        "    elif t == 'session.close':\n"
        "        break\n",
        encoding="utf-8",
    )
    fake_cli.chmod(0o755)
    monkeypatch.setenv("ALFRED_CLI_BIN", str(fake_cli))

    from app.submission import _handle_send_stream

    outputs = [
        item
        async for item in _handle_send_stream(
            "Check model",
            [],
            None,
            str(tmp_path),
            "auto",
            [],
            "model-forward-test",
            None,
            "general",
            "openai/gpt-6-luna",
        )
    ]

    assert outputs[-1][3] == "done"
    assert any(
        m.get("role") == "assistant" and "model=openai/gpt-6-luna" in str(m.get("content", ""))
        for m in outputs[-1][0]
    )
