"""Construct the Gradio workbench layout and expose its components."""

from dataclasses import dataclass

import gradio as gr

from app.conversations import DEFAULT_WORKSPACE_ID, _workspace_choices
from app.settings import SettingsView, build_settings_view


@dataclass
class WorkbenchView:
    messages: gr.State
    session_id: gr.State
    artifacts: gr.State
    status: gr.State
    status_detail: gr.State
    resolved_backend: gr.State
    pending_image: gr.State
    pending_image_name: gr.State
    drafts: gr.State
    clarification_id: gr.State
    new_session_btn: gr.Button
    history_radio: gr.Radio
    workspace_selector: gr.Dropdown
    artifacts_html: gr.HTML
    settings_nav_btn: gr.Button
    fork_btn: gr.Button
    header_new_btn: gr.Button
    chatbot: gr.Chatbot
    status_html: gr.HTML
    clarification_panel: gr.Group
    clarification_text: gr.Markdown
    clarification_choice: gr.Radio
    clarification_custom: gr.Textbox
    clarification_submit: gr.Button
    clarification_cancel: gr.Button
    prompt: gr.MultimodalTextbox
    settings: SettingsView


def _build_sidebar() -> tuple[gr.Button, gr.Radio, gr.Dropdown, gr.HTML, gr.Button]:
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
            "Settings",
            variant="secondary",
            elem_id="settings-nav-btn",
            elem_classes=["settings-nav-btn"],
        )
    return new_session_btn, history_radio, workspace_selector, artifacts_html, settings_nav_btn


def _build_clarification_panel() -> (
    tuple[gr.State, gr.Group, gr.Markdown, gr.Radio, gr.Textbox, gr.Button, gr.Button]
):
    clarification_id = gr.State(None)
    with gr.Group(visible=False, elem_classes=["clarification-card"]) as clarification_panel:
        clarification_text = gr.Markdown()
        clarification_choice = gr.Radio(label="Choose an answer", choices=[])
        clarification_custom = gr.Textbox(label="Or write your own answer")
        with gr.Row(elem_classes=["inline-action-row"]):
            clarification_submit = gr.Button(
                "Submit answer", variant="primary", size="sm", min_width=0
            )
            clarification_cancel = gr.Button("Cancel question", size="sm", min_width=0)
    assert isinstance(clarification_panel, gr.Group)
    return (
        clarification_id,
        clarification_panel,
        clarification_text,
        clarification_choice,
        clarification_custom,
        clarification_submit,
        clarification_cancel,
    )


def _build_chat_header() -> tuple[gr.Button, gr.Button]:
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
    return fork_btn, header_new_btn


def _build_composer() -> gr.MultimodalTextbox:
    return gr.MultimodalTextbox(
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


def build_workbench_view() -> WorkbenchView:
    messages = gr.State([])
    session_id = gr.State(None)
    artifacts = gr.State([])
    status = gr.State("idle")
    status_detail = gr.State("Standing by.")
    resolved_backend = gr.State(None)
    pending_image = gr.State(None)
    pending_image_name = gr.State(None)
    drafts = gr.State({})

    (
        new_session_btn,
        history_radio,
        workspace_selector,
        artifacts_html,
        settings_nav_btn,
    ) = _build_sidebar()

    with gr.Column(elem_id="main-chat"):
        with gr.Column(elem_id="chat-view"):
            fork_btn, header_new_btn = _build_chat_header()
            with gr.Column(elem_classes=["chat-center-wrapper"]):
                chatbot = gr.Chatbot(
                    placeholder="## Hello! I'm A.L.F.R.E.D.",
                    elem_id="chatbot",
                    container=False,
                    show_label=False,
                    buttons=["copy"],
                    allow_tags=False,
                    avatar_images=(None, None),
                    autoscroll=True,
                )
                status_html = gr.HTML(value="", elem_classes=["status-slot"])
                (
                    clarification_id,
                    clarification_panel,
                    clarification_text,
                    clarification_choice,
                    clarification_custom,
                    clarification_submit,
                    clarification_cancel,
                ) = _build_clarification_panel()
                prompt = _build_composer()

        settings = build_settings_view()

    return WorkbenchView(
        messages=messages,
        session_id=session_id,
        artifacts=artifacts,
        status=status,
        status_detail=status_detail,
        resolved_backend=resolved_backend,
        pending_image=pending_image,
        pending_image_name=pending_image_name,
        drafts=drafts,
        clarification_id=clarification_id,
        new_session_btn=new_session_btn,
        history_radio=history_radio,
        workspace_selector=workspace_selector,
        artifacts_html=artifacts_html,
        settings_nav_btn=settings_nav_btn,
        fork_btn=fork_btn,
        header_new_btn=header_new_btn,
        chatbot=chatbot,
        status_html=status_html,
        clarification_panel=clarification_panel,
        clarification_text=clarification_text,
        clarification_choice=clarification_choice,
        clarification_custom=clarification_custom,
        clarification_submit=clarification_submit,
        clarification_cancel=clarification_cancel,
        prompt=prompt,
        settings=settings,
    )
