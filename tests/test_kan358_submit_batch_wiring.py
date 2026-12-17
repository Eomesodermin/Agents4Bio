"""KAN-358: End-to-end D1 wiring tests for incoming submit-batch PRs (gate, merge, worker, sweep, preflight)."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
from typing import Any
import zipfile

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "server"))

import ci_paper_gate as gate  # noqa: E402
from _paper_gate import merge as gate_merge  # noqa: E402
import flush_submissions  # noqa: E402
import merge_worker as mw  # noqa: E402
import sweep_paper_gate as sweep  # noqa: E402
from a4b.server.submit import SubmitService, init_submit_queue_db  # noqa: E402
from conftest import init_git_repo as _init_repo_with_main, run_git as _git  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, SYNTH_GENE_A, patch_registry_load  # noqa: E402

ALICE = {"id": 101, "login": "alice-bio", "type": "User"}
BOB = {"id": 202, "login": "bob-bio", "type": "User"}
CAROL = {"id": 303, "login": "carol-bio", "type": "User"}
APP_BOT = {"id": gate.APP_BOT_ID, "login": gate.APP_BOT_LOGIN, "type": "Bot"}
GH_ACTIONS_BOT = {"id": gate.GITHUB_ACTIONS_BOT_ID, "login": gate.GITHUB_ACTIONS_BOT_LOGIN, "type": "Bot"}
GHOST_USER = {"id": gate.GHOST_USER_ID, "login": gate.GHOST_USER_LOGIN, "type": "User"}
QUOTE = "SYNTH_GENE_A increased synthetic fixture condition A in treated samples."

pytestmark = pytest.mark.usefixtures("no_network")


def _make_min_bundle(root: Path) -> Path:
    bundle = root / "bundle"
    (bundle / "site").mkdir(parents=True, exist_ok=True)
    (bundle / "map").mkdir(parents=True, exist_ok=True)
    (bundle / "site" / "index.html").write_text("<!doctype html><html><body>OK</body></html>\n", encoding="utf-8")
    db_path = bundle / "map" / "a4b_map.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE meta (
                schema_version TEXT NOT NULL,
                built_at TEXT NOT NULL,
                build_commit TEXT NOT NULL,
                paper_count INTEGER NOT NULL,
                claim_count INTEGER NOT NULL,
                node_count INTEGER NOT NULL,
                link_count INTEGER NOT NULL,
                edge_count INTEGER NOT NULL,
                single_claim_link_count INTEGER NOT NULL,
                method_performance_claim_count INTEGER NOT NULL,
                open_targets_row_count INTEGER NOT NULL,
                license TEXT NOT NULL
            );
            CREATE TABLE claims (
                claim_id TEXT PRIMARY KEY,
                paper_id TEXT NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT INTO meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("0.1", "2026-12-10T00:00:00Z", "aaaaaaa", 1, 1, 2, 1, 0, 1, 0, 0, "CC BY 4.0"),
        )
        conn.commit()
    finally:
        conn.close()
    return bundle


def _paper_files(
    pmcid: str,
    contributor: str,
    *,
    pmid: str,
    doi: str,
    with_data: bool = False,
    data_contributor: str | None = None,
    data_contributor_id: int | None = None,
) -> dict[str, str]:
    paper_doc = {
        "schema_version": "0.4",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "paper_id": pmcid,
        "kind": "research",
        "pmcid": pmcid,
        "pmid": pmid,
        "doi": doi,
        "title": f"Synthetic paper {pmcid}",
        "year": 2026,
        "journal": "Synthetic Biology Journal",
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": False,
        "provenance": {
            "contributor": contributor,
            "agent": "test-client",
            "model": "test-model",
        },
    }
    exp_doc = {
        "schema_version": "0.4",
        "paper_id": pmcid,
        "models": [],
        "contexts": [
            {
                "context_id": "ctx1",
                "taxon": "NCBITaxon:9606",
                "anatomy": [{"kind": "anatomy", "id": "UBERON:0002107", "label": "liver"}],
                "cell_type": [],
                "model_system": "human_in_vivo",
                "sex": "not_reported",
                "age_or_stage": "not_reported",
            }
        ],
        "experiments": [
            {
                "experiment_id": "exp1",
                "locator": "Figure 1",
                "assay": "UNRESOLVED:SYNTH_ASSAY",
                "design": "controlled_laboratory_experiment",
                "context_id": "ctx1",
                "reported_n": "not_reported",
                "reported_unit": "not_reported",
                "data_availability": {"kind": "not_deposited", "accession_or_file": None},
            }
        ],
    }
    claims_doc = {
        "schema_version": "0.4",
        "paper_id": pmcid,
        "claims": [
            {
                "claim_id": f"{pmcid}.c01",
                "claim_kind": "biological",
                "subject": {"kind": "gene", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"},
                "predicate": "increases",
                "object": {"kind": "disease", "id": SYNTH_DISEASE, "label": "synthetic fixture condition A"},
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": "control group"}},
                "context_id": "ctx1",
                "significance": "significant",
                "claim_type": "qualitative_result",
                "asserted_strength": "causal",
                "author_certainty": "demonstrated",
                "backed_by": ["exp1"],
                "rests_on": "text",
                "locator": {"section": "Results", "quote": QUOTE},
            }
        ],
        "citations": [],
    }
    files = {
        "paper.yaml": yaml.safe_dump(paper_doc, sort_keys=False),
        "experiments.yaml": yaml.safe_dump(exp_doc, sort_keys=False),
        "claims.yaml": yaml.safe_dump(claims_doc, sort_keys=False),
    }
    if with_data:
        prov: dict[str, Any] = {
            "contributor": data_contributor or contributor,
            "agent": "test-client",
            "model": "test-model",
        }
        if data_contributor_id is not None:
            prov["contributor_id"] = data_contributor_id
        data_doc = {
            "schema_version": "0.4",
            "paper_id": pmcid,
            "datasets": [],
            "provenance": prov,
        }
        files["data.yaml"] = yaml.safe_dump(data_doc, sort_keys=False)
    return files


def _setup_origin_and_checkout(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    _git(origin, "config", "user.name", "Test Bot")
    _git(origin, "config", "user.email", "user@example.org")
    checkout = tmp_path / "checkout"
    _init_repo_with_main(checkout)
    _git(checkout, "remote", "add", "origin", str(origin))
    _git(checkout, "push", "-q", "origin", "main")
    _git(checkout, "fetch", "-q", "origin")
    return origin, checkout


def _push_branch_commit(
    tmp_path: Path,
    origin: Path,
    base_sha: str,
    branch_name: str,
    files: dict[str, bytes | str],
    message: str,
    *,
    tag: str = "push",
    pr_number: int | None = None,
) -> tuple[str, dict[str, str]]:
    work = tmp_path / f"push_{tag}_{abs(hash(branch_name))}"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    _git(work, "config", "user.name", "Test User")
    _git(work, "config", "user.email", "user@example.org")
    _git(work, "checkout", "-q", "-b", branch_name, base_sha)
    for rel, content in files.items():
        raw = content.encode("utf-8") if isinstance(content, str) else content
        p = work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)
    _git(work, "add", "-A")
    subprocess.run(
        ["git", "-C", str(work), "commit", "-q", "-F", "-"],
        input=message.encode("utf-8"),
        check=True,
    )
    head_sha = _git(work, "rev-parse", "HEAD").strip()
    _git(work, "push", "-q", "origin", f"{head_sha}:refs/heads/{branch_name}")
    if pr_number is not None:
        _git(work, "push", "-q", "-f", "origin", f"{head_sha}:refs/pull/{pr_number}/head")
    blob_shas = {
        rel: _git(work, "rev-parse", f"{head_sha}:{rel}").strip()
        for rel in files
    }
    return head_sha, blob_shas


def _zip_verdict(payload: dict[str, Any]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("verdict.json", json.dumps(payload))
    return buf.getvalue()


class _SubmitWiringAPI(gate.GitHubAPI):
    """Git-backed fake GitHub API supporting submit-batch PRs, Design B `-pm-` PRs, users, reviews, and worker actions."""

    def __init__(
        self,
        repo_name: str,
        origin: Path,
        checkout: Path,
        *,
        prs: dict[int, dict[str, Any]] | None = None,
        files_by_pr: dict[int, list[dict[str, Any]]] | None = None,
        users: dict[int, dict[str, Any] | int] | None = None,
    ) -> None:
        super().__init__(repo_name, token="ghs_test_wiring_token")
        self.origin = origin
        self.checkout = checkout
        self.prs: dict[int, dict[str, Any]] = {k: dict(v) for k, v in (prs or {}).items()}
        self.files_by_pr: dict[int, list[dict[str, Any]]] = {k: list(v) for k, v in (files_by_pr or {}).items()}
        self.users: dict[int, dict[str, Any] | int] = dict(users or {
            ALICE["id"]: dict(ALICE),
            BOB["id"]: dict(BOB),
            CAROL["id"]: dict(CAROL),
        })
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.labels: dict[int, set[str]] = {
            num: {lb["name"] for lb in (p.get("labels") or []) if isinstance(lb, dict) and lb.get("name")}
            for num, p in self.prs.items()
        }
        self.commit_pulls: dict[str, list[dict[str, Any]]] = {}
        self.reviews_by_pr: dict[int, list[dict[str, Any]]] = {}
        self.workflow_runs: list[dict[str, Any]] = []
        self.artifacts_by_run: dict[int, list[dict[str, Any]]] = {}
        self.artifact_zips: dict[int, bytes] = {}
        self.next_pr_num = max(self.prs, default=100) + 1
        self.next_comment_id = 1
        self.closed_prs: list[int] = []
        self.deleted_branches: list[str] = []
        self.merged_calls: list[tuple[int, str, str, str]] = []
        self.pages_dispatches: list[str] = []
        self.tv_dispatches: list[tuple[str, dict[str, Any] | None]] = []
        self.gate_dispatches: list[tuple[int, str, str, int | None]] = []

    def get_user(self, user_id: int) -> dict[str, Any]:
        entry = self.users.get(int(user_id))
        if entry is None:
            raise gate.GitHubHTTPError(404, "Not Found")
        if isinstance(entry, int):
            raise gate.GitHubHTTPError(entry, f"HTTP {entry}")
        return dict(entry)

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
        return pr

    def list_open_prs(self, *, base: str = "main", max_pages: int = 10) -> list[dict[str, Any]]:
        return [
            self.get_pr(num)
            for num, p in sorted(self.prs.items())
            if p.get("state") == "open" and (p.get("base") or {}).get("ref") == base
        ]

    def list_pr_files(self, pr_number: int) -> list[dict[str, Any]]:
        return [dict(f) for f in self.files_by_pr.get(pr_number, [])]

    def get_ref(self, ref: str = "heads/main") -> dict[str, Any]:
        return {"object": {"sha": _git(self.origin, "rev-parse", f"refs/{ref}").strip()}}

    def get_commit_files(self, commit_sha: str) -> list[dict[str, Any]]:
        raw = _git(self.origin, "diff-tree", "--no-commit-id", "--name-only", "-r", "-m", "--first-parent", commit_sha)
        return [{"filename": line} for line in raw.splitlines() if line.strip()]

    def get_commit(self, commit_sha: str) -> dict[str, Any]:
        parents_raw = _git(self.origin, "rev-list", "--no-walk", "--parents", commit_sha).split()[1:]
        return {
            "sha": commit_sha,
            "files": self.get_commit_files(commit_sha),
            "parents": [{"sha": p} for p in parents_raw],
        }

    def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
        return list(self.commit_pulls.get(commit_sha, []))

    def list_pr_reviews(self, pr_number: int, max_pages: int = 10) -> list[dict[str, Any]]:
        return list(self.reviews_by_pr.get(pr_number, []))

    def list_comments(self, pr_number: int) -> list[dict[str, Any]]:
        return list(self.comments.get(pr_number, []))

    def list_issue_comments(self, pr_number: int, max_comments: int | None = None) -> list[dict[str, Any]]:
        return self.list_comments(pr_number)

    def get_comment(self, comment_id: int) -> dict[str, Any]:
        for plist in self.comments.values():
            for c in plist:
                if c.get("id") == comment_id:
                    return dict(c)
        raise gate.GitHubHTTPError(404, "Not Found")

    def post_comment(self, pr_number: int, body: str) -> dict[str, Any]:
        cid = self.next_comment_id
        self.next_comment_id += 1
        c = {
            "id": cid,
            "user": dict(GH_ACTIONS_BOT),
            "body": body,
            "created_at": "2026-12-14T00:00:00Z",
            "updated_at": "2026-12-14T00:00:00Z",
        }
        self.comments.setdefault(pr_number, []).append(c)
        return c

    def upsert_sticky_comment(self, pr_number: int, body: str, *, marker: str = gate.STICKY_MARKER) -> dict[str, Any]:
        for c in self.comments.get(pr_number, []):
            if marker in (c.get("body") or ""):
                c["body"] = body
                c["updated_at"] = "2026-12-14T00:01:00Z"
                return c
        return self.post_comment(pr_number, body)

    def ensure_labels(self, labels: list[dict[str, str]]) -> None:
        return None

    def list_issue_labels(self, pr_number: int) -> list[str]:
        return sorted(self.labels.get(pr_number, set()))

    def add_labels(self, pr_number: int, names: list[str]) -> None:
        s = self.labels.setdefault(pr_number, set())
        s.update(names)
        if pr_number in self.prs:
            self.prs[pr_number]["labels"] = [{"name": n} for n in sorted(s)]

    def remove_label(self, pr_number: int, name: str) -> None:
        s = self.labels.setdefault(pr_number, set())
        s.discard(name)
        if pr_number in self.prs:
            self.prs[pr_number]["labels"] = [{"name": n} for n in sorted(s)]

    def create_comment(self, pr_number: int, body: str) -> dict[str, Any]:
        return self.post_comment(pr_number, body)

    def update_comment(self, comment_id: int, body: str) -> dict[str, Any]:
        for plist in self.comments.values():
            for c in plist:
                if c["id"] == comment_id:
                    c["body"] = body
                    c["updated_at"] = "2026-12-14T00:02:00Z"
                    return dict(c)
        raise gate.GateError(f"comment {comment_id} not found")

    def find_open_pr(self, branch: str, *, base: str = "main") -> dict[str, Any] | None:
        for pr in self.prs.values():
            if (
                pr.get("state") == "open"
                and (pr.get("base") or {}).get("ref") == base
                and (pr.get("head") or {}).get("ref") == branch
            ):
                return dict(pr)
        return None

    def set_verdict_labels(
        self,
        pr_number: int,
        verdict: str,
        *,
        is_checked: bool = True,
        extra_labels: list[str] | None = None,
    ) -> None:
        managed = {"checked", "needs-owner", "gate-failed", "partial-merge"}
        cur = self.labels.setdefault(pr_number, set())
        cur.difference_update(managed)
        if is_checked:
            cur.add("checked")
        if verdict in ("flag", "partial_merge"):
            cur.add("needs-owner")
        if verdict == "fail":
            cur.add("gate-failed")
        if verdict == "partial_merge":
            cur.add("partial-merge")
        if extra_labels:
            cur.update(extra_labels)
        self.prs[pr_number]["labels"] = [{"name": n} for n in sorted(cur)]

    def close_pr(self, pr_number: int) -> dict[str, Any]:
        if pr_number in self.prs:
            self.prs[pr_number]["state"] = "closed"
        self.closed_prs.append(pr_number)
        return dict(self.prs.get(pr_number, {}))

    def delete_branch(self, branch_name: str) -> None:
        self.deleted_branches.append(branch_name)
        subprocess.run(
            ["git", "-C", str(self.origin), "branch", "-D", branch_name],
            capture_output=True,
            check=False,
        )

    def create_pr(self, branch: str, title: str, body: str, *, base: str = "main") -> dict[str, Any]:
        num = self.next_pr_num
        while num in self.prs:
            num += 1
        self.next_pr_num = num + 1
        head_sha = _git(self.origin, "rev-parse", f"refs/heads/{branch}").strip()
        raw_files = _git(
            self.origin,
            "diff",
            "--name-only",
            "refs/heads/main",
            head_sha,
        )
        bot_files = []
        for line in raw_files.splitlines():
            rel = line.strip()
            if rel:
                sha = _git(self.origin, "rev-parse", f"{head_sha}:{rel}").strip()
                bot_files.append({"filename": rel, "status": "added", "sha": sha})
        pr = {
            "number": num,
            "state": "open",
            "draft": False,
            "merged": False,
            "base": {"ref": base},
            "head": {"ref": branch, "sha": head_sha, "repo": {"full_name": self.repo}},
            "user": dict(APP_BOT),
            "commits": 1,
            "changed_files": len(bot_files),
            "title": title,
            "body": body,
            "labels": [],
        }
        self.prs[num] = pr
        self.files_by_pr[num] = bot_files
        _git(self.origin, "update-ref", f"refs/pull/{num}/head", head_sha)
        return dict(pr)

    def merge_pr(
        self,
        pr_number: int,
        expected_sha: str,
        commit_title: str,
        commit_message: str,
        *,
        merge_method: str = "squash",
    ) -> dict[str, Any]:
        assert merge_method == "squash"
        pr = self.prs[pr_number]
        head_sha = (pr.get("head") or {}).get("sha")
        assert head_sha == expected_sha
        main_sha = _git(self.origin, "rev-parse", "refs/heads/main").strip()
        tree_sha = _git(self.origin, "rev-parse", f"{head_sha}^{{tree}}").strip()
        full_msg = f"{commit_title}\n\n{commit_message}".strip()
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(self.origin),
                "-c",
                "user.name=Test Bot",
                "-c",
                "user.email=user@example.org",
                "commit-tree",
                tree_sha,
                "-p",
                main_sha,
                "-F",
                "-",
            ],
            input=full_msg.encode("utf-8"),
            env={
                **os.environ,
                "GIT_AUTHOR_NAME": "Test Bot",
                "GIT_AUTHOR_EMAIL": "user@example.org",
                "GIT_COMMITTER_NAME": "Test Bot",
                "GIT_COMMITTER_EMAIL": "user@example.org",
            },
            capture_output=True,
            check=True,
        )
        new_main = proc.stdout.decode("ascii").strip()
        _git(self.origin, "update-ref", "refs/heads/main", new_main, main_sha)
        pr["state"] = "closed"
        pr["merged"] = True
        pr["merged_at"] = "2026-12-14T00:05:00Z"
        pr["merge_commit_sha"] = new_main
        pr["merged_by"] = dict(APP_BOT)
        self.commit_pulls.setdefault(new_main, []).append(dict(pr))
        self.merged_calls.append((pr_number, expected_sha, commit_title, commit_message))
        return {"merged": True, "sha": new_main, "message": "Pull Request successfully merged"}

    def list_workflow_runs_query(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        return list(self.workflow_runs)

    def list_active_workflow_runs(self, max_pages: int = 5) -> list[dict[str, Any]]:
        return []

    def list_dispatch_workflow_runs(self, since: Any = None, max_pages: int = 5) -> list[dict[str, Any]]:
        return []

    def list_run_artifacts(self, run_id: int) -> list[dict[str, Any]]:
        return list(self.artifacts_by_run.get(run_id, []))

    def download_artifact_zip(self, artifact_id: int) -> bytes:
        return self.artifact_zips[artifact_id]

    def dispatch_paper_gate(self, pr_number: int, head_sha: str, body_hash: str, *, author_key: str | None = None) -> None:
        self.gate_dispatches.append((pr_number, head_sha, body_hash, author_key))

    def dispatch_pages(self, ref: str = "main") -> None:
        self.pages_dispatches.append(ref)

    def dispatch_trusted_verifications(self, ref: str = "main", inputs: dict[str, Any] | None = None) -> None:
        self.tv_dispatches.append((ref, inputs))

    def has_open_pull_request_runs(self, head_sha: str) -> bool:
        return False

    def list_recent_sweep_runs(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        return []

    def rate_limit_remaining(self) -> int:
        return 5000


def _fake_stage_ok(
    _repo_root: Path,
    _cls: gate.FileClassification,
    raw_blobs: dict[str, bytes],
) -> tuple[dict[str, Any], list[str]]:
    docs: dict[str, Any] = {}
    for name in gate.ENTRY_FILES:
        if name in raw_blobs:
            docs[name[:-5]] = yaml.safe_load(raw_blobs[name].decode("utf-8"))
    if "data.yaml" in raw_blobs:
        docs["data"] = yaml.safe_load(raw_blobs["data.yaml"].decode("utf-8"))
    return {"docs": docs}, []


def test_submit_batch_pr_classifier_preflight_sweep_and_workflow(tmp_path: Path) -> None:
    repo = "Harlan144/Agents4Bio"
    base_pr = {
        "number": 10,
        "state": "open",
        "draft": False,
        "user": dict(APP_BOT),
        "base": {"ref": "main"},
        "head": {"ref": "bot/batch-merge-submit-deadbeef001", "sha": "a" * 40, "repo": {"full_name": repo}},
    }
    assert gate.is_submit_batch_pr(base_pr, repo) is True
    assert gate.is_batch_merge_bot_pr(base_pr, repo) is False

    # Child partial-merge PRs use `-pm-` and remain Design B bot PRs, NOT incoming submit batches
    pm_child = {
        **base_pr,
        "head": {"ref": "bot/batch-merge-submit-deadbeef001-pm-10-1234", "sha": "a" * 40, "repo": {"full_name": repo}},
    }
    assert gate.is_submit_batch_pr(pm_child, repo) is False
    assert gate.is_batch_merge_bot_pr(pm_child, repo) is True

    design_b = {
        **base_pr,
        "head": {"ref": "bot/batch-merge-db999", "sha": "a" * 40, "repo": {"full_name": repo}},
    }
    assert gate.is_submit_batch_pr(design_b, repo) is False
    assert gate.is_batch_merge_bot_pr(design_b, repo) is True

    fork_pr = {
        **base_pr,
        "head": {"ref": "bot/batch-merge-submit-deadbeef001", "sha": "a" * 40, "repo": {"full_name": "alice-bio/Agents4Bio"}},
    }
    assert gate.is_submit_batch_pr(fork_pr, repo) is False
    wrong_user_type = {**base_pr, "user": {"id": gate.APP_BOT_ID, "login": gate.APP_BOT_LOGIN, "type": "User"}}
    assert gate.is_submit_batch_pr(wrong_user_type, repo) is False
    wrong_user_id = {**base_pr, "user": dict(ALICE)}
    assert gate.is_submit_batch_pr(wrong_user_id, repo) is False
    wrong_bot_id = {**base_pr, "user": {"id": ALICE["id"], "login": gate.APP_BOT_LOGIN, "type": "Bot"}}
    assert gate.is_submit_batch_pr(wrong_bot_id, repo) is False
    bad_batch_id = {
        **base_pr,
        "head": {"ref": "bot/batch-merge-submit-bad!id", "sha": "a" * 40, "repo": {"full_name": repo}},
    }
    assert gate.is_submit_batch_pr(bad_batch_id, repo) is False

    # Preflight blocks a4b-approve issue_comment on submit-batch PRs (even with valid SHA & owner comment)
    # while the same comment admits a human PR (positive control against p01_preflight_admits_submit)
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    human_pr = {
        "number": 13,
        "state": "open",
        "draft": False,
        "user": dict(ALICE),
        "base": {"ref": "main"},
        "head": {"ref": "alice-paper", "sha": "b" * 40, "repo": {"full_name": "alice-bio/Agents4Bio"}},
    }
    api = _SubmitWiringAPI(repo, origin, checkout, prs={10: base_pr, 13: human_pr})
    approve_submit = {
        "id": 99,
        "body": f"a4b-approve {'a' * 40}",
        "user": {"login": "Harlan144", "type": "User"},
        "author_association": "OWNER",
        "created_at": "2026-12-14T00:00:00Z",
        "updated_at": "2026-12-14T00:00:00Z",
    }
    approve_human = {
        "id": 100,
        "body": f"a4b-approve {'b' * 40}",
        "user": {"login": "Harlan144", "type": "User"},
        "author_association": "OWNER",
        "created_at": "2026-12-14T00:00:00Z",
        "updated_at": "2026-12-14T00:00:00Z",
    }
    api.comments[10] = [approve_submit]
    api.comments[13] = [approve_human]
    assert gate.run_preflight(
        api,
        10,
        99,
        owner_login="Harlan144",
        event_payload={"comment": dict(approve_submit), "issue": {"number": 10, "pull_request": {"url": "..."}}},
    ) is False
    assert gate.run_preflight(
        api,
        13,
        100,
        owner_login="Harlan144",
        event_payload={"comment": dict(approve_human), "issue": {"number": 13, "pull_request": {"url": "..."}}},
    ) is True

    # sweep_paper_gate admits incoming submit-batch PR under id-368426817 while skipping Design B / -pm-
    assert sweep._is_submit_batch_pr(base_pr, repo) is True
    assert sweep._is_submit_batch_pr(pm_child, repo) is False
    assert sweep._is_submit_batch_pr(fork_pr, repo) is False
    assert sweep._is_submit_batch_pr(wrong_bot_id, repo) is False
    assert sweep._is_submit_batch_pr(wrong_user_type, repo) is False
    sweep_prs = [
        dict(base_pr, number=10, updated_at="2026-12-14T00:00:00Z", labels=[]),
        dict(pm_child, number=11, updated_at="2026-12-14T00:00:00Z", labels=[]),
        dict(design_b, number=12, updated_at="2026-12-14T00:00:00Z", labels=[]),
    ]
    s_api = _SubmitWiringAPI(repo, origin, checkout, prs={p["number"]: p for p in sweep_prs})
    res = sweep.run_sweep(s_api, prs=sweep_prs)
    assert [d[0] for d in s_api.gate_dispatches] == [10]
    assert len(res["dispatched"]) == 1
    assert res["dispatched"][0]["pr_number"] == 10
    assert res["dispatched"][0]["head_sha"] == "a" * 40
    assert res["dispatched"][0]["author_key"] == f"id-{gate.APP_BOT_ID}"

    # paper_gate.yml keeps pushbound skipping bots, relaxes gate only for same-repo APP_BOT submit batches without -pm-
    wf_text = (REPO_ROOT / ".github" / "workflows" / "paper_gate.yml").read_text(encoding="utf-8")
    wf = yaml.safe_load(wf_text)
    pushbound_if = wf["jobs"]["pushbound"]["if"]
    gate_if = wf["jobs"]["gate"]["if"]
    assert "github.event.sender.type != 'Bot'" in pushbound_if
    assert re.search(
        r"\|\|\s*\(github\.event\.pull_request\.head\.repo\.full_name\s*==\s*github\.repository\s*&&\s*"
        r"startsWith\(github\.event\.pull_request\.head\.ref,\s*'bot/batch-merge-submit-'\)\s*&&\s*"
        r"!contains\(github\.event\.pull_request\.head\.ref,\s*'-pm-'\)\s*&&\s*"
        rf"github\.event\.pull_request\.user\.id\s*==\s*{gate.APP_BOT_ID}\s*&&\s*"
        r"github\.event\.pull_request\.user\.type\s*==\s*'Bot'\)",
        gate_if,
    ) is not None


def test_check_submit_batch_multi_contributor_boundary_and_rejections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_registry_load(monkeypatch)
    monkeypatch.setattr(gate, "BATCH_MAX_PAPERS", 25)
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()
    (checkout / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "scripts" / "_paper_gate", checkout / "scripts" / "_paper_gate")
    shutil.copy2(REPO_ROOT / "scripts" / "check_path_leaks.py", checkout / "scripts" / "check_path_leaks.py")

    # 1. Valid multi-contributor submit batch: Alice (new) + Bob (new_with_data)
    pm1, pm2 = "PMC9500001", "PMC9500002"
    f1_dir = f"papers/{pm1[:7]}/{pm1}"
    f2_dir = f"papers/{pm2[:7]}/{pm2}"
    f1 = _paper_files(pm1, ALICE["login"], pmid="39500001", doi="10.1234/9501")
    f2 = _paper_files(pm2, BOB["login"], pmid="39500002", doi="10.1234/9502", with_data=True, data_contributor_id=BOB["id"])
    msg_ok = gate.format_submit_batch_attribution_trailers("batchok1", [(f1_dir, ALICE["id"]), (f2_dir, BOB["id"])])
    head_ok, shas_ok = _push_branch_commit(
        tmp_path,
        origin,
        base_sha,
        "bot/batch-merge-submit-batchok1",
        {**{f"{f1_dir}/{k}": v for k, v in f1.items()}, **{f"{f2_dir}/{k}": v for k, v in f2.items()}},
        f"Add submit batch batchok1 (2 papers)\n\n{msg_ok}",
        tag="ok2",
        pr_number=200,
    )
    pr_ok = {
        "number": 200,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"ref": "bot/batch-merge-submit-batchok1", "sha": head_ok, "repo": {"full_name": "Harlan144/Agents4Bio"}},
        "user": dict(APP_BOT),
        "commits": 1,
        "changed_files": len(shas_ok),
        "body": f"Papers: {pm1}, {pm2}\nBlocked: none\n",
    }
    api_ok = _SubmitWiringAPI(
        "Harlan144/Agents4Bio",
        origin,
        checkout,
        prs={200: pr_ok},
        files_by_pr={200: [{"filename": rel, "status": "added", "sha": shas_ok[rel]} for rel in sorted(shas_ok)]},
    )
    chk_ok = gate.run_check(
        api_ok,
        checkout,
        200,
        "pull_request_target",
        expected_sha=head_ok,
        remote_url=str(origin),
        allow_local_remote=True,
        stage_runner=_fake_stage_ok,
    )
    assert chk_ok is not None
    assert chk_ok["verdict"] == "merge"
    sum_ok = json.loads(base64.b64decode(chk_ok["summary_b64"]).decode("utf-8"))
    assert [r["kind"] for r in sum_ok["results"]] == ["new", "new_with_data"]

    # 2. Boundary: 25 papers passes; 26 papers rejected
    files_25: dict[str, str] = {}
    pairs_25: list[tuple[str, int]] = []
    for idx in range(25):
        pm = f"PMC951{idx:04d}"
        folder = f"papers/{pm[:7]}/{pm}"
        who = ALICE if idx % 2 == 0 else BOB
        for k, v in _paper_files(pm, who["login"], pmid=f"3951{idx:04d}", doi=f"10.1234/951{idx}").items():
            files_25[f"{folder}/{k}"] = v
        pairs_25.append((folder, who["id"]))
    msg_25 = gate.format_submit_batch_attribution_trailers("batch25cap", pairs_25)
    head_25, shas_25 = _push_branch_commit(
        tmp_path, origin, base_sha, "bot/batch-merge-submit-batch25cap", files_25, f"Add 25\n\n{msg_25}", tag="cap25", pr_number=201
    )
    pr_25 = {
        **pr_ok,
        "number": 201,
        "head": {"ref": "bot/batch-merge-submit-batch25cap", "sha": head_25, "repo": {"full_name": "Harlan144/Agents4Bio"}},
        "changed_files": len(shas_25),
        "body": f"Papers: {', '.join(f'PMC951{i:04d}' for i in range(25))}\nBlocked: none\n",
    }
    api_25 = _SubmitWiringAPI(
        "Harlan144/Agents4Bio",
        origin,
        checkout,
        prs={201: pr_25},
        files_by_pr={201: [{"filename": rel, "status": "added", "sha": shas_25[rel]} for rel in sorted(shas_25)]},
    )
    chk_25 = gate.run_check(
        api_25, checkout, 201, "pull_request_target", expected_sha=head_25,
        remote_url=str(origin), allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert chk_25 is not None and chk_25["verdict"] == "merge"

    # 26 papers hits cap (both trailer formatter and check.py enforce max 25)
    pm26 = "PMC9510025"
    folder26 = f"papers/{pm26[:7]}/{pm26}"
    files_26 = {**files_25, **{f"{folder26}/{k}": v for k, v in _paper_files(pm26, ALICE["login"], pmid="39510025", doi="10.1234/95125").items()}}
    pairs_26 = pairs_25 + [(folder26, ALICE["id"])]
    with pytest.raises(gate.GateError):
        gate.format_submit_batch_attribution_trailers("batch26cap", pairs_26)
    msg_26 = msg_25.replace("batch25cap", "batch26cap") + f"\nA4B-Submit-Paper: {folder26} {ALICE['id']}\n"
    head_26, shas_26 = _push_branch_commit(
        tmp_path, origin, base_sha, "bot/batch-merge-submit-batch26cap", files_26, f"Add 26\n\n{msg_26}", tag="cap26", pr_number=202
    )
    pr_26 = {
        **pr_ok,
        "number": 202,
        "head": {"ref": "bot/batch-merge-submit-batch26cap", "sha": head_26, "repo": {"full_name": "Harlan144/Agents4Bio"}},
        "changed_files": len(shas_26),
        "body": f"Papers: {', '.join(f'PMC951{i:04d}' for i in range(26))}\nBlocked: none\n",
    }
    api_26 = _SubmitWiringAPI(
        "Harlan144/Agents4Bio",
        origin,
        checkout,
        prs={202: pr_26},
        files_by_pr={202: [{"filename": rel, "status": "added", "sha": shas_26[rel]} for rel in sorted(shas_26)]},
    )
    chk_26 = gate.run_check(
        api_26, checkout, 202, "pull_request_target", expected_sha=head_26,
        remote_url=str(origin), allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert chk_26 is not None and chk_26["verdict"] in ("fail", "flag")
    sum_26 = json.loads(base64.b64decode(chk_26["summary_b64"]).decode("utf-8"))
    assert any("25-folder batch limit" in str(r) for r in sum_26.get("reasons", []))

    # 3. Failure/flag modes on submit-batch PRs:
    # (a) Mismatched contributor login in paper.yaml vs GET /user/{uid}
    pm_bad_login = "PMC9500003"
    f3_dir = f"papers/{pm_bad_login[:7]}/{pm_bad_login}"
    f3 = _paper_files(pm_bad_login, BOB["login"], pmid="39500003", doi="10.1234/9503")
    msg_3 = gate.format_submit_batch_attribution_trailers("batchbadlog", [(f3_dir, ALICE["id"])])
    head_3, shas_3 = _push_branch_commit(
        tmp_path, origin, base_sha, "bot/batch-merge-submit-batchbadlog",
        {f"{f3_dir}/{k}": v for k, v in f3.items()}, f"Bad login\n\n{msg_3}", tag="badlog", pr_number=203
    )
    pr_3 = {**pr_ok, "number": 203, "head": {"ref": "bot/batch-merge-submit-batchbadlog", "sha": head_3, "repo": {"full_name": "Harlan144/Agents4Bio"}}, "changed_files": len(shas_3)}
    api_3 = _SubmitWiringAPI("Harlan144/Agents4Bio", origin, checkout, prs={203: pr_3}, files_by_pr={203: [{"filename": r, "status": "added", "sha": shas_3[r]} for r in sorted(shas_3)]})
    chk_3 = gate.run_check(api_3, checkout, 203, "pull_request_target", expected_sha=head_3, remote_url=str(origin), allow_local_remote=True, stage_runner=_fake_stage_ok)
    assert chk_3 is not None and chk_3["verdict"] == "fail"

    # (b) Mismatched data.yaml contributor vs folder uid
    pm_bad_data = "PMC9500004"
    f4_dir = f"papers/{pm_bad_data[:7]}/{pm_bad_data}"
    f4 = _paper_files(pm_bad_data, ALICE["login"], pmid="39500004", doi="10.1234/9504", with_data=True, data_contributor=BOB["login"], data_contributor_id=BOB["id"])
    msg_4 = gate.format_submit_batch_attribution_trailers("batchbaddata", [(f4_dir, ALICE["id"])])
    head_4, shas_4 = _push_branch_commit(
        tmp_path, origin, base_sha, "bot/batch-merge-submit-batchbaddata",
        {f"{f4_dir}/{k}": v for k, v in f4.items()}, f"Bad data\n\n{msg_4}", tag="baddata", pr_number=204
    )
    pr_4 = {**pr_ok, "number": 204, "head": {"ref": "bot/batch-merge-submit-batchbaddata", "sha": head_4, "repo": {"full_name": "Harlan144/Agents4Bio"}}, "changed_files": len(shas_4)}
    api_4 = _SubmitWiringAPI("Harlan144/Agents4Bio", origin, checkout, prs={204: pr_4}, files_by_pr={204: [{"filename": r, "status": "added", "sha": shas_4[r]} for r in sorted(shas_4)]})
    chk_4 = gate.run_check(api_4, checkout, 204, "pull_request_target", expected_sha=head_4, remote_url=str(origin), allow_local_remote=True, stage_runner=_fake_stage_ok)
    assert chk_4 is not None and chk_4["verdict"] in ("fail", "flag")

    # (c) GET /user/{uid} 404, ghost user, or bot user fails closed
    for bad_uid, user_entry, tag in (
        (999991, 404, "u404"),
        (gate.GHOST_USER_ID, dict(GHOST_USER), "ughost"),
        (gate.APP_BOT_ID, dict(APP_BOT), "ubot"),
    ):
        pm_u = f"PMC950000{5 if tag == 'u404' else (6 if tag == 'ughost' else 7)}"
        fu_dir = f"papers/{pm_u[:7]}/{pm_u}"
        login_u = user_entry["login"] if isinstance(user_entry, dict) else "unknown-user"
        fu = _paper_files(pm_u, login_u, pmid=f"395000{pm_u[-2:]}", doi=f"10.1234/{tag}")
        if bad_uid in (gate.GHOST_USER_ID, gate.APP_BOT_ID):
            with pytest.raises(gate.GateError):
                gate.format_submit_batch_attribution_trailers(f"batch{tag}", [(fu_dir, bad_uid)])
            msg_u = f"A4B-Source-Submit: batch{tag}\nA4B-Submit-Paper: {fu_dir} {bad_uid}\n"
        else:
            msg_u = gate.format_submit_batch_attribution_trailers(f"batch{tag}", [(fu_dir, bad_uid)])
        head_u, shas_u = _push_branch_commit(
            tmp_path, origin, base_sha, f"bot/batch-merge-submit-batch{tag}",
            {f"{fu_dir}/{k}": v for k, v in fu.items()}, f"Bad user {tag}\n\n{msg_u}", tag=tag, pr_number=210
        )
        pr_u = {**pr_ok, "number": 210, "head": {"ref": f"bot/batch-merge-submit-batch{tag}", "sha": head_u, "repo": {"full_name": "Harlan144/Agents4Bio"}}, "changed_files": len(shas_u)}
        api_u = _SubmitWiringAPI(
            "Harlan144/Agents4Bio", origin, checkout, prs={210: pr_u},
            files_by_pr={210: [{"filename": r, "status": "added", "sha": shas_u[r]} for r in sorted(shas_u)]},
            users={bad_uid: user_entry} if tag != "u404" else {},
        )
        chk_u = gate.run_check(api_u, checkout, 210, "pull_request_target", expected_sha=head_u, remote_url=str(origin), allow_local_remote=True, stage_runner=_fake_stage_ok)
        assert chk_u is not None and chk_u["verdict"] in ("fail", "flag")

    # (d) Tooling file or data_add alone rejected on submit-batch PR
    pm_tool = "PMC9500008"
    ft_dir = f"papers/{pm_tool[:7]}/{pm_tool}"
    ft = _paper_files(pm_tool, ALICE["login"], pmid="39500008", doi="10.1234/tool")
    msg_t = gate.format_submit_batch_attribution_trailers("batchtool", [(ft_dir, ALICE["id"])])
    head_t, shas_t = _push_branch_commit(
        tmp_path, origin, base_sha, "bot/batch-merge-submit-batchtool",
        {**{f"{ft_dir}/{k}": v for k, v in ft.items()}, "scripts/evil.py": "print('x')\n"},
        f"Tooling\n\n{msg_t}", tag="tool", pr_number=211
    )
    pr_t = {**pr_ok, "number": 211, "head": {"ref": "bot/batch-merge-submit-batchtool", "sha": head_t, "repo": {"full_name": "Harlan144/Agents4Bio"}}, "changed_files": len(shas_t)}
    api_t = _SubmitWiringAPI("Harlan144/Agents4Bio", origin, checkout, prs={211: pr_t}, files_by_pr={211: [{"filename": r, "status": "added", "sha": shas_t[r]} for r in sorted(shas_t)]})
    chk_t = gate.run_check(api_t, checkout, 211, "pull_request_target", expected_sha=head_t, remote_url=str(origin), allow_local_remote=True, stage_runner=_fake_stage_ok)
    assert chk_t is not None and chk_t["verdict"] in ("fail", "flag")

    # (e) Trailer smuggling (Design B trailers inside submit-batch PR)
    smuggle_msg = msg_3.replace("batchbadlog", "batchsmug") + f"\nA4B-Contributor-Id: {ALICE['id']}\nA4B-Source-PR: 99\n"
    head_smug, shas_smug = _push_branch_commit(
        tmp_path, origin, base_sha, "bot/batch-merge-submit-batchsmug",
        {f"{f3_dir}/{k}": v for k, v in _paper_files(pm_bad_login, ALICE["login"], pmid="39500003", doi="10.1234/smug").items()},
        f"Smuggle\n\n{smuggle_msg}", tag="smug", pr_number=212
    )
    pr_smug = {**pr_ok, "number": 212, "head": {"ref": "bot/batch-merge-submit-batchsmug", "sha": head_smug, "repo": {"full_name": "Harlan144/Agents4Bio"}}, "changed_files": len(shas_smug)}
    api_smug = _SubmitWiringAPI("Harlan144/Agents4Bio", origin, checkout, prs={212: pr_smug}, files_by_pr={212: [{"filename": r, "status": "added", "sha": shas_smug[r]} for r in sorted(shas_smug)]})
    chk_smug = gate.run_check(api_smug, checkout, 212, "pull_request_target", expected_sha=head_smug, remote_url=str(origin), allow_local_remote=True, stage_runner=_fake_stage_ok)
    assert chk_smug is not None and chk_smug["verdict"] in ("fail", "flag")

    # (f) k04: issue_comment refused on submit-batch PR in check.py
    assert gate.run_check(
        api_ok,
        checkout,
        200,
        "issue_comment",
        expected_sha=head_ok,
        comment_id=99,
        remote_url=str(origin),
        allow_local_remote=True,
        stage_runner=_fake_stage_ok,
    ) is None

    # (g) k06: submit-batch max_papers=_SUBMIT_BATCH_MAX_PAPERS (25) works even if BATCH_MAX_PAPERS is lowered
    monkeypatch.setattr(gate._check, "BATCH_MAX_PAPERS", 1)
    chk_decoupled = gate.run_check(
        api_ok,
        checkout,
        200,
        "pull_request_target",
        expected_sha=head_ok,
        remote_url=str(origin),
        allow_local_remote=True,
        stage_runner=_fake_stage_ok,
    )
    assert chk_decoupled is not None and chk_decoupled["verdict"] == "merge"
    monkeypatch.setattr(gate._check, "BATCH_MAX_PAPERS", 25)

    # (h) k05 + v01:
    # - v01: commit modifying existing experiments.yaml (`M`) while adding paper.yaml (`A`, absent on parent)
    #   must still return None from _submit_batch_touched_paper_folders.
    pm_mod = "PMC9500009"
    f_mod_dir = f"papers/{pm_mod[:7]}/{pm_mod}"
    f_mod = _paper_files(pm_mod, ALICE["login"], pmid="39500009", doi="10.1234/mod")
    seed_exp_p = checkout / f_mod_dir / "experiments.yaml"
    seed_exp_p.parent.mkdir(parents=True, exist_ok=True)
    seed_exp_p.write_text("# seed before paper.yaml\n", encoding="utf-8")
    _git(checkout, "add", f_mod_dir)
    _git(checkout, "commit", "-qm", "Seed experiments.yaml without paper.yaml for v01")
    _git(checkout, "push", "-q", "origin", "main")
    v01_parent_sha = _git(checkout, "rev-parse", "HEAD").strip()

    msg_v01 = gate.format_submit_batch_attribution_trailers("batchv01", [(f_mod_dir, ALICE["id"])])
    head_v01, _ = _push_branch_commit(
        tmp_path,
        origin,
        v01_parent_sha,
        "bot/batch-merge-submit-batchv01",
        {f"{f_mod_dir}/{k}": v for k, v in f_mod.items()},
        f"Modify seeded experiments\n\n{msg_v01}",
        tag="v01m",
        pr_number=213,
    )
    assert gate._validation._submit_batch_touched_paper_folders(origin, head_v01) is None
    with monkeypatch.context() as mp_v01:
        def _fake_git_v01(_root: Path, *args: str, **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            if "diff-tree" in args:
                payload = f"M\x00{f_mod_dir}/paper.yaml\x00A\x00{f_mod_dir}/experiments.yaml\x00".encode("utf-8")
                return subprocess.CompletedProcess(["git", *args], 0, payload, b"")
            if "ls-tree" in args:
                return subprocess.CompletedProcess(["git", *args], 0, b"", b"")
            return subprocess.CompletedProcess(["git", *args], 0, b"deadbeef\n", b"")

        mp_v01.setattr(gate._validation, "_git", _fake_git_v01)
        assert gate._validation._submit_batch_touched_paper_folders(origin, "a" * 40) is None

    # - k05: folder whose paper/experiments/claims already landed on main leaving data_add must fail ONLY on kind restriction
    pm_dadd = "PMC9500010"
    f_dadd_dir = f"papers/{pm_dadd[:7]}/{pm_dadd}"
    f_dadd_base = _paper_files(pm_dadd, ALICE["login"], pmid="39500010", doi="10.1234/dadd")
    for k, v in f_dadd_base.items():
        p = checkout / f_dadd_dir / k
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(v, encoding="utf-8")
    _git(checkout, "add", f_dadd_dir)
    _git(checkout, "commit", "-qm", "Seed existing paper for k05 data_add rejection test")
    _git(checkout, "push", "-q", "origin", "main")

    f_dadd_with_data = _paper_files(
        pm_dadd, ALICE["login"], pmid="39500010", doi="10.1234/dadd", with_data=True, data_contributor_id=ALICE["id"]
    )
    msg_dadd = gate.format_submit_batch_attribution_trailers("batchdadd", [(f_dadd_dir, ALICE["id"])])
    head_dadd, shas_dadd = _push_branch_commit(
        tmp_path,
        origin,
        base_sha,
        "bot/batch-merge-submit-batchdadd",
        {f"{f_dadd_dir}/{k}": v for k, v in f_dadd_with_data.items()},
        f"Data add via stale base\n\n{msg_dadd}",
        tag="dadd",
        pr_number=214,
    )
    pr_dadd = {
        **pr_ok,
        "number": 214,
        "head": {"ref": "bot/batch-merge-submit-batchdadd", "sha": head_dadd, "repo": {"full_name": "Harlan144/Agents4Bio"}},
        "changed_files": len(shas_dadd),
    }
    api_dadd = _SubmitWiringAPI(
        "Harlan144/Agents4Bio",
        origin,
        checkout,
        prs={214: pr_dadd},
        files_by_pr={214: [{"filename": f"{f_dadd_dir}/{k}", "status": "added", "sha": shas_dadd[f"{f_dadd_dir}/{k}"]} for k in sorted(f_dadd_with_data)]},
    )
    chk_dadd = gate.run_check(
        api_dadd,
        checkout,
        214,
        "pull_request_target",
        expected_sha=head_dadd,
        remote_url=str(origin),
        allow_local_remote=True,
        stage_runner=_fake_stage_ok,
    )
    assert chk_dadd is not None and chk_dadd["verdict"] == "fail"
    sum_dadd = json.loads(base64.b64decode(chk_dadd["summary_b64"]).decode("utf-8"))
    assert "submit batches only admit" in " ".join(sum_dadd["results"][0]["reasons"])

    # (i) v02..v06 + N7: direct verify_submit_batch_pr_commit invariant rejections
    base_submit_info = {
        "commit_msg": f"Add submit batch\n\n{msg_ok}",
        "parent_shas": [base_sha],
        "merge_base": base_sha,
        "touched_folders": {f1_dir, f2_dir},
    }
    expected_set = {f1_dir, f2_dir}
    _, _, _, errs_v02 = gate.verify_submit_batch_pr_commit(
        api_ok,
        {**pr_ok, "head": {**pr_ok["head"], "ref": "bot/batch-merge-submit-otherid"}},
        base_submit_info,
        expected_set,
        {},
    )
    assert errs_v02
    _, _, _, errs_v03_parents = gate.verify_submit_batch_pr_commit(
        api_ok, pr_ok, {**base_submit_info, "parent_shas": [base_sha, base_sha]}, expected_set, {}
    )
    assert errs_v03_parents
    _, _, _, errs_n7_empty_mb = gate.verify_submit_batch_pr_commit(
        api_ok, pr_ok, {**base_submit_info, "merge_base": ""}, expected_set, {}
    )
    assert errs_n7_empty_mb
    _, _, _, errs_v04 = gate.verify_submit_batch_pr_commit(
        api_ok, pr_ok, {**base_submit_info, "touched_folders": {f1_dir}}, expected_set, {}
    )
    assert errs_v04
    _, _, _, errs_v05 = gate.verify_submit_batch_pr_commit(
        api_ok, pr_ok, base_submit_info, {f1_dir}, {}
    )
    assert errs_v05
    api_bot_contrib = _SubmitWiringAPI(
        "Harlan144/Agents4Bio",
        origin,
        checkout,
        users={ALICE["id"]: {"id": ALICE["id"], "login": ALICE["login"], "type": "Bot"}, BOB["id"]: dict(BOB)},
    )
    _, _, f_errs_v06, errs_v06 = gate.verify_submit_batch_pr_commit(
        api_bot_contrib, pr_ok, base_submit_info, expected_set, {}
    )
    assert not errs_v06 and f1_dir in f_errs_v06


def _setup_worker_run_artifact(
    api: _SubmitWiringAPI,
    pr_number: int,
    head_sha: str,
    main_sha: str,
    chk: dict[str, Any],
    run_id: int,
    *,
    summary_override: dict[str, Any] | None = None,
) -> None:
    sum_doc = summary_override if summary_override is not None else json.loads(
        base64.b64decode(chk["summary_b64"]).decode("utf-8")
    )
    if summary_override is None:
        api.set_verdict_labels(pr_number, sum_doc["verdict"], is_checked=not bool(sum_doc.get("not_checked")))
        api.upsert_sticky_comment(
            pr_number,
            gate.render_sticky_comment(
                sum_doc["verdict"],
                "",
                head_sha,
                {
                    "mode": sum_doc.get("mode", "batch"),
                    "body_hash": sum_doc["body_hash"],
                    "pr_number": pr_number,
                    "results": sum_doc["results"],
                },
            ),
        )
    api.prs[pr_number]["labels"] = [{"name": n} for n in sorted(api.labels.get(pr_number, set()))]
    api.workflow_runs = [
        {
            "id": run_id,
            "path": ".github/workflows/paper_gate.yml",
            "event": "pull_request_target",
            "head_sha": head_sha,
            "status": "completed",
            "conclusion": "success",
            "updated_at": "2026-12-14T00:02:00Z",
            "display_title": f"Paper gate #{pr_number} {head_sha}",
        }
    ]
    api.artifacts_by_run[run_id] = [{"id": run_id + 1000, "name": "paper-gate-verdict", "expired": False}]
    api.artifact_zips[run_id + 1000] = _zip_verdict(
        {
            "schema_version": 2,
            "pr_number": pr_number,
            "checked_sha": head_sha,
            "checker_main_sha": main_sha,
            "event": "pull_request_target",
            "verdict": sum_doc["verdict"],
            "mode": sum_doc.get("mode", "batch"),
            "body_hash": sum_doc["body_hash"],
            "results": sum_doc["results"],
        }
    )


def test_merge_and_merge_worker_full_partial_and_close_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_registry_load(monkeypatch)
    monkeypatch.setattr(gate, "BATCH_MAX_PAPERS", 25)
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()
    (checkout / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "scripts" / "_paper_gate", checkout / "scripts" / "_paper_gate")
    shutil.copy2(REPO_ROOT / "scripts" / "check_path_leaks.py", checkout / "scripts" / "check_path_leaks.py")

    # 1. Full 1-paper submit-batch PR -> merge_worker squash merges preserving trailers & deletes branch
    pm1 = "PMC9520001"
    f1_dir = f"papers/{pm1[:7]}/{pm1}"
    f1 = _paper_files(pm1, ALICE["login"], pmid="39520001", doi="10.1234/9521")
    msg1 = gate.format_submit_batch_attribution_trailers("batch1p", [(f1_dir, ALICE["id"])])
    head1, shas1 = _push_branch_commit(
        tmp_path, origin, base_sha, "bot/batch-merge-submit-batch1p",
        {f"{f1_dir}/{k}": v for k, v in f1.items()}, f"Add 1p\n\n{msg1}", tag="m1p", pr_number=300
    )
    pr1 = {
        "number": 300,
        "state": "open",
        "draft": False,
        "merged": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"ref": "bot/batch-merge-submit-batch1p", "sha": head1, "repo": {"full_name": "Harlan144/Agents4Bio"}},
        "user": dict(APP_BOT),
        "commits": 1,
        "changed_files": len(shas1),
        "body": "Batch 1p",
        "labels": [],
    }
    api = _SubmitWiringAPI(
        "Harlan144/Agents4Bio", origin, checkout, prs={300: pr1},
        files_by_pr={300: [{"filename": r, "status": "added", "sha": shas1[r]} for r in sorted(shas1)]},
    )
    chk1 = gate.run_check(
        api, checkout, 300, "pull_request_target", expected_sha=head1,
        remote_url=str(origin), allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert chk1 is not None and chk1["verdict"] == "merge"
    _setup_worker_run_artifact(api, 300, head1, base_sha, chk1, 9001)

    sum1 = mw.run_merge_worker(
        api,
        repo_root=checkout,
        require_checked_label=True,
        refresh_main=True,
        remote_url=str(origin),
        allow_local_remote=True,
    )
    assert sum1["merged_count"] == 1
    assert "bot/batch-merge-submit-batch1p" in api.deleted_branches
    _git(checkout, "fetch", "-q", "origin")
    _git(checkout, "reset", "--hard", "origin/main")
    landed1_msg = _git(checkout, "log", "-1", "--format=%B", "HEAD")
    assert "A4B-Source-Submit: batch1p" in landed1_msg
    assert f"A4B-Submit-Paper: {f1_dir} {ALICE['id']}" in landed1_msg
    # Downstream attribution resolves Alice for PMC9520001 via GET /user/101
    assert gate.lookup_original_contributor_id(api, checkout, f"{f1_dir}/paper.yaml", memo={}) == ALICE["id"]

    # 2. Partial merge: pass (PMC9520011 Alice) + fail (PMC9520012 Bob invalid paper_id/bad login) -> -pm- child closes PR 301
    main2 = _git(checkout, "rev-parse", "HEAD").strip()
    pm_p1, pm_p2 = "PMC9520011", "PMC9520012"
    fp1_dir, fp2_dir = f"papers/{pm_p1[:7]}/{pm_p1}", f"papers/{pm_p2[:7]}/{pm_p2}"
    fp1 = _paper_files(pm_p1, ALICE["login"], pmid="39520011", doi="10.1234/p11")
    fp2 = _paper_files(pm_p2, CAROL["login"], pmid="39520012", doi="10.1234/p12")  # mismatch vs BOB id 202
    msg_part = gate.format_submit_batch_attribution_trailers("batchpart1", [(fp1_dir, ALICE["id"]), (fp2_dir, BOB["id"])])
    head2, shas2 = _push_branch_commit(
        tmp_path, origin, main2, "bot/batch-merge-submit-batchpart1",
        {**{f"{fp1_dir}/{k}": v for k, v in fp1.items()}, **{f"{fp2_dir}/{k}": v for k, v in fp2.items()}},
        f"Part batch\n\n{msg_part}", tag="part1", pr_number=301
    )
    pr2 = {
        "number": 301,
        "state": "open",
        "draft": False,
        "merged": False,
        "base": {"ref": "main", "sha": main2},
        "head": {"ref": "bot/batch-merge-submit-batchpart1", "sha": head2, "repo": {"full_name": "Harlan144/Agents4Bio"}},
        "user": dict(APP_BOT),
        "commits": 1,
        "changed_files": len(shas2),
        "body": f"Papers: {pm_p1}, {pm_p2}\nBlocked: none\n",
        "labels": [],
    }
    api.prs[301] = pr2
    api.files_by_pr[301] = [{"filename": r, "status": "added", "sha": shas2[r]} for r in sorted(shas2)]
    chk2 = gate.run_check(
        api, checkout, 301, "pull_request_target", expected_sha=head2,
        remote_url=str(origin), allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert chk2 is not None and chk2["verdict"] == "partial_merge"
    _setup_worker_run_artifact(api, 301, head2, main2, chk2, 9002)

    sum2 = mw.run_merge_worker(
        api,
        repo_root=checkout,
        require_checked_label=True,
        refresh_main=True,
        remote_url=str(origin),
        allow_local_remote=True,
    )
    assert sum2["merged_count"] == 1
    assert sum2["merged"][0]["merged_pmcids"] == [pm_p1]
    assert 301 in api.closed_prs
    assert "bot/batch-merge-submit-batchpart1" in api.deleted_branches
    _git(checkout, "fetch", "-q", "origin")
    _git(checkout, "reset", "--hard", "origin/main")
    landed2_msg = _git(checkout, "log", "-1", "--format=%B", "HEAD")
    assert "A4B-Source-Submit: batchpart1" in landed2_msg
    assert f"A4B-Submit-Paper: {fp1_dir} {ALICE['id']}" in landed2_msg
    assert fp2_dir not in landed2_msg

    # 3. Partial merge keeping PR open when `not_checked` remains alongside `pass` and `fail`
    main3 = _git(checkout, "rev-parse", "HEAD").strip()
    pm_k1, pm_k2, pm_k3 = "PMC9520021", "PMC9520022", "PMC9520023"
    fk1_dir, fk2_dir, fk3_dir = (
        f"papers/{pm_k1[:7]}/{pm_k1}",
        f"papers/{pm_k2[:7]}/{pm_k2}",
        f"papers/{pm_k3[:7]}/{pm_k3}",
    )
    fk1 = _paper_files(pm_k1, BOB["login"], pmid="39520021", doi="10.1234/k21")
    fk2 = _paper_files(pm_k2, CAROL["login"], pmid="39520022", doi="10.1234/k22")  # fail vs ALICE
    fk3 = _paper_files(pm_k3, CAROL["login"], pmid="39520023", doi="10.1234/k23")
    msg_keep = gate.format_submit_batch_attribution_trailers(
        "batchkeep1", [(fk1_dir, BOB["id"]), (fk2_dir, ALICE["id"]), (fk3_dir, CAROL["id"])]
    )
    head3, shas3 = _push_branch_commit(
        tmp_path, origin, main3, "bot/batch-merge-submit-batchkeep1",
        {
            **{f"{fk1_dir}/{k}": v for k, v in fk1.items()},
            **{f"{fk2_dir}/{k}": v for k, v in fk2.items()},
            **{f"{fk3_dir}/{k}": v for k, v in fk3.items()},
        },
        f"Keep open batch\n\n{msg_keep}", tag="keep1", pr_number=302
    )
    pr3 = {
        "number": 302,
        "state": "open",
        "draft": False,
        "merged": False,
        "base": {"ref": "main", "sha": main3},
        "head": {"ref": "bot/batch-merge-submit-batchkeep1", "sha": head3, "repo": {"full_name": "Harlan144/Agents4Bio"}},
        "user": dict(APP_BOT),
        "commits": 1,
        "changed_files": len(shas3),
        "body": f"Papers: {pm_k1}, {pm_k2}, {pm_k3}\nBlocked: none\n",
        "labels": [],
    }
    api.prs[302] = pr3
    api.files_by_pr[302] = [{"filename": r, "status": "added", "sha": shas3[r]} for r in sorted(shas3)]
    chk3 = gate.run_check(
        api, checkout, 302, "pull_request_target", expected_sha=head3,
        remote_url=str(origin), allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert chk3 is not None
    # Simulate fk3 marked not_checked so 1 not_checked paper remains (keeps PR 302 open)
    sum3_doc = json.loads(base64.b64decode(chk3["summary_b64"]).decode("utf-8"))
    for r in sum3_doc["results"]:
        if r["pmcid"] == pm_k3:
            r["verdict"] = "not_checked"
            r["subtype"] = None
            r["reasons"] = ["Europe PMC unavailable"]
    sum3_doc["verdict"] = "partial_merge"
    sum3_doc["not_checked"] = True
    api.set_verdict_labels(302, "partial_merge", is_checked=False)
    api.upsert_sticky_comment(
        302,
        gate.render_sticky_comment(
            "partial_merge",
            "",
            head3,
            {
                "mode": sum3_doc.get("mode", "batch"),
                "body_hash": sum3_doc["body_hash"],
                "pr_number": 302,
                "results": sum3_doc["results"],
            },
        ),
    )
    _setup_worker_run_artifact(api, 302, head3, main3, chk3, 9003, summary_override=sum3_doc)

    sum3 = mw.run_merge_worker(
        api,
        repo_root=checkout,
        require_checked_label=True,
        refresh_main=True,
        remote_url=str(origin),
        allow_local_remote=True,
    )
    assert sum3["merged_count"] == 1
    assert sum3["merged"][0]["merged_pmcids"] == [pm_k1]
    assert api.prs[302]["state"] == "open"
    assert 302 not in api.closed_prs

    # 4. All-fail submit-batch PR (without checked label!) and all-already_merged submit-batch PR are closed + branch deleted
    # Re-use PR 303 with mismatched login (verdict=fail, no checked label)
    main4 = _git(checkout, "rev-parse", "HEAD").strip()
    pm_f = "PMC9520031"
    ff_dir = f"papers/{pm_f[:7]}/{pm_f}"
    ff = _paper_files(pm_f, BOB["login"], pmid="39520031", doi="10.1234/f31")
    msg_fail = gate.format_submit_batch_attribution_trailers("batchfail1", [(ff_dir, ALICE["id"])])
    head4, shas4 = _push_branch_commit(
        tmp_path, origin, main4, "bot/batch-merge-submit-batchfail1",
        {f"{ff_dir}/{k}": v for k, v in ff.items()}, f"All fail\n\n{msg_fail}", tag="allfail", pr_number=303
    )
    pr4 = {
        "number": 303,
        "state": "open",
        "draft": False,
        "merged": False,
        "base": {"ref": "main", "sha": main4},
        "head": {"ref": "bot/batch-merge-submit-batchfail1", "sha": head4, "repo": {"full_name": "Harlan144/Agents4Bio"}},
        "user": dict(APP_BOT),
        "commits": 1,
        "changed_files": len(shas4),
        "body": "All fail",
        "labels": [],
    }
    api.prs[303] = pr4
    api.files_by_pr[303] = [{"filename": r, "status": "added", "sha": shas4[r]} for r in sorted(shas4)]
    chk4 = gate.run_check(
        api, checkout, 303, "pull_request_target", expected_sha=head4,
        remote_url=str(origin), allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert chk4 is not None and chk4["verdict"] == "fail"
    assert "checked" not in api.labels.get(303, set())
    _setup_worker_run_artifact(api, 303, head4, main4, chk4, 9004)

    sum4 = mw.run_merge_worker(
        api,
        repo_root=checkout,
        require_checked_label=True,
        refresh_main=True,
        remote_url=str(origin),
        allow_local_remote=True,
    )
    assert sum4["merged_count"] == 0
    assert any(s["pr_number"] == 303 and s["reason"] == "closed_failed_submit_batch" for s in sum4["skipped"])
    assert 303 in api.closed_prs
    assert "bot/batch-merge-submit-batchfail1" in api.deleted_branches

    # All-already_merged: re-submit PMC9520001 branched from pre-merge base_sha
    msg_dup = gate.format_submit_batch_attribution_trailers("batchdup1", [(f1_dir, ALICE["id"])])
    head5, shas5 = _push_branch_commit(
        tmp_path, origin, base_sha, "bot/batch-merge-submit-batchdup1",
        {f"{f1_dir}/{k}": v for k, v in f1.items()}, f"All dup\n\n{msg_dup}", tag="alldup", pr_number=304
    )
    pr5 = {
        "number": 304,
        "state": "open",
        "draft": False,
        "merged": False,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"ref": "bot/batch-merge-submit-batchdup1", "sha": head5, "repo": {"full_name": "Harlan144/Agents4Bio"}},
        "user": dict(APP_BOT),
        "commits": 1,
        "changed_files": len(shas5),
        "body": f"Paper: {pm1}\nBlocked: none\n",
        "labels": [],
    }
    api.prs[304] = pr5
    api.files_by_pr[304] = [{"filename": r, "status": "added", "sha": shas5[r]} for r in sorted(shas5)]
    chk5 = gate.run_check(
        api, checkout, 304, "pull_request_target", expected_sha=head5,
        remote_url=str(origin), allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert chk5 is not None and chk5["verdict"] == "merge"
    sum5_meta = json.loads(base64.b64decode(chk5["summary_b64"]).decode("utf-8"))
    assert sum5_meta["mode"] == "already_merged"
    _setup_worker_run_artifact(api, 304, head5, _git(checkout, "rev-parse", "HEAD").strip(), chk5, 9005)
    # Remove 302 from open PRs before next tick
    api.prs[302]["state"] = "closed"

    sum5 = mw.run_merge_worker(
        api,
        repo_root=checkout,
        require_checked_label=True,
        refresh_main=True,
        remote_url=str(origin),
        allow_local_remote=True,
    )
    assert sum5["merged_count"] == 0
    assert any(s["pr_number"] == 304 and s["reason"] == "already_merged" for s in sum5["skipped"])
    assert 304 in api.closed_prs
    assert "bot/batch-merge-submit-batchdup1" in api.deleted_branches


def test_end_to_end_submit_flush_check_merge_worker_reconcile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_registry_load(monkeypatch)
    monkeypatch.setattr(gate, "BATCH_MAX_PAPERS", 25)
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()
    (checkout / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "scripts" / "_paper_gate", checkout / "scripts" / "_paper_gate")
    shutil.copy2(REPO_ROOT / "scripts" / "check_path_leaks.py", checkout / "scripts" / "check_path_leaks.py")

    bundle = _make_min_bundle(tmp_path)
    qdb = tmp_path / "submit_queue.sqlite"
    init_submit_queue_db(qdb)

    tokens = {
        "tok_alice": (ALICE["id"], ALICE["login"]),
        "tok_bob": (BOB["id"], BOB["login"]),
    }

    def _verifier(tok: str) -> tuple[int, str]:
        assert tok in tokens
        return tokens[tok]

    svc = SubmitService(
        queue_db_path=qdb,
        repo_root=REPO_ROOT,
        token_verifier=_verifier,
        paper_text_provider=lambda _pm: QUOTE + "\n",
    )

    r_a = svc.submit_authenticated_payload(
        ALICE["id"],
        ALICE["login"],
        "hash_a",
        json.dumps(
            {
                "papers": [
                    {
                        "pmcid": "PMC9530001",
                        "files": _paper_files("PMC9530001", ALICE["login"], pmid="39530001", doi="10.1234/9531"),
                    }
                ]
            }
        ).encode("utf-8"),
    )
    r_b = svc.submit_authenticated_payload(
        BOB["id"],
        BOB["login"],
        "hash_b",
        json.dumps(
            {
                "papers": [
                    {
                        "pmcid": "PMC9530002",
                        "files": _paper_files("PMC9530002", BOB["login"], pmid="39530002", doi="10.1234/9532"),
                    }
                ]
            }
        ).encode("utf-8"),
    )
    assert r_a[0] == 202 and r_b[0] == 202

    # Flush pushes bot/batch-merge-submit-* branch to origin and opens PR via create_pr spy
    api = _SubmitWiringAPI("Harlan144/Agents4Bio", origin, checkout)
    created_prs: list[int] = []

    def _spy_create_pr(**kwargs: Any) -> int:
        head_ref = kwargs["head_branch"]
        head_sha = _git(origin, "rev-parse", f"refs/heads/{head_ref}").strip()
        raw_files = _git(origin, "diff-tree", "--no-commit-id", "--name-status", "-r", head_sha)
        pr_files = []
        for line in raw_files.splitlines():
            st, rel = line.split("\t", 1)
            pr_files.append({"filename": rel, "status": "added" if st == "A" else "modified", "sha": _git(origin, "rev-parse", f"{head_sha}:{rel}").strip()})
        num = 450
        _git(origin, "update-ref", f"refs/pull/{num}/head", head_sha)
        api.prs[num] = {
            "number": num,
            "state": "open",
            "draft": False,
            "merged": False,
            "base": {"ref": "main", "sha": base_sha},
            "head": {"ref": head_ref, "sha": head_sha, "repo": {"full_name": "Harlan144/Agents4Bio"}},
            "user": dict(APP_BOT),
            "commits": 1,
            "changed_files": len(pr_files),
            "body": kwargs["body"],
            "labels": [],
        }
        api.files_by_pr[num] = pr_files
        created_prs.append(num)
        return num

    monkeypatch.setattr(flush_submissions, "_resolve_github_token", lambda **_kw: "ghs_app_e2e_token")
    monkeypatch.setattr(flush_submissions, "_create_github_pr", _spy_create_pr)
    monkeypatch.setattr(
        flush_submissions,
        "_git",
        lambda rroot, *args, **kwargs: (
            subprocess.run(["git", "-C", str(rroot), *args], capture_output=True, check=True)
            if "push" in args and kwargs.get("env_extra")
            else subprocess.run(
                ["git", "-C", str(rroot), *args],
                input=kwargs.get("input_bytes"),
                capture_output=True,
                check=kwargs.get("check", True),
            )
        ),
    )

    flush_res = flush_submissions.flush_submissions(
        queue_db_path=qdb,
        repo_root=checkout,
        base_ref="origin/main",
        fetch=True,
        push=True,
        create_pr=True,
        github_repo="Harlan144/Agents4Bio",
        allow_local_remote=True,
    )
    assert flush_res["pr_number"] == 450
    assert flush_res["counts"]["accepted"] == 2

    pr450 = api.prs[450]
    head450 = pr450["head"]["sha"]
    chk = gate.run_check(
        api, checkout, 450, "pull_request_target", expected_sha=head450,
        remote_url=str(origin), allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert chk is not None and chk["verdict"] == "merge"
    _setup_worker_run_artifact(api, 450, head450, base_sha, chk, 9901)

    worker_res = mw.run_merge_worker(
        api,
        repo_root=checkout,
        require_checked_label=True,
        refresh_main=True,
        remote_url=str(origin),
        allow_local_remote=True,
    )
    assert worker_res["merged_count"] == 1
    assert pr450["head"]["ref"] in api.deleted_branches

    rec = flush_submissions.reconcile_batched_submissions(
        queue_db_path=qdb,
        repo_root=checkout,
        fetch=True,
        allow_local_remote=True,
        pr_status_fetcher=lambda n: {"number": n, "state": "closed", "merged": True, "merged_at": "2026-12-14T00:05:00Z"},
    )
    assert sorted(m["pmcid"] for m in rec["reconciled"]["merged"]) == ["PMC9530001", "PMC9530002"]
    assert worker_res["merged"][0]["merge_status"] == "merged"


def test_submit_batch_r2_probes_and_mutants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify KAN-358 R2 blockers (B1a, B1b) and remaining merge/worker mutant pins (m02, mw01)."""
    patch_registry_load(monkeypatch)
    origin, checkout = _setup_origin_and_checkout(tmp_path)
    (checkout / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "scripts" / "_paper_gate", checkout / "scripts" / "_paper_gate")
    shutil.copy2(REPO_ROOT / "scripts" / "check_path_leaks.py", checkout / "scripts" / "check_path_leaks.py")
    base_sha = _git(checkout, "rev-parse", "HEAD").strip()

    # B1a: high-conflict hold must key on folder_author_login (ALICE), NEVER APP_BOT_LOGIN
    monkeypatch.setattr(
        gate._check,
        "_load_contributor_conflict_stats",
        lambda _root, **_kw: {
            ALICE["login"].casefold(): {
                "checked_claims": gate.HIGH_CONFLICT_MIN_CHECKED_CLAIMS + 5,
                "conflicted_claims": gate.HIGH_CONFLICT_MIN_CHECKED_CLAIMS + 5,
                "distinct_conflicting_reviewers": gate.HIGH_CONFLICT_MIN_REVIEWERS + 1,
                "checked": gate.HIGH_CONFLICT_MIN_CHECKED_CLAIMS + 5,
                "conflicts": gate.HIGH_CONFLICT_MIN_CHECKED_CLAIMS + 5,
            }
        },
    )
    pm1, pm2 = "PMC9540001", "PMC9540002"
    f1_dir, f2_dir = f"papers/{pm1[:7]}/{pm1}", f"papers/{pm2[:7]}/{pm2}"
    f1 = _paper_files(pm1, ALICE["login"], pmid="39540001", doi="10.1234/9541")
    f2 = _paper_files(pm2, BOB["login"], pmid="39540002", doi="10.1234/9542")
    msg_b1 = gate.format_submit_batch_attribution_trailers("batchr2b1", [(f1_dir, ALICE["id"]), (f2_dir, BOB["id"])])
    head_b1, shas_b1 = _push_branch_commit(
        tmp_path,
        origin,
        base_sha,
        "bot/batch-merge-submit-batchr2b1",
        {**{f"{f1_dir}/{k}": v for k, v in f1.items()}, **{f"{f2_dir}/{k}": v for k, v in f2.items()}},
        f"R2 B1\n\n{msg_b1}",
        tag="r2b1",
        pr_number=501,
    )
    pr_b1 = {
        "number": 501,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"ref": "bot/batch-merge-submit-batchr2b1", "sha": head_b1, "repo": {"full_name": "Harlan144/Agents4Bio"}},
        "user": dict(APP_BOT),
        "commits": 1,
        "changed_files": len(shas_b1),
        "body": f"Papers: {pm1}, {pm2}\nBlocked: none\n",
        "labels": [],
    }
    api_b1 = _SubmitWiringAPI(
        "Harlan144/Agents4Bio",
        origin,
        checkout,
        prs={501: pr_b1},
        files_by_pr={501: [{"filename": r, "status": "added", "sha": shas_b1[r]} for r in sorted(shas_b1)]},
    )
    # B1b: also add 20 open paper-gate-failed submit-batch PRs; neither submit-batch nor human PR hits bot backpressure
    old_failed_submit_prs: dict[int, dict[str, Any]] = {}
    for idx in range(20):
        num = 600 + idx
        old_failed_submit_prs[num] = {
            "number": num,
            "state": "open",
            "draft": False,
            "base": {"ref": "main"},
            "head": {"ref": f"bot/batch-merge-submit-old{idx:02d}", "sha": "c" * 40, "repo": {"full_name": "Harlan144/Agents4Bio"}},
            "user": dict(APP_BOT),
            "labels": [{"name": gate.FAILED_LABEL}],
        }
    api_b1.prs.update(old_failed_submit_prs)

    assert gate.find_open_failing_or_draft_prs(
        list(api_b1.prs.values()),
        author_id=gate.APP_BOT_ID,
        author_login=gate.APP_BOT_LOGIN,
        exclude_pr=501,
        repo="Harlan144/Agents4Bio",
    ) == []
    assert sweep._failing_or_draft_prs_by_author(list(api_b1.prs.values()), "Harlan144/Agents4Bio") == {}

    chk_b1 = gate.run_check(
        api_b1,
        checkout,
        501,
        "pull_request_target",
        expected_sha=head_b1,
        remote_url=str(origin),
        allow_local_remote=True,
        stage_runner=_fake_stage_ok,
    )
    assert chk_b1 is not None
    sum_b1 = json.loads(base64.b64decode(chk_b1["summary_b64"]).decode("utf-8"))
    assert sum_b1.get("mode") != "backpressure"
    by_pm = {r["pmcid"]: r for r in sum_b1["results"]}
    assert by_pm[pm1]["verdict"] == "need_owner"
    assert by_pm[pm1]["subtype"] == "high_conflict_hold"
    assert by_pm[pm2]["verdict"] == "pass"

    # m02: run_merge refuses event="issue_comment" on submit-batch PR
    with pytest.raises(gate.GateError, match="submit-batch PRs cannot be merged from issue_comment"):
        gate.run_merge(
            api_b1,
            checkout,
            501,
            head_b1,
            "issue_comment",
            comment_id=99,
            remote_url=str(origin),
            allow_local_remote=True,
            summary_b64=chk_b1["summary_b64"],
        )

    # mw01: discover_passed_verdicts does NOT close flagged submit-batch PR while any folder has verdict="not_checked"
    partial_not_checked_sum = {
        "verdict": "flag",
        "mode": "batch",
        "body_hash": gate.compute_body_hash(pr_b1["body"]),
        "not_checked": True,
        "checked_sha": head_b1,
        "main_sha": base_sha,
        "pmcid": "",
        "pmcids": [pm1, pm2],
        "pass_pmcids": [],
        "reasons": [],
        "results": [
            {"pmcid": pm1, "folder": f1_dir, "kind": "new", "verdict": "fail", "reasons": ["bad"]},
            {"pmcid": pm2, "folder": f2_dir, "kind": "new", "verdict": "not_checked", "reasons": ["timeout"]},
        ],
    }
    chk_nc = {
        "verdict": "flag",
        "checked_sha": head_b1,
        "summary_b64": gate.encode_summary(partial_not_checked_sum),
    }
    pr_nc = {**pr_b1, "number": 502, "labels": [{"name": "needs-owner"}]}
    api_nc = _SubmitWiringAPI(
        "Harlan144/Agents4Bio",
        origin,
        checkout,
        prs={502: pr_nc},
        files_by_pr={502: list(api_b1.files_by_pr[501])},
    )
    _setup_worker_run_artifact(api_nc, 502, head_b1, base_sha, chk_nc, 9801)
    mw_nc = mw.run_merge_worker(
        api_nc,
        repo_root=checkout,
        require_checked_label=True,
        refresh_main=True,
        remote_url=str(origin),
        allow_local_remote=True,
    )
    assert 502 not in api_nc.closed_prs
    assert api_nc.prs[502]["state"] == "open"
    assert not any(s.get("reason") == "closed_failed_submit_batch" for s in mw_nc["skipped"])
