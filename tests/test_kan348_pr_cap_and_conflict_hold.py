"""KAN-348: per-contributor cap on open failing/draft PRs, high-conflict contributor hold, and triage conflict digest."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
SRC_DIR = REPO_ROOT / "src"
for p in (SCRIPTS_DIR, SRC_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import ci_paper_gate as gate  # noqa: E402
import sweep_paper_gate as sweep  # noqa: E402
from _paper_gate.telemetry import format_step_summary  # noqa: E402
from a4b import reviews, triage_intake  # noqa: E402
from a4b.claims_hash import claims_content_sha256  # noqa: E402
from conftest import init_git_repo, run_git  # noqa: E402

pytestmark = pytest.mark.usefixtures("no_network")

SHA_1 = "a" * 40
SHA_2 = "b" * 40
NOW = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
BOT_USER = {"id": gate.GITHUB_ACTIONS_BOT_ID, "login": gate.GITHUB_ACTIONS_BOT_LOGIN, "type": "Bot"}


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pr(
    number: int,
    *,
    author: str = "alice-bio",
    author_id: int = 1001,
    draft: bool = False,
    labels: list[str] | None = None,
    state: str = "open",
    base_ref: str = "main",
    head_sha: str = SHA_1,
    head_ref: str | None = None,
    head_repo_full: str = "alice-bio/Agents4Bio",
    body: str = "Paper: PMC9100001\nBlocked: none\n",
    title: str | None = None,
    user_type: str = "User",
) -> dict[str, Any]:
    return {
        "number": number,
        "state": state,
        "draft": draft,
        "title": title or f"Add PMC{9100000 + number}",
        "html_url": f"https://github.com/Harlan144/Agents4Bio/pull/{number}",
        "body": body,
        "base": {"ref": base_ref},
        "head": {
            "sha": head_sha,
            "ref": head_ref or f"pr-{number}",
            "repo": {"full_name": head_repo_full},
        },
        "user": {"id": author_id, "login": author, "type": user_type},
        "labels": [{"name": lb} for lb in (labels or [])],
        "commits": 1,
        "changed_files": 3,
        "comments": 0,
        "updated_at": _iso(NOW),
    }


def _make_blobs(pmcid: str, contributor: str, *, pmid: str = "9100001", doi: str = "10.1000/k348.1") -> dict[str, bytes]:
    paper = (
        f"schema_version: '0.4'\n"
        f"paper_id: {pmcid}\n"
        f"pmcid: {pmcid}\n"
        f"pmid: '{pmid}'\n"
        f"doi: {doi}\n"
        f"kind: research\n"
        f"title: Test paper {pmcid}\n"
        f"year: 2026\n"
        f"access_status: open_access_reuse\n"
        f"license: CC-BY-4.0\n"
        f"provenance:\n"
        f"  contributor: {contributor}\n"
    ).encode("utf-8")
    experiments = b"schema_version: '0.4'\nexperiments: []\n"
    claims_core = (
        "schema_version: '0.4'\n"
        "claims:\n"
        f"  - claim_id: {pmcid}.c01\n"
        "    direction: increase\n"
    ).encode("utf-8")
    chash = claims_content_sha256(claims_core)
    claims = claims_core + f"claims_content_sha256: {chash}\n".encode("utf-8")
    return {
        "paper.yaml": paper,
        "experiments.yaml": experiments,
        "claims.yaml": claims,
    }


def _make_bare_pr_remote(
    tmp_path: Path,
    repo: Path,
    folder: str,
    blobs: dict[str, bytes],
    *,
    pr_number: int = 50,
) -> tuple[str, str, list[dict[str, Any]]]:
    bare = tmp_path / f"remote_{pr_number}.git"
    run_git(tmp_path, "clone", "--bare", str(repo), str(bare))
    work = tmp_path / f"work_{pr_number}"
    run_git(tmp_path, "clone", str(bare), str(work))
    run_git(work, "config", "user.name", "Submitter")
    run_git(work, "config", "user.email", "user@example.org")
    run_git(work, "checkout", "-b", f"pr-{pr_number}")
    for rel, content in blobs.items():
        dest = work / folder / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
    run_git(work, "add", "-A")
    run_git(work, "commit", "-qm", f"add {folder}")
    head_sha = run_git(work, "rev-parse", "HEAD")
    run_git(work, "push", "origin", f"HEAD:refs/pull/{pr_number}/head")
    files = []
    for rel in sorted(blobs):
        path = f"{folder}/{rel}"
        blob_sha = run_git(work, "rev-parse", f"HEAD:{path}")
        files.append({"filename": path, "status": "added", "sha": blob_sha})
    return str(bare), head_sha, files


def _stub_stage_ok(repo_root: Path, cls: gate.FileClassification, raw_blobs: dict[str, bytes]) -> tuple[dict[str, Any], list[str]]:
    docs: dict[str, Any] = {
        "paper": yaml.safe_load(raw_blobs["paper.yaml"].decode("utf-8")),
        "experiments": yaml.safe_load(raw_blobs["experiments.yaml"].decode("utf-8")),
        "claims": yaml.safe_load(raw_blobs["claims.yaml"].decode("utf-8")),
    }
    out: dict[str, Any] = {
        "docs": docs,
        "check_paper": {
            "n_claims": len(docs["claims"]["claims"]),
            "n_figures": 1,
            "n_tables": 0,
            "word_count": 2500,
            "result_stat_sentences": 3,
            "uncovered_figures": [],
            "uncovered_tables": [],
            "sparse_flag": False,
            "severe_sparse_flag": False,
        },
        "existing_invalid_reviews": [],
    }
    if "data.yaml" in raw_blobs:
        docs["data"] = yaml.safe_load(raw_blobs["data.yaml"].decode("utf-8"))
        out["check_data"] = {"orphaned_claims": []}
    return out, []


def _write_reviewed_paper(
    papers_root: Path,
    pmcid: str,
    *,
    contributor: str,
    n_claims: int,
    verdicts_by_reviewer: list[tuple[str, int, list[str], str]],
    missed_plant_reviewers: set[str] | None = None,
) -> Path:
    """Write a reviewed paper folder; each reviewer entry gives (login, id, verdicts_over_sampled_real_claims, reviewed_at)."""
    folder = papers_root / pmcid[:7] / pmcid
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "paper.yaml").write_text(
        yaml.safe_dump({"paper_id": pmcid, "provenance": {"contributor": contributor}}),
        encoding="utf-8",
    )
    claims = [{"claim_id": f"{pmcid}.c{i:02d}", "direction": "increase"} for i in range(1, n_claims + 1)]
    claims_bytes = yaml.safe_dump({"claims": claims}).encode("utf-8")
    (folder / "claims.yaml").write_bytes(claims_bytes)
    raw_sha = hashlib.sha256(claims_bytes).hexdigest()
    content_sha = claims_content_sha256(claims_bytes)
    missed = {r.casefold() for r in (missed_plant_reviewers or set())}

    (folder / "reviews").mkdir(exist_ok=True)
    for reviewer, reviewer_id, pos_verdicts, reviewed_at in verdicts_by_reviewer:
        sampled = reviews.review_task(pmcid, reviewer_id, claims)
        plant = reviews.planted_check(pmcid, reviewer_id, claims)
        plant_id = plant["claim_id"] if plant else None
        real_order = sorted(c["claim_id"] for c in sampled if c["claim_id"] != plant_id)
        by_cid = {
            cid: (pos_verdicts[i] if i < len(pos_verdicts) else "agrees")
            for i, cid in enumerate(real_order)
        }
        items = []
        for cl in sampled:
            cid = cl["claim_id"]
            if cid == plant_id:
                if reviewer.casefold() in missed:
                    items.append({
                        "claim_id": cid,
                        "verdict": "agrees",
                        "quote": "Source quote from paper.",
                        "where": "Results",
                    })
                else:
                    items.append({
                        "claim_id": cid,
                        "verdict": "conflicts",
                        "quote": "Source quote from paper.",
                        "where": "Results",
                        "note": "Planted check caught.",
                    })
                continue
            verdict = by_cid[cid]
            if verdict == "cannot_check":
                items.append({"claim_id": cid, "verdict": verdict, "note": "Figure illegible."})
            elif verdict == "conflicts":
                items.append({
                    "claim_id": cid,
                    "verdict": verdict,
                    "quote": "Source quote from paper.",
                    "where": "Results",
                    "note": "Paper states the opposite direction.",
                })
            else:
                items.append({
                    "claim_id": cid,
                    "verdict": verdict,
                    "quote": "Source quote from paper.",
                    "where": "Results",
                })
        doc = {
            "schema_version": "review-0.1",
            "paper_id": pmcid,
            "claims_sha256": raw_sha,
            "claims_content_sha256": content_sha,
            "provenance": {
                "reviewer": reviewer,
                "reviewer_id": reviewer_id,
                "model": "test-pipeline",
                "reviewed_at": reviewed_at,
            },
            "verdicts": items,
        }
        (folder / "reviews" / f"{reviewer.lower()}.yaml").write_text(
            yaml.safe_dump(doc, sort_keys=False),
            encoding="utf-8",
        )
    return folder


class _GateAPI(gate.GitHubAPI):
    def __init__(
        self,
        pr: dict[str, Any],
        files: list[dict[str, Any]],
        *,
        open_prs: list[dict[str, Any]] | None = None,
        labels: list[str] | None = None,
        commit_pulls: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__("Harlan144/Agents4Bio", token="fake-token")
        self.pr = dict(pr)
        self.files = list(files)
        self.open_prs = list(open_prs) if open_prs is not None else [dict(pr)]
        self.labels = list(labels or [])
        self.commit_pulls = list(commit_pulls or [])
        self.comments: list[dict[str, Any]] = []

    def get_pr(self, pr_number: int) -> dict[str, Any]:
        return dict(self.pr)

    def list_pr_files(self, pr_number: int, max_files: int = gate.MAX_PR_FILES) -> list[dict[str, Any]]:
        return list(self.files)

    def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
        return [
            {**p, "merge_commit_sha": p.get("merge_commit_sha", commit_sha)}
            for p in self.commit_pulls
        ]

    def list_open_prs(self, *, base: str = "main", max_pages: int = gate.MAX_OPEN_PR_PAGES) -> list[dict[str, Any]]:
        return list(self.open_prs)

    def list_issue_labels(self, pr_number: int) -> list[str]:
        return list(self.labels)

    def add_labels(self, pr_number: int, labels: list[str]) -> None:
        for lb in labels:
            if lb not in self.labels:
                self.labels.append(lb)

    def remove_label(self, pr_number: int, label: str) -> None:
        if label in self.labels:
            self.labels.remove(label)

    def list_issue_comments(self, pr_number: int, total: int | None = None) -> list[dict[str, Any]]:
        return list(self.comments)

    def create_comment(self, pr_number: int, body: str) -> dict[str, Any]:
        rec = {"id": 100 + len(self.comments), "user": dict(BOT_USER), "body": body}
        self.comments.append(rec)
        return rec

    def update_comment(self, comment_id: int, body: str) -> dict[str, Any]:
        for c in self.comments:
            if c["id"] == comment_id:
                c["body"] = body
                return c
        raise AssertionError(f"missing comment {comment_id}")


# ---------------------------------------------------------------- 1. Open failing/draft PR cap


def test_find_open_failing_or_draft_prs_filters_accurately() -> None:
    prs = [
        _pr(1, draft=True),
        _pr(2, labels=[gate.FAILED_LABEL]),
        _pr(3, draft=True, labels=[gate.FAILED_LABEL]),  # counted once
        _pr(4, labels=["checked"]),
        _pr(5, labels=["needs-owner"]),
        _pr(6, labels=["suggestion"]),
        _pr(7, labels=[gate.BACKPRESSURE_LABEL]),  # held PRs do not block fixing #1..#20
        _pr(8, state="closed", draft=True),
        _pr(9, base_ref="dev", draft=True),
        _pr(10, author="bob-bio", author_id=2002, draft=True),
        _pr(
            11,
            author=gate.APP_BOT_LOGIN,
            author_id=gate.APP_BOT_ID,
            user_type="Bot",
            head_ref=f"{gate.BATCH_MERGE_BRANCH_PREFIX}99-abc",
            head_repo_full="Harlan144/Agents4Bio",
            draft=True,
        ),
    ]
    found = gate.find_open_failing_or_draft_prs(
        prs, author_id=1001, author_login="alice-bio", exclude_pr=2, repo="Harlan144/Agents4Bio"
    )
    assert [p["number"] for p in found] == [1, 3]
    assert found[0]["kind"] == "draft"
    assert found[1]["kind"] == "draft"

    # Login fallback is case-insensitive and trims whitespace when numeric user id is absent.
    no_id_pr = _pr(12, author="  Alice-Bio ", draft=True)
    no_id_pr["user"]["id"] = None
    assert [
        p["number"]
        for p in gate.find_open_failing_or_draft_prs([no_id_pr], author_id=None, author_login="alice-bio", repo="Harlan144/Agents4Bio")
    ] == [12]

    # Batch-merge bot PRs are excluded even when querying for APP_BOT_ID / APP_BOT_LOGIN.
    bot_only = gate.find_open_failing_or_draft_prs(
        [prs[-1]], author_id=gate.APP_BOT_ID, author_login=gate.APP_BOT_LOGIN, repo="Harlan144/Agents4Bio"
    )
    assert bot_only == []


def test_open_pr_cap_allows_up_to_20_and_holds_21_plus(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    pmcid = "PMC9100050"
    folder = f"papers/{pmcid[:7]}/{pmcid}"
    blobs = _make_blobs(pmcid, "alice-bio")
    remote, head_sha, files = _make_bare_pr_remote(tmp_path, repo, folder, blobs, pr_number=50)

    # 19 other open failing/draft PRs (10 draft + 9 paper-gate-failed) -> PR #50 allowed!
    other_19 = [_pr(i, draft=True) for i in range(1, 11)] + [
        _pr(i, labels=[gate.FAILED_LABEL]) for i in range(11, 20)
    ]
    pr50 = _pr(50, head_sha=head_sha, body=f"Paper: {pmcid}\nBlocked: none\n")
    api_19 = _GateAPI(pr50, files, open_prs=other_19 + [pr50])
    out_19 = gate.run_check(
        api_19,
        repo,
        50,
        "pull_request_target",
        expected_sha=head_sha,
        remote_url=remote,
        allow_local_remote=True,
        stage_runner=_stub_stage_ok,
    )
    assert out_19 is not None and out_19["verdict"] == "merge"

    # When PR #15 itself is one of 20 existing failing PRs, pushing a fix to PR #15 sees 19 others -> allowed!
    other_20 = [_pr(i, draft=True) for i in range(1, 11)] + [
        _pr(i, labels=[gate.FAILED_LABEL]) for i in range(11, 21)
    ]
    remote15, sha15, files15 = _make_bare_pr_remote(tmp_path, repo, folder, blobs, pr_number=15)
    pr15 = _pr(15, labels=[gate.FAILED_LABEL], head_sha=sha15, body=f"Paper: {pmcid}\nBlocked: none\n", title=f"Add {pmcid}")
    api_fix15 = _GateAPI(pr15, files15, open_prs=[pr15 if p["number"] == 15 else p for p in other_20])
    out_fix15 = gate.run_check(
        api_fix15,
        repo,
        15,
        "pull_request_target",
        expected_sha=sha15,
        remote_url=remote15,
        allow_local_remote=True,
        stage_runner=_stub_stage_ok,
    )
    assert out_fix15 is not None and out_fix15["verdict"] == "merge"

    # PR #50 opened as #21 when 20 other failing/draft PRs exist -> held with backpressure, stage_runner NOT called!
    stage_called = False

    def _fail_if_called(*_a: Any, **_kw: Any) -> Any:
        nonlocal stage_called
        stage_called = True
        raise AssertionError("stage_runner must not run on backpressured PR")

    api_20 = _GateAPI(pr50, files, open_prs=other_20 + [pr50])
    out_20 = gate.run_check(
        api_20,
        repo,
        50,
        "pull_request_target",
        expected_sha=head_sha,
        remote_url=remote,
        allow_local_remote=True,
        stage_runner=_fail_if_called,
    )
    assert not stage_called
    assert out_20 is not None and out_20["verdict"] == "fail"
    summary = gate.decode_summary(out_20["summary_b64"])
    assert summary["backpressure"] is True
    assert summary["mode"] == "backpressure"
    assert summary["open_failing_or_draft_count"] == 20
    reason = summary["reasons"][0]
    assert "20" in reason and "#1 (draft)" in reason and "and 10 more" in reason
    assert "not closed automatically" in reason

    # Report applies backpressure label (not paper-gate-failed) and posts anchored backpressure footer.
    gate.run_report(api_20, 50, "fail", head_sha, pmcid, out_20["summary_b64"])
    assert api_20.labels == [gate.BACKPRESSURE_LABEL]
    sticky = api_20.comments[-1]["body"]
    assert "**Paper gate held: open PR cap reached**" in sticky
    assert f"status: {gate.MERGE_STATUS_BACKPRESSURE}_" in sticky

    # Tooling-only PR by the same over-cap author is NOT blocked.
    tooling_files = [{"filename": "scripts/helper.py", "status": "modified", "sha": "c" * 40}]
    pr50_tooling = {**pr50, "changed_files": 1}
    api_tool = _GateAPI(pr50_tooling, tooling_files, open_prs=other_20 + [pr50_tooling])
    out_tool = gate.run_check(api_tool, repo, 50, "pull_request_target", expected_sha=head_sha)
    assert out_tool is not None and out_tool["verdict"] == "tooling"

    # B2: PR already carrying paper-gate-failed is checked even when author has >= 20 other failing/draft PRs.
    other_21 = [_pr(i, draft=True) for i in range(1, 11)] + [
        _pr(i, labels=[gate.FAILED_LABEL]) for i in range(11, 22) if i != 15
    ]  # 20 other failing/draft PRs alongside PR #15
    assert len(other_21) == 20
    api_fix_over = _GateAPI(pr15, files15, open_prs=other_21 + [pr15])
    out_fix_over = gate.run_check(
        api_fix_over,
        repo,
        15,
        "pull_request_target",
        expected_sha=sha15,
        remote_url=remote15,
        allow_local_remote=True,
        stage_runner=_stub_stage_ok,
    )
    assert out_fix_over is not None and out_fix_over["verdict"] == "merge"

    # Approval comments (issue_comment) do not trigger the open-PR cap.
    class _ApprovalCommentAPI(_GateAPI):
        def get_comment(self, comment_id: int) -> dict[str, Any]:
            return {
                "id": comment_id,
                "created_at": _iso(NOW),
                "updated_at": _iso(NOW),
                "body": f"a4b-approve {head_sha}",
                "user": {"id": 1, "login": "Harlan144", "type": "User"},
            }

    api_comment = _ApprovalCommentAPI(pr50, files, open_prs=other_20 + [pr50])
    out_comment = gate.run_check(
        api_comment,
        repo,
        50,
        "issue_comment",
        expected_sha=head_sha,
        comment_id=999,
        remote_url=remote,
        allow_local_remote=True,
        stage_runner=_stub_stage_ok,
    )
    assert out_comment is None


def test_prod_github_api_enforces_open_pr_cap_and_page_limit_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    pmcid = "PMC9100051"
    folder = f"papers/{pmcid[:7]}/{pmcid}"
    blobs = _make_blobs(pmcid, "alice-bio", pmid="9100051", doi="10.1000/k348.51")
    remote, head_sha, files = _make_bare_pr_remote(tmp_path, repo, folder, blobs, pr_number=51)
    pr51 = _pr(51, head_sha=head_sha, body=f"Paper: {pmcid}\nBlocked: none\n")
    other_20 = [_pr(i, draft=True) for i in range(1, 21)]

    # Direct GitHubAPI instance (type(api) is GitHubAPI) must enforce the open-PR cap in production.
    prod_api = gate.GitHubAPI("Harlan144/Agents4Bio", token="fake-token")
    assert gate._api_supports_list_open_prs(prod_api) is True
    seen_paths: list[str] = []

    def _request_over_cap(method: str, path: str, *_a: Any, **_kw: Any) -> tuple[int, Any]:
        seen_paths.append(path)
        if path == "/repos/Harlan144/Agents4Bio/pulls/51":
            return 200, pr51
        if path.startswith("/repos/Harlan144/Agents4Bio/pulls/51/files"):
            return 200, files
        if path.startswith("/repos/Harlan144/Agents4Bio/pulls?"):
            return 200, other_20 + [pr51]
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(prod_api, "request", _request_over_cap)
    out_prod = gate.run_check(
        prod_api,
        repo,
        51,
        "pull_request_target",
        expected_sha=head_sha,
        remote_url=remote,
        allow_local_remote=True,
        stage_runner=_stub_stage_ok,
    )
    assert out_prod is not None and out_prod["verdict"] == "fail"
    assert gate.decode_summary(out_prod["summary_b64"])["backpressure"] is True
    assert any("sort=created" in p for p in seen_paths if "/pulls?" in p)

    # When list_open_prs exceeds max_pages (1,000+ open PRs), search fallback allows honest author.
    spam_page = [_pr(10_000 + i, author="other-acct", author_id=9999, draft=True) for i in range(100)]
    api_honest = gate.GitHubAPI("Harlan144/Agents4Bio", token="fake-token")

    def _request_search_honest(method: str, path: str, *_a: Any, **_kw: Any) -> tuple[int, Any]:
        if path == "/repos/Harlan144/Agents4Bio/pulls/51":
            return 200, pr51
        if path.startswith("/repos/Harlan144/Agents4Bio/pulls/51/files"):
            return 200, files
        if path.startswith("/repos/Harlan144/Agents4Bio/pulls?"):
            return 200, spam_page
        if path.startswith("/search/issues?"):
            return 200, {"total_count": 1, "items": [pr51]}
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(api_honest, "request", _request_search_honest)
    out_honest = gate.run_check(
        api_honest,
        repo,
        51,
        "pull_request_target",
        expected_sha=head_sha,
        remote_url=remote,
        allow_local_remote=True,
        stage_runner=_stub_stage_ok,
    )
    assert out_honest is not None and out_honest["verdict"] == "merge"

    # When search fallback also fails, cap is skipped gracefully with warning + summary note.
    api_search_err = gate.GitHubAPI("Harlan144/Agents4Bio", token="fake-token")

    def _request_search_fail(method: str, path: str, *_a: Any, **_kw: Any) -> tuple[int, Any]:
        if path == "/repos/Harlan144/Agents4Bio/pulls/51":
            return 200, pr51
        if path.startswith("/repos/Harlan144/Agents4Bio/pulls/51/files"):
            return 200, files
        if path.startswith("/repos/Harlan144/Agents4Bio/pulls?"):
            return 200, spam_page
        if path.startswith("/search/issues?"):
            raise gate.GitHubHTTPError(403, "search rate limit exceeded", rate_limited=True)
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(api_search_err, "request", _request_search_fail)
    out_skip = gate.run_check(
        api_search_err,
        repo,
        51,
        "pull_request_target",
        expected_sha=head_sha,
        remote_url=remote,
        allow_local_remote=True,
        stage_runner=_stub_stage_ok,
    )
    assert out_skip is not None and out_skip["verdict"] == "merge"
    skip_summary = gate.decode_summary(out_skip["summary_b64"])
    assert skip_summary["open_pr_cap_skipped"] is True
    assert "search rate limit exceeded" in skip_summary["open_pr_cap_skip_reason"]
    assert api_search_err.tracker.to_dict()["warnings"]
    assert "::warning::" in capsys.readouterr().err


def test_report_labels_failed_vs_transient_and_clears_on_pass() -> None:
    api = _GateAPI(_pr(7), [], labels=[gate.QUEUED_LABEL])
    # Genuine validation fail -> paper-gate-failed
    sum_fail = gate.encode_summary({"verdict": "fail", "mode": "new", "pmcid": "PMC1", "reasons": ["bad"]})
    gate.run_report(api, 7, "fail", SHA_1, "PMC1", sum_fail)
    assert api.labels == [gate.FAILED_LABEL]

    # Transient not_checked does not earn paper-gate-failed
    sum_nc = gate.encode_summary({"verdict": "fail", "mode": "new", "pmcid": "PMC1", "reasons": ["timeout"], "not_checked": True})
    gate.run_report(api, 7, "fail", SHA_1, "PMC1", sum_nc)
    assert api.labels == []

    # Backpressure PR that is later fixed and passes -> removes backpressure & adds checked
    api_bp = _GateAPI(_pr(8), [], labels=[gate.BACKPRESSURE_LABEL, gate.FAILED_LABEL])
    sum_ok = gate.encode_summary({"verdict": "merge", "mode": "new", "pmcid": "PMC2", "reasons": []})
    gate.run_report(api_bp, 8, "merge", SHA_1, "PMC2", sum_ok, merge_result="success")
    assert api_bp.labels == ["checked"]


@pytest.mark.parametrize("status_code", [403, 404, 422])
@pytest.mark.parametrize("target_label", [gate.FAILED_LABEL, gate.BACKPRESSURE_LABEL])
def test_run_report_posts_sticky_and_clears_queued_when_add_labels_fails(
    status_code: int,
    target_label: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    call_order: list[str] = []

    class _AddFailAPI(_GateAPI):
        def create_comment(self, pr_number: int, body: str) -> dict[str, Any]:
            call_order.append("create_comment")
            return super().create_comment(pr_number, body)

        def add_labels(self, pr_number: int, labels: list[str]) -> None:
            call_order.append("add_labels")
            raise gate.GitHubHTTPError(
                status_code,
                f"GitHub API POST /repos/Harlan144/Agents4Bio/issues/{pr_number}/labels failed with HTTP {status_code}",
            )

        def remove_label(self, pr_number: int, label: str) -> None:
            call_order.append(f"remove_label:{label}")
            super().remove_label(pr_number, label)

    api = _AddFailAPI(_pr(12), [], labels=[gate.QUEUED_LABEL, "checked"])
    payload: dict[str, Any] = {"verdict": "fail", "mode": "new", "pmcid": "PMC9100012", "reasons": ["cap or check fail"]}
    if target_label == gate.BACKPRESSURE_LABEL:
        payload["backpressure"] = True
        payload["mode"] = "backpressure"
    summary_b64 = gate.encode_summary(payload)

    gate.run_report(api, 12, "fail", SHA_1, "PMC9100012", summary_b64)

    assert len(api.comments) == 1
    assert gate.STICKY_MARKER in api.comments[0]["body"]
    assert call_order[0] == "create_comment"
    assert gate.QUEUED_LABEL not in api.labels
    assert "checked" not in api.labels
    assert target_label not in api.labels
    assert "::warning::" in capsys.readouterr().err


def test_run_report_label_errors_nonfatal_and_batch_partial_label_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Batch PR needing needs-owner + paper-gate-failed: when paper-gate-failed is missing (422), needs-owner still lands.
    class _PartialLabelAPI(_GateAPI):
        def add_labels(self, pr_number: int, labels: list[str]) -> None:
            if gate.FAILED_LABEL in labels:
                raise gate.GitHubHTTPError(422, f"HTTP 422 missing {gate.FAILED_LABEL}")
            super().add_labels(pr_number, labels)

    batch_summary = gate.encode_summary({
        "verdict": "fail",
        "mode": "batch",
        "results": [
            {"pmcid": "PMC9100001", "verdict": "fail", "reasons": ["bad"]},
            {"pmcid": "PMC9100002", "verdict": "need_owner", "subtype": "soft_limit", "reasons": ["limit"]},
        ],
    })
    api_batch = _PartialLabelAPI(_pr(13), [], labels=[gate.QUEUED_LABEL])
    gate.run_report(api_batch, 13, "fail", SHA_1, "", batch_summary)
    assert len(api_batch.comments) == 1
    assert api_batch.labels == ["needs-owner"]
    assert "::warning::" in capsys.readouterr().err
    assert len(api_batch.tracker.to_dict()["warnings"]) == 1
    assert "> Warnings:" in format_step_summary(api_batch.tracker.to_dict())

    # list_issue_labels / remove_label GateError is non-fatal after sticky comment is posted.
    class _ListRemoveFailAPI(_GateAPI):
        def list_issue_labels(self, pr_number: int) -> list[str]:
            raise gate.GitHubHTTPError(403, "HTTP 403 forbidden")

        def remove_label(self, pr_number: int, label: str) -> None:
            raise gate.GitHubHTTPError(403, "HTTP 403 forbidden")

    api_err = _ListRemoveFailAPI(_pr(14), [], labels=[gate.QUEUED_LABEL])
    sum_ok = gate.encode_summary({"verdict": "merge", "mode": "new", "pmcid": "PMC9100014", "reasons": []})
    gate.run_report(api_err, 14, "merge", SHA_1, "PMC9100014", sum_ok, merge_result="success")
    assert len(api_err.comments) == 1
    err_out = capsys.readouterr().err
    assert err_out.count("::warning::") == 2
    assert len(api_err.tracker.to_dict()["warnings"]) == 2

    # When no tracker is attached, label warnings are still written to GITHUB_STEP_SUMMARY.
    summary_file = tmp_path / "step_summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
    monkeypatch.setattr(api_err, "set_paper_context", lambda *_a: None)
    api_err.tracker = None  # type: ignore[assignment]
    gate.run_report(api_err, 14, "merge", SHA_1, "PMC9100014", sum_ok, merge_result="success")
    assert "> Label warnings:" in summary_file.read_text(encoding="utf-8")


def test_github_api_list_open_prs_fails_loudly_on_page_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    api = gate.GitHubAPI("owner/repo", token="tok")
    monkeypatch.setattr(api, "request", lambda m, p: (200, [{"number": i} for i in range(100)]))
    with pytest.raises(gate.GateError, match="exceeded 2 pages"):
        api.list_open_prs(max_pages=2)


def test_sweep_skips_backpressure_prs_without_infinite_reruns() -> None:
    body = "Paper: PMC9100050\nBlocked: none\n"
    bh = sweep.compute_body_hash(body)
    sticky_body = gate.render_sticky_comment(
        "fail",
        "PMC9100050",
        SHA_1,
        {
            "mode": "backpressure",
            "backpressure": True,
            "body_hash": bh,
            "pr_number": 50,
            "reasons": ["open failing/draft PR cap reached"],
        },
    )
    pr50 = _pr(50, head_sha=SHA_1, body=body, labels=[gate.BACKPRESSURE_LABEL])
    other_20 = [_pr(i, draft=True) for i in range(1, 21)]

    class _SweepAPI:
        repo = "Harlan144/Agents4Bio"

        def __init__(self) -> None:
            self.comment_calls = 0
            self.dispatches: list[int] = []

        def list_open_prs(self) -> list[dict[str, Any]]:
            return other_20 + [pr50]

        def list_issue_comments(self, pr_number: int) -> list[dict[str, Any]]:
            self.comment_calls += 1
            if pr_number == 50:
                return [{"id": 1, "user": dict(BOT_USER), "body": sticky_body, "updated_at": _iso(NOW)}]
            return []

        def list_pr_files(self, pr_number: int) -> list[dict[str, Any]]:
            return [{"filename": "papers/PMC9100/PMC9100050/paper.yaml"}]

        def list_active_workflow_runs(self) -> list[dict[str, Any]]:
            return []

        def list_dispatch_workflow_runs(self, since: datetime) -> list[dict[str, Any]]:
            return []

        def dispatch_paper_gate(self, pr_number: int, *_a: Any, **_kw: Any) -> None:
            self.dispatches.append(pr_number)

    api = _SweepAPI()
    state: dict[str, Any] = {}
    res1 = sweep.run_sweep(api, now=NOW, state=state)
    assert res1["dispatched"] == []
    assert api.dispatches == []
    assert {"pr_number": 50, "reason": "author at open failing/draft PR cap"} in res1["skipped"]
    assert "50" not in state["prs"]

    # Second sweep still re-checks live open PRs (backpressure is never cached) and keeps PR #50 held while at cap.
    api.comment_calls = 0
    res2 = sweep.run_sweep(api, now=NOW, state=state)
    assert res2["dispatched"] == []
    assert api.comment_calls == 1
    assert res2["cache_hits"] == 0

    # Even if PR #50's SHA changed before comment posted, backpressure label + >= 20 failing/draft PRs skips dispatch.
    pr50_new_sha = _pr(50, head_sha=SHA_2, body=body, labels=[gate.BACKPRESSURE_LABEL])

    class _SweepMissAPI(_SweepAPI):
        def list_open_prs(self) -> list[dict[str, Any]]:
            return other_20 + [pr50_new_sha]

    api3 = _SweepMissAPI()
    res3 = sweep.run_sweep(api3, now=NOW, state=state)
    assert api3.dispatches == []
    assert {"pr_number": 50, "reason": "author at open failing/draft PR cap"} in res3["skipped"]

    # Once the contributor drops below the cap (< 20 other failing/draft PRs), sweep re-dispatches held PR #50!
    class _SweepUnderCapAPI(_SweepAPI):
        def list_open_prs(self) -> list[dict[str, Any]]:
            return other_20[:19] + [pr50]

    api4 = _SweepUnderCapAPI()
    res4 = sweep.run_sweep(api4, now=NOW, state=state)
    assert api4.dispatches == [50]
    assert [d["pr_number"] for d in res4["dispatched"]] == [50]


# ---------------------------------------------------------------- 2. High-conflict contributor hold


def test_contributor_conflict_stats_thresholds_and_review_disagreement(tmp_path: Path) -> None:
    papers = tmp_path / "papers"
    papers.mkdir()

    # alice: 10 + 5 = 15 checked, 3 conflicts (20.0%) across 2 plant-catching reviewers -> HOLD
    _write_reviewed_paper(
        papers,
        "PMC9100001",
        contributor="alice-bio",
        n_claims=10,
        verdicts_by_reviewer=[("rev-1", 2001, ["conflicts"] * 2, "2026-12-13")],
    )
    _write_reviewed_paper(
        papers,
        "PMC9100011",
        contributor="alice-bio",
        n_claims=5,
        verdicts_by_reviewer=[("rev-2", 2002, ["conflicts"], "2026-12-13")],
    )
    # bob: 10 + 6 = 16 checked, 3 conflicts (18.75% < 20%) -> NOT held (approaching)
    _write_reviewed_paper(
        papers,
        "PMC9100002",
        contributor="bob-bio",
        n_claims=10,
        verdicts_by_reviewer=[("rev-1", 2001, ["conflicts"] * 3, "2026-12-13")],
    )
    _write_reviewed_paper(
        papers,
        "PMC9100012",
        contributor="bob-bio",
        n_claims=6,
        verdicts_by_reviewer=[("rev-1", 2001, [], "2026-12-13")],
    )
    # carol: (8 + 2 cannot_check) + 6 = 14 checked (< 15), 14 conflicts -> NOT held
    _write_reviewed_paper(
        papers,
        "PMC9100003",
        contributor="carol-bio",
        n_claims=10,
        verdicts_by_reviewer=[("rev-1", 2001, ["conflicts"] * 8 + ["cannot_check"] * 2, "2026-12-13")],
    )
    _write_reviewed_paper(
        papers,
        "PMC9100013",
        contributor="carol-bio",
        n_claims=6,
        verdicts_by_reviewer=[("rev-1", 2001, ["conflicts"] * 6, "2026-12-13")],
    )
    # dave: 10 claims reviewed by 2 reviewers (20 checked); 1 claim has uncontested conflict for both (2),
    # 1 claim has rev-1 conflict vs only 1 agreeing reviewer (rev-2) -> stays counted (97-O2 requires >= 2).
    # Plus 5 claims reviewed by rev-1 -> 25 checked, 3 conflicts (12.0%) -> NOT held.
    _write_reviewed_paper(
        papers,
        "PMC9100004",
        contributor="dave-bio",
        n_claims=10,
        verdicts_by_reviewer=[
            ("rev-1", 2001, ["conflicts", "conflicts"], "2026-12-13"),
            ("rev-2", 2002, ["conflicts", "agrees"], "2026-12-13"),
        ],
    )
    _write_reviewed_paper(
        papers,
        "PMC9100014",
        contributor="dave-bio",
        n_claims=5,
        verdicts_by_reviewer=[("rev-1", 2001, [], "2026-12-13")],
    )
    # erin: 2 conflicting reviewers on c01 + 2 distinct plant-catching agreeing reviewers -> conflicts_reviews_differ = 2
    _write_reviewed_paper(
        papers,
        "PMC9100005",
        contributor="erin-bio",
        n_claims=10,
        verdicts_by_reviewer=[
            ("rev-1", 2001, ["conflicts"], "2026-12-13"),
            ("rev-2", 2002, ["conflicts"], "2026-12-13"),
            ("rev-3", 2003, ["agrees"], "2026-12-13"),
            ("rev-4", 2004, ["agrees"], "2026-12-13"),
        ],
    )

    stats = reviews.contributor_conflict_stats(papers)
    assert stats["alice-bio"]["checked_claims"] == 15
    assert stats["alice-bio"]["conflicted_claims"] == 3
    assert stats["alice-bio"]["distinct_conflicting_reviewers"] == 2
    assert stats["alice-bio"]["high_conflict_hold"] is True
    assert reviews.is_high_conflict_contributor(stats["alice-bio"]) is True

    assert stats["bob-bio"]["checked_claims"] == 16
    assert stats["bob-bio"]["conflicted_claims"] == 3
    assert stats["bob-bio"]["distinct_conflicting_reviewers"] == 1
    assert stats["bob-bio"]["high_conflict_hold"] is False
    assert stats["bob-bio"]["approaching_conflict_hold"] is True

    assert stats["carol-bio"]["checked_claims"] == 14
    assert stats["carol-bio"]["high_conflict_hold"] is False
    assert stats["carol-bio"]["approaching_conflict_hold"] is True

    assert stats["dave-bio"]["checked_claims"] == 25
    assert stats["dave-bio"]["conflicted_claims"] == 3
    assert stats["dave-bio"]["distinct_conflicting_reviewers"] == 2
    assert stats["dave-bio"]["conflicts_reviews_differ"] == 0
    assert stats["dave-bio"]["high_conflict_hold"] is False

    assert stats["erin-bio"]["checked_claims"] == 40
    assert stats["erin-bio"]["conflicted_claims"] == 0
    assert stats["erin-bio"]["distinct_conflicting_reviewers"] == 0
    assert stats["erin-bio"]["conflicts_reviews_differ"] == 2
    assert stats["erin-bio"]["high_conflict_hold"] is False


def test_gate_routes_high_conflict_contributor_new_pr_to_needs_owner(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    # Seed 10 + 5 = 15 checked claims with 3 conflicts (20.0%) across 2 plant-catching reviewers for alice-bio on main
    _write_reviewed_paper(
        repo / "papers",
        "PMC9100001",
        contributor="alice-bio",
        n_claims=10,
        verdicts_by_reviewer=[("rev-1", 2001, ["conflicts"] * 2, "2026-12-13")],
    )
    _write_reviewed_paper(
        repo / "papers",
        "PMC9100011",
        contributor="alice-bio",
        n_claims=5,
        verdicts_by_reviewer=[("rev-2", 2002, ["conflicts"], "2026-12-13")],
    )
    # Seed 10 + 5 = 15 checked claims with 2 conflicts (13.3%) for bob-bio on main
    _write_reviewed_paper(
        repo / "papers",
        "PMC9100002",
        contributor="bob-bio",
        n_claims=10,
        verdicts_by_reviewer=[("rev-1", 2001, ["conflicts"] * 2, "2026-12-13")],
    )
    _write_reviewed_paper(
        repo / "papers",
        "PMC9100012",
        contributor="bob-bio",
        n_claims=5,
        verdicts_by_reviewer=[("rev-1", 2001, [], "2026-12-13")],
    )
    run_git(repo, "add", "papers")
    run_git(repo, "commit", "-qm", "seed reviews")

    # Alice submits new paper PR -> routed to flag / needs-owner (never merge!)
    pmcid_a = "PMC9100081"
    folder_a = f"papers/{pmcid_a[:7]}/{pmcid_a}"
    blobs_a = _make_blobs(pmcid_a, "alice-bio", pmid="9100081", doi="10.1000/k348.81")
    remote_a, sha_a, files_a = _make_bare_pr_remote(tmp_path, repo, folder_a, blobs_a, pr_number=81)
    pr_a = _pr(81, author="alice-bio", author_id=1001, head_sha=sha_a, body=f"Paper: {pmcid_a}\nBlocked: none\n")
    api_a = _GateAPI(pr_a, files_a, open_prs=[pr_a])

    out_a = gate.run_check(
        api_a,
        repo,
        81,
        "pull_request_target",
        expected_sha=sha_a,
        remote_url=remote_a,
        allow_local_remote=True,
        stage_runner=_stub_stage_ok,
    )
    assert out_a is not None and out_a["verdict"] == "flag"
    sum_a = gate.decode_summary(out_a["summary_b64"])
    assert sum_a["results"][0]["verdict"] == "need_owner"
    assert sum_a["results"][0]["subtype"] == "high_conflict_hold"
    assert "3/15 (20.0%)" in sum_a["results"][0]["reasons"][0]
    assert "needs-owner" in sum_a["results"][0]["reasons"][0]

    gate.run_report(api_a, 81, "flag", sha_a, pmcid_a, out_a["summary_b64"])
    assert api_a.labels == ["needs-owner"]
    assert "**Needs owner review**" in api_a.comments[-1]["body"]

    # Mixed-case PR author login still matches casefolded conflict stats (kills h04).
    pmcid_case = "PMC9100084"
    blobs_case = _make_blobs(pmcid_case, "Alice-Bio", pmid="9100084", doi="10.1000/k348.84")
    remote_case, sha_case, files_case = _make_bare_pr_remote(
        tmp_path, repo, f"papers/{pmcid_case[:7]}/{pmcid_case}", blobs_case, pr_number=84
    )
    pr_case = _pr(84, author="Alice-Bio", author_id=1001, head_sha=sha_case, body=f"Paper: {pmcid_case}\nBlocked: none\n")
    out_case = gate.run_check(
        _GateAPI(pr_case, files_case, open_prs=[pr_case]),
        repo,
        84,
        "pull_request_target",
        expected_sha=sha_case,
        remote_url=remote_case,
        allow_local_remote=True,
        stage_runner=_stub_stage_ok,
    )
    assert out_case is not None and out_case["verdict"] == "flag"
    assert gate.decode_summary(out_case["summary_b64"])["results"][0]["subtype"] == "high_conflict_hold"

    # new_with_data PR is also held for high conflict (kills h07).
    pmcid_nwd = "PMC9100085"
    blobs_nwd = _make_blobs(pmcid_nwd, "alice-bio", pmid="9100085", doi="10.1000/k348.85")
    blobs_nwd["data.yaml"] = (
        f"schema_version: '0.1'\n"
        f"paper_id: {pmcid_nwd}\n"
        f"provenance:\n"
        f"  contributor: alice-bio\n"
        f"  contributor_id: 1001\n"
    ).encode("utf-8")
    remote_nwd, sha_nwd, files_nwd = _make_bare_pr_remote(
        tmp_path, repo, f"papers/{pmcid_nwd[:7]}/{pmcid_nwd}", blobs_nwd, pr_number=85
    )
    pr_nwd = {
        **_pr(85, author="alice-bio", author_id=1001, head_sha=sha_nwd, body=f"Paper: {pmcid_nwd}\nBlocked: none\n"),
        "changed_files": len(files_nwd),
    }
    out_nwd = gate.run_check(
        _GateAPI(pr_nwd, files_nwd, open_prs=[pr_nwd]),
        repo,
        85,
        "pull_request_target",
        expected_sha=sha_nwd,
        remote_url=remote_nwd,
        allow_local_remote=True,
        stage_runner=_stub_stage_ok,
    )
    assert out_nwd is not None and out_nwd["verdict"] == "flag"
    assert gate.decode_summary(out_nwd["summary_b64"])["results"][0]["subtype"] == "high_conflict_hold"

    # Bob (13.3%) and Eve (0 checked) pass cleanly to merge!
    for pr_num, login, uid, pmcid, pmid, doi in (
        (82, "bob-bio", 1002, "PMC9100082", "9100082", "10.1000/k348.82"),
        (83, "eve-bio", 1005, "PMC9100083", "9100083", "10.1000/k348.83"),
    ):
        folder = f"papers/{pmcid[:7]}/{pmcid}"
        blobs = _make_blobs(pmcid, login, pmid=pmid, doi=doi)
        remote, sha, files = _make_bare_pr_remote(tmp_path, repo, folder, blobs, pr_number=pr_num)
        pr = _pr(pr_num, author=login, author_id=uid, head_sha=sha, body=f"Paper: {pmcid}\nBlocked: none\n")
        api = _GateAPI(pr, files, open_prs=[pr])
        out = gate.run_check(
            api,
            repo,
            pr_num,
            "pull_request_target",
            expected_sha=sha,
            remote_url=remote,
            allow_local_remote=True,
            stage_runner=_stub_stage_ok,
        )
        assert out is not None and out["verdict"] == "merge", gate.decode_summary(out["summary_b64"])


def test_gate_high_conflict_stats_fails_loudly_on_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    # Invalid review file in papers/ warns and is skipped without stalling new-paper gates (N3).
    bad_dir = repo / "papers" / "PMC9100" / "PMC9100009" / "reviews"
    bad_dir.mkdir(parents=True)
    (repo / "papers" / "PMC9100" / "PMC9100009" / "paper.yaml").write_text(
        "paper_id: PMC9100009\nprovenance:\n  contributor: alice-bio\n", encoding="utf-8"
    )
    (repo / "papers" / "PMC9100" / "PMC9100009" / "claims.yaml").write_text(
        "claims:\n  - claim_id: PMC9100009.c01\n", encoding="utf-8"
    )
    (bad_dir / "rev-1.yaml").write_text("not: valid: review\n", encoding="utf-8")

    pmcid = "PMC9100084"
    folder = f"papers/{pmcid[:7]}/{pmcid}"
    blobs = _make_blobs(pmcid, "alice-bio", pmid="9100084", doi="10.1000/k348.84")
    remote, sha, files = _make_bare_pr_remote(tmp_path, repo, folder, blobs, pr_number=84)
    pr = _pr(84, author="alice-bio", author_id=1001, head_sha=sha, body=f"Paper: {pmcid}\nBlocked: none\n")
    api = _GateAPI(pr, files, open_prs=[pr])

    out = gate.run_check(
        api,
        repo,
        84,
        "pull_request_target",
        expected_sha=sha,
        remote_url=remote,
        allow_local_remote=True,
        stage_runner=_stub_stage_ok,
    )
    assert out is not None and out["verdict"] == "merge"
    assert gate.decode_summary(out["summary_b64"])["conflict_stats_invalid_reviews"] == 1
    assert "1 invalid review(s) skipped" in capsys.readouterr().err

    # Missing papers/ directory still fails loudly
    with pytest.raises(gate.GateError, match="missing"):
        gate._load_contributor_conflict_stats(tmp_path / "nonexistent_repo")

    # Unexpected failure (e.g. HistoryUnavailable) still raises GateError
    monkeypatch.setattr(reviews, "contributor_conflict_stats", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(gate.GateError, match="failed to load contributor review-conflict stats"):
        gate._load_contributor_conflict_stats(repo)


# ---------------------------------------------------------------- 3. Daily triage review-conflict digest


def test_triage_intake_includes_review_conflicts_digest_and_pr_backpressure(tmp_path: Path, session_reg: Any) -> None:
    papers = tmp_path / "papers"
    papers.mkdir()
    # alice: 10 + 5 = 15 checked, 4 conflicts across 2 plant-catching reviewers (recent 2026-12-13) -> hold
    _write_reviewed_paper(
        papers,
        "PMC9100001",
        contributor="alice-bio",
        n_claims=10,
        verdicts_by_reviewer=[("rev-1", 2001, ["conflicts"] * 3, "2026-12-13")],
    )
    _write_reviewed_paper(
        papers,
        "PMC9100011",
        contributor="alice-bio",
        n_claims=5,
        verdicts_by_reviewer=[("rev-2", 2002, ["conflicts"], "2026-12-13")],
    )
    # bob: 10 + 6 = 16 checked, 3 conflicts (old 2026-11-01) -> approaching, outside 7-day recent claims window
    _write_reviewed_paper(
        papers,
        "PMC9100002",
        contributor="bob-bio",
        n_claims=10,
        verdicts_by_reviewer=[("rev-1", 2001, ["conflicts"] * 3, "2026-11-01")],
    )
    _write_reviewed_paper(
        papers,
        "PMC9100012",
        contributor="bob-bio",
        n_claims=6,
        verdicts_by_reviewer=[("rev-1", 2001, [], "2026-11-01")],
    )

    prs = (
        [_pr(i, author="alice-bio", author_id=1001, draft=True) for i in range(1, 11)]
        + [_pr(i, author="alice-bio", author_id=1001, labels=[gate.FAILED_LABEL]) for i in range(11, 21)]
        + [_pr(99, author="alice-bio", author_id=1001, labels=[gate.BACKPRESSURE_LABEL])]
        + [_pr(100, author="bob-bio", author_id=1002, labels=[gate.FAILED_LABEL])]
    )

    report = triage_intake.triage_intake(
        issues=[],
        prs=prs,
        reg=session_reg,
        repo_root=REPO_ROOT,
        papers_root=papers,
        repo="Harlan144/Agents4Bio",
        now=NOW,
    )
    counts = report["counts"]
    assert counts["high_conflict_contributors_hold"] == 1
    assert counts["high_conflict_contributors_approaching"] == 1
    assert counts["recent_conflicted_claims"] == 4
    assert counts["open_failing_or_draft_prs_contributors_at_cap"] == 1

    digest = report["review_conflicts_digest"]
    thresh = digest["contributors_at_or_approaching_threshold"]
    assert [(r["contributor"], r["status"]) for r in thresh] == [
        ("alice-bio", "hold"),
        ("bob-bio", "approaching"),
    ]
    recent = digest["recent_conflicted_claims"]
    assert len(recent) == 4
    assert {r["paper_id"] for r in recent} == {"PMC9100001", "PMC9100011"}
    assert all(r["reviewed_at"] == "2026-12-13" and r["resolved"] is False for r in recent)

    top_prs = digest["top_open_failing_or_draft_pr_contributors"]
    assert top_prs[0]["contributor"] == "alice-bio"
    assert top_prs[0]["failing_or_draft_prs"] == 20
    assert top_prs[0]["draft_prs"] == 10
    assert top_prs[0]["failed_prs"] == 10
    assert top_prs[0]["backpressure_prs"] == 1
    assert top_prs[0]["at_cap"] is True
    assert top_prs[1]["contributor"] == "bob-bio"
    assert top_prs[1]["failing_or_draft_prs"] == 1
    assert top_prs[1]["at_cap"] is False

    # Public issue markdown MUST contain aggregate counts/overall rate only — zero logins or per-contributor hold rates!
    public_md = triage_intake.render_intake_markdown(report)
    assert "## 6. Review Conflicts Digest" in public_md
    assert "at hold: 1, approaching: 1" in public_md
    assert "22.6% overall" in public_md
    assert "hold conflict rates" not in public_md
    assert "26.7%" not in public_md
    for login in ("alice-bio", "bob-bio", "rev-1", "rev-2"):
        assert login not in public_md

    # Artifact markdown retains the full per-login breakdown.
    artifact_md = triage_intake.render_intake_artifact_markdown(report)
    assert "## 6. Review Conflicts Digest" in artifact_md
    assert "alice-bio" in artifact_md and "bob-bio" in artifact_md
    assert "rev-1" in artifact_md and "rev-2" in artifact_md
    assert "PMC9100001.c01" in artifact_md
    assert "2026-12-13" in artifact_md

    # Fail loudly when --papers-root is missing
    with pytest.raises(triage_intake.IntakeTriageError, match="papers directory not found"):
        triage_intake.triage_intake(issues=[], reg=session_reg, repo_root=REPO_ROOT, papers_root=tmp_path / "missing_papers")


def test_triage_intake_excludes_empty_reviewed_at_from_recent_conflicts(
    tmp_path: Path, session_reg: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers = tmp_path / "papers"
    papers.mkdir()
    monkeypatch.setattr(
        reviews,
        "review_conflicts_snapshot",
        lambda *_a, **_kw: {
            "contributors": {},
            "conflicted_claims": [
                {
                    "paper_id": "PMC9100001",
                    "claim_id": "PMC9100001.c01",
                    "contributor": "alice-bio",
                    "reviewer": "rev-1",
                    "reviewed_at": "",
                    "current": True,
                    "reviews_differ": False,
                },
                {
                    "paper_id": "PMC9100002",
                    "claim_id": "PMC9100002.c01",
                    "contributor": "alice-bio",
                    "reviewer": "rev-1",
                    "reviewed_at": "2026-12-13",
                    "current": True,
                    "reviews_differ": False,
                },
            ],
        },
    )
    report = triage_intake.triage_intake(
        issues=[],
        prs=[],
        reg=session_reg,
        repo_root=REPO_ROOT,
        papers_root=papers,
        repo="Harlan144/Agents4Bio",
        now=NOW,
    )
    recent = report["review_conflicts_digest"]["recent_conflicted_claims"]
    assert [r["paper_id"] for r in recent] == ["PMC9100002"]
    assert report["counts"]["recent_conflicted_claims"] == 1


def test_triage_intake_cli_fetch_open_prs_and_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    papers = tmp_path / "papers"
    papers.mkdir()
    recent_day = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
    _write_reviewed_paper(
        papers,
        "PMC9100001",
        contributor="alice-bio",
        n_claims=10,
        verdicts_by_reviewer=[("rev-1", 2001, ["conflicts"] * 2, recent_day)],
    )
    _write_reviewed_paper(
        papers,
        "PMC9100011",
        contributor="alice-bio",
        n_claims=5,
        verdicts_by_reviewer=[("rev-2", 2002, ["conflicts"], recent_day)],
    )
    pulls = [
        _pr(201, author="alice-bio", author_id=1001, labels=["needs-owner", gate.FAILED_LABEL]),
        _pr(202, author="alice-bio", author_id=1001, draft=True),
    ]
    fetched_urls: list[str] = []

    def _fake_get_json(url: str) -> Any:
        fetched_urls.append(url)
        if "/issues?" in url:
            return []
        if "/pulls?" in url:
            return pulls
        raise AssertionError(f"unexpected URL: {url}")

    monkeypatch.setattr(triage_intake, "_http_get_json", _fake_get_json)
    json_out = tmp_path / "triage.json"
    md_out = tmp_path / "triage.md"
    rc = triage_intake.main([
        "--repo",
        "Harlan144/Agents4Bio",
        "--include-needs-owner-prs",
        "--papers-root",
        str(papers),
        "--format",
        "json",
        "--json-out",
        str(json_out),
        "--markdown-out",
        str(md_out),
    ])
    assert rc == 0, capsys.readouterr().err
    assert len(fetched_urls) == 2
    data = json.loads(json_out.read_text(encoding="utf-8"))
    assert data["counts"]["needs_owner_prs"] == 1
    assert data["counts"]["high_conflict_contributors_hold"] == 1
    assert data["counts"]["recent_conflicted_claims"] == 3
    assert data["review_conflicts_digest"]["top_open_failing_or_draft_pr_contributors"][0]["failing_or_draft_prs"] == 2
    assert "Review Conflicts Digest" in md_out.read_text(encoding="utf-8")


# ---------------------------------------------------------------- 4. KAN-348 R4 rulings (Items 87 & 88b + N10)


def test_single_reviewer_20_of_20_conflicts_and_missed_plant_never_trigger_hold(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    # 20/20 conflicts from a single plant-catching reviewer (rev-1) -> must NOT hold!
    _write_reviewed_paper(
        repo / "papers",
        "PMC9100101",
        contributor="alice-bio",
        n_claims=10,
        verdicts_by_reviewer=[("rev-1", 2001, ["conflicts"] * 10, "2026-12-13")],
    )
    _write_reviewed_paper(
        repo / "papers",
        "PMC9100102",
        contributor="alice-bio",
        n_claims=10,
        verdicts_by_reviewer=[("rev-1", 2001, ["conflicts"] * 10, "2026-12-13")],
    )
    # A second reviewer (rev-miss) who missed the planted check must NOT count toward distinct reviewers or hold!
    _write_reviewed_paper(
        repo / "papers",
        "PMC9100103",
        contributor="alice-bio",
        n_claims=10,
        verdicts_by_reviewer=[("rev-miss", 2009, ["conflicts"] * 10, "2026-12-13")],
        missed_plant_reviewers={"rev-miss"},
    )
    run_git(repo, "add", "papers")
    run_git(repo, "commit", "-qm", "seed single-reviewer + missed-plant reviews")

    stats = reviews.contributor_conflict_stats(repo / "papers")
    row = stats["alice-bio"]
    assert row["checked_claims"] == 20
    assert row["conflicted_claims"] == 20
    assert row["distinct_conflicting_reviewers"] == 1
    assert row["high_conflict_hold"] is False
    assert reviews.is_high_conflict_contributor(row) is False

    # Gate allows new paper PR from alice-bio to merge!
    pmcid = "PMC9100180"
    folder = f"papers/{pmcid[:7]}/{pmcid}"
    blobs = _make_blobs(pmcid, "alice-bio", pmid="9100180", doi="10.1000/k348.180")
    remote, sha, files = _make_bare_pr_remote(tmp_path, repo, folder, blobs, pr_number=180)
    pr = _pr(180, author="alice-bio", author_id=1001, head_sha=sha, body=f"Paper: {pmcid}\nBlocked: none\n")
    out = gate.run_check(
        _GateAPI(pr, files, open_prs=[pr]),
        repo,
        180,
        "pull_request_target",
        expected_sha=sha,
        remote_url=remote,
        allow_local_remote=True,
        stage_runner=_stub_stage_ok,
    )
    assert out is not None and out["verdict"] == "merge", gate.decode_summary(out["summary_b64"])


def test_edit_pr_not_held_and_fixing_or_removing_conflicted_claims_lifts_hold(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    pmcid = "PMC9100201"
    folder_rel = f"papers/{pmcid[:7]}/{pmcid}"
    folder = repo / folder_rel
    folder.mkdir(parents=True)

    claims_v1 = [
        {"claim_id": f"{pmcid}.c{i:02d}", "direction": "increase"}
        for i in range(1, 11)
    ]
    claims_v1_bytes = yaml.safe_dump({"schema_version": "0.4", "claims": claims_v1}, sort_keys=False).encode("utf-8")
    chash_v1 = claims_content_sha256(claims_v1_bytes)
    raw_sha_v1 = hashlib.sha256(claims_v1_bytes).hexdigest()

    (folder / "paper.yaml").write_text(
        f"schema_version: '0.4'\npaper_id: {pmcid}\npmcid: {pmcid}\npmid: '9100201'\ndoi: 10.1000/k348.201\n"
        f"kind: research\ntitle: Test paper {pmcid}\nyear: 2026\naccess_status: open_access_reuse\n"
        f"license: CC-BY-4.0\nprovenance:\n  contributor: alice-bio\n",
        encoding="utf-8",
    )
    (folder / "experiments.yaml").write_text("schema_version: '0.4'\nexperiments: []\n", encoding="utf-8")
    (folder / "claims.yaml").write_bytes(claims_v1_bytes)
    (folder / "reviews").mkdir()

    # Two distinct plant-catching reviewers both conflict on c01 and c02 (4/20 = 20.0% across 2 reviewers -> HOLD).
    for rev_login, rev_id, conflicts_on in (
        ("rev-1", 2001, {f"{pmcid}.c01", f"{pmcid}.c02"}),
        ("rev-2", 2002, {f"{pmcid}.c01", f"{pmcid}.c02"}),
    ):
        sampled = reviews.review_task(pmcid, rev_id, claims_v1)
        plant = reviews.planted_check(pmcid, rev_id, claims_v1)
        plant_id = plant["claim_id"] if plant else None
        items = []
        for cl in sampled:
            cid = cl["claim_id"]
            if cid == plant_id:
                items.append({
                    "claim_id": cid,
                    "verdict": "conflicts",
                    "quote": "Source quote from paper.",
                    "where": "Results",
                    "note": "Planted check caught.",
                })
            elif cid in conflicts_on:
                items.append({
                    "claim_id": cid,
                    "verdict": "conflicts",
                    "quote": "Source quote from paper.",
                    "where": "Results",
                    "note": "Opposite direction.",
                })
            else:
                items.append({
                    "claim_id": cid,
                    "verdict": "agrees",
                    "quote": "Source quote from paper.",
                    "where": "Results",
                })
        rdoc = {
            "schema_version": "review-0.1",
            "paper_id": pmcid,
            "claims_sha256": raw_sha_v1,
            "claims_content_sha256": chash_v1,
            "provenance": {
                "reviewer": rev_login,
                "reviewer_id": rev_id,
                "model": "test-pipeline",
                "reviewed_at": "2026-12-13",
            },
            "verdicts": items,
        }
        (folder / "reviews" / f"{rev_login}.yaml").write_text(yaml.safe_dump(rdoc, sort_keys=False), encoding="utf-8")

    run_git(repo, "add", "papers")
    run_git(repo, "commit", "-qm", "seed held paper and two reviews")

    stats0 = reviews.contributor_conflict_stats(repo / "papers")["alice-bio"]
    assert stats0["checked_claims"] == 20
    assert stats0["conflicted_claims"] == 4
    assert stats0["resolved_conflicts"] == 0
    assert stats0["distinct_conflicting_reviewers"] == 2
    assert stats0["high_conflict_hold"] is True

    # Held contributor's edit PR is NOT blocked by the high-conflict hold!
    claims_fix_c01 = [
        {"claim_id": f"{pmcid}.c{i:02d}", "direction": "decrease" if i == 1 else "increase"}
        for i in range(1, 11)
    ]
    bytes_fix_c01 = yaml.safe_dump({"schema_version": "0.4", "claims": claims_fix_c01}, sort_keys=False).encode("utf-8")

    bare_edit = tmp_path / "remote_edit_210.git"
    run_git(tmp_path, "clone", "--bare", str(repo), str(bare_edit))
    work_edit = tmp_path / "work_edit_210"
    run_git(tmp_path, "clone", str(bare_edit), str(work_edit))
    run_git(work_edit, "config", "user.name", "Submitter")
    run_git(work_edit, "config", "user.email", "user@example.org")
    run_git(work_edit, "checkout", "-b", "pr-210")
    (work_edit / folder_rel / "claims.yaml").write_bytes(bytes_fix_c01)
    run_git(work_edit, "add", "-A")
    run_git(work_edit, "commit", "-qm", "fix conflicted claim c01")
    sha_edit = run_git(work_edit, "rev-parse", "HEAD")
    run_git(work_edit, "push", "origin", "HEAD:refs/pull/210/head")
    blob_sha_edit = run_git(work_edit, "rev-parse", f"HEAD:{folder_rel}/claims.yaml")
    edit_files = [{"filename": f"{folder_rel}/claims.yaml", "status": "modified", "sha": blob_sha_edit}]
    pr_edit = {
        **_pr(
            210,
            author="alice-bio",
            author_id=1001,
            head_sha=sha_edit,
            body=f"Paper: {pmcid}\nBlocked: none\n",
            title=f"Edit {pmcid}",
        ),
        "changed_files": 1,
    }
    out_edit = gate.run_check(
        _GateAPI(
            pr_edit,
            edit_files,
            open_prs=[pr_edit],
            commit_pulls=[{
                "number": 1,
                "merged_at": "2026-12-10T00:00:00Z",
                "user": {"id": 1001, "login": "alice-bio", "type": "User"},
            }],
        ),
        repo,
        210,
        "pull_request_target",
        expected_sha=sha_edit,
        remote_url=str(bare_edit),
        allow_local_remote=True,
        stage_runner=_stub_stage_ok,
    )
    assert out_edit is not None and out_edit["verdict"] == "merge", gate.decode_summary(out_edit["summary_b64"])

    # (iii) Non-canonical whitespace/comment/key-order edit does NOT clear conflict record!
    ws_bytes = (
        b"# whitespace & key-order only\n"
        + yaml.safe_dump(
            {
                "claims": [{"direction": "increase", "claim_id": f"{pmcid}.c{i:02d}"} for i in range(10, 0, -1)],
                "schema_version": "0.4",
            },
            sort_keys=False,
        ).encode("utf-8")
    )
    (folder / "claims.yaml").write_bytes(ws_bytes)
    run_git(repo, "add", "papers")
    run_git(repo, "commit", "-qm", "whitespace and key order edit only")
    stats_ws = reviews.contributor_conflict_stats(repo / "papers")["alice-bio"]
    assert stats_ws["conflicted_claims"] == 4
    assert stats_ws["resolved_conflicts"] == 0
    assert stats_ws["high_conflict_hold"] is True

    # (iii) Editing an UNRELATED claim (c09) does NOT clear conflicts on c01/c02!
    claims_unrelated = [
        {"claim_id": f"{pmcid}.c{i:02d}", "direction": "decrease" if i == 9 else "increase"}
        for i in range(1, 11)
    ]
    bytes_unrel = yaml.safe_dump({"schema_version": "0.4", "claims": claims_unrelated}, sort_keys=False).encode("utf-8")
    (folder / "claims.yaml").write_bytes(bytes_unrel)
    run_git(repo, "add", "papers")
    run_git(repo, "commit", "-qm", "edit unrelated claim c09")
    stats_unrel = reviews.contributor_conflict_stats(repo / "papers")["alice-bio"]
    assert stats_unrel["conflicted_claims"] == 4
    assert stats_unrel["resolved_conflicts"] == 0
    assert stats_unrel["high_conflict_hold"] is True

    # (iv) Landing the edit fixing c01 resolves c01's 2 conflicts -> 2/20 (10%) -> hold lifts automatically!
    (folder / "claims.yaml").write_bytes(bytes_fix_c01)
    run_git(repo, "add", "papers")
    run_git(repo, "commit", "-qm", "apply c01 fix")
    snap = reviews.review_conflicts_snapshot(repo / "papers")
    stats_fixed = snap["contributors"]["alice-bio"]
    assert stats_fixed["conflicted_claims"] == 2
    assert stats_fixed["resolved_conflicts"] == 2
    assert stats_fixed["historical_conflicts"] == 4
    assert stats_fixed["distinct_conflicting_reviewers"] == 2
    assert stats_fixed["high_conflict_hold"] is False
    resolved_by_cid = {(c["claim_id"], c["reviewer"]): c["resolved"] for c in snap["conflicted_claims"]}
    assert resolved_by_cid[(f"{pmcid}.c01", "rev-1")] is True
    assert resolved_by_cid[(f"{pmcid}.c01", "rev-2")] is True
    assert resolved_by_cid[(f"{pmcid}.c02", "rev-1")] is False
    assert resolved_by_cid[(f"{pmcid}.c02", "rev-2")] is False

    # Subsequent new paper PR by alice-bio now merges cleanly!
    pmcid_new = "PMC9100280"
    blobs_new = _make_blobs(pmcid_new, "alice-bio", pmid="9100280", doi="10.1000/k348.280")
    remote_new, sha_new, files_new = _make_bare_pr_remote(
        tmp_path, repo, f"papers/{pmcid_new[:7]}/{pmcid_new}", blobs_new, pr_number=280
    )
    pr_new = _pr(280, author="alice-bio", author_id=1001, head_sha=sha_new, body=f"Paper: {pmcid_new}\nBlocked: none\n")
    out_new = gate.run_check(
        _GateAPI(pr_new, files_new, open_prs=[pr_new]),
        repo,
        280,
        "pull_request_target",
        expected_sha=sha_new,
        remote_url=remote_new,
        allow_local_remote=True,
        stage_runner=_stub_stage_ok,
    )
    assert out_new is not None and out_new["verdict"] == "merge", gate.decode_summary(out_new["summary_b64"])

    # (iv) Removing remaining conflicted claim c02 clears all conflicts and clears approaching status too.
    claims_removed_c02 = [c for c in claims_fix_c01 if c["claim_id"] != f"{pmcid}.c02"]
    bytes_rem = yaml.safe_dump({"schema_version": "0.4", "claims": claims_removed_c02}, sort_keys=False).encode("utf-8")
    (folder / "claims.yaml").write_bytes(bytes_rem)
    run_git(repo, "add", "papers")
    run_git(repo, "commit", "-qm", "remove conflicted claim c02")
    stats_rem = reviews.contributor_conflict_stats(repo / "papers")["alice-bio"]
    assert stats_rem["conflicted_claims"] == 0
    assert stats_rem["resolved_conflicts"] == 4
    assert stats_rem["distinct_conflicting_reviewers"] == 0
    assert stats_rem["high_conflict_hold"] is False
    assert stats_rem["approaching_conflict_hold"] is False


def test_triage_intake_public_issue_has_no_logins_while_artifact_has_full_details(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    papers = tmp_path / "papers"
    papers.mkdir()
    recent_day = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
    _write_reviewed_paper(
        papers,
        "PMC9100301",
        contributor="alice-bio",
        n_claims=10,
        verdicts_by_reviewer=[("rev-1", 2001, ["conflicts"] * 3, recent_day)],
    )
    _write_reviewed_paper(
        papers,
        "PMC9100311",
        contributor="alice-bio",
        n_claims=5,
        verdicts_by_reviewer=[("rev-2", 2002, ["conflicts"], recent_day)],
    )
    _write_reviewed_paper(
        papers,
        "PMC9100302",
        contributor="bob-bio",
        n_claims=10,
        verdicts_by_reviewer=[("rev-1", 2001, ["conflicts"] * 3, recent_day)],
    )
    _write_reviewed_paper(
        papers,
        "PMC9100312",
        contributor="bob-bio",
        n_claims=6,
        verdicts_by_reviewer=[("rev-1", 2001, [], recent_day)],
    )
    pulls = [
        _pr(301, author="alice-bio", author_id=1001, labels=["needs-owner", gate.FAILED_LABEL]),
        _pr(302, author="carol-bio", author_id=1003, draft=True),
    ]
    posted_issues: list[dict[str, Any]] = []

    def _fake_get_json(url: str) -> Any:
        if "/issues?" in url:
            return []
        if "/pulls?" in url:
            return pulls
        raise AssertionError(f"unexpected URL: {url}")

    def _fake_write_json(method: str, url: str, payload: dict[str, Any]) -> dict[str, Any]:
        posted_issues.append({"method": method, "url": url, "payload": payload})
        return {"number": 999, "html_url": "https://github.com/Harlan144/Agents4Bio/issues/999"}

    monkeypatch.setattr(triage_intake, "_http_get_json", _fake_get_json)
    monkeypatch.setattr(triage_intake, "_github_write_json", _fake_write_json)

    step_summary = tmp_path / "step_summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(step_summary))
    json_out = tmp_path / "artifact" / "intake_triage.json"
    md_out = tmp_path / "artifact" / "intake_triage.md"
    rc = triage_intake.main([
        "--repo",
        "Harlan144/Agents4Bio",
        "--include-needs-owner-prs",
        "--papers-root",
        str(papers),
        "--format",
        "markdown",
        "--json-out",
        str(json_out),
        "--markdown-out",
        str(md_out),
        "--open-or-update-summary",
    ])
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    assert len(posted_issues) == 1
    public_title = str(posted_issues[0]["payload"]["title"])
    public_body = str(posted_issues[0]["payload"]["body"])
    cli_stdout = captured.out

    # Public issue title/body AND Actions stdout MUST contain zero logins, zero JSON, and zero per-contributor hold rates!
    assert cli_stdout == public_body
    assert not cli_stdout.lstrip().startswith("{")
    assert "contributors_at_or_approaching_threshold" not in cli_stdout
    assert not step_summary.exists()
    for text in (public_title, public_body, cli_stdout):
        for login in ("alice-bio", "bob-bio", "carol-bio", "rev-1", "rev-2"):
            assert login not in text
    assert "## 7. Review Conflicts Digest" in public_body
    assert "at hold: 1, approaching: 1" in public_body
    assert "22.6% overall" in public_body
    assert "hold conflict rates" not in public_body
    assert "26.7%" not in public_body

    # Workflow artifact files (JSON + Markdown) MUST contain the full per-login breakdown.
    artifact_md = md_out.read_text(encoding="utf-8")
    artifact_json = json.loads(json_out.read_text(encoding="utf-8"))
    for login in ("alice-bio", "bob-bio", "carol-bio", "rev-1", "rev-2"):
        assert login in artifact_md
    assert artifact_json["needs_owner_prs"][0]["author"] == "alice-bio"
    assert [r["contributor"] for r in artifact_json["review_conflicts_digest"]["contributors_at_or_approaching_threshold"]] == [
        "alice-bio",
        "bob-bio",
    ]
    assert {r["reviewer"] for r in artifact_json["review_conflicts_digest"]["recent_conflicted_claims"]} == {"rev-1", "rev-2"}

    # Artifact docstring accurately notes public-repo artifact access (never claims private workflow artifacts).
    art_doc = triage_intake.render_intake_artifact_markdown.__doc__ or ""
    assert "private workflow artifact" not in art_doc.lower()
    assert "signed-in" in art_doc.lower()

    # Workflow uses --format markdown (never JSON or GITHUB_STEP_SUMMARY) and uploads artifacts with 14d retention.
    wf_raw = (REPO_ROOT / ".github" / "workflows" / "daily_issue_triage.yml").read_text(encoding="utf-8")
    assert "GITHUB_STEP_SUMMARY" not in wf_raw
    wf_doc = yaml.safe_load(wf_raw)
    triage_steps = wf_doc["jobs"]["triage"]["steps"]
    run_steps = [s for s in triage_steps if "scripts/triage_intake.py" in str(s.get("run", ""))]
    assert len(run_steps) == 1
    run_cmd = str(run_steps[0]["run"])
    assert "--format markdown" in run_cmd
    assert "--format json" not in run_cmd
    assert re.search(r"(?:^|\s)--json(?:\s|$)", run_cmd) is None
    upload_steps = [s for s in triage_steps if str(s.get("uses", "")).startswith("actions/upload-artifact@")]
    assert len(upload_steps) == 1
    assert upload_steps[0]["with"]["retention-days"] == 14
    assert "_triage_work/intake_triage.json" in upload_steps[0]["with"]["path"]
    assert "_triage_work/intake_triage.md" in upload_steps[0]["with"]["path"]


def test_prod_github_api_author_search_overflow_falls_back_to_draft_and_failed_queries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    pmcid = "PMC9100401"
    folder = f"papers/{pmcid[:7]}/{pmcid}"
    blobs = _make_blobs(pmcid, "alice-bio", pmid="9100401", doi="10.1000/k348.401")
    remote, head_sha, files = _make_bare_pr_remote(tmp_path, repo, folder, blobs, pr_number=401)
    pr401 = _pr(401, head_sha=head_sha, body=f"Paper: {pmcid}\nBlocked: none\n")
    full_page = [_pr(10_000 + i, draft=False, labels=["needs-owner"]) for i in range(100)]

    # Author with >1000 open needs-owner PRs and 0 draft/failed PRs -> goes straight to 2 narrowed queries -> allowed!
    api_needs_owner = gate.GitHubAPI("Harlan144/Agents4Bio", token="fake-token")
    search_paths_ok: list[str] = []

    def _req_needs_owner(method: str, path: str, *_a: Any, **_kw: Any) -> tuple[int, Any]:
        if path == "/repos/Harlan144/Agents4Bio/pulls/401":
            return 200, pr401
        if path.startswith("/repos/Harlan144/Agents4Bio/pulls/401/files"):
            return 200, files
        if path.startswith("/repos/Harlan144/Agents4Bio/pulls?"):
            return 200, full_page
        if path.startswith("/search/issues?"):
            search_paths_ok.append(path)
            if "is%3Adraft" in path or "paper-gate-failed" in path:
                return 200, {"total_count": 0, "items": []}
            raise AssertionError(f"unexpected un-narrowed search query: {path}")
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(api_needs_owner, "request", _req_needs_owner)
    out_ok = gate.run_check(
        api_needs_owner,
        repo,
        401,
        "pull_request_target",
        expected_sha=head_sha,
        remote_url=remote,
        allow_local_remote=True,
        stage_runner=_stub_stage_ok,
    )
    assert out_ok is not None and out_ok["verdict"] == "merge"
    assert len(search_paths_ok) == 2

    # Author with >1000 open draft PRs -> narrowed draft query catches >= 20 drafts in 2 search calls -> backpressure!
    api_draft_flood = gate.GitHubAPI("Harlan144/Agents4Bio", token="fake-token")
    draft_page = [_pr(20_000 + i, draft=True) for i in range(100)]
    search_paths_draft: list[str] = []

    def _req_draft_flood(method: str, path: str, *_a: Any, **_kw: Any) -> tuple[int, Any]:
        if path == "/repos/Harlan144/Agents4Bio/pulls/401":
            return 200, pr401
        if path.startswith("/repos/Harlan144/Agents4Bio/pulls/401/files"):
            return 200, files
        if path.startswith("/repos/Harlan144/Agents4Bio/pulls?"):
            return 200, draft_page
        if path.startswith("/search/issues?"):
            search_paths_draft.append(path)
            if "is%3Adraft" in path:
                return 200, {"total_count": 1005, "items": draft_page}
            if "paper-gate-failed" in path:
                return 200, {"total_count": 0, "items": []}
            raise AssertionError(f"unexpected un-narrowed search query: {path}")
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(api_draft_flood, "request", _req_draft_flood)
    out_bp = gate.run_check(
        api_draft_flood,
        repo,
        401,
        "pull_request_target",
        expected_sha=head_sha,
        remote_url=remote,
        allow_local_remote=True,
        stage_runner=_stub_stage_ok,
    )
    assert out_bp is not None and out_bp["verdict"] == "fail"
    assert gate.decode_summary(out_bp["summary_b64"])["backpressure"] is True
    assert len(search_paths_draft) == 2

    # Author with 0 drafts and >= 20 non-draft paper-gate-failed PRs -> narrowed failed-label query catches -> backpressure!
    api_failed_flood = gate.GitHubAPI("Harlan144/Agents4Bio", token="fake-token")
    failed_prs = [_pr(30_000 + i, draft=False, labels=[gate.FAILED_LABEL]) for i in range(25)]

    def _req_failed_flood(method: str, path: str, *_a: Any, **_kw: Any) -> tuple[int, Any]:
        if path == "/repos/Harlan144/Agents4Bio/pulls/401":
            return 200, pr401
        if path.startswith("/repos/Harlan144/Agents4Bio/pulls/401/files"):
            return 200, files
        if path.startswith("/repos/Harlan144/Agents4Bio/pulls?"):
            return 200, full_page
        if path.startswith("/search/issues?"):
            if "is%3Adraft" in path:
                return 200, {"total_count": 0, "items": []}
            if "paper-gate-failed" in path:
                return 200, {"total_count": 25, "items": failed_prs}
            raise AssertionError(f"unexpected un-narrowed search query: {path}")
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(api_failed_flood, "request", _req_failed_flood)
    out_failed_bp = gate.run_check(
        api_failed_flood,
        repo,
        401,
        "pull_request_target",
        expected_sha=head_sha,
        remote_url=remote,
        allow_local_remote=True,
        stage_runner=_stub_stage_ok,
    )
    assert out_failed_bp is not None and out_failed_bp["verdict"] == "fail"
    assert gate.decode_summary(out_failed_bp["summary_b64"])["backpressure"] is True

    # GitHub search timeout (incomplete_results=True) fails cleanly into cap-skip warning instead of silent undercount.
    api_incomplete = gate.GitHubAPI("Harlan144/Agents4Bio", token="fake-token")

    def _req_incomplete(method: str, path: str, *_a: Any, **_kw: Any) -> tuple[int, Any]:
        if path == "/repos/Harlan144/Agents4Bio/pulls/401":
            return 200, pr401
        if path.startswith("/repos/Harlan144/Agents4Bio/pulls/401/files"):
            return 200, files
        if path.startswith("/repos/Harlan144/Agents4Bio/pulls?"):
            return 200, full_page
        if path.startswith("/search/issues?"):
            return 200, {"total_count": 0, "incomplete_results": True, "items": []}
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(api_incomplete, "request", _req_incomplete)
    out_inc = gate.run_check(
        api_incomplete,
        repo,
        401,
        "pull_request_target",
        expected_sha=head_sha,
        remote_url=remote,
        allow_local_remote=True,
        stage_runner=_stub_stage_ok,
    )
    assert out_inc is not None and out_inc["verdict"] == "merge"
    inc_sum = gate.decode_summary(out_inc["summary_b64"])
    assert inc_sum["open_pr_cap_skipped"] is True
    assert "incomplete results" in inc_sum["open_pr_cap_skip_reason"]


def test_high_conflict_hold_requires_two_agreeing_plant_catching_reviewers_to_clear(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    # 20 checked claims: rev-1 and rev-2 (both plant-catching) conflict on c01..c03 -> 6/20 = 30.0% (HOLD).
    _write_reviewed_paper(
        repo / "papers",
        "PMC9100501",
        contributor="alice-bio",
        n_claims=10,
        verdicts_by_reviewer=[
            ("rev-1", 2001, ["conflicts"] * 3, "2026-12-13"),
            ("rev-2", 2002, ["conflicts"] * 3, "2026-12-13"),
        ],
    )
    run_git(repo, "add", "papers")
    run_git(repo, "commit", "-qm", "seed 2-hostile-reviewer hold")

    stats0 = reviews.contributor_conflict_stats(repo / "papers")["alice-bio"]
    assert stats0["checked_claims"] == 20
    assert stats0["conflicted_claims"] == 6
    assert stats0["conflicts_reviews_differ"] == 0
    assert stats0["distinct_conflicting_reviewers"] == 2
    assert stats0["high_conflict_hold"] is True

    # 1 plant-catching agreeing reviewer (rev-3) -> 6/30 = 20.0%, does NOT neutralize conflicts or lift the hold!
    _write_reviewed_paper(
        repo / "papers",
        "PMC9100501",
        contributor="alice-bio",
        n_claims=10,
        verdicts_by_reviewer=[
            ("rev-1", 2001, ["conflicts"] * 3, "2026-12-13"),
            ("rev-2", 2002, ["conflicts"] * 3, "2026-12-13"),
            ("rev-3", 2003, ["agrees"] * 3, "2026-12-13"),
        ],
    )
    run_git(repo, "add", "papers")
    run_git(repo, "commit", "-qm", "add 1 agreeing plant-catching reviewer")

    stats1 = reviews.contributor_conflict_stats(repo / "papers")["alice-bio"]
    assert stats1["checked_claims"] == 30
    assert stats1["conflicted_claims"] == 6
    assert stats1["conflicts_reviews_differ"] == 0
    assert stats1["distinct_conflicting_reviewers"] == 2
    assert stats1["high_conflict_hold"] is True

    # Adding a missed-plant agreeing reviewer does NOT count toward the 2 agreeing reviewers!
    _write_reviewed_paper(
        repo / "papers",
        "PMC9100501",
        contributor="alice-bio",
        n_claims=10,
        verdicts_by_reviewer=[
            ("rev-1", 2001, ["conflicts"] * 3, "2026-12-13"),
            ("rev-2", 2002, ["conflicts"] * 3, "2026-12-13"),
            ("rev-3", 2003, ["agrees"] * 3, "2026-12-13"),
            ("rev-miss", 2009, ["agrees"] * 3, "2026-12-13"),
        ],
        missed_plant_reviewers={"rev-miss"},
    )
    run_git(repo, "add", "papers")
    run_git(repo, "commit", "-qm", "add missed-plant agreeing reviewer")

    stats_miss = reviews.contributor_conflict_stats(repo / "papers")["alice-bio"]
    assert stats_miss["checked_claims"] == 30
    assert stats_miss["conflicted_claims"] == 6
    assert stats_miss["conflicts_reviews_differ"] == 0
    assert stats_miss["high_conflict_hold"] is True

    pmcid_held = "PMC9100580"
    blobs_held = _make_blobs(pmcid_held, "alice-bio", pmid="9100580", doi="10.1000/k348.580")
    remote_h, sha_h, files_h = _make_bare_pr_remote(
        tmp_path, repo, f"papers/{pmcid_held[:7]}/{pmcid_held}", blobs_held, pr_number=580
    )
    pr_h = _pr(580, author="alice-bio", author_id=1001, head_sha=sha_h, body=f"Paper: {pmcid_held}\nBlocked: none\n")
    out_held = gate.run_check(
        _GateAPI(pr_h, files_h, open_prs=[pr_h]),
        repo,
        580,
        "pull_request_target",
        expected_sha=sha_h,
        remote_url=remote_h,
        allow_local_remote=True,
        stage_runner=_stub_stage_ok,
    )
    assert out_held is not None and out_held["verdict"] == "flag"
    assert gate.decode_summary(out_held["summary_b64"])["results"][0]["subtype"] == "high_conflict_hold"

    # A 2nd distinct plant-catching agreeing reviewer (rev-4) DOES neutralize into reviews_differ and lift the hold!
    _write_reviewed_paper(
        repo / "papers",
        "PMC9100501",
        contributor="alice-bio",
        n_claims=10,
        verdicts_by_reviewer=[
            ("rev-1", 2001, ["conflicts"] * 3, "2026-12-13"),
            ("rev-2", 2002, ["conflicts"] * 3, "2026-12-13"),
            ("rev-3", 2003, ["agrees"] * 3, "2026-12-13"),
            ("rev-4", 2004, ["agrees"] * 3, "2026-12-13"),
        ],
    )
    run_git(repo, "add", "papers")
    run_git(repo, "commit", "-qm", "add 2nd agreeing plant-catching reviewer")

    stats2 = reviews.contributor_conflict_stats(repo / "papers")["alice-bio"]
    assert stats2["checked_claims"] == 40
    assert stats2["conflicted_claims"] == 0
    assert stats2["conflicts_reviews_differ"] == 6
    assert stats2["distinct_conflicting_reviewers"] == 0
    assert stats2["high_conflict_hold"] is False

    pmcid_ok = "PMC9100581"
    blobs_ok = _make_blobs(pmcid_ok, "alice-bio", pmid="9100581", doi="10.1000/k348.581")
    remote_ok, sha_ok, files_ok = _make_bare_pr_remote(
        tmp_path, repo, f"papers/{pmcid_ok[:7]}/{pmcid_ok}", blobs_ok, pr_number=581
    )
    pr_ok = _pr(581, author="alice-bio", author_id=1001, head_sha=sha_ok, body=f"Paper: {pmcid_ok}\nBlocked: none\n")
    out_ok = gate.run_check(
        _GateAPI(pr_ok, files_ok, open_prs=[pr_ok]),
        repo,
        581,
        "pull_request_target",
        expected_sha=sha_ok,
        remote_url=remote_ok,
        allow_local_remote=True,
        stage_runner=_stub_stage_ok,
    )
    assert out_ok is not None and out_ok["verdict"] == "merge", gate.decode_summary(out_ok["summary_b64"])
