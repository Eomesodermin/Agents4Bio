#!/usr/bin/env python3
"""Synchronize the server's local repo checkout and atomically rebuild registry_v1.sqlite on change."""

from __future__ import annotations

import argparse
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from typing import Any, Callable

DEFAULT_REMOTE = "origin"
DEFAULT_BRANCH = "main"
_SAFE_GIT_NAME_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_SQLITE_SUFFIXES = frozenset({".sqlite", ".db"})
# Strict code runs whenever deploy_root or index_python is configured: never fall back to repo_root/src.
_REBUILD_CODE_STRICT = (
    "import sys\n"
    "from pathlib import Path\n"
    "from a4b.registry import Registry\n"
    "Registry.load(repo_root=Path(sys.argv[1]))\n"
)
_REBUILD_CODE = (
    "import sys\n"
    "from pathlib import Path\n"
    "repo_root = Path(sys.argv[1])\n"
    "try:\n"
    "    from a4b.registry import Registry\n"
    "except ImportError:\n"
    "    sys.path.insert(0, str(repo_root / 'src'))\n"
    "    from a4b.registry import Registry\n"
    "Registry.load(repo_root=repo_root)\n"
)
_DIGEST_CODE_STRICT = (
    "import sys\n"
    "from pathlib import Path\n"
    "from a4b.registry import compute_v1_index_plan\n"
    "reg_dir = Path(sys.argv[1]) / 'registry'\n"
    "print(compute_v1_index_plan(reg_dir, reg_dir / 'seed_terms.yaml')['digest'])\n"
)
_DIGEST_CODE = (
    "import sys\n"
    "from pathlib import Path\n"
    "repo_root = Path(sys.argv[1])\n"
    "try:\n"
    "    from a4b.registry import compute_v1_index_plan\n"
    "except ImportError:\n"
    "    sys.path.insert(0, str(repo_root / 'src'))\n"
    "    from a4b.registry import compute_v1_index_plan\n"
    "reg_dir = repo_root / 'registry'\n"
    "print(compute_v1_index_plan(reg_dir, reg_dir / 'seed_terms.yaml')['digest'])\n"
)
_REQUIRED_INDEX_TABLES = frozenset(
    {
        "meta",
        "terms",
        "keys",
        "taxa",
        "taxon_keys",
        "orthologs",
        "ortholog_files",
        "term_parents",
        "set_members",
        "term_equivalences",
        "non_open_layers",
    }
)


class SyncError(RuntimeError):
    """Raised when repo sync or registry index rebuild fails."""


class SyncLockHeldError(SyncError):
    """Raised when the sync lock file is already held by another process."""


def _validate_git_name(val: str, label: str) -> str:
    clean = val.strip()
    if (
        not clean
        or clean.startswith("-")
        or ".." in clean
        or "//" in clean
        or not _SAFE_GIT_NAME_RE.fullmatch(clean)
    ):
        raise SyncError(f"invalid {label}: {val!r}")
    return clean


def _run_git(
    cmd: list[str], env: dict[str, str], timeout: int
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
        check=False,
    )


def _git(repo_root: Path, *args: str, check: bool = True, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        "GIT_TERMINAL_PROMPT": "0",
    }
    cmd = ["git", "-C", str(repo_root), "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args]
    try:
        proc = _run_git(cmd, env, timeout)
    except subprocess.TimeoutExpired as exc:
        raise SyncError(f"git {' '.join(args)} timed out after {timeout}s") from exc
    if check and proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip()
        raise SyncError(f"git {' '.join(args)} failed (rc={proc.returncode}): {err[:400]}")
    return proc


def _resolve_git_dir(repo_root: Path) -> Path:
    raw = _git(repo_root, "rev-parse", "--git-dir").stdout.strip()
    p = Path(raw)
    return p if p.is_absolute() else (repo_root / p).resolve()


def _rev_parse_tree(repo_root: Path, tree_spec: str) -> str | None:
    proc = _git(repo_root, "rev-parse", "--verify", "--quiet", tree_spec, check=False)
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha or None


def _acquire_sync_lock(lock_path: Path) -> Any:
    if lock_path.is_symlink():
        raise SyncError(f"refusing symlinked lock file: {lock_path}")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    fh = os.fdopen(fd, "r+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        fh.close()
        if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            raise SyncLockHeldError(f"another sync_repo process holds {lock_path}") from exc
        raise SyncError(f"failed to lock {lock_path}: {exc}") from exc
    return fh


def _resolve_index_python(deploy_root: Path | None, index_python: str | Path | None) -> str:
    """Resolve Python interpreter for index operations; fail loudly if configured path is missing."""
    if index_python is not None and str(index_python).strip():
        cand = Path(str(index_python).strip())
        if not cand.is_file():
            raise SyncError(f"index python interpreter not found: {cand}")
        return str(cand)
    if deploy_root is not None:
        venv_py = deploy_root / "current" / "venv" / "bin" / "python"
        if venv_py.is_file():
            return str(venv_py)
        raise SyncError(f"deploy venv python interpreter not found: {venv_py}")
    return sys.executable


def _index_python_env(*, staged_db: Path | None = None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if staged_db is not None:
        env["A4B_REGISTRY_INDEX"] = str(staged_db)
    tax_dir = os.environ.get("A4B_TAXONOMY_DIR", "").strip()
    if tax_dir:
        env["A4B_TAXONOMY_DIR"] = tax_dir
    return env


def _is_strict_index_python(deploy_root: Path | None, index_python: str | Path | None) -> bool:
    has_deploy = deploy_root is not None and bool(str(deploy_root).strip())
    has_python = index_python is not None and bool(str(index_python).strip())
    return has_deploy or has_python


def _expected_index_digest(
    repo_root: Path,
    *,
    deploy_root: Path | None = None,
    index_python: str | Path | None = None,
) -> str:
    py_bin = _resolve_index_python(deploy_root, index_python)
    code = _DIGEST_CODE_STRICT if _is_strict_index_python(deploy_root, index_python) else _DIGEST_CODE
    try:
        proc = subprocess.run(
            [py_bin, "-P", "-c", code, str(repo_root)],
            capture_output=True,
            text=True,
            env=_index_python_env(),
            timeout=120,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise SyncError("registry index digest check timed out after 120s") from exc
    if proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip()
        raise SyncError(f"registry index digest check failed (rc={proc.returncode}): {err[:400]}")
    digest = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
    if not digest:
        raise SyncError("registry index digest check returned empty output")
    return digest


def _read_index_digest(index_path: Path) -> tuple[bool, str | None]:
    if index_path.is_symlink() or not index_path.is_file() or index_path.stat().st_size == 0:
        return False, None
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{index_path}?mode=ro", uri=True)
        qc = conn.execute("PRAGMA quick_check").fetchone()
        if not qc or qc[0] != "ok":
            return False, None
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if not _REQUIRED_INDEX_TABLES.issubset(tables):
            return False, None
        row = conn.execute("SELECT v FROM meta WHERE k='snapshot_sha256_format'").fetchone()
        return True, (str(row[0]) if row and row[0] is not None else None)
    except sqlite3.Error:
        return False, None
    finally:
        if conn is not None:
            conn.close()


def _read_pending_rebuild(state_path: Path, index_key: str) -> bool:
    if state_path.is_symlink():
        raise SyncError(f"refusing symlinked sync state file: {state_path}")
    if not state_path.exists():
        return False
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SyncError(f"corrupt sync state file {state_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise SyncError(f"malformed sync state file {state_path}: expected JSON object")
    return bool(data.get(index_key))


def _set_pending_rebuild(state_path: Path, index_key: str, pending: bool) -> None:
    if state_path.is_symlink():
        raise SyncError(f"refusing symlinked sync state file: {state_path}")
    data: dict[str, Any] = {}
    if state_path.exists():
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            data = raw
    if pending:
        data[index_key] = True
    else:
        data.pop(index_key, None)
    fd, tmp_name = tempfile.mkstemp(dir=state_path.parent, prefix=".sync_state_")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, sort_keys=True)
        os.replace(tmp_path, state_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _cleanup_stale_staging_dirs(index_parent: Path) -> None:
    if not index_parent.is_dir():
        return
    for entry in index_parent.glob(".registry_sync_*"):
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)


def _default_rebuild_index(
    repo_root: Path,
    staged_db: Path,
    *,
    deploy_root: Path | None = None,
    index_python: str | Path | None = None,
) -> None:
    py_bin = _resolve_index_python(deploy_root, index_python)
    code = _REBUILD_CODE_STRICT if _is_strict_index_python(deploy_root, index_python) else _REBUILD_CODE
    try:
        proc = subprocess.run(
            [py_bin, "-P", "-c", code, str(repo_root)],
            capture_output=True,
            text=True,
            env=_index_python_env(staged_db=staged_db),
            timeout=600,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise SyncError("registry index rebuild timed out after 600s") from exc
    if proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip()
        raise SyncError(f"registry index rebuild failed (rc={proc.returncode}): {err[:400]}")


def _validate_index_path(raw_index: str | Path | None) -> Path | None:
    if raw_index is None or not str(raw_index).strip():
        return None
    p = Path(str(raw_index).strip())
    if p.is_symlink():
        raise SyncError(f"refusing symlinked registry index path: {p}")
    if p.is_dir():
        raise SyncError(f"registry index path must be a file, not a directory: {p}")
    if p.suffix.lower() not in _SQLITE_SUFFIXES:
        raise SyncError(f"registry index path must end with .sqlite or .db: {p}")
    return p


def sync_repo(
    repo_root: str | Path,
    *,
    remote: str = DEFAULT_REMOTE,
    branch: str = DEFAULT_BRANCH,
    registry_index: str | Path | None = None,
    deploy_root: str | Path | None = None,
    index_python: str | Path | None = None,
    lock_file: str | Path | None = None,
    rebuild_fn: Callable[[Path, Path], None] | None = None,
) -> dict[str, Any]:
    """Fetch and fast-forward `repo_root`, rebuilding `registry_index` atomically if needed or stale."""
    rpath = Path(repo_root)
    if rpath.is_symlink() or not rpath.is_dir():
        raise SyncError(f"repo root must be a real directory: {rpath}")
    clean_remote = _validate_git_name(remote, "remote")
    clean_branch = _validate_git_name(branch, "branch")
    index_path = _validate_index_path(registry_index)
    dpath = Path(deploy_root) if deploy_root is not None and str(deploy_root).strip() else None

    git_dir = _resolve_git_dir(rpath)
    lpath = Path(lock_file) if lock_file is not None else (git_dir / "a4b-repo-sync.lock")
    lock_fh = _acquire_sync_lock(lpath)
    try:
        if index_path is not None:
            _cleanup_stale_staging_dirs(index_path.parent)

        dirty = _git(rpath, "status", "--porcelain").stdout.strip()
        if dirty:
            raise SyncError(f"refusing sync on dirty working tree: {dirty.splitlines()[0][:200]}")

        cur_branch = _git(rpath, "symbolic-ref", "--short", "HEAD").stdout.strip()
        if cur_branch != clean_branch:
            raise SyncError(f"expected checked-out branch {clean_branch!r}, got {cur_branch!r}")

        old_head = _git(rpath, "rev-parse", "--verify", "HEAD").stdout.strip()
        old_reg_tree = _rev_parse_tree(rpath, f"{old_head}:registry")

        index_missing = index_path is not None and not index_path.exists()
        state_path = git_dir / "a4b-repo-sync-pending.json"
        index_key = str(index_path.resolve()) if index_path is not None else ""
        pending_rebuild = False
        if index_path is not None:
            pending_rebuild = _read_pending_rebuild(state_path, index_key)

        tracking_ref = f"refs/remotes/{clean_remote}/{clean_branch}"
        _git(rpath, "fetch", "--prune", "--no-tags", clean_remote)
        _git(rpath, "merge", "--ff-only", tracking_ref)

        new_head = _git(rpath, "rev-parse", "--verify", "HEAD").stdout.strip()
        tracking_head = _git(rpath, "rev-parse", "--verify", tracking_ref).stdout.strip()
        if new_head != tracking_head:
            raise SyncError(
                f"HEAD ({new_head[:12]}) does not match {tracking_ref} ({tracking_head[:12]}); "
                "remote branch may have been rewound"
            )
        new_reg_tree = _rev_parse_tree(rpath, f"{new_head}:registry")

        registry_changed = old_reg_tree != new_reg_tree
        index_stale = False
        if index_path is not None and not index_missing:
            db_ok, actual_digest = _read_index_digest(index_path)
            if pending_rebuild or not db_ok:
                index_stale = True
            elif rebuild_fn is None and (rpath / "registry" / "registry_v1_sources.yaml").is_file():
                expected_digest = _expected_index_digest(
                    rpath,
                    deploy_root=dpath,
                    index_python=index_python,
                )
                if actual_digest != expected_digest:
                    index_stale = True

        should_rebuild = index_path is not None and (registry_changed or index_missing or index_stale)

        if should_rebuild and index_path is not None:
            index_path.parent.mkdir(parents=True, exist_ok=True)
            _set_pending_rebuild(state_path, index_key, True)
            stage_dir = Path(tempfile.mkdtemp(dir=index_path.parent, prefix=".registry_sync_"))
            os.chmod(stage_dir, 0o700)
            staged_db = stage_dir / "registry_v1.sqlite"
            try:
                if rebuild_fn is not None:
                    rebuild_fn(rpath, staged_db)
                else:
                    _default_rebuild_index(
                        rpath,
                        staged_db,
                        deploy_root=dpath,
                        index_python=index_python,
                    )
                if staged_db.is_symlink() or not staged_db.is_file() or staged_db.stat().st_size == 0:
                    raise SyncError(f"rebuilt registry index missing or empty: {staged_db}")
                os.chmod(staged_db, 0o644)
                os.replace(staged_db, index_path)
                _set_pending_rebuild(state_path, index_key, False)
            finally:
                shutil.rmtree(stage_dir, ignore_errors=True)

        return {
            "status": "ok",
            "repo_root": str(rpath),
            "old_head": old_head,
            "new_head": new_head,
            "updated": old_head != new_head,
            "old_registry_tree": old_reg_tree,
            "new_registry_tree": new_reg_tree,
            "registry_changed": registry_changed,
            "index_missing": index_missing,
            "index_stale": index_stale,
            "index_rebuilt": should_rebuild,
            "registry_index": str(index_path) if index_path is not None else None,
        }
    finally:
        lock_fh.close()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sync server repo checkout (fetch + ff-only merge) and rebuild registry SQLite index on change."
    )
    parser.add_argument(
        "--repo-root",
        default=os.environ.get("A4B_SYNC_REPO_ROOT") or os.environ.get("A4B_SUBMIT_REPO_ROOT"),
        help="Path to local git checkout (env A4B_SYNC_REPO_ROOT or A4B_SUBMIT_REPO_ROOT)",
    )
    parser.add_argument(
        "--remote",
        default=os.environ.get("A4B_SYNC_REMOTE", DEFAULT_REMOTE),
        help=f"Git remote to fetch (default: {DEFAULT_REMOTE})",
    )
    parser.add_argument(
        "--branch",
        default=os.environ.get("A4B_SYNC_BRANCH", DEFAULT_BRANCH),
        help=f"Branch to fast-forward merge (default: {DEFAULT_BRANCH})",
    )
    parser.add_argument(
        "--registry-index",
        default=os.environ.get("A4B_REGISTRY_INDEX", ""),
        help="Path to registry_v1.sqlite (env A4B_REGISTRY_INDEX)",
    )
    parser.add_argument(
        "--deploy-root",
        default=os.environ.get("A4B_DEPLOY_ROOT", ""),
        help="Deploy root containing current/venv/bin/python (env A4B_DEPLOY_ROOT)",
    )
    parser.add_argument(
        "--index-python",
        default=os.environ.get("A4B_SYNC_INDEX_PYTHON", ""),
        help="Explicit Python executable for rebuilding registry_v1.sqlite",
    )
    parser.add_argument(
        "--lock-file",
        default=None,
        help="Lock file path (default: <git-dir>/a4b-repo-sync.lock)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if not args.repo_root or not str(args.repo_root).strip():
        print("sync_repo failed: --repo-root (or A4B_SYNC_REPO_ROOT) is required", file=sys.stderr)
        return 2
    try:
        summary = sync_repo(
            args.repo_root,
            remote=args.remote,
            branch=args.branch,
            registry_index=args.registry_index or None,
            deploy_root=args.deploy_root or None,
            index_python=args.index_python or None,
            lock_file=args.lock_file,
        )
    except (SyncError, OSError, ValueError) as exc:
        print(f"sync_repo failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
