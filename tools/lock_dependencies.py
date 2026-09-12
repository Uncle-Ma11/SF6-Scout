"""Regenerate hashed dependency locks, or check that reviewed inputs/locks match."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = (
    "pyproject.toml",
    "requirements/ci.in",
    "requirements/release.in",
    "requirements/ci.txt",
    "requirements/release.txt",
)


def fingerprints():
    return {
        name: hashlib.sha256((ROOT / name).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
        for name in FILES
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--uv", default="uv", help="uv executable; use version 0.12.13")
    args = parser.parse_args()
    metadata = ROOT / "requirements" / "lock-inputs.json"
    if args.check:
        if not metadata.exists() or json.loads(metadata.read_text()) != fingerprints():
            raise SystemExit(
                "Dependency inputs/locks changed: run python tools/lock_dependencies.py"
            )
        print("Dependency locks match their reviewed inputs.")
        return
    for name, flags in (
        ("ci", ["--extra", "dev", "--python-version", "3.11", "--universal"]),
        (
            "release",
            [
                "--extra",
                "dev",
                "--extra",
                "paddle",
                "--extra",
                "stealth",
                "--python-version",
                "3.13",
                "--python-platform",
                "windows",
            ],
        ),
    ):
        subprocess.run(
            [
                args.uv,
                "pip",
                "compile",
                "pyproject.toml",
                f"requirements/{name}.in",
                *flags,
                "--generate-hashes",
                "--output-file",
                f"requirements/{name}.txt",
                "--quiet",
            ],
            cwd=ROOT,
            check=True,
        )
    metadata.write_text(json.dumps(fingerprints(), indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
