"""Wire Settings, clarification, and conversation events for the Gradio workbench."""

from app.conversations import (
    _create_workspace,
    _delete_chat,
    _delete_workspace,
    _fork_session,
    _inspect_trace,
    _load_session_into_state,
    _rename_chat,
    _rename_workspace,
    _restore_chat,
)
from app.navigation import OPEN_CHAT, OPEN_SETTINGS
from app.workbench_handlers import (
    answer_question_action,
    cancel_question_action,
    clear_session,
    clear_workspace,
    clear_workspace_name_input,
    refresh_deleted,
    reset_workbench,
    show_question,
)
from app.workbench_view import WorkbenchView


def _conversation_inputs(view: WorkbenchView) -> list:
    return [view.workspace_selector, view.session_id, view.status, view.prompt, view.drafts]


def _conversation_outputs(view: WorkbenchView) -> list:
    return [
        view.messages,
        view.session_id,
        view.artifacts,
        view.status,
        view.status_detail,
        view.resolved_backend,
        view.pending_image,
        view.pending_image_name,
        view.prompt,
        view.history_radio,
        view.drafts,
        view.chatbot,
    ]


def wire_settings_events(view: WorkbenchView) -> None:
    settings = view.settings
    conv_outputs = _conversation_outputs(view)
    view.settings_nav_btn.click(
        fn=None,
        js=OPEN_SETTINGS,
        queue=False,
        show_progress="hidden",
        api_visibility="private",
    ).then(
        refresh_deleted,
        inputs=[view.workspace_selector],
        outputs=[settings.deleted_chats_dropdown],
        show_progress="hidden",
        api_visibility="private",
    )
    settings.settings_back_btn.click(
        fn=None,
        js=OPEN_CHAT,
        queue=False,
        show_progress="hidden",
        api_visibility="private",
    )
    settings.inspect_trace_btn.click(
        _inspect_trace,
        inputs=[view.session_id],
        outputs=[settings.trace_code, settings.trace_download],
        api_visibility="private",
    )
    settings.rename_chat_btn.click(
        _rename_chat,
        inputs=[view.session_id, settings.conversation_title, view.workspace_selector, view.status],
        outputs=[view.history_radio],
        api_visibility="private",
    )
    settings.delete_chat_btn.click(
        _delete_chat,
        inputs=[view.session_id, view.workspace_selector, view.status, view.prompt, view.drafts],
        outputs=[*conv_outputs, settings.deleted_chats_dropdown],
        show_progress="hidden",
        api_visibility="private",
    )
    settings.restore_chat_btn.click(
        _restore_chat,
        inputs=[
            settings.deleted_chats_dropdown,
            view.session_id,
            view.workspace_selector,
            view.status,
        ],
        outputs=[
            view.history_radio,
            settings.deleted_chats_dropdown,
            view.status,
            view.status_detail,
        ],
        api_visibility="private",
    )
    settings.create_workspace_btn.click(
        _create_workspace,
        inputs=[settings.workspace_name],
        outputs=[view.workspace_selector],
        api_visibility="private",
    ).then(
        clear_workspace_name_input,
        outputs=[settings.workspace_name],
        api_visibility="private",
    )
    settings.rename_workspace_btn.click(
        _rename_workspace,
        inputs=[view.workspace_selector, settings.workspace_title],
        outputs=[view.workspace_selector],
        api_visibility="private",
    )
    settings.delete_workspace_btn.click(
        _delete_workspace,
        inputs=[view.workspace_selector],
        outputs=[view.workspace_selector],
        api_visibility="private",
    )


def wire_clarification_events(view: WorkbenchView) -> None:
    view.status.change(
        show_question,
        inputs=[view.session_id, view.status],
        outputs=[
            view.clarification_panel,
            view.clarification_text,
            view.clarification_choice,
            view.clarification_custom,
            view.clarification_id,
        ],
        queue=False,
        show_progress="hidden",
        api_visibility="private",
    )
    answer_inputs = [
        view.session_id,
        view.clarification_id,
        view.clarification_choice,
        view.clarification_custom,
    ]
    view.clarification_submit.click(
        answer_question_action,
        inputs=answer_inputs,
        outputs=[view.clarification_panel],
        queue=False,
        api_visibility="private",
    )
    view.clarification_custom.submit(
        answer_question_action,
        inputs=answer_inputs,
        outputs=[view.clarification_panel],
        queue=False,
        api_visibility="private",
    )
    view.clarification_cancel.click(
        cancel_question_action,
        inputs=[view.session_id, view.clarification_id],
        outputs=[view.clarification_panel],
        queue=False,
        api_visibility="private",
    )


def wire_conversation_events(view: WorkbenchView) -> None:
    conv_inputs = _conversation_inputs(view)
    conv_outputs = _conversation_outputs(view)
    view.workspace_selector.change(
        clear_workspace,
        inputs=conv_inputs,
        outputs=conv_outputs,
        show_progress="hidden",
        api_visibility="private",
    ).then(
        refresh_deleted,
        inputs=[view.workspace_selector],
        outputs=[view.settings.deleted_chats_dropdown],
        show_progress="hidden",
        api_visibility="private",
    )
    for new_btn in (view.new_session_btn, view.header_new_btn):
        new_btn.click(
            clear_session,
            inputs=conv_inputs,
            outputs=conv_outputs,
            show_progress="hidden",
            api_visibility="private",
        ).success(
            fn=None,
            js=OPEN_CHAT,
            queue=False,
            show_progress="hidden",
            api_visibility="private",
        )
    view.settings.clear_btn.click(
        reset_workbench,
        inputs=conv_inputs,
        outputs=conv_outputs,
        show_progress="hidden",
        api_visibility="private",
    )
    view.fork_btn.click(
        _fork_session,
        inputs=[
            view.messages,
            view.artifacts,
            view.workspace_selector,
            view.session_id,
            view.status,
            view.prompt,
            view.drafts,
        ],
        outputs=conv_outputs,
        show_progress="hidden",
        api_visibility="private",
    )
    # History load (user-initiated only; programmatic updates during streaming must not reset state)
    view.history_radio.input(
        _load_session_into_state,
        inputs=[
            view.history_radio,
            view.workspace_selector,
            view.session_id,
            view.status,
            view.prompt,
            view.drafts,
        ],
        outputs=[
            view.messages,
            view.artifacts,
            view.session_id,
            view.status,
            view.status_detail,
            view.resolved_backend,
            view.pending_image,
            view.pending_image_name,
            view.history_radio,
            view.chatbot,
            view.prompt,
            view.drafts,
        ],
        show_progress="hidden",
        api_visibility="private",
    ).success(
        fn=None,
        js=OPEN_CHAT,
        queue=False,
        show_progress="hidden",
        api_visibility="private",
    )
