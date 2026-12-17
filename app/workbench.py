"""Compose the Gradio workbench and connect its UI events."""

import os
import tempfile

import gradio as gr

from app.presentation import _render_artifacts, _render_status
from app.submission import _handle_send_stream, _handle_voice_prompt_change
from app.workbench_events import (
    wire_clarification_events,
    wire_conversation_events,
    wire_settings_events,
)
from app.workbench_handlers import (
    action_controls_state,
    navigation_state,
    refresh_deleted,
    refresh_history,
    stop_run,
)
from app.workbench_view import WorkbenchView, build_workbench_view
from scripts.sandbox import get_sandbox_config


def _wire_submission_events(view: WorkbenchView) -> None:
    send_inputs = [
        view.prompt,
        view.messages,
        view.pending_image,
        view.settings.cwd,
        view.settings.fs_backend,
        view.artifacts,
        view.session_id,
        view.resolved_backend,
        view.workspace_selector,
        view.settings.language_model,
    ]
    send_outputs = [
        view.messages,
        view.chatbot,
        view.artifacts,
        view.status,
        view.status_detail,
        view.session_id,
        view.resolved_backend,
        view.pending_image,
        view.pending_image_name,
        view.prompt,
        view.history_radio,
    ]
    view.prompt.stop(
        stop_run,
        inputs=[view.session_id],
        outputs=[view.status, view.status_detail],
        queue=False,
        show_progress="hidden",
        api_visibility="private",
    )
    # Tap inline mic to record, tap again to auto-transcribe and send
    view.prompt.change(
        _handle_voice_prompt_change,
        inputs=send_inputs,
        outputs=send_outputs,
        show_progress="hidden",
        api_visibility="private",
    )
    # Send (MultimodalTextbox has its own submit/stop button)
    view.prompt.submit(
        _handle_send_stream,
        inputs=send_inputs,
        outputs=send_outputs,
        show_progress="hidden",
        api_visibility="private",
    )


def _wire_state_sync_events(demo: gr.Blocks, view: WorkbenchView) -> None:
    settings = view.settings
    view.artifacts.change(
        _render_artifacts,
        inputs=[view.artifacts],
        outputs=[view.artifacts_html],
        queue=False,
        show_progress="hidden",
        api_visibility="private",
    )
    view.status.change(
        navigation_state,
        inputs=[view.status],
        outputs=[
            view.workspace_selector,
            view.history_radio,
            view.new_session_btn,
            view.header_new_btn,
            settings.clear_btn,
            view.fork_btn,
            settings.create_workspace_btn,
            settings.rename_chat_btn,
            settings.delete_chat_btn,
            settings.deleted_chats_dropdown,
            settings.restore_chat_btn,
            view.prompt,
        ],
        queue=False,
        show_progress="hidden",
        api_visibility="private",
    )
    for ev in (view.status, view.messages):
        ev.change(
            action_controls_state,
            inputs=[view.status, view.messages],
            outputs=[view.fork_btn],
            queue=False,
            show_progress="hidden",
            api_visibility="private",
        )
    gr.on(
        [view.status.change, view.status_detail.change],
        _render_status,
        inputs=[view.status, view.status_detail],
        outputs=[view.status_html],
        queue=False,
        show_progress="hidden",
        api_visibility="private",
    )
    for ev in (view.status, view.session_id):
        ev.change(
            refresh_history,
            inputs=[view.session_id, view.workspace_selector],
            outputs=[view.history_radio],
            show_progress="hidden",
            api_visibility="private",
        )
    demo.load(
        refresh_history,
        inputs=[view.session_id, view.workspace_selector],
        outputs=[view.history_radio],
        show_progress="hidden",
        api_visibility="private",
    ).then(
        refresh_deleted,
        inputs=[view.workspace_selector],
        outputs=[settings.deleted_chats_dropdown],
        show_progress="hidden",
        api_visibility="private",
    )


def build_demo() -> gr.Blocks:
    with gr.Blocks(title="Alfred", fill_height=True) as blocks:
        view = build_workbench_view()
        wire_settings_events(view)
        wire_clarification_events(view)
        wire_conversation_events(view)
        _wire_submission_events(view)
        _wire_state_sync_events(blocks, view)
    assert isinstance(blocks, gr.Blocks)
    return blocks


# Keep Gradio's automatically served cache separate from other local apps.
if get_sandbox_config().enabled:
    os.environ["GRADIO_TEMP_DIR"] = tempfile.mkdtemp(prefix="alfred-gradio-")

demo = build_demo()
