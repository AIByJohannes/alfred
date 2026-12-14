"""Check configured Python source directories against maximum line-count limits."""

from __future__ import annotations

import argparse
import sys
import tomllib
from pathlib import Path

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[1] / "pyproject.toml"


def load_limits(config_path: Path) -> tuple[list[str], int]:
    data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    limits = data.get("tool", {}).get("alfred", {}).get("code-limits", {})
    paths = [str(item) for item in limits.get("paths", [])]
    max_lines = int(limits.get("max-lines", 350))
    if not paths:
        raise ValueError(f"No paths configured in {config_path} under [tool.alfred.code-limits]")
    if max_lines <= 0:
        raise ValueError(f"max-lines must be positive, got {max_lines}")
    return paths, max_lines


def iter_python_files(root: Path, configured_paths: list[str]) -> list[Path]:
    files: list[Path] = []
    for raw_path in configured_paths:
        target = root / raw_path
        if target.is_file() and target.suffix == ".py":
            files.append(target)
        elif target.is_dir():
            files.extend(sorted(target.rglob("*.py")))
    return sorted(set(files))


def find_length_violations(
    root: Path,
    configured_paths: list[str],
    max_lines: int,
) -> list[tuple[Path, int]]:
    violations: list[tuple[Path, int]] = []
    for file_path in iter_python_files(root, configured_paths):
        line_count = len(file_path.read_text(encoding="utf-8").splitlines())
        if line_count > max_lines:
            violations.append((file_path.relative_to(root), line_count))
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Enforce Python source file line-count limits.")
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="Path to pyproject.toml containing [tool.alfred.code-limits].",
    )
    args = parser.parse_args(argv)
    config_path = args.config.resolve()
    root = config_path.parent
    paths, max_lines = load_limits(config_path)
    violations = find_length_violations(root, paths, max_lines)
    if violations:
        for rel_path, line_count in violations:
            print(
                f"{rel_path}: {line_count} lines exceeds limit of {max_lines}",
                file=sys.stderr,
            )
        return 1
    checked = len(iter_python_files(root, paths))
    print(f"All {checked} checked Python files are within the {max_lines}-line limit.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
