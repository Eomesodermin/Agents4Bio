"""KAN-216 gate follow-ups: anchoring on any add commit, one log per folder, a shared history cache, a shallow clone,
the licence-change flag and the hex rule for claims_sha256."""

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
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ci_paper_gate as gate  # noqa: E402
from a4b import desk_feed, reviews  # noqa: E402
from test_kan199_data_gate import FOLDER, PMCID, FakeGitHubAPI, _git, _make_bare_pr_remote  # noqa: E402
from test_kan216_gate_reviews import (  # noqa: E402,F401
    ALICE,
    BOB,
    CAROL,
    DAVE,
    _check,
    _commit_claims_edits,
    _core,
    _edit_claims_on_main,
    _land_conflicts_review,
    _main_repo,
    _stub_real_stage,
    _summary,
    switches_on_and_no_network,
)
from test_kan216_s1_content_freshness import _edit_main, _value_changed  # noqa: E402


def _spy_processes(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    spawned: list[list[str]] = []
    real_popen = subprocess.Popen

    def spy(args: Any, *a: Any, **k: Any) -> Any:
        spawned.append(list(args))
        return real_popen(args, *a, **k)

    monkeypatch.setattr(subprocess, "Popen", spy)
    return spawned


def test_a_review_deleted_and_restored_is_anchored_at_its_first_add_even_past_the_scan_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, pulls = _main_repo(tmp_path)
    _land_conflicts_review(repo, pulls, BOB)
    path = repo / FOLDER / "reviews" / "bob-reviewer.yaml"
    raw = path.read_bytes()
    _commit_claims_edits(repo, 6, content=True)
    _git(repo, "rm", "-q", str(path))
    _git(repo, "commit", "-qm", "Delete the review")
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(raw)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Restore the review")
    monkeypatch.setattr(reviews, "MAX_HISTORY_VERSIONS", 3)
    stale: list[dict[str, str]] = []
    assert reviews.review_tally(repo / "papers", stale_reviews=stale)["bob-reviewer"]["reviews"] == 1
    assert stale == []
    stale = []
    assert reviews.contributor_claim_agreement(repo / "papers", stale_reviews=stale)[ALICE["login"]]["conflicts"] >= 10
    assert stale == []


def test_anchoring_makes_one_log_for_the_folder_whatever_the_number_of_reviews(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, pulls = _main_repo(tmp_path)
    for user in (BOB, CAROL, DAVE):
        _land_conflicts_review(repo, pulls, user)
    _edit_main(repo, _value_changed)
    stale = reviews._stale_reviews(repo / FOLDER, (repo / FOLDER / "claims.yaml").read_bytes())
    assert len(stale) == 3
    spawned = _spy_processes(monkeypatch)
    history = reviews._FolderHistory(repo / FOLDER, dict(list(stale.items())[:2]))
    two = len(spawned)
    spawned.clear()
    history = reviews._FolderHistory(repo / FOLDER, stale)
    assert len(spawned) == two == 3
    assert not any("--follow" in cmd for cmd in spawned)
    assert all(history.get(digest) is not None for digest in stale.values())


def test_a_review_the_folder_walk_cannot_resolve_is_followed_once_across_the_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, pulls = _main_repo(tmp_path)
    _land_conflicts_review(repo, pulls, BOB)
    _land_conflicts_review(repo, pulls, CAROL)
    _edit_main(repo, _value_changed)
    (repo / "papers" / "PMC9999").mkdir()
    _git(repo, "mv", FOLDER, "papers/PMC9999/" + PMCID)
    _git(repo, "commit", "-qm", "Move the folder")
    moved = repo / "papers" / "PMC9999" / PMCID
    stale = reviews._stale_reviews(moved, (moved / "claims.yaml").read_bytes())
    spawned = _spy_processes(monkeypatch)
    history = reviews._FolderHistory(moved, stale)
    assert all(history.get(digest) is not None for digest in stale.values()) and not history.mismatched
    assert sum("--follow" in cmd and "reviews/bob-reviewer.yaml" in cmd for cmd in spawned) == 1
    assert sum("--follow" in cmd and "reviews/carol-reviewer.yaml" in cmd for cmd in spawned) == 1


def test_the_two_main_side_precompute_calls_share_one_history_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, pulls = _main_repo(tmp_path)
    _stub_real_stage(monkeypatch, repo)
    _land_conflicts_review(repo, pulls, BOB)
    _edit_main(repo, _value_changed)
    seen: list[tuple[str, int | None]] = []
    for name in ("contributor_claim_agreement", "review_tally"):
        real = getattr(reviews, name)

        def wrap(*a: Any, _real: Any = real, _name: str = name, **k: Any) -> Any:
            cache = k.get("history_cache")
            seen.append((_name, id(cache) if cache is not None else None))
            return _real(*a, **k)

        monkeypatch.setattr(reviews, name, wrap)
    from test_kan216_gate_reviews import _open_review_pr

    api, remote, head = _open_review_pr(tmp_path, repo, pulls, CAROL)
    out = gate.run_check(api, repo, 40, "pull_request_target", expected_sha=head, remote_url=remote, allow_local_remote=True)
    assert out is not None and out["verdict"] == "merge", _summary(out)
    assert [n for n, _ in seen[:2]] == ["contributor_claim_agreement", "review_tally"]
    assert seen[0][1] is not None and seen[0][1] == seen[1][1]


def _stale_repo_with_review(tmp_path: Path) -> tuple[Path, Path]:
    repo, pulls = _main_repo(tmp_path)
    _land_conflicts_review(repo, pulls, BOB)
    _edit_main(repo, _value_changed)
    return repo, repo / FOLDER


def test_a_shallow_clone_raises_when_a_stale_review_needs_its_history(tmp_path: Path) -> None:
    repo, _ = _stale_repo_with_review(tmp_path)
    clone = tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{repo}", str(clone)], check=True, capture_output=True)
    assert _git(clone, "rev-parse", "--is-shallow-repository") == "true"
    with pytest.raises(reviews.HistoryUnavailable, match="shallow"):
        reviews.review_tally(clone / "papers")
    with pytest.raises(reviews.HistoryUnavailable, match="shallow"):
        reviews.contributor_claim_agreement(clone / "papers")


def test_a_shallow_clone_without_stale_reviews_still_reads(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _land_conflicts_review(repo, pulls, BOB)
    clone = tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{repo}", str(clone)], check=True, capture_output=True)
    unscored: list[dict[str, str]] = []
    assert reviews.review_tally(clone / "papers", stale_reviews=unscored) == {}
    assert [u["reason"] for u in unscored] == [reviews.FIRST_FILING_UNREADABLE]


def test_a_broken_git_link_above_a_symlinked_folder_is_a_broken_checkout_not_a_plain_folder(tmp_path: Path) -> None:
    real = tmp_path / "real"
    folder = real / "papers" / "PMC1"
    folder.mkdir(parents=True)
    (real / ".git").write_text(f"gitdir: {tmp_path / 'missing.git'}\n", encoding="utf-8")
    link = tmp_path / "elsewhere" / "link"
    link.parent.mkdir()
    link.symlink_to(folder)
    assert reviews._has_git_entry(link)
    with pytest.raises(reviews.HistoryUnavailable):
        reviews._git_stdout(link, "rev-parse", "--is-shallow-repository")


NON_HEX = {
    "claims_sha256 not hex": "claims_sha256: bogus\n",
    "claims_sha256 short hex": f"claims_sha256: '{'a' * 63}'\n",
    "claims_sha256 upper case": f"claims_sha256: '{'A' * 64}'\n",
}


@pytest.mark.parametrize("name", sorted(NON_HEX))
def test_a_review_with_a_malformed_claims_hash_never_frees_a_slot_in_the_gate_or_the_desk(tmp_path: Path, name: str) -> None:
    repo, _ = _main_repo(tmp_path)
    raw = (repo / FOLDER / "claims.yaml").read_bytes()
    path = repo / FOLDER / "reviews" / "bob-reviewer.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(NON_HEX[name], encoding="utf-8")
    assert gate._fresh_review_count(repo / FOLDER) == 1
    assert desk_feed._fresh_names(repo / FOLDER, ["bob-reviewer"], raw) == ["bob-reviewer"]


def test_a_review_with_a_malformed_claims_hash_fails_at_check_and_at_merge(tmp_path: Path) -> None:
    from test_kan216_gate_reviews import _merge, _open_review_pr, _review_bytes

    repo, pulls = _main_repo(tmp_path)
    for n, bad in enumerate(("bogus", "a" * 63), start=70):
        raw = _review_bytes(repo / FOLDER, BOB, claims_sha=bad)
        api, remote, head = _open_review_pr(tmp_path / str(n), repo, pulls, BOB, number=n, raw=raw)
        summary = _summary(_check(api, repo, remote, head, number=n))
        assert summary["verdict"] == "fail", summary
        with pytest.raises(gate.GateError, match="merge refused"):
            _merge(api, repo, remote, head, number=n)


def _paper_edit_pr(tmp: Path, repo: Path, pulls: dict[str, Any], access: str) -> tuple[FakeGitHubAPI, str, str]:
    rel = f"{FOLDER}/paper.yaml"
    content = _core(access)["paper.yaml"]
    remote, head, shas = _make_bare_pr_remote(tmp, repo, 40, {rel: content})
    pr = {
        "number": 40, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head},
        "user": ALICE, "changed_files": 1, "body": f"Paper: {PMCID}\nBlocked: none\n",
    }
    api = FakeGitHubAPI(pr=pr, files=[{"filename": rel, "status": "modified", "sha": shas[rel]}], commit_pulls=pulls)
    return api, remote, head


def test_a_licence_change_on_a_paper_whose_reviews_store_quotes_goes_to_the_owner(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _land_conflicts_review(repo, pulls, BOB)
    api, remote, head = _paper_edit_pr(tmp_path, repo, pulls, "free_to_read_no_reuse")
    summary = _summary(_check(api, repo, remote, head))
    assert summary["verdict"] == "flag", summary
    assert any("whose reviews store quotes" in r for r in summary["reasons"]), summary


def test_the_same_licence_change_without_reviews_is_not_flagged_for_that_reason(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    api, remote, head = _paper_edit_pr(tmp_path, repo, pulls, "free_to_read_no_reuse")
    summary = _summary(_check(api, repo, remote, head))
    assert not any("whose reviews store quotes" in r for r in summary["reasons"]), summary
