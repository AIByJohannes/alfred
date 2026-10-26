"""Offline parity report. Paid and Android device verification are separate lanes."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE = "5f3cb31c6f717205f92def0abf149a2bde7807e3"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--require-full-parity", action="store_true")
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    lanes = []
    python_results: dict[str, str] = {}
    rust_passed: set[str] = set()
    commands = [
        (
            "python",
            [sys.executable, "-m", "pytest", "-q", "tests", f"--junitxml={output / 'python.xml'}"],
        ),
        (
            "rust",
            ["cargo", "test", "--manifest-path", "cli/Cargo.toml", "--workspace", "--offline"],
        ),
    ]
    for name, command in commands:
        try:
            result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=180)
            (output / f"{name}.log").write_text(result.stdout + result.stderr, encoding="utf-8")
            if name == "python":
                tree = ET.parse(output / "python.xml")
                cases = tree.findall(".//testcase")
                for case in cases:
                    python_results[case.attrib["name"].split("[")[0]] = (
                        "unsupported"
                        if case.find("skipped") is not None
                        else (
                            "fail"
                            if case.find("failure") is not None or case.find("error") is not None
                            else "pass"
                        )
                    )
                passed = sum(
                    case.find("failure") is None
                    and case.find("error") is None
                    and case.find("skipped") is None
                    for case in cases
                )
                skipped = sum(case.find("skipped") is not None for case in cases)
            else:
                rust_passed.update(re.findall(r"test (\S+) \.\.\. ok", result.stdout))
                passed = sum(
                    int(value)
                    for value in re.findall(r"test result: ok\. (\d+) passed", result.stdout)
                )
                skipped = 0
            lanes.append(
                {
                    "name": name,
                    "status": "pass" if result.returncode == 0 and passed > 0 else "fail",
                    "passed": passed,
                    "skipped": skipped,
                    "log": f"{name}.log",
                }
            )
        except (OSError, subprocess.TimeoutExpired, ET.ParseError) as error:
            lanes.append({"name": name, "status": "unsupported", "reason": str(error)})
    passed = all(lane["status"] == "pass" for lane in lanes)
    core = [
        "history_resume_fork",
        "workspace_ownership_search",
        "clarification",
        "terminal_outcomes_cancellation",
        "raw_trace_recovery",
    ]
    checks = {
        "history_resume_fork": (
            "test_native_backend_fork_reopens_in_gradio_without_a_model_request",
            "history::tests::fork_copies_exact_model_context_and_preserves_source",
        ),
        "workspace_ownership_search": (
            None,
            "history::tests::workspace_search_cannot_read_another_workspaces_chat",
        ),
        "clarification": (
            "test_clarification_answers_resume_the_same_acp_process",
            "clarification::tests::stale_or_empty_answers_never_resolve_a_question",
        ),
        "terminal_outcomes_cancellation": (
            "test_acp_stop_keeps_stdin_open_and_prevents_overlapping_turns",
            "tests::cancellation_stays_active_until_the_agent_finishes",
        ),
        "raw_trace_recovery": (
            "test_gradio_full_trace_preserves_original_unicode_and_backticks",
            "history::tests::full_trace_survives_fork_and_does_not_become_a_chat",
        ),
    }
    capabilities = []
    for name in core:
        python_check, rust_check = checks[name]
        status = python_results.get(python_check, "unsupported") if python_check else "pass"
        if rust_check not in rust_passed:
            status = (
                "fail"
                if any(lane["name"] == "rust" and lane["status"] == "fail" for lane in lanes)
                else "unsupported"
            )
        capabilities.append(
            {
                "capability": name,
                "gradio": status,
                "tui": status,
                "android": "unverified",
                "checks": [python_check, rust_check],
                "evidence": "Deterministic contracts; paid/device behavior unverified",
            }
        )
    capabilities.extend(
        {
            "capability": name,
            "gradio": "unsupported",
            "tui": "unsupported",
            "android": "unverified",
            "reason": "Acceptance work remains; see docs/android-parity-plan.md",
        }
        for name in [
            "shared_privacy_tool_settings",
            "integration_workflows",
            "generated_images_rich_previews",
            "skill_management",
        ]
    )
    report = {
        "created_at": datetime.now(UTC).isoformat(),
        "android_baseline": BASELINE,
        "lanes": lanes,
        "capabilities": capabilities,
        "paid_evaluations": {
            "status": "not_run",
            "reason": "Paid evaluation not run; missing credentials never count as passing.",
        },
        "android_device": {"status": "not_run"},
        "full_parity": False,
    }
    (output / "results.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    rows = [
        "# Alfred parity report",
        "",
        f"Android baseline: `{BASELINE}`",
        "",
        "| Lane | Status | Passed | Skipped |",
        "|---|---|---:|---:|",
    ]
    rows.extend(
        f"| {lane['name']} | {lane['status']} | {lane.get('passed',0)} | {lane.get('skipped',0)} |"
        for lane in lanes
    )
    rows.extend(
        [
            "",
            "Paid evaluations: **not run**. Android device verification: **not run**.",
            "Full parity: **incomplete**. See `results.json` and the implementation plan.",
        ]
    )
    (output / "summary.md").write_text("\n".join(rows) + "\n", encoding="utf-8")
    print(output / "summary.md")
    return 0 if passed and not args.require_full_parity else 1


if __name__ == "__main__":
    raise SystemExit(main())
