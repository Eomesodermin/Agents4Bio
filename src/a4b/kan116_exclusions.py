"""Counted, named legacy exclusions for pre-existing public-only stored papers (KAN-116).

Enforces at-most semantics:
- Listed papers pass while all errors are KAN-116 unresolved-term FORMAT errors
  and the count does not exceed ``max_errors`` (so migrating a listed paper to
  zero errors continues to pass without updating the file).
- Unlisted papers must have zero errors.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import contextlib
import io
import json
from pathlib import Path
import re
import sys
from typing import Any

from a4b._common import read_regular_file
from a4b.schema_v02 import safe_yaml_load

LEGACY_EXCLUSIONS_REL_PATH = Path("registry") / "kan116_legacy_exclusions.yaml"
_SAFE_PAPER_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
KAN116_LEGACY_REASON_TAGS = frozenset({
    "primary_name",
    "combined_pert",
    "too_long",
    "too_many_words",
    "sentence_or_prose",
})
_KAN116_ERROR_MARKERS = (
    "has an empty UNRESOLVED: assay label",
    "exactly matches primary registry",
    "label must not be empty; supply a concise term name",
    "is too long (",
    "has too many words (",
    "looks like a sentence or multi-clause phrase",
    "looks like a combined perturbation or prose description",
    "looks like a sentence clause",
)


def is_kan116_unresolved_error(message: Any) -> bool:
    """Return True when ``message`` is a strict KAN-116 unresolved-term FORMAT error."""
    return isinstance(message, str) and any(marker in message for marker in _KAN116_ERROR_MARKERS)


def load_kan116_legacy_exclusions(
    repo_root: Path | None = None,
    *,
    path: Path | None = None,
) -> dict[str, int]:
    """Load and validate ``registry/kan116_legacy_exclusions.yaml`` as ``{paper_id: max_errors}``."""
    target = Path(path) if path is not None else (Path(repo_root or Path.cwd()) / LEGACY_EXCLUSIONS_REL_PATH)
    raw = read_regular_file(
        target,
        max_bytes=1_000_000,
        symlink_error=lambda: ValueError(f"{target}: legacy exclusions file must not be a symbolic link"),
        non_regular_error=lambda _st: ValueError(f"{target}: legacy exclusions path is not a regular file"),
        size_error=lambda _sz: ValueError(f"{target}: legacy exclusions file exceeds 1 MB"),
    )
    doc = safe_yaml_load(raw.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError(f"{target}: legacy exclusions must hold a YAML mapping")
    if doc.get("schema_version") != "0.1":
        raise ValueError(f"{target}: expected schema_version '0.1', got {doc.get('schema_version')!r}")

    papers = doc.get("papers")
    if not isinstance(papers, dict):
        raise ValueError(f"{target}: 'papers' must be a mapping")

    exclusions: dict[str, int] = {}
    for pid, rec in papers.items():
        if not isinstance(pid, str) or pid in (".", "..") or not _SAFE_PAPER_ID_RE.fullmatch(pid):
            raise ValueError(f"{target}: invalid paper_id key {pid!r}")
        if not isinstance(rec, dict):
            raise ValueError(f"{target}: entry for {pid!r} must be a mapping")
        max_errors = rec.get("max_errors")
        if not isinstance(max_errors, int) or isinstance(max_errors, bool) or max_errors < 1:
            raise ValueError(f"{target}: {pid}.max_errors must be a positive integer, got {max_errors!r}")
        reasons = rec.get("reasons")
        if (
            not isinstance(reasons, list)
            or not reasons
            or any(not isinstance(r, str) or r not in KAN116_LEGACY_REASON_TAGS for r in reasons)
        ):
            raise ValueError(f"{target}: {pid}.reasons must be a non-empty list of valid KAN-116 reason tags")
        exclusions[pid] = max_errors

    paper_count = doc.get("paper_count")
    if not isinstance(paper_count, int) or isinstance(paper_count, bool) or paper_count != len(exclusions):
        raise ValueError(
            f"{target}: paper_count ({paper_count!r}) does not match len(papers) ({len(exclusions)})"
        )
    total_max_errors = doc.get("total_max_errors")
    expected_total = sum(exclusions.values())
    if (
        not isinstance(total_max_errors, int)
        or isinstance(total_max_errors, bool)
        or total_max_errors != expected_total
    ):
        raise ValueError(
            f"{target}: total_max_errors ({total_max_errors!r}) does not match sum(max_errors) ({expected_total})"
        )
    return exclusions


def check_stored_paper_exclusions(
    paper_id: str,
    out: Mapping[str, Any],
    exclusions: Mapping[str, int],
) -> list[str]:
    """Validate one ``check_entry`` / ``check-paper --json`` result under at-most legacy exclusion rules."""
    result = out.get("result")
    errors = out.get("errors") or []

    if paper_id not in exclusions:
        if result in ("passed", "not checked") and not errors:
            return []
        return [
            f"{paper_id}: unexpected check result {result!r} with {len(errors)} error(s) "
            f"(not in legacy exclusions): {errors[:3]}"
        ]

    max_errors = exclusions[paper_id]
    if result in ("passed", "not checked") and not errors:
        return []
    if result != "refused":
        return [
            f"{paper_id}: unexpected check result {result!r} "
            f"(expected 'passed', 'not checked', or KAN-116 'refused' <= {max_errors})"
        ]
    non_kan116 = [
        err
        for err in errors
        if not (
            isinstance(err, dict)
            and err.get("kind") == "FORMAT"
            and is_kan116_unresolved_error(err.get("message"))
        )
    ]
    if non_kan116:
        return [
            f"{paper_id}: refused with {len(non_kan116)} non-KAN-116 error(s) "
            f"that legacy exclusions never waive: {non_kan116[:3]}"
        ]
    if len(errors) > max_errors:
        return [
            f"{paper_id}: has {len(errors)} strict KAN-116 error(s), exceeding legacy max_errors={max_errors}"
        ]
    return []


def discover_stored_paper_dirs(papers_root: Path) -> list[Path]:
    """Return sorted unique entry directories under ``papers_root`` containing an entry YAML file."""
    root = Path(papers_root)
    if not root.is_dir():
        raise FileNotFoundError(f"papers_root missing: {root}")
    found: set[Path] = set()
    for name in ("paper.yaml", "experiments.yaml", "claims.yaml"):
        for path in root.rglob(name):
            found.add(path.parent)
    return sorted(found)


def check_stored_paper_dir(
    entry_dir: Path,
    exclusions: Mapping[str, int],
) -> tuple[list[str], int]:
    """Run ``check-paper --no-fetch --json`` on one paper folder under at-most legacy exclusion rules."""
    from a4b import check_paper

    pid = entry_dir.name
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = check_paper.main([str(entry_dir), "--no-fetch", "--json"])
    if rc not in (0, 1, 2):
        return [f"{entry_dir}: a4b check-paper exited {rc} (expected 0, 1, or 2)"], 0
    raw = buf.getvalue().strip()
    try:
        out = json.loads(raw)
    except ValueError as exc:
        return [f"{entry_dir}: invalid JSON output from check-paper: {exc}"], 0
    if not isinstance(out, dict):
        return [f"{entry_dir}: non-object JSON output from check-paper"], 0

    problems = check_stored_paper_exclusions(pid, out, exclusions)
    if problems:
        return [f"{entry_dir}: {p}" for p in problems], len(out.get("errors") or [])
    return [], len(out.get("errors") or [])


def check_stored_papers(
    papers_root: Path,
    *,
    repo_root: Path | None = None,
    exclusions_path: Path | None = None,
    exclusions: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Run ``check-paper --no-fetch --json`` across ``papers_root`` with at-most legacy exclusion enforcement."""
    loaded = (
        dict(exclusions)
        if exclusions is not None
        else load_kan116_legacy_exclusions(repo_root, path=exclusions_path)
    )
    dirs = discover_stored_paper_dirs(papers_root)
    failures: list[str] = []
    clean_count = 0
    legacy_covered_count = 0
    legacy_migrated_count = 0

    for entry_dir in dirs:
        pid = entry_dir.name
        problems, n_errors = check_stored_paper_dir(entry_dir, loaded)
        if problems:
            failures.extend(problems)
            continue

        if n_errors == 0:
            clean_count += 1
            if pid in loaded:
                legacy_migrated_count += 1
        else:
            legacy_covered_count += 1

    return {
        "total": len(dirs),
        "clean_count": clean_count,
        "legacy_covered_count": legacy_covered_count,
        "legacy_migrated_count": legacy_migrated_count,
        "failed_count": len(failures),
        "failures": failures,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path("."), help="Repository root containing registry/")
    parser.add_argument("--papers-root", type=Path, default=None, help="Papers directory (default: <repo-root>/papers)")
    parser.add_argument("--paper-dir", type=Path, default=None, help="Single paper directory to validate against exclusions")
    parser.add_argument("--exclusions", type=Path, default=None, help="Explicit kan116_legacy_exclusions.yaml path")
    parser.add_argument("--validate-only", action="store_true", help="Validate kan116_legacy_exclusions.yaml and exit")
    args = parser.parse_args(argv)

    if args.validate_only:
        loaded = load_kan116_legacy_exclusions(args.repo_root, path=args.exclusions)
        print(f"legacy exclusions: papers={len(loaded)} total_max_errors={sum(loaded.values())}")
        return 0

    if args.paper_dir is not None:
        loaded = load_kan116_legacy_exclusions(args.repo_root, path=args.exclusions)
        problems, n_errors = check_stored_paper_dir(args.paper_dir, loaded)
        for msg in problems:
            print(f"::error::{msg}", file=sys.stderr)
        if not problems and args.paper_dir.name in loaded:
            print(
                f"legacy exclusion check: {args.paper_dir.name} "
                f"({n_errors}/{loaded[args.paper_dir.name]} KAN-116 error(s))"
            )
        return 1 if problems else 0

    papers_root = args.papers_root if args.papers_root is not None else (args.repo_root / "papers")
    summary = check_stored_papers(
        papers_root,
        repo_root=args.repo_root,
        exclusions_path=args.exclusions,
    )
    print(
        f"stored paper check: total={summary['total']} clean={summary['clean_count']} "
        f"legacy_covered={summary['legacy_covered_count']} "
        f"legacy_migrated={summary['legacy_migrated_count']} failed={summary['failed_count']}"
    )
    for msg in summary["failures"]:
        print(f"::error::{msg}", file=sys.stderr)
    return 1 if summary["failed_count"] else 0


if __name__ == "__main__":
    sys.exit(main())
