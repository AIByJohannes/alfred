"""Tests for Python source file length limit enforcement."""

from pathlib import Path

from scripts.check_lengths import find_length_violations, main


def test_check_lengths_passes_for_files_within_limit(tmp_path: Path, capsys) -> None:
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "small.py").write_text("x = 1\n" * 5, encoding="utf-8")
    config = tmp_path / "pyproject.toml"
    config.write_text('[tool.alfred.code-limits]\nmax-lines = 10\npaths = ["app"]\n')

    assert main(["--config", str(config)]) == 0
    captured = capsys.readouterr()
    assert "within the 10-line limit" in captured.out


def test_check_lengths_fails_when_file_exceeds_limit(tmp_path: Path, capsys) -> None:
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "ok.py").write_text("x = 1\n" * 10, encoding="utf-8")
    (app_dir / "too_long.py").write_text("x = 1\n" * 11, encoding="utf-8")
    config = tmp_path / "pyproject.toml"
    config.write_text('[tool.alfred.code-limits]\nmax-lines = 10\npaths = ["app"]\n')

    violations = find_length_violations(tmp_path, ["app"], 10)
    assert violations == [(Path("app/too_long.py"), 11)]
    assert main(["--config", str(config)]) == 1
    captured = capsys.readouterr()
    assert "app/too_long.py: 11 lines exceeds limit of 10" in captured.err
