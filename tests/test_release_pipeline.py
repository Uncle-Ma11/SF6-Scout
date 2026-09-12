"""Release controls must reject incomplete evidence and changed artifacts."""

import copy
import importlib.util
from pathlib import Path

import pytest


def load_tool(name):
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).resolve().parents[1] / "tools" / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_skip_policy_is_narrow_and_missing_results_fail(tmp_path):
    tool = load_tool("verify_release")
    report = tmp_path / "tests.xml"
    assert not tool.evaluate_report(report)["passed"]
    report.write_text("<testsuites/>")
    assert not tool.evaluate_report(report)["passed"]
    report.write_text(
        '<testsuites><testsuite><testcase classname="tests.test_core" '
        'name="test_detection_corpus"><skipped message="no local detection corpus"/>'
        "</testcase></testsuite></testsuites>"
    )
    assert not tool.evaluate_report(report)["passed"]
    assert not tool.evaluate_report(report, allow_private_corpus=True)["passed"]
    report.write_text(
        report.read_text().replace("</testsuite>", '<testcase name="executed"/></testsuite>')
    )
    assert tool.evaluate_report(report, allow_private_corpus=True)["passed"]
    report.write_text(report.read_text().replace("no local detection corpus", "missing PySide6"))
    assert not tool.evaluate_report(report, allow_private_corpus=True)["passed"]


def evidence(tmp_path):
    tool = load_tool("release_artifact")
    archive = tmp_path / "release.zip"
    archive.write_bytes(b"candidate binary")
    manifest = {
        "commit": "a" * 40,
        "tag": "v1.0.1",
        "run_id": "123",
        "sha256": tool.digest(archive),
    }
    record = {
        **manifest,
        "decision": "APPROVED",
        "reviewer": "Tester",
        "date": "2026-09-11",
        "strict_summary": {
            "commit": manifest["commit"],
            "strict": True,
            "automated_gate": "PASS",
            "skipped": [],
            "failed": [],
            "working_tree": "",
            "pytest_exit_code": 0,
            "report_error": None,
            "test_cases": 128,
        },
        "cases": {
            case: {"status": "PASS", "evidence": "retained-report", "actual": "works"}
            for case in tool.REQUIRED_CASES
        },
    }
    return tool, archive, manifest, record


def test_approved_exact_artifact_is_accepted_and_tampering_rejected(tmp_path):
    tool, archive, manifest, record = evidence(tmp_path)
    tool.validate(manifest, record, archive)
    archive.write_bytes(b"different binary")
    with pytest.raises(ValueError, match="SHA-256"):
        tool.validate(manifest, record, archive)


@pytest.mark.parametrize(
    "change",
    [
        {"commit": "b" * 40},
        {"run_id": "456"},
        {"decision": "PENDING"},
        {"reviewer": ""},
        {"cases": {}},
        {"strict_summary": {}},
    ],
)
def test_incomplete_or_wrong_build_evidence_blocks_release(tmp_path, change):
    tool, archive, manifest, record = evidence(tmp_path)
    record.update(change)
    with pytest.raises(ValueError):
        tool.validate(manifest, record, archive)


def test_unexercised_challenge_and_skipped_local_tests_block_release(tmp_path):
    tool, archive, manifest, record = evidence(tmp_path)
    original = copy.deepcopy(record)
    record["cases"]["L02"]["status"] = "NOT RUN"
    with pytest.raises(ValueError, match="L02"):
        tool.validate(manifest, record, archive)
    original["strict_summary"]["skipped"] = ["test_detection_corpus"]
    with pytest.raises(ValueError, match="strict"):
        tool.validate(manifest, original, archive)
