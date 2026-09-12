"""Bind human validation to an exact CI artifact; fail closed before publication."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path

REQUIRED_CASES = {f"L{i:02}" for i in range(1, 10)} | {f"R{i:02}" for i in range(1, 7)}


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def validate(manifest: dict, record: dict, archive: Path) -> None:
    for field in ("commit", "tag", "sha256", "run_id"):
        if not manifest.get(field) or record.get(field) != manifest[field]:
            raise ValueError(f"Validation record does not match candidate {field}")
    if not re.fullmatch(r"v\d+\.\d+\.\d+", manifest["tag"]):
        raise ValueError("Only stable vMAJOR.MINOR.PATCH releases are supported")
    if not re.fullmatch(r"[0-9a-f]{40}", manifest["commit"]):
        raise ValueError("Candidate commit must be a full SHA")
    if digest(archive) != manifest["sha256"]:
        raise ValueError("Archive SHA-256 mismatch")
    if record.get("decision") != "APPROVED" or not record.get("reviewer") or not record.get("date"):
        raise ValueError("Dated human approval required")
    strict = record.get("strict_summary", {})
    if (
        strict.get("commit") != manifest["commit"]
        or strict.get("strict") is not True
        or strict.get("automated_gate") != "PASS"
        or strict.get("skipped") != []
        or strict.get("failed") != []
        or strict.get("working_tree") != ""
        or strict.get("pytest_exit_code") != 0
        or strict.get("report_error") is not None
        or not isinstance(strict.get("test_cases"), int)
        or strict["test_cases"] <= 0
    ):
        raise ValueError("A clean, strict, passing local regression summary is required")
    cases = record.get("cases", {})
    for case in sorted(REQUIRED_CASES):
        result = cases.get(case, {})
        if result.get("status") != "PASS" or not result.get("evidence") or not result.get("actual"):
            raise ValueError(f"{case} needs a PASS, actual result and evidence reference")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("manifest")
    create.add_argument("--archive", type=Path, required=True)
    create.add_argument("--commit", required=True)
    create.add_argument("--run-id", required=True)
    create.add_argument("--tag", required=True)
    check = commands.add_parser("validate")
    check.add_argument("--archive", type=Path, required=True)
    check.add_argument("--manifest", type=Path, required=True)
    check.add_argument("--record", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "manifest":
        import tomllib

        version = tomllib.loads(Path("pyproject.toml").read_text())["project"]["version"]
        if args.tag != f"v{version}" or not re.fullmatch(r"v\d+\.\d+\.\d+", args.tag):
            raise SystemExit("Tag must equal the stable version in pyproject.toml")
        manifest = {
            "commit": args.commit,
            "run_id": args.run_id,
            "tag": args.tag,
            "sha256": digest(args.archive),
            "archive": args.archive.name,
        }
        args.archive.with_name("candidate.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )
        args.archive.with_name("SHA256SUMS").write_text(
            f"{manifest['sha256']}  {args.archive.name}\n", encoding="utf-8"
        )
    else:
        validate(
            json.loads(args.manifest.read_text(encoding="utf-8")),
            json.loads(args.record.read_text(encoding="utf-8")),
            args.archive,
        )
        print("Exact artifact and required validation evidence approved.")


if __name__ == "__main__":
    main()
