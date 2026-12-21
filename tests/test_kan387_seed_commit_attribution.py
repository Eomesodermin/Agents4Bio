"""Tests for KAN-387: pinned direct seed commit attribution."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from _paper_gate import validation as gate_validation  # noqa: E402
import ci_paper_gate as gate  # noqa: E402

SEED_SHA = "1d20803a6cf3a81c36791031519b09e82e368beb"
OWNER_LOGIN = "Harlan144"
OWNER_ID = 27825556
REVIEWER_LOGIN = "reviewer-one"
REVIEWER_ID = 910001
FOLDER = "papers/PMC1034/PMC10348954"


class _FakeAPI:
    def __init__(self, commit_pulls: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.repo = "example-owner/example-repo"
        self._commit_pulls = commit_pulls or {}
        self.pull_calls: list[str] = []

    def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
        self.pull_calls.append(commit_sha)
        return list(self._commit_pulls.get(commit_sha, []))


def _make_paper_repo(tmp_path: Path, *, contributor: str = OWNER_LOGIN) -> tuple[Path, gate.FileClassification]:
    folder_dir = tmp_path / FOLDER
    folder_dir.mkdir(parents=True)
    (folder_dir / "paper.yaml").write_text(
        f'access_status: "open_access_reuse"\nprovenance:\n  contributor: "{contributor}"\n',
        encoding="utf-8",
    )
    cls = SimpleNamespace(folder=FOLDER)
    return tmp_path, cls  # type: ignore[return-value]


def _mock_git_add(
    monkeypatch: pytest.MonkeyPatch,
    records: list[tuple[str, str]],
) -> list[tuple[str, ...]]:
    seen_args: list[tuple[str, ...]] = []

    def fake_git(repo_root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
        seen_args.append(args)
        payload = b"".join(
            f"@{sha}\0\n{rel}\0".encode("utf-8") for sha, rel in records
        )
        return subprocess.CompletedProcess(args=["git", *args], returncode=0, stdout=payload, stderr=b"")

    monkeypatch.setattr(gate_validation, "_git", fake_git)
    return seen_args


def test_pinned_seed_commit_resolves_to_owner_and_allows_non_owner_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, cls = _make_paper_repo(tmp_path, contributor=OWNER_LOGIN)
    seen_args = _mock_git_add(monkeypatch, [(SEED_SHA, f"{FOLDER}/paper.yaml")])
    api = _FakeAPI(commit_pulls={})

    assert gate.lookup_original_contributor_id(api, repo, FOLDER) == OWNER_ID
    assert api.pull_calls == []
    assert seen_args and "--diff-filter=A" in seen_args[0] and "--first-parent" in seen_args[0]

    verdict, reasons, bound_id = gate._review_main_side(api, repo, cls, REVIEWER_LOGIN, REVIEWER_ID)
    assert verdict == "ok", reasons
    assert reasons == []
    assert bound_id == OWNER_ID


@pytest.mark.parametrize("filename", ["paper.yaml", "claims.yaml", "experiments.yaml"])
def test_pinned_seed_commit_matches_seed_entry_files_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filename: str
) -> None:
    repo, _ = _make_paper_repo(tmp_path)
    _mock_git_add(monkeypatch, [(SEED_SHA, f"{FOLDER}/{filename}")])
    api = _FakeAPI(commit_pulls={})

    assert gate.lookup_original_contributor_id(api, repo, f"{FOLDER}/{filename}") == OWNER_ID
    assert api.pull_calls == []


@pytest.mark.parametrize(
    "rel_path",
    [
        f"{FOLDER}/reviews/reviewer-one.yaml",
        f"{FOLDER}/sub/paper.yaml",
        "datasets/ds-1/dataset.yaml",
    ],
)
def test_pinned_seed_commit_rejects_non_seed_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rel_path: str
) -> None:
    repo, _ = _make_paper_repo(tmp_path)
    _mock_git_add(monkeypatch, [(SEED_SHA, rel_path)])
    api = _FakeAPI(commit_pulls={})

    assert gate.lookup_original_contributor_id(api, repo, rel_path) is None
    assert api.pull_calls == []


def test_same_owner_review_of_pinned_seed_paper_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Even if the owner's login no longer matches provenance.contributor, numeric id blocks self-review.
    repo, cls = _make_paper_repo(tmp_path, contributor="someone-else")
    _mock_git_add(monkeypatch, [(SEED_SHA, f"{FOLDER}/paper.yaml")])
    api = _FakeAPI(commit_pulls={})

    verdict, reasons, bound_id = gate._review_main_side(api, repo, cls, "renamed-owner", OWNER_ID)
    assert verdict == "fail"
    assert bound_id == OWNER_ID
    assert any(f"self-review refused: contributor id {OWNER_ID} added this paper" in r for r in reasons)

    # Matching handle also fails closed on provenance.contributor.
    repo2, cls2 = _make_paper_repo(tmp_path / "by_login", contributor=OWNER_LOGIN)
    verdict2, reasons2, bound_id2 = gate._review_main_side(api, repo2, cls2, OWNER_LOGIN, OWNER_ID)
    assert verdict2 == "fail"
    assert bound_id2 == OWNER_ID
    assert any("self-review refused" in r for r in reasons2)


@pytest.mark.parametrize(
    "other_sha",
    [
        "1d20803a",  # prefix only
        "1d20803a" + "0" * 32,  # same prefix, wrong 40-char SHA
        "f" * 40,  # unrelated non-PR commit
        SEED_SHA.upper(),  # wrong case
    ],
)
def test_non_matching_or_prefix_sha_fails_closed_without_provenance_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, other_sha: str
) -> None:
    repo, cls = _make_paper_repo(tmp_path, contributor=OWNER_LOGIN)
    _mock_git_add(monkeypatch, [(other_sha, f"{FOLDER}/paper.yaml")])
    api = _FakeAPI(commit_pulls={})

    assert gate.lookup_original_contributor_id(api, repo, FOLDER) is None

    verdict, reasons, bound_id = gate._review_main_side(api, repo, cls, REVIEWER_LOGIN, REVIEWER_ID)
    assert verdict == "flag"
    assert bound_id is None
    assert any("could not be identified" in r for r in reasons)


def test_deleted_and_readded_seed_paper_is_ambiguous_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = _make_paper_repo(tmp_path)
    _mock_git_add(monkeypatch, [("a" * 40, f"{FOLDER}/paper.yaml"), (SEED_SHA, f"{FOLDER}/paper.yaml")])
    api = _FakeAPI(commit_pulls={})

    assert gate.lookup_original_contributor_id(api, repo, FOLDER) is None
    assert api.pull_calls == []


def test_paper_added_in_non_seed_commit_and_only_later_edited_in_real_git_repo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    folder_dir = repo / FOLDER
    folder_dir.mkdir(parents=True)

    def run_git(*args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
            env={
                "GIT_AUTHOR_NAME": "Test User",
                "GIT_AUTHOR_EMAIL": "user@example.org",
                "GIT_COMMITTER_NAME": "Test User",
                "GIT_COMMITTER_EMAIL": "user@example.org",
                "PATH": "/usr/bin:/bin",
            },
        )
        return proc.stdout.strip()

    run_git("init", "-b", "main")
    paper_path = folder_dir / "paper.yaml"
    paper_path.write_text(
        f'access_status: "open_access_reuse"\nprovenance:\n  contributor: "{OWNER_LOGIN}"\n',
        encoding="utf-8",
    )
    run_git("add", f"{FOLDER}/paper.yaml")
    run_git("commit", "-m", "Add paper directly without PR")

    paper_path.write_text(
        f'access_status: "open_access_reuse"\nprovenance:\n  contributor: "{OWNER_LOGIN}"\n# touched later\n',
        encoding="utf-8",
    )
    run_git("add", f"{FOLDER}/paper.yaml")
    run_git("commit", "-m", "Touch paper later")

    api = _FakeAPI(commit_pulls={})
    cls = SimpleNamespace(folder=FOLDER)

    assert gate.lookup_original_contributor_id(api, repo, FOLDER) is None
    verdict, reasons, bound_id = gate._review_main_side(api, repo, cls, REVIEWER_LOGIN, REVIEWER_ID)  # type: ignore[arg-type]
    assert verdict == "flag"
    assert bound_id is None
    assert any("could not be identified" in r for r in reasons)
