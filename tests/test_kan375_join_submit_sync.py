"""KAN-375: docs/JOIN.md & website submit-api workflow updates + server/sync_repo.py & a4b-repo-sync units."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "server"))
sys.path.insert(0, str(REPO_ROOT))

import sync_repo  # noqa: E402
import web.build as web_build  # noqa: E402
import web.home_pages as home_pages  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, stage_synth_kan129_papers  # noqa: E402

pytestmark = pytest.mark.usefixtures("no_network")


def _git(repo: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test.invalid",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test.invalid",
    }
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return proc.stdout.strip()


def _init_bare_and_clone(tmp_path: Path) -> tuple[Path, Path, Path]:
    remote = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    clone = tmp_path / "a4b-repo"
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "init", "--initial-branch=main", str(seed)], check=True, capture_output=True)
    (seed / "registry").mkdir()
    (seed / "registry" / "seed_terms.yaml").write_text("registry_version: '2026.12'\nterms: []\n", encoding="utf-8")
    (seed / "papers").mkdir()
    (seed / "papers" / "README.md").write_text("papers\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "initial")
    _git(seed, "remote", "add", "origin", str(remote))
    _git(seed, "push", "-u", "origin", "main")
    subprocess.run(["git", "clone", "--branch", "main", str(remote), str(clone)], check=True, capture_output=True)
    return remote, seed, clone


def _write_fake_sqlite(path: Path, marker: str) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)")
        conn.execute("INSERT INTO meta VALUES ('marker', ?)", (marker,))
        conn.commit()
    finally:
        conn.close()


def _read_sqlite_marker(path: Path) -> str:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        row = conn.execute("SELECT v FROM meta WHERE k='marker'").fetchone()
        assert row is not None
        return str(row[0])
    finally:
        conn.close()


def test_join_md_and_curate_playbook_two_path_submit_api_docs() -> None:
    join_bytes = (REPO_ROOT / "docs" / "JOIN.md").read_bytes()
    assert len(join_bytes) < 25_000
    assert len(join_bytes) <= 24_800
    join_txt = join_bytes.decode("utf-8")

    for needle in (
        "a4b submit-api papers/<shard>/PMC<id>",
        "https://agents4bio.com/api/v1/submit",
        "A4B_SUBMIT_TOKEN",
        "GITHUB_TOKEN",
        "zero-scope",
        "Never ask users for full-repo tokens",
        "a4b check-paper",
        "GitHub PR path",
        "reviews/",
        "confirmations/",
        "reproductions/",
        "dataset_spec.yaml",
        "samples.tsv",
        "Fall back to the GitHub PR path",
    ):
        assert needle in join_txt, f"docs/JOIN.md missing {needle!r}"
    assert "gh auth` read identity" not in join_txt

    curate_txt = (REPO_ROOT / "docs" / "playbooks" / "curate.md").read_text(encoding="utf-8")
    assert "a4b submit-api papers/<shard>/PMC<id>" in curate_txt
    assert "A4B_SUBMIT_TOKEN" in curate_txt
    assert "https://agents4bio.com/api/v1/submit" in curate_txt


def test_web_templates_reflect_submit_api_and_preserve_join_page(
    tmp_path: Path, views_dir: Path, synth_reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    exp_dir = tmp_path / "export"
    site_dir = tmp_path / "dist"
    stage_synth_kan129_papers(tmp_path, licence="CC-BY-4.0")
    export_site_data([SYNTH_DISEASE], papers_root, views_dir, exp_dir, include_share_alike=False, reg=synth_reg)
    export = web_build.load_checked_export(exp_dir, REPO_ROOT)

    home_inline = home_pages._render_home_body(export, "2026-12-17T00:00:00Z", include_inline_join_summary=True)
    for token in (
        'href="/join/"',
        "a4b submit-api",
        "GitHub pull request",
    ):
        assert token in home_inline, f"home_body.html missing {token!r}"
    assert "https://agents4bio.com/api/v1/submit" not in home_inline
    assert "A4B_SUBMIT_TOKEN" not in home_inline
    join_para = re.search(r'<section id="join-guide".*?<p class="muted">(.*?)</p>', home_inline, flags=re.S)
    assert join_para is not None
    plain_words = re.sub(r"<[^>]+>", " ", join_para.group(1)).split()
    assert len(plain_words) <= 45

    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT, site_url="https://agents4bio.com")
    join_html = (site_dir / "join" / "index.html").read_text(encoding="utf-8")
    for token in (
        "<h2>Before you start</h2>",
        "<h2>What happens</h2>",
        "A4B_SUBMIT_TOKEN",
        "a4b submit-api",
        "https://agents4bio.com/api/v1/submit",
        "zero-scope GitHub personal access token",
        "gh auth login",
        "gh pr create",
    ):
        assert token in join_html, f"join/index.html missing {token!r}"
    assert "submit service" not in join_html.lower()

    join_body_only = web_build._render_join_body("https://agents4bio.com", join_md="# Join\n\nBody.\n")
    assert "~5 min" not in join_body_only
    assert "a4b submit-api" in join_body_only


def test_sync_repo_ff_only_registry_change_detection_and_atomic_rebuild(tmp_path: Path) -> None:
    _, seed, clone = _init_bare_and_clone(tmp_path)
    idx_path = tmp_path / "var_lib_a4b_submit" / "registry_v1.sqlite"
    builds: list[str] = []

    def fake_build(repo_root: Path, staged_db: Path) -> None:
        head = _git(repo_root, "rev-parse", "HEAD")
        builds.append(head)
        _write_fake_sqlite(staged_db, marker=head)

    # 1. Missing index triggers initial atomic build
    res1 = sync_repo.sync_repo(clone, registry_index=idx_path, rebuild_fn=fake_build)
    assert res1["status"] == "ok"
    assert res1["updated"] is False
    assert res1["registry_changed"] is False
    assert res1["index_missing"] is True
    assert res1["index_rebuilt"] is True
    assert idx_path.is_file()
    assert (idx_path.stat().st_mode & 0o777) == 0o644
    assert not list(idx_path.parent.glob(".registry_sync_*"))
    assert len(builds) == 1
    first_ino = idx_path.stat().st_ino
    assert _read_sqlite_marker(idx_path) == res1["new_head"]

    # 2. Upstream commit touching only papers/ fast-forwards WITHOUT rebuilding registry_v1.sqlite
    (seed / "papers" / "new_paper.txt").write_text("paper\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "add paper")
    _git(seed, "push", "origin", "main")

    res2 = sync_repo.sync_repo(clone, registry_index=idx_path, rebuild_fn=fake_build)
    assert res2["updated"] is True
    assert res2["registry_changed"] is False
    assert res2["index_missing"] is False
    assert res2["index_rebuilt"] is False
    assert len(builds) == 1
    assert idx_path.stat().st_ino == first_ino
    assert (clone / "papers" / "new_paper.txt").is_file()

    # 3. No-op sync when already at origin/main and index exists -> no rebuild
    res3 = sync_repo.sync_repo(clone, registry_index=idx_path, rebuild_fn=fake_build)
    assert res3["updated"] is False
    assert res3["index_rebuilt"] is False
    assert len(builds) == 1

    # 4. Upstream commit touching registry/ triggers atomic os.replace rebuild
    (seed / "registry" / "seed_terms.yaml").write_text("registry_version: '2026.12b'\nterms: []\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "update registry")
    _git(seed, "push", "origin", "main")

    res4 = sync_repo.sync_repo(clone, registry_index=idx_path, rebuild_fn=fake_build)
    assert res4["updated"] is True
    assert res4["registry_changed"] is True
    assert res4["index_rebuilt"] is True
    assert len(builds) == 2
    assert idx_path.stat().st_ino != first_ino
    assert _read_sqlite_marker(idx_path) == res4["new_head"]
    assert not list(idx_path.parent.glob(".registry_sync_*"))

    # 5. Failed rebuild preserves previous intact index and cleans staging dir
    (seed / "registry" / "seed_terms.yaml").write_text("registry_version: '2026.12c'\nterms: []\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "update registry again")
    _git(seed, "push", "origin", "main")

    def boom(_repo_root: Path, staged_db: Path) -> None:
        staged_db.write_bytes(b"half-written-corrupt")
        raise RuntimeError("simulated build crash")

    with pytest.raises(RuntimeError, match="simulated build crash"):
        sync_repo.sync_repo(clone, registry_index=idx_path, rebuild_fn=boom)
    assert _read_sqlite_marker(idx_path) == res4["new_head"]
    assert not list(idx_path.parent.glob(".registry_sync_*"))

    # 6. End-to-end CLI subprocess (python3 -I) using synthetic minimal src/a4b/registry.py in seed repo
    (seed / "src" / "a4b").mkdir(parents=True)
    (seed / "src" / "a4b" / "__init__.py").write_text("", encoding="utf-8")
    (seed / "src" / "a4b" / "registry.py").write_text(
        "import os, sqlite3\n"
        "from pathlib import Path\n"
        "class Registry:\n"
        "    @classmethod\n"
        "    def load(cls, repo_root=None):\n"
        "        idx = Path(os.environ['A4B_REGISTRY_INDEX'])\n"
        "        conn = sqlite3.connect(idx)\n"
        "        conn.execute('CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)')\n"
        "        conn.execute('INSERT INTO meta VALUES (\"marker\", \"cli_built\")')\n"
        "        conn.commit()\n"
        "        conn.close()\n",
        encoding="utf-8",
    )
    (seed / "registry" / "seed_terms.yaml").write_text("registry_version: '2026.12d'\nterms: []\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "add minimal registry stub")
    _git(seed, "push", "origin", "main")

    cli_idx = tmp_path / "cli_state" / "registry_v1.sqlite"
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            str(REPO_ROOT / "server" / "sync_repo.py"),
            "--repo-root",
            str(clone),
            "--registry-index",
            str(cli_idx),
            "--index-python",
            sys.executable,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout)
    assert out["index_rebuilt"] is True
    assert _read_sqlite_marker(cli_idx) == "cli_built"


def test_sync_repo_fails_loudly_on_dirty_tree_diverged_history_symlink_and_lock(tmp_path: Path) -> None:
    _, seed, clone = _init_bare_and_clone(tmp_path)
    idx_path = tmp_path / "state" / "registry_v1.sqlite"

    # Untracked file makes repo dirty -> refuse loudly and exit 1 from CLI
    dirty_file = clone / "untracked.tmp"
    dirty_file.write_text("dirty\n", encoding="utf-8")
    with pytest.raises(sync_repo.SyncError, match="dirty working tree"):
        sync_repo.sync_repo(clone, registry_index=idx_path, rebuild_fn=lambda r, s: _write_fake_sqlite(s, "x"))
    proc_dirty = subprocess.run(
        [
            sys.executable,
            "-I",
            str(REPO_ROOT / "server" / "sync_repo.py"),
            "--repo-root",
            str(clone),
            "--registry-index",
            str(idx_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_dirty.returncode == 1
    assert "dirty working tree" in proc_dirty.stderr
    assert not idx_path.exists()
    dirty_file.unlink()

    # Diverged local commit -> git merge --ff-only fails loudly
    (seed / "papers" / "upstream.txt").write_text("up\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "upstream")
    _git(seed, "push", "origin", "main")

    (clone / "papers" / "local.txt").write_text("local\n", encoding="utf-8")
    _git(clone, "add", "-A")
    _git(clone, "commit", "-m", "local diverge")
    with pytest.raises(sync_repo.SyncError, match="ff-only"):
        sync_repo.sync_repo(clone, registry_index=idx_path)

    # Reset back to origin/main, then test wrong branch
    _git(clone, "reset", "--hard", "origin/main")
    _git(clone, "checkout", "-b", "other-branch")
    with pytest.raises(sync_repo.SyncError, match="expected checked-out branch 'main'"):
        sync_repo.sync_repo(clone, registry_index=idx_path)
    _git(clone, "checkout", "main")

    # Symlinked registry index refused
    sym_idx = tmp_path / "sym.sqlite"
    sym_idx.symlink_to(tmp_path / "target.sqlite")
    with pytest.raises(sync_repo.SyncError, match="symlinked"):
        sync_repo.sync_repo(clone, registry_index=sym_idx)

    # Exclusive lock held -> SyncLockHeldError
    lock_path = clone / ".git" / "a4b-repo-sync.lock"
    with lock_path.open("w+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with pytest.raises(sync_repo.SyncLockHeldError, match="holds"):
                sync_repo.sync_repo(clone, registry_index=idx_path)
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def test_repo_sync_systemd_units_and_readme() -> None:
    svc = (REPO_ROOT / "server" / "systemd" / "a4b-repo-sync.service").read_text(encoding="utf-8")
    tmr = (REPO_ROOT / "server" / "systemd" / "a4b-repo-sync.timer").read_text(encoding="utf-8")
    readme = (REPO_ROOT / "server" / "README.md").read_text(encoding="utf-8")

    for directive in (
        "Type=oneshot",
        "UMask=0077",
        "NoNewPrivileges=yes",
        "PrivateTmp=yes",
        "ProtectHome=read-only",
        "ReadWritePaths=%h/a4b-repo -/var/lib/a4b-submit",
        "InaccessiblePaths=-%h/.config/a4b/submit-flush.env -%h/a4b-submit/repo -%h/.git-credentials -%h/.ssh",
        "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX",
        "MemoryMax=1G",
        "TasksMax=256",
        "Environment=A4B_SYNC_SCRIPT=%h/a4b-server/server/sync_repo.py",
        "Environment=A4B_SYNC_REPO_ROOT=%h/a4b-repo",
        "Environment=A4B_REGISTRY_INDEX=/var/lib/a4b-submit/registry_v1.sqlite",
        "EnvironmentFile=-%h/.config/a4b/deploy.env",
        "ExecStart=/usr/bin/python3 -I",
    ):
        assert directive in svc, f"a4b-repo-sync.service missing {directive!r}"

    assert re.findall(r"^ProtectHome=(.*)$", svc, flags=re.M) == ["read-only"]
    assert re.findall(r"^ReadWritePaths=(.*)$", svc, flags=re.M) == ["%h/a4b-repo -/var/lib/a4b-submit"]

    assert "OnUnitActiveSec=5min" in tmr
    assert "Persistent=true" in tmr
    assert "Unit=a4b-repo-sync.service" in tmr

    assert "a4b-repo-sync.timer" in readme
    assert "server/sync_repo.py" in readme


def test_sync_repo_hardening_tag_shadow_retry_hook_rewind_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, seed, clone = _init_bare_and_clone(tmp_path)
    idx_path = tmp_path / "state" / "registry_v1.sqlite"

    # B1: fetched tag named origin/main pointing at a side branch must not shadow refs/remotes/origin/main
    main_sha = _git(seed, "rev-parse", "HEAD")
    _git(seed, "checkout", "-b", "side")
    (seed / "papers" / "side.txt").write_text("side\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "side")
    side_sha = _git(seed, "rev-parse", "HEAD")
    _git(seed, "tag", "origin/main", side_sha)
    _git(seed, "push", "origin", "side", "refs/tags/origin/main")
    _git(seed, "checkout", "main")

    res_tag = sync_repo.sync_repo(clone, registry_index=idx_path, rebuild_fn=lambda r, s: _write_fake_sqlite(s, "v1"))
    assert _git(clone, "rev-parse", "HEAD") == main_sha
    assert res_tag["new_head"] == main_sha

    # Fetch --prune drops deleted remote branches
    _git(seed, "push", "origin", "--delete", "side")
    sync_repo.sync_repo(clone, registry_index=idx_path, rebuild_fn=lambda r, s: _write_fake_sqlite(s, "v1"))
    assert "refs/remotes/origin/side" not in _git(clone, "show-ref")

    # F1: failed rebuild is retried on the very next run even with no new commit, and stale .registry_sync_* cleaned
    (seed / "registry" / "seed_terms.yaml").write_text("registry_version: '2026.12e'\nterms: []\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "reg bump")
    _git(seed, "push", "origin", "main")

    def boom(_r: Path, _s: Path) -> None:
        raise sync_repo.SyncError("simulated disk full")

    with pytest.raises(sync_repo.SyncError, match="simulated disk full"):
        sync_repo.sync_repo(clone, registry_index=idx_path, rebuild_fn=boom)
    assert _read_sqlite_marker(idx_path) == "v1"

    stale_dir = idx_path.parent / ".registry_sync_leftover"
    stale_dir.mkdir()
    (stale_dir / "partial.sqlite").write_bytes(b"partial")

    res_retry = sync_repo.sync_repo(clone, registry_index=idx_path, rebuild_fn=lambda r, s: _write_fake_sqlite(s, "v2"))
    assert res_retry["index_stale"] is True
    assert res_retry["index_rebuilt"] is True
    assert _read_sqlite_marker(idx_path) == "v2"
    assert not stale_dir.exists()

    # F3: local post-merge hook is ignored during fast-forward
    hook_marker = tmp_path / "hook_ran"
    hook = clone / ".git" / "hooks" / "post-merge"
    hook.write_text(f"#!/bin/sh\necho ran > '{hook_marker}'\n", encoding="utf-8")
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
    (seed / "papers" / "hook_test.txt").write_text("h\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "hook test")
    _git(seed, "push", "origin", "main")
    sync_repo.sync_repo(clone, registry_index=idx_path, rebuild_fn=lambda r, s: _write_fake_sqlite(s, "v2"))
    assert not hook_marker.exists()

    # F4: rewound remote is refused loudly
    _git(seed, "reset", "--hard", "HEAD~1")
    _git(seed, "push", "--force", "origin", "main")
    with pytest.raises(sync_repo.SyncError, match="rewound"):
        sync_repo.sync_repo(clone, registry_index=idx_path, rebuild_fn=lambda r, s: _write_fake_sqlite(s, "v2"))
    _git(clone, "reset", "--hard", "refs/remotes/origin/main")

    # Symlinked repo_root and symlinked lock_file refused
    sym_root = tmp_path / "sym-repo"
    sym_root.symlink_to(clone)
    with pytest.raises(sync_repo.SyncError, match="real directory"):
        sync_repo.sync_repo(sym_root)

    sym_lock = tmp_path / "sym.lock"
    sym_lock.symlink_to(tmp_path / "real.lock")
    with pytest.raises(sync_repo.SyncError, match="symlinked lock"):
        sync_repo.sync_repo(clone, lock_file=sym_lock)

    # LOCK_SH held -> SyncLockHeldError (exclusive lock required)
    sh_lock = clone / ".git" / "shared-test.lock"
    with sh_lock.open("w+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        try:
            with pytest.raises(sync_repo.SyncLockHeldError, match="holds"):
                sync_repo.sync_repo(clone, lock_file=sh_lock)
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    # Missing or empty staged DB refused
    missing_idx = tmp_path / "missing_build" / "registry_v1.sqlite"
    with pytest.raises(sync_repo.SyncError, match="missing or empty"):
        sync_repo.sync_repo(clone, registry_index=missing_idx, rebuild_fn=lambda _r, _s: None)
    with pytest.raises(sync_repo.SyncError, match="missing or empty"):
        sync_repo.sync_repo(clone, registry_index=missing_idx, rebuild_fn=lambda _r, s: s.write_bytes(b""))

    # Invalid remote/branch names refused
    for bad in ("-evil", "a..b", "a//b", ""):
        with pytest.raises(sync_repo.SyncError, match="invalid remote"):
            sync_repo.sync_repo(clone, remote=bad)
        with pytest.raises(sync_repo.SyncError, match="invalid branch"):
            sync_repo.sync_repo(clone, branch=bad)

    # Missing CLI --repo-root exits non-zero (2)
    monkeypatch.delenv("A4B_SYNC_REPO_ROOT", raising=False)
    monkeypatch.delenv("A4B_SUBMIT_REPO_ROOT", raising=False)
    assert sync_repo.main([]) == 2


def test_sync_repo_timeouts_isolation_flag_deploy_venv_and_digest_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, seed, clone = _init_bare_and_clone(tmp_path)

    # F2: deploy_root uses current/venv/bin/python when present, and fails loudly when missing
    deploy_root = tmp_path / "deploy"
    with pytest.raises(sync_repo.SyncError, match="deploy venv python interpreter not found"):
        sync_repo._resolve_index_python(deploy_root, None)
    venv_py = deploy_root / "current" / "venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("#!/bin/sh\n", encoding="utf-8")
    assert sync_repo._resolve_index_python(deploy_root, None) == str(venv_py)
    with pytest.raises(sync_repo.SyncError, match="index python interpreter not found"):
        sync_repo._resolve_index_python(None, tmp_path / "no-such-python")

    # -P isolation flag: cwd containing decoy a4b/registry.py must be ignored by _default_rebuild_index
    (seed / "src" / "a4b").mkdir(parents=True)
    (seed / "src" / "a4b" / "__init__.py").write_text("", encoding="utf-8")
    (seed / "src" / "a4b" / "registry.py").write_text(
        "import os, sqlite3\n"
        "from pathlib import Path\n"
        "class Registry:\n"
        "    @classmethod\n"
        "    def load(cls, repo_root=None):\n"
        "        c = sqlite3.connect(os.environ['A4B_REGISTRY_INDEX'])\n"
        "        c.execute('CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)')\n"
        "        c.execute('INSERT INTO meta VALUES (\"marker\", \"iso_ok\")')\n"
        "        c.commit(); c.close()\n"
        "def compute_v1_index_plan(reg_dir, seed):\n"
        "    return {'digest': (reg_dir / 'seed_terms.yaml').read_text(encoding='utf-8').strip()}\n",
        encoding="utf-8",
    )
    (seed / "registry" / "registry_v1_sources.yaml").write_text("sources: []\n", encoding="utf-8")
    (seed / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "stub pkg")
    _git(seed, "push", "origin", "main")
    sync_repo.sync_repo(clone)

    decoy_cwd = tmp_path / "decoy_cwd"
    (decoy_cwd / "a4b").mkdir(parents=True)
    (decoy_cwd / "a4b" / "__init__.py").write_text("", encoding="utf-8")
    (decoy_cwd / "a4b" / "registry.py").write_text("raise RuntimeError('cwd shadowed -P')\n", encoding="utf-8")
    monkeypatch.chdir(decoy_cwd)

    staged = tmp_path / "staged.sqlite"
    sync_repo._default_rebuild_index(clone, staged, index_python=sys.executable)
    assert _read_sqlite_marker(staged) == "iso_ok"

    # F1: snapshot_sha256_format mismatch triggers rebuild when registry_v1_sources.yaml is present
    stale_idx = tmp_path / "digest_state" / "registry_v1.sqlite"
    stale_idx.parent.mkdir(parents=True)
    conn = sqlite3.connect(stale_idx)
    conn.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)")
    conn.execute("INSERT INTO meta VALUES ('snapshot_sha256_format', 'outdated-digest')")
    conn.commit()
    conn.close()
    res_digest = sync_repo.sync_repo(clone, registry_index=stale_idx, index_python=sys.executable)
    assert res_digest["index_stale"] is True
    assert res_digest["index_rebuilt"] is True
    assert _read_sqlite_marker(stale_idx) == "iso_ok"

    # F6: git and rebuild timeouts are passed and TimeoutExpired becomes SyncError
    seen_timeouts: list[Any] = []
    real_run = sync_repo.subprocess.run

    def fake_timeout_run(cmd: list[str], **kwargs: Any) -> Any:
        seen_timeouts.append((cmd[0], kwargs.get("timeout")))
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout") or 1)

    monkeypatch.setattr(sync_repo.subprocess, "run", fake_timeout_run)
    with pytest.raises(sync_repo.SyncError, match="timed out after 120s"):
        sync_repo._git(clone, "status")
    with pytest.raises(sync_repo.SyncError, match="timed out after 600s"):
        sync_repo._default_rebuild_index(clone, tmp_path / "to.sqlite", index_python=sys.executable)
    assert seen_timeouts == [("git", 120), (sys.executable, 600)]
    monkeypatch.setattr(sync_repo.subprocess, "run", real_run)
