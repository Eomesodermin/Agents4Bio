"""KAN-328 (KAN-293 Ticket 3): Batch body rules, receipt/commit caps, memoization, and failure-pause."""

from __future__ import annotations

from pathlib import Path
import sys
import time
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import ci_paper_gate as gate  # noqa: E402
import merge_worker as mw  # noqa: E402
from test_kan187_paper_gate import (  # noqa: E402
    FakeGitHubAPI,
    _git,
    _init_repo_with_main,
    _make_bare_pr_remote,
    _sample_yaml_blobs,
)
from test_kan241_gate_recompute import (  # noqa: E402
    ALICE,
    CAROL,
    _commit_receipts,
    _sample_data_bytes,
    _sample_repro_bytes,
)

pytestmark = pytest.mark.usefixtures("no_network")


# ---------------------------------------------------------------- 1. Batch Body Rules & N=1 Parity


def test_n1_body_rules_55bc29b8_parity() -> None:
    pmcid = "PMC1234567"
    assert gate.check_body_rules("Summary only\n", pmcid) == []
    assert gate.check_body_rules("Paper: PMC<id>\n", pmcid) == []
    assert gate.check_body_rules(f"Paper: {pmcid}\nBlocked: none\n", pmcid) == []
    assert gate.check_body_rules(f"Review: {pmcid}\n", pmcid, f"Review {pmcid}") == []
    assert gate.check_body_rules(f"`Paper:` `{pmcid}`\n", pmcid) == []
    assert gate.check_body_rules(f"Papers: {pmcid},\n  PMC1111111\n", pmcid) == [
        f"PR body names PMC1111111 but the files are for {pmcid}"
    ]
    assert gate.check_body_rules("Paper: PMC1111111\n", pmcid, "PMC2222222") == [
        f"PR body names PMC1111111 but the files are for {pmcid}",
        f"PR title names PMC2222222 but the files are for {pmcid}",
    ]
    assert gate.check_body_rules(f"Paper: {pmcid}\nBlocked (PMC9999999): step 4\n", pmcid) == [
        "PR body reports a `Blocked:` reason; resolve it or remove the line / set `Blocked: none`"
    ]


def test_batch_body_rules_papers_formats_bold_backticks_and_comment_injection() -> None:
    batch = {"PMC1000001", "PMC1000002", "PMC1000003", "PMC1000004"}

    # Comma + space separated on one line
    assert gate.check_batch_body_rules(
        "Papers: PMC1000001, PMC1000002 PMC1000003,PMC1000004\nBlocked: none\n",
        "Batch of 4 papers",
        batch,
    ) == {}

    # Multiline indented continuation with bullets, bold, and backticks
    multiline_body = (
        "**Papers:** `PMC1000001`, **PMC1000002**\n"
        "  - `PMC1000003`\n"
        "  - **PMC1000004**\n"
        "Agent: claude-code\n"
        "Blocked:\n"
    )
    assert gate.check_batch_body_rules(multiline_body, "PMC1000001 and 3 more", batch) == {}

    # Repeated Paper: lines (up to 25)
    batch_25 = {f"PMC20000{i:02d}" for i in range(1, 26)}
    repeated_25 = "\n".join(f"Paper: {pid}" for pid in sorted(batch_25)) + "\nBlocked: no\n"
    assert gate.check_batch_body_rules(repeated_25, "Batch 25", batch_25) == {}

    # >25 declared entries fail PR-wide
    repeated_26 = repeated_25 + "Paper: PMC2000026\n"
    over_probs = gate.check_batch_body_rules(repeated_26, "Batch 25", batch_25)
    assert set(over_probs) == batch_25
    assert all(any("25-paper limit" in r for r in rs) for rs in over_probs.values())

    # Comment injection: HTML comments cannot inject extra PMCIDs, and #/prose stops continuation
    comment_safe_body = (
        "<!-- Papers: PMC9999999 -->\n"
        "Papers: PMC1000001 <!-- PMC8888888 -->, PMC1000002,\n"
        "  PMC1000003, PMC1000004\n"
        "  # comment mentioning PMC7777777\n"
        "  Agent: codex\n"
        "Blocked: no\n"
    )
    assert gate.check_batch_body_rules(comment_safe_body, "Batch", batch) == {}

    # Attempted comment injection inside indented continuation stops continuation -> PMC1000004 omitted -> flagged
    injected_body = (
        "Papers: PMC1000001, PMC1000002\n"
        "  PMC1000003 # sneaky PMC9999999\n"
        "  PMC1000004\n"
    )
    inj_probs = gate.check_batch_body_rules(injected_body, "Batch", batch)
    assert "PMC1000003" in inj_probs and "PMC1000004" in inj_probs
    assert "PMC1000001" not in inj_probs and "PMC1000002" not in inj_probs

    # Unclosed HTML comment cannot smuggle header
    unclosed = "Papers: PMC1000001, PMC1000002\n<!--\nPapers: PMC1000003, PMC1000004\n"
    unclosed_probs = gate.check_batch_body_rules(unclosed, "Batch", batch)
    assert "PMC1000003" in unclosed_probs and "PMC1000004" in unclosed_probs


def test_batch_body_rules_exact_set_mismatch_title_and_blocked_semantics() -> None:
    batch = {"PMC1000001", "PMC1000002", "PMC1000003"}

    # Missing header entirely -> PR-wide block across all folders
    missing_hdr = gate.check_batch_body_rules("Agent: x\nModel: y\n", "Batch", batch)
    assert set(missing_hdr) == batch

    # Extra PMCID in Papers: -> PR-wide block
    extra_hdr = gate.check_batch_body_rules("Papers: PMC1000001, PMC1000002, PMC1000003, PMC9999999\n", "Batch", batch)
    assert set(extra_hdr) == batch
    assert all(any("PMC9999999" in r for r in rs) for rs in extra_hdr.values())

    # Subset declared (PMC1000003 omitted) -> only PMC1000003 flagged
    subset_hdr = gate.check_batch_body_rules("Papers: PMC1000001, PMC1000002\n", "Batch", batch)
    assert set(subset_hdr) == {"PMC1000003"}

    # Unrelated PMCID in title -> PR-wide block
    title_mismatch = gate.check_batch_body_rules("Papers: PMC1000001, PMC1000002, PMC1000003\n", "Add PMC9999999", batch)
    assert set(title_mismatch) == batch

    # Global Blocked: blocks all papers
    global_block = gate.check_batch_body_rules(
        "Papers: PMC1000001, PMC1000002, PMC1000003\nBlocked: step 4, Section 2, paywalled\n",
        "Batch",
        batch,
    )
    assert set(global_block) == batch

    # Repeated per-paper Blocked (PMC<id>): blocks only named papers; Blocked (PMC...): none does not block
    per_paper_block = gate.check_batch_body_rules(
        "Papers: PMC1000001, PMC1000002, PMC1000003\n"
        "Blocked (PMC1000001): step 4, Results, missing table\n"
        "Blocked (PMC1000003): step 5, Methods, ambiguous\n"
        "Blocked (PMC1000002): none\n",
        "Batch",
        batch,
    )
    assert set(per_paper_block) == {"PMC1000001", "PMC1000003"}

    # Out-of-batch Blocked (PMC<id>): blocks ALL papers in the entire PR (prevents typo bypass)
    out_of_batch_block = gate.check_batch_body_rules(
        "Papers: PMC1000001, PMC1000002, PMC1000003\n"
        "Blocked (PMC1000099): step 4, Results, typo in PMCID\n",
        "Batch",
        batch,
    )
    assert set(out_of_batch_block) == batch
    assert all(any("out-of-batch" in r for r in rs) for rs in out_of_batch_block.values())


def test_run_check_batch_blocked_and_undeclared_yield_partial_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "BATCH_MAX_PAPERS", 25)
    repo = _init_repo_with_main(tmp_path / "repo")

    pr_files: dict[str, bytes] = {}
    for idx, pmcid in enumerate(("PMC8200001", "PMC8200002", "PMC8200003"), start=1):
        blobs = _sample_yaml_blobs(pmcid=pmcid, pmid=f"8200000{idx}", doi=f"10.1000/t3b{idx}")
        for fname, raw in blobs.items():
            pr_files[f"papers/{pmcid[:7]}/{pmcid}/{fname}"] = raw

    rem_dir = tmp_path / "remote"
    rem_dir.mkdir(parents=True, exist_ok=True)
    remote, head_sha, shas = _make_bare_pr_remote(rem_dir, repo, 301, pr_files)
    pr = {
        "number": 301,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001},
        "changed_files": len(pr_files),
        "commits": 1,
        # PMC8200001 passes; PMC8200002 is Blocked (PMC8200002); PMC8200003 is omitted from Papers:
        "body": (
            "Papers: PMC8200001,\n"
            "  PMC8200002\n"
            "Blocked (PMC8200002): step 4, Results, declined\n"
        ),
    }
    api = FakeGitHubAPI(pr=pr, files=[{"filename": rel, "status": "added", "sha": shas[rel]} for rel in sorted(pr_files)])

    def ok_stage(_repo: Path, _cls: gate.FileClassification, raw_blobs: dict[str, bytes]) -> tuple[dict[str, Any], list[str]]:
        docs = {name[:-5]: yaml.safe_load(raw_blobs[name].decode("utf-8")) for name in gate.ENTRY_FILES}
        return {"docs": docs, "check_paper": {"result": "passed"}}, []

    out = gate.run_check(
        api, repo, 301, "pull_request_target",
        expected_sha=head_sha, remote_url=remote, allow_local_remote=True, stage_runner=ok_stage,
    )
    assert out is not None
    assert out["verdict"] == "partial_merge"
    assert out["pass_pmcids"] == "PMC8200001"
    summary = gate.decode_summary(out["summary_b64"])
    by_pmc = {r["pmcid"]: r for r in summary["results"]}
    assert by_pmc["PMC8200001"]["verdict"] == "pass"
    assert by_pmc["PMC8200002"]["verdict"] == "need_owner" and by_pmc["PMC8200002"]["subtype"] == "blocked"
    assert by_pmc["PMC8200003"]["verdict"] == "need_owner" and by_pmc["PMC8200003"]["subtype"] == "blocked"


# ---------------------------------------------------------------- 2. Structural Bounds & Daily Receipt Cap


def test_max_pr_commits_100_and_max_receipts_scanned_5000(tmp_path: Path) -> None:
    assert gate.MAX_PR_COMMITS == 100
    assert gate.MAX_RECEIPTS_SCANNED == 5_000

    assert gate._validate_commits_count({"commits": 51}) is None
    assert gate._validate_commits_count({"commits": 100}) is None
    assert "100-commit limit" in (gate._validate_commits_count({"commits": 101}) or "")

    # Verify >500 receipts (505) in 24h window scans without hitting old 500 cap (fast single git commit)
    repo = _init_repo_with_main(tmp_path / "repo_receipts")
    for i in range(505):
        pmcid = f"PMC7800{i:03d}"
        rel = repo / "papers" / pmcid[:7] / pmcid / "reproductions" / f"lab-{i}.yaml"
        rel.parent.mkdir(parents=True, exist_ok=True)
        uid = 9001 if i < 2 else 9002
        rel.write_text(
            yaml.safe_dump({"paper_id": pmcid, "provenance": {"contributor": f"lab-{i}", "contributor_id": uid}}),
            encoding="utf-8",
        )
    _git(repo, "add", "papers")
    _git(repo, "commit", "-qm", "Add 505 receipts")
    assert gate.count_receipts_by_id(repo, 9001) == 2


def test_batch_daily_receipt_cap_sorted_pmcid_order_in_gate_and_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "BATCH_MAX_PAPERS", 25)
    repo = _init_repo_with_main(tmp_path / "repo_repro")

    # 2 receipts already merged on main for CAROL in the last 24h -> 3 batch slots remain (cap = 5).
    _commit_receipts(repo, CAROL["id"], 2, start=10)
    assert gate.count_receipts_by_id(repo, CAROL["id"]) == 2

    # Prepare 6 merged papers on main (by ALICE) with data.yaml so CAROL can add reproductions.
    pmcids = ["PMC8500001", "PMC8500002", "PMC8500003", "PMC8500004", "PMC8500005", "PMC8500006"]
    pr_files: dict[str, bytes] = {}
    for idx, pmcid in enumerate(pmcids, start=1):
        folder = f"papers/{pmcid[:7]}/{pmcid}"
        blobs = _sample_yaml_blobs(pmcid=pmcid, pmid=f"8500000{idx}", doi=f"10.1000/repro{idx}", contributor=ALICE["login"])
        d_dir = tmp_path / f"d{idx}"
        r_dir = tmp_path / f"r{idx}"
        d_dir.mkdir(parents=True, exist_ok=True)
        r_dir.mkdir(parents=True, exist_ok=True)
        raw_data, tsv = _sample_data_bytes(d_dir, pmcid=pmcid, contributor=ALICE["login"], contributor_id=ALICE["id"])
        for fname, raw in blobs.items():
            dest = repo / folder / fname
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
        (repo / folder / "data.yaml").write_bytes(raw_data)
        repro_bytes = _sample_repro_bytes(raw_data, tsv, r_dir, paper_id=pmcid, contributor=CAROL["login"], contributor_id=CAROL["id"])
        pr_files[f"{folder}/reproductions/{CAROL['login']}.yaml"] = repro_bytes
    _git(repo, "add", "papers")
    _git(repo, "commit", "-qm", "Add 6 base papers with data")

    # Submit PR in unsorted order; PMC8500001 is Blocked (PMC8500001) so it must NOT consume a slot!
    # Therefore passing reproductions should be PMC8500002, PMC8500003, PMC8500004 (3 slots -> 2+3=5),
    # and PMC8500005, PMC8500006 must fail with "reproduction cap reached".
    rem_root = tmp_path / "remote_repro"
    rem_root.mkdir(parents=True, exist_ok=True)
    remote, head_sha, shas = _make_bare_pr_remote(rem_root, repo, 401, pr_files)
    api_files = [
        {"filename": rel, "status": "added", "sha": shas[rel]}
        for rel in reversed(sorted(pr_files))
    ]
    pr = {
        "number": 401,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": head_sha},
        "user": CAROL,
        "changed_files": len(api_files),
        "commits": 1,
        "body": (
            f"Papers: {', '.join(reversed(pmcids))}\n"
            "Blocked (PMC8500001): step 5, Methods, awaiting author reply\n"
        ),
    }
    api = FakeGitHubAPI(pr=pr, files=api_files)

    def repro_stage(_repo: Path, cls: gate.FileClassification, raw_blobs: dict[str, bytes]) -> tuple[dict[str, Any], list[str]]:
        docs = {name[:-5]: yaml.safe_load(raw_blobs[name].decode("utf-8")) for name in gate.ENTRY_FILES}
        docs["data"] = yaml.safe_load(raw_blobs["data.yaml"].decode("utf-8"))
        repro_rel = next(iter(cls.files_by_name))
        docs["reproductions"] = {repro_rel: yaml.safe_load(raw_blobs[repro_rel].decode("utf-8"))}
        return {"docs": docs, "check_data": {"passed": True}}, []

    out = gate.run_check(
        api, repo, 401, "pull_request_target",
        expected_sha=head_sha, remote_url=remote, allow_local_remote=True, stage_runner=repro_stage,
    )
    assert out is not None
    assert out["verdict"] == "partial_merge"
    assert out["pass_pmcids"] == "PMC8500002,PMC8500003,PMC8500004"
    summary = gate.decode_summary(out["summary_b64"])
    by_pmc = {r["pmcid"]: r for r in summary["results"]}
    assert by_pmc["PMC8500001"]["verdict"] == "need_owner"
    assert by_pmc["PMC8500001"]["subtype"] == "blocked"
    for pid in ("PMC8500002", "PMC8500003", "PMC8500004"):
        assert by_pmc[pid]["verdict"] == "pass"
    for pid in ("PMC8500005", "PMC8500006"):
        assert by_pmc[pid]["verdict"] == "fail"
        assert any("reproduction cap reached" in r for r in by_pmc[pid]["reasons"])

    # Merge-side batch cap enforcement in sorted PMCID order
    unsorted_cands = [
        gate.FileClassification("reproduction_add", pid, pid[:7], f"papers/{pid[:7]}/{pid}")
        for pid in ("PMC8500006", "PMC8500003", "PMC8500005", "PMC8500002", "PMC8500004")
    ]
    kept, dropped = gate.enforce_merge_batch_reproduction_cap(repo, CAROL["id"], unsorted_cands)
    assert sorted(c.pmcid for c in kept) == ["PMC8500002", "PMC8500003", "PMC8500004"]
    assert set(dropped) == {"PMC8500005", "PMC8500006"}
    assert all("reproduction cap reached" in msg for msg in dropped.values())


def test_merge_worker_enforces_daily_receipt_cap_across_burst_without_refresh_main(
    tmp_path: Path,
) -> None:
    repo = _init_repo_with_main(tmp_path / "repo_mw")
    _commit_receipts(repo, CAROL["id"], 4, start=10)  # 1 slot remaining

    prs: dict[int, dict[str, Any]] = {}
    files_by_pr: dict[int, list[dict[str, Any]]] = {}
    queue: list[dict[str, Any]] = []
    remote_dir = tmp_path / "remotes"
    remote_dir.mkdir()
    bare_origin = remote_dir / "origin.git"
    _git(tmp_path, "clone", "--bare", "-q", str(repo), str(bare_origin))

    for idx, pr_num in enumerate((601, 602), start=1):
        pmcid = f"PMC860000{idx}"
        folder = f"papers/{pmcid[:7]}/{pmcid}"
        blobs = _sample_yaml_blobs(pmcid=pmcid, pmid=f"8600000{idx}", doi=f"10.1000/mw{idx}", contributor=ALICE["login"])
        md_dir = tmp_path / f"md{idx}"
        mr_dir = tmp_path / f"mr{idx}"
        md_dir.mkdir(parents=True, exist_ok=True)
        mr_dir.mkdir(parents=True, exist_ok=True)
        raw_data, tsv = _sample_data_bytes(md_dir, pmcid=pmcid, contributor=ALICE["login"], contributor_id=ALICE["id"])
        for fname, raw in blobs.items():
            dest = repo / folder / fname
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
        (repo / folder / "data.yaml").write_bytes(raw_data)
        _git(repo, "add", folder)
        _git(repo, "commit", "-qm", f"Add {pmcid}")
        _git(repo, "push", "-q", str(bare_origin), "HEAD:refs/heads/main")
        base_sha = _git(repo, "rev-parse", "HEAD")

        repro_bytes = _sample_repro_bytes(raw_data, tsv, mr_dir, paper_id=pmcid, contributor=CAROL["login"], contributor_id=CAROL["id"])
        rel = f"{folder}/reproductions/{CAROL['login']}.yaml"
        sub_remote, head_sha, shas = _make_bare_pr_remote(remote_dir, repo, pr_num, {rel: repro_bytes})
        _git(Path(sub_remote), "push", "-q", str(bare_origin), f"refs/pull/{pr_num}/head:refs/pull/{pr_num}/head")
        prs[pr_num] = {
            "number": pr_num,
            "state": "open",
            "draft": False,
            "base": {"ref": "main", "sha": base_sha},
            "head": {"sha": head_sha, "ref": f"repro-{idx}"},
            "user": CAROL,
            "changed_files": 1,
            "commits": 1,
            "body": f"Paper: {pmcid}\nBlocked: none\n",
            "mergeable": True,
            "mergeable_state": "clean",
            "comments": 0,
        }
        files_by_pr[pr_num] = [{"filename": rel, "status": "added", "sha": shas[rel]}]
        queue.append(
            {
                "pr_number": pr_num,
                "head_sha": head_sha,
                "checker_main_sha": base_sha,
                "verdict": "merge",
                "pmcid": pmcid,
                "mode": "reproduction_add",
                "passed_at": f"2026-12-13T00:0{idx}:00Z",
            }
        )

    class _BurstReproAPI(mw.MergeWorkerGitHubAPI):
        def __init__(self) -> None:
            super().__init__("owner/repo")
            self.prs = prs
            self.files_by_pr = files_by_pr
            self.merged_calls: list[int] = []
            self.live_sha = _git(repo, "rev-parse", "HEAD")

        def get_pr(self, pr_number: int) -> dict[str, Any]:
            return dict(self.prs[pr_number])

        def list_pr_files(self, pr_number: int, max_files: int = gate.MAX_PR_FILES) -> list[dict[str, Any]]:
            return list(self.files_by_pr[pr_number])

        def list_pr_reviews(self, pr_number: int, max_pages: int = 10) -> list[dict[str, Any]]:
            return []

        def list_issue_comments(self, pr_number: int, total: int | None = None) -> list[dict[str, Any]]:
            return []

        def create_comment(self, pr_number: int, body: str) -> dict[str, Any]:
            return {"id": 1, "body": body}

        def add_labels(self, pr_number: int, labels: list[str]) -> None:
            pass

        def remove_label(self, pr_number: int, label: str) -> None:
            pass

        def get_ref(self, ref: str = "heads/main") -> dict[str, Any]:
            return {"object": {"sha": self.live_sha}}

        def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
            self.merged_calls.append(pr_number)
            return {"merged": True, "sha": f"{pr_number:040x}"}

    b_api = _BurstReproAPI()
    summary = mw.run_merge_worker(
        b_api,
        queue=queue,
        repo_root=repo,
        refresh_main=False,
        verify_repo=True,
        verify_post_merge=False,
        dispatch_after_merge=False,
        remote_url=str(bare_origin),
        allow_local_remote=True,
    )
    assert [m["pr_number"] for m in summary["merged"]] == [601]
    assert len(summary["skipped"]) == 1
    assert summary["skipped"][0]["pr_number"] == 602
    assert "reproduction cap reached" in summary["skipped"][0]["detail"]


# ---------------------------------------------------------------- 3. lookup_original_contributor_id Memoization


def test_lookup_original_contributor_id_commit_sha_and_orig_pr_memoization(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo_memo")
    pmcids = [f"PMC87000{i:02d}" for i in range(1, 6)]
    for idx, pmcid in enumerate(pmcids, start=1):
        folder = f"papers/{pmcid[:7]}/{pmcid}"
        blobs = _sample_yaml_blobs(pmcid=pmcid, pmid=f"870000{idx:02d}", doi=f"10.1000/memo{idx}", contributor=ALICE["login"])
        for fname, raw in blobs.items():
            dest = repo / folder / fname
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
    _git(repo, "add", "papers")
    _git(repo, "commit", "-qm", "Batch add 5 papers (#700)")
    batch_commit = _git(repo, "rev-parse", "HEAD")

    class _CountingAPI(FakeGitHubAPI):
        def __init__(self, commit_pulls: dict[str, list[dict[str, Any]]], prs_by_num: dict[int, dict[str, Any]]) -> None:
            super().__init__(commit_pulls=commit_pulls)
            self.prs_by_num = prs_by_num
            self.commit_pull_calls: list[str] = []
            self.get_pr_calls: list[int] = []

        def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
            self.commit_pull_calls.append(commit_sha)
            return super().list_commit_pulls(commit_sha)

        def get_pr(self, pr_number: int) -> dict[str, Any]:
            self.get_pr_calls.append(pr_number)
            return self.prs_by_num[pr_number]

    c_api = _CountingAPI(
        commit_pulls={
            batch_commit: [
                {"number": 700, "merged_at": "2026-12-12T00:00:00Z", "merge_commit_sha": batch_commit, "user": ALICE}
            ]
        },
        prs_by_num={700: {"number": 700, "user": ALICE}},
    )

    # Without passing memo: per-api cache ensures 5 lookups for the same commit_sha make 1 API call.
    for pmcid in pmcids:
        uid = gate.lookup_original_contributor_id(c_api, repo, f"papers/{pmcid[:7]}/{pmcid}")
        assert uid == ALICE["id"]
    assert c_api.commit_pull_calls == [batch_commit]

    # Explicit memo dict also works cleanly across both commit_sha and orig_pr caches.
    explicit_memo: dict[str, dict[Any, Any]] = {}
    c_api2 = _CountingAPI(
        commit_pulls=c_api.commit_pulls,
        prs_by_num=c_api.prs_by_num,
    )
    for pmcid in pmcids:
        assert gate.lookup_original_contributor_id(c_api2, repo, f"papers/{pmcid[:7]}/{pmcid}", memo=explicit_memo) == ALICE["id"]
        assert gate._cached_get_pr(c_api2, 700, explicit_memo)["user"]["id"] == ALICE["id"]
    assert len(c_api2.commit_pull_calls) == 1
    assert len(c_api2.get_pr_calls) == 1

    # MagicMock api never crashes when checking _contributor_lookup_memo
    mock_api = MagicMock()
    mock_api.list_commit_pulls.return_value = c_api.commit_pulls[batch_commit]
    assert gate.lookup_original_contributor_id(mock_api, repo, f"papers/{pmcids[0][:7]}/{pmcids[0]}") == ALICE["id"]
    assert gate.lookup_original_contributor_id(mock_api, repo, f"papers/{pmcids[1][:7]}/{pmcids[1]}") == ALICE["id"]
    assert mock_api.list_commit_pulls.call_count == 1


# ---------------------------------------------------------------- 4. KAN-207 Batch Failure-Pause Semantics


def test_kan207_batch_failure_pause_semantics_and_cli_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 24/25 passing + 1 fail -> NOT a whole-PR or majority failure (False)
    res_24_1 = [{"verdict": "pass"} for _ in range(24)] + [{"verdict": "fail"}]
    assert gate.is_batch_failure_for_pause(res_24_1) is False

    # 24/25 passing + 1 not_checked -> False
    assert gate.is_batch_failure_for_pause([{"verdict": "pass"}] * 24 + [{"verdict": "not_checked"}]) is False

    # 13/25 passing + 12/25 failing (48% <= 50%) -> False; 12/25 passing + 13/25 failing (52% > 50%) -> True
    assert gate.is_batch_failure_for_pause([{"verdict": "pass"}] * 13 + [{"verdict": "fail"}] * 12) is False
    assert gate.is_batch_failure_for_pause([{"verdict": "pass"}] * 12 + [{"verdict": "fail"}] * 13) is True

    # Whole-PR failure (0 pass, >=1 fail) -> True
    assert gate.is_batch_failure_for_pause([{"verdict": "need_owner"}] * 24 + [{"verdict": "fail"}]) is True

    # All already_merged -> False
    assert gate.is_batch_failure_for_pause([{"verdict": "already_merged"}] * 3) is False

    # N = 1
    assert gate.is_batch_failure_for_pause([{"verdict": "fail"}]) is True
    assert gate.is_batch_failure_for_pause([{"verdict": "not_checked"}]) is False
    assert gate.is_batch_failure_for_pause([{"verdict": "pass"}]) is False

    # CLI check exits 0 on partial_merge so KAN-240 trigger bounds do not treat partial_merge as failure
    monkeypatch.setattr(
        gate,
        "run_check",
        lambda *_a, **_kw: {
            "verdict": "partial_merge",
            "checked_sha": "a" * 40,
            "pmcid": "",
            "pmcids": "PMC1,PMC2",
            "pass_pmcids": "PMC1",
            "summary_b64": "e30=",
        },
    )
    out_file = tmp_path / "gh_out.txt"
    rc = gate.main([
        "check", "--repo", "owner/repo", "--pr", "10", "--event", "pull_request_target",
        "--repo-root", str(tmp_path), "--github-output", str(out_file),
    ])
    assert rc == 0
