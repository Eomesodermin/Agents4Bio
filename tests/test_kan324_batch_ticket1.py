"""KAN-324 (KAN-293 Ticket 1): isolated parallel checker, union-of-folders blob fetch, and unified deadline."""

from __future__ import annotations

from concurrent.futures import Future, ProcessPoolExecutor
import json
import multiprocessing
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import ci_paper_gate as gate  # noqa: E402
import sweep_paper_gate as sweep  # noqa: E402
from a4b._common import epmc_request_slot  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from test_kan187_paper_gate import (  # noqa: E402
    FakeGitHubAPI,
    _git,
    _init_repo_with_main,
    _make_bare_pr_remote,
    _sample_yaml_blobs,
)
from _paper_gate import check as gate_check  # noqa: E402
from a4b.gate_index import CorpusIndex  # noqa: E402
from test_kan291_incremental_gate_dryrun import (  # noqa: E402
    _commit_paper,
    _make_v04_blobs,
    _stage_repo_with_ot,
    _stub_gate_subprocesses,
)


pytestmark = pytest.mark.usefixtures("no_network")


def _commit_blobs(repo: Path, rel_blobs: dict[str, bytes], msg: str = "Add entry") -> None:
    for rel, raw in sorted(rel_blobs.items()):
        dest = repo / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
    _git(repo, "add", *sorted(rel_blobs))
    _git(repo, "commit", "-q", "-m", msg)


def _hold_epmc_slot(sem_dir: str, active_dir: str, idx: int) -> int:
    os.environ["A4B_EPMC_SEMAPHORE_DIR"] = sem_dir
    with epmc_request_slot():
        marker = Path(active_dir) / f"{idx}.active"
        marker.write_text("1", encoding="ascii")
        peak = len(list(Path(active_dir).glob("*.active")))
        time.sleep(0.12)
        marker.unlink(missing_ok=True)
    return peak


def _sleep_forever_worker(item: dict[str, Any]) -> dict[str, Any]:
    time.sleep(30)
    return {"folder": item["cls"].folder, "pmcid": item["cls"].pmcid, "status": "ok", "reasons": []}


def _crash_worker(_item: dict[str, Any]) -> dict[str, Any]:
    os._exit(1)


def _system_exit_worker(_item: dict[str, Any]) -> dict[str, Any]:
    raise SystemExit(1)


def _ignore_sigterm_sleep_worker(item: dict[str, Any]) -> dict[str, Any]:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    # Spawn a child process in the same process group to verify killpg reaches descendants.
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    marker = item.get("child_pid_file")
    if marker:
        Path(marker).write_text(f"{child.pid}\n", encoding="ascii")
    time.sleep(30)
    return {"folder": item["cls"].folder, "pmcid": item["cls"].pmcid, "status": "ok", "reasons": []}


# ---------------------------------------------------------------- 1. Constants, workflow, & CLI epoch


def test_ticket1_constants_workflow_and_sweep_alignment() -> None:
    assert gate.BATCH_MAX_PAPERS == 25
    assert gate.BATCH_CHECK_WORKERS == 4
    assert gate.EPMC_MAX_CONCURRENT_REQUESTS == 4
    assert gate.BATCH_JOB_LIMIT_S == 1_740
    assert gate.PHASE2_RESERVE_S == 420
    assert gate.EMIT_RESERVE_S == 60
    assert gate.BISECT_MAX_EXPORT_RUNS == 8
    assert sweep.GATE_JOB_TIMEOUT_S == 30 * 60
    assert sweep.TIMED_OUT_MIN_DURATION_S == 1_740

    wf = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "paper_gate.yml").read_text(encoding="utf-8"))
    gate_job = wf["jobs"]["gate"]
    assert gate_job["timeout-minutes"] == 30
    steps = gate_job["steps"]
    assert "JOB_START_EPOCH=$(date +%s)" in steps[0]["run"]
    check_step = next(s for s in steps if s.get("id") == "check")
    assert "--job-start-epoch" in check_step["run"]
    assert "JOB_START_EPOCH" in check_step["run"]


def test_cli_check_parses_10_digit_job_start_epoch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_run_check(api: Any, repo_root: Path, pr: int, event: str, **kwargs: Any) -> dict[str, str]:
        seen["job_start_epoch"] = kwargs.get("job_start_epoch")
        return {"verdict": "tooling", "checked_sha": "a" * 40, "pmcid": "", "summary_b64": "e30="}

    monkeypatch.setattr(gate, "run_check", fake_run_check)
    rc = gate.main([
        "check",
        "--repo", "owner/repo",
        "--pr", "12",
        "--event", "pull_request_target",
        "--repo-root", str(tmp_path),
        "--job-start-epoch", "1797132429",
    ])
    assert rc == 0
    assert seen["job_start_epoch"] == 1797132429.0


def test_validate_epoch_seconds_rejects_out_of_range_values() -> None:
    assert gate.validate_epoch_seconds("1797132429") == 1797132429.0
    for bad in ("-1", "1e13", 1e13, "nan", "inf", True):
        with pytest.raises(gate.GateError):
            gate.validate_epoch_seconds(bad)


# ---------------------------------------------------------------- 2. Union-of-folders classification & blob fetch


def test_classify_batch_enforces_limit_and_isolates_per_folder_failures(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path)
    b1 = _sample_yaml_blobs(pmcid="PMC9100001")
    b2 = _sample_yaml_blobs(pmcid="PMC9100002")
    files = [
        *({"filename": f"papers/PMC9100/PMC9100001/{k}", "status": "added", "sha": "a" * 40} for k in sorted(b1)),
        *({"filename": f"papers/PMC9100/PMC9100002/{k}", "status": "added", "sha": "b" * 40} for k in sorted(b2)),
    ]

    # N = 1 default refuses >1 folder before blob fetch.
    early_1, items_1 = gate.classify_batch_pr_files(files, len(files), repo, max_papers=1)
    assert early_1 is not None and early_1.kind == "fail" and items_1 == []

    # Multi-folder classification classifies valid & invalid/flag folders independently.
    mixed_files = [
        *({"filename": f"papers/PMC9100/PMC9100001/{k}", "status": "added", "sha": "a" * 40} for k in sorted(b1)),
        {"filename": "papers/PMC9100/PMC9100002/claims.yaml", "status": "removed", "sha": "b" * 40},
        {"filename": "papers/PMC9100/PMC9100003/paper.yaml", "status": "added", "sha": "c" * 40},
    ]
    early_b, items_b = gate.classify_batch_pr_files(mixed_files, len(mixed_files), repo, max_papers=25)
    assert early_b is None
    by_pmcid = {c.pmcid: c for c in items_b}
    assert by_pmcid["PMC9100001"].kind == "new"
    assert by_pmcid["PMC9100002"].kind == "flag"
    assert by_pmcid["PMC9100003"].kind == "fail"

    # Unmatched path under papers/ fails classification globally instead of being skipped.
    unmatched = [
        *({"filename": f"papers/PMC9100/PMC9100001/{k}", "status": "added", "sha": "a" * 40} for k in sorted(b1)),
        {"filename": "papers/README.md", "status": "added", "sha": "c" * 40},
    ]
    early_u, items_u = gate.classify_batch_pr_files(unmatched, len(unmatched), repo, max_papers=25)
    assert early_u is not None and early_u.kind == "fail" and items_u == []


def test_run_check_enforces_batch_max_papers_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo_with_main(tmp_path)
    files = []
    for idx in range(1, 27):
        pmcid = f"PMC9100{idx:03d}"
        blobs = _sample_yaml_blobs(pmcid=pmcid)
        sha_ch = chr(ord("a") + ((idx - 1) % 6))
        files.extend(
            {"filename": f"papers/PMC9100/{pmcid}/{k}", "status": "added", "sha": sha_ch * 40}
            for k in sorted(blobs)
        )
    pr = {
        "number": 54,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": "c" * 40},
        "user": {"login": "alice-bio", "id": 1001},
        "changed_files": len(files),
        "commits": 1,
        "body": "Blocked: none\n",
    }
    api = FakeGitHubAPI(pr=pr, files=files)
    monkeypatch.setattr(
        gate_check,
        "fetch_and_verify_batch_blobs",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("run_check must fail before blob fetch")),
    )
    out = gate.run_check(api, repo, 54, "pull_request_target", expected_sha="c" * 40)
    assert out is not None and out["verdict"] == "fail"
    summary = gate.decode_summary(out["summary_b64"])
    assert any("above the 25-folder batch limit" in r for r in summary["reasons"])


def test_union_fetch_and_verify_batch_blobs_and_outside_union_fail_closed(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path)
    b1 = _sample_yaml_blobs(pmcid="PMC9100011")
    b2 = _sample_yaml_blobs(pmcid="PMC9100012")
    pr_files = {
        **{f"papers/PMC9100/PMC9100011/{k}": v for k, v in b1.items()},
        **{f"papers/PMC9100/PMC9100012/{k}": v for k, v in b2.items()},
    }
    remote, head_sha, shas = _make_bare_pr_remote(tmp_path / "r1", repo, 55, pr_files)
    api_files = [{"filename": rel, "status": "added", "sha": shas[rel]} for rel in sorted(pr_files)]
    early, classes = gate.classify_batch_pr_files(api_files, len(api_files), repo, max_papers=25)
    assert early is None and len(classes) == 2

    raw_by_folder, per_probs, tree_ids, global_probs = gate.fetch_and_verify_batch_blobs(
        remote, 55, head_sha, classes, repo, allow_local_remote=True
    )
    assert global_probs == [] and per_probs == {}
    assert set(raw_by_folder) == {"papers/PMC9100/PMC9100011", "papers/PMC9100/PMC9100012"}
    assert all(gate.SHA_RE.fullmatch(tid) for tid in tree_ids.values())
    assert raw_by_folder["papers/PMC9100/PMC9100011"]["paper.yaml"] == b1["paper.yaml"]

    # Fail closed globally if git diff contains a path outside the union of API files.
    pr_sneaky = {**pr_files, "README.md": b"sneaky\n"}
    remote2, head_sha2, shas2 = _make_bare_pr_remote(tmp_path / "r2", repo, 56, pr_sneaky)
    api_subset = [{"filename": rel, "status": "added", "sha": shas2[rel]} for rel in sorted(pr_files)]
    _, classes2 = gate.classify_batch_pr_files(api_subset, len(api_subset), repo, max_papers=25)
    raw2, _, _, global2 = gate.fetch_and_verify_batch_blobs(
        remote2, 56, head_sha2, classes2, repo, allow_local_remote=True
    )
    assert raw2 == {} and any("disallowed path" in p for p in global2)

    # Bad mode (100755) on one folder fails only that folder without failing the clean folder.
    remote3, head_sha3, shas3 = _make_bare_pr_remote(
        tmp_path / "r3",
        repo,
        57,
        pr_files,
        executables={"papers/PMC9100/PMC9100012/paper.yaml"},
    )
    api3 = [{"filename": rel, "status": "added", "sha": shas3[rel]} for rel in sorted(pr_files)]
    _, classes3 = gate.classify_batch_pr_files(api3, len(api3), repo, max_papers=25)
    raw3, per_probs3, _, global3 = gate.fetch_and_verify_batch_blobs(
        remote3, 57, head_sha3, classes3, repo, allow_local_remote=True
    )
    assert global3 == []
    assert "papers/PMC9100/PMC9100011" in raw3
    assert "papers/PMC9100/PMC9100012" in per_probs3
    assert any("100644" in p for p in per_probs3["papers/PMC9100/PMC9100012"])

    # Fail closed globally if API file list has an extra path absent from git diff.
    pr_single = {f"papers/PMC9100/PMC9100011/{k}": v for k, v in b1.items()}
    remote4, head_sha4, shas4 = _make_bare_pr_remote(tmp_path / "r4", repo, 58, pr_single)
    api4 = [{"filename": rel, "status": "added", "sha": shas4[rel]} for rel in sorted(pr_single)]
    _, classes4 = gate.classify_batch_pr_files(api4, len(api4), repo, max_papers=1)
    raw4, _, _, global4 = gate.fetch_and_verify_batch_blobs(
        remote4,
        58,
        head_sha4,
        classes4,
        repo,
        allow_local_remote=True,
        all_api_paths=set(pr_single) | {"papers/PMC9100/PMC9100011/data.yaml"},
    )
    assert raw4 == {} and any("does not match pull request API file list" in p for p in global4)


# ---------------------------------------------------------------- 3. Prebuilt main index & intra-batch collisions


def test_prebuilt_main_duplicate_index_and_intrabatch_collisions(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path)
    existing = _sample_yaml_blobs(pmcid="PMC9200001", pmid="10001", doi="10.1000/MainPaper")
    _commit_blobs(repo, {f"papers/PMC9200/PMC9200001/{k}": v for k, v in existing.items()})

    idx = gate.build_main_duplicate_index(repo, use_yaml=True)
    with pytest.raises(TypeError):
        idx.by_pmcid["PMC9999999"] = "mutated"  # type: ignore[index]
    assert idx.by_pmcid["PMC9200001"] == "papers/PMC9200/PMC9200001"
    assert idx.by_pmid["10001"] == "papers/PMC9200/PMC9200001"
    assert idx.by_doi["10.1000/mainpaper"] == "papers/PMC9200/PMC9200001"
    assert gate.check_duplicate_ids_against_index(idx, "PMC9200002", "10001", "https://doi.org/10.1000/MainPaper") == [
        "duplicate pmid 10001 already exists in papers/PMC9200/PMC9200001",
        "duplicate doi 10.1000/mainpaper already exists in papers/PMC9200/PMC9200001",
    ]

    entries = [
        {
            "pmcid": "PMC9200011",
            "folder": "papers/PMC9200/PMC9200011",
            "kind": "new",
            "changed_files": {"paper.yaml", "experiments.yaml", "claims.yaml"},
            "paper_doc": {"pmid": "55555", "doi": "https://doi.org/10.1000/Shared"},
            "claims_doc": {
                "claims": [
                    {"claim_id": "c1", "association_key": "shared_assoc_key"},
                    {"claim_id": "PMC9200012.c2", "association_key": "k2"},
                ]
            },
        },
        {
            "pmcid": "PMC9200012",
            "folder": "papers/PMC9200/PMC9200012",
            "kind": "new",
            "changed_files": {"paper.yaml", "experiments.yaml", "claims.yaml"},
            "paper_doc": {"pmid": "55555", "doi": "10.1000/shared"},
            "claims_doc": {
                "claims": [
                    {"claim_id": "c1", "association_key": "shared_assoc_key"},
                ]
            },
        },
    ]
    probs = gate.find_intrabatch_collisions(entries)
    assert "papers/PMC9200/PMC9200011" in probs and "papers/PMC9200/PMC9200012" in probs
    assert any("duplicate pmid 55555 within batch" in p for p in probs["papers/PMC9200/PMC9200011"])
    assert any("duplicate doi 10.1000/shared within batch" in p for p in probs["papers/PMC9200/PMC9200012"])
    assert any("another paper's prefix" in p for p in probs["papers/PMC9200/PMC9200011"])

    # Shared association_key across distinct papers with distinct pmid/doi/claim_ids is allowed.
    clean_entries = [
        {
            "pmcid": "PMC9200021",
            "folder": "papers/PMC9200/PMC9200021",
            "kind": "new",
            "changed_files": {"paper.yaml", "experiments.yaml", "claims.yaml"},
            "paper_doc": {"pmid": "60001", "doi": "10.1000/p1"},
            "claims_doc": {"claims": [{"claim_id": "c1", "association_key": "shared_assoc_key"}]},
        },
        {
            "pmcid": "PMC9200022",
            "folder": "papers/PMC9200/PMC9200022",
            "kind": "new",
            "changed_files": {"paper.yaml", "experiments.yaml", "claims.yaml"},
            "paper_doc": {"pmid": "60002", "doi": "10.1000/p2"},
            "claims_doc": {"claims": [{"claim_id": "c1", "association_key": "shared_assoc_key"}]},
        },
    ]
    assert gate.find_intrabatch_collisions(clean_entries) == {}


def test_prebuilt_main_duplicate_index_reads_pmid_from_fresh_sqlite_corpus_index(
    tmp_path: Path, views_dir: Path, synth_reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("A4B_GATE_CORPUS_INDEX", raising=False)
    repo = _stage_repo_with_ot(tmp_path / "repo", views_dir)
    blobs = _make_v04_blobs("PMC9200001", pmid="10001", doi="10.1000/MainPaper")
    _commit_paper(repo, "PMC9200001", blobs)
    CorpusIndex.open_or_build(repo, synth_reg).close()
    fresh = CorpusIndex.open_if_fresh(repo)
    assert fresh is not None
    fresh.close()

    idx = gate.build_main_duplicate_index(repo, use_yaml=True)
    assert idx.by_pmcid["PMC9200001"] == "papers/PMC9200/PMC9200001"
    assert idx.by_pmid["10001"] == "papers/PMC9200/PMC9200001"
    assert idx.by_doi["10.1000/mainpaper"] == "papers/PMC9200/PMC9200001"
    assert gate.check_duplicate_ids_against_index(idx, "PMC9200002", "10001", None) == [
        "duplicate pmid 10001 already exists in papers/PMC9200/PMC9200001",
    ]


# ---------------------------------------------------------------- 4. Isolated worktrees, A4B_REGISTRY_INDEX, & EPMC cap


def test_shared_registry_index_and_stage_env_propagation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)
    monkeypatch.delenv("A4B_TEXT_CACHE", raising=False)
    monkeypatch.delenv("A4B_EPMC_SEMAPHORE_DIR", raising=False)

    # Real repo builds/opens registry/build/registry_v1.sqlite once and propagates A4B_REGISTRY_INDEX.
    idx_path = gate._prepare_shared_registry_index(REPO_ROOT)
    assert idx_path is not None and Path(idx_path).is_file()
    monkeypatch.setenv("A4B_REGISTRY_INDEX", idx_path)
    monkeypatch.setenv("A4B_TEXT_CACHE", str(tmp_path / "txt"))
    monkeypatch.setenv("A4B_EPMC_SEMAPHORE_DIR", str(tmp_path / "sem"))
    env = gate._stage_env(REPO_ROOT)
    assert env["A4B_REGISTRY_INDEX"] == idx_path
    assert env["A4B_TEXT_CACHE"] == str(tmp_path / "txt")
    assert env["A4B_EPMC_SEMAPHORE_DIR"] == str(tmp_path / "sem")

    # Worker in detached worktree opens prebuilt index read-only without rebuilding under its own registry/build/.
    wt = tmp_path / "wt"
    is_wt = gate._create_detached_worktree(REPO_ROOT, wt)
    try:
        assert not (wt / "registry" / "build").exists()
        reg = Registry.load(wt)
        try:
            assert reg.get("NCBITaxon:9606") is not None
        finally:
            reg.close()
        assert not (wt / "registry" / "build" / "registry_v1.sqlite").exists()
    finally:
        gate._remove_detached_worktree(REPO_ROOT, wt, is_wt)


def test_epmc_cross_process_semaphore_caps_concurrency(tmp_path: Path) -> None:
    sem_dir = tmp_path / "epmc_sem"
    active_dir = tmp_path / "active"
    sem_dir.mkdir()
    active_dir.mkdir()
    mp_ctx = multiprocessing.get_context("fork")
    with ProcessPoolExecutor(max_workers=6, mp_context=mp_ctx) as pool:
        futs = [pool.submit(_hold_epmc_slot, str(sem_dir), str(active_dir), i) for i in range(8)]
        peaks = [f.result(timeout=15) for f in futs]
    assert max(peaks) <= 4
    assert list(active_dir.glob("*.active")) == []


def test_phase1_pool_worktree_cleanup_on_failure_and_cutoff_termination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    work_tmp = tmp_path / "pool_work"
    work_tmp.mkdir()
    cls1 = gate.FileClassification(
        "new", "PMC9300001", "PMC9300", "papers/PMC9300/PMC9300001", {"paper.yaml": {"filename": "papers/PMC9300/PMC9300001/paper.yaml"}}
    )
    items = [{"cls": cls1, "raw_blobs": {"paper.yaml": b"not: [valid"}, "repo_root": str(repo), "author_login": "alice", "author_id": 1}]

    # Failure case cleans up detached worktree reliably.
    res_fail = gate._run_phase1_pool(
        repo, items, work_tmp=work_tmp, worker_env={}, phase1_cutoff=time.monotonic() + 30.0
    )
    assert res_fail[cls1.folder]["status"] == "fail"
    wt_list = gate._git(repo, "worktree", "list", "--porcelain").stdout.decode("utf-8")
    assert wt_list.count("worktree ") == 1

    # SIGTERM cutoff termination leaves PHASE2_RESERVE_S untouched and cleans up worktrees.
    monkeypatch.setattr(gate, "_run_phase1_worker_task", _sleep_forever_worker)
    t0 = time.monotonic()
    res_term = gate._run_phase1_pool(
        repo, items, work_tmp=work_tmp, worker_env={}, phase1_cutoff=t0 + 0.3
    )
    elapsed_term = time.monotonic() - t0
    assert res_term[cls1.folder]["status"] == "not_checked"
    assert "Phase-1 deadline" in res_term[cls1.folder]["reasons"][0]
    assert elapsed_term < 4.0
    assert gate._git(repo, "worktree", "list", "--porcelain").stdout.decode("utf-8").count("worktree ") == 1

    # SIGKILL escalation when worker ignores SIGTERM kills process group (including descendant).
    child_pid_file = tmp_path / "child.pid"
    items_kill = [{**items[0], "child_pid_file": str(child_pid_file)}]
    monkeypatch.setattr(gate, "_run_phase1_worker_task", _ignore_sigterm_sleep_worker)
    monkeypatch.setattr(gate, "WORKER_TERMINATE_GRACE_S", 0.4)
    res_kill = gate._run_phase1_pool(
        repo, items_kill, work_tmp=work_tmp, worker_env={}, phase1_cutoff=time.monotonic() + 0.6
    )
    assert res_kill[cls1.folder]["status"] == "not_checked"
    assert gate._git(repo, "worktree", "list", "--porcelain").stdout.decode("utf-8").count("worktree ") == 1
    if child_pid_file.is_file():
        child_pid = int(child_pid_file.read_text(encoding="ascii").strip())
        assert not gate._is_pid_alive(child_pid)

    # A crashed worker process (BrokenProcessPool) must be marked not_checked, never ok.
    monkeypatch.setattr(gate, "_run_phase1_worker_task", _crash_worker)
    res_broken = gate._run_phase1_pool(
        repo, items, work_tmp=work_tmp, worker_env={}, phase1_cutoff=time.monotonic() + 30.0
    )
    assert res_broken[cls1.folder]["status"] == "not_checked"
    assert gate._git(repo, "worktree", "list", "--porcelain").stdout.decode("utf-8").count("worktree ") == 1


def test_phase1_pool_handles_inherited_sigterm_and_worker_system_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    work_tmp = tmp_path / "pool_work"
    work_tmp.mkdir()
    cls1 = gate.FileClassification(
        "new", "PMC9300002", "PMC9300", "papers/PMC9300/PMC9300002", {"paper.yaml": {"filename": "papers/PMC9300/PMC9300002/paper.yaml"}}
    )
    items = [{"cls": cls1, "raw_blobs": {"paper.yaml": b"not: [valid"}, "repo_root": str(repo), "author_login": "alice", "author_id": 1}]

    def _parent_on_sigterm(_signum: int, _frame: Any) -> None:
        raise SystemExit(1)

    prev_sigterm = signal.signal(signal.SIGTERM, _parent_on_sigterm)
    try:
        monkeypatch.setattr(gate, "_run_phase1_worker_task", _sleep_forever_worker)
        t0 = time.monotonic()
        res_term = gate._run_phase1_pool(
            repo, items, work_tmp=work_tmp, worker_env={}, phase1_cutoff=t0 + 0.3
        )
        elapsed = time.monotonic() - t0
        assert elapsed < 4.0
        assert res_term[cls1.folder]["status"] == "not_checked"
        assert "Phase-1 deadline" in res_term[cls1.folder]["reasons"][0]
        assert gate._git(repo, "worktree", "list", "--porcelain").stdout.decode("utf-8").count("worktree ") == 1
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)

    monkeypatch.setattr(gate, "_run_phase1_worker_task", _system_exit_worker)
    res_sys_exit = gate._run_phase1_pool(
        repo, items, work_tmp=work_tmp, worker_env={}, phase1_cutoff=time.monotonic() + 30.0
    )
    assert res_sys_exit[cls1.folder]["status"] == "not_checked"
    assert "SystemExit: 1" in res_sys_exit[cls1.folder]["reasons"][0]
    assert "Phase-1 deadline" not in res_sys_exit[cls1.folder]["reasons"][0]
    assert gate._git(repo, "worktree", "list", "--porcelain").stdout.decode("utf-8").count("worktree ") == 1


def test_phase1_pool_pending_sysexit_and_interrupt_propagation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    work_tmp = tmp_path / "pool_work"
    work_tmp.mkdir()
    cls1 = gate.FileClassification(
        "new", "PMC9300003", "PMC9300", "papers/PMC9300/PMC9300003", {"paper.yaml": {"filename": "papers/PMC9300/PMC9300003/paper.yaml"}}
    )
    items = [{"cls": cls1, "raw_blobs": {"paper.yaml": b"not: [valid"}, "repo_root": str(repo), "author_login": "alice", "author_id": 1}]

    class _FakePool:
        def __init__(self, futs: list[Future[dict[str, Any]]]) -> None:
            self._futs = iter(futs)

        def submit(self, *_a: Any, **_kw: Any) -> Future[dict[str, Any]]:
            return next(self._futs)

        def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
            pass

    # 1. Completed future raising KeyboardInterrupt must propagate out of _run_phase1_pool.
    ki_fut: Future[dict[str, Any]] = Future()
    ki_fut.set_exception(KeyboardInterrupt())
    with monkeypatch.context() as mp:
        mp.setattr(gate_check.concurrent.futures, "ProcessPoolExecutor", lambda **_kw: _FakePool([ki_fut]))
        with pytest.raises(KeyboardInterrupt):
            gate._run_phase1_pool(
                repo, items, work_tmp=work_tmp, worker_env={}, phase1_cutoff=time.monotonic() + 30.0
            )
    assert gate._git(repo, "worktree", "list", "--porcelain").stdout.decode("utf-8").count("worktree ") == 1

    # 2. Pending future raising SystemExit after cutoff yields not_checked with deadline reason.
    pending_se_fut: Future[dict[str, Any]] = Future()
    assert pending_se_fut.set_running_or_notify_cancel()
    with monkeypatch.context() as mp:
        mp.setattr(gate_check.concurrent.futures, "ProcessPoolExecutor", lambda **_kw: _FakePool([pending_se_fut]))
        mp.setattr(
            gate_check,
            "_terminate_worker_process_groups",
            lambda _pids: pending_se_fut.set_exception(SystemExit(1)),
        )
        res_pending_se = gate._run_phase1_pool(
            repo, items, work_tmp=work_tmp, worker_env={}, phase1_cutoff=time.monotonic() + 0.05
        )
    assert res_pending_se[cls1.folder]["status"] == "not_checked"
    assert "Phase-1 deadline" in res_pending_se[cls1.folder]["reasons"][0]
    assert gate._git(repo, "worktree", "list", "--porcelain").stdout.decode("utf-8").count("worktree ") == 1

    # 3. Pending future raising GateError after cutoff must propagate instead of becoming not_checked.
    pending_ge_fut: Future[dict[str, Any]] = Future()
    assert pending_ge_fut.set_running_or_notify_cancel()
    with monkeypatch.context() as mp:
        mp.setattr(gate_check.concurrent.futures, "ProcessPoolExecutor", lambda **_kw: _FakePool([pending_ge_fut]))
        mp.setattr(
            gate_check,
            "_terminate_worker_process_groups",
            lambda _pids: pending_ge_fut.set_exception(gate.GateError("operational failure")),
        )
        with pytest.raises(gate.GateError, match="operational failure"):
            gate._run_phase1_pool(
                repo, items, work_tmp=work_tmp, worker_env={}, phase1_cutoff=time.monotonic() + 0.05
            )
    assert gate._git(repo, "worktree", "list", "--porcelain").stdout.decode("utf-8").count("worktree ") == 1


def test_run_check_past_phase1_cutoff_marks_not_checked_preserving_phase2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo_with_main(tmp_path)
    blobs = _sample_yaml_blobs(pmcid="PMC9300010")
    files_map = {f"papers/PMC9300/PMC9300010/{k}": v for k, v in blobs.items()}
    remote, head_sha, shas = _make_bare_pr_remote(tmp_path / "rem", repo, 71, files_map)
    pr = {
        "number": 71,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001},
        "changed_files": len(files_map),
        "commits": 1,
        "body": "Paper: PMC9300010\nBlocked: none\n",
    }
    api = FakeGitHubAPI(pr=pr, files=[{"filename": rel, "status": "added", "sha": shas[rel]} for rel in sorted(files_map)])

    called_stage = []

    def fail_if_called(*_a: Any, **_kw: Any) -> Any:
        called_stage.append(1)
        raise AssertionError("stage_runner should not run when already past phase1_cutoff")

    # Elapsed = 1_270s (already past phase1_cutoff=1_260s, well inside phase2_end=1_680s).
    out = gate.run_check(
        api,
        repo,
        71,
        "pull_request_target",
        expected_sha=head_sha,
        remote_url=remote,
        allow_local_remote=True,
        stage_runner=fail_if_called,
        job_start_epoch=time.time() - 1_270,
    )
    assert out is not None and out["verdict"] == "fail"
    summary = gate.decode_summary(out["summary_b64"])
    assert summary["not_checked"] is True
    assert any("Phase-1 deadline" in r for r in summary["reasons"])
    assert called_stage == []


# ---------------------------------------------------------------- 5. Phase-2 dynamic SIGALRM, bisection, & KAN-291 maps


def test_phase2_dynamic_timeout_capped_bisection_and_min_bisect_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    work_tmp = tmp_path / "p2_work"
    work_tmp.mkdir()

    def make_cls(idx: int) -> gate.FileClassification:
        pmcid = f"PMC94000{idx:02d}"
        folder = f"papers/PMC9400/{pmcid}"
        return gate.FileClassification("new", pmcid, "PMC9400", folder, {"paper.yaml": {"filename": f"{folder}/paper.yaml"}})

    # A. Dynamic timeout + bisection isolates 1 failing folder from 3 healthy ones.
    cands_4 = [make_cls(i) for i in range(1, 5)]
    blobs_4 = {c.folder: _sample_yaml_blobs(pmcid=c.pmcid) for c in cands_4}
    seen_timeouts: list[int] = []

    def fake_export_once(phase2_root: Path, subset: Any, _blobs: Any, **kwargs: Any) -> tuple[str, dict[str, list[str]], list[str]]:
        seen_timeouts.append(kwargs["timeout_s"])
        if any(c.pmcid == "PMC9400003" for c in subset):
            return "error", {}, ["broken synthetic paper 3"]
        return "ok", {}, []

    monkeypatch.setattr(gate, "_run_phase2_export_once", fake_export_once)
    outcomes_4, _ = gate._run_phase2_with_bisection(
        repo,
        cands_4,
        blobs_4,
        work_tmp=work_tmp,
        main_invalid_by_folder={},
        main_invalid_conf_by_folder={},
        main_disputed_by_folder={},
        phase2_end=time.monotonic() + 120.5,
    )
    assert all(1 <= t <= 120 for t in seen_timeouts)
    assert outcomes_4["papers/PMC9400/PMC9400001"][0] == "pass"
    assert outcomes_4["papers/PMC9400/PMC9400002"][0] == "pass"
    assert outcomes_4["papers/PMC9400/PMC9400003"] == ("fail", ["broken synthetic paper 3"])
    assert outcomes_4["papers/PMC9400/PMC9400004"][0] == "pass"

    # B. Capped at BISECT_MAX_EXPORT_RUNS = 8 when 25 folders all fail.
    cands_25 = [make_cls(i) for i in range(1, 26)]
    blobs_25 = {c.folder: _sample_yaml_blobs(pmcid=c.pmcid) for c in cands_25}
    calls_25: list[int] = []

    def always_error(_p2: Path, subset: Any, _blobs: Any, **kwargs: Any) -> tuple[str, dict[str, list[str]], list[str]]:
        calls_25.append(len(subset))
        return "error", {}, ["always fails"]

    monkeypatch.setattr(gate, "_run_phase2_export_once", always_error)
    outcomes_25, _ = gate._run_phase2_with_bisection(
        repo,
        cands_25,
        blobs_25,
        work_tmp=work_tmp,
        main_invalid_by_folder={},
        main_invalid_conf_by_folder={},
        main_disputed_by_folder={},
        phase2_end=time.monotonic() + 400.0,
    )
    assert len(calls_25) <= gate.BISECT_MAX_EXPORT_RUNS
    assert any(st == "not_checked" for st, _ in outcomes_25.values())

    # C. Stops bisection when remaining < MIN_BISECT_RUN_S (30s).
    calls_min: list[int] = []

    def error_min(_p2: Path, subset: Any, _blobs: Any, **kwargs: Any) -> tuple[str, dict[str, list[str]], list[str]]:
        calls_min.append(len(subset))
        return "error", {}, ["fails"]

    monkeypatch.setattr(gate, "_run_phase2_export_once", error_min)
    outcomes_min, _ = gate._run_phase2_with_bisection(
        repo,
        cands_4,
        blobs_4,
        work_tmp=work_tmp,
        main_invalid_by_folder={},
        main_invalid_conf_by_folder={},
        main_disputed_by_folder={},
        phase2_end=time.monotonic() + 10.0,
    )
    assert len(calls_min) == 1
    assert all(st == "not_checked" for st, _ in outcomes_min.values())

    # D. A single-folder timeout maps to not_checked (not fail) so sweep retries it.
    monkeypatch.setattr(
        gate,
        "_run_phase2_export_once",
        lambda *_a, **_kw: ("timeout", {}, ["not checked: site export dry-run timed out"]),
    )
    outcomes_single_to, _ = gate._run_phase2_with_bisection(
        repo,
        cands_4[:1],
        blobs_4,
        work_tmp=work_tmp,
        main_invalid_by_folder={},
        main_invalid_conf_by_folder={},
        main_disputed_by_folder={},
        phase2_end=time.monotonic() + 30.0,
    )
    assert outcomes_single_to[cands_4[0].folder][0] == "not_checked"


def test_phase2_preserves_main_invalid_reviews_and_main_disputed(
    tmp_path: Path, views_dir: Path, synth_reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765065600")
    monkeypatch.setenv("GITHUB_SHA", "0" * 40)
    repo = _stage_repo_with_ot(tmp_path, views_dir)
    _stub_gate_subprocesses(monkeypatch, synth_reg)

    base_blobs = _make_v04_blobs("PMC9500001", pmid="95000001", doi="10.1000/kan324p1")
    bad_rev = b"not: a valid review\n"
    folder = _commit_paper(repo, "PMC9500001", {**base_blobs, "reviews/zed-reviewer.yaml": bad_rev})

    cls_edit = gate.FileClassification(
        "edit",
        "PMC9500001",
        "PMC9500",
        folder,
        {"paper.yaml": {"filename": f"{folder}/paper.yaml"}},
    )
    main_inv, main_inv_conf, main_disp = gate._capture_main_review_and_dispute_state(repo, [cls_edit])
    assert f"{folder}/reviews/zed-reviewer.yaml" in main_inv[folder]
    assert main_disp[folder] == set()

    work_tmp = tmp_path / "p2_kan291"
    work_tmp.mkdir()
    edited_blobs = {**base_blobs, "reviews/zed-reviewer.yaml": bad_rev}
    outcomes, existing_notes = gate._run_phase2_with_bisection(
        repo,
        [cls_edit],
        {folder: edited_blobs},
        work_tmp=work_tmp,
        main_invalid_by_folder=main_inv,
        main_invalid_conf_by_folder=main_inv_conf,
        main_disputed_by_folder=main_disp,
        phase2_end=time.monotonic() + 300.0,
    )
    assert outcomes[folder] == ("pass", [])
    assert any("zed-reviewer.yaml" in n for n in existing_notes)

    # Main repo remains completely clean (papers/ untouched, no leftover worktrees).
    assert gate._git(repo, "status", "--porcelain", "--", "papers").stdout == b""
    assert gate._git(repo, "worktree", "list", "--porcelain").stdout.decode("utf-8").count("worktree ") == 1

    # Clearing a previously disputed claim on main fails only the offending edit folder.
    from a4b import verification as verif_mod

    monkeypatch.setattr(
        verif_mod,
        "resolve_papers_verification_statuses",
        lambda *_a, **_kw: {"PMC9500001.c01": "unverified"},
    )
    outcomes_disp, _ = gate._run_phase2_with_bisection(
        repo,
        [cls_edit],
        {folder: edited_blobs},
        work_tmp=work_tmp,
        main_invalid_by_folder=main_inv,
        main_invalid_conf_by_folder=main_inv_conf,
        main_disputed_by_folder={folder: {"PMC9500001.c01"}},
        phase2_end=time.monotonic() + 300.0,
    )
    assert outcomes_disp[folder][0] == "fail"
    assert any("disputed status" in r for r in outcomes_disp[folder][1])

    # New invalid review or confirmation staged by a PR must fail Phase 2.
    folder_clean = _commit_paper(
        repo, "PMC9500002", _make_v04_blobs("PMC9500002", pmid="95000002", doi="10.1000/kan324p2")
    )
    cls_rev = gate.FileClassification(
        "review_add",
        "PMC9500002",
        "PMC9500",
        folder_clean,
        {"reviews/bob-reviewer.yaml": {"filename": f"{folder_clean}/reviews/bob-reviewer.yaml"}},
    )
    rev_blobs = {**_make_v04_blobs("PMC9500002", pmid="95000002", doi="10.1000/kan324p2"), "reviews/bob-reviewer.yaml": bad_rev}
    out_new_rev, _ = gate._run_phase2_with_bisection(
        repo,
        [cls_rev],
        {folder_clean: rev_blobs},
        work_tmp=work_tmp,
        main_invalid_by_folder={folder_clean: set()},
        main_invalid_conf_by_folder={folder_clean: set()},
        main_disputed_by_folder={folder_clean: set()},
        phase2_end=time.monotonic() + 300.0,
    )
    assert out_new_rev[folder_clean][0] == "fail"
    assert any("bob-reviewer.yaml" in r for r in out_new_rev[folder_clean][1])

    cls_conf = gate.FileClassification(
        "confirmation_add",
        "PMC9500002",
        "PMC9500",
        folder_clean,
        {"confirmations/carol-conf.yaml": {"filename": f"{folder_clean}/confirmations/carol-conf.yaml"}},
    )
    conf_blobs = {
        **_make_v04_blobs("PMC9500002", pmid="95000002", doi="10.1000/kan324p2"),
        "confirmations/carol-conf.yaml": b"not: a valid confirmation\n",
    }
    out_new_conf, _ = gate._run_phase2_with_bisection(
        repo,
        [cls_conf],
        {folder_clean: conf_blobs},
        work_tmp=work_tmp,
        main_invalid_by_folder={folder_clean: set()},
        main_invalid_conf_by_folder={folder_clean: set()},
        main_disputed_by_folder={folder_clean: set()},
        phase2_end=time.monotonic() + 300.0,
    )
    assert out_new_conf[folder_clean][0] == "fail"
    assert any("carol-conf.yaml" in r or "confirmations" in r for r in out_new_conf[folder_clean][1])


def test_n1_run_check_end_to_end_isolated_parity(
    tmp_path: Path, views_dir: Path, synth_reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765065600")
    monkeypatch.setenv("GITHUB_SHA", "0" * 40)
    repo = _stage_repo_with_ot(tmp_path / "repo", views_dir)
    _stub_gate_subprocesses(monkeypatch, synth_reg)
    worker_cwd_file = tmp_path / "worker_cwd.txt"
    stub_run = gate.subprocess.run

    def recording_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd and cmd[0] != "git" and "cwd" in kwargs:
            worker_cwd_file.write_text(str(Path(kwargs["cwd"]).resolve()), encoding="utf-8")
        return stub_run(cmd, **kwargs)

    monkeypatch.setattr(gate.subprocess, "run", recording_run)

    blobs = _make_v04_blobs("PMC9600001", pmid="96000001", doi="10.1000/n1parity", contributor="alice-bio")
    folder = "papers/PMC9600/PMC9600001"
    pr_files = {f"{folder}/{k}": v for k, v in blobs.items()}
    remote, head_sha, shas = _make_bare_pr_remote(tmp_path / "rem", repo, 81, pr_files)
    pr = {
        "number": 81,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001},
        "changed_files": len(pr_files),
        "commits": 1,
        "body": "Paper: PMC9600001\nBlocked: none\n",
    }
    api = FakeGitHubAPI(pr=pr, files=[{"filename": rel, "status": "added", "sha": shas[rel]} for rel in sorted(pr_files)])
    verdict_path = tmp_path / "verdict.json"
    out = gate.run_check(
        api,
        repo,
        81,
        "pull_request_target",
        expected_sha=head_sha,
        remote_url=remote,
        allow_local_remote=True,
        verdict_out=verdict_path,
        job_start_epoch=time.time(),
    )
    assert out is not None
    assert out["verdict"] == "merge"
    assert out["pmcid"] == "PMC9600001"
    assert out["checked_sha"] == head_sha
    summary = gate.decode_summary(out["summary_b64"])
    assert summary["verdict"] == "merge"
    assert summary["mode"] == "new"
    assert verdict_path.is_file()
    assert worker_cwd_file.is_file()
    assert Path(worker_cwd_file.read_text(encoding="utf-8")).resolve() != repo.resolve()
    assert gate._git(repo, "status", "--porcelain", "--", "papers").stdout == b""
    assert gate._git(repo, "worktree", "list", "--porcelain").stdout.decode("utf-8").count("worktree ") == 1


def test_run_check_pool_fails_closed_on_not_checked_and_missing_phase2_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    blobs = _make_v04_blobs("PMC9600002", pmid="96000002", doi="10.1000/poolfailclosed", contributor="alice-bio")
    folder = "papers/PMC9600/PMC9600002"
    pr_files = {f"{folder}/{k}": v for k, v in blobs.items()}
    remote, head_sha, shas = _make_bare_pr_remote(tmp_path / "rem", repo, 82, pr_files)
    pr = {
        "number": 82,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001},
        "changed_files": len(pr_files),
        "commits": 1,
        "body": "Paper: PMC9600002\nBlocked: none\n",
    }
    api = FakeGitHubAPI(pr=pr, files=[{"filename": rel, "status": "added", "sha": shas[rel]} for rel in sorted(pr_files)])
    docs, errs = gate_check._parse_folder_yaml_blobs(blobs)
    assert not errs and docs is not None

    monkeypatch.setattr(gate_check, "_prepare_shared_registry_index", lambda _root: None)

    # 1. Phase-1 not_checked (even carrying parsed docs) must fail closed without running Phase 2.
    with monkeypatch.context() as mp:
        mp.setattr(
            gate_check,
            "_run_phase1_pool",
            lambda *_a, **_kw: {
                folder: {
                    "folder": folder,
                    "pmcid": "PMC9600002",
                    "status": "not_checked",
                    "reasons": ["not checked: check-paper timed out"],
                    "docs": docs,
                    "check_paper": {},
                    "check_data": {},
                }
            },
        )
        mp.setattr(
            gate_check,
            "_run_phase2_with_bisection",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Phase 2 must not run when Phase 1 is not_checked")),
        )
        out_p1_nc = gate.run_check(
            api, repo, 82, "pull_request_target", expected_sha=head_sha, remote_url=remote, allow_local_remote=True,
            job_start_epoch=time.time(),
        )
        assert out_p1_nc is not None and out_p1_nc["verdict"] == "fail"
        assert gate.decode_summary(out_p1_nc["summary_b64"])["not_checked"] is True

    # 2. Phase-2 single-folder timeout must yield fail with not_checked=True.
    monkeypatch.setattr(
        gate_check,
        "_run_phase1_pool",
        lambda *_a, **_kw: {
            folder: {
                "folder": folder,
                "pmcid": "PMC9600002",
                "status": "ok",
                "reasons": [],
                "docs": docs,
                "check_paper": {},
                "check_data": {},
            }
        },
    )
    monkeypatch.setattr(
        gate_check,
        "_run_phase2_export_once",
        lambda *_a, **_kw: ("timeout", {}, ["not checked: site export dry-run timed out"]),
    )
    out_p2_to = gate.run_check(
        api, repo, 82, "pull_request_target", expected_sha=head_sha, remote_url=remote, allow_local_remote=True,
        job_start_epoch=time.time(),
    )
    assert out_p2_to is not None and out_p2_to["verdict"] == "fail"
    assert gate.decode_summary(out_p2_to["summary_b64"])["not_checked"] is True

    # 3. Missing Phase-2 outcome for a folder must fail closed as not_checked, never merge.
    monkeypatch.setattr(gate_check, "_run_phase2_with_bisection", lambda *_a, **_kw: ({}, []))
    out_p2_missing = gate.run_check(
        api, repo, 82, "pull_request_target", expected_sha=head_sha, remote_url=remote, allow_local_remote=True,
        job_start_epoch=time.time(),
    )
    assert out_p2_missing is not None and out_p2_missing["verdict"] == "fail"
    assert gate.decode_summary(out_p2_missing["summary_b64"])["not_checked"] is True
