"""The list of disease views the site is built from: imports/open_targets_open_core/diseases.txt."""

from __future__ import annotations

from pathlib import Path
import re

VIEWS_REL = Path("imports") / "open_targets_open_core"
LIST_REL = VIEWS_REL / "diseases.txt"
_ID_RE = re.compile(r"[A-Z]+_[0-9]+")


def load_disease_folders(repo_root: str | Path) -> list[str]:
    """Return the listed disease IDs in folder form (MONDO_0000000), or raise ValueError saying what is wrong.

    Messages name paths relative to the repository root only."""
    root = Path(repo_root)
    list_path = root / LIST_REL
    if list_path.is_symlink() or not list_path.is_file():
        raise ValueError(f"disease list {LIST_REL.as_posix()} is missing")
    ids: list[str] = []
    for raw in list_path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if not _ID_RE.fullmatch(line):
            raise ValueError(f"{LIST_REL.as_posix()}: invalid disease ID {line!r}, expected e.g. MONDO_0000000")
        if line in ids:
            raise ValueError(f"{LIST_REL.as_posix()}: duplicate disease ID {line}")
        ids.append(line)
    if not ids:
        raise ValueError(f"{LIST_REL.as_posix()} lists no diseases")
    views = root / VIEWS_REL
    for d in ids:
        if (views / d).is_symlink() or not (views / d).is_dir():
            raise ValueError(f"listed disease {d} has no folder {(VIEWS_REL / d).as_posix()}")
    present = sorted(p.name for p in views.iterdir() if p.is_dir() or p.is_symlink())
    unlisted = [n for n in present if n not in ids]
    if unlisted:
        raise ValueError(f"folders under {VIEWS_REL.as_posix()} are not listed in {LIST_REL.name}: {unlisted}")
    return ids


def folder_to_curie(folder_id: str) -> str:
    return folder_id.replace("_", ":", 1)


def load_disease_curies(repo_root: str | Path) -> list[str]:
    return [folder_to_curie(d) for d in load_disease_folders(repo_root)]
