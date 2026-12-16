"""Construct the Android-aligned Settings page and expose its controls."""

from dataclasses import dataclass

import gradio as gr

from app.settings_cards import (
    get_cwd_placeholder,
    get_default_model,
    get_model_choices,
    render_api_credentials_html,
    render_audio_header_html,
    render_card_header,
    render_runtime_header_html,
)

_MICROPHONE_SETTINGS_HTML = """
<div class="alfred-mic-settings">
  <label class="alfred-mic-label" for="alfred-mic-select">Microphone</label>
  <div class="alfred-mic-row">
    <select id="alfred-mic-select" class="alfred-mic-select" aria-label="Microphone">
      <option value="">System default microphone</option>
    </select>
    <button type="button" id="alfred-mic-refresh" class="alfred-mic-refresh-btn">Refresh</button>
  </div>
  <p id="alfred-mic-status" class="alfred-mic-status">
    Chat uses the system default microphone.
  </p>
</div>
"""


@dataclass
class SettingsView:
    settings_back_btn: gr.Button
    language_model: gr.Dropdown
    cwd: gr.Textbox
    fs_backend: gr.Dropdown
    workspace_name: gr.Textbox
    create_workspace_btn: gr.Button
    workspace_title: gr.Textbox
    rename_workspace_btn: gr.Button
    delete_workspace_btn: gr.Button
    conversation_title: gr.Textbox
    rename_chat_btn: gr.Button
    deleted_chats_dropdown: gr.Dropdown
    restore_chat_btn: gr.Button
    delete_chat_btn: gr.Button
    clear_btn: gr.Button
    inspect_trace_btn: gr.Button
    trace_download: gr.DownloadButton
    trace_code: gr.Code


def _section_header(html_content: str, *, elem_id: str | None = None) -> None:
    gr.HTML(
        value=html_content,
        elem_id=elem_id,
        elem_classes=["settings-html-control", "settings-card-header-host"],
    )


def _build_model_and_runtime_cards() -> tuple[gr.Dropdown, gr.Textbox, gr.Dropdown]:
    with gr.Column(elem_id="settings-card-credentials", elem_classes=["settings-section"]):
        _section_header(render_api_credentials_html(), elem_id="api-credentials-status")

    with gr.Column(elem_id="settings-card-models", elem_classes=["settings-section"]):
        _section_header(
            render_card_header(
                "brain",
                "Model Selection",
                "Choose the AI model Alfred uses to answer your questions. "
                "Changes apply to new chat requests.",
            )
        )
        language_model = gr.Dropdown(
            choices=get_model_choices(),
            value=get_default_model(),
            allow_custom_value=True,
            label="Language Model",
            min_width=0,
            elem_id="language-model-selector",
            elem_classes=["agent-settings-card", "settings-field"],
        )

    with gr.Column(elem_id="settings-card-audio", elem_classes=["settings-section"]):
        _section_header(render_audio_header_html())
        gr.HTML(
            value=_MICROPHONE_SETTINGS_HTML,
            elem_id="microphone-settings",
            elem_classes=["settings-html-control"],
        )

    with gr.Column(elem_id="settings-card-runtime", elem_classes=["settings-section"]):
        _section_header(render_runtime_header_html())
        with gr.Row(elem_classes=["settings-grid-row"]):
            cwd = gr.Textbox(
                label="Working Directory (optional)",
                placeholder=get_cwd_placeholder(),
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
    return language_model, cwd, fs_backend


def _build_workspaces_card() -> tuple[gr.Textbox, gr.Button, gr.Textbox, gr.Button, gr.Button]:
    with gr.Column(elem_id="settings-card-workspaces", elem_classes=["settings-section"]):
        _section_header(
            render_card_header(
                "folder",
                "Workspaces",
                "Organize conversations and isolated memory across workspaces.",
            )
        )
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
                elem_classes=["settings-btn", "settings-btn-primary", "settings-inline-btn-sm"],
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
        with gr.Row(elem_classes=["settings-action-row", "settings-action-row-divider"]):
            delete_workspace_btn = gr.Button(
                "Delete empty",
                size="sm",
                scale=0,
                min_width=0,
                elem_classes=["settings-btn", "settings-btn-danger"],
            )
    return (
        workspace_name,
        create_workspace_btn,
        workspace_title,
        rename_workspace_btn,
        delete_workspace_btn,
    )


def _build_conversation_and_trace_cards() -> (
    tuple[
        gr.Textbox,
        gr.Button,
        gr.Dropdown,
        gr.Button,
        gr.Button,
        gr.Button,
        gr.Button,
        gr.DownloadButton,
        gr.Code,
    ]
):
    with gr.Column(elem_id="settings-card-conversation", elem_classes=["settings-section"]):
        _section_header(
            render_card_header(
                "chat",
                "Current Conversation",
                "Rename, restore deleted chats, or reset the active transcript.",
            )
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
        with gr.Row(elem_classes=["settings-action-row", "settings-action-row-divider"]):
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

    with gr.Column(elem_id="settings-card-trace", elem_classes=["settings-section"]):
        _section_header(
            render_card_header(
                "code",
                "Tool Trace",
                "Inspect or download exact recorded ACP tool calls and payloads.",
            )
        )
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
    return (
        conversation_title,
        rename_chat_btn,
        deleted_chats_dropdown,
        restore_chat_btn,
        delete_chat_btn,
        clear_btn,
        inspect_trace_btn,
        trace_download,
        trace_code,
    )


def build_settings_view() -> SettingsView:
    with gr.Column(elem_id="settings-view"):
        with gr.Row(elem_classes=["header-row"]):
            gr.Markdown("# Settings", elem_classes=["header-title"])
            settings_back_btn = gr.Button(
                "← Back to chat",
                size="sm",
                scale=0,
                min_width=0,
                elem_id="settings-back-btn",
                elem_classes=["btn-secondary-custom", "header-action-btn"],
            )

        with gr.Column(elem_classes=["settings-page-wrapper"]):
            language_model, cwd, fs_backend = _build_model_and_runtime_cards()
            (
                workspace_name,
                create_workspace_btn,
                workspace_title,
                rename_workspace_btn,
                delete_workspace_btn,
            ) = _build_workspaces_card()
            (
                conversation_title,
                rename_chat_btn,
                deleted_chats_dropdown,
                restore_chat_btn,
                delete_chat_btn,
                clear_btn,
                inspect_trace_btn,
                trace_download,
                trace_code,
            ) = _build_conversation_and_trace_cards()

    return SettingsView(
        settings_back_btn=settings_back_btn,
        language_model=language_model,
        cwd=cwd,
        fs_backend=fs_backend,
        workspace_name=workspace_name,
        create_workspace_btn=create_workspace_btn,
        workspace_title=workspace_title,
        rename_workspace_btn=rename_workspace_btn,
        delete_workspace_btn=delete_workspace_btn,
        conversation_title=conversation_title,
        rename_chat_btn=rename_chat_btn,
        deleted_chats_dropdown=deleted_chats_dropdown,
        restore_chat_btn=restore_chat_btn,
        delete_chat_btn=delete_chat_btn,
        clear_btn=clear_btn,
        inspect_trace_btn=inspect_trace_btn,
        trace_download=trace_download,
        trace_code=trace_code,
    )
