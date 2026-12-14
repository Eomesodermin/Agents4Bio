#!/usr/bin/env python3
"""Thin CLI entrypoint for unified daily issue and unresolved-term triage."""

from __future__ import annotations

from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from a4b.triage_intake import main  # noqa: E402


if __name__ == "__main__":
    sys.exit(main())
