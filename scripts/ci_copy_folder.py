#!/usr/bin/env python3
"""Stage helpers for content folders.

  ci_copy_folder.py PR_ROOT TRUSTED_ROOT REL...   replace TRUSTED_ROOT/REL with the pull request's folder
  ci_copy_folder.py --verify ROOT REL...          only run the refusals below

Refused, with the path named: a folder the pull request removed (needs owner review) and any symlink inside a
content folder. Everything is verified before anything is copied.
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path


def verify_folder(root: Path, rel: str) -> None:
    folder = root / rel
    if folder.is_symlink():
        raise ValueError(f"{rel} is a symlink; symlinks are not allowed in content folders")
    if not folder.is_dir():
        raise FileNotFoundError(f"{rel} is missing from the pull request; removing a folder needs owner review")
    for path in sorted(folder.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"{path.relative_to(root)} is a symlink; symlinks are not allowed in content folders")


def copy_folder(pr_root: Path, trusted_root: Path, rel: str) -> None:
    verify_folder(pr_root, rel)
    dst = trusted_root / rel
    if dst.is_symlink() or dst.is_file():
        dst.unlink()
    elif dst.exists():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(pr_root / rel, dst, symlinks=True)


def copy_all(pr_root: Path, trusted_root: Path, rels: list[str]) -> None:
    for rel in rels:
        verify_folder(pr_root, rel)
    for rel in rels:
        copy_folder(pr_root, trusted_root, rel)


def main(argv: list[str]) -> int:
    if len(argv) >= 3 and argv[1] == "--verify":
        for rel in argv[3:]:
            verify_folder(Path(argv[2]), rel)
        return 0
    if len(argv) < 4:
        print(__doc__, file=sys.stderr)
        return 2
    copy_all(Path(argv[1]), Path(argv[2]), argv[3:])
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except (ValueError, FileNotFoundError) as exc:
        print(f"::error::{exc}")
        sys.exit(1)
