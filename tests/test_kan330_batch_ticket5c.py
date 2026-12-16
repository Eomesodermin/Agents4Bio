"""KAN-330 (KAN-293 Ticket 5c): Design B index-only partial merge, per-path already_merged, stale_checker, and bot exclusions."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import ci_paper_gate as gate  # noqa: E402
import merge_worker as mw  # noqa: E402
import sweep_paper_gate as sweep  # noqa: E402
from conftest import init_git_repo as _init_repo_with_main, run_git as _git  # noqa: E402
from test_kan187_paper_gate import _make_bare_pr_remote, _sample_yaml_blobs  # noqa: E402

pytestmark = pytest.mark.usefixtures("no_network")

ALICE = {"id": 1001, "login": "alice-bio", "type": "User"}
BOB = {"id": 1002, "login": "bob-bio", "type": "User"}
APP_BOT = {"id": gate.APP_BOT_ID, "login": gate.APP_BOT_LOGIN, "type": "Bot"}
READ_APP_BOT = {"id": gate.READ_APP_BOT_ID, "login": gate.READ_APP_BOT_LOGIN, "type": "Bot"}
GH_ACTIONS_BOT = {"id": gate.GITHUB_ACTIONS_BOT_ID, "login": gate.GITHUB_ACTIONS_BOT_LOGIN, "type": "Bot"}
NOW = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)


def _paper_files_map(
    pmcid: str,
    *,
    contributor: str = "alice-bio",
    pmid: str = "11111111",
    doi: str = "10.1234/t5c",
    with_data: bool = False,
    author_id: int = 1001,
) -> dict[str, bytes]:
    blobs = _sample_yaml_blobs(pmcid=pmcid, contributor=contributor, pmid=pmid, doi=doi)
    folder = f"papers/{pmcid[:7]}/{pmcid}"
    out = {f"{folder}/{k}": v for k, v in blobs.items()}
    if with_data:
        out[f"{folder}/data.yaml"] = (
            'schema_version: "0.4"\n'
            f'paper_id: "{pmcid}"\n'
            "provenance:\n"
            f'  contributor: "{contributor}"\n'
            f"  contributor_id: {author_id}\n"
            '  agent: "test-agent"\n'
            '  model: "test-model"\n'
            "datasets: []\n"
        ).encode("utf-8")
    return out


def _commit_to_main_and_origin(
    checkout: Path,
    origin: Path,
    rel_blobs: dict[str, bytes],
    msg: str = "Commit on main",
) -> str:
    for rel, raw in sorted(rel_blobs.items()):
        dest = checkout / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
    _git(checkout, "add", *sorted(rel_blobs))
    _git(checkout, "commit", "-q", "-m", msg)
    sha = _git(checkout, "rev-parse", "HEAD").strip()
    _git(checkout, "push", "-q", str(origin), "HEAD:refs/heads/main")
    return sha


def _setup_origin_and_checkout(tmp_path: Path) -> tuple[Path, Path]:
    seed = _init_repo_with_main(tmp_path / "seed")
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "clone", "--bare", "-q", str(seed), str(origin)], check=True)
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "clone", "-q", str(origin), str(checkout)], check=True)
    _git(checkout, "config", "user.name", "Maintainer")
    _git(checkout, "config", "user.email", "maintainer@users.noreply.github.com")
    return origin, checkout


def _push_pr_branch_from_base(
    tmp_path: Path,
    origin: Path,
    base_sha: str,
    pr_number: int,
    rel_blobs: dict[str, bytes],
    *,
    branch_name: str | None = None,
) -> tuple[str, dict[str, str]]:
    work = tmp_path / (branch_name or f"work_pr_{pr_number}")
    if not work.exists():
        subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
        _git(work, "config", "user.name", "Alice")
        _git(work, "config", "user.email", "alice-bio@users.noreply.github.com")
        _git(work, "checkout", "-q", "-b", f"pr-{pr_number}", base_sha)
    for rel, raw in sorted(rel_blobs.items()):
        dest = work / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
    _git(work, "add", *sorted(rel_blobs))
    _git(work, "commit", "-q", "-m", f"PR #{pr_number} commit")
    head_sha = _git(work, "rev-parse", "HEAD").strip()
    _git(work, "push", "-q", "--force", str(origin), f"HEAD:refs/pull/{pr_number}/head")
    shas = {
        rel: _git(work, "rev-parse", f"HEAD:{rel}").strip()
        for rel in rel_blobs
    }
    return head_sha, shas


class _DesignBFakeAPI(gate.GitHubAPI):
    """Git-backed fake GitHub API supporting Design B bot PRs, commits, labels, comments, and dispatches."""

    def __init__(
        self,
        repo_name: str,
        origin: Path,
        checkout: Path,
        *,
        prs: dict[int, dict[str, Any]] | None = None,
        files_by_pr: dict[int, list[dict[str, Any]]] | None = None,
        commit_pulls: dict[str, list[dict[str, Any]]] | None = None,
        token: str = "ghs_test_secret_token",
    ) -> None:
        super().__init__(repo_name, token=token)
        self.origin = origin
        self.checkout = checkout
        self.prs: dict[int, dict[str, Any]] = {k: dict(v) for k, v in (prs or {}).items()}
        self.files_by_pr: dict[int, list[dict[str, Any]]] = {k: list(v) for k, v in (files_by_pr or {}).items()}
        self.commit_pulls: dict[str, list[dict[str, Any]]] = dict(commit_pulls or {})
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.labels: dict[int, set[str]] = {
            num: {lb["name"] for lb in (p.get("labels") or []) if isinstance(lb, dict) and lb.get("name")}
            for num, p in self.prs.items()
        }
        self.next_pr_num = max(self.prs, default=100) + 1
        self.next_comment_id = 1
        self.closed_prs: list[int] = []
        self.deleted_branches: list[str] = []
        self.merged_calls: list[tuple[int, str, str, str]] = []
        self.pages_dispatches: list[str] = []
        self.tv_dispatches: list[tuple[str, dict[str, Any] | None]] = []
        self.gate_dispatches: list[tuple[int, str, str, int | None]] = []
        self.bot_pr_user: dict[str, Any] = dict(APP_BOT)
        self.bot_pr_head_repo: str = repo_name
        self.merge_failures_by_pr: dict[int, list[Exception]] = {}
        self.get_pr_lag_polls: dict[int, int] = {}
        self.tamper_bot_pr_files: dict[int, list[dict[str, Any]]] = {}
        self.tamper_merge_commit_files: dict[str, list[dict[str, Any]]] = {}
        self.workflow_runs: list[dict[str, Any]] = []
        self.artifacts_by_run: dict[int, list[dict[str, Any]]] = {}
        self.artifact_zips: dict[int, bytes] = {}

    def get_pr(self, pr_number: int) -> dict[str, Any]:
        pr = dict(self.prs[pr_number])
        head = dict(pr.get("head") or {})
        ref = head.get("ref")
        if isinstance(ref, str) and ref.startswith("bot/batch-merge-") and pr.get("state") == "open":
            proc = subprocess.run(
                ["git", "-C", str(self.origin), "rev-parse", "--verify", f"refs/heads/{ref}"],
                capture_output=True,
                check=False,
            )
            if proc.returncode == 0:
                head["sha"] = proc.stdout.decode("ascii").strip()
                pr["head"] = head
        rem = self.get_pr_lag_polls.get(pr_number, 0)
        if rem > 0:
            self.get_pr_lag_polls[pr_number] = rem - 1
            lagged = dict(pr)
            lagged["changed_files"] = int(pr.get("changed_files") or 0) + 1
            return lagged
        return pr

    def list_pr_files(self, pr_number: int, max_files: int = gate.MAX_PR_FILES) -> list[dict[str, Any]]:
        if pr_number in self.tamper_bot_pr_files:
            return list(self.tamper_bot_pr_files[pr_number])
        return list(self.files_by_pr.get(pr_number, []))

    def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
        return list(self.commit_pulls.get(commit_sha, []))

    def find_open_pr(self, branch: str, *, base: str = "main") -> dict[str, Any] | None:
        for pr in self.prs.values():
            if (
                pr.get("state") == "open"
                and (pr.get("base") or {}).get("ref") == base
                and (pr.get("head") or {}).get("ref") == branch
            ):
                return dict(pr)
        return None

    def create_pr(self, branch: str, title: str, body: str, *, base: str = "main") -> dict[str, Any]:
        num = self.next_pr_num
        self.next_pr_num += 1
        head_sha = _git(self.origin, "rev-parse", f"refs/heads/{branch}").strip()
        diff_names = [
            ln.strip()
            for ln in _git(self.origin, "diff", "--name-only", "refs/heads/main", head_sha).splitlines()
            if ln.strip()
        ]
        pr_files = [
            {"filename": p, "status": "added", "sha": _git(self.origin, "rev-parse", f"{head_sha}:{p}").strip()}
            for p in diff_names
        ]
        pr_obj = {
            "number": num,
            "state": "open",
            "draft": False,
            "merged": False,
            "title": title,
            "body": body,
            "base": {"ref": base, "sha": _git(self.origin, "rev-parse", f"refs/heads/{base}").strip()},
            "head": {"ref": branch, "sha": head_sha, "repo": {"full_name": self.bot_pr_head_repo}},
            "user": dict(self.bot_pr_user),
            "changed_files": len(pr_files),
            "commits": 1,
        }
        self.prs[num] = pr_obj
        self.files_by_pr[num] = pr_files
        return dict(pr_obj)

    def close_pr(self, pr_number: int) -> dict[str, Any]:
        self.closed_prs.append(pr_number)
        if pr_number in self.prs:
            self.prs[pr_number]["state"] = "closed"
        return dict(self.prs.get(pr_number, {}))

    def delete_branch(self, branch: str) -> None:
        self.deleted_branches.append(branch)
        subprocess.run(
            ["git", "-C", str(self.origin), "update-ref", "-d", f"refs/heads/{branch}"],
            capture_output=True,
            check=False,
        )

    def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
        self.merged_calls.append((pr_number, sha, title, message))
        failures = self.merge_failures_by_pr.get(pr_number)
        if failures:
            raise failures.pop(0)

        pr = self.prs[pr_number]
        head_ref = (pr.get("head") or {}).get("ref")
        # Squash-commit the PR's changed files onto origin/main using index-only commit
        base_sha = _git(self.origin, "rev-parse", "refs/heads/main").strip()
        merge_work = self.checkout.parent / f"_fake_merge_work_{pr_number}_{len(self.merged_calls)}"
        if not merge_work.exists():
            subprocess.run(["git", "clone", "-q", str(self.origin), str(merge_work)], check=True)
        _git(merge_work, "fetch", "-q", str(self.origin), "refs/heads/main")
        _git(merge_work, "checkout", "--detach", "-q", "FETCH_HEAD")
        pr_files = self.files_by_pr[pr_number]
        if head_ref and str(head_ref).startswith("bot/batch-merge-"):
            _git(merge_work, "fetch", "-q", str(self.origin), f"refs/heads/{head_ref}")
            src_sha = _git(merge_work, "rev-parse", "FETCH_HEAD").strip()
            author_name, author_email = gate.APP_BOT_LOGIN, gate.APP_BOT_EMAIL
        else:
            _git(merge_work, "fetch", "-q", str(self.origin), f"refs/pull/{pr_number}/head")
            src_sha = _git(merge_work, "rev-parse", "FETCH_HEAD").strip()
            author_name, author_email = "Alice", "alice-bio@users.noreply.github.com"
        for f in pr_files:
            rel = f["filename"]
            blob = subprocess.run(
                ["git", "-C", str(merge_work), "show", f"{src_sha}:{rel}"],
                capture_output=True,
                check=True,
            ).stdout
            dest = merge_work / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(blob)
        _git(merge_work, "add", *[f["filename"] for f in pr_files])
        _git(merge_work, "-c", f"user.name={author_name}", "-c", f"user.email={author_email}", "commit", "-q", "-m", f"{title}\n\n{message}")
        merge_sha = _git(merge_work, "rev-parse", "HEAD").strip()
        _git(merge_work, "push", "-q", str(self.origin), "HEAD:refs/heads/main")
        pr["state"] = "closed"
        pr["merged"] = True
        pr["merged_at"] = "2026-12-13T12:05:00Z"
        pr["merge_commit_sha"] = merge_sha
        commit_pull_pr = {k: v for k, v in pr.items() if k != "merged_by"}
        pr["merged_by"] = (
            dict(self.bot_pr_user)
            if (head_ref and str(head_ref).startswith("bot/batch-merge-"))
            else dict(pr.get("user") or ALICE)
        )
        self.commit_pulls[merge_sha] = [commit_pull_pr]
        return {"merged": True, "sha": merge_sha, "parent": base_sha}

    def get_commit(self, commit_sha: str) -> dict[str, Any]:
        if commit_sha in self.tamper_merge_commit_files:
            return {"sha": commit_sha, "parents": [], "files": self.tamper_merge_commit_files[commit_sha]}
        names = [
            ln.strip()
            for ln in _git(self.origin, "diff-tree", "--no-commit-id", "--name-only", "-r", commit_sha).splitlines()
            if ln.strip()
        ]
        parents = [
            {"sha": p}
            for p in _git(self.origin, "rev-list", "--parents", "-n", "1", commit_sha).split()[1:]
        ]
        return {"sha": commit_sha, "parents": parents, "files": [{"filename": n} for n in names]}

    def dispatch_pages(self, ref: str = "main") -> None:
        self.pages_dispatches.append(ref)

    def dispatch_trusted_verifications(self, ref: str = "main", inputs: dict[str, Any] | None = None) -> None:
        self.tv_dispatches.append((ref, dict(inputs or {})))

    def dispatch_paper_gate(
        self,
        pr_number: int,
        head_sha: str,
        body_hash: str = "",
        *,
        ref: str = "main",
        approval_comment_id: int | None = None,
    ) -> None:
        self.gate_dispatches.append((pr_number, head_sha, body_hash, approval_comment_id))

    def list_issue_labels(self, pr_number: int) -> list[str]:
        return sorted(self.labels.get(pr_number, set()))

    def add_labels(self, pr_number: int, labels: list[str]) -> None:
        self.labels.setdefault(pr_number, set()).update(labels)
        if pr_number in self.prs:
            self.prs[pr_number]["labels"] = [{"name": lb} for lb in sorted(self.labels[pr_number])]

    def remove_label(self, pr_number: int, label: str) -> None:
        self.labels.get(pr_number, set()).discard(label)
        if pr_number in self.prs:
            self.prs[pr_number]["labels"] = [{"name": lb} for lb in sorted(self.labels[pr_number])]

    def list_issue_comments(self, pr_number: int, total: int | None = None) -> list[dict[str, Any]]:
        return [dict(c) for c in self.comments.get(pr_number, [])]

    def create_comment(self, pr_number: int, body: str) -> dict[str, Any]:
        cid = self.next_comment_id
        self.next_comment_id += 1
        c = {
            "id": cid,
            "user": dict(GH_ACTIONS_BOT),
            "body": body,
            "created_at": "2026-12-13T12:10:00Z",
            "updated_at": "2026-12-13T12:10:00Z",
        }
        self.comments.setdefault(pr_number, []).append(c)
        return dict(c)

    def update_comment(self, comment_id: int, body: str) -> dict[str, Any]:
        for plist in self.comments.values():
            for c in plist:
                if c["id"] == comment_id:
                    c["body"] = body
                    c["updated_at"] = "2026-12-13T12:11:00Z"
                    return dict(c)
        raise gate.GateError(f"comment {comment_id} not found")


# ---------------------------------------------------------------- 1. Per-path already_merged (all vs partial)


def test_per_path_already_merged_all_folders_closes_pr_and_ignores_concurrent_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "BATCH_MAX_PAPERS", 25)
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()

    pmcid1, pmcid2 = "PMC9100001", "PMC9100002"
    f1 = _paper_files_map(pmcid1, contributor="alice-bio", pmid="91000001", doi="10.1000/am1")
    f2 = _paper_files_map(pmcid2, contributor="alice-bio", pmid="91000002", doi="10.1000/am2")

    # PR #142 was created before PMC9100001/2 landed on main
    pr_head, pr_shas = _push_pr_branch_from_base(tmp_path, origin, base_sha, 142, {**f1, **f2})
    api_files = [{"filename": rel, "status": "added", "sha": pr_shas[rel]} for rel in sorted(pr_shas)]

    # Both papers land on main, AND Bob adds a review inside PMC9100001 concurrently!
    bob_rev = f"papers/{pmcid1[:7]}/{pmcid1}/reviews/bob-bio.yaml"
    _commit_to_main_and_origin(
        checkout,
        origin,
        {**f1, **f2, bob_rev: b'schema_version: "0.4"\nclaims: {}\n'},
        "Land both papers + bob review",
    )

    early, per_folder = gate.classify_batch_pr_files(api_files, len(api_files), checkout, max_papers=25)
    assert early is None
    assert [c.pmcid for c in per_folder] == [pmcid1, pmcid2]
    assert [c.kind for c in per_folder] == ["already_merged", "already_merged"]

    pr_obj = {
        "number": 142,
        "state": "open",
        "draft": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"sha": pr_head, "ref": "batch-142"},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": len(api_files),
        "body": f"Papers: {pmcid1}, {pmcid2}\nBlocked: none\n",
        "comments": 0,
    }
    api = _DesignBFakeAPI("Harlan144/Agents4Bio", origin, checkout, prs={142: pr_obj}, files_by_pr={142: api_files})

    chk = gate.run_check(api, checkout, 142, "pull_request_target", remote_url=str(origin), allow_local_remote=True)
    assert chk is not None
    assert chk["verdict"] == "merge"
    assert chk["pass_pmcids"] == ""
    summary = gate.decode_summary(chk["summary_b64"])
    assert summary["counts"]["already_merged"] == 2

    mrg = gate.run_merge(
        api,
        checkout,
        142,
        pr_head,
        "pull_request_target",
        remote_url=str(origin),
        allow_local_remote=True,
        verdict=chk["verdict"],
        summary_b64=chk["summary_b64"],
    )
    assert mrg["merged"] == "true"
    assert mrg["merge_status"] == gate.MERGE_STATUS_ALREADY
    assert mrg["merged_pmcids"] == ""
    assert mrg["bot_pr_number"] == ""
    assert api.closed_prs == [142]
    assert api.merged_calls == []

    gate.run_report(
        api,
        142,
        chk["verdict"],
        chk["checked_sha"],
        chk["pmcid"],
        chk["summary_b64"],
        merge_result="success",
        merge_status=mrg["merge_status"],
        pages_dispatched=mrg["pages_dispatched"],
        merged_pmcids=mrg["merged_pmcids"],
        dropped_pmcids=mrg["dropped_pmcids"],
        bot_pr_number=mrg["bot_pr_number"],
        merge_sha=mrg["merge_sha"],
    )
    assert api.labels[142] == {"checked"}
    assert "2/2 already merged" in api.comments[142][0]["body"]
    assert "status: already_merged" in api.comments[142][0]["body"]


def test_per_path_already_merged_partial_within_folder_routes_to_design_b(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "BATCH_MAX_PAPERS", 25)
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()

    pmcid = "PMC9100010"
    core = _paper_files_map(pmcid, contributor="alice-bio", pmid="91000010", doi="10.1000/part", with_data=False)
    full = _paper_files_map(pmcid, contributor="alice-bio", pmid="91000010", doi="10.1000/part", with_data=True)
    # Core 3 files landed on main, while PR #145 was branched before core landed and also adds data.yaml
    pr_head, pr_shas = _push_pr_branch_from_base(tmp_path, origin, base_sha, 145, full)
    api_files = [{"filename": rel, "status": "added", "sha": pr_shas[rel]} for rel in sorted(pr_shas)]

    _commit_to_main_and_origin(checkout, origin, core, "Land core 3 files on main")
    _commit_pulls_sha = _git(checkout, "rev-parse", "HEAD").strip()

    early, per_folder = gate.classify_batch_pr_files(api_files, len(api_files), checkout, max_papers=25)
    assert early is None
    assert len(per_folder) == 1
    cls = per_folder[0]
    assert cls.kind == "data_add"
    assert set(cls.files_by_name) == {"data.yaml"}
    assert set(cls.already_merged_by_name) == {"paper.yaml", "experiments.yaml", "claims.yaml"}

    pr_obj = {
        "number": 145,
        "state": "open",
        "draft": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"sha": pr_head, "ref": "pr-145"},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": len(api_files),
        "body": f"Paper: {pmcid}\nBlocked: none\n",
    }
    commit_pulls = {
        _commit_pulls_sha: [
            {
                "number": 99,
                "merged_at": "2026-12-13T11:00:00Z",
                "merge_commit_sha": _commit_pulls_sha,
                "user": dict(ALICE),
                "head": {"ref": "alice-core", "repo": {"full_name": "alice-bio/Agents4Bio"}},
                "base": {"ref": "main"},
            }
        ]
    }
    api = _DesignBFakeAPI(
        "Harlan144/Agents4Bio", origin, checkout, prs={145: pr_obj}, files_by_pr={145: api_files}, commit_pulls=commit_pulls
    )

    payload = {
        "schema_version": 2,
        "verdict": "merge",
        "checker_main_sha": _commit_pulls_sha,
        "body_hash": gate.compute_body_hash(pr_obj["body"]),
        "results": [{"pmcid": pmcid, "folder": cls.folder, "kind": "data_add", "verdict": "pass"}],
    }
    mrg = gate.run_merge(
        api,
        checkout,
        145,
        pr_head,
        "pull_request_target",
        remote_url=str(origin),
        allow_local_remote=True,
        refresh_main=True,
        verdict="merge",
        verdict_payload=payload,
    )
    # Partial already_merged path forces Design B bot PR (never direct PUT /pulls/145/merge)
    assert mrg["merged"] == "true"
    assert mrg["merge_status"] == gate.MERGE_STATUS_PARTIAL
    assert mrg["merged_pmcids"] == pmcid
    assert int(mrg["bot_pr_number"]) > 145
    assert api.prs[145]["state"] == "closed"
    assert 145 in api.closed_prs
    assert all(call[0] != 145 for call in api.merged_calls)


def test_spoofed_already_merged_sha_fails_closed_in_blob_verify(tmp_path: Path) -> None:
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()

    pmcid = "PMC9100020"
    f_main = _paper_files_map(pmcid, contributor="alice-bio", pmid="91000020", doi="10.1000/spoof")
    f_head = dict(f_main)
    f_head[f"papers/{pmcid[:7]}/{pmcid}/claims.yaml"] = b'schema_version: "0.4"\nclaims: [{tampered: true}]\n'

    pr_head, pr_shas = _push_pr_branch_from_base(tmp_path, origin, base_sha, 146, f_head)
    main_sha = _commit_to_main_and_origin(checkout, origin, f_main, "Main copy")
    main_claims_sha = _git(checkout, "rev-parse", f"{main_sha}:papers/{pmcid[:7]}/{pmcid}/claims.yaml").strip()

    # Spoof API SHA for claims.yaml to claim it matches main even though head_sha has tampered bytes
    spoof_files = [
        {
            "filename": rel,
            "status": "added",
            "sha": main_claims_sha if rel.endswith("claims.yaml") else pr_shas[rel],
        }
        for rel in sorted(pr_shas)
    ]
    _, per_folder = gate.classify_batch_pr_files(spoof_files, len(spoof_files), checkout, max_papers=25)
    assert per_folder[0].kind == "already_merged"

    _, per_probs, _, global_probs = gate.fetch_and_verify_batch_blobs(
        str(origin),
        146,
        pr_head,
        per_folder,
        checkout,
        allow_local_remote=True,
        all_api_paths={f["filename"] for f in spoof_files},
    )
    assert not global_probs
    assert f"papers/{pmcid[:7]}/{pmcid}" in per_probs


# ---------------------------------------------------------------- 2. Index-only commit builder & 5b trailers


def test_build_index_only_commit_isolated_index_exact_diff_and_5b_attribution(tmp_path: Path) -> None:
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    pmcid1, pmcid2 = "PMC9200001", "PMC9200002"
    pmcid_fail = "PMC9200003"
    f1 = _paper_files_map(pmcid1, contributor="alice-bio", pmid="92000001", doi="10.1000/idx1")
    f2 = _paper_files_map(pmcid2, contributor="alice-bio", pmid="92000002", doi="10.1000/idx2")
    f_bad = _paper_files_map(pmcid_fail, contributor="alice-bio", pmid="92000003", doi="10.1000/idx3")

    base_sha = _git(checkout, "rev-parse", "HEAD").strip()
    pr_head, pr_shas = _push_pr_branch_from_base(tmp_path, origin, base_sha, 150, {**f1, **f2, **f_bad})
    api_files = [{"filename": rel, "status": "added", "sha": pr_shas[rel]} for rel in sorted(pr_shas)]

    _, per_folder = gate.classify_batch_pr_files(api_files, len(api_files), checkout, max_papers=25)
    merge_subset = [c for c in per_folder if c.pmcid in (pmcid1, pmcid2)]
    raw_by_folder, _, _, _ = gate.fetch_and_verify_batch_blobs(
        str(origin), 150, pr_head, merge_subset, checkout, allow_local_remote=True, all_api_paths={f["filename"] for f in api_files}
    )

    commit_sha, commit_msg, expected_paths = gate.build_index_only_commit(
        checkout, 150, ALICE["id"], merge_subset, raw_by_folder
    )
    assert expected_paths == set(f1) | set(f2)
    assert "A4B-Source-PR: #150\n" in commit_msg
    assert f"A4B-Contributor-Id: {ALICE['id']}\n" in commit_msg

    # Verify working tree and main index were NEVER modified (zero worktree checkout!)
    assert not (checkout / "papers" / pmcid1[:7] / pmcid1).exists()
    assert not (checkout / "papers" / pmcid2[:7] / pmcid2).exists()
    assert _git(checkout, "status", "--porcelain").strip() == ""

    diff_names = set(_git(checkout, "diff-tree", "--name-only", "-r", "HEAD", commit_sha).splitlines())
    assert diff_names == expected_paths
    assert all(pmcid_fail not in p for p in diff_names)

    # Author/committer identity is APP_BOT_LOGIN
    meta = _git(checkout, "log", "-1", "--format=%an<%ae>|%cn<%ce>", commit_sha).strip()
    assert meta == f"{gate.APP_BOT_LOGIN}<{gate.APP_BOT_EMAIL}>|{gate.APP_BOT_LOGIN}<{gate.APP_BOT_EMAIL}>"

    # End-to-end Ticket 5b lookup_original_contributor_id resolves ALICE["id"] after merging commit onto main!
    _git(checkout, "checkout", "-q", "main")
    _git(checkout, "merge", "--ff-only", "-q", commit_sha)
    bot_pr = {
        "number": 151,
        "merged_at": "2026-12-13T12:00:00Z",
        "merge_commit_sha": commit_sha,
        "user": dict(APP_BOT),
        "base": {"ref": "main"},
        "head": {"ref": f"bot/batch-merge-150-{pr_head[:12]}", "repo": {"full_name": "Harlan144/Agents4Bio"}},
    }
    bot_pr_detail = {**bot_pr, "merged_by": dict(APP_BOT)}
    orig_pr = {"number": 150, "user": dict(ALICE)}

    class _AttrAPI(gate.GitHubAPI):
        def list_commit_pulls(self, sha: str) -> list[dict[str, Any]]:
            return [bot_pr] if sha == commit_sha else []

        def get_pr(self, pr_number: int) -> dict[str, Any]:
            if pr_number == 151:
                return bot_pr_detail
            if pr_number == 150:
                return orig_pr
            raise gate.GitHubHTTPError(404, "missing")

    attr_api = _AttrAPI("Harlan144/Agents4Bio", token="fake")
    assert gate.lookup_original_contributor_id(attr_api, checkout, f"papers/{pmcid1[:7]}/{pmcid1}") == ALICE["id"]
    assert gate.lookup_original_contributor_id(attr_api, checkout, f"papers/{pmcid2[:7]}/{pmcid2}") == ALICE["id"]


# ---------------------------------------------------------------- 3. kind stability & fresh-main drops


def test_kind_stability_and_fresh_main_drops_partial_and_empty_subset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "BATCH_MAX_PAPERS", 25)
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()

    pmcid1, pmcid2 = "PMC9300001", "PMC9300002"
    f1 = _paper_files_map(pmcid1, contributor="alice-bio", pmid="93000001", doi="10.1000/ks1")
    f2 = _paper_files_map(pmcid2, contributor="alice-bio", pmid="93000002", doi="10.1000/ks2")
    pr_head, pr_shas = _push_pr_branch_from_base(tmp_path, origin, base_sha, 160, {**f1, **f2})
    api_files = [{"filename": rel, "status": "added", "sha": pr_shas[rel]} for rel in sorted(pr_shas)]

    _, per_folder = gate.classify_batch_pr_files(api_files, len(api_files), checkout, max_papers=25)
    _, _, tree_ids, _ = gate.fetch_and_verify_batch_blobs(
        str(origin), 160, pr_head, per_folder, checkout, allow_local_remote=True, all_api_paths={f["filename"] for f in api_files}
    )

    # Another PR lands PMC9300001 with DIFFERENT claims.yaml on main before PR #160 merges!
    f1_different = dict(f1)
    f1_different[f"papers/{pmcid1[:7]}/{pmcid1}/claims.yaml"] = b'schema_version: "0.4"\nclaims: [{id: "c_other"}]\n'
    checker_sha = base_sha
    _commit_to_main_and_origin(checkout, origin, f1_different, "Concurrent PR landed PMC9300001")

    pr_obj = {
        "number": 160,
        "state": "open",
        "draft": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"sha": pr_head, "ref": "pr-160"},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": len(api_files),
        "body": f"Papers: {pmcid1}, {pmcid2}\nBlocked: none\n",
    }
    api = _DesignBFakeAPI("Harlan144/Agents4Bio", origin, checkout, prs={160: pr_obj}, files_by_pr={160: api_files})
    payload = {
        "schema_version": 2,
        "verdict": "merge",
        "checker_main_sha": checker_sha,
        "body_hash": gate.compute_body_hash(pr_obj["body"]),
        "results": [
            {
                "pmcid": pmcid1,
                "folder": f"papers/{pmcid1[:7]}/{pmcid1}",
                "tree_id": tree_ids[f"papers/{pmcid1[:7]}/{pmcid1}"],
                "kind": "new",
                "verdict": "pass",
            },
            {
                "pmcid": pmcid2,
                "folder": f"papers/{pmcid2[:7]}/{pmcid2}",
                "tree_id": tree_ids[f"papers/{pmcid2[:7]}/{pmcid2}"],
                "kind": "new",
                "verdict": "pass",
            },
        ],
    }

    # PMC9300001 fails fresh-main classification/kind stability -> dropped to dropped_pmcids, while PMC9300002 merges via Design B!
    mrg = gate.run_merge(
        api,
        checkout,
        160,
        pr_head,
        "pull_request_target",
        remote_url=str(origin),
        allow_local_remote=True,
        refresh_main=True,
        verdict="merge",
        verdict_payload=payload,
    )
    assert mrg["merged"] == "true"
    assert mrg["merge_status"] == gate.MERGE_STATUS_PARTIAL
    assert mrg["merged_pmcids"] == pmcid2
    assert mrg["dropped_pmcids"] == pmcid1
    assert api.prs[160]["state"] == "open"

    # Now test empty merge_subset on a fresh PR: both papers fail tree_id / kind stability -> 0 remain, NO bot PR pushed!
    pmcid3, pmcid4 = "PMC9300003", "PMC9300004"
    f3 = _paper_files_map(pmcid3, contributor="alice-bio", pmid="93000003", doi="10.1000/ks3")
    f4 = _paper_files_map(pmcid4, contributor="alice-bio", pmid="93000004", doi="10.1000/ks4")
    pr_head_e, pr_shas_e = _push_pr_branch_from_base(tmp_path, origin, checker_sha, 161, {**f3, **f4})
    api_files_e = [{"filename": rel, "status": "added", "sha": pr_shas_e[rel]} for rel in sorted(pr_shas_e)]
    pr_obj_e = {
        "number": 161,
        "state": "open",
        "draft": False,
        "base": {"ref": "main", "sha": checker_sha},
        "head": {"sha": pr_head_e, "ref": "pr-161"},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": len(api_files_e),
        "body": f"Papers: {pmcid3}, {pmcid4}\nBlocked: none\n",
    }
    bad_payload = {
        "schema_version": 2,
        "verdict": "merge",
        "checker_main_sha": checker_sha,
        "body_hash": gate.compute_body_hash(pr_obj_e["body"]),
        "results": [
            {"pmcid": pmcid3, "folder": f"papers/{pmcid3[:7]}/{pmcid3}", "tree_id": "e" * 40, "kind": "new", "verdict": "pass"},
            {"pmcid": pmcid4, "folder": f"papers/{pmcid4[:7]}/{pmcid4}", "tree_id": "f" * 40, "kind": "new", "verdict": "pass"},
        ],
    }
    api2 = _DesignBFakeAPI("Harlan144/Agents4Bio", origin, checkout, prs={161: pr_obj_e}, files_by_pr={161: api_files_e})
    mrg_empty = gate.run_merge(
        api2,
        checkout,
        161,
        pr_head_e,
        "pull_request_target",
        remote_url=str(origin),
        allow_local_remote=True,
        refresh_main=True,
        verdict="merge",
        verdict_payload=bad_payload,
    )
    assert mrg_empty["merged"] == "false"
    assert mrg_empty["merged_pmcids"] == ""
    assert mrg_empty["dropped_pmcids"] == f"{pmcid3},{pmcid4}"
    assert mrg_empty["bot_pr_number"] == ""
    assert api2.merged_calls == []
    assert len(api2.prs) == 1


# ---------------------------------------------------------------- 4. stale_checker & sweep cap (1 per main SHA)


def test_stale_checker_refusal_and_sweep_cap_per_main_sha_without_burning_max_reruns(tmp_path: Path) -> None:
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    pmcid = "PMC9400001"
    f1 = _paper_files_map(pmcid, contributor="alice-bio", pmid="94000001", doi="10.1000/stale1")
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()
    pr_head, pr_shas = _push_pr_branch_from_base(tmp_path, origin, base_sha, 170, f1)
    api_files = [{"filename": rel, "status": "added", "sha": pr_shas[rel]} for rel in sorted(pr_shas)]

    # Non-checker docs/ update does NOT trigger stale_checker
    docs_sha = _commit_to_main_and_origin(checkout, origin, {"docs/NOTE.md": b"harmless\n"}, "Docs update")
    assert gate.checker_paths_changed(checkout, base_sha, docs_sha) == []

    # Trusted checker update (scripts/_paper_gate/, src/a4b/, schema/, registry/, web/) DOES trigger stale_checker
    for trusted_path in (
        "scripts/_paper_gate/check.py",
        "src/a4b/cli.py",
        "schema/paper.schema.json",
        "registry/seed_terms.yaml",
        "web/build.py",
        "web/site_data.py",
        "web/templates/shell.html",
    ):
        next_sha = _commit_to_main_and_origin(checkout, origin, {trusted_path: b"# updated\n"}, f"Update {trusted_path}")
        changed = gate.checker_paths_changed(checkout, base_sha, next_sha)
        assert trusted_path in changed

    latest_main = _git(checkout, "rev-parse", "HEAD").strip()
    pr_obj = {
        "number": 170,
        "state": "open",
        "draft": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"sha": pr_head, "ref": "pr-170"},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": len(api_files),
        "body": f"Paper: {pmcid}\nBlocked: none\n",
    }
    api = _DesignBFakeAPI("Harlan144/Agents4Bio", origin, checkout, prs={170: pr_obj}, files_by_pr={170: api_files})
    payload = {
        "schema_version": 2,
        "verdict": "merge",
        "checker_main_sha": base_sha,
        "body_hash": gate.compute_body_hash(pr_obj["body"]),
        "results": [{"pmcid": pmcid, "folder": f"papers/{pmcid[:7]}/{pmcid}", "kind": "new", "verdict": "pass"}],
    }
    mrg_stale = gate.run_merge(
        api,
        checkout,
        170,
        pr_head,
        "pull_request_target",
        remote_url=str(origin),
        allow_local_remote=True,
        refresh_main=True,
        verdict="merge",
        verdict_payload=payload,
    )
    assert mrg_stale["merged"] == "false"
    assert mrg_stale["merge_status"] == gate.MERGE_STATUS_STALE
    assert api.merged_calls == []

    # Sweep stale_checker cap: at most 1 re-gate per new main SHA (last_stale_main_sha), without burning MAX_RERUNS_PER_KEY = 2!
    bh = gate.compute_body_hash(pr_obj["body"])
    stale_body = gate.render_sticky_comment(
        "fail", pmcid, pr_head, {"mode": "new", "stale_checker": True, "body_hash": bh, "pr_number": 170}
    )

    class _SweepStaleAPI:
        repo = "Harlan144/Agents4Bio"

        def __init__(self, main_sha: str) -> None:
            self.main_sha = main_sha
            self.dispatches: list[tuple[int, str]] = []
            self.dispatch_runs: list[dict[str, Any]] = []
            self.comments = [{"id": 1, "user": dict(GH_ACTIONS_BOT), "body": stale_body, "updated_at": "2026-12-13T11:55:00Z"}]
            self.pr = {
                "number": 170,
                "state": "open",
                "draft": False,
                "base": {"ref": "main"},
                "head": {"sha": pr_head, "ref": "pr-170", "repo": {"full_name": "alice-bio/Agents4Bio"}},
                "user": dict(ALICE),
                "body": pr_obj["body"],
                "labels": [],
            }

        def get_main_sha(self) -> str:
            return self.main_sha

        def list_open_prs(self) -> list[dict[str, Any]]:
            return [dict(self.pr)]

        def list_issue_comments(self, pr_number: int) -> list[dict[str, Any]]:
            return list(self.comments)

        def list_pr_files(self, pr_number: int) -> list[dict[str, Any]]:
            return list(api_files)

        def list_active_workflow_runs(self) -> list[dict[str, Any]]:
            return []

        def list_dispatch_workflow_runs(self, since: datetime) -> list[dict[str, Any]]:
            return list(self.dispatch_runs)

        def dispatch_paper_gate(self, pr_number: int, head_sha: str, body_hash: str = "", **_: Any) -> None:
            self.dispatches.append((pr_number, self.main_sha))
            self.dispatch_runs.append(
                {
                    "id": 900 + len(self.dispatches),
                    "event": "workflow_dispatch",
                    "status": "completed",
                    "conclusion": "failure",
                    "created_at": "2026-12-13T11:56:00Z",
                    "display_title": f"Paper gate #{pr_number} {head_sha[:12]} {body_hash} id-{ALICE['id']}",
                }
            )

    m1, m2, m3 = "1" * 40, "2" * 40, latest_main
    s_api = _SweepStaleAPI(m1)
    state: dict[str, Any] = {}

    # 1st sweep on m1 dispatches once and records last_stale_main_sha = m1
    res1 = sweep.run_sweep(s_api, now=NOW, state=state)
    assert len(res1["dispatched"]) == 1
    assert state["stale_main"]["170"]["last_stale_main_sha"] == m1

    # 2nd sweep STILL on m1 skips cleanly
    res2 = sweep.run_sweep(s_api, now=NOW, state=state)
    assert res2["dispatched"] == []
    assert any("already re-gated" in s["reason"] for s in res2["skipped"])

    # Advancing main to m2 and m3 dispatches once each (3 total dispatches > MAX_RERUNS_PER_KEY = 2!)
    s_api.main_sha = m2
    res3 = sweep.run_sweep(s_api, now=NOW, state=state)
    assert len(res3["dispatched"]) == 1
    assert state["stale_main"]["170"]["last_stale_main_sha"] == m2

    s_api.main_sha = m3
    res4 = sweep.run_sweep(s_api, now=NOW, state=state)
    assert len(res4["dispatched"]) == 1
    assert len(s_api.dispatches) == 3

    # Subsequent not_checked retries STILL get full MAX_RERUNS_PER_KEY = 2 budget (not burned by stale_checker)!
    nc_body = gate.render_sticky_comment(
        "fail", pmcid, pr_head, {"mode": "new", "not_checked": True, "body_hash": bh, "pr_number": 170}
    )
    s_api.comments = [{"id": 2, "user": dict(GH_ACTIONS_BOT), "body": nc_body, "updated_at": "2026-12-13T11:58:00Z"}]
    res5 = sweep.run_sweep(s_api, now=NOW, state=state)
    assert len(res5["dispatched"]) == 1
    res6 = sweep.run_sweep(s_api, now=NOW, state=state)
    assert len(res6["dispatched"]) == 1
    res7 = sweep.run_sweep(s_api, now=NOW, state=state)
    assert res7["dispatched"] == []
    assert any("rerun cap reached" in s["reason"] for s in res7["skipped"])


# ---------------------------------------------------------------- 5. _verify_pr_for_merge, retries, cleanup & extraheader


def test_verify_pr_for_merge_enforces_app_bot_only_and_exact_file_set(tmp_path: Path) -> None:
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    api = _DesignBFakeAPI("Harlan144/Agents4Bio", origin, checkout)
    branch = f"bot/batch-merge-200-{'a' * 12}"
    sha = "b" * 40
    expected = {"papers/PMC9500/PMC9500001/paper.yaml"}
    base_pr = {
        "number": 201,
        "base": {"ref": "main"},
        "head": {"ref": branch, "sha": sha, "repo": {"full_name": "Harlan144/Agents4Bio"}},
        "user": dict(APP_BOT),
        "changed_files": 1,
    }
    api.prs[201] = dict(base_pr)
    api.files_by_pr[201] = [{"filename": "papers/PMC9500/PMC9500001/paper.yaml", "status": "added"}]
    assert gate._verify_pr_for_merge(api, base_pr, branch, sha, expected) == 201

    # Rejects github-actions[bot], read-only app bot, type != Bot, fork head repo, mismatched file set, or rename
    for bad_user in (GH_ACTIONS_BOT, READ_APP_BOT, {**APP_BOT, "type": "User"}, {**APP_BOT, "login": "evil[bot]"}):
        with pytest.raises(gate.GateError):
            gate._verify_pr_for_merge(api, {**base_pr, "user": bad_user}, branch, sha, expected)

    with pytest.raises(gate.GateError):
        gate._verify_pr_for_merge(
            api,
            {**base_pr, "head": {**base_pr["head"], "repo": {"full_name": "evil/Agents4Bio"}}},
            branch,
            sha,
            expected,
        )

    api.files_by_pr[201] = [
        {"filename": "papers/PMC9500/PMC9500001/paper.yaml"},
        {"filename": "papers/PMC9500/PMC9500002/paper.yaml"},
    ]
    with pytest.raises(gate.GateError):
        gate._verify_pr_for_merge(api, {**base_pr, "changed_files": 2}, branch, sha, expected)

    api.files_by_pr[201] = [{"filename": "papers/PMC9500/PMC9500001/paper.yaml", "previous_filename": "old.yaml"}]
    with pytest.raises(gate.GateError):
        gate._verify_pr_for_merge(api, base_pr, branch, sha, expected)


def test_design_b_405_409_retry_sync_poll_stale_cleanup_and_extraheader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "BATCH_MAX_PAPERS", 25)
    monkeypatch.setattr(gate._merge.time, "sleep", lambda *_: None)
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()

    pmcid1, pmcid2 = "PMC9500010", "PMC9500011"
    f1 = _paper_files_map(pmcid1, contributor="alice-bio", pmid="95000010", doi="10.1000/r10")
    f2 = _paper_files_map(pmcid2, contributor="alice-bio", pmid="95000011", doi="10.1000/r11")
    pr_head, pr_shas = _push_pr_branch_from_base(tmp_path, origin, base_sha, 210, {**f1, **f2})
    api_files = [{"filename": rel, "status": "added", "sha": pr_shas[rel]} for rel in sorted(pr_shas)]

    pr_obj = {
        "number": 210,
        "state": "open",
        "draft": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"sha": pr_head, "ref": "pr-210"},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": len(api_files),
        "body": f"Papers: {pmcid1}, {pmcid2}\nBlocked: none\n",
    }
    api = _DesignBFakeAPI("Harlan144/Agents4Bio", origin, checkout, prs={210: pr_obj}, files_by_pr={210: api_files})
    # Next created bot PR (#211) hits 1 changed_files lag poll, then 405, then 409, then succeeds on 3rd attempt!
    api.get_pr_lag_polls[211] = 1
    api.merge_failures_by_pr[211] = [
        gate.GitHubHTTPError(405, "Base branch was modified"),
        gate.GitHubHTTPError(409, "Head branch conflict"),
    ]

    seen_push_envs: list[dict[str, str]] = []
    real_subproc_run = subprocess.run

    def spy_run(cmd: Any, *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if isinstance(cmd, list) and "push" in cmd and any("refs/heads/bot/batch-merge-" in str(x) for x in cmd):
            seen_push_envs.append(dict(kwargs.get("env") or {}))
        return real_subproc_run(cmd, *args, **kwargs)

    monkeypatch.setattr(gate._merge.subprocess, "run", spy_run)

    payload = {
        "schema_version": 2,
        "verdict": "partial_merge",
        "checker_main_sha": base_sha,
        "body_hash": gate.compute_body_hash(pr_obj["body"]),
        "results": [
            {"pmcid": pmcid1, "folder": f"papers/{pmcid1[:7]}/{pmcid1}", "kind": "new", "verdict": "pass"},
            {"pmcid": pmcid2, "folder": f"papers/{pmcid2[:7]}/{pmcid2}", "kind": "new", "verdict": "fail", "reasons": ["bad"]},
        ],
    }
    mrg = gate.run_merge(
        api,
        checkout,
        210,
        pr_head,
        "pull_request_target",
        remote_url=str(origin),
        allow_local_remote=True,
        refresh_main=True,
        verdict="partial_merge",
        verdict_payload=payload,
    )
    assert mrg["merged"] == "true"
    assert mrg["bot_pr_number"] == "211"
    assert len(api.merged_calls) == 3
    bot_branch = f"bot/batch-merge-210-{pr_head[:12]}"
    assert bot_branch in api.deleted_branches

    # Process-scoped GIT_CONFIG_* extraheader was passed on push (and not saved in .git/config)
    expected_auth = base64.b64encode(b"x-access-token:ghs_test_secret_token").decode("ascii")
    assert seen_push_envs and all(
        env.get("GIT_CONFIG_COUNT") == "1"
        and env.get("GIT_CONFIG_KEY_0") == "http.https://github.com/.extraheader"
        and env.get("GIT_CONFIG_VALUE_0") == f"AUTHORIZATION: basic {expected_auth}"
        for env in seen_push_envs
    )
    assert "ghs_test_secret_token" not in (checkout / ".git" / "config").read_text(encoding="utf-8")

    # Exhausting MERGE_ATTEMPTS = 3 closes stale bot PR and deletes bot_branch cleanly
    pmcid3 = "PMC9500012"
    f3 = _paper_files_map(pmcid3, contributor="alice-bio", pmid="95000012", doi="10.1000/r12")
    pr_head2, pr_shas2 = _push_pr_branch_from_base(tmp_path, origin, base_sha, 220, f3)
    api_files2 = [{"filename": rel, "status": "added", "sha": pr_shas2[rel]} for rel in sorted(pr_shas2)]
    pr_obj2 = dict(
        pr_obj,
        number=220,
        head={"sha": pr_head2, "ref": "pr-220"},
        changed_files=len(api_files2),
        body=f"Papers: {pmcid3}\nBlocked: none\n",
    )
    api2 = _DesignBFakeAPI("Harlan144/Agents4Bio", origin, checkout, prs={220: pr_obj2}, files_by_pr={220: api_files2})
    api2.merge_failures_by_pr[221] = [
        gate.GitHubHTTPError(405, "Base branch was modified"),
        gate.GitHubHTTPError(405, "Base branch was modified"),
        gate.GitHubHTTPError(409, "conflict"),
    ]
    payload2 = {
        "schema_version": 2,
        "verdict": "partial_merge",
        "checker_main_sha": base_sha,
        "body_hash": gate.compute_body_hash(pr_obj2["body"]),
        "results": [{"pmcid": pmcid3, "folder": f"papers/{pmcid3[:7]}/{pmcid3}", "kind": "new", "verdict": "pass"}],
    }
    with pytest.raises(gate.GitHubHTTPError):
        gate.run_merge(
            api2,
            checkout,
            220,
            pr_head2,
            "pull_request_target",
            remote_url=str(origin),
            allow_local_remote=True,
            refresh_main=True,
            verdict="partial_merge",
            verdict_payload=payload2,
        )
    assert 221 in api2.closed_prs
    assert f"bot/batch-merge-220-{pr_head2[:12]}" in api2.deleted_branches


# ---------------------------------------------------------------- 6. Union post-merge duplicate scan with exclude_folders


def test_union_post_merge_duplicate_scan_excludes_merged_siblings_and_catches_external_dup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "BATCH_MAX_PAPERS", 25)
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()

    pmcid1, pmcid2 = "PMC9600001", "PMC9600002"
    pmcid_fail = "PMC9600003"
    f1 = _paper_files_map(pmcid1, contributor="alice-bio", pmid="96000001", doi="10.1000/u1")
    f2 = _paper_files_map(pmcid2, contributor="alice-bio", pmid="96000002", doi="10.1000/u2")
    f3 = _paper_files_map(pmcid_fail, contributor="alice-bio", pmid="96000003", doi="10.1000/u3")
    pr_head, pr_shas = _push_pr_branch_from_base(tmp_path, origin, base_sha, 230, {**f1, **f2, **f3})
    api_files = [{"filename": rel, "status": "added", "sha": pr_shas[rel]} for rel in sorted(pr_shas)]

    pr_obj = {
        "number": 230,
        "state": "open",
        "draft": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"sha": pr_head, "ref": "pr-230"},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": len(api_files),
        "body": f"Papers: {pmcid1}, {pmcid2}, {pmcid_fail}\nBlocked: none\n",
    }
    api = _DesignBFakeAPI("Harlan144/Agents4Bio", origin, checkout, prs={230: pr_obj}, files_by_pr={230: api_files})
    payload = {
        "schema_version": 2,
        "verdict": "partial_merge",
        "checker_main_sha": base_sha,
        "body_hash": gate.compute_body_hash(pr_obj["body"]),
        "results": [
            {"pmcid": pmcid1, "folder": f"papers/{pmcid1[:7]}/{pmcid1}", "kind": "new", "verdict": "pass"},
            {"pmcid": pmcid2, "folder": f"papers/{pmcid2[:7]}/{pmcid2}", "kind": "new", "verdict": "pass"},
            {"pmcid": pmcid_fail, "folder": f"papers/{pmcid_fail[:7]}/{pmcid_fail}", "kind": "new", "verdict": "fail"},
        ],
    }

    # Sibling PMC9600001 + PMC9600002 land together cleanly via exclude_folders
    mrg = gate.run_merge(
        api,
        checkout,
        230,
        pr_head,
        "pull_request_target",
        remote_url=str(origin),
        allow_local_remote=True,
        refresh_main=True,
        verdict="partial_merge",
        verdict_payload=payload,
    )
    assert mrg["merged_pmcids"] == f"{pmcid1},{pmcid2}"

    # Direct test of find_duplicate_ids_on_main(..., exclude_folders=...) catching external dup
    ext_pmcid = "PMC9600099"
    _commit_to_main_and_origin(
        checkout,
        origin,
        _paper_files_map(ext_pmcid, contributor="bob-bio", pmid="96000002", doi="10.1000/ext"),
        "External duplicate PMID",
    )
    excl = {f"papers/{pmcid1[:7]}/{pmcid1}", f"papers/{pmcid2[:7]}/{pmcid2}"}
    assert gate.find_duplicate_ids_on_main(checkout, pmcid1, "96000001", "10.1000/u1", exclude_folders=excl) == []
    dups = gate.find_duplicate_ids_on_main(checkout, pmcid2, "96000002", "10.1000/u2", exclude_folders=excl)
    assert any("96000002" in d and ext_pmcid in d for d in dups)


# ---------------------------------------------------------------- 7. bot/batch-merge-* exclusions across gate, sweep, workflow


def test_bot_batch_merge_pr_exclusions_in_sweep_gate_preflight_and_workflow(tmp_path: Path) -> None:
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    bot_pr = {
        "number": 301,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {
            "ref": "bot/batch-merge-142-abcdef012345",
            "sha": "a" * 40,
            "repo": {"full_name": "Harlan144/Agents4Bio"},
        },
        "user": dict(APP_BOT),
        "body": "Automated partial merge",
        "labels": [],
    }
    fork_spoof_pr = {
        **bot_pr,
        "number": 302,
        "head": {
            "ref": "bot/batch-merge-142-abcdef012345",
            "sha": "b" * 40,
            "repo": {"full_name": "attacker/Agents4Bio"},
        },
        "user": dict(ALICE),
        "body": "Paper: PMC1234567\n",
    }

    class _SweepExclAPI:
        repo = "Harlan144/Agents4Bio"

        def __init__(self) -> None:
            self.comment_calls: list[int] = []
            self.file_calls: list[int] = []

        def list_open_prs(self) -> list[dict[str, Any]]:
            return [bot_pr, fork_spoof_pr]

        def list_issue_comments(self, pr_number: int) -> list[dict[str, Any]]:
            self.comment_calls.append(pr_number)
            return []

        def list_pr_files(self, pr_number: int) -> list[dict[str, Any]]:
            self.file_calls.append(pr_number)
            return [{"filename": "papers/PMC1234/PMC1234567/paper.yaml", "status": "added"}]

        def list_active_workflow_runs(self) -> list[dict[str, Any]]:
            return []

        def list_dispatch_workflow_runs(self, since: datetime) -> list[dict[str, Any]]:
            return []

        def dispatch_paper_gate(self, *a: Any, **kw: Any) -> None:
            pass

    s_api = _SweepExclAPI()
    res = sweep.run_sweep(s_api, now=NOW)
    # Same-repo APP_BOT bot/batch-merge-* PR #301 consumes ZERO comment/file calls and is skipped
    assert 301 not in s_api.comment_calls
    assert 301 not in s_api.file_calls
    assert any(s["pr_number"] == 301 and s["reason"] == "bot batch merge PR" for s in res["skipped"])
    # Fork spoof PR #302 is NOT treated as our trusted bot PR
    assert 302 in s_api.comment_calls
    assert [d["pr_number"] for d in res["dispatched"]] == [302]

    # Gate & preflight ignore bot PR #301 even on workflow_dispatch / issue_comment
    g_api = _DesignBFakeAPI("Harlan144/Agents4Bio", origin, checkout, prs={301: bot_pr})
    assert gate.run_check(g_api, checkout, 301, "workflow_dispatch") is None
    assert gate.run_preflight(g_api, 301, 1) is False

    # paper_gate.yml pushbound & gate exclude same-repo APP_BOT bot/batch-merge-* PRs and preserve dual-app boundaries
    wf_text = (REPO_ROOT / ".github" / "workflows" / "paper_gate.yml").read_text(encoding="utf-8")
    wf = yaml.safe_load(wf_text)
    for job_name in ("pushbound", "gate"):
        cond = wf["jobs"][job_name]["if"]
        assert "bot/batch-merge-" in cond
        assert str(gate.APP_BOT_ID) in cond
        assert "head.repo.full_name == github.repository" in cond
    assert any("A4B_READ_APP_ID" in str(s.get("if") or "") for s in wf["jobs"]["gate"]["steps"])
    assert "A4B_APP_PRIVATE_KEY" not in wf_text


# ---------------------------------------------------------------- 8. merge_worker partial_merge end-to-end drain


def test_merge_worker_drains_partial_merge_via_design_b_and_closes_followup_all_merged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "BATCH_MAX_PAPERS", 25)
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()

    pmcid1, pmcid2, pmcid3 = "PMC9700001", "PMC9700002", "PMC9700003"
    f1 = _paper_files_map(pmcid1, contributor="alice-bio", pmid="97000001", doi="10.1000/mw1")
    f2 = _paper_files_map(pmcid2, contributor="alice-bio", pmid="97000002", doi="10.1000/mw2")
    f3 = _paper_files_map(pmcid3, contributor="alice-bio", pmid="97000003", doi="10.1000/mw3")
    pr_head1, pr_shas1 = _push_pr_branch_from_base(tmp_path, origin, base_sha, 400, {**f1, **f2, **f3})
    api_files1 = [{"filename": rel, "status": "added", "sha": pr_shas1[rel]} for rel in sorted(pr_shas1)]

    _, per_folder = gate.classify_batch_pr_files(api_files1, len(api_files1), checkout, max_papers=25)
    _, _, tree_ids1, _ = gate.fetch_and_verify_batch_blobs(
        str(origin), 400, pr_head1, per_folder, checkout, allow_local_remote=True, all_api_paths={f["filename"] for f in api_files1}
    )

    pr_body = f"Papers: {pmcid1}, {pmcid2}, {pmcid3}\nBlocked: none\n"
    bh = gate.compute_body_hash(pr_body)
    pr_obj = {
        "number": 400,
        "state": "open",
        "draft": False,
        "merged": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"sha": pr_head1, "ref": "alice-batch"},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": len(api_files1),
        "body": pr_body,
        "labels": [{"name": "partial-merge"}, {"name": "needs-owner"}],
        "mergeable": False,
        "mergeable_state": "dirty",
        "comments": 1,
    }
    results1 = [
        {"pmcid": pmcid1, "folder": f"papers/{pmcid1[:7]}/{pmcid1}", "tree_id": tree_ids1[f"papers/{pmcid1[:7]}/{pmcid1}"], "kind": "new", "verdict": "pass"},
        {"pmcid": pmcid2, "folder": f"papers/{pmcid2[:7]}/{pmcid2}", "kind": "new", "verdict": "fail", "reasons": ["QUOTE: bad quote"]},
        {"pmcid": pmcid3, "folder": f"papers/{pmcid3[:7]}/{pmcid3}", "kind": "new", "verdict": "need_owner", "subtype": "soft_limit", "reasons": [">400 claims"]},
    ]
    sticky1 = {
        "id": 10,
        "user": dict(GH_ACTIONS_BOT),
        "body": gate.render_sticky_comment("partial_merge", "", pr_head1, {"mode": "batch", "body_hash": bh, "pr_number": 400, "results": results1}),
        "created_at": "2026-12-13T11:50:00Z",
        "updated_at": "2026-12-13T11:50:00Z",
    }

    class _WorkerFullAPI(_DesignBFakeAPI):
        def list_open_prs(self, *, base: str = "main", max_pages: int = 10) -> list[dict[str, Any]]:
            return [dict(p) for p in self.prs.values() if p.get("state") == "open"]

        def list_workflow_runs_query(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
            return list(self.workflow_runs)

        def list_run_artifacts(self, run_id: int) -> list[dict[str, Any]]:
            return list(self.artifacts_by_run.get(run_id, []))

        def download_artifact_zip(self, artifact_id: int) -> bytes:
            return self.artifact_zips[artifact_id]

        def list_pr_reviews(self, pr_number: int, max_pages: int = 10) -> list[dict[str, Any]]:
            return []

        def get_ref(self, ref: str = "heads/main") -> dict[str, Any]:
            return {"object": {"sha": _git(self.origin, "rev-parse", f"refs/{ref}").strip()}}

    import io
    import zipfile

    def _zip_verdict(payload: dict[str, Any]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("verdict.json", json.dumps(payload))
        return buf.getvalue()

    w_api = _WorkerFullAPI("Harlan144/Agents4Bio", origin, checkout, prs={400: pr_obj}, files_by_pr={400: api_files1})
    w_api.comments[400] = [sticky1]
    w_api.workflow_runs = [
        {
            "id": 7001,
            "path": ".github/workflows/paper_gate.yml",
            "event": "pull_request_target",
            "head_sha": pr_head1,
            "status": "completed",
            "conclusion": "success",
            "updated_at": "2026-12-13T11:51:00Z",
            "display_title": f"Paper gate #400 {pr_head1}",
        }
    ]
    w_api.artifacts_by_run[7001] = [{"id": 8001, "name": "paper-gate-verdict", "expired": False}]
    w_api.artifact_zips[8001] = _zip_verdict(
        {
            "schema_version": 2,
            "pr_number": 400,
            "checked_sha": pr_head1,
            "checker_main_sha": base_sha,
            "event": "pull_request_target",
            "verdict": "partial_merge",
            "mode": "batch",
            "body_hash": bh,
            "results": results1,
        }
    )

    summary1 = mw.run_merge_worker(
        w_api,
        repo_root=checkout,
        require_checked_label=True,
        refresh_main=True,
        remote_url=str(origin),
        allow_local_remote=True,
    )
    assert summary1["status"] == "ok"
    assert summary1["merged_count"] == 1
    assert summary1["merged"][0]["merged_pmcids"] == [pmcid1]
    assert summary1["merged"][0]["merge_status"] == gate.MERGE_STATUS_PARTIAL
    assert w_api.prs[400]["state"] == "open"
    assert w_api.labels[400] == {"partial-merge", "needs-owner"}
    assert "status: partial_merged" in w_api.comments[400][0]["body"]
    assert f"merged (PR #{summary1['merged'][0]['bot_pr_number']}" in w_api.comments[400][0]["body"]
    assert summary1["pages_dispatched"] is True
    assert w_api.pages_dispatches == ["main"]
    assert w_api.tv_dispatches == [("main", {"paper_ids": pmcid1, "reconcile": "true"})]

    # Second cron tick on the same head_sha skips without re-running Design B!
    summary2 = mw.run_merge_worker(
        w_api,
        repo_root=checkout,
        require_checked_label=True,
        refresh_main=True,
        remote_url=str(origin),
        allow_local_remote=True,
    )
    assert summary2["merged_count"] == 0
    assert summary2["skipped"][0]["reason"] == "already_reported_outcome"

    # Follow-up push fixes PMC9700002 and PMC9700003 without pulling main (so PMC9700001 is already_merged)
    f2_v2 = _paper_files_map(pmcid2, contributor="alice-bio", pmid="97000002", doi="10.1000/mw2-v2")
    f3_v2 = _paper_files_map(pmcid3, contributor="alice-bio", pmid="97000003", doi="10.1000/mw3-v2")
    pr_head2, pr_shas2 = _push_pr_branch_from_base(tmp_path, origin, base_sha, 400, {**f1, **f2_v2, **f3_v2}, branch_name="work_pr_400")
    api_files2 = [{"filename": rel, "status": "added", "sha": pr_shas2[rel]} for rel in sorted(pr_shas2)]
    w_api.files_by_pr[400] = api_files2
    w_api.prs[400]["head"]["sha"] = pr_head2
    w_api.prs[400]["changed_files"] = len(api_files2)

    cur_main = _git(origin, "rev-parse", "refs/heads/main").strip()
    _git(checkout, "fetch", "-q", str(origin), "refs/heads/main")
    _git(checkout, "checkout", "--detach", "-q", "FETCH_HEAD")
    _, per_folder2 = gate.classify_batch_pr_files(api_files2, len(api_files2), checkout, max_papers=25)
    assert [c.kind for c in per_folder2] == ["already_merged", "new", "new"]
    _, _, tree_ids2, _ = gate.fetch_and_verify_batch_blobs(
        str(origin), 400, pr_head2, per_folder2, checkout, allow_local_remote=True, all_api_paths={f["filename"] for f in api_files2}
    )
    results2 = [
        {"pmcid": pmcid1, "folder": f"papers/{pmcid1[:7]}/{pmcid1}", "kind": "already_merged", "verdict": "already_merged"},
        {"pmcid": pmcid2, "folder": f"papers/{pmcid2[:7]}/{pmcid2}", "tree_id": tree_ids2[f"papers/{pmcid2[:7]}/{pmcid2}"], "kind": "new", "verdict": "pass"},
        {"pmcid": pmcid3, "folder": f"papers/{pmcid3[:7]}/{pmcid3}", "tree_id": tree_ids2[f"papers/{pmcid3[:7]}/{pmcid3}"], "kind": "new", "verdict": "pass"},
    ]
    w_api.workflow_runs.insert(
        0,
        {
            "id": 7002,
            "path": ".github/workflows/paper_gate.yml",
            "event": "pull_request_target",
            "head_sha": pr_head2,
            "status": "completed",
            "conclusion": "success",
            "updated_at": "2026-12-13T12:15:00Z",
            "display_title": f"Paper gate #400 {pr_head2}",
        },
    )
    w_api.artifacts_by_run[7002] = [{"id": 8002, "name": "paper-gate-verdict", "expired": False}]
    w_api.artifact_zips[8002] = _zip_verdict(
        {
            "schema_version": 2,
            "pr_number": 400,
            "checked_sha": pr_head2,
            "checker_main_sha": cur_main,
            "event": "pull_request_target",
            "verdict": "partial_merge",
            "mode": "batch",
            "body_hash": bh,
            "results": results2,
        }
    )

    summary3 = mw.run_merge_worker(
        w_api,
        repo_root=checkout,
        require_checked_label=True,
        refresh_main=True,
        remote_url=str(origin),
        allow_local_remote=True,
    )
    assert summary3["status"] == "ok"
    assert summary3["merged_count"] == 1
    assert summary3["merged"][0]["merged_pmcids"] == [pmcid2, pmcid3]
    assert w_api.labels[400] == {"checked"}
    assert w_api.prs[400]["state"] == "closed"
    assert 400 in w_api.closed_prs


def test_reproduction_add_cap_drop_at_merge_time_uses_design_b(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "BATCH_MAX_PAPERS", 25)
    origin, checkout = _setup_origin_and_checkout(tmp_path)

    # Seed 7 papers owned by ALICE (with data.yaml) on main: 4 will get prior BOB reproductions, 3 are targets.
    seed_files: dict[str, bytes] = {}
    for idx in range(1, 8):
        pm = f"PMC980000{idx}"
        seed_files.update(
            _paper_files_map(
                pm,
                contributor="alice-bio",
                pmid=f"9800000{idx}",
                doi=f"10.1000/cap{idx}",
                with_data=True,
                author_id=ALICE["id"],
            )
        )
    checker_main_sha = _commit_to_main_and_origin(checkout, origin, seed_files, "Seed papers with data")

    def _repro_bytes(pm: str) -> bytes:
        return (
            'schema_version: "0.4"\n'
            f'paper_id: "{pm}"\n'
            "provenance:\n"
            '  contributor: "bob-bio"\n'
            f"  contributor_id: {BOB['id']}\n"
            '  agent: "test-agent"\n'
            '  model: "test-model"\n'
        ).encode("utf-8")

    # BOB submits batch PR for PMC9800001, PMC9800002, PMC9800003 when main has 0 BOB reproductions.
    pr_blobs = {
        f"papers/PMC9800/PMC980000{i}/reproductions/bob-bio.yaml": _repro_bytes(f"PMC980000{i}")
        for i in (1, 2, 3)
    }
    pr_head, pr_shas = _push_pr_branch_from_base(tmp_path, origin, checker_main_sha, 410, pr_blobs)
    api_files = [{"filename": rel, "status": "added", "sha": pr_shas[rel]} for rel in sorted(pr_shas)]

    _, per_folder = gate.classify_batch_pr_files(api_files, len(api_files), checkout, max_papers=25)
    assert [c.kind for c in per_folder] == ["reproduction_add", "reproduction_add", "reproduction_add"]
    _, _, tree_ids, _ = gate.fetch_and_verify_batch_blobs(
        str(origin),
        410,
        pr_head,
        per_folder,
        checkout,
        allow_local_remote=True,
        all_api_paths={f["filename"] for f in api_files},
    )

    # Before merge runs, 4 other BOB reproductions land on main (total cap = 5 per 24h).
    prior_repros = {
        f"papers/PMC9800/PMC980000{i}/reproductions/bob-bio.yaml": _repro_bytes(f"PMC980000{i}")
        for i in (4, 5, 6, 7)
    }
    _commit_to_main_and_origin(checkout, origin, prior_repros, "Land 4 prior reproductions on main")

    pr_body = "Papers: PMC9800001, PMC9800002, PMC9800003\nBlocked: none\n"
    pr_obj = {
        "number": 410,
        "state": "open",
        "draft": False,
        "merged": False,
        "base": {"ref": "main", "sha": checker_main_sha},
        "head": {"sha": pr_head, "ref": "bob-repros"},
        "user": dict(BOB),
        "commits": 1,
        "changed_files": len(api_files),
        "body": pr_body,
    }
    verdict_payload = {
        "schema_version": 2,
        "pr_number": 410,
        "checked_sha": pr_head,
        "checker_main_sha": checker_main_sha,
        "event": "pull_request_target",
        "verdict": "merge",
        "mode": "batch",
        "body_hash": gate.compute_body_hash(pr_body),
        "results": [
            {
                "pmcid": f"PMC980000{i}",
                "folder": f"papers/PMC9800/PMC980000{i}",
                "tree_id": tree_ids[f"papers/PMC9800/PMC980000{i}"],
                "kind": "reproduction_add",
                "verdict": "pass",
            }
            for i in (1, 2, 3)
        ],
    }

    api = _DesignBFakeAPI("Harlan144/Agents4Bio", origin, checkout, prs={410: pr_obj}, files_by_pr={410: api_files})
    out, verif = gate.execute_verified_batch_merge(
        api,
        checkout,
        410,
        pr_head,
        "pull_request_target",
        verdict_payload,
        remote_url=str(origin),
        allow_local_remote=True,
        refresh_main=True,
    )
    assert out["merge_status"] == gate.MERGE_STATUS_PARTIAL
    assert out["merged_pmcids"] == "PMC9800001"
    assert verif.dropped_pmcids == ["PMC9800002", "PMC9800003"]
    assert verif.dropped_reasons["PMC9800002"]
    assert verif.dropped_reasons["PMC9800003"]
    assert api.prs[410]["state"] == "open"
    assert api.prs[410]["merged"] is False
    # Verify PMC9800001 landed on main and PMC9800002/PMC9800003 did not.
    main_files = set(_git(origin, "ls-tree", "-r", "--name-only", "refs/heads/main").splitlines())
    assert "papers/PMC9800/PMC9800001/reproductions/bob-bio.yaml" in main_files
    assert "papers/PMC9800/PMC9800002/reproductions/bob-bio.yaml" not in main_files
    assert "papers/PMC9800/PMC9800003/reproductions/bob-bio.yaml" not in main_files


def _build_race_worker_api(
    tmp_path: Path,
    origin: Path,
    checkout: Path,
    pr_obj: dict[str, Any],
    api_files: list[dict[str, Any]],
    verdict_payload: dict[str, Any],
    move_files: dict[str, bytes],
) -> _DesignBFakeAPI:
    """Create a fake API that commits `move_files` to origin/main and raises 405 on the first merge_pr."""
    import io
    import zipfile

    class _RaceAPI(_DesignBFakeAPI):
        def __init__(self, *a: Any, **kw: Any) -> None:
            super().__init__(*a, **kw)
            self.injected_move = False

        def list_open_prs(self, *, base: str = "main", max_pages: int = 10) -> list[dict[str, Any]]:
            return [dict(p) for p in self.prs.values() if p.get("state") == "open"]

        def list_workflow_runs_query(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
            return list(self.workflow_runs)

        def list_run_artifacts(self, run_id: int) -> list[dict[str, Any]]:
            return list(self.artifacts_by_run.get(run_id, []))

        def download_artifact_zip(self, artifact_id: int) -> bytes:
            return self.artifact_zips[artifact_id]

        def list_pr_reviews(self, pr_number: int, max_pages: int = 10) -> list[dict[str, Any]]:
            return []

        def get_ref(self, ref: str = "heads/main") -> dict[str, Any]:
            return {"object": {"sha": _git(self.origin, "rev-parse", f"refs/{ref}").strip()}}

        def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
            if not self.injected_move:
                self.injected_move = True
                ext = tmp_path / "ext_pusher"
                subprocess.run(["git", "clone", "-q", str(self.origin), str(ext)], check=True)
                _git(ext, "config", "user.name", "Maintainer")
                _git(ext, "config", "user.email", "maintainer@users.noreply.github.com")
                for rel, raw in sorted(move_files.items()):
                    dest = ext / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(raw)
                _git(ext, "add", *sorted(move_files))
                _git(ext, "commit", "-q", "-m", "Concurrent update on main")
                _git(ext, "push", "-q", str(self.origin), "HEAD:refs/heads/main")
                raise gate.GitHubHTTPError(405, gate.MERGE_BASE_MODIFIED_TEXT)
            return super().merge_pr(pr_number, sha, title, message)

    api = _RaceAPI(
        "Harlan144/Agents4Bio",
        origin,
        checkout,
        prs={pr_obj["number"]: pr_obj},
        files_by_pr={pr_obj["number"]: api_files},
    )
    head_sha = pr_obj["head"]["sha"]
    api.workflow_runs = [
        {
            "id": 9101,
            "path": ".github/workflows/paper_gate.yml",
            "event": "pull_request_target",
            "head_sha": head_sha,
            "status": "completed",
            "conclusion": "success",
            "updated_at": "2026-12-13T11:51:00Z",
            "display_title": f"Paper gate #{pr_obj['number']} {head_sha}",
        }
    ]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("verdict.json", json.dumps(verdict_payload))
    api.artifacts_by_run[9101] = [{"id": 9201, "name": "paper-gate-verdict", "expired": False}]
    api.artifact_zips[9201] = buf.getvalue()
    return api


def test_merge_worker_concurrent_main_move_405_refreshes_and_detects_stale_checker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate._merge, "BATCH_MAX_PAPERS", 25)
    monkeypatch.setattr(gate._merge.time, "sleep", lambda *_: None)
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()

    pm1, pm2 = "PMC9930001", "PMC9930002"
    f1 = _paper_files_map(pm1, contributor="alice-bio", pmid="99300001", doi="10.1000/race1a")
    f2 = _paper_files_map(pm2, contributor="alice-bio", pmid="99300002", doi="10.1000/race1b")
    pr_head, pr_shas = _push_pr_branch_from_base(tmp_path, origin, base_sha, 520, {**f1, **f2})
    api_files = [{"filename": rel, "status": "added", "sha": pr_shas[rel]} for rel in sorted(pr_shas)]

    _, per_folder = gate.classify_batch_pr_files(api_files, len(api_files), checkout, max_papers=25)
    _, _, tree_ids, _ = gate.fetch_and_verify_batch_blobs(
        str(origin), 520, pr_head, per_folder, checkout, allow_local_remote=True, all_api_paths={f["filename"] for f in api_files}
    )

    pr_body = f"Papers: {pm1}, {pm2}\nBlocked: none\n"
    bh = gate.compute_body_hash(pr_body)
    pr_obj = {
        "number": 520,
        "state": "open",
        "draft": False,
        "merged": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"sha": pr_head, "ref": "pr-520"},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": len(api_files),
        "body": pr_body,
        "labels": [{"name": "checked"}],
        "comments": 0,
    }
    verdict_payload = {
        "schema_version": 2,
        "pr_number": 520,
        "checked_sha": pr_head,
        "checker_main_sha": base_sha,
        "event": "pull_request_target",
        "verdict": "partial_merge",
        "mode": "batch",
        "body_hash": bh,
        "results": [
            {"pmcid": pm1, "folder": f"papers/{pm1[:7]}/{pm1}", "tree_id": tree_ids[f"papers/{pm1[:7]}/{pm1}"], "kind": "new", "verdict": "pass"},
            {"pmcid": pm2, "folder": f"papers/{pm2[:7]}/{pm2}", "kind": "new", "verdict": "fail", "reasons": ["bad"]},
        ],
    }

    api = _build_race_worker_api(
        tmp_path,
        origin,
        checkout,
        pr_obj,
        api_files,
        verdict_payload,
        {"scripts/_paper_gate/check.py": b"# updated checker\n"},
    )
    summary = mw.run_merge_worker(
        api,
        repo_root=checkout,
        require_checked_label=True,
        refresh_main=True,
        remote_url=str(origin),
        allow_local_remote=True,
    )
    assert api.injected_move is True
    assert summary["merged_count"] == 0
    assert summary["skipped_count"] == 1
    assert summary["skipped"][0]["reason"] == gate.MERGE_STATUS_STALE
    assert api.gate_dispatches == [(520, pr_head, bh, None)]
    main_files = set(_git(origin, "ls-tree", "-r", "--name-only", "refs/heads/main").splitlines())
    assert f"papers/{pm1[:7]}/{pm1}/paper.yaml" not in main_files


def test_merge_worker_concurrent_main_move_405_rebuilds_bot_pr_on_non_checker_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate._merge, "BATCH_MAX_PAPERS", 25)
    monkeypatch.setattr(gate._merge.time, "sleep", lambda *_: None)
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()

    pm1, pm2 = "PMC9930003", "PMC9930004"
    f1 = _paper_files_map(pm1, contributor="alice-bio", pmid="99300003", doi="10.1000/race2a")
    f2 = _paper_files_map(pm2, contributor="alice-bio", pmid="99300004", doi="10.1000/race2b")
    pr_head, pr_shas = _push_pr_branch_from_base(tmp_path, origin, base_sha, 521, {**f1, **f2})
    api_files = [{"filename": rel, "status": "added", "sha": pr_shas[rel]} for rel in sorted(pr_shas)]

    _, per_folder = gate.classify_batch_pr_files(api_files, len(api_files), checkout, max_papers=25)
    _, _, tree_ids, _ = gate.fetch_and_verify_batch_blobs(
        str(origin), 521, pr_head, per_folder, checkout, allow_local_remote=True, all_api_paths={f["filename"] for f in api_files}
    )

    pr_body = f"Papers: {pm1}, {pm2}\nBlocked: none\n"
    bh = gate.compute_body_hash(pr_body)
    pr_obj = {
        "number": 521,
        "state": "open",
        "draft": False,
        "merged": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"sha": pr_head, "ref": "pr-521"},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": len(api_files),
        "body": pr_body,
        "labels": [{"name": "checked"}],
        "comments": 0,
    }
    verdict_payload = {
        "schema_version": 2,
        "pr_number": 521,
        "checked_sha": pr_head,
        "checker_main_sha": base_sha,
        "event": "pull_request_target",
        "verdict": "partial_merge",
        "mode": "batch",
        "body_hash": bh,
        "results": [
            {"pmcid": pm1, "folder": f"papers/{pm1[:7]}/{pm1}", "tree_id": tree_ids[f"papers/{pm1[:7]}/{pm1}"], "kind": "new", "verdict": "pass"},
            {"pmcid": pm2, "folder": f"papers/{pm2[:7]}/{pm2}", "kind": "new", "verdict": "fail", "reasons": ["bad"]},
        ],
    }

    unrelated_blobs = _paper_files_map("PMC9930099", contributor="bob-bio", pmid="99300099", doi="10.1000/unrel")
    api = _build_race_worker_api(tmp_path, origin, checkout, pr_obj, api_files, verdict_payload, unrelated_blobs)
    summary = mw.run_merge_worker(
        api,
        repo_root=checkout,
        require_checked_label=True,
        refresh_main=True,
        remote_url=str(origin),
        allow_local_remote=True,
    )
    assert api.injected_move is True
    assert summary["merged_count"] == 1
    assert summary["merged"][0]["merged_pmcids"] == [pm1]
    assert summary["merged"][0]["merged_onto_base_sha"] != base_sha
    merge_sha = summary["merged"][0]["merge_sha"]
    assert _git(checkout, "rev-parse", "HEAD").strip() == merge_sha
    assert _git(origin, "rev-parse", f"{merge_sha}^").strip() == summary["merged"][0]["merged_onto_base_sha"]


def test_merge_worker_direct_batch_fast_path_405_refreshes_and_detects_stale_checker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate._merge, "BATCH_MAX_PAPERS", 25)
    monkeypatch.setattr(gate._merge.time, "sleep", lambda *_: None)
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()

    pm1, pm2 = "PMC9930005", "PMC9930006"
    f1 = _paper_files_map(pm1, contributor="alice-bio", pmid="99300005", doi="10.1000/race3a")
    f2 = _paper_files_map(pm2, contributor="alice-bio", pmid="99300006", doi="10.1000/race3b")
    pr_head, pr_shas = _push_pr_branch_from_base(tmp_path, origin, base_sha, 522, {**f1, **f2})
    api_files = [{"filename": rel, "status": "added", "sha": pr_shas[rel]} for rel in sorted(pr_shas)]

    _, per_folder = gate.classify_batch_pr_files(api_files, len(api_files), checkout, max_papers=25)
    _, _, tree_ids, _ = gate.fetch_and_verify_batch_blobs(
        str(origin), 522, pr_head, per_folder, checkout, allow_local_remote=True, all_api_paths={f["filename"] for f in api_files}
    )

    pr_body = f"Papers: {pm1}, {pm2}\nBlocked: none\n"
    bh = gate.compute_body_hash(pr_body)
    pr_obj = {
        "number": 522,
        "state": "open",
        "draft": False,
        "merged": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"sha": pr_head, "ref": "pr-522"},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": len(api_files),
        "body": pr_body,
        "labels": [{"name": "checked"}],
        "comments": 0,
    }
    verdict_payload = {
        "schema_version": 2,
        "pr_number": 522,
        "checked_sha": pr_head,
        "checker_main_sha": base_sha,
        "event": "pull_request_target",
        "verdict": "merge",
        "mode": "batch",
        "body_hash": bh,
        "results": [
            {"pmcid": pm1, "folder": f"papers/{pm1[:7]}/{pm1}", "tree_id": tree_ids[f"papers/{pm1[:7]}/{pm1}"], "kind": "new", "verdict": "pass"},
            {"pmcid": pm2, "folder": f"papers/{pm2[:7]}/{pm2}", "tree_id": tree_ids[f"papers/{pm2[:7]}/{pm2}"], "kind": "new", "verdict": "pass"},
        ],
    }

    api = _build_race_worker_api(
        tmp_path,
        origin,
        checkout,
        pr_obj,
        api_files,
        verdict_payload,
        {"scripts/_paper_gate/check.py": b"# updated checker\n"},
    )
    summary = mw.run_merge_worker(
        api,
        repo_root=checkout,
        require_checked_label=True,
        refresh_main=True,
        remote_url=str(origin),
        allow_local_remote=True,
    )
    assert api.injected_move is True
    assert summary["merged_count"] == 0
    assert summary["skipped_count"] == 1
    assert summary["skipped"][0]["reason"] == gate.MERGE_STATUS_STALE


def test_merge_worker_partial_merge_verify_repo_false_fails_closed(tmp_path: Path) -> None:
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()

    pm1, pm2 = "PMC9940001", "PMC9940002"
    f1 = _paper_files_map(pm1, contributor="alice-bio", pmid="99400001", doi="10.1000/fc1")
    f2 = _paper_files_map(pm2, contributor="alice-bio", pmid="99400002", doi="10.1000/fc2")
    pr_head, pr_shas = _push_pr_branch_from_base(tmp_path, origin, base_sha, 530, {**f1, **f2})
    api_files = [{"filename": rel, "status": "added", "sha": pr_shas[rel]} for rel in sorted(pr_shas)]
    pr_body = f"Papers: {pm1}, {pm2}\nBlocked: none\n"
    bh = gate.compute_body_hash(pr_body)
    pr_obj = {
        "number": 530,
        "state": "open",
        "draft": False,
        "merged": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"sha": pr_head, "ref": "pr-530"},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": len(api_files),
        "body": pr_body,
        "mergeable": True,
        "mergeable_state": "clean",
    }

    class _NoRepoAPI(_DesignBFakeAPI):
        def get_ref(self, ref: str = "heads/main") -> dict[str, Any]:
            return {"object": {"sha": base_sha}}

        def list_pr_reviews(self, pr_number: int, max_pages: int = 10) -> list[dict[str, Any]]:
            return []

    api = _NoRepoAPI("Harlan144/Agents4Bio", origin, checkout, prs={530: pr_obj}, files_by_pr={530: api_files})
    rec = {
        "pr_number": 530,
        "head_sha": pr_head,
        "base_sha": base_sha,
        "checker_main_sha": base_sha,
        "verdict": "partial_merge",
        "mode": "batch",
        "body_hash": bh,
        "event": "pull_request_target",
        "results": [
            {"pmcid": pm1, "folder": f"papers/{pm1[:7]}/{pm1}", "kind": "new", "verdict": "pass"},
            {"pmcid": pm2, "folder": f"papers/{pm2[:7]}/{pm2}", "kind": "new", "verdict": "fail", "reasons": ["bad"]},
        ],
    }
    summary = mw.run_merge_worker(
        api,
        queue=[rec],
        repo_root=None,
        verify_repo=False,
        verify_post_merge=False,
        dry_run=False,
    )
    assert summary["status"] == "error"
    assert summary["merged_count"] == 0
    assert summary["errored_count"] == 1
    assert summary["errored"][0]["pr_number"] == 530
    assert summary["errored"][0]["reason"] == "merge_error"
    assert api.merged_calls == []


def test_merge_worker_single_paper_partial_already_merged_routes_to_design_b(tmp_path: Path) -> None:
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()

    pmcid = "PMC9950001"
    core = _paper_files_map(pmcid, contributor="alice-bio", pmid="99500001", doi="10.1000/n1am", with_data=False)
    full = _paper_files_map(pmcid, contributor="alice-bio", pmid="99500001", doi="10.1000/n1am", with_data=True)
    pr_head, pr_shas = _push_pr_branch_from_base(tmp_path, origin, base_sha, 540, full)
    api_files = [{"filename": rel, "status": "added", "sha": pr_shas[rel]} for rel in sorted(pr_shas)]

    core_sha = _commit_to_main_and_origin(checkout, origin, core, "Land core 3 files on main")
    pr_body = f"Paper: {pmcid}\nBlocked: none\n"
    bh = gate.compute_body_hash(pr_body)
    pr_obj = {
        "number": 540,
        "state": "open",
        "draft": False,
        "merged": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"sha": pr_head, "ref": "pr-540"},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": len(api_files),
        "body": pr_body,
        "mergeable": False,
        "mergeable_state": "dirty",
    }
    commit_pulls = {
        core_sha: [
            {
                "number": 98,
                "merged_at": "2026-12-13T11:00:00Z",
                "merge_commit_sha": core_sha,
                "user": dict(ALICE),
                "head": {"ref": "alice-core", "repo": {"full_name": "alice-bio/Agents4Bio"}},
                "base": {"ref": "main"},
            }
        ]
    }

    class _N1API(_DesignBFakeAPI):
        def get_ref(self, ref: str = "heads/main") -> dict[str, Any]:
            return {"object": {"sha": _git(self.origin, "rev-parse", f"refs/{ref}").strip()}}

        def list_pr_reviews(self, pr_number: int, max_pages: int = 10) -> list[dict[str, Any]]:
            return []

    api = _N1API(
        "Harlan144/Agents4Bio",
        origin,
        checkout,
        prs={540: pr_obj},
        files_by_pr={540: api_files},
        commit_pulls=commit_pulls,
    )
    rec = {
        "pr_number": 540,
        "head_sha": pr_head,
        "checker_main_sha": core_sha,
        "verdict": "merge",
        "mode": "data_add",
        "pmcid": pmcid,
        "body_hash": bh,
        "event": "pull_request_target",
        "results": [{"pmcid": pmcid, "folder": f"papers/{pmcid[:7]}/{pmcid}", "kind": "data_add", "verdict": "pass"}],
    }
    summary = mw.run_merge_worker(
        api,
        queue=[rec],
        repo_root=checkout,
        refresh_main=True,
        remote_url=str(origin),
        allow_local_remote=True,
    )
    assert summary["status"] == "ok"
    assert summary["merged_count"] == 1
    assert summary["merged"][0]["merge_status"] == gate.MERGE_STATUS_PARTIAL
    assert summary["merged"][0]["merged_pmcids"] == [pmcid]
    assert int(summary["merged"][0]["bot_pr_number"]) > 540
    assert api.prs[540]["state"] == "closed"
    assert 540 in api.closed_prs
    assert all(call[0] != 540 for call in api.merged_calls)


# ---------------------------------------------------------------- 9. merged_by == APP_BOT_ID & R2/R3 interaction


def _commit_bot_merge_with_trailers(
    repo: Path,
    rel_files: dict[str, bytes],
    orig_pr_number: int,
    contributor_id: int,
) -> str:
    for rel, raw in rel_files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    _git(repo, "add", "-A")
    msg = (
        f"Trusted batch partial merge for PR #{orig_pr_number} (#200)\n\n"
        f"A4B-Source-PR: #{orig_pr_number}\n"
        f"A4B-Contributor-Id: {contributor_id}\n"
    )
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-F", "-"],
        input=msg.encode("utf-8"),
        check=True,
    )
    return _git(repo, "rev-parse", "HEAD").strip()


@pytest.mark.parametrize(
    "bad_merged_by",
    [
        None,
        "missing",
        dict(ALICE),
        dict(BOB),
        dict(GH_ACTIONS_BOT),
        dict(READ_APP_BOT),
        {"id": gate.GHOST_USER_ID, "login": gate.GHOST_USER_LOGIN, "type": "User"},
        {"id": gate.APP_BOT_ID, "login": gate.APP_BOT_LOGIN, "type": "User"},
        {"id": gate.APP_BOT_ID, "login": "evil[bot]", "type": "Bot"},
        {"id": gate.APP_BOT_ID, "type": "Bot"},
        {"id": True, "login": gate.APP_BOT_LOGIN, "type": "Bot"},
    ],
)
def test_bot_pr_merged_by_non_app_or_missing_fails_closed(
    tmp_path: Path,
    bad_merged_by: dict[str, Any] | str | None,
) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    pmcid = "PMC9810001"
    folder = f"papers/{pmcid[:7]}/{pmcid}"
    add_sha = _commit_bot_merge_with_trailers(
        repo,
        _paper_files_map(pmcid, contributor="alice-bio", pmid="98100001", doi="10.1000/mb1"),
        142,
        ALICE["id"],
    )
    # Even if commits/{sha}/pulls somehow includes a spoofed merged_by, get_pr(bot_pr) is authoritative.
    commit_pull_pr = {
        "number": 200,
        "merged_at": "2026-12-13T12:00:00Z",
        "merge_commit_sha": add_sha,
        "base": {"ref": "main"},
        "head": {"ref": "bot/batch-merge-142-abcdef012345", "repo": {"full_name": "Harlan144/Agents4Bio"}},
        "user": dict(APP_BOT),
        "merged_by": dict(APP_BOT),
    }
    bot_pr_detail: dict[str, Any] = {
        "number": 200,
        "merged_at": "2026-12-13T12:00:00Z",
        "merge_commit_sha": add_sha,
        "base": {"ref": "main"},
        "head": {"ref": "bot/batch-merge-142-abcdef012345", "repo": {"full_name": "Harlan144/Agents4Bio"}},
        "user": dict(APP_BOT),
    }
    if bad_merged_by != "missing":
        bot_pr_detail["merged_by"] = bad_merged_by

    get_pr_calls: list[int] = []

    class _MergedByAPI(gate.GitHubAPI):
        def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
            return [commit_pull_pr] if commit_sha == add_sha else []

        def get_pr(self, pr_number: int) -> dict[str, Any]:
            get_pr_calls.append(pr_number)
            if pr_number == 200:
                return dict(bot_pr_detail)
            if pr_number == 142:
                return {"number": 142, "user": dict(ALICE)}
            raise gate.GitHubHTTPError(404, "missing")

    api = _MergedByAPI("Harlan144/Agents4Bio", token="fake")
    assert gate.lookup_original_contributor_id(api, repo, folder) is None
    assert get_pr_calls == [200]


@pytest.mark.parametrize("status_code", [404, 410, 422])
def test_bot_pr_get_pr_missing_or_unprocessable_fails_closed(tmp_path: Path, status_code: int) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    pmcid = "PMC9810002"
    folder = f"papers/{pmcid[:7]}/{pmcid}"
    add_sha = _commit_bot_merge_with_trailers(
        repo,
        _paper_files_map(pmcid, contributor="alice-bio", pmid="98100002", doi="10.1000/mb2"),
        142,
        ALICE["id"],
    )
    commit_pull_pr = {
        "number": 200,
        "merged_at": "2026-12-13T12:00:00Z",
        "merge_commit_sha": add_sha,
        "base": {"ref": "main"},
        "head": {"ref": "bot/batch-merge-142-abcdef012345", "repo": {"full_name": "Harlan144/Agents4Bio"}},
        "user": dict(APP_BOT),
    }
    get_pr_calls: list[int] = []

    class _ErrBotAPI(gate.GitHubAPI):
        def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
            return [commit_pull_pr] if commit_sha == add_sha else []

        def get_pr(self, pr_number: int) -> dict[str, Any]:
            get_pr_calls.append(pr_number)
            if pr_number == 200:
                raise gate.GitHubHTTPError(status_code, f"HTTP {status_code}")
            return {"number": 142, "user": dict(ALICE)}

    api = _ErrBotAPI("Harlan144/Agents4Bio", token="fake")
    assert gate.lookup_original_contributor_id(api, repo, folder) is None
    assert get_pr_calls == [200]


@pytest.mark.parametrize("status_code", [403, 500])
def test_bot_pr_get_pr_transient_or_auth_errors_propagate(tmp_path: Path, status_code: int) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    pmcid = "PMC9810003"
    folder = f"papers/{pmcid[:7]}/{pmcid}"
    add_sha = _commit_bot_merge_with_trailers(
        repo,
        _paper_files_map(pmcid, contributor="alice-bio", pmid="98100003", doi="10.1000/mb3"),
        142,
        ALICE["id"],
    )
    commit_pull_pr = {
        "number": 200,
        "merged_at": "2026-12-13T12:00:00Z",
        "merge_commit_sha": add_sha,
        "base": {"ref": "main"},
        "head": {"ref": "bot/batch-merge-142-abcdef012345", "repo": {"full_name": "Harlan144/Agents4Bio"}},
        "user": dict(APP_BOT),
    }

    class _ErrBotAPI(gate.GitHubAPI):
        def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
            return [commit_pull_pr] if commit_sha == add_sha else []

        def get_pr(self, pr_number: int) -> dict[str, Any]:
            raise gate.GitHubHTTPError(status_code, f"HTTP {status_code}")

    api = _ErrBotAPI("Harlan144/Agents4Bio", token="fake")
    with pytest.raises(gate.GitHubHTTPError) as exc_info:
        gate.lookup_original_contributor_id(api, repo, folder)
    assert exc_info.value.status_code == status_code


def test_human_squash_merged_bot_pr_blocks_dependent_edit_and_data_add(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    pmcid = "PMC9810004"
    folder = f"papers/{pmcid[:7]}/{pmcid}"
    blobs = _paper_files_map(pmcid, contributor="alice-bio", pmid="98100004", doi="10.1000/mb4")
    add_sha = _commit_bot_merge_with_trailers(repo, blobs, 142, ALICE["id"])

    edited_claims = blobs[f"{folder}/claims.yaml"] + b"# follow-up\n"
    remote, head_sha, shas = _make_bare_pr_remote(tmp_path, repo, 601, {f"{folder}/claims.yaml": edited_claims})
    edit_pr = {
        "number": 601,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": head_sha},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": 1,
        "body": f"Paper: {pmcid}\nBlocked: none\n",
    }
    bot_commit_pull = {
        "number": 200,
        "merged_at": "2026-12-13T12:00:00Z",
        "merge_commit_sha": add_sha,
        "base": {"ref": "main"},
        "head": {"ref": "bot/batch-merge-142-abcdef012345", "repo": {"full_name": "Harlan144/Agents4Bio"}},
        "user": dict(APP_BOT),
    }
    human_merged_bot_detail = {**bot_commit_pull, "merged_by": dict(BOB)}

    class _SpoofedMergeAPI(gate.GitHubAPI):
        def __init__(self, prs: dict[int, dict[str, Any]], files: list[dict[str, Any]]) -> None:
            super().__init__("Harlan144/Agents4Bio", token="fake")
            self.prs = prs
            self.files = files

        def get_pr(self, pr_number: int) -> dict[str, Any]:
            return dict(self.prs[pr_number])

        def list_pr_files(self, pr_number: int, max_files: int = gate.MAX_PR_FILES) -> list[dict[str, Any]]:
            return list(self.files)

        def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
            return [bot_commit_pull] if commit_sha == add_sha else []

    def _stage_ok(_repo_root: Path, _cls: gate.FileClassification, raw_blobs: dict[str, bytes]) -> tuple[dict[str, Any], list[str]]:
        docs = {name[:-5]: yaml.safe_load(raw_blobs[name].decode("utf-8")) for name in gate.ENTRY_FILES}
        return {"docs": docs, "check_paper": {"result": "passed"}}, []

    edit_api = _SpoofedMergeAPI(
        {142: {"number": 142, "user": dict(ALICE)}, 200: human_merged_bot_detail, 601: edit_pr},
        [{"filename": f"{folder}/claims.yaml", "status": "modified", "sha": shas[f"{folder}/claims.yaml"]}],
    )
    out_edit = gate.run_check(
        edit_api,
        repo,
        601,
        "pull_request_target",
        expected_sha=head_sha,
        remote_url=remote,
        allow_local_remote=True,
        stage_runner=_stage_ok,
    )
    assert out_edit is not None and out_edit["verdict"] == "suggest"

    data_yaml = (
        'schema_version: "0.4"\n'
        f'paper_id: "{pmcid}"\n'
        "provenance:\n"
        f'  contributor: "{ALICE["login"]}"\n'
        f'  contributor_id: {ALICE["id"]}\n'
    ).encode("utf-8")
    d_remote, d_head, d_shas = _make_bare_pr_remote(tmp_path, repo, 602, {f"{folder}/data.yaml": data_yaml})
    data_pr = {
        "number": 602,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": d_head},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": 1,
        "body": f"Paper: {pmcid}\nBlocked: none\n",
    }
    data_api = _SpoofedMergeAPI(
        {142: {"number": 142, "user": dict(ALICE)}, 200: human_merged_bot_detail, 602: data_pr},
        [{"filename": f"{folder}/data.yaml", "status": "added", "sha": d_shas[f"{folder}/data.yaml"]}],
    )
    out_data = gate.run_check(
        data_api,
        repo,
        602,
        "pull_request_target",
        expected_sha=d_head,
        remote_url=d_remote,
        allow_local_remote=True,
        stage_runner=_stage_ok,
    )
    assert out_data is not None and out_data["verdict"] == "flag"


def test_design_b_partial_merge_end_to_end_attribution_and_fork_branch_interaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "BATCH_MAX_PAPERS", 25)
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()

    pmcid1, pmcid2 = "PMC9820001", "PMC9820002"
    f1 = _paper_files_map(pmcid1, contributor="alice-bio", pmid="98200001", doi="10.1000/int1")
    f2 = _paper_files_map(pmcid2, contributor="alice-bio", pmid="98200002", doi="10.1000/int2")
    pr_head, pr_shas = _push_pr_branch_from_base(tmp_path, origin, base_sha, 700, {**f1, **f2})
    api_files = [{"filename": rel, "status": "added", "sha": pr_shas[rel]} for rel in sorted(pr_shas)]

    _, per_folder = gate.classify_batch_pr_files(api_files, len(api_files), checkout, max_papers=25)
    _, _, tree_ids, _ = gate.fetch_and_verify_batch_blobs(
        str(origin), 700, pr_head, per_folder, checkout, allow_local_remote=True, all_api_paths={f["filename"] for f in api_files}
    )

    pr_body = f"Papers: {pmcid1}, {pmcid2}\nBlocked: none\n"
    bh = gate.compute_body_hash(pr_body)
    pr_obj = {
        "number": 700,
        "state": "open",
        "draft": False,
        "merged": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"sha": pr_head, "ref": "pr-700", "repo": {"full_name": "alice-bio/Agents4Bio"}},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": len(api_files),
        "body": pr_body,
    }

    class _InteractionAPI(_DesignBFakeAPI):
        def get_ref(self, ref: str = "heads/main") -> dict[str, Any]:
            return {"object": {"sha": _git(self.origin, "rev-parse", f"refs/{ref}").strip()}}

        def list_pr_reviews(self, pr_number: int, max_pages: int = 10) -> list[dict[str, Any]]:
            return []

    api = _InteractionAPI("Harlan144/Agents4Bio", origin, checkout, prs={700: pr_obj}, files_by_pr={700: api_files})
    rec = {
        "pr_number": 700,
        "head_sha": pr_head,
        "checker_main_sha": base_sha,
        "verdict": "partial_merge",
        "mode": "batch",
        "pmcid": "",
        "body_hash": bh,
        "event": "pull_request_target",
        "results": [
            {
                "pmcid": pmcid1,
                "folder": f"papers/{pmcid1[:7]}/{pmcid1}",
                "kind": "new",
                "verdict": "pass",
                "tree_id": tree_ids[f"papers/{pmcid1[:7]}/{pmcid1}"],
            },
            {
                "pmcid": pmcid2,
                "folder": f"papers/{pmcid2[:7]}/{pmcid2}",
                "kind": "new",
                "verdict": "fail",
                "reasons": ["synthetic failure"],
            },
        ],
    }
    summary = mw.run_merge_worker(
        api,
        queue=[rec],
        repo_root=checkout,
        refresh_main=True,
        remote_url=str(origin),
        allow_local_remote=True,
    )
    assert summary["status"] == "ok"
    assert summary["merged_count"] == 1
    bot_pr_num = summary["merged"][0]["bot_pr_number"]
    merge_sha = summary["merged"][0]["merge_sha"]

    # commit_pulls intentionally omits merged_by, while get_pr(bot_pr_num) carries merged_by == APP_BOT.
    assert "merged_by" not in api.commit_pulls[merge_sha][0]
    assert api.get_pr(bot_pr_num)["merged_by"]["id"] == gate.APP_BOT_ID

    gate.refresh_main_checkout(checkout, str(origin), allow_local_remote=True)
    # Dependent edit by ALICE resolves through Design B merged_by == APP_BOT_ID + trailers.
    folder1 = f"papers/{pmcid1[:7]}/{pmcid1}"
    assert gate.lookup_original_contributor_id(api, checkout, folder1) == ALICE["id"]

    # Fork PR named bot/batch-merge-* is NOT treated as a trusted bot PR by gate/sweep and preserves author attribution.
    fork_pmcid = "PMC9820003"
    fork_folder = f"papers/{fork_pmcid[:7]}/{fork_pmcid}"
    fork_files = _paper_files_map(fork_pmcid, contributor="bob-bio", pmid="98200003", doi="10.1000/int3")
    fork_sha = _commit_to_main_and_origin(checkout, origin, fork_files, "Merge fork PR on reserved-looking branch")
    fork_pr = {
        "number": 702,
        "state": "closed",
        "merged": True,
        "merged_at": "2026-12-13T12:10:00Z",
        "merge_commit_sha": fork_sha,
        "base": {"ref": "main"},
        "head": {"ref": "bot/batch-merge-spoof", "repo": {"full_name": "bob-bio/Agents4Bio"}},
        "user": dict(BOB),
    }
    assert gate.is_batch_merge_bot_pr(fork_pr, "Harlan144/Agents4Bio") is False
    api.commit_pulls[fork_sha] = [fork_pr]
    assert gate.lookup_original_contributor_id(api, checkout, fork_folder) == BOB["id"]


# ---------------------------------------------------------------- 10. Partial-merge PR close, rename staleness, timeout & guard pins


def test_design_b_closes_pr_when_all_remaining_non_already_merged_folders_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "BATCH_MAX_PAPERS", 25)
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()

    pm1, pm2, pm3 = "PMC9830001", "PMC9830002", "PMC9830003"
    f1 = _paper_files_map(pm1, contributor="alice-bio", pmid="98300001", doi="10.1000/f1a1")
    f2 = _paper_files_map(pm2, contributor="alice-bio", pmid="98300002", doi="10.1000/f1a2")
    f3 = _paper_files_map(pm3, contributor="alice-bio", pmid="98300003", doi="10.1000/f1a3")
    pr_head, pr_shas = _push_pr_branch_from_base(tmp_path, origin, base_sha, 810, {**f1, **f2, **f3})
    api_files = [{"filename": rel, "status": "added", "sha": pr_shas[rel]} for rel in sorted(pr_shas)]

    main_sha = _commit_to_main_and_origin(checkout, origin, f1, "Land PMC9830001 on main")
    _, per_folder = gate.classify_batch_pr_files(api_files, len(api_files), checkout, max_papers=25)
    assert [c.kind for c in per_folder] == ["already_merged", "new", "new"]
    _, _, tree_ids, _ = gate.fetch_and_verify_batch_blobs(
        str(origin), 810, pr_head, per_folder, checkout, allow_local_remote=True, all_api_paths={f["filename"] for f in api_files}
    )

    pr_body = f"Papers: {pm1}, {pm2}, {pm3}\nBlocked: none\n"
    pr_obj = {
        "number": 810,
        "state": "open",
        "draft": False,
        "merged": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"sha": pr_head, "ref": "pr-810"},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": len(api_files),
        "body": pr_body,
    }
    api = _DesignBFakeAPI("Harlan144/Agents4Bio", origin, checkout, prs={810: pr_obj}, files_by_pr={810: api_files})
    payload = {
        "schema_version": 2,
        "verdict": "partial_merge",
        "checker_main_sha": main_sha,
        "body_hash": gate.compute_body_hash(pr_body),
        "results": [
            {"pmcid": pm1, "folder": f"papers/{pm1[:7]}/{pm1}", "kind": "already_merged", "verdict": "already_merged"},
            {"pmcid": pm2, "folder": f"papers/{pm2[:7]}/{pm2}", "tree_id": tree_ids[f"papers/{pm2[:7]}/{pm2}"], "kind": "new", "verdict": "pass"},
            {"pmcid": pm3, "folder": f"papers/{pm3[:7]}/{pm3}", "tree_id": tree_ids[f"papers/{pm3[:7]}/{pm3}"], "kind": "new", "verdict": "pass"},
        ],
    }
    out, verif = gate.execute_verified_batch_merge(
        api,
        checkout,
        810,
        pr_head,
        "pull_request_target",
        payload,
        remote_url=str(origin),
        allow_local_remote=True,
        refresh_main=True,
    )
    assert out["merged"] == "true"
    assert out["merge_status"] == gate.MERGE_STATUS_PARTIAL
    assert out["merged_pmcids"] == f"{pm2},{pm3}"
    assert verif.dropped_pmcids == []
    assert api.prs[810]["state"] == "closed"
    assert 810 in api.closed_prs
    assert all(call[0] != 810 for call in api.merged_calls)
    main_files = set(_git(origin, "ls-tree", "-r", "--name-only", "refs/heads/main").splitlines())
    assert f"papers/{pm2[:7]}/{pm2}/paper.yaml" in main_files
    assert f"papers/{pm3[:7]}/{pm3}/paper.yaml" in main_files


def test_design_b_keeps_pr_open_when_non_pass_or_unmerged_folder_remains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "BATCH_MAX_PAPERS", 25)
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()

    pm1, pm2, pm3, pm4 = "PMC9830011", "PMC9830012", "PMC9830013", "PMC9830014"
    f1 = _paper_files_map(pm1, contributor="alice-bio", pmid="98300011", doi="10.1000/f1b1")
    f2 = _paper_files_map(pm2, contributor="alice-bio", pmid="98300012", doi="10.1000/f1b2")
    f3 = _paper_files_map(pm3, contributor="alice-bio", pmid="98300013", doi="10.1000/f1b3")
    f4 = _paper_files_map(pm4, contributor="alice-bio", pmid="98300014", doi="10.1000/f1b4")
    pr_head, pr_shas = _push_pr_branch_from_base(tmp_path, origin, base_sha, 811, {**f1, **f2, **f3, **f4})
    api_files = [{"filename": rel, "status": "added", "sha": pr_shas[rel]} for rel in sorted(pr_shas)]

    _, per_folder = gate.classify_batch_pr_files(api_files, len(api_files), checkout, max_papers=25)
    _, _, tree_ids, _ = gate.fetch_and_verify_batch_blobs(
        str(origin), 811, pr_head, per_folder, checkout, allow_local_remote=True, all_api_paths={f["filename"] for f in api_files}
    )

    pr_body = f"Papers: {pm1}, {pm2}, {pm3}, {pm4}\nBlocked: none\n"
    pr_obj = {
        "number": 811,
        "state": "open",
        "draft": False,
        "merged": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"sha": pr_head, "ref": "pr-811"},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": len(api_files),
        "body": pr_body,
    }
    api = _DesignBFakeAPI("Harlan144/Agents4Bio", origin, checkout, prs={811: pr_obj}, files_by_pr={811: api_files})
    payload = {
        "schema_version": 2,
        "verdict": "partial_merge",
        "checker_main_sha": base_sha,
        "body_hash": gate.compute_body_hash(pr_body),
        "results": [
            {"pmcid": pm1, "folder": f"papers/{pm1[:7]}/{pm1}", "tree_id": tree_ids[f"papers/{pm1[:7]}/{pm1}"], "kind": "new", "verdict": "pass"},
            {"pmcid": pm2, "folder": f"papers/{pm2[:7]}/{pm2}", "kind": "new", "verdict": "fail", "reasons": ["bad quote"]},
            {"pmcid": pm3, "folder": f"papers/{pm3[:7]}/{pm3}", "kind": "new", "verdict": "need_owner", "reasons": [">400 claims"]},
            {"pmcid": pm4, "folder": f"papers/{pm4[:7]}/{pm4}", "kind": "new", "verdict": "not_checked", "reasons": ["epmc timeout"]},
        ],
    }
    out, _ = gate.execute_verified_batch_merge(
        api,
        checkout,
        811,
        pr_head,
        "pull_request_target",
        payload,
        remote_url=str(origin),
        allow_local_remote=True,
        refresh_main=True,
    )
    assert out["merged"] == "true"
    assert out["merge_status"] == gate.MERGE_STATUS_PARTIAL
    assert out["merged_pmcids"] == pm1
    assert api.prs[811]["state"] == "open"
    assert 811 not in api.closed_prs
    main_files = set(_git(origin, "ls-tree", "-r", "--name-only", "refs/heads/main").splitlines())
    assert f"papers/{pm1[:7]}/{pm1}/paper.yaml" in main_files
    for unmerged_pm in (pm2, pm3, pm4):
        assert f"papers/{unmerged_pm[:7]}/{unmerged_pm}/paper.yaml" not in main_files


def test_checker_paths_changed_detects_rename_out_of_checker_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "BATCH_MAX_PAPERS", 25)
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    body = b"".join(f"RULE_{i} = {i}\n".encode("utf-8") for i in range(200))
    first_sha = _commit_to_main_and_origin(checkout, origin, {"scripts/_paper_gate/rules.py": body}, "Add checker rules")

    pm1 = "PMC9830021"
    f1 = _paper_files_map(pm1, contributor="alice-bio", pmid="98300021", doi="10.1000/f4")
    pr_head, pr_shas = _push_pr_branch_from_base(tmp_path, origin, first_sha, 812, f1)
    api_files = [{"filename": rel, "status": "added", "sha": pr_shas[rel]} for rel in sorted(pr_shas)]

    (checkout / "docs").mkdir(exist_ok=True)
    _git(checkout, "mv", "scripts/_paper_gate/rules.py", "docs/rules.py")
    _git(checkout, "commit", "-q", "-m", "Rename checker file out of checker tree")
    moved_sha = _git(checkout, "rev-parse", "HEAD").strip()
    _git(checkout, "push", "-q", str(origin), "HEAD:refs/heads/main")

    changed = gate.checker_paths_changed(checkout, first_sha, moved_sha)
    assert "scripts/_paper_gate/rules.py" in changed

    pr_body = f"Paper: {pm1}\nBlocked: none\n"
    pr_obj = {
        "number": 812,
        "state": "open",
        "draft": False,
        "base": {"ref": "main", "sha": first_sha},
        "head": {"sha": pr_head, "ref": "pr-812"},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": len(api_files),
        "body": pr_body,
    }
    api = _DesignBFakeAPI("Harlan144/Agents4Bio", origin, checkout, prs={812: pr_obj}, files_by_pr={812: api_files})
    payload = {
        "schema_version": 2,
        "verdict": "merge",
        "checker_main_sha": first_sha,
        "body_hash": gate.compute_body_hash(pr_body),
        "results": [{"pmcid": pm1, "folder": f"papers/{pm1[:7]}/{pm1}", "kind": "new", "verdict": "pass"}],
    }
    out, _ = gate.execute_verified_batch_merge(
        api,
        checkout,
        812,
        pr_head,
        "pull_request_target",
        payload,
        remote_url=str(origin),
        allow_local_remote=True,
        refresh_main=True,
    )
    assert out["merged"] == "false"
    assert out["merge_status"] == gate.MERGE_STATUS_STALE


def test_lying_merge_rollup_routes_to_design_b_and_never_squashes_whole_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "BATCH_MAX_PAPERS", 25)
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()

    pm_pass, pm_fail, pm_owner, pm_nc = "PMC9830031", "PMC9830032", "PMC9830033", "PMC9830034"
    blobs = {
        **_paper_files_map(pm_pass, contributor="alice-bio", pmid="98300031", doi="10.1000/m04a"),
        **_paper_files_map(pm_fail, contributor="alice-bio", pmid="98300032", doi="10.1000/m04b"),
        **_paper_files_map(pm_owner, contributor="alice-bio", pmid="98300033", doi="10.1000/m04c"),
        **_paper_files_map(pm_nc, contributor="alice-bio", pmid="98300034", doi="10.1000/m04d"),
    }
    pr_head, pr_shas = _push_pr_branch_from_base(tmp_path, origin, base_sha, 813, blobs)
    api_files = [{"filename": rel, "status": "added", "sha": pr_shas[rel]} for rel in sorted(pr_shas)]

    _, per_folder = gate.classify_batch_pr_files(api_files, len(api_files), checkout, max_papers=25)
    _, _, tree_ids, _ = gate.fetch_and_verify_batch_blobs(
        str(origin), 813, pr_head, per_folder, checkout, allow_local_remote=True, all_api_paths={f["filename"] for f in api_files}
    )

    pr_body = f"Papers: {pm_pass}, {pm_fail}, {pm_owner}, {pm_nc}\nBlocked: none\n"
    pr_obj = {
        "number": 813,
        "state": "open",
        "draft": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"sha": pr_head, "ref": "pr-813"},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": len(api_files),
        "body": pr_body,
    }
    api = _DesignBFakeAPI("Harlan144/Agents4Bio", origin, checkout, prs={813: pr_obj}, files_by_pr={813: api_files})
    # Rollup lies ("merge"), zero already_merged, zero dropped_pmcids -> only subset-size guard forces Design B!
    lying_payload = {
        "schema_version": 2,
        "verdict": "merge",
        "checker_main_sha": base_sha,
        "body_hash": gate.compute_body_hash(pr_body),
        "results": [
            {"pmcid": pm_pass, "folder": f"papers/{pm_pass[:7]}/{pm_pass}", "tree_id": tree_ids[f"papers/{pm_pass[:7]}/{pm_pass}"], "kind": "new", "verdict": "pass"},
            {"pmcid": pm_fail, "folder": f"papers/{pm_fail[:7]}/{pm_fail}", "kind": "new", "verdict": "fail"},
            {"pmcid": pm_owner, "folder": f"papers/{pm_owner[:7]}/{pm_owner}", "kind": "new", "verdict": "need_owner"},
            {"pmcid": pm_nc, "folder": f"papers/{pm_nc[:7]}/{pm_nc}", "kind": "new", "verdict": "not_checked"},
        ],
    }
    out, verif = gate.execute_verified_batch_merge(
        api,
        checkout,
        813,
        pr_head,
        "pull_request_target",
        lying_payload,
        remote_url=str(origin),
        allow_local_remote=True,
        refresh_main=True,
    )
    assert verif.dropped_pmcids == []
    assert out["merged"] == "true"
    assert out["merge_status"] == gate.MERGE_STATUS_PARTIAL
    assert out["merged_pmcids"] == pm_pass
    assert int(out["bot_pr_number"]) > 813
    assert all(call[0] != 813 for call in api.merged_calls)
    assert api.prs[813]["state"] == "open"
    main_files = set(_git(origin, "ls-tree", "-r", "--name-only", "refs/heads/main").splitlines())
    assert f"papers/{pm_pass[:7]}/{pm_pass}/paper.yaml" in main_files
    for rejected in (pm_fail, pm_owner, pm_nc):
        assert f"papers/{rejected[:7]}/{rejected}/paper.yaml" not in main_files


def test_checker_paths_changed_diverged_history_is_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "BATCH_MAX_PAPERS", 25)
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()

    # Create a side-branch commit that is NOT an ancestor of main
    _git(checkout, "checkout", "-q", "-b", "side-div", base_sha)
    (checkout / "README_SIDE.md").write_text("side\n", encoding="utf-8")
    _git(checkout, "add", "README_SIDE.md")
    _git(checkout, "commit", "-q", "-m", "Diverged commit")
    diverged_sha = _git(checkout, "rev-parse", "HEAD").strip()
    _git(checkout, "checkout", "-q", "main")

    assert gate.checker_paths_changed(checkout, diverged_sha, base_sha) == ["<checker_history_diverged>"]

    pm1 = "PMC9830041"
    f1 = _paper_files_map(pm1, contributor="alice-bio", pmid="98300041", doi="10.1000/m09")
    pr_head, pr_shas = _push_pr_branch_from_base(tmp_path, origin, base_sha, 814, f1)
    api_files = [{"filename": rel, "status": "added", "sha": pr_shas[rel]} for rel in sorted(pr_shas)]
    pr_body = f"Paper: {pm1}\nBlocked: none\n"
    pr_obj = {
        "number": 814,
        "state": "open",
        "draft": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"sha": pr_head, "ref": "pr-814"},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": len(api_files),
        "body": pr_body,
    }
    api = _DesignBFakeAPI("Harlan144/Agents4Bio", origin, checkout, prs={814: pr_obj}, files_by_pr={814: api_files})
    payload = {
        "schema_version": 2,
        "verdict": "merge",
        "checker_main_sha": diverged_sha,
        "body_hash": gate.compute_body_hash(pr_body),
        "results": [{"pmcid": pm1, "folder": f"papers/{pm1[:7]}/{pm1}", "kind": "new", "verdict": "pass"}],
    }
    out, _ = gate.execute_verified_batch_merge(
        api,
        checkout,
        814,
        pr_head,
        "pull_request_target",
        payload,
        remote_url=str(origin),
        allow_local_remote=True,
        refresh_main=True,
    )
    assert out["merged"] == "false"
    assert out["merge_status"] == gate.MERGE_STATUS_STALE
    assert api.merged_calls == []


def test_already_merged_blob_verify_failure_refuses_merge_and_leaves_pr_open(tmp_path: Path) -> None:
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()

    pmcid = "PMC9830051"
    f_main = _paper_files_map(pmcid, contributor="alice-bio", pmid="98300051", doi="10.1000/m10")
    f_head = dict(f_main)
    f_head[f"papers/{pmcid[:7]}/{pmcid}/claims.yaml"] = b'schema_version: "0.4"\nclaims: [{tampered: true}]\n'

    pr_head, pr_shas = _push_pr_branch_from_base(tmp_path, origin, base_sha, 815, f_head)
    main_sha = _commit_to_main_and_origin(checkout, origin, f_main, "Main copy")
    main_claims_sha = _git(checkout, "rev-parse", f"{main_sha}:papers/{pmcid[:7]}/{pmcid}/claims.yaml").strip()

    spoof_files = [
        {
            "filename": rel,
            "status": "added",
            "sha": main_claims_sha if rel.endswith("claims.yaml") else pr_shas[rel],
        }
        for rel in sorted(pr_shas)
    ]
    pr_body = f"Paper: {pmcid}\nBlocked: none\n"
    pr_obj = {
        "number": 815,
        "state": "open",
        "draft": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"sha": pr_head, "ref": "pr-815"},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": len(spoof_files),
        "body": pr_body,
    }
    api = _DesignBFakeAPI("Harlan144/Agents4Bio", origin, checkout, prs={815: pr_obj}, files_by_pr={815: spoof_files})
    payload = {
        "schema_version": 2,
        "verdict": "merge",
        "checker_main_sha": main_sha,
        "body_hash": gate.compute_body_hash(pr_body),
        "results": [{"pmcid": pmcid, "folder": f"papers/{pmcid[:7]}/{pmcid}", "kind": "already_merged", "verdict": "already_merged"}],
    }
    with pytest.raises(gate.GateError, match="already_merged verification failed"):
        gate.execute_verified_batch_merge(
            api,
            checkout,
            815,
            pr_head,
            "pull_request_target",
            payload,
            remote_url=str(origin),
            allow_local_remote=True,
            refresh_main=True,
        )
    assert api.prs[815]["state"] == "open"
    assert api.closed_prs == []
    assert api.merged_calls == []


def test_intra_batch_pmid_collision_at_merge_drops_colliding_papers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "BATCH_MAX_PAPERS", 25)
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()

    pm1, pm2, pm3 = "PMC9830061", "PMC9830062", "PMC9830063"
    shared_pmid = "98300060"
    blobs = {
        **_paper_files_map(pm1, contributor="alice-bio", pmid=shared_pmid, doi="10.1000/m15a"),
        **_paper_files_map(pm2, contributor="alice-bio", pmid=shared_pmid, doi="10.1000/m15b"),
        **_paper_files_map(pm3, contributor="alice-bio", pmid="98300063", doi="10.1000/m15c"),
    }
    pr_head, pr_shas = _push_pr_branch_from_base(tmp_path, origin, base_sha, 816, blobs)
    api_files = [{"filename": rel, "status": "added", "sha": pr_shas[rel]} for rel in sorted(pr_shas)]

    _, per_folder = gate.classify_batch_pr_files(api_files, len(api_files), checkout, max_papers=25)
    _, _, tree_ids, _ = gate.fetch_and_verify_batch_blobs(
        str(origin), 816, pr_head, per_folder, checkout, allow_local_remote=True, all_api_paths={f["filename"] for f in api_files}
    )

    pr_body = f"Papers: {pm1}, {pm2}, {pm3}\nBlocked: none\n"
    pr_obj = {
        "number": 816,
        "state": "open",
        "draft": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"sha": pr_head, "ref": "pr-816"},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": len(api_files),
        "body": pr_body,
    }
    api = _DesignBFakeAPI("Harlan144/Agents4Bio", origin, checkout, prs={816: pr_obj}, files_by_pr={816: api_files})
    payload = {
        "schema_version": 2,
        "verdict": "merge",
        "checker_main_sha": base_sha,
        "body_hash": gate.compute_body_hash(pr_body),
        "results": [
            {"pmcid": pm, "folder": f"papers/{pm[:7]}/{pm}", "tree_id": tree_ids[f"papers/{pm[:7]}/{pm}"], "kind": "new", "verdict": "pass"}
            for pm in (pm1, pm2, pm3)
        ],
    }
    out, verif = gate.execute_verified_batch_merge(
        api,
        checkout,
        816,
        pr_head,
        "pull_request_target",
        payload,
        remote_url=str(origin),
        allow_local_remote=True,
        refresh_main=True,
    )
    assert out["merged"] == "true"
    assert out["merge_status"] == gate.MERGE_STATUS_PARTIAL
    assert out["merged_pmcids"] == pm3
    assert verif.dropped_pmcids == [pm1, pm2]
    assert "intra-batch pmid" in verif.dropped_reasons[pm1][0]
    assert "intra-batch pmid" in verif.dropped_reasons[pm2][0]
    assert api.prs[816]["state"] == "open"
    main_files = set(_git(origin, "ls-tree", "-r", "--name-only", "refs/heads/main").splitlines())
    assert f"papers/{pm3[:7]}/{pm3}/paper.yaml" in main_files
    assert f"papers/{pm1[:7]}/{pm1}/paper.yaml" not in main_files
    assert f"papers/{pm2[:7]}/{pm2}/paper.yaml" not in main_files


def test_lookup_original_contributor_id_refuses_source_pr_user_mismatch(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    pmcid = "PMC9830071"
    folder = f"papers/{pmcid[:7]}/{pmcid}"
    add_sha = _commit_bot_merge_with_trailers(
        repo,
        _paper_files_map(pmcid, contributor="alice-bio", pmid="98300071", doi="10.1000/v08"),
        142,
        ALICE["id"],
    )
    bot_pr = {
        "number": 200,
        "merged_at": "2026-12-13T12:00:00Z",
        "merge_commit_sha": add_sha,
        "base": {"ref": "main"},
        "head": {"ref": "bot/batch-merge-142-abcdef012345", "repo": {"full_name": "Harlan144/Agents4Bio"}},
        "user": dict(APP_BOT),
        "merged_by": dict(APP_BOT),
    }

    class _MismatchSourceAPI(gate.GitHubAPI):
        def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
            return [bot_pr] if commit_sha == add_sha else []

        def get_pr(self, pr_number: int) -> dict[str, Any]:
            if pr_number == 200:
                return dict(bot_pr)
            if pr_number == 142:
                # Trailer claims ALICE["id"], but source PR #142 belongs to BOB
                return {"number": 142, "user": dict(BOB)}
            raise gate.GitHubHTTPError(404, "missing")

    api = _MismatchSourceAPI("Harlan144/Agents4Bio", token="fake")
    assert gate.lookup_original_contributor_id(api, repo, folder) is None


def test_build_index_only_commit_timeout_raises_gate_error_and_worker_skips_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()

    pm1 = "PMC9830081"
    f1 = _paper_files_map(pm1, contributor="alice-bio", pmid="98300081", doi="10.1000/f7a")
    pr_head1, pr_shas1 = _push_pr_branch_from_base(tmp_path, origin, base_sha, 817, f1)
    api_files1 = [{"filename": rel, "status": "added", "sha": pr_shas1[rel]} for rel in sorted(pr_shas1)]
    _, per_folder1 = gate.classify_batch_pr_files(api_files1, len(api_files1), checkout, max_papers=25)
    raw1, _, _, _ = gate.fetch_and_verify_batch_blobs(
        str(origin), 817, pr_head1, per_folder1, checkout, allow_local_remote=True, all_api_paths={f["filename"] for f in api_files1}
    )

    real_run = subprocess.run

    def _timeout_on(target_subcmd: str):
        def _fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
            if isinstance(cmd, list) and target_subcmd in cmd:
                raise subprocess.TimeoutExpired(cmd, gate.GIT_TIMEOUT_S)
            return real_run(cmd, *args, **kwargs)

        return _fake_run

    with monkeypatch.context() as mp:
        mp.setattr(gate._merge.subprocess, "run", _timeout_on("hash-object"))
        with pytest.raises(gate.GateError, match="hash-object timed out"):
            gate.build_index_only_commit(checkout, 817, ALICE["id"], per_folder1, raw1)

    with monkeypatch.context() as mp:
        mp.setattr(gate._merge.subprocess, "run", _timeout_on("read-tree"))
        with pytest.raises(gate.GateError, match="read-tree timed out"):
            gate.build_index_only_commit(checkout, 817, ALICE["id"], per_folder1, raw1)

    # Inside merge_worker, one PR's git timeout skips that PR cleanly without crashing the worker run
    pm2 = "PMC9830082"
    pm3 = "PMC9830083"
    f2 = _paper_files_map(pm2, contributor="alice-bio", pmid="98300082", doi="10.1000/f7b")
    f3 = _paper_files_map(pm3, contributor="bob-bio", pmid="98300083", doi="10.1000/f7c")
    pr_head2, pr_shas2 = _push_pr_branch_from_base(tmp_path, origin, base_sha, 818, {**f1, **f2})
    pr_head3, pr_shas3 = _push_pr_branch_from_base(tmp_path, origin, base_sha, 819, f3)
    api_files2 = [{"filename": rel, "status": "added", "sha": pr_shas2[rel]} for rel in sorted(pr_shas2)]
    api_files3 = [{"filename": rel, "status": "added", "sha": pr_shas3[rel]} for rel in sorted(pr_shas3)]

    body2 = f"Papers: {pm1}, {pm2}\nBlocked: none\n"
    body3 = f"Paper: {pm3}\nBlocked: none\n"
    pr2 = {
        "number": 818,
        "state": "open",
        "draft": False,
        "merged": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"sha": pr_head2, "ref": "pr-818"},
        "user": dict(ALICE),
        "commits": 1,
        "changed_files": len(api_files2),
        "body": body2,
    }
    pr3 = {
        "number": 819,
        "state": "open",
        "draft": False,
        "merged": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"sha": pr_head3, "ref": "pr-819"},
        "user": dict(BOB),
        "commits": 1,
        "changed_files": len(api_files3),
        "body": body3,
    }

    class _WorkerTimeoutAPI(_DesignBFakeAPI):
        def get_ref(self, ref: str = "heads/main") -> dict[str, Any]:
            return {"object": {"sha": _git(self.origin, "rev-parse", f"refs/{ref}").strip()}}

        def list_pr_reviews(self, pr_number: int, max_pages: int = 10) -> list[dict[str, Any]]:
            return []

    w_api = _WorkerTimeoutAPI(
        "Harlan144/Agents4Bio",
        origin,
        checkout,
        prs={818: pr2, 819: pr3},
        files_by_pr={818: api_files2, 819: api_files3},
    )
    queue = [
        {
            "pr_number": 818,
            "head_sha": pr_head2,
            "checker_main_sha": base_sha,
            "verdict": "partial_merge",
            "mode": "batch",
            "pmcid": "",
            "body_hash": gate.compute_body_hash(body2),
            "event": "pull_request_target",
            "results": [
                {"pmcid": pm1, "folder": f"papers/{pm1[:7]}/{pm1}", "kind": "new", "verdict": "pass"},
                {"pmcid": pm2, "folder": f"papers/{pm2[:7]}/{pm2}", "kind": "new", "verdict": "fail"},
            ],
        },
        {
            "pr_number": 819,
            "head_sha": pr_head3,
            "checker_main_sha": base_sha,
            "verdict": "merge",
            "mode": "new",
            "pmcid": pm3,
            "body_hash": gate.compute_body_hash(body3),
            "event": "pull_request_target",
            "results": [{"pmcid": pm3, "folder": f"papers/{pm3[:7]}/{pm3}", "kind": "new", "verdict": "pass"}],
        },
    ]

    with monkeypatch.context() as mp:
        mp.setattr(gate._merge.subprocess, "run", _timeout_on("hash-object"))
        summary = mw.run_merge_worker(
            w_api,
            queue=queue,
            repo_root=checkout,
            refresh_main=True,
            remote_url=str(origin),
            allow_local_remote=True,
        )
    assert summary["status"] == "ok"
    assert summary["merged_count"] == 1
    assert summary["merged"][0]["pr_number"] == 819
    assert any(s["pr_number"] == 818 and s["reason"] == "verification_failed" for s in summary["skipped"])




