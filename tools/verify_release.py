"""Run offline regression tests and retain release evidence (never logs into Buckler's).

Usage: python tools/verify_release.py [--strict]
Strict mode rejects skipped tests; it is required on the release validation machine.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

PRIVATE_CORPUS_TESTS = {
    "test_detection_corpus",
    "test_detection_corpus_covers_both_seatings_and_a_drop",
}


def evaluate_report(path: Path, *, allow_private_corpus: bool = False) -> dict:
    """Fail closed; only two explicitly named absent-private-fixture skips are allowed."""
    try:
        suites = ET.parse(path)
        cases = list(suites.iter("testcase"))
    except (OSError, ET.ParseError) as exc:
        return {
            "test_cases": 0,
            "failed": [],
            "skipped": [],
            "unexpected_skips": [],
            "report_error": str(exc),
            "passed": False,
        }
    skipped, unexpected, failed = [], [], []
    for case in cases:
        name = case.attrib.get("name", "")
        skip = case.find("skipped")
        if skip is not None:
            skipped.append(name)
            expected = (
                allow_private_corpus
                and name in PRIVATE_CORPUS_TESTS
                and case.attrib.get("classname") == "tests.test_core"
                and "no local detection corpus" in skip.attrib.get("message", "")
            )
            if not expected:
                unexpected.append(name)
        if case.find("failure") is not None or case.find("error") is not None:
            failed.append(name)
    return {
        "test_cases": len(cases),
        "failed": failed,
        "skipped": skipped,
        "unexpected_skips": unexpected,
        "report_error": None,
        "passed": len(cases) > len(skipped) and not failed and not unexpected,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--strict", action="store_true", help="reject every skipped test (default)")
    mode.add_argument("--ci", action="store_true", help="allow only absent private corpus tests")
    parser.add_argument("--browser", action="store_true", help="include real Chromium DOM tests")
    parser.add_argument(
        "--coverage", action="store_true", help="record branch coverage; needs pytest-cov"
    )
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    output = root / "data" / "validation" / stamp
    output.mkdir(parents=True)
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root / "src")
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONIOENCODING"] = "utf-8"
    command = [
        sys.executable,
        "-m",
        "pytest",
        "tests",
        "-ra",
        "-p",
        "no:cacheprovider",
        f"--junitxml={output / 'tests.xml'}",
        f"--basetemp={output / 'tmp'}",
    ]
    if not args.browser:
        command.append("--ignore=tests/browser")
    if args.coverage:
        command.extend(
            [
                "--cov=sf6_scout",
                "--cov-branch",
                f"--cov-report=xml:{output / 'coverage.xml'}",
                "--cov-report=term",
            ]
        )
    print("Running full offline regression suite...", flush=True)
    with (output / "pytest.txt").open("w", encoding="utf-8") as log:
        result = subprocess.run(command, cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT)
    print((output / "pytest.txt").read_text(encoding="utf-8"))
    report = evaluate_report(output / "tests.xml", allow_private_corpus=args.ci)

    def git(*arguments: str) -> str:
        try:
            proc = subprocess.run(
                ["git", "-c", f"safe.directory={root.as_posix()}", *arguments],
                cwd=root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            return proc.stdout.strip() if proc.returncode == 0 else "unavailable"
        except OSError:
            return "unavailable"

    report_passed = report.pop("passed")
    passed = result.returncode == 0 and report_passed
    summary = {
        "utc": stamp,
        "commit": git("rev-parse", "HEAD"),
        "working_tree": git("status", "--porcelain"),
        "python": sys.version,
        "platform": platform.platform(),
        "strict": not args.ci,
        "browser": args.browser,
        "pytest_exit_code": result.returncode,
        **report,
        "automated_gate": "PASS" if passed else "FAIL",
        "release_decision": "PENDING: packaged and live validation required",
    }
    (output / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    with (output / "dependencies.txt").open("w", encoding="utf-8") as log:
        subprocess.run(
            [sys.executable, "-m", "pip", "list", "--format=json"],
            cwd=root,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    print(f"Evidence: {output}")
    print(f"Automated gate: {summary['automated_gate']}; release validation still pending.")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
