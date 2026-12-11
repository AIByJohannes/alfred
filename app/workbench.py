"""Compose the Gradio workbench and connect its UI events."""

import gradio as gr

from app.conversations import (
    _ACTIVE_RUN_STATUSES,
    DEFAULT_WORKSPACE_ID,
    _build_deleted_choices,
    _build_history_choices,
    _clear_state,
    _create_workspace,
    _delete_chat,
    _delete_workspace,
    _fork_session,
    _inspect_trace,
    _load_session_into_state,
    _rename_chat,
    _rename_workspace,
    _restore_chat,
    _workspace_choices,
)
from app.presentation import (
    _render_artifacts,
    _render_status,
    _show_chat_view,
    _toggle_settings_view,
)
from app.settings import build_settings_view
from app.submission import _handle_send_stream, _handle_voice_prompt_change
from scripts.common import answer_question, cancel_run, is_run_active, pending_question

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

        settings = build_settings_view()

    def _refresh_deleted(workspace_id):
        choices, _ = _build_deleted_choices(workspace_id)
        return gr.update(choices=choices, value=None)

    _conversation_inputs = [workspace_selector, session_id, status, prompt, drafts]
    _conversation_outputs = [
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
    ]
    _view_outputs = [active_view, chat_view, settings.settings_view, settings_nav_btn]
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
        outputs=[settings.deleted_chats_dropdown],
        show_progress="hidden",
        api_visibility="private",
    )
    settings.settings_back_btn.click(
        _show_chat_view,
        outputs=_view_outputs,
        queue=False,
        show_progress="hidden",
        api_visibility="private",
    )

    settings.inspect_trace_btn.click(
        _inspect_trace,
        inputs=[session_id],
        outputs=[settings.trace_code, settings.trace_download],
        api_visibility="private",
    )

    settings.rename_chat_btn.click(
        _rename_chat,
        inputs=[session_id, settings.conversation_title, workspace_selector, status],
        outputs=[history_radio],
        api_visibility="private",
    )
    settings.delete_chat_btn.click(
        _delete_chat,
        inputs=[session_id, workspace_selector, status, prompt, drafts],
        outputs=[*_conversation_outputs, settings.deleted_chats_dropdown],
        show_progress="hidden",
        api_visibility="private",
    )
    settings.restore_chat_btn.click(
        _restore_chat,
        inputs=[settings.deleted_chats_dropdown, session_id, workspace_selector, status],
        outputs=[history_radio, settings.deleted_chats_dropdown, status, status_detail],
        api_visibility="private",
    )
    settings.rename_workspace_btn.click(
        _rename_workspace,
        inputs=[workspace_selector, settings.workspace_title],
        outputs=[workspace_selector],
        api_visibility="private",
    )
    settings.delete_workspace_btn.click(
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

    settings.create_workspace_btn.click(
        _create_workspace,
        inputs=[settings.workspace_name],
        outputs=[workspace_selector],
        api_visibility="private",
    ).then(
        lambda: gr.update(value=""),
        outputs=[settings.workspace_name],
        api_visibility="private",
    )
    workspace_selector.change(
        lambda workspace_id, sid, run_status, current_prompt, current_drafts: _clear_state(
            "Workspace ready.", workspace_id, sid, run_status, current_prompt, current_drafts
        ),
        inputs=_conversation_inputs,
        outputs=_conversation_outputs,
        show_progress="hidden",
        api_visibility="private",
    ).then(
        _refresh_deleted,
        inputs=[workspace_selector],
        outputs=[settings.deleted_chats_dropdown],
        show_progress="hidden",
        api_visibility="private",
    )

    # New / Clear
    for new_btn in (new_session_btn, header_new_btn):
        new_btn.click(
            lambda workspace_id, sid, run_status, current_prompt, current_drafts: _clear_state(
                "Session ready.", workspace_id, sid, run_status, current_prompt, current_drafts
            ),
            inputs=_conversation_inputs,
            outputs=_conversation_outputs,
            show_progress="hidden",
            api_visibility="private",
        ).success(
            _show_chat_view,
            outputs=_view_outputs,
            queue=False,
            show_progress="hidden",
            api_visibility="private",
        )
    settings.clear_btn.click(
        lambda workspace_id, sid, run_status, current_prompt, current_drafts: _clear_state(
            "Workbench cleared.",
            workspace_id,
            sid,
            run_status,
            current_prompt,
            current_drafts,
            preserve_draft=False,
        ),
        inputs=_conversation_inputs,
        outputs=_conversation_outputs,
        show_progress="hidden",
        api_visibility="private",
    )
    fork_btn.click(
        _fork_session,
        inputs=[messages, artifacts, workspace_selector, session_id, status, prompt, drafts],
        outputs=_conversation_outputs,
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
        settings.cwd,
        settings.fs_backend,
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
            settings.clear_btn,
            fork_btn,
            settings.create_workspace_btn,
            settings.rename_chat_btn,
            settings.delete_chat_btn,
            settings.deleted_chats_dropdown,
            settings.restore_chat_btn,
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
        outputs=[settings.deleted_chats_dropdown],
        show_progress="hidden",
        api_visibility="private",
    )
