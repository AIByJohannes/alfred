"""Serve Settings within the workbench's existing Gradio session."""

from starlette.types import ASGIApp, Receive, Scope, Send

SETTINGS_PATH = "/settings"
OPEN_SETTINGS = "() => window.alfredNavigate('settings')"
OPEN_CHAT = "() => window.alfredNavigate('chat')"


class SettingsPage:
    """Use the authenticated workbench entry point for direct Settings visits."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] in {"GET", "HEAD"}:
            root = scope.get("root_path", "").rstrip("/")
            if scope["path"].rstrip("/") == root + SETTINGS_PATH:
                # Gradio should build its API and asset URLs from the app root.
                path = root + "/"
                scope = {**scope, "path": path, "raw_path": path.encode("utf-8")}
        await self.app(scope, receive, send)
