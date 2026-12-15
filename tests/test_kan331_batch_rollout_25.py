"""KAN-331 (KAN-293 Ticket 6): flip BATCH_MAX_PAPERS = 25 & rollout verification tests."""

from __future__ import annotations

import io
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any
import zipfile

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import ci_paper_gate as gate  # noqa: E402
import merge_worker as mw  # noqa: E402
import sweep_paper_gate as sweep  # noqa: E402
from a4b import submit  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from conftest import run_git as _git  # noqa: E402
from test_kan187_paper_gate import FakeGitHubAPI, _make_bare_pr_remote  # noqa: E402
from test_kan291_incremental_gate_dryrun import (  # noqa: E402
    _make_v04_blobs,
    _stage_repo_with_ot,
    _stub_gate_subprocesses,
)
from test_kan329_batch_ticket4 import (  # noqa: E402
    _git_commit_all,
    _init_git_repo_with_origin_main,
    _make_paper_entry,
)
from test_kan330_batch_ticket5c import (  # noqa: E402
    ALICE,
    BOB,
    GH_ACTIONS_BOT,
    _DesignBFakeAPI,
    _commit_to_main_and_origin,
    _paper_files_map,
    _push_pr_branch_from_base,
    _setup_origin_and_checkout,
)

pytestmark = pytest.mark.usefixtures("no_network")


def _zip_verdict(payload: dict[str, Any]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("verdict.json", json.dumps(payload))
    return buf.getvalue()


# ---------------------------------------------------------------- 1. Rollout constants & size/line budgets


def test_kan331_rollout_constants_docs_and_budgets() -> None:
    assert gate.BATCH_MAX_PAPERS == 25
    assert gate._common.BATCH_MAX_PAPERS == 25
    assert submit.BATCH_MAX_PAPERS == 25
    assert gate._validation._SUBMIT_BATCH_MAX_PAPERS == 25

    assert gate.MAX_PR_COMMITS == 100
    assert gate.MAX_FETCH_BLOB_BYTES == 1_048_576
    assert gate.MAX_SUMMARY_B64_BYTES == 65_536
    assert gate.BATCH_JOB_LIMIT_S == 1_740
    assert gate.PHASE2_RESERVE_S == 420
    assert gate.EMIT_RESERVE_S == 60
    assert sweep.GATE_JOB_TIMEOUT_S == 30 * 60
    assert sweep.TIMED_OUT_MIN_DURATION_S == 1_740

    quickref_bytes = (REPO_ROOT / "docs" / "FORMAT_0_4_QUICKREF.md").read_bytes()
    assert len(quickref_bytes) <= 16_384

    join_bytes = (REPO_ROOT / "docs" / "JOIN.md").read_bytes()
    assert len(join_bytes) < 25_000
    assert "up to 25/PR" in join_bytes.decode("utf-8")

    ci_gate_lines = (REPO_ROOT / "scripts" / "ci_paper_gate.py").read_text(encoding="utf-8").splitlines()
    assert len(ci_gate_lines) < 600


# ---------------------------------------------------------------- 2. Live 25-paper batching (no monkeypatch)


def test_kan331_25_paper_batch_run_check_end_to_end_and_26_rejected(
    tmp_path: Path,
    views_dir: Path,
    synth_reg: Registry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765065600")
    monkeypatch.setenv("GITHUB_SHA", "0" * 40)
    repo = _stage_repo_with_ot(tmp_path / "repo", views_dir)
    _stub_gate_subprocesses(monkeypatch, synth_reg)

    pr_files: dict[str, bytes] = {}
    pmcids: list[str] = []
    for idx in range(1, 26):
        pmcid = f"PMC9800{idx:03d}"
        pmcids.append(pmcid)
        blobs = _make_v04_blobs(
            pmcid,
            pmid=f"9800{idx:04d}",
            doi=f"10.1000/rollout25.{idx}",
            contributor="alice-bio",
        )
        folder = f"papers/{pmcid[:7]}/{pmcid}"
        for fname, raw in blobs.items():
            pr_files[f"{folder}/{fname}"] = raw

    remote, head_sha, shas = _make_bare_pr_remote(tmp_path / "rem25", repo, 501, pr_files)
    api_files = [{"filename": rel, "status": "added", "sha": shas[rel]} for rel in sorted(pr_files)]
    pr = {
        "number": 501,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001},
        "changed_files": len(api_files),
        "commits": 1,
        "body": f"Papers: {', '.join(pmcids)}\nAgent: codex\nModel: gpt-5\nBlocked: none\n",
    }
    api = FakeGitHubAPI(pr=pr, files=api_files)
    verdict_path = tmp_path / "verdict_25.json"

    out = gate.run_check(
        api,
        repo,
        501,
        "pull_request_target",
        expected_sha=head_sha,
        remote_url=remote,
        allow_local_remote=True,
        verdict_out=verdict_path,
        job_start_epoch=time.time(),
    )
    assert out is not None
    assert out["verdict"] == "merge"
    assert len(out["summary_b64"].encode("ascii")) <= gate.MAX_SUMMARY_B64_BYTES
    summary = gate.decode_summary(out["summary_b64"])
    assert summary["schema_version"] == 2
    assert summary["verdict"] == "merge"
    assert summary["mode"] == "batch"
    assert summary["batch_size"] == 25
    assert [r["pmcid"] for r in summary["results"]] == pmcids
    assert all(r["verdict"] == "pass" and gate.SHA_RE.fullmatch(r["tree_id"]) for r in summary["results"])
    assert verdict_path.is_file()
    assert _git(repo, "status", "--porcelain", "--", "papers").strip() == ""
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1

    # Adding a 26th folder fails at classification before blob fetch.
    b26 = _make_v04_blobs("PMC9800026", pmid="98000026", doi="10.1000/rollout25.26", contributor="alice-bio")
    files_26 = [
        *api_files,
        *({"filename": f"papers/PMC9800/PMC9800026/{k}", "status": "added", "sha": "f" * 40} for k in sorted(b26)),
    ]
    pr_26 = {**pr, "changed_files": len(files_26), "body": f"Papers: {', '.join(pmcids)}, PMC9800026\nBlocked: none\n"}
    api_26 = FakeGitHubAPI(pr=pr_26, files=files_26)
    with monkeypatch.context() as mp:
        mp.setattr(
            gate._check,
            "fetch_and_verify_batch_blobs",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("26 folders must fail before blob fetch")),
        )
        out_26 = gate.run_check(api_26, repo, 502, "pull_request_target", expected_sha=head_sha)
    assert out_26 is not None and out_26["verdict"] == "fail"
    summary_26 = gate.decode_summary(out_26["summary_b64"])
    assert any("above the 25-folder batch limit" in r for r in summary_26["reasons"])


def test_kan331_25_paper_submit_batch_without_monkeypatch(tmp_path: Path) -> None:
    repo, _ = _init_git_repo_with_origin_main(tmp_path)
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "rollout-25"], check=True)
    for i in range(1, 26):
        _make_paper_entry(repo, f"PMC0000{i:03d}", pmid=str(500000 + i), doi=f"10.1000/sub25.{i}")
    _git_commit_all(repo, "25 papers")

    res = submit.submit_batch(cwd=repo, skip_check=True, dry_run=True)
    assert res["status"] == "dry_run"
    assert res["mode"] == "batch"
    assert len(res["paper_ids"]) == 25
    assert res["body"].startswith("Papers: PMC0000001, ")
    assert len(res["title"]) <= submit.MAX_TITLE_CHARS

    _make_paper_entry(repo, "PMC0000026", pmid="500026", doi="10.1000/sub25.26")
    with pytest.raises(submit.SubmitError, match="above the limit of 25"):
        submit.submit_batch(cwd=repo, skip_check=True, dry_run=True)


# ---------------------------------------------------------------- 3. Single-author, caps, and truncation invariants


def test_kan331_single_author_third_party_and_cap_invariants(
    tmp_path: Path,
    views_dir: Path,
    synth_reg: Registry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765065600")
    monkeypatch.setenv("GITHUB_SHA", "0" * 40)
    repo = _stage_repo_with_ot(tmp_path / "repo", views_dir)

    # Seed Bob's existing paper on main so Alice's batch edit is a third-party suggestion.
    bob_pmcid = "PMC9810001"
    bob_folder = f"papers/{bob_pmcid[:7]}/{bob_pmcid}"
    bob_blobs = _make_v04_blobs(bob_pmcid, pmid="98100001", doi="10.1000/bob1", contributor="bob-bio")
    for fname, raw in bob_blobs.items():
        dest = repo / bob_folder / fname
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
    _git(repo, "add", bob_folder)
    _git(repo, "commit", "-q", "-m", "Add Bob paper")
    bob_commit_sha = _git(repo, "rev-parse", "HEAD").strip()

    _stub_gate_subprocesses(monkeypatch, synth_reg)

    alice_pmcid = "PMC9810002"
    alice_folder = f"papers/{alice_pmcid[:7]}/{alice_pmcid}"
    alice_blobs = _make_v04_blobs(alice_pmcid, pmid="98100002", doi="10.1000/alice2", contributor="alice-bio")
    bob_doc = yaml.safe_load(bob_blobs["paper.yaml"].decode("utf-8"))
    bob_doc["title"] = "Edited title by Alice"
    bob_edited_paper = yaml.safe_dump(bob_doc, sort_keys=False).encode("utf-8")
    assert bob_edited_paper != bob_blobs["paper.yaml"]

    pr_files = {
        f"{alice_folder}/{k}": v for k, v in alice_blobs.items()
    }
    pr_files[f"{bob_folder}/paper.yaml"] = bob_edited_paper
    remote, head_sha, shas = _make_bare_pr_remote(tmp_path / "rem_auth", repo, 510, pr_files)
    api_files = [
        *(
            {"filename": f"{alice_folder}/{k}", "status": "added", "sha": shas[f"{alice_folder}/{k}"]}
            for k in sorted(alice_blobs)
        ),
        {"filename": f"{bob_folder}/paper.yaml", "status": "modified", "sha": shas[f"{bob_folder}/paper.yaml"]},
    ]
    pr = {
        "number": 510,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001},
        "changed_files": len(api_files),
        "commits": 1,
        "body": f"Papers: {bob_pmcid}, {alice_pmcid}\nBlocked: none\n",
    }
    api = FakeGitHubAPI(
        pr=pr,
        files=api_files,
        commit_pulls={
            bob_commit_sha: [
                {
                    "number": 499,
                    "merged_at": "2026-12-10T10:00:00Z",
                    "base": {"ref": "main"},
                    "user": dict(BOB),
                }
            ]
        },
        comments={
            99: {
                "id": 99,
                "user": {"login": "harlan144", "id": 27825556},
                "author_association": "OWNER",
                "body": f"a4b-approve {head_sha}",
            }
        },
    )

    # issue_comment a4b-approve is strictly N=1 only: ignored on N>1 batch PRs.
    assert gate.run_check(api, repo, 510, "issue_comment", comment_id=99) is None

    # pull_request_target isolates third-party edit as need_owner(third_party_suggestion) while passing Alice's new paper.
    out = gate.run_check(
        api,
        repo,
        510,
        "pull_request_target",
        expected_sha=head_sha,
        remote_url=remote,
        allow_local_remote=True,
        job_start_epoch=time.time(),
    )
    assert out is not None and out["verdict"] == "partial_merge"
    by_pmcid = {r["pmcid"]: r for r in gate.decode_summary(out["summary_b64"])["results"]}
    assert by_pmcid[alice_pmcid]["verdict"] == "pass"
    assert by_pmcid[bob_pmcid]["verdict"] == "need_owner"
    assert by_pmcid[bob_pmcid]["subtype"] == "third_party_suggestion"

    # Commit cap (> 100 commits) fails closed before blob fetch.
    pr_over_commits = {**pr, "commits": gate.MAX_PR_COMMITS + 1}
    api_commits = FakeGitHubAPI(pr=pr_over_commits, files=api_files)
    out_commits = gate.run_check(api_commits, repo, 510, "pull_request_target", expected_sha=head_sha)
    assert out_commits is not None and out_commits["verdict"] == "fail"
    assert any("100" in r for r in gate.decode_summary(out_commits["summary_b64"])["reasons"])

    # Expired unified job deadline fails closed.
    out_timeout = gate.run_check(
        api,
        repo,
        510,
        "pull_request_target",
        expected_sha=head_sha,
        remote_url=remote,
        allow_local_remote=True,
        job_start_epoch=time.time() - (gate.BATCH_JOB_LIMIT_S + 10),
    )
    assert out_timeout is not None and out_timeout["verdict"] == "fail"

    # Deterministic truncation preserves all 25 records within 65_536 B.
    oversized_results = [
        {
            "pmcid": f"PMC9820{i:03d}",
            "folder": f"papers/PMC9820/PMC9820{i:03d}",
            "tree_id": "a" * 40,
            "kind": "new",
            "verdict": "pass" if i < 25 else "fail",
            "subtype": None,
            "reasons": [f"reason-{i}-{j}-" + ("x" * 240) for j in range(5)],
            "claims_hash": "b" * 64,
            "completeness": {"notes": "y" * 2_500},
        }
        for i in range(1, 26)
    ]
    b64 = gate.encode_summary(
        {
            "schema_version": 2,
            "verdict": "partial_merge",
            "mode": "batch",
            "batch_size": 25,
            "checker_main_sha": "c" * 40,
            "counts": {"pass": 24, "fail": 1, "not_checked": 0, "need_owner": 0, "already_merged": 0},
            "body_hash": "0123456789ab",
            "pr_number": 510,
            "checked_sha": "d" * 40,
            "approval_comment_id": None,
            "results": oversized_results,
        }
    )
    assert len(b64.encode("ascii")) <= gate.MAX_SUMMARY_B64_BYTES
    decoded = gate.decode_summary(b64)
    assert len(decoded["results"]) == 25
    assert [r["pmcid"] for r in decoded["results"]] == [f"PMC9820{i:03d}" for i in range(1, 26)]
    assert all(r["tree_id"] == "a" * 40 for r in decoded["results"])


# ---------------------------------------------------------------- 4. Partial merge recovery & dual-app boundary


def test_kan331_25_paper_partial_merge_recovery_and_dual_app_tokens(tmp_path: Path) -> None:
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()

    pmcids = [f"PMC9900{i:03d}" for i in range(1, 26)]
    all_files: dict[str, bytes] = {}
    for idx, pmcid in enumerate(pmcids, start=1):
        all_files.update(_paper_files_map(pmcid, contributor="alice-bio", pmid=f"9900{idx:04d}", doi=f"10.1000/p25.{idx}"))

    pr_head1, pr_shas1 = _push_pr_branch_from_base(tmp_path, origin, base_sha, 600, all_files)
    api_files1 = [{"filename": rel, "status": "added", "sha": pr_shas1[rel]} for rel in sorted(pr_shas1)]

    early1, per_folder1 = gate.classify_batch_pr_files(api_files1, len(api_files1), checkout)
    assert early1 is None and len(per_folder1) == 25
    _, _, tree_ids1, _ = gate.fetch_and_verify_batch_blobs(
        str(origin),
        600,
        pr_head1,
        per_folder1,
        checkout,
        allow_local_remote=True,
        all_api_paths={f["filename"] for f in api_files1},
    )

    body = f"Papers: {', '.join(pmcids)}\nBlocked: none\n"
    bh = gate.compute_body_hash(body)
    pr_obj = {
        "number": 600,
        "state": "open",
        "draft": False,
        "merged": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"sha": pr_head1, "ref": "alice-25-batch"},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": len(api_files1),
        "body": body,
        "labels": [{"name": "partial-merge"}],
    }
    results1 = [
        {
            "pmcid": pid,
            "folder": f"papers/{pid[:7]}/{pid}",
            "tree_id": tree_ids1[f"papers/{pid[:7]}/{pid}"],
            "kind": "new",
            "verdict": "pass" if pid != pmcids[-1] else "fail",
            "reasons": [] if pid != pmcids[-1] else ["QUOTE: bad quote"],
        }
        for pid in pmcids
    ]
    verdict1 = {
        "schema_version": 2,
        "pr_number": 600,
        "checked_sha": pr_head1,
        "checker_main_sha": base_sha,
        "event": "pull_request_target",
        "verdict": "partial_merge",
        "mode": "batch",
        "body_hash": bh,
        "results": results1,
    }
    api = _DesignBFakeAPI("Harlan144/Agents4Bio", origin, checkout, prs={600: pr_obj}, files_by_pr={600: api_files1})

    out1, verif1 = gate._merge.execute_verified_batch_merge(
        api,
        checkout,
        600,
        pr_head1,
        "pull_request_target",
        verdict1,
        remote_url=str(origin),
        allow_local_remote=True,
    )
    assert out1["merge_status"] == gate.MERGE_STATUS_PARTIAL
    assert out1["merged_pmcids"] == ",".join(pmcids[:-1])
    assert out1["dropped_pmcids"] == ""
    assert 600 not in api.closed_prs
    assert len(verif1.merge_subset) == 24

    # Attribution trailers resolve merged papers to Alice only when authored by APP_BOT_ID.
    _git(checkout, "fetch", "-q", str(origin), "refs/heads/main")
    _git(checkout, "checkout", "--detach", "-q", "FETCH_HEAD")
    sample_paper = f"papers/{pmcids[0][:7]}/{pmcids[0]}/paper.yaml"
    assert gate.lookup_original_contributor_id(api, checkout, sample_paper) == ALICE["id"]

    # Forged trailer authored by github-actions[bot] (not APP_BOT_ID) must be rejected.
    spoof_folder = "papers/PMC9909/PMC9909001"
    spoof_files = _paper_files_map("PMC9909001", contributor="alice-bio", pmid="99090001", doi="10.1000/spoof")
    spoof_sha = _commit_to_main_and_origin(
        checkout,
        origin,
        spoof_files,
        msg=f"Spoofed trailer\n\nA4B-Contributor-Id: {BOB['id']}\nA4B-Source-PR: #600\n",
    )
    api.commit_pulls[spoof_sha] = [
        {
            "number": 999,
            "merged_at": "2026-12-15T12:00:00Z",
            "base": {"ref": "main"},
            "head": {"ref": "bot/batch-merge-600-" + ("a" * 12), "repo": {"full_name": "Harlan144/Agents4Bio"}},
            "user": dict(GH_ACTIONS_BOT),
        }
    ]
    assert gate.lookup_original_contributor_id(api, checkout, f"{spoof_folder}/paper.yaml") is None

    # Re-push on original PR #600 with fixed 25th paper: 24 already_merged skip cleanly, 25th merges.
    fixed_25 = _paper_files_map(pmcids[-1], contributor="alice-bio", pmid="99000025", doi="10.1000/p25.25v2")
    pr_head2, pr_shas2 = _push_pr_branch_from_base(
        tmp_path, origin, base_sha, 600, {**all_files, **fixed_25}, branch_name="work_pr_600"
    )
    api_files2 = [{"filename": rel, "status": "added", "sha": pr_shas2[rel]} for rel in sorted(pr_shas2)]
    api.files_by_pr[600] = api_files2
    api.prs[600]["head"]["sha"] = pr_head2
    api.prs[600]["changed_files"] = len(api_files2)

    early2, per_folder2 = gate.classify_batch_pr_files(api_files2, len(api_files2), checkout)
    assert early2 is None and len(per_folder2) == 25
    assert sum(1 for c in per_folder2 if c.kind == "already_merged") == 24
    assert [c.pmcid for c in per_folder2 if c.kind == "new"] == [pmcids[-1]]
    _, _, tree_ids2, _ = gate.fetch_and_verify_batch_blobs(
        str(origin),
        600,
        pr_head2,
        per_folder2,
        checkout,
        allow_local_remote=True,
        all_api_paths={f["filename"] for f in api_files2},
    )
    results2 = [
        (
            {"pmcid": pid, "folder": f"papers/{pid[:7]}/{pid}", "kind": "already_merged", "verdict": "already_merged"}
            if pid != pmcids[-1]
            else {
                "pmcid": pid,
                "folder": f"papers/{pid[:7]}/{pid}",
                "tree_id": tree_ids2[f"papers/{pid[:7]}/{pid}"],
                "kind": "new",
                "verdict": "pass",
            }
        )
        for pid in pmcids
    ]
    cur_main = _git(checkout, "rev-parse", "HEAD").strip()
    verdict2 = {
        "schema_version": 2,
        "pr_number": 600,
        "checked_sha": pr_head2,
        "checker_main_sha": cur_main,
        "event": "pull_request_target",
        "verdict": "partial_merge",
        "mode": "batch",
        "body_hash": bh,
        "results": results2,
    }
    out2, verif2 = gate._merge.execute_verified_batch_merge(
        api,
        checkout,
        600,
        pr_head2,
        "pull_request_target",
        verdict2,
        remote_url=str(origin),
        allow_local_remote=True,
    )
    assert out2["merge_status"] == gate.MERGE_STATUS_PARTIAL
    assert out2["merged_pmcids"] == pmcids[-1]
    assert out2["dropped_pmcids"] == ""
    assert 600 in api.closed_prs
    assert len(verif2.merge_subset) == 1

    # Dual-app token boundary checks across workflows.
    pg_raw = (REPO_ROOT / ".github" / "workflows" / "paper_gate.yml").read_text(encoding="utf-8")
    mw_raw = (REPO_ROOT / ".github" / "workflows" / "merge_worker.yml").read_text(encoding="utf-8")
    pg_wf = yaml.safe_load(pg_raw)
    mw_wf = yaml.safe_load(mw_raw)

    assert "A4B_APP_ID" not in pg_raw
    assert "A4B_APP_PRIVATE_KEY" not in pg_raw
    assert set(re.findall(r"secrets\.\w+", pg_raw)) == {"secrets.A4B_READ_APP_PRIVATE_KEY"}
    assert "A4B_APP_ID" in mw_raw and "A4B_APP_PRIVATE_KEY" in mw_raw
    assert mw_wf["concurrency"]["group"] == "paper-merge-worker"
    assert mw_wf["concurrency"]["cancel-in-progress"] is False
    for jname in ("pushbound", "gate"):
        assert str(gate.APP_BOT_ID) in pg_wf["jobs"][jname]["if"]
        assert "bot/batch-merge-" in pg_wf["jobs"][jname]["if"]
