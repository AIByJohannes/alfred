"""Never mix real saved model conversations into deterministic unit tests."""

import pytest


@pytest.fixture(autouse=True)
def isolated_model_history(tmp_path, monkeypatch):
    monkeypatch.setenv("ALFRED_HOME", str(tmp_path / "alfred-home"))
    monkeypatch.setenv("ALFRED_SESSIONS_ROOT", str(tmp_path / "model-sessions"))
