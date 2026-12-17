"""KAN-349: svc-a4b multi-contributor submit-batch attribution and verification tests."""

from __future__ import annotations

import hashlib
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import ci_paper_gate as gate  # noqa: E402
from a4b import reviews  # noqa: E402
from conftest import init_git_repo as _init_repo_with_main, run_git as _git  # noqa: E402

ALICE = {"id": 101, "login": "alice-bio", "type": "User"}
BOB = {"id": 202, "login": "bob-bio", "type": "User"}
CAROL = {"id": 303, "login": "carol-bio", "type": "User"}
APP_BOT = {"id": gate.APP_BOT_ID, "login": gate.APP_BOT_LOGIN, "type": "Bot"}
GH_ACTIONS_BOT = {"id": gate.GITHUB_ACTIONS_BOT_ID, "login": gate.GITHUB_ACTIONS_BOT_LOGIN, "type": "Bot"}
READ_APP_BOT = {"id": gate.READ_APP_BOT_ID, "login": gate.READ_APP_BOT_LOGIN, "type": "Bot"}
GHOST_USER = {"id": gate.GHOST_USER_ID, "login": gate.GHOST_USER_LOGIN, "type": "User"}

PMCID_A = "PMC1111001"
PMCID_B = "PMC2222002"
PMCID_C = "PMC3333003"
FOLDER_A = f"papers/{PMCID_A[:7]}/{PMCID_A}"
FOLDER_B = f"papers/{PMCID_B[:7]}/{PMCID_B}"
FOLDER_C = f"papers/{PMCID_C[:7]}/{PMCID_C}"
SHA_OTHER = "b" * 40
QUOTE = "Synthetic grounded sentence in paper."

pytestmark = pytest.mark.usefixtures("no_network")


class _SubmitBatchFakeAPI(gate.GitHubAPI):
    def __init__(
        self,
        repo: str = "Harlan144/Agents4Bio",
        *,
        pr: dict[str, Any] | None = None,
        prs_by_number: dict[int, dict[str, Any]] | None = None,
        files: list[dict[str, Any]] | None = None,
        commit_pulls: dict[str, list[dict[str, Any]]] | None = None,
        pr_errors: dict[int, int] | None = None,
        main_sha: str = "",
    ) -> None:
        super().__init__(repo, token="fake-token")
        self.pr = dict(pr or {})
        self.prs_by_number = dict(prs_by_number or {})
        if self.pr and "number" in self.pr and self.pr["number"] not in self.prs_by_number:
            self.prs_by_number[int(self.pr["number"])] = self.pr
        self.files = list(files or [])
        self.commit_pulls = dict(commit_pulls or {})
        self.pr_errors = dict(pr_errors or {})
        self.main_sha = main_sha
        self.get_pr_calls: list[int] = []
        self.list_commit_pulls_calls: list[str] = []
        self.merged_calls: list[tuple[int, str, str, str]] = []

    def get_pr(self, pr_number: int) -> dict[str, Any]:
        self.get_pr_calls.append(pr_number)
        if pr_number in self.pr_errors:
            status = self.pr_errors[pr_number]
            raise gate.GitHubHTTPError(status, f"HTTP {status} for PR #{pr_number}")
        if pr_number in self.prs_by_number:
            return dict(self.prs_by_number[pr_number])
        raise gate.GitHubHTTPError(404, f"PR #{pr_number} not found")

    def list_pr_files(self, pr_number: int, max_files: int = gate.MAX_PR_FILES) -> list[dict[str, Any]]:
        return list(self.files)

    def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
        self.list_commit_pulls_calls.append(commit_sha)
        return list(self.commit_pulls.get(commit_sha, []))

    def merge_pr(self, pr_number: int, expected_sha: str, title: str, message: str) -> dict[str, Any]:
        self.merged_calls.append((pr_number, expected_sha, title, message))
        return {"sha": "c" * 40, "merged": True}

    def get_commit(self, sha: str) -> dict[str, Any]:
        return {
            "sha": sha,
            "files": [{"filename": f["filename"]} for f in self.files],
            "parents": [{"sha": self.main_sha}] if self.main_sha else [],
        }

    def list_comments(self, pr_number: int) -> list[dict[str, Any]]:
        return []

    def get_check_runs(self, ref: str) -> list[dict[str, Any]]:
        return []

    def dispatch_pages(self, ref: str) -> None:
        return None

    def dispatch_trusted_verifications(self, ref: str, inputs: dict[str, str] | None = None) -> None:
        return None


def _paper_blobs(
    pmcid: str,
    contributor: str,
    *,
    pmid: str,
    doi: str,
    n_claims: int = 1,
) -> dict[str, bytes]:
    paper = (
        'schema_version: "0.4"\n'
        f'paper_id: "{pmcid}"\n'
        "kind: research\n"
        f'pmcid: "{pmcid}"\n'
        f'pmid: "{pmid}"\n'
        f'doi: "{doi}"\n'
        'title: "Synthetic submit batch paper"\n'
        "year: 2026\n"
        'access_status: "open_access_reuse"\n'
        'license: "CC-BY-4.0"\n'
        "provenance:\n"
        f'  contributor: "{contributor}"\n'
        '  agent: "test-client"\n'
        '  model: "test-model"\n'
    ).encode("utf-8")
    experiments = b'schema_version: "0.4"\nmodels: []\n'
    claims_list = [
        {
            "claim_id": f"{pmcid}.c{idx:02d}",
            "rests_on": "text",
            "direction": "increase" if idx % 2 else "decrease",
            "locator": {"quote": QUOTE},
        }
        for idx in range(1, n_claims + 1)
    ]
    claims = yaml.safe_dump({"schema_version": "0.4", "claims": claims_list, "citations": []}, sort_keys=False).encode("utf-8")
    return {"paper.yaml": paper, "experiments.yaml": experiments, "claims.yaml": claims}


def _commit_files(repo: Path, rel_files: dict[str, bytes], message: str) -> str:
    for rel, raw in rel_files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    _git(repo, "add", "-A")
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-F", "-"],
        input=message.encode("utf-8"),
        check=True,
    )
    return _git(repo, "rev-parse", "HEAD")


def _submit_bot_pr(
    commit_sha: str,
    *,
    batch_id: str = "batch-001",
    number: int = 500,
    user: dict[str, Any] = APP_BOT,
    merged_at: str | None = "2026-12-14T00:00:00Z",
    merge_commit_sha: str | None = None,
    base_ref: str = "main",
    head_ref: str | None = None,
    head_repo_full_name: str | None = "Harlan144/Agents4Bio",
    omit_head_repo: bool = False,
) -> dict[str, Any]:
    ref = f"{gate._SUBMIT_BATCH_BRANCH_PREFIX}{batch_id}" if head_ref is None else head_ref
    head: dict[str, Any] = {"ref": ref}
    if not omit_head_repo:
        head["repo"] = None if head_repo_full_name is None else {"full_name": head_repo_full_name}
    return {
        "number": number,
        "merged_at": merged_at,
        "merge_commit_sha": commit_sha if merge_commit_sha is None else merge_commit_sha,
        "base": {"ref": base_ref},
        "head": head,
        "user": dict(user),
    }


def _submit_bot_pr_detail(
    commit_sha: str,
    *,
    merged_by: dict[str, Any] | None = APP_BOT,
    **kwargs: Any,
) -> dict[str, Any]:
    detail = _submit_bot_pr(commit_sha, **kwargs)
    if merged_by is not None:
        detail["merged_by"] = dict(merged_by)
    return detail


def _make_bare_pr_remote(
    tmp_path: Path,
    base_repo: Path,
    pr_number: int,
    files_to_write: dict[str, bytes],
) -> tuple[str, str, dict[str, str]]:
    remote = tmp_path / f"remote_{pr_number}.git"
    work = tmp_path / f"work_{pr_number}"
    subprocess.run(["git", "clone", "-q", "--bare", str(base_repo), str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(base_repo), str(work)], check=True)
    _git(work, "config", "user.name", "Contributor")
    _git(work, "config", "user.email", "user@example.org")
    _git(work, "checkout", "-qb", f"pr-{pr_number}")
    for rel, content in files_to_write.items():
        p = work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", f"PR {pr_number}")
    head_sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", str(remote), f"HEAD:refs/pull/{pr_number}/head")
    blob_shas = {rel: _git(work, "rev-parse", f"HEAD:{rel}") for rel in files_to_write}
    return str(remote), head_sha, blob_shas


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
    review_docs = {
        rel: yaml.safe_load(raw.decode("utf-8"))
        for rel, raw in raw_blobs.items()
        if rel.startswith("reviews/")
    }
    if review_docs:
        docs["reviews"] = review_docs
    return {"docs": docs, "check_paper": {"result": "passed"}}, []


def _review_bytes(folder_dir: Path, pmcid: str, user: dict[str, Any]) -> bytes:
    claims_raw = (folder_dir / "claims.yaml").read_bytes()
    exp_path = folder_dir / "experiments.yaml"
    claims = yaml.safe_load(claims_raw)["claims"]
    verdicts = [
        {"claim_id": c["claim_id"], "verdict": "agrees", "quote": QUOTE, "where": "Results"}
        for c in reviews.review_task(pmcid, user["id"], claims)
    ]
    doc = {
        "schema_version": "review-0.1",
        "paper_id": pmcid,
        "claims_sha256": hashlib.sha256(claims_raw).hexdigest(),
        "claims_content_sha256": gate.claims_content_sha256(claims_raw),
        **({"experiments_sha256": hashlib.sha256(exp_path.read_bytes()).hexdigest()} if exp_path.is_file() else {}),
        "provenance": {
            "reviewer": user["login"],
            "reviewer_id": user["id"],
            "model": "test-model",
            "reviewed_at": "2026-12-14",
        },
        "verdicts": verdicts,
    }
    return yaml.safe_dump(doc, sort_keys=False).encode("utf-8")


# ---------------------------------------------------------------- 1. parser & formatter unit tests


def test_parse_and_format_submit_batch_trailers_roundtrip() -> None:
    pairs = [(FOLDER_B, BOB["id"]), (FOLDER_A, ALICE["id"])]
    trailers = gate.format_submit_batch_attribution_trailers("batch_2026.12-01", pairs)
    assert trailers == (
        "A4B-Source-Submit: batch_2026.12-01\n"
        f"A4B-Submit-Paper: {FOLDER_A} {ALICE['id']}\n"
        f"A4B-Submit-Paper: {FOLDER_B} {BOB['id']}\n"
    )
    msg = (
        "Automated submit batch merge (2 papers).\n\n"
        "Summary paragraph.\n\n"
        "Co-authored-by: Alice <user@example.org>\n"
        + trailers
        + "\n\n"
    )
    parsed = gate.parse_submit_batch_attribution_trailers(msg)
    assert parsed == ("batch_2026.12-01", {FOLDER_A: ALICE["id"], FOLDER_B: BOB["id"]})

    # 25 papers boundary and 4-digit PMCID boundary both succeed.
    max_pairs = [(f"papers/PMC10{i:02d}/PMC10{i:02d}", 1000 + i) for i in range(25)]
    max_msg = "Batch 25\n\n" + gate.format_submit_batch_attribution_trailers("b25", max_pairs)
    parsed_25 = gate.parse_submit_batch_attribution_trailers(max_msg)
    assert parsed_25 is not None
    assert parsed_25[0] == "b25"
    assert len(parsed_25[1]) == 25


@pytest.mark.parametrize(
    "bad_msg",
    [
        "",
        "No trailers here\n",
        f"Missing source submit\n\nA4B-Submit-Paper: {FOLDER_A} {ALICE['id']}\n",
        "Zero papers\n\nA4B-Source-Submit: b1\n",
        f"Duplicate source submit\n\nA4B-Source-Submit: b1\nA4B-Source-Submit: b1\nA4B-Submit-Paper: {FOLDER_A} {ALICE['id']}\n",
        f"Conflicting source submit\n\nA4B-Source-Submit: b1\nA4B-Source-Submit: b2\nA4B-Submit-Paper: {FOLDER_A} {ALICE['id']}\n",
        f"Duplicate folder same id\n\nA4B-Source-Submit: b1\nA4B-Submit-Paper: {FOLDER_A} {ALICE['id']}\nA4B-Submit-Paper: {FOLDER_A} {ALICE['id']}\n",
        f"Duplicate folder diff id\n\nA4B-Source-Submit: b1\nA4B-Submit-Paper: {FOLDER_A} {ALICE['id']}\nA4B-Submit-Paper: {FOLDER_A} {BOB['id']}\n",
        f"Bad shard\n\nA4B-Source-Submit: b1\nA4B-Submit-Paper: papers/PMC9999/{PMCID_A} {ALICE['id']}\n",
        "Short PMCID\n\nA4B-Source-Submit: b1\nA4B-Submit-Paper: papers/PMC1234/PMC123 101\n",
        f"Leading slash folder\n\nA4B-Source-Submit: b1\nA4B-Submit-Paper: /{FOLDER_A} {ALICE['id']}\n",
        f"Trailing slash folder\n\nA4B-Source-Submit: b1\nA4B-Submit-Paper: {FOLDER_A}/ {ALICE['id']}\n",
        f"File path instead of folder\n\nA4B-Source-Submit: b1\nA4B-Submit-Paper: {FOLDER_A}/paper.yaml {ALICE['id']}\n",
        f"Dataset path\n\nA4B-Source-Submit: b1\nA4B-Submit-Paper: datasets/GSE123 {ALICE['id']}\n",
        f"Zero contributor\n\nA4B-Source-Submit: b1\nA4B-Submit-Paper: {FOLDER_A} 0\n",
        f"Negative contributor\n\nA4B-Source-Submit: b1\nA4B-Submit-Paper: {FOLDER_A} -101\n",
        f"Leading zero contributor\n\nA4B-Source-Submit: b1\nA4B-Submit-Paper: {FOLDER_A} 0101\n",
        f"Alpha contributor\n\nA4B-Source-Submit: b1\nA4B-Submit-Paper: {FOLDER_A} alice\n",
        f"Ghost contributor\n\nA4B-Source-Submit: b1\nA4B-Submit-Paper: {FOLDER_A} {gate.GHOST_USER_ID}\n",
        f"App bot contributor\n\nA4B-Source-Submit: b1\nA4B-Submit-Paper: {FOLDER_A} {gate.APP_BOT_ID}\n",
        f"Actions bot contributor\n\nA4B-Source-Submit: b1\nA4B-Submit-Paper: {FOLDER_A} {gate.GITHUB_ACTIONS_BOT_ID}\n",
        f"Read bot contributor\n\nA4B-Source-Submit: b1\nA4B-Submit-Paper: {FOLDER_A} {gate.READ_APP_BOT_ID}\n",
        f"Bad batch id slash\n\nA4B-Source-Submit: b1/bad\nA4B-Submit-Paper: {FOLDER_A} {ALICE['id']}\n",
        f"Bad batch id too long\n\nA4B-Source-Submit: {'a' * 81}\nA4B-Submit-Paper: {FOLDER_A} {ALICE['id']}\n",
        f"Mixed Design B PR\n\nA4B-Source-Submit: b1\nA4B-Source-PR: #42\nA4B-Submit-Paper: {FOLDER_A} {ALICE['id']}\n",
        f"Mixed Design B Contributor\n\nA4B-Source-Submit: b1\nA4B-Contributor-Id: 101\nA4B-Submit-Paper: {FOLDER_A} {ALICE['id']}\n",
        f"Unknown A4B trailer\n\nA4B-Source-Submit: b1\nA4B-Extra: foo\nA4B-Submit-Paper: {FOLDER_A} {ALICE['id']}\n",
        f"Wrong case key\n\na4b-source-submit: b1\nA4B-Submit-Paper: {FOLDER_A} {ALICE['id']}\n",
        f"Indented trailer\n\nA4B-Source-Submit: b1\n  A4B-Submit-Paper: {FOLDER_A} {ALICE['id']}\n",
        f"Folded continuation\n\nA4B-Source-Submit: b1\nA4B-Submit-Paper: {FOLDER_A} {ALICE['id']}\n  extra\n",
        f"Trailing prose line\n\nA4B-Source-Submit: b1\nA4B-Submit-Paper: {FOLDER_A} {ALICE['id']}\nTrailing prose.\n",
        f"Trailers not in final paragraph\n\nA4B-Source-Submit: b1\nA4B-Submit-Paper: {FOLDER_A} {ALICE['id']}\n\nFinal body paragraph.\n",
        f"Extra token on paper line\n\nA4B-Source-Submit: b1\nA4B-Submit-Paper: {FOLDER_A} {ALICE['id']} extra\n",
        (
            "Over 25 papers\n\nA4B-Source-Submit: b26\n"
            + "".join(f"A4B-Submit-Paper: papers/PMC10{i:02d}/PMC10{i:02d} {1000 + i}\n" for i in range(26))
        ),
    ],
)
def test_parse_submit_batch_trailers_rejects_malformed_inputs(bad_msg: str) -> None:
    assert gate.parse_submit_batch_attribution_trailers(bad_msg) is None


@pytest.mark.parametrize(
    ("batch_id", "pairs"),
    [
        ("", [(FOLDER_A, 101)]),
        ("bad/id", [(FOLDER_A, 101)]),
        ("a" * 81, [(FOLDER_A, 101)]),
        ("b1", []),
        ("b1", [(f"papers/PMC10{i:02d}/PMC10{i:02d}", 1000 + i) for i in range(26)]),
        ("b1", [(FOLDER_A, 101), (FOLDER_A, 202)]),
        ("b1", [(f"papers/PMC9999/{PMCID_A}", 101)]),
        ("b1", [(f"/{FOLDER_A}", 101)]),
        ("b1", [(FOLDER_A, 0)]),
        ("b1", [(FOLDER_A, True)]),
        ("b1", [(FOLDER_A, gate.APP_BOT_ID)]),
        ("b1", [(FOLDER_A, gate.GHOST_USER_ID)]),
    ],
)
def test_format_submit_batch_trailers_validates_strictly(
    batch_id: str,
    pairs: list[tuple[str, Any]],
) -> None:
    with pytest.raises(gate.GateError):
        gate.format_submit_batch_attribution_trailers(batch_id, pairs)


@pytest.mark.parametrize(
    "line",
    [
        "A4B-Source-PR: #10",
        "A4B-Contributor-Id: 101",
        "A4B-Source-Submit: batch-1",
        f"A4B-Submit-Paper: {FOLDER_A} 101",
        "  a4b-source-submit: batch-1",
        f"\ta4b-submit-paper : {FOLDER_A} 101",
    ],
)
def test_has_batch_attribution_trailers_detects_all_four_keys(line: str) -> None:
    assert gate._has_batch_attribution_trailers(f"Human commit\n\n{line}\n") is True


# ---------------------------------------------------------------- 2. multi-folder lookup & cache isolation


def test_submit_batch_three_folders_distinct_contributors_and_cache_isolation(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    rel_files: dict[str, bytes] = {}
    for folder, pmcid, user, pmid, doi in (
        (FOLDER_A, PMCID_A, ALICE, "11110001", "10.1000/a"),
        (FOLDER_B, PMCID_B, BOB, "22220002", "10.1000/b"),
        (FOLDER_C, PMCID_C, CAROL, "33330003", "10.1000/c"),
    ):
        for fname, raw in _paper_blobs(pmcid, user["login"], pmid=pmid, doi=doi).items():
            rel_files[f"{folder}/{fname}"] = raw

    batch_id = "batch-multi-01"
    msg = (
        f"Submit batch {batch_id}\n\n"
        + gate.format_submit_batch_attribution_trailers(
            batch_id,
            [(FOLDER_A, ALICE["id"]), (FOLDER_B, BOB["id"]), (FOLDER_C, CAROL["id"])],
        )
    )
    add_sha = _commit_files(repo, rel_files, msg)
    api = _SubmitBatchFakeAPI(
        prs_by_number={500: _submit_bot_pr_detail(add_sha, batch_id=batch_id, number=500)},
        commit_pulls={add_sha: [_submit_bot_pr(add_sha, batch_id=batch_id, number=500)]},
    )

    assert gate.lookup_original_contributor_id(api, repo, FOLDER_A) == ALICE["id"]
    assert gate.lookup_original_contributor_id(api, repo, FOLDER_B) == BOB["id"]
    assert gate.lookup_original_contributor_id(api, repo, FOLDER_C) == CAROL["id"]
    # Repeated lookups with normalized slashes hit per-folder cache cleanly.
    assert gate.lookup_original_contributor_id(api, repo, f"/{FOLDER_C}/") == CAROL["id"]
    assert gate.lookup_original_contributor_id(api, repo, f"/{FOLDER_A}/") == ALICE["id"]
    assert gate.lookup_original_contributor_id(api, repo, FOLDER_B) == BOB["id"]
    assert api.list_commit_pulls_calls == [add_sha]
    assert api.get_pr_calls == [500]

    # Explicit memo in reverse order also isolates per-folder attribution.
    explicit_memo: dict[str, dict[Any, Any]] = {}
    api2 = _SubmitBatchFakeAPI(
        prs_by_number=api.prs_by_number,
        commit_pulls=api.commit_pulls,
    )
    assert gate.lookup_original_contributor_id(api2, repo, FOLDER_C, memo=explicit_memo) == CAROL["id"]
    assert gate.lookup_original_contributor_id(api2, repo, FOLDER_A, memo=explicit_memo) == ALICE["id"]
    assert gate.lookup_original_contributor_id(api2, repo, FOLDER_B, memo=explicit_memo) == BOB["id"]
    assert api2.list_commit_pulls_calls == [add_sha]
    assert api2.get_pr_calls == [500]


def test_submit_batch_attribution_survives_exact_move(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    rel_files = {
        f"{FOLDER_A}/{k}": v
        for k, v in _paper_blobs(PMCID_A, ALICE["login"], pmid="11110001", doi="10.1000/a").items()
    }
    rel_files.update({
        f"{FOLDER_B}/{k}": v
        for k, v in _paper_blobs(PMCID_B, BOB["login"], pmid="22220002", doi="10.1000/b").items()
    })
    batch_id = "batch-move-01"
    msg = "Submit batch\n\n" + gate.format_submit_batch_attribution_trailers(
        batch_id,
        [(FOLDER_A, ALICE["id"]), (FOLDER_B, BOB["id"])],
    )
    add_sha = _commit_files(repo, rel_files, msg)
    moved_a = f"papers/PMC9999/{PMCID_A}"
    (repo / "papers" / "PMC9999").mkdir(parents=True)
    _git(repo, "mv", FOLDER_A, moved_a)
    _git(repo, "commit", "-qm", "Move folder A")

    api = _SubmitBatchFakeAPI(
        prs_by_number={500: _submit_bot_pr_detail(add_sha, batch_id=batch_id, number=500)},
        commit_pulls={add_sha: [_submit_bot_pr(add_sha, batch_id=batch_id, number=500)]},
    )
    assert gate.lookup_original_contributor_id(api, repo, moved_a) == ALICE["id"]
    assert gate.lookup_original_contributor_id(api, repo, FOLDER_B) == BOB["id"]


# ---------------------------------------------------------------- 3. forgery, mismatch, and tree-binding rejections


def test_forged_submit_trailers_on_human_or_non_app_pr_fail_closed(tmp_path: Path) -> None:
    for idx, actor, head_ref in (
        (0, ALICE, "alice/spoof"),
        (1, BOB, f"{gate._SUBMIT_BATCH_BRANCH_PREFIX}batch-spoof"),
        (2, GH_ACTIONS_BOT, f"{gate._SUBMIT_BATCH_BRANCH_PREFIX}batch-spoof"),
        (3, READ_APP_BOT, f"{gate._SUBMIT_BATCH_BRANCH_PREFIX}batch-spoof"),
    ):
        repo = _init_repo_with_main(tmp_path / f"repo_{idx}")
        msg = "Spoof submit\n\n" + gate.format_submit_batch_attribution_trailers(
            "batch-spoof", [(FOLDER_A, ALICE["id"]), (FOLDER_B, BOB["id"])]
        )
        rel_files = {
            f"{FOLDER_A}/paper.yaml": _paper_blobs(PMCID_A, ALICE["login"], pmid="111", doi="10.1/a")["paper.yaml"],
            f"{FOLDER_B}/paper.yaml": _paper_blobs(PMCID_B, BOB["login"], pmid="222", doi="10.1/b")["paper.yaml"],
        }
        add_sha = _commit_files(repo, rel_files, msg)
        pr_obj = _submit_bot_pr_detail(add_sha, number=600 + idx, user=actor, head_ref=head_ref)
        api = _SubmitBatchFakeAPI(
            prs_by_number={600 + idx: pr_obj},
            commit_pulls={add_sha: [pr_obj]},
        )
        assert gate.lookup_original_contributor_id(api, repo, FOLDER_A) is None
        assert gate.lookup_original_contributor_id(api, repo, FOLDER_B) is None
        assert api.get_pr_calls == []


def test_submit_branch_mismatch_and_design_b_cross_branch_mix_fail_closed(tmp_path: Path) -> None:
    # 1. bot/batch-merge-submit-wrong vs A4B-Source-Submit: right
    repo1 = _init_repo_with_main(tmp_path / "repo1")
    msg1 = "Submit\n\n" + gate.format_submit_batch_attribution_trailers("right", [(FOLDER_A, ALICE["id"])])
    sha1 = _commit_files(
        repo1,
        {f"{FOLDER_A}/paper.yaml": _paper_blobs(PMCID_A, ALICE["login"], pmid="111", doi="10.1/a")["paper.yaml"]},
        msg1,
    )
    api1 = _SubmitBatchFakeAPI(
        prs_by_number={501: _submit_bot_pr_detail(sha1, batch_id="wrong", number=501)},
        commit_pulls={sha1: [_submit_bot_pr(sha1, batch_id="wrong", number=501)]},
    )
    assert gate.lookup_original_contributor_id(api1, repo1, FOLDER_A) is None
    assert api1.get_pr_calls == []

    # 2. Design B branch carrying submit trailers fails closed
    repo2 = _init_repo_with_main(tmp_path / "repo2")
    msg2 = "Design B spoof\n\n" + gate.format_submit_batch_attribution_trailers("b2", [(FOLDER_A, ALICE["id"])])
    sha2 = _commit_files(
        repo2,
        {f"{FOLDER_A}/paper.yaml": _paper_blobs(PMCID_A, ALICE["login"], pmid="111", doi="10.1/a")["paper.yaml"]},
        msg2,
    )
    api2 = _SubmitBatchFakeAPI(
        prs_by_number={502: _submit_bot_pr_detail(sha2, head_ref="bot/batch-merge-123-abcdef012345", number=502)},
        commit_pulls={sha2: [_submit_bot_pr(sha2, head_ref="bot/batch-merge-123-abcdef012345", number=502)]},
    )
    assert gate.lookup_original_contributor_id(api2, repo2, FOLDER_A) is None

    # 3. Design B branch carrying BOTH Design B and submit trailers fails closed
    repo3 = _init_repo_with_main(tmp_path / "repo3")
    msg3 = (
        "Mixed\n\n"
        "A4B-Source-PR: #142\n"
        f"A4B-Contributor-Id: {ALICE['id']}\n"
        f"A4B-Source-Submit: b3\n"
        f"A4B-Submit-Paper: {FOLDER_A} {ALICE['id']}\n"
    )
    sha3 = _commit_files(
        repo3,
        {f"{FOLDER_A}/paper.yaml": _paper_blobs(PMCID_A, ALICE["login"], pmid="111", doi="10.1/a")["paper.yaml"]},
        msg3,
    )
    api3 = _SubmitBatchFakeAPI(
        prs_by_number={
            142: {"number": 142, "user": ALICE},
            503: _submit_bot_pr_detail(sha3, head_ref="bot/batch-merge-142-abcdef012345", number=503),
        },
        commit_pulls={sha3: [_submit_bot_pr(sha3, head_ref="bot/batch-merge-142-abcdef012345", number=503)]},
    )
    assert gate.lookup_original_contributor_id(api3, repo3, FOLDER_A) is None

    # 4. Submit branch carrying A4B-Source-PR (even in earlier paragraph) fails closed
    repo4 = _init_repo_with_main(tmp_path / "repo4")
    msg4 = (
        "Submit with Design B in body\n\n"
        "A4B-Source-PR: #142\n\n"
        + gate.format_submit_batch_attribution_trailers("b4", [(FOLDER_A, ALICE["id"])])
    )
    sha4 = _commit_files(
        repo4,
        {f"{FOLDER_A}/paper.yaml": _paper_blobs(PMCID_A, ALICE["login"], pmid="111", doi="10.1/a")["paper.yaml"]},
        msg4,
    )
    api4 = _SubmitBatchFakeAPI(
        prs_by_number={504: _submit_bot_pr_detail(sha4, batch_id="b4", number=504)},
        commit_pulls={sha4: [_submit_bot_pr(sha4, batch_id="b4", number=504)]},
    )
    assert gate.lookup_original_contributor_id(api4, repo4, FOLDER_A) is None


def test_submit_batch_tree_binding_rejects_smuggled_or_missing_folders(tmp_path: Path) -> None:
    # 1. Smuggled extra paper folder C in commit tree without trailer -> ALL folders fail closed
    repo1 = _init_repo_with_main(tmp_path / "repo_smuggle")
    msg1 = "Submit\n\n" + gate.format_submit_batch_attribution_trailers("b-smuggle", [(FOLDER_A, ALICE["id"])])
    sha1 = _commit_files(
        repo1,
        {
            f"{FOLDER_A}/paper.yaml": _paper_blobs(PMCID_A, ALICE["login"], pmid="111", doi="10.1/a")["paper.yaml"],
            f"{FOLDER_C}/paper.yaml": _paper_blobs(PMCID_C, CAROL["login"], pmid="333", doi="10.1/c")["paper.yaml"],
        },
        msg1,
    )
    api1 = _SubmitBatchFakeAPI(
        prs_by_number={510: _submit_bot_pr_detail(sha1, batch_id="b-smuggle", number=510)},
        commit_pulls={sha1: [_submit_bot_pr(sha1, batch_id="b-smuggle", number=510)]},
    )
    assert gate.lookup_original_contributor_id(api1, repo1, FOLDER_A) is None
    assert gate.lookup_original_contributor_id(api1, repo1, FOLDER_C) is None

    # 2. Extra trailer for untouched folder B -> fails closed
    repo2 = _init_repo_with_main(tmp_path / "repo_extra_trailer")
    msg2 = "Submit\n\n" + gate.format_submit_batch_attribution_trailers(
        "b-extra", [(FOLDER_A, ALICE["id"]), (FOLDER_B, BOB["id"])]
    )
    sha2 = _commit_files(
        repo2,
        {f"{FOLDER_A}/paper.yaml": _paper_blobs(PMCID_A, ALICE["login"], pmid="111", doi="10.1/a")["paper.yaml"]},
        msg2,
    )
    api2 = _SubmitBatchFakeAPI(
        prs_by_number={511: _submit_bot_pr_detail(sha2, batch_id="b-extra", number=511)},
        commit_pulls={sha2: [_submit_bot_pr(sha2, batch_id="b-extra", number=511)]},
    )
    assert gate.lookup_original_contributor_id(api2, repo2, FOLDER_A) is None

    # 3. Smuggled non-paper file alongside valid paper folder -> fails closed
    for idx, extra_path in enumerate(("README.md", "scripts/tool.py", "datasets/GSE1/manifest.yaml", "papers/note.txt")):
        repo3 = _init_repo_with_main(tmp_path / f"repo_nonpaper_{idx}")
        msg3 = "Submit\n\n" + gate.format_submit_batch_attribution_trailers("b-nonpaper", [(FOLDER_A, ALICE["id"])])
        sha3 = _commit_files(
            repo3,
            {
                f"{FOLDER_A}/paper.yaml": _paper_blobs(PMCID_A, ALICE["login"], pmid="111", doi="10.1/a")["paper.yaml"],
                extra_path: b"smuggled\n",
            },
            msg3,
        )
        api3 = _SubmitBatchFakeAPI(
            prs_by_number={512: _submit_bot_pr_detail(sha3, batch_id="b-nonpaper", number=512)},
            commit_pulls={sha3: [_submit_bot_pr(sha3, batch_id="b-nonpaper", number=512)]},
        )
        assert gate.lookup_original_contributor_id(api3, repo3, FOLDER_A) is None


def test_submit_batch_merge_commit_and_bot_pr_verification_and_http_errors(tmp_path: Path) -> None:
    # --no-ff merge commit with valid submit-batch trailers resolves cleanly
    repo = _init_repo_with_main(tmp_path / "repo_noff")
    _git(repo, "checkout", "-qb", "bot-submit-side")
    _commit_files(
        repo,
        {
            f"{FOLDER_A}/paper.yaml": _paper_blobs(PMCID_A, ALICE["login"], pmid="111", doi="10.1/a")["paper.yaml"],
            f"{FOLDER_B}/paper.yaml": _paper_blobs(PMCID_B, BOB["login"], pmid="222", doi="10.1/b")["paper.yaml"],
        },
        "Side commit",
    )
    _git(repo, "checkout", "-q", "main")
    batch_id = "b-noff"
    merge_msg = "Merge submit batch\n\n" + gate.format_submit_batch_attribution_trailers(
        batch_id, [(FOLDER_A, ALICE["id"]), (FOLDER_B, BOB["id"])]
    )
    _git(repo, "merge", "--no-ff", "-q", "-m", merge_msg, "bot-submit-side")
    merge_sha = _git(repo, "rev-parse", "HEAD")

    ok_api = _SubmitBatchFakeAPI(
        prs_by_number={520: _submit_bot_pr_detail(merge_sha, batch_id=batch_id, number=520)},
        commit_pulls={merge_sha: [_submit_bot_pr(merge_sha, batch_id=batch_id, number=520)]},
    )
    assert gate.lookup_original_contributor_id(ok_api, repo, FOLDER_A) == ALICE["id"]
    assert gate.lookup_original_contributor_id(ok_api, repo, FOLDER_B) == BOB["id"]

    # Bad bot_pr_detail (e.g. merged_by != APP_BOT) fails closed
    bad_merged_by = _submit_bot_pr_detail(merge_sha, batch_id=batch_id, number=520, merged_by=BOB)
    bad_api = _SubmitBatchFakeAPI(
        prs_by_number={520: bad_merged_by},
        commit_pulls={merge_sha: [_submit_bot_pr(merge_sha, batch_id=batch_id, number=520)]},
    )
    assert gate.lookup_original_contributor_id(bad_api, repo, FOLDER_A) is None

    # 404 returns None; 500 propagates GitHubHTTPError
    api_404 = _SubmitBatchFakeAPI(
        commit_pulls={merge_sha: [_submit_bot_pr(merge_sha, batch_id=batch_id, number=520)]},
        pr_errors={520: 404},
    )
    assert gate.lookup_original_contributor_id(api_404, repo, FOLDER_A) is None

    api_500 = _SubmitBatchFakeAPI(
        commit_pulls={merge_sha: [_submit_bot_pr(merge_sha, batch_id=batch_id, number=520)]},
        pr_errors={520: 500},
    )
    with pytest.raises(gate.GitHubHTTPError) as exc_info:
        gate.lookup_original_contributor_id(api_500, repo, FOLDER_A)
    assert exc_info.value.status_code == 500


# ---------------------------------------------------------------- 4. downstream check.py & merge.py enforcement


def test_downstream_check_and_merge_ownership_and_self_review_on_submit_batch_papers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reviews, "fetch_open_access_text", lambda _pmcid, _cache: (QUOTE, "fetched"))
    repo = _init_repo_with_main(tmp_path / "repo_e2e")
    blobs_a = _paper_blobs(PMCID_A, ALICE["login"], pmid="11110001", doi="10.1000/a", n_claims=20)
    blobs_b = _paper_blobs(PMCID_B, BOB["login"], pmid="22220002", doi="10.1000/b", n_claims=20)
    rel_files = {f"{FOLDER_A}/{k}": v for k, v in blobs_a.items()}
    rel_files.update({f"{FOLDER_B}/{k}": v for k, v in blobs_b.items()})
    batch_id = "batch-e2e-99"
    msg = "Submit batch\n\n" + gate.format_submit_batch_attribution_trailers(
        batch_id, [(FOLDER_A, ALICE["id"]), (FOLDER_B, BOB["id"])]
    )
    add_sha = _commit_files(repo, rel_files, msg)
    base_commit_pulls = {add_sha: [_submit_bot_pr(add_sha, batch_id=batch_id, number=599)]}
    base_prs = {599: _submit_bot_pr_detail(add_sha, batch_id=batch_id, number=599)}

    # 1. Alice CAN edit her folder A (own_edit -> merge)
    edited_claims = blobs_a["claims.yaml"] + b"# alice update\n"
    r1, h1, s1 = _make_bare_pr_remote(tmp_path, repo, 701, {f"{FOLDER_A}/claims.yaml": edited_claims})
    f1 = [{"filename": f"{FOLDER_A}/claims.yaml", "status": "modified", "sha": s1[f"{FOLDER_A}/claims.yaml"]}]
    pr1 = {
        "number": 701, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": h1},
        "user": ALICE, "commits": 1, "changed_files": 1, "body": f"Paper: {PMCID_A}\nBlocked: none\n",
    }
    api1 = _SubmitBatchFakeAPI(
        pr=pr1, prs_by_number={**base_prs, 701: pr1}, files=f1, commit_pulls=base_commit_pulls, main_sha=add_sha,
    )
    chk1 = gate.run_check(
        api1, repo, 701, "pull_request_target",
        expected_sha=h1, remote_url=r1, allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert chk1 is not None and chk1["verdict"] == "merge"
    mrg1 = gate.run_merge(
        api1, repo, 701, h1, "pull_request_target",
        remote_url=r1, allow_local_remote=True, refresh_main=False,
    )
    assert mrg1["merged"] == "true"

    # 2. Bob CANNOT hijack Alice's folder A as an own_edit (routes to suggest; merge refused without approval)
    r2, h2, s2 = _make_bare_pr_remote(tmp_path, repo, 702, {f"{FOLDER_A}/claims.yaml": edited_claims})
    f2 = [{"filename": f"{FOLDER_A}/claims.yaml", "status": "modified", "sha": s2[f"{FOLDER_A}/claims.yaml"]}]
    pr2 = {
        "number": 702, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": h2},
        "user": BOB, "commits": 1, "changed_files": 1, "body": f"Paper: {PMCID_A}\nBlocked: none\n",
    }
    api2 = _SubmitBatchFakeAPI(
        pr=pr2, prs_by_number={**base_prs, 702: pr2}, files=f2, commit_pulls=base_commit_pulls, main_sha=add_sha,
    )
    chk2 = gate.run_check(
        api2, repo, 702, "pull_request_target",
        expected_sha=h2, remote_url=r2, allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert chk2 is not None and chk2["verdict"] == "suggest"
    with pytest.raises(gate.GateError, match="suggestion has no approval comment"):
        gate.run_merge(
            api2, repo, 702, h2, "pull_request_target",
            remote_url=r2, allow_local_remote=True, refresh_main=False,
        )

    # 3. Alice CANNOT self-review folder A (even after renaming login, numeric ID 101 catches self-review)
    alice_renamed = {"id": ALICE["id"], "login": "alice-renamed", "type": "User"}
    rev_alice = _review_bytes(repo / FOLDER_A, PMCID_A, alice_renamed)
    r3, h3, s3 = _make_bare_pr_remote(tmp_path, repo, 703, {f"{FOLDER_A}/reviews/alice-renamed.yaml": rev_alice})
    f3 = [{"filename": f"{FOLDER_A}/reviews/alice-renamed.yaml", "status": "added", "sha": s3[f"{FOLDER_A}/reviews/alice-renamed.yaml"]}]
    pr3 = {
        "number": 703, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": h3},
        "user": alice_renamed, "commits": 1, "changed_files": 1, "body": f"Paper: {PMCID_A}\nBlocked: none\n",
    }
    api3 = _SubmitBatchFakeAPI(
        pr=pr3, prs_by_number={**base_prs, 703: pr3}, files=f3, commit_pulls=base_commit_pulls, main_sha=add_sha,
    )
    chk3 = gate.run_check(
        api3, repo, 703, "pull_request_target",
        expected_sha=h3, remote_url=r3, allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert chk3 is not None and chk3["verdict"] == "fail"
    assert any("self-review refused" in r for r in gate.decode_summary(chk3["summary_b64"])["reasons"])
    with pytest.raises(gate.GateError, match="self-review refused"):
        gate.run_merge(
            api3, repo, 703, h3, "pull_request_target",
            remote_url=r3, allow_local_remote=True, refresh_main=False,
        )

    # 4. Bob CAN review Alice's folder A
    rev_bob = _review_bytes(repo / FOLDER_A, PMCID_A, BOB)
    r4, h4, s4 = _make_bare_pr_remote(tmp_path, repo, 704, {f"{FOLDER_A}/reviews/bob-bio.yaml": rev_bob})
    f4 = [{"filename": f"{FOLDER_A}/reviews/bob-bio.yaml", "status": "added", "sha": s4[f"{FOLDER_A}/reviews/bob-bio.yaml"]}]
    pr4 = {
        "number": 704, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": h4},
        "user": BOB, "commits": 1, "changed_files": 1, "body": f"Paper: {PMCID_A}\nBlocked: none\n",
    }
    api4 = _SubmitBatchFakeAPI(
        pr=pr4, prs_by_number={**base_prs, 704: pr4}, files=f4, commit_pulls=base_commit_pulls, main_sha=add_sha,
    )
    chk4 = gate.run_check(
        api4, repo, 704, "pull_request_target",
        expected_sha=h4, remote_url=r4, allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert chk4 is not None and chk4["verdict"] == "merge"
    mrg4 = gate.run_merge(
        api4, repo, 704, h4, "pull_request_target",
        remote_url=r4, allow_local_remote=True, refresh_main=False,
    )
    assert mrg4["merged"] == "true"

    # 5. Alice CANNOT add data.yaml to Bob's folder B (flag), whereas Bob CAN
    data_b_alice = (
        'schema_version: "0.4"\n'
        f'paper_id: "{PMCID_B}"\n'
        "provenance:\n"
        f'  contributor: "{ALICE["login"]}"\n'
        f'  contributor_id: {ALICE["id"]}\n'
    ).encode("utf-8")
    r5, h5, s5 = _make_bare_pr_remote(tmp_path, repo, 705, {f"{FOLDER_B}/data.yaml": data_b_alice})
    f5 = [{"filename": f"{FOLDER_B}/data.yaml", "status": "added", "sha": s5[f"{FOLDER_B}/data.yaml"]}]
    pr5 = {
        "number": 705, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": h5},
        "user": ALICE, "commits": 1, "changed_files": 1, "body": f"Paper: {PMCID_B}\nBlocked: none\n",
    }
    api5 = _SubmitBatchFakeAPI(
        pr=pr5, prs_by_number={**base_prs, 705: pr5}, files=f5, commit_pulls=base_commit_pulls, main_sha=add_sha,
    )
    chk5 = gate.run_check(
        api5, repo, 705, "pull_request_target",
        expected_sha=h5, remote_url=r5, allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert chk5 is not None and chk5["verdict"] == "flag"
    with pytest.raises(gate.GateError, match="data.yaml may be added automatically only by the paper's contributor"):
        gate.run_merge(
            api5, repo, 705, h5, "pull_request_target",
            remote_url=r5, allow_local_remote=True, refresh_main=False,
        )

    data_b_bob = (
        'schema_version: "0.4"\n'
        f'paper_id: "{PMCID_B}"\n'
        "provenance:\n"
        f'  contributor: "{BOB["login"]}"\n'
        f'  contributor_id: {BOB["id"]}\n'
    ).encode("utf-8")
    r6, h6, s6 = _make_bare_pr_remote(tmp_path, repo, 706, {f"{FOLDER_B}/data.yaml": data_b_bob})
    f6 = [{"filename": f"{FOLDER_B}/data.yaml", "status": "added", "sha": s6[f"{FOLDER_B}/data.yaml"]}]
    pr6 = {
        "number": 706, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": h6},
        "user": BOB, "commits": 1, "changed_files": 1, "body": f"Paper: {PMCID_B}\nBlocked: none\n",
    }
    api6 = _SubmitBatchFakeAPI(
        pr=pr6, prs_by_number={**base_prs, 706: pr6}, files=f6, commit_pulls=base_commit_pulls, main_sha=add_sha,
    )
    chk6 = gate.run_check(
        api6, repo, 706, "pull_request_target",
        expected_sha=h6, remote_url=r6, allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert chk6 is not None and chk6["verdict"] == "merge"
    mrg6 = gate.run_merge(
        api6, repo, 706, h6, "pull_request_target",
        remote_url=r6, allow_local_remote=True, refresh_main=False,
    )
    assert mrg6["merged"] == "true"



def test_kan349_n1_n2_n3_n4_mutant_kills(tmp_path: Path) -> None:
    """Verify KAN-349 N1-N4 fixes and kill m22, m23, m26, m27."""
    from _paper_gate import validation as val

    # 1. N4 m22: Design B trailer parser refuses messages containing submit-batch trailers
    mixed_msg_1 = (
        "Add paper PMC1111001\n\n"
        f"A4B-Contributor-Id: {ALICE['id']}\n"
        "A4B-Source-PR: 41\n"
        f"A4B-Submit-Paper: {FOLDER_A} {ALICE['id']}\n"
    )
    mixed_msg_2 = (
        "Add paper PMC1111001\n\n"
        f"A4B-Contributor-Id: {ALICE['id']}\n"
        "A4B-Source-PR: 41\n"
        "A4B-Source-Submit: batch-deadbeef\n"
    )
    assert gate._parse_batch_attribution_trailers(mixed_msg_1) is None
    assert gate._parse_batch_attribution_trailers(mixed_msg_2) is None

    # 2. N2 + N4 m23: _resolve_commit_contributor_details & lookup_original_contributor_id fail closed
    #    when a Design B batch commit carries submit-batch trailers
    repo_n2 = tmp_path / "repo_n2"
    _init_repo_with_main(repo_n2)
    blobs_a = _paper_blobs(PMCID_A, ALICE["login"], pmid="31110001", doi="10.1234/n2.a")
    design_b_bad_sha = _commit_files(
        repo_n2,
        {f"{FOLDER_A}/{k}": v for k, v in blobs_a.items()},
        mixed_msg_1,
    )
    pr_db = {
        "number": 41,
        "state": "closed",
        "merged_at": "2026-12-14T00:00:00Z",
        "merge_commit_sha": design_b_bad_sha,
        "base": {"ref": "main"},
        "head": {"ref": "bot/batch-merge-db41", "repo": {"full_name": "Harlan144/Agents4Bio"}},
        "user": APP_BOT,
        "merged_by": APP_BOT,
    }
    api_n2 = _SubmitBatchFakeAPI(
        prs_by_number={41: pr_db},
        commit_pulls={design_b_bad_sha: [pr_db]},
        main_sha=design_b_bad_sha,
    )
    assert gate.lookup_original_contributor_id(api_n2, repo_n2, f"{FOLDER_A}/paper.yaml", memo={}) is None

    # 3. N1: shared memo resolves multi-paper same-commit and renamed-folder lookup via added_folder cache key
    repo_n1 = tmp_path / "repo_n1"
    _init_repo_with_main(repo_n1)
    blobs_b = _paper_blobs(PMCID_B, BOB["login"], pmid="32220002", doi="10.1234/n1.b")
    blobs_c = _paper_blobs(PMCID_C, CAROL["login"], pmid="33330003", doi="10.1234/n1.c")
    batch_msg_n1 = (
        "Add submit batch batch-n101 (2 papers)\n\n"
        "A4B-Source-Submit: batch-n101\n"
        f"A4B-Submit-Paper: {FOLDER_C} {CAROL['id']}\n"
        f"A4B-Submit-Paper: {FOLDER_B} {BOB['id']}\n"
    )
    c_n1_sha = _commit_files(
        repo_n1,
        {
            **{f"{FOLDER_C}/{k}": v for k, v in blobs_c.items()},
            **{f"{FOLDER_B}/{k}": v for k, v in blobs_b.items()},
        },
        batch_msg_n1,
    )
    # Rename FOLDER_C -> FOLDER_A (exact copy) in a subsequent commit so added_folder differs from caller folder
    for k, v in blobs_c.items():
        (repo_n1 / FOLDER_A).mkdir(parents=True, exist_ok=True)
        (repo_n1 / f"{FOLDER_A}/{k}").write_bytes(v)
        (repo_n1 / f"{FOLDER_C}/{k}").unlink()
    _git(repo_n1, "add", "-A")
    _git(repo_n1, "commit", "-qm", "Rename C to A")
    head_n1_sha = _git(repo_n1, "rev-parse", "HEAD")

    pr_n1 = _submit_bot_pr_detail(c_n1_sha, batch_id="batch-n101", number=801, merged_by=APP_BOT)
    api_n1 = _SubmitBatchFakeAPI(
        prs_by_number={801: pr_n1},
        commit_pulls={c_n1_sha: [_submit_bot_pr(c_n1_sha, batch_id="batch-n101", number=801)]},
        main_sha=head_n1_sha,
    )
    shared_memo: dict[str, Any] = {}
    assert gate.lookup_original_contributor_id(api_n1, repo_n1, FOLDER_A, memo=shared_memo) == CAROL["id"]
    assert gate.lookup_original_contributor_id(api_n1, repo_n1, FOLDER_B, memo=shared_memo) == BOB["id"]
    # Also resolve a second distinct file in FOLDER_A using same memo
    assert gate.lookup_original_contributor_id(api_n1, repo_n1, f"{FOLDER_A}/claims.yaml", memo=shared_memo) == CAROL["id"]

    # 4. N3: _submit_batch_touched_paper_folders rejects modified files and folders missing newly added paper.yaml
    repo_n3 = tmp_path / "repo_n3"
    _init_repo_with_main(repo_n3)
    _commit_files(repo_n3, {f"{FOLDER_A}/{k}": v for k, v in blobs_a.items()}, "Initial A")
    mod_sha = _commit_files(repo_n3, {f"{FOLDER_A}/claims.yaml": blobs_a["claims.yaml"] + b"\n"}, "Modify existing A")
    assert val._submit_batch_touched_paper_folders(repo_n3, mod_sha) is None

    no_paper_sha = _commit_files(
        repo_n3,
        {f"{FOLDER_B}/claims.yaml": blobs_b["claims.yaml"], f"{FOLDER_B}/experiments.yaml": blobs_b["experiments.yaml"]},
        "Missing paper.yaml",
    )
    assert val._submit_batch_touched_paper_folders(repo_n3, no_paper_sha) is None

    # 5. N4 m26: caller path with '..' fails closed; m27: paper.yaml with two add records fails closed
    assert gate.lookup_original_contributor_id(api_n1, repo_n1, f"{FOLDER_A}/../{FOLDER_A}/paper.yaml", memo={}) is None

    repo_m27 = tmp_path / "repo_m27"
    _init_repo_with_main(repo_m27)
    s1 = _commit_files(
        repo_m27,
        {f"{FOLDER_A}/{k}": v for k, v in blobs_a.items()},
        "Add A once",
    )
    for k in blobs_a:
        (repo_m27 / f"{FOLDER_A}/{k}").unlink()
    _git(repo_m27, "add", "-A")
    _git(repo_m27, "commit", "-qm", "Delete A")
    s3 = _commit_files(
        repo_m27,
        {f"{FOLDER_A}/{k}": v for k, v in blobs_a.items()},
        "Add A twice",
    )
    pr_m27 = {
        "number": 802,
        "state": "closed",
        "merged_at": "2026-12-14T00:00:00Z",
        "merge_commit_sha": s3,
        "base": {"ref": "main"},
        "head": {"ref": "add-a-2", "repo": {"full_name": "alice-bio/Agents4Bio"}},
        "user": ALICE,
        "merged_by": APP_BOT,
    }
    api_m27 = _SubmitBatchFakeAPI(prs_by_number={802: pr_m27}, commit_pulls={s3: [pr_m27], s1: [pr_m27]}, main_sha=s3)
    assert gate.lookup_original_contributor_id(api_m27, repo_m27, f"{FOLDER_A}/paper.yaml", memo={}) is None
