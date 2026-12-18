"""KAN-371: free a review slot when an experiments.yaml edit stales an existing review."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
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
import merge_worker as mw  # noqa: E402
from a4b import desk_feed, reviews  # noqa: E402
from a4b.claims_hash import claims_content_sha256  # noqa: E402
from a4b.verification import resolve_papers_verification_statuses  # noqa: E402
from ot_synth_fixture import SYNTH_GENE_B  # noqa: E402
from test_kan199_data_gate import FOLDER, PMCID, _git as _gate_git  # noqa: E402
from test_kan216_gate_reviews import (  # noqa: E402,F401
    ALICE,
    BOB,
    CAROL,
    DAVE,
    _check,
    _main_repo,
    _merge,
    _open_review_pr,
    _refused,
    _review_bytes,
    _stage,
    _summary,
    switches_on_and_no_network,
)
from test_kan294_merge_worker import (  # noqa: E402
    _StatefulMockGitHubAPI,
    _make_gate_artifact_payload,
    _setup_real_git_pr_repo,
)
from test_kan359_per_claim_review_freshness import (  # noqa: E402
    _claim_with_exp,
    _exp,
    _init_repo,
    _write_entry_with_experiments,
)
from test_kan368_experiments_review_freshness import _write_review_with_exp_hash  # noqa: E402

pytestmark = pytest.mark.usefixtures("no_network")


def _git_ts_env(when: int) -> dict[str, str]:
    return {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "fake",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "fake",
        "GIT_AUTHOR_DATE": f"{when} +0000",
        "GIT_COMMITTER_DATE": f"{when} +0000",
    }


def _git_ts(repo: Path, when: int, message: str) -> str:
    env = _git_ts_env(when)
    subprocess.run(["git", "add", "-A"], cwd=repo, env=env, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-q", "-m", message], cwd=repo, env=env, check=True, capture_output=True)
    return _gate_git(repo, "rev-parse", "HEAD")


def _write_gate_compatible_entry(repo: Path) -> tuple[Path, dict[str, list[dict[str, Any]]]]:
    """Create a gate-valid repo with 2 claims (c01 -> exp1, c02 -> exp2) so every review covers both + planted check."""
    repo, pulls = _main_repo(repo.parent if repo.name == "repo" else repo)
    folder = repo / FOLDER
    c01 = _claim_with_exp("c01", "exp1", direction="increase")
    c02 = _claim_with_exp("c02", "exp2", direction="decrease", label=SYNTH_GENE_B)
    c01["claim_id"] = f"{PMCID}.c01"
    c02["claim_id"] = f"{PMCID}.c02"
    (folder / "claims.yaml").write_text(
        yaml.safe_dump({"schema_version": "0.4", "claims": [c01, c02], "citations": []}, sort_keys=False),
        encoding="utf-8",
    )
    (folder / "experiments.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.4",
                "models": [],
                "contexts": [
                    {
                        "context_id": "ctx1",
                        "taxon": "NCBITaxon:9606",
                        "anatomy": [],
                        "cell_type": [],
                        "disease_state": None,
                        "model_system": "human_in_vivo",
                        "sex": "not_reported",
                        "age_or_stage": "not_reported",
                    }
                ],
                "experiments": [_exp("exp1"), _exp("exp2")],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    _gate_git(repo, "add", "-A")
    _gate_git(repo, "commit", "-qm", "Populate claims with exp1 and exp2")
    sha = _gate_git(repo, "rev-parse", "HEAD")
    pulls[sha] = [{"number": 1, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": sha, "user": ALICE}]
    return repo, pulls


def _passing_review_bytes(folder: Path, user: dict[str, Any], *, include_exp_hash: bool = True) -> bytes:
    """Build a review that passes the paper gate AND catches its planted check."""
    doc = yaml.safe_load(_review_bytes(folder, user).decode("utf-8"))
    if not include_exp_hash:
        doc.pop("experiments_sha256", None)
    claims = yaml.safe_load((folder / "claims.yaml").read_bytes())["claims"]
    plant = reviews.planted_check(PMCID, user["id"], claims)
    assert plant is not None
    for v in doc["verdicts"]:
        if v["claim_id"] == plant["claim_id"]:
            v["verdict"] = "conflicts"
            v["note"] = "Planted direction flip."
    return yaml.safe_dump(doc, sort_keys=False).encode("utf-8")


def _land_review_pr(
    tmp_path: Path,
    repo: Path,
    pulls: dict[str, list[dict[str, Any]]],
    user: dict[str, Any],
    *,
    number: int,
    when: int = 1_900_000_100,
) -> None:
    raw = _passing_review_bytes(repo / FOLDER, user)
    api, remote, head = _open_review_pr(tmp_path / f"pr_{number}", repo, pulls, user, number=number, raw=raw)
    out = _check(api, repo, remote, head, number=number)
    assert out is not None and out["verdict"] == "merge", _summary(out)
    assert _merge(api, repo, remote, head, number=number)["merged"] == "true"
    rpath = repo / FOLDER / "reviews" / f"{user['login'].lower()}.yaml"
    rpath.parent.mkdir(exist_ok=True)
    rpath.write_bytes(raw)
    sha = _git_ts(repo, when, f"Merge review #{number} by {user['login']}")
    pulls[sha] = [{"number": number, "merged_at": "2026-12-05T00:00:00Z", "merge_commit_sha": sha, "user": user}]


def test_experiments_edit_frees_slot_for_third_reviewer_and_restores_reader_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, pulls = _write_gate_compatible_entry(tmp_path)
    folder = repo / FOLDER

    _land_review_pr(tmp_path, repo, pulls, BOB, number=40)
    _land_review_pr(tmp_path, repo, pulls, CAROL, number=41)
    assert gate._fresh_review_count(folder) == 2

    statuses_before = resolve_papers_verification_statuses(repo / "papers")
    assert statuses_before[f"{PMCID}.c01"] == "reader_verified"
    assert statuses_before[f"{PMCID}.c02"] == "reader_verified"

    # Both slots full before edit: 3rd account refused
    api_full, rem_full, head_full = _open_review_pr(tmp_path / "full", repo, pulls, DAVE, number=42)
    _refused(_check(api_full, repo, rem_full, head_full, number=42), "fail", "all 2 review slots are taken")

    # Biological edit to exp1 in experiments.yaml (claims.yaml untouched)
    edoc = yaml.safe_load((folder / "experiments.yaml").read_text(encoding="utf-8"))
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    (folder / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    _git_ts(repo, 1_900_900_000, "Edit exp1 assay in experiments.yaml")

    assert gate._fresh_review_count(folder) == 0
    statuses_mid = resolve_papers_verification_statuses(repo / "papers")
    assert statuses_mid[f"{PMCID}.c01"] == "unverified"
    assert statuses_mid[f"{PMCID}.c02"] == "reader_verified"

    # Desk feed sees 2 freed slots, keeps original filers listed, and dates reopen at the experiments edit
    monkeypatch.chdir(repo)
    monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
    rows, _ = desk_feed.review_tasks(repo / "papers")
    row = rows[(PMCID, "review")]
    assert row["slots"] == 2
    assert row["filed"] == ["bob-reviewer", "carol-reviewer"]
    assert row["merged_at"] == 1_900_900_000

    # Original reviewer cannot refile (collides at same path, and one review per account)
    api_re, rem_re, head_re = _open_review_pr(tmp_path / "refile", repo, pulls, BOB, number=43)
    _refused(_check(api_re, repo, rem_re, head_re, number=43), "fail", "collides with an existing review file")
    re_status, re_reasons, _ = gate._review_main_side(
        api_re,
        repo,
        gate.FileClassification("review_add", pmcid=PMCID, shard="PMC9876", folder=FOLDER, files_by_name={"reviews/bob-alt.yaml": {}}),
        BOB["login"],
        BOB["id"],
    )
    assert re_status == "fail" and any("one review per account" in r for r in re_reasons), re_reasons

    # 3rd account (DAVE) passes check & merge and restores reader_verified on c01 and c02
    _land_review_pr(tmp_path, repo, pulls, DAVE, number=44, when=1_900_900_200)
    assert gate._fresh_review_count(folder) == 1
    statuses_after = resolve_papers_verification_statuses(repo / "papers")
    assert statuses_after[f"{PMCID}.c01"] == "reader_verified"
    assert statuses_after[f"{PMCID}.c02"] == "reader_verified"

    rows_after, _ = desk_feed.review_tasks(repo / "papers")
    assert rows_after[(PMCID, "review")]["slots"] == 1
    assert rows_after[(PMCID, "review")]["filed"] == ["bob-reviewer", "carol-reviewer", "dave-reviewer"]


def test_cosmetic_and_unreferenced_experiments_edits_keep_slots_and_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, pulls = _write_gate_compatible_entry(tmp_path)
    folder = repo / FOLDER
    orig_exp = (folder / "experiments.yaml").read_bytes()

    # BOB disputes c01, CAROL agrees (open conflict = 1)
    bob_raw = yaml.safe_load(_passing_review_bytes(folder, BOB).decode("utf-8"))
    for v in bob_raw["verdicts"]:
        if v["claim_id"] == f"{PMCID}.c01":
            v["verdict"] = "conflicts"
            v["note"] = "Disputed."
    (folder / "reviews").mkdir(exist_ok=True)
    (folder / "reviews" / "bob-reviewer.yaml").write_text(yaml.safe_dump(bob_raw, sort_keys=False), encoding="utf-8")
    (folder / "reviews" / "carol-reviewer.yaml").write_bytes(_passing_review_bytes(folder, CAROL))
    _git_ts(repo, 1_900_000_100, "Add dispute + agreeing review")

    stats_before = reviews.contributor_conflict_stats(repo / "papers")[ALICE["login"]]
    assert stats_before["conflicts"] == 1 and stats_before["conflicts_reviews_differ"] == 0

    monkeypatch.chdir(repo)
    monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
    claims_raw = (folder / "claims.yaml").read_bytes()
    names = ["bob-reviewer", "carol-reviewer"]
    base_exp_times = desk_feed.experiments_times(repo / "papers")[PMCID]

    for idx, (label, edited) in enumerate(
        (
            ("comment", orig_exp + b"# formatting note\n"),
            ("trailing_nl", orig_exp + b"\n\n"),
            ("key_order", yaml.safe_dump(yaml.safe_load(orig_exp), sort_keys=True).encode("utf-8")),
        ),
        start=1,
    ):
        (folder / "experiments.yaml").write_bytes(edited)
        _git_ts(repo, 1_900_100_000 + idx * 100, f"Cosmetic {label}")
        assert gate._fresh_review_count(folder) == 2, label
        assert desk_feed._fresh_names(folder, names, claims_raw) == names, label
        assert desk_feed.review_tasks(repo / "papers")[0][(PMCID, "review")]["slots"] == 0, label
        api, rem, head = _open_review_pr(tmp_path / f"cos_{label}", repo, pulls, DAVE, number=50 + idx)
        _refused(_check(api, repo, rem, head, number=50 + idx), "fail", "all 2 review slots are taken")

    # Cosmetic commits never appear in desk_feed.experiments_times
    assert desk_feed.experiments_times(repo / "papers")[PMCID] == base_exp_times

    # Adding/editing an unreferenced experiment (exp3) keeps both reviews fresh too
    edoc = yaml.safe_load(orig_exp.decode("utf-8"))
    edoc["experiments"].append(_exp("exp3"))
    (folder / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    _git_ts(repo, 1_900_200_000, "Add unreferenced exp3")
    assert gate._fresh_review_count(folder) == 2
    assert desk_feed._fresh_names(folder, names, claims_raw) == names

    # Conflict count remained protected
    stats_after = reviews.contributor_conflict_stats(repo / "papers")[ALICE["login"]]
    assert stats_after["conflicts"] == 1 and stats_after["conflicts_reviews_differ"] == 0


def test_legacy_review_without_experiments_sha256_frees_slot_only_on_dependency_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, pulls = _write_gate_compatible_entry(tmp_path)
    folder = repo / FOLDER
    orig_exp = (folder / "experiments.yaml").read_bytes()
    (folder / "reviews").mkdir(exist_ok=True)
    for num, user in enumerate((BOB, CAROL), start=55):
        (folder / "reviews" / f"{user['login']}.yaml").write_bytes(
            _passing_review_bytes(folder, user, include_exp_hash=False)
        )
        rsha = _git_ts(repo, 1_900_000_100 + num, f"Legacy review {user['login']}")
        pulls[rsha] = [{"number": num, "merged_at": "2026-12-05T00:00:00Z", "merge_commit_sha": rsha, "user": user}]

    monkeypatch.chdir(repo)
    monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
    claims_raw = (folder / "claims.yaml").read_bytes()

    # Cosmetic edit to experiments.yaml keeps legacy slots full
    (folder / "experiments.yaml").write_bytes(orig_exp + b"# comment\n")
    _git_ts(repo, 1_900_100_000, "Cosmetic edit with legacy reviews")
    assert gate._fresh_review_count(folder) == 2
    assert desk_feed.review_tasks(repo / "papers")[0][(PMCID, "review")]["slots"] == 0
    api_cos, rem_cos, head_cos = _open_review_pr(tmp_path / "leg_cos", repo, pulls, DAVE, number=60)
    _refused(_check(api_cos, repo, rem_cos, head_cos, number=60), "fail", "all 2 review slots are taken")

    # Biological edit to exp1 frees legacy reviews' slots (F1(a)), reopens desk task, and lets DAVE restore reader_verified
    edoc = yaml.safe_load(orig_exp.decode("utf-8"))
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    (folder / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    _git_ts(repo, 1_900_500_000, "Biological edit to exp1")

    assert gate._fresh_review_count(folder) == 0
    assert desk_feed._fresh_names(folder, ["bob-reviewer", "carol-reviewer"], claims_raw) == []
    rows, _ = desk_feed.review_tasks(repo / "papers")
    assert rows[(PMCID, "review")]["slots"] == 2
    assert rows[(PMCID, "review")]["merged_at"] == 1_900_500_000
    assert resolve_papers_verification_statuses(repo / "papers")[f"{PMCID}.c01"] == "unverified"

    # Reverting biological edit closes slots again
    (folder / "experiments.yaml").write_bytes(orig_exp)
    _git_ts(repo, 1_900_600_000, "Revert biological edit")
    assert gate._fresh_review_count(folder) == 2
    assert desk_feed.review_tasks(repo / "papers")[0][(PMCID, "review")]["slots"] == 0

    # Re-apply biological edit and land DAVE's review to restore reader_verified
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    (folder / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    _git_ts(repo, 1_900_700_000, "Re-apply biological edit")
    _land_review_pr(tmp_path, repo, pulls, DAVE, number=61, when=1_900_700_200)
    assert gate._fresh_review_count(folder) == 1
    assert resolve_papers_verification_statuses(repo / "papers")[f"{PMCID}.c01"] == "reader_verified"


def test_biological_experiments_edit_allows_rereview_to_move_conflict_to_reviews_differ(tmp_path: Path) -> None:
    """F2(a): after a biological experiments edit, 2 new supporters move conflicts to conflicts_reviews_differ."""
    repo = tmp_path / "repo"
    papers = repo / "papers"
    pid = "PMC9371005"
    folder = _write_entry_with_experiments(
        papers,
        pid,
        [_claim_with_exp("c01", "exp1"), _claim_with_exp("c02", "exp2", direction="decrease", label=SYNTH_GENE_B)],
        [_exp("exp1"), _exp("exp2")],
    )
    _init_repo(repo)
    _write_review_with_exp_hash(folder, "rev-a", 9501, {"c01": {"verdict": "conflicts"}, "c02": {"verdict": "conflicts"}})
    _write_review_with_exp_hash(folder, "rev-b", 9502, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}})
    _git_ts(repo, 1_900_000_100, "Disputes and supporter")

    before = reviews.contributor_conflict_stats(papers)["synth-author"]
    assert before["conflicts"] == 2 and before["conflicts_reviews_differ"] == 0
    assert resolve_papers_verification_statuses(papers) == {f"{pid}.c01": "disputed", f"{pid}.c02": "disputed"}

    edoc = yaml.safe_load((folder / "experiments.yaml").read_text(encoding="utf-8"))
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    (folder / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    _git_ts(repo, 1_900_200_000, "Biological edit to exp1")
    assert gate._fresh_review_count(folder) == 0

    _write_review_with_exp_hash(folder, "rev-c", 9503, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}})
    _write_review_with_exp_hash(folder, "rev-d", 9504, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}})
    _git_ts(repo, 1_900_300_000, "Two new agreeing reviews")

    after = reviews.contributor_conflict_stats(papers)["synth-author"]
    assert after["conflicts"] == 0 and after["conflicts_reviews_differ"] == 2
    statuses_after = resolve_papers_verification_statuses(papers)
    # c01 (exp1 changed) resolves to reader_verified under KAN-368; c02 (exp2 unchanged) stays disputed under KAN-103.
    assert statuses_after[f"{pid}.c01"] == "reader_verified"
    assert statuses_after[f"{pid}.c02"] == "disputed"


def test_review_max_files_ceiling_still_enforced_when_experiments_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, pulls = _write_gate_compatible_entry(tmp_path)
    folder = repo / FOLDER
    (folder / "reviews").mkdir(exist_ok=True)
    for i in range(gate.REVIEW_MAX_FILES):
        user = {"login": f"rev-cap-{i}", "id": 8000 + i}
        (folder / "reviews" / f"{user['login']}.yaml").write_bytes(_passing_review_bytes(folder, user))
    _gate_git(repo, "add", "-A")
    _gate_git(repo, "commit", "-qm", "Add 20 hashed reviews")

    edoc = yaml.safe_load((folder / "experiments.yaml").read_text(encoding="utf-8"))
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    (folder / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    _gate_git(repo, "add", "-A")
    _gate_git(repo, "commit", "-qm", "Stale all 20 via experiments.yaml")

    assert gate._fresh_review_count(folder) == 0

    api, remote, head = _open_review_pr(tmp_path / "cap21", repo, pulls, DAVE, number=45)
    _refused(_check(api, repo, remote, head, number=45), "fail", f"no paper takes more than {gate.REVIEW_MAX_FILES}")
    with pytest.raises(gate.GateError, match=f"no paper takes more than {gate.REVIEW_MAX_FILES}"):
        _merge(api, repo, remote, head, number=45)

    monkeypatch.chdir(repo)
    monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
    rows, _ = desk_feed.review_tasks(repo / "papers")
    assert rows[(PMCID, "review")]["slots"] == 0


def test_security_fail_closed_and_f3_mutants_killed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    pid = "PMC9371003"
    folder = _write_entry_with_experiments(
        papers,
        pid,
        [_claim_with_exp("c01", "exp1"), _claim_with_exp("c02", "exp2", direction="decrease", label=SYNTH_GENE_B)],
        [_exp("exp1"), _exp("exp2")],
    )
    _init_repo(repo)
    _write_review_with_exp_hash(folder, "rev-a", 9411, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}})
    _write_review_with_exp_hash(folder, "rev-b", 9412, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}})
    _git_ts(repo, 1_900_000_100, "Two hashed reviews")

    claims_raw = (folder / "claims.yaml").read_bytes()
    raw_sha = hashlib.sha256(claims_raw).hexdigest()
    content_sha = claims_content_sha256(claims_raw)
    real_exp_sha = hashlib.sha256((folder / "experiments.yaml").read_bytes()).hexdigest()

    # Biological edit so valid reviews would otherwise free slots
    edoc = yaml.safe_load((folder / "experiments.yaml").read_text(encoding="utf-8"))
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    edited_bytes = yaml.safe_dump(edoc, sort_keys=False).encode("utf-8")
    (folder / "experiments.yaml").write_bytes(edited_bytes)
    _git_ts(repo, 1_900_100_200, "Biological edit to exp1")
    assert gate._fresh_review_count(folder) == 0
    assert desk_feed._fresh_names(folder, ["rev-a", "rev-b"], claims_raw) == []

    # 1. Duplicate/malformed/non-hex/numeric/folded experiments_sha256 fail closed in BOTH gate & desk (kills gv_duplicate_lines_read & closes F4)
    rev_a_path = folder / "reviews" / "rev-a.yaml"
    base_text = rev_a_path.read_text(encoding="utf-8")
    other_exp_sha = "a" * 64
    for bad_line in (
        "experiments_sha256: not-a-hex-hash",
        "experiments_sha256: " + ("A" * 64),
        "experiments_sha256: true",
        "experiments_sha256: 12345",
        "experiments_sha256: " + ("0" * 64),
        "experiments_sha256: null",
        "experiments_sha256: >-\n  " + ("b" * 64),
        f"experiments_sha256: {real_exp_sha}\nexperiments_sha256: {other_exp_sha}",
        f"experiments_sha256: {other_exp_sha}\nexperiments_sha256: {other_exp_sha}",
    ):
        rev_a_path.write_text(base_text.replace(f"experiments_sha256: {real_exp_sha}", bad_line), encoding="utf-8")
        assert gate._fresh_review_count(folder) == 1
        assert desk_feed._fresh_names(folder, ["rev-a", "rev-b"], claims_raw) == ["rev-a"]

    # Missing/empty/malformed verdicts fail closed
    doc_empty_v = yaml.safe_load(base_text)
    doc_empty_v["verdicts"] = []
    rev_a_path.write_text(yaml.safe_dump(doc_empty_v, sort_keys=False), encoding="utf-8")
    assert gate._fresh_review_count(folder) == 1
    assert desk_feed._fresh_names(folder, ["rev-a", "rev-b"], claims_raw) == ["rev-a"]

    # Backward-compatible 3-arg calls ignore experiments_sha256
    assert gate._review_text_is_fresh(base_text.replace(real_exp_sha, other_exp_sha), raw_sha, content_sha) is True
    rev_a_path.write_text(base_text, encoding="utf-8")

    # 2. Claims-stale review MUST STILL count as fresh when experiments.yaml is unreadable/dir/symlink (kills F3 mutants!)
    rev_b_path = folder / "reviews" / "rev-b.yaml"
    rev_b_stale_claims = yaml.safe_load(rev_b_path.read_text(encoding="utf-8"))
    rev_b_stale_claims["claims_content_sha256"] = "f" * 64
    rev_b_path.write_text(yaml.safe_dump(rev_b_stale_claims, sort_keys=False), encoding="utf-8")
    assert gate._fresh_review_count(folder) == 0
    assert desk_feed._fresh_names(folder, ["rev-a", "rev-b"], claims_raw) == []

    exp_path = folder / "experiments.yaml"
    # 2a. Symlinked experiments.yaml (valid & broken)
    exp_path.unlink()
    exp_path.symlink_to(folder / "paper.yaml")
    assert gate._fresh_review_count(folder) == 2
    assert desk_feed._fresh_names(folder, ["rev-a", "rev-b"], claims_raw) == ["rev-a", "rev-b"]
    exp_path.unlink()
    exp_path.symlink_to(folder / "does-not-exist.yaml")
    assert gate._fresh_review_count(folder) == 2
    assert desk_feed._fresh_names(folder, ["rev-a", "rev-b"], claims_raw) == ["rev-a", "rev-b"]

    # 2b. experiments.yaml as a directory (kills gv_not_regular_ignored)
    exp_path.unlink()
    exp_path.mkdir()
    assert gate._fresh_review_count(folder) == 2
    assert desk_feed._fresh_names(folder, ["rev-a", "rev-b"], claims_raw) == ["rev-a", "rev-b"]
    exp_path.rmdir()

    # 2c. Missing experiments.yaml keeps claims-fresh fresh and claims-stale stale
    assert gate._fresh_review_count(folder) == 1
    assert desk_feed._fresh_names(folder, ["rev-a", "rev-b"], claims_raw) == ["rev-a"]

    # 2d. Unreadable experiments.yaml (chmod 000) keeps BOTH claims-fresh & claims-stale fresh (kills gv_exp_error_fails_open & df_read_error_fails_open)
    exp_path.write_bytes(edited_bytes)
    if os.geteuid() != 0:
        exp_path.chmod(0o000)
        try:
            assert gate._fresh_review_count(folder) == 2
            assert desk_feed._fresh_names(folder, ["rev-a", "rev-b"], claims_raw) == ["rev-a", "rev-b"]
        finally:
            exp_path.chmod(0o644)

    # 3. Shallow clone and uncommitted review file fail closed ("no_history")
    rev_b_path.write_text(base_text.replace("rev-a", "rev-b"), encoding="utf-8")
    _write_review_with_exp_hash(folder, "rev-c", 9413, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}})
    # rev-c is uncommitted -> counts as fresh while committed rev-a/rev-b count as stale
    assert gate._fresh_review_count(folder) == 1
    assert desk_feed._fresh_names(folder, ["rev-a", "rev-b", "rev-c"], claims_raw) == ["rev-c"]
    (folder / "reviews" / "rev-c.yaml").unlink()

    shallow = tmp_path / "shallow"
    subprocess.run(["git", "clone", "--depth=1", f"file://{repo}", str(shallow)], check=True, capture_output=True)
    sh_folder = shallow / "papers" / pid[:7] / pid
    assert gate._fresh_review_count(sh_folder) == 2
    assert desk_feed._fresh_names(sh_folder, ["rev-a", "rev-b"], claims_raw) == ["rev-a", "rev-b"]


def test_confirmations_and_blind_passes_unaffected_by_experiments_edit(tmp_path: Path) -> None:
    folder = tmp_path / "papers" / "PMC9371" / "PMC9371004"
    folder.mkdir(parents=True)
    claims_raw = yaml.safe_dump(
        {"schema_version": "0.4", "claims": [_claim_with_exp("c01", "exp1")], "citations": []},
        sort_keys=False,
    ).encode("utf-8")
    (folder / "claims.yaml").write_bytes(claims_raw)
    (folder / "experiments.yaml").write_text(
        yaml.safe_dump({"schema_version": "0.4", "experiments": [_exp("exp1")]}, sort_keys=False),
        encoding="utf-8",
    )
    raw_sha = hashlib.sha256(claims_raw).hexdigest()
    content_sha = claims_content_sha256(claims_raw)
    stale_exp_sha = "f" * 64

    for sub in ("confirmations", "blind_passes"):
        (folder / sub).mkdir()
        for who in ("u1", "u2"):
            (folder / sub / f"{who}.yaml").write_text(
                yaml.safe_dump(
                    {
                        "claims_sha256": raw_sha,
                        "claims_content_sha256": content_sha,
                        "experiments_sha256": stale_exp_sha,
                    },
                    sort_keys=False,
                ),
                encoding="utf-8",
            )

    assert gate._fresh_confirmation_count(folder) == 2
    assert gate._fresh_blind_pass_count(folder) == 2


def test_merge_worker_without_pyyaml_merges_after_experiments_edit_and_fails_closed_on_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed, origin, checkout = _setup_real_git_pr_repo(tmp_path)
    folder = FOLDER
    c01 = _claim_with_exp("c01", "exp1", direction="increase")
    c02 = _claim_with_exp("c02", "exp2", direction="decrease", label=SYNTH_GENE_B)
    c01["claim_id"] = f"{PMCID}.c01"
    c02["claim_id"] = f"{PMCID}.c02"
    claims_raw = yaml.safe_dump({"schema_version": "0.4", "claims": [c01, c02], "citations": []}, sort_keys=False).encode("utf-8")
    exp_doc = {
        "schema_version": "0.4",
        "models": [],
        "contexts": [{"context_id": "ctx1", "taxon": "NCBITaxon:9606", "anatomy": [], "cell_type": [], "disease_state": None, "model_system": "human_in_vivo", "sex": "not_reported", "age_or_stage": "not_reported"}],
        "experiments": [_exp("exp1"), _exp("exp2")],
    }
    paper_raw = yaml.safe_dump(
        {
            "schema_version": "0.4",
            "paper_id": PMCID,
            "kind": "research",
            "pmcid": PMCID,
            "title": "Test",
            "year": 2026,
            "journal": "J",
            "access_status": "open_access_reuse",
            "license": "CC-BY-4.0",
            "retracted": False,
            "provenance": {"contributor": ALICE["login"], "contributor_id": ALICE["id"]},
        },
        sort_keys=False,
    ).encode("utf-8")
    (seed / folder).mkdir(parents=True)
    (seed / folder / "paper.yaml").write_bytes(paper_raw)
    (seed / folder / "claims.yaml").write_bytes(claims_raw)
    (seed / folder / "experiments.yaml").write_text(yaml.safe_dump(exp_doc, sort_keys=False), encoding="utf-8")
    _gate_git(seed, "add", "-A")
    _gate_git(seed, "commit", "-qm", "Seed entry")

    (seed / folder / "reviews").mkdir()
    (seed / folder / "reviews" / "bob-reviewer.yaml").write_bytes(_passing_review_bytes(seed / folder, BOB))
    (seed / folder / "reviews" / "carol-reviewer.yaml").write_bytes(_passing_review_bytes(seed / folder, CAROL))
    _gate_git(seed, "add", "-A")
    _gate_git(seed, "commit", "-qm", "Add 2 reviews")

    exp_doc["experiments"][0]["assay"] = "OBI:0000854"
    (seed / folder / "experiments.yaml").write_text(yaml.safe_dump(exp_doc, sort_keys=False), encoding="utf-8")
    _gate_git(seed, "add", "-A")
    _gate_git(seed, "commit", "-qm", "Biological edit to exp1")
    _gate_git(seed, "push", "-q", str(origin), "HEAD:refs/heads/main")
    base_sha = _gate_git(seed, "rev-parse", "HEAD")

    claims_hash = f"{hashlib.sha256(claims_raw).hexdigest()}:{gate.claims_content_sha256(claims_raw)}"
    reviews_hash = gate._checked_reviews_hint(seed / folder)
    assert reviews_hash is not None and reviews_hash.endswith(":0")

    work = tmp_path / "work_dave"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    _gate_git(work, "config", "user.name", "Dave")
    _gate_git(work, "config", "user.email", "fake")
    _gate_git(work, "checkout", "-qb", "pr-dave")
    dave_raw = _passing_review_bytes(work / folder, DAVE)
    (work / folder / "reviews" / "dave-reviewer.yaml").write_bytes(dave_raw)
    _gate_git(work, "add", "-A")
    _gate_git(work, "commit", "-qm", "Add Dave review")
    head_sha = _gate_git(work, "rev-parse", "HEAD")
    _gate_git(work, "push", "-q", str(origin), "HEAD:refs/pull/401/head")
    pr_files = [{"filename": f"{folder}/reviews/dave-reviewer.yaml", "status": "added", "sha": _gate_git(work, "rev-parse", f"HEAD:{folder}/reviews/dave-reviewer.yaml")}]
    pr = {
        "number": 401, "state": "open", "draft": False, "merged": False,
        "base": {"ref": "main", "sha": base_sha}, "head": {"sha": head_sha},
        "user": DAVE, "commits": 1, "changed_files": 1,
        "body": f"Paper: {PMCID}\nBlocked: none\n",
        "mergeable": True, "mergeable_state": "clean", "labels": [{"name": "checked"}],
    }

    class _API(_StatefulMockGitHubAPI):
        def list_pr_files(self, pr_number: int, max_files: int = 3000) -> list[dict[str, Any]]:
            return pr_files

        def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
            return [{"state": "closed", "merged_at": "2026-12-11T00:00:00Z", "merge_commit_sha": commit_sha, "base": {"ref": "main"}, "user": ALICE}]

        def get_commit(self, commit_sha: str) -> dict[str, Any]:
            names = subprocess.run(
                ["git", "-C", str(seed), "diff-tree", "--no-commit-id", "--name-only", "-r", commit_sha],
                check=True, capture_output=True, text=True,
            ).stdout.splitlines()
            return {"sha": commit_sha, "files": [{"filename": n} for n in names if n]}

        def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
            raw = subprocess.run(["git", "-C", str(origin), "show", f"{sha}:{folder}/reviews/dave-reviewer.yaml"], check=True, capture_output=True).stdout
            (seed / folder / "reviews" / "dave-reviewer.yaml").write_bytes(raw)
            _gate_git(seed, "add", "-A")
            _gate_git(seed, "commit", "-qm", title)
            new_main = _gate_git(seed, "rev-parse", "HEAD")
            _gate_git(seed, "push", "-q", str(origin), "HEAD:refs/heads/main")
            self.main_sha = new_main
            self.prs[pr_number]["state"] = "closed"
            self.prs[pr_number]["merged"] = True
            return {"merged": True, "sha": new_main}

    # Without checked_reviews hint while yaml is unavailable: fails closed (slots taken)
    api_nohint = _API(main_sha=base_sha, prs={401: dict(pr)})
    payload_nohint = _make_gate_artifact_payload(
        401, head_sha, checker_main_sha=base_sha, pmcid=PMCID, mode="review_add",
        body=pr["body"], claims_hash=claims_hash, checked_at="2026-12-11T10:00:00Z",
    )
    api_nohint.add_gate_artifact_run(4010, 401, head_sha, payload_nohint)
    monkeypatch.setitem(sys.modules, "yaml", None)
    summary_fail = mw.run_merge_worker(
        api_nohint, repo_root=checkout, refresh_main=True, remote_url=str(origin), allow_local_remote=True, owner_login="Harlan144",
    )
    assert summary_fail["merged"] == [] and any(s["pr_number"] == 401 and "review slots" in s["detail"] for s in summary_fail["skipped"])

    # With checked_reviews hint while yaml is unavailable: merges cleanly
    api_ok = _API(main_sha=base_sha, prs={401: dict(pr)})
    payload_ok = {**payload_nohint, "reviews_hash": reviews_hash}
    api_ok.add_gate_artifact_run(4011, 401, head_sha, payload_ok)
    summary_ok = mw.run_merge_worker(
        api_ok, repo_root=checkout, refresh_main=True, remote_url=str(origin), allow_local_remote=True, owner_login="Harlan144",
    )
    assert [m["pr_number"] for m in summary_ok["merged"]] == [401]


def test_cat_file_batch_handles_2600_specs_without_deadlock(tmp_path: Path) -> None:
    """R2-F1: _cat_file_batch streams stdin from a writer thread so >64 KiB spec batches never deadlock."""
    repo = tmp_path / "repo"
    papers = repo / "papers"
    n_specs = 2600
    for i in range(n_specs):
        d = papers / "PMC9400" / f"PMC9400{i // 10:04d}" / "reviews"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"rev-{i}.yaml").write_text("schema_version: review-0.1\nnote: " + ("x" * 1500) + "\n", encoding="utf-8")
    _init_repo(repo)
    specs = [f"HEAD:papers/PMC9400/PMC9400{i // 10:04d}/reviews/rev-{i}.yaml" for i in range(n_specs)]
    seen: list[int] = []
    reviews._cat_file_batch(papers, specs, lambda idx, raw: seen.append(idx if raw is not None else -1) and False)
    assert len(seen) == n_specs and all(idx >= 0 for idx in seen)


def test_desk_feed_scopes_first_filings_to_history_needed_papers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2-F1: desk_feed constructs at most one _FirstFilings per run, scoped strictly to papers needing history."""
    repo = tmp_path / "repo"
    papers = repo / "papers"
    p_legacy = "PMC9371101"
    p_hashed_ok = "PMC9371102"
    p_no_exp = "PMC9371103"
    p_unsampled = "PMC9371104"

    f_legacy = _write_entry_with_experiments(papers, p_legacy, [_claim_with_exp("c01", "exp1")], [_exp("exp1")])
    f_hashed = _write_entry_with_experiments(papers, p_hashed_ok, [_claim_with_exp("c01", "exp1")], [_exp("exp1")])
    f_no_exp = _write_entry_with_experiments(papers, p_no_exp, [_claim_with_exp("c01", "exp1")], [_exp("exp1")])
    (f_no_exp / "experiments.yaml").unlink()
    f_unsampled = _write_entry_with_experiments(papers, p_unsampled, [_claim_with_exp("c01", "exp1")], [_exp("exp1")])
    _init_repo(repo)

    _write_review_with_exp_hash(f_legacy, "rev-leg", 9601, {"c01": {"verdict": "agrees"}}, include_exp_hash=False)
    _write_review_with_exp_hash(f_hashed, "rev-hash", 9602, {"c01": {"verdict": "agrees"}}, include_exp_hash=True)
    _write_review_with_exp_hash(f_no_exp, "rev-noexp", 9603, {"c01": {"verdict": "agrees"}}, include_exp_hash=False)
    _write_review_with_exp_hash(f_unsampled, "rev-unsamp", 9604, {"c01": {"verdict": "agrees"}}, include_exp_hash=False)
    _git_ts(repo, 1_900_000_100, "Add reviews across 4 papers")

    # Edit exp1 on p_legacy so it needs history resolution
    edoc = yaml.safe_load((f_legacy / "experiments.yaml").read_text(encoding="utf-8"))
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    (f_legacy / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    _git_ts(repo, 1_900_200_000, "Edit exp1 on legacy paper")

    recorded: list[tuple[list[Path], bool]] = []
    orig_cls = reviews._FirstFilings

    def spy_filings(root: Path, paths: list[Path], **kwargs: Any) -> reviews._FirstFilings:
        recorded.append((list(paths), bool(kwargs.get("load_docs", True))))
        return orig_cls(root, paths, **kwargs)

    monkeypatch.chdir(repo)
    monkeypatch.setattr(reviews, "_FirstFilings", spy_filings)
    monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: paper != p_unsampled)

    rows, _ = desk_feed.review_tasks(repo / "papers")
    assert rows[(p_legacy, "review")]["slots"] == 2
    assert rows[(p_hashed_ok, "review")]["slots"] == 1
    assert rows[(p_no_exp, "review")]["slots"] == 1
    assert len(recorded) == 1
    assert recorded[0][0] == [f_legacy / "reviews" / "rev-leg.yaml"]
    assert recorded[0][1] is False


def test_gate_fresh_review_count_cache_invalidates_on_mutations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2-F1: gate._fresh_review_count reuses cached state on identical repeats and invalidates on any mutation."""
    repo = tmp_path / "repo"
    papers = repo / "papers"
    pid = "PMC9371105"
    folder = _write_entry_with_experiments(papers, pid, [_claim_with_exp("c01", "exp1")], [_exp("exp1")])
    _init_repo(repo)
    _write_review_with_exp_hash(folder, "rev-a", 9611, {"c01": {"verdict": "agrees"}}, include_exp_hash=False)
    _git_ts(repo, 1_900_000_100, "Add legacy review")

    assert gate._fresh_review_count(folder) == 1
    assert gate._fresh_review_count(folder) == 1

    # Working-tree experiments.yaml edit invalidates immediately (before commit)
    edoc = yaml.safe_load((folder / "experiments.yaml").read_text(encoding="utf-8"))
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    (folder / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    assert gate._fresh_review_count(folder) == 0
    _git_ts(repo, 1_900_100_000, "Commit assay edit")
    assert gate._fresh_review_count(folder) == 0

    # Untracked vs staged-in-index review invalidates on git add / git reset even without HEAD change
    extra = _write_review_with_exp_hash(folder, "rev-b", 9612, {"c01": {"verdict": "agrees"}}, include_exp_hash=False)
    assert gate._fresh_review_count(folder) == 1  # rev-b untracked -> fresh, rev-a stale
    _gate_git(repo, "add", str(extra.relative_to(repo)))
    assert gate._fresh_review_count(folder) == 1
    _gate_git(repo, "reset", "-q")
    extra.unlink()

    # Removing git from PATH still raises HistoryUnavailable
    empty_bin = tmp_path / "emptybin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    with pytest.raises(reviews.HistoryUnavailable):
        gate._fresh_review_count(folder)


def test_unmatched_hashed_review_stays_fresh_and_missing_experiments_frees_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2-F2 & rv_missing_status_kept: squashed unmatched hashed review stays fresh; legacy before experiments.yaml frees."""
    # 1. R2-F2: owner squash removes old experiments.yaml commit -> status == "unmatched" must keep slot
    repo = tmp_path / "repo_sq"
    papers = repo / "papers"
    pid = "PMC9371106"
    folder = _write_entry_with_experiments(papers, pid, [_claim_with_exp("c01", "exp1")], [_exp("exp1")])
    _init_repo(repo)
    _write_review_with_exp_hash(folder, "rev-a", 9621, {"c01": {"verdict": "agrees"}})
    _write_review_with_exp_hash(folder, "rev-b", 9622, {"c01": {"verdict": "agrees"}})
    _git_ts(repo, 1_900_000_100, "Add hashed reviews")

    edoc = yaml.safe_load((folder / "experiments.yaml").read_text(encoding="utf-8"))
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    (folder / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    _git_ts(repo, 1_900_200_000, "Biological edit")
    assert gate._fresh_review_count(folder) == 0

    squashed = tmp_path / "squashed"
    shutil.copytree(repo, squashed, ignore=shutil.ignore_patterns(".git"))
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=squashed, check=True)
    _git_ts(squashed, 1_900_300_000, "Squashed history")
    sq_folder = squashed / "papers" / pid[:7] / pid
    claims_raw = (sq_folder / "claims.yaml").read_bytes()
    assert gate._fresh_review_count(sq_folder) == 2
    assert desk_feed._fresh_names(sq_folder, ["rev-a", "rev-b"], claims_raw) == ["rev-a", "rev-b"]
    # Tally still drops reader_verified on unmatched history
    assert resolve_papers_verification_statuses(squashed / "papers")[f"{pid}.c01"] == "unverified"

    # 2. rv_missing_status_kept: legacy review committed BEFORE experiments.yaml existed frees slot once experiments.yaml is added
    repo2 = tmp_path / "repo_missing"
    papers2 = repo2 / "papers"
    pid2 = "PMC9371107"
    folder2 = _write_entry_with_experiments(papers2, pid2, [_claim_with_exp("c01", "exp1")], [_exp("exp1")])
    saved_exp = (folder2 / "experiments.yaml").read_bytes()
    (folder2 / "experiments.yaml").unlink()
    _init_repo(repo2)
    _write_review_with_exp_hash(folder2, "rev-leg", 9623, {"c01": {"verdict": "agrees"}}, include_exp_hash=False)
    _git_ts(repo2, 1_900_000_100, "Legacy review before experiments.yaml")
    (folder2 / "experiments.yaml").write_bytes(saved_exp)
    _git_ts(repo2, 1_900_200_000, "Add experiments.yaml after legacy review")
    claims2 = (folder2 / "claims.yaml").read_bytes()
    assert gate._fresh_review_count(folder2) == 0
    assert desk_feed._fresh_names(folder2, ["rev-leg"], claims2) == []


def test_unjudged_claim_edit_and_fail_closed_history_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2-F3: kill rv_unjudged_claims_count and all fail-closed branch survivors in reviews.fresh_review_files."""
    repo = tmp_path / "repo"
    papers = repo / "papers"
    pid = "PMC9371108"
    folder = _write_entry_with_experiments(
        papers,
        pid,
        [
            _claim_with_exp("c01", "exp1"),
            _claim_with_exp("c02", "exp2", direction="decrease", label=SYNTH_GENE_B),
            _claim_with_exp("c03", "exp3", direction="increase", label="TP53"),
        ],
        [_exp("exp1"), _exp("exp2"), _exp("exp3")],
    )
    _init_repo(repo)
    # Reviews judge c01 and c02 only; c03 (backed by exp3) is unjudged
    for idx, (rname, rid, inc_exp) in enumerate((("rev-a", 9631, True), ("rev-b", 9632, False))):
        rp = _write_review_with_exp_hash(folder, rname, rid, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}}, include_exp_hash=inc_exp)
        rdoc = yaml.safe_load(rp.read_text(encoding="utf-8"))
        rdoc["verdicts"] = [v for v in rdoc["verdicts"] if v["claim_id"] not in ("c03", f"{pid}.c03")]
        rp.write_text(yaml.safe_dump(rdoc, sort_keys=False), encoding="utf-8")
    _git_ts(repo, 1_900_000_100, "Hashed and legacy reviews judging c01/c02 only")

    claims_raw = (folder / "claims.yaml").read_bytes()
    exp_path = folder / "experiments.yaml"
    edoc = yaml.safe_load(exp_path.read_text(encoding="utf-8"))
    # Edit exp3 (only backs unjudged c03) -> MUST keep both slots (kills rv_unjudged_claims_count)
    edoc["experiments"][2]["assay"] = "OBI:0000854"
    exp_path.write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    _git_ts(repo, 1_900_100_000, "Edit exp3 backing unjudged c03")
    assert gate._fresh_review_count(folder) == 2
    assert desk_feed._fresh_names(folder, ["rev-a", "rev-b"], claims_raw) == ["rev-a", "rev-b"]

    # Now edit exp1 (judged) -> frees both slots
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    valid_edited = yaml.safe_dump(edoc, sort_keys=False).encode("utf-8")
    exp_path.write_bytes(valid_edited)
    _git_ts(repo, 1_900_200_000, "Edit exp1 backing judged c01")
    assert gate._fresh_review_count(folder) == 0

    # rv_parsed_only_key_frees: quoted key `"experiments_sha256":` absent from line-start must fail closed, not act legacy
    rev_a = folder / "reviews" / "rev-a.yaml"
    orig_a = rev_a.read_text(encoding="utf-8")
    rev_a.write_text(orig_a.replace("experiments_sha256:", '"experiments_sha256":'), encoding="utf-8")
    assert gate._fresh_review_count(folder) == 1
    assert desk_feed._fresh_names(folder, ["rev-a", "rev-b"], claims_raw) == ["rev-a"]
    rev_a.write_text(orig_a, encoding="utf-8")

    # rv_no_history_status_frees: staged-only legacy review (in index, no commit) must fail closed
    rev_staged = _write_review_with_exp_hash(
        folder, "rev-staged", 9633, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}}, include_exp_hash=False
    )
    _gate_git(repo, "add", str(rev_staged.relative_to(repo)))
    assert gate._fresh_review_count(folder) == 1
    assert desk_feed._fresh_names(folder, ["rev-a", "rev-b", "rev-staged"], claims_raw) == ["rev-staged"]
    _gate_git(repo, "reset", "-q")
    rev_staged.unlink()

    # rv_unparsable_current_frees: unparsable current experiments.yaml must fail closed
    exp_path.write_bytes(b": [unclosed\n")
    assert gate._fresh_review_count(folder) == 2
    assert desk_feed._fresh_names(folder, ["rev-a", "rev-b"], claims_raw) == ["rev-a", "rev-b"]
    exp_path.write_bytes(valid_edited)

    # rv_history_error_frees: HistoryUnavailable during experiments_for_reviews must fail closed
    monkeypatch.setattr(
        reviews._FirstFilings,
        "experiments_for_reviews",
        lambda self, items: (_ for _ in ()).throw(reviews.HistoryUnavailable("boom")),
    )
    assert gate._fresh_review_count(folder) == 2
    assert desk_feed._fresh_names(folder, ["rev-a", "rev-b"], claims_raw) == ["rev-a", "rev-b"]
    monkeypatch.undo()

    # rv_unparsable_reviewed_frees: legacy review over committed unparsable experiments.yaml must fail closed
    repo3 = tmp_path / "repo_bad_old"
    folder3 = _write_entry_with_experiments(repo3 / "papers", "PMC9371109", [_claim_with_exp("c01", "exp1")], [_exp("exp1")])
    (folder3 / "experiments.yaml").write_bytes(b": [unclosed\n")
    _init_repo(repo3)
    _write_review_with_exp_hash(folder3, "rev-leg", 9634, {"c01": {"verdict": "agrees"}}, include_exp_hash=False)
    _git_ts(repo3, 1_900_000_100, "Legacy review over invalid experiments.yaml")
    (folder3 / "experiments.yaml").write_text(yaml.safe_dump({"schema_version": "0.4", "experiments": [_exp("exp1")]}, sort_keys=False), encoding="utf-8")
    _git_ts(repo3, 1_900_100_000, "Fix experiments.yaml")
    assert gate._fresh_review_count(folder3) == 1
    assert desk_feed._fresh_names(folder3, ["rev-leg"], (folder3 / "claims.yaml").read_bytes()) == ["rev-leg"]


def test_check_emits_reviews_hash_and_batch_merge_uses_hint_without_pyyaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2-F3: kill ck_record_hint_dropped, ck_artifact_hint_dropped, and mg_batch_hint_ignored."""
    repo, pulls = _write_gate_compatible_entry(tmp_path)
    folder = repo / FOLDER
    (folder / "reviews").mkdir(exist_ok=True)
    for num, user in enumerate((BOB, CAROL), start=70):
        (folder / "reviews" / f"{user['login']}.yaml").write_bytes(_passing_review_bytes(folder, user, include_exp_hash=False))
        rsha = _git_ts(repo, 1_900_000_100 + num, f"Legacy review {user['login']}")
        pulls[rsha] = [{"number": num, "merged_at": "2026-12-05T00:00:00Z", "merge_commit_sha": rsha, "user": user}]

    edoc = yaml.safe_load((folder / "experiments.yaml").read_text(encoding="utf-8"))
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    (folder / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    _git_ts(repo, 1_900_500_000, "Biological edit to exp1")

    expected_hint = gate._checked_reviews_hint(folder)
    assert expected_hint is not None and expected_hint.endswith(":0")

    dave_raw = _passing_review_bytes(folder, DAVE)
    api, remote, head = _open_review_pr(tmp_path / "pr_hint", repo, pulls, DAVE, number=75, raw=dave_raw)
    vout = tmp_path / "verdict.json"
    out = gate.run_check(
        api, repo, 75, "pull_request_target", expected_sha=head, remote_url=remote,
        allow_local_remote=True, stage_runner=_stage, verdict_out=vout,
    )
    assert out is not None and out["verdict"] == "merge", _summary(out)
    artifact = json.loads(vout.read_text(encoding="utf-8"))
    assert artifact.get("reviews_hash") == expected_hint
    assert [r.get("reviews_hash") for r in artifact["results"]] == [expected_hint]

    # mg_batch_hint_ignored: merge.py's _verify_folder_rules_on_main applies expected_reviews_hash without PyYAML
    claims_raw = (folder / "claims.yaml").read_bytes()
    claims_hint = f"{hashlib.sha256(claims_raw).hexdigest()}:{gate.claims_content_sha256(claims_raw)}"
    cls = gate.FileClassification(
        "review_add", pmcid=PMCID, shard="PMC9876", folder=FOLDER,
        files_by_name={"reviews/dave-reviewer.yaml": {}},
    )
    raw_blobs = {
        "reviews/dave-reviewer.yaml": dave_raw,
        "paper.yaml": (folder / "paper.yaml").read_bytes(),
        "claims.yaml": claims_raw,
        "experiments.yaml": (folder / "experiments.yaml").read_bytes(),
    }
    monkeypatch.setitem(sys.modules, "yaml", None)
    gate.set_checked_claims(claims_hint)
    try:
        with pytest.raises(gate.GateError, match="review slots are taken"):
            gate._verify_folder_rules_on_main(
                api, repo, 75, head, "pull_request_target", cls, raw_blobs,
                author_login=DAVE["login"], author_id=DAVE["id"], expected_reviews_hash=None,
            )
        title, _, _ = gate._verify_folder_rules_on_main(
            api, repo, 75, head, "pull_request_target", cls, raw_blobs,
            author_login=DAVE["login"], author_id=DAVE["id"], expected_reviews_hash=expected_hint,
        )
        assert PMCID in title
    finally:
        gate.set_checked_claims("")
        gate.set_checked_reviews("")


def test_stdlib_reviews_hash_hint_drift_and_pre_deploy_no_hint_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2-F3 & R2-F4: hint binds to claims+experiments+review bytes (kills gv_hint_any_state / gv_state_sha_omits_*);
    pre-deploy artifact without reviews_hash fails closed cleanly when claims-stale + legacy are mixed."""
    repo, pulls = _write_gate_compatible_entry(tmp_path)
    folder = repo / FOLDER
    (folder / "reviews").mkdir(exist_ok=True)
    bob_path = folder / "reviews" / "bob-reviewer.yaml"
    carol_path = folder / "reviews" / "carol-reviewer.yaml"
    bob_path.write_bytes(_passing_review_bytes(folder, BOB, include_exp_hash=False))
    carol_doc = yaml.safe_load(_passing_review_bytes(folder, CAROL, include_exp_hash=False).decode("utf-8"))
    carol_doc["claims_content_sha256"] = "f" * 64  # claims-stale
    carol_path.write_text(yaml.safe_dump(carol_doc, sort_keys=False), encoding="utf-8")
    _git_ts(repo, 1_900_000_100, "Legacy + claims-stale reviews")

    orig_exp = (folder / "experiments.yaml").read_bytes()
    edoc = yaml.safe_load(orig_exp.decode("utf-8"))
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    edited_exp = yaml.safe_dump(edoc, sort_keys=False).encode("utf-8")
    (folder / "experiments.yaml").write_bytes(edited_exp)
    _git_ts(repo, 1_900_200_000, "Biological edit frees bob too")

    claims_raw = (folder / "claims.yaml").read_bytes()
    claims_hint = f"{hashlib.sha256(claims_raw).hexdigest()}:{gate.claims_content_sha256(claims_raw)}"
    freed_hint = gate._checked_reviews_hint(folder)
    assert freed_hint is not None and freed_hint.endswith(":0")
    assert gate._fresh_review_count(folder) == 0

    with monkeypatch.context() as mp:
        mp.setitem(sys.modules, "yaml", None)
        gate.set_checked_claims(claims_hint)
        try:
            # Pre-deploy no-hint with mixed claims-stale + legacy fails closed to len(files) == 2 (R2-F4)
            gate.set_checked_reviews("")
            assert gate._fresh_review_count(folder) == 2

            # Matching hint gives 0
            gate.set_checked_reviews(freed_hint)
            assert gate._fresh_review_count(folder) == 0

            # Foreign hint from another state is ignored -> fails closed to 2 (kills gv_hint_any_state)
            gate.set_checked_reviews(("0" * 64) + ":0")
            assert gate._fresh_review_count(folder) == 2

            # Drift in experiments.yaml invalidates hint -> fails closed to 2 (kills gv_state_sha_omits_experiments)
            gate.set_checked_reviews(freed_hint)
            (folder / "experiments.yaml").write_bytes(orig_exp)
            assert gate._fresh_review_count(folder) == 2
            (folder / "experiments.yaml").write_bytes(edited_exp)

            # Drift in review bytes invalidates hint -> fails closed to 2 (kills gv_state_sha_omits_review_bytes)
            bob_orig = bob_path.read_bytes()
            bob_path.write_bytes(bob_orig + b"# drift\n")
            assert gate._fresh_review_count(folder) == 2
            bob_path.write_bytes(bob_orig)
        finally:
            gate.set_checked_reviews("")
            gate.set_checked_claims("")

    # End-to-end merge_worker without reviews_hash on mixed claims-stale + legacy fails closed cleanly (R2-F4)
    seed, origin, checkout = _setup_real_git_pr_repo(tmp_path / "mw_r2f4")
    mw_folder = seed / FOLDER
    mw_folder.mkdir(parents=True)
    (mw_folder / "paper.yaml").write_bytes((folder / "paper.yaml").read_bytes())
    (mw_folder / "claims.yaml").write_bytes(claims_raw)
    (mw_folder / "experiments.yaml").write_bytes(edited_exp)
    (mw_folder / "reviews").mkdir()
    (mw_folder / "reviews" / "bob-reviewer.yaml").write_bytes(bob_path.read_bytes())
    (mw_folder / "reviews" / "carol-reviewer.yaml").write_bytes(carol_path.read_bytes())
    _gate_git(seed, "add", "-A")
    _gate_git(seed, "commit", "-qm", "Seed mixed claims-stale + legacy on edited experiments")
    _gate_git(seed, "push", "-q", str(origin), "HEAD:refs/heads/main")
    base_sha = _gate_git(seed, "rev-parse", "HEAD")

    work = tmp_path / "mw_r2f4_work"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    _gate_git(work, "config", "user.name", "Dave")
    _gate_git(work, "config", "user.email", "fake")
    _gate_git(work, "checkout", "-qb", "pr-dave")
    (work / FOLDER / "reviews" / "dave-reviewer.yaml").write_bytes(_passing_review_bytes(work / FOLDER, DAVE))
    _gate_git(work, "add", "-A")
    _gate_git(work, "commit", "-qm", "Add Dave review")
    head_sha = _gate_git(work, "rev-parse", "HEAD")
    _gate_git(work, "push", "-q", str(origin), "HEAD:refs/pull/402/head")
    pr_files = [{"filename": f"{FOLDER}/reviews/dave-reviewer.yaml", "status": "added", "sha": _gate_git(work, "rev-parse", f"HEAD:{FOLDER}/reviews/dave-reviewer.yaml")}]
    pr = {
        "number": 402, "state": "open", "draft": False, "merged": False,
        "base": {"ref": "main", "sha": base_sha}, "head": {"sha": head_sha},
        "user": DAVE, "commits": 1, "changed_files": 1,
        "body": f"Paper: {PMCID}\nBlocked: none\n",
        "mergeable": True, "mergeable_state": "clean", "labels": [{"name": "checked"}],
    }

    class _MixedAPI(_StatefulMockGitHubAPI):
        def list_pr_files(self, pr_number: int, max_files: int = 3000) -> list[dict[str, Any]]:
            return pr_files

        def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
            return [{"state": "closed", "merged_at": "2026-12-11T00:00:00Z", "merge_commit_sha": commit_sha, "base": {"ref": "main"}, "user": ALICE}]

        def get_commit(self, commit_sha: str) -> dict[str, Any]:
            names = subprocess.run(
                ["git", "-C", str(seed), "diff-tree", "--no-commit-id", "--name-only", "-r", commit_sha],
                check=True, capture_output=True, text=True,
            ).stdout.splitlines()
            return {"sha": commit_sha, "files": [{"filename": n} for n in names if n]}

    api_mixed = _MixedAPI(main_sha=base_sha, prs={402: dict(pr)})
    payload_mixed = _make_gate_artifact_payload(
        402, head_sha, checker_main_sha=base_sha, pmcid=PMCID, mode="review_add",
        body=pr["body"], claims_hash=claims_hint, checked_at="2026-12-11T10:00:00Z",
    )
    api_mixed.add_gate_artifact_run(4020, 402, head_sha, payload_mixed)
    monkeypatch.setitem(sys.modules, "yaml", None)
    summary_mixed = mw.run_merge_worker(
        api_mixed, repo_root=checkout, refresh_main=True, remote_url=str(origin), allow_local_remote=True, owner_login="Harlan144",
    )
    assert summary_mixed["merged"] == [] and any(s["pr_number"] == 402 and "review slots" in s["detail"] for s in summary_mixed["skipped"])


def test_cat_file_batch_fails_closed_before_on_blob_on_timeout_and_cut_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kill cf_timeout_ignored and cf_ended_early_ignored; cut cat-file answers never reach on_blob or caches."""
    repo = tmp_path / "repo"
    papers = repo / "papers"
    pid = "PMC9371110"
    folder = _write_entry_with_experiments(papers, pid, [_claim_with_exp("c01", "exp1")], [_exp("exp1")])
    _init_repo(repo)
    _write_review_with_exp_hash(folder, "rev-a", 9701, {"c01": {"verdict": "agrees"}}, include_exp_hash=False)
    _git_ts(repo, 1_900_000_100, "Add rev-a")
    _write_review_with_exp_hash(folder, "rev-b", 9702, {"c01": {"verdict": "agrees"}}, include_exp_hash=False)
    _git_ts(repo, 1_900_000_200, "Add rev-b")

    edoc = yaml.safe_load((folder / "experiments.yaml").read_text(encoding="utf-8"))
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    (folder / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    _git_ts(repo, 1_900_100_000, "Biological edit frees both legacy reviews")
    assert gate._fresh_review_count(folder) == 0

    # 1. Direct _cat_file_batch cut-output cases: never invoke on_blob on cut/malformed answers
    for payload, expected_seen in (
        (b"deadbeef blob", []),  # cut 2-word header without trailing newline
        (b"deadbeef blob\n", []),  # malformed 2-word header (not "<spec> missing")
        (b"deadbeef blob 10\nabc", []),  # truncated payload
        (b"deadbeef blob 3\nabc", []),  # missing trailing newline after payload
        (b"deadbeef blob 3\nabcX", []),  # wrong trailing byte after payload
        (b"deadbeef blob 3\nabc\n", [(0, b"abc")]),  # 2nd spec missing (early EOF)
        (b"deadbeef blob 3\nabc\ndeadbeef blob 5\nhi", [(0, b"abc")]),  # last spec truncated
    ):
        class _CutProc:
            def __init__(self, data: bytes) -> None:
                self.stdin = io.BytesIO()
                self.stdout = io.BytesIO(data)

            def kill(self) -> None:
                pass

            def wait(self) -> int:
                return 0

        seen: list[tuple[int, bytes | None]] = []
        with monkeypatch.context() as mp:
            mp.setattr(reviews.subprocess, "Popen", lambda *a, **kw: _CutProc(payload))
            with pytest.raises(reviews.HistoryUnavailable):
                reviews._cat_file_batch(
                    folder,
                    ["spec0", "spec1"],
                    lambda idx, raw: seen.append((idx, raw)) and False,
                )
        assert seen == expected_seen

    # Valid "<spec> missing\n" still yields None normally
    seen_missing: list[tuple[int, bytes | None]] = []
    class _MissingProc:
        def __init__(self) -> None:
            self.stdin = io.BytesIO()
            self.stdout = io.BytesIO(b"spec0 missing\n")

        def kill(self) -> None:
            pass

        def wait(self) -> int:
            return 0

    with monkeypatch.context() as mp:
        mp.setattr(reviews.subprocess, "Popen", lambda *a, **kw: _MissingProc())
        reviews._cat_file_batch(folder, ["spec0"], lambda idx, raw: seen_missing.append((idx, raw)) and False)
    assert seen_missing == [(0, None)]

    # 2. Fake git on PATH: stall (timeout), cut header, cut body, and last-spec truncated through real pipe & gate
    real_git = shutil.which("git")
    assert real_git is not None
    fake_script = (
        f"#!{sys.executable}\n"
        "import os, subprocess, sys, time\n"
        f"REAL = {real_git!r}\n"
        "MODE = os.environ['FAKE_CF_MODE']\n"
        "args = sys.argv[1:]\n"
        "if 'cat-file' in args and '--batch' in args:\n"
        "    p = subprocess.Popen([REAL, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE)\n"
        "    out = sys.stdout.buffer\n"
        "    specs = []\n"
        "    while True:\n"
        "        line = sys.stdin.buffer.readline()\n"
        "        if not line:\n"
        "            break\n"
        "        specs.append(line)\n"
        "    for idx, line in enumerate(specs):\n"
        "        p.stdin.write(line); p.stdin.flush()\n"
        "        header = p.stdout.readline()\n"
        "        parts = header.split()\n"
        "        body = p.stdout.read(int(parts[2]) + 1) if len(parts) == 3 else b''\n"
        "        target = (idx == len(specs) - 1) if MODE == 'last_cut' else (idx == 0)\n"
        "        if target:\n"
        "            if MODE == 'cut_header':\n"
        "                out.raw.write(b' '.join(parts[:2])); os._exit(0)\n"
        "            out.write(header); out.write(body[:5]); out.flush()\n"
        "            if MODE == 'stall':\n"
        "                time.sleep(10)\n"
        "            os._exit(0)\n"
        "        out.write(header); out.write(body); out.flush()\n"
        "    sys.exit(0)\n"
        "os.execv(REAL, [REAL, *args])\n"
    )
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    fake_git = fake_bin / "git"
    fake_git.write_text(fake_script, encoding="utf-8")
    fake_git.chmod(fake_git.stat().st_mode | stat.S_IXUSR)

    exp_specs = [
        f"{_gate_git(repo, 'rev-parse', 'HEAD~2')}:papers/{pid[:7]}/{pid}/experiments.yaml",
        f"{_gate_git(repo, 'rev-parse', 'HEAD~1')}:papers/{pid[:7]}/{pid}/experiments.yaml",
    ]
    old_path = os.environ["PATH"]
    for mode in ("stall", "cut_header", "cut_body", "last_cut"):
        with monkeypatch.context() as mp:
            mp.setenv("PATH", f"{fake_bin}{os.pathsep}{old_path}")
            mp.setenv("FAKE_CF_MODE", mode)
            mp.setattr(reviews, "GIT_HISTORY_TIMEOUT_S", 0.2)
            # Direct _cat_file_batch must raise HistoryUnavailable (kills cf_timeout_ignored & cf_ended_early_ignored)
            direct_seen: list[int] = []
            with pytest.raises(reviews.HistoryUnavailable):
                reviews._cat_file_batch(folder, exp_specs, lambda idx, raw: direct_seen.append(idx) and False)
            if mode == "last_cut":
                assert direct_seen == [0]
            else:
                assert direct_seen == []
            # Gate must fail closed to 2 (never 0)
            assert gate._fresh_review_count(folder) == 2, mode
        # Healthy git immediately afterwards must not see a poisoned gate cache
        assert gate._fresh_review_count(folder) == 0, mode


def test_gate_cache_distinguishes_head_and_git_rm_cached(tmp_path: Path) -> None:
    """Kill gc_key_no_head and gc_key_no_tracked."""
    repo = tmp_path / "repo"
    papers = repo / "papers"
    pid = "PMC9371111"
    folder = _write_entry_with_experiments(papers, pid, [_claim_with_exp("c01", "exp1")], [_exp("exp1")])
    _init_repo(repo)
    e1 = (folder / "experiments.yaml").read_bytes()
    _gate_git(repo, "branch", "alt")

    _write_review_with_exp_hash(folder, "rev-a", 9711, {"c01": {"verdict": "agrees"}}, include_exp_hash=False)
    _write_review_with_exp_hash(folder, "rev-b", 9712, {"c01": {"verdict": "agrees"}}, include_exp_hash=False)
    _git_ts(repo, 1_900_000_100, "Add legacy reviews on E1")
    keep_reviews = tmp_path / "keep_reviews"
    shutil.copytree(folder / "reviews", keep_reviews)
    assert gate._fresh_review_count(folder) == 2

    edoc = yaml.safe_load(e1.decode("utf-8"))
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    e2 = yaml.safe_dump(edoc, sort_keys=False).encode("utf-8")
    (folder / "experiments.yaml").write_bytes(e2)
    _git_ts(repo, 1_900_100_200, "Biological edit E1 -> E2")
    assert gate._fresh_review_count(folder) == 0

    # Same working-tree bytes on branch alt where reviews were filed on E2 -> count is 2 (kills gc_key_no_head)
    _gate_git(repo, "checkout", "-q", "alt")
    (folder / "experiments.yaml").write_bytes(e2)
    _git_ts(repo, 1_900_100_300, "E2 before reviews on alt")
    shutil.copytree(keep_reviews, folder / "reviews")
    _git_ts(repo, 1_900_100_400, "Identical review bytes filed on E2")
    assert gate._fresh_review_count(folder) == 2

    _gate_git(repo, "checkout", "-q", "main")
    assert gate._fresh_review_count(folder) == 0

    # git rm --cached changes tracked set with identical HEAD & working-tree bytes -> count 1 (kills gc_key_no_tracked)
    rel_rev_a = (folder / "reviews" / "rev-a.yaml").relative_to(repo)
    _gate_git(repo, "rm", "--cached", "-q", str(rel_rev_a))
    assert gate._fresh_review_count(folder) == 1
    _gate_git(repo, "reset", "-q")
    assert gate._fresh_review_count(folder) == 0


def test_desk_feed_mixed_hashed_legacy_and_prewarm_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kill dfi_finish_skipped and dfi_prewarm_error_raises in desk_feed.review_tasks."""
    repo = tmp_path / "repo"
    papers = repo / "papers"
    p_mix = "PMC9371112"
    p_bio = "PMC9371113"
    f_mix = _write_entry_with_experiments(papers, p_mix, [_claim_with_exp("c01", "exp1")], [_exp("exp1")])
    f_bio = _write_entry_with_experiments(papers, p_bio, [_claim_with_exp("c01", "exp1")], [_exp("exp1")])
    _init_repo(repo)

    _write_review_with_exp_hash(f_mix, "rev-leg", 9721, {"c01": {"verdict": "agrees"}}, include_exp_hash=False)
    _write_review_with_exp_hash(f_bio, "rev-leg2", 9722, {"c01": {"verdict": "agrees"}}, include_exp_hash=False)
    _git_ts(repo, 1_900_000_100, "Add legacy reviews")

    # Cosmetic edit on p_mix (legacy stays fresh); biological edit on p_bio (legacy becomes stale)
    (f_mix / "experiments.yaml").write_bytes((f_mix / "experiments.yaml").read_bytes() + b"# cosmetic note\n")
    edoc = yaml.safe_load((f_bio / "experiments.yaml").read_text(encoding="utf-8"))
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    (f_bio / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    _git_ts(repo, 1_900_100_200, "Cosmetic edit on p_mix, bio edit on p_bio")

    # Add a current hashed review to each paper so item['fast_fresh'] is non-empty alongside a legacy review
    _write_review_with_exp_hash(f_mix, "rev-curr", 9723, {"c01": {"verdict": "agrees"}}, include_exp_hash=True)
    _write_review_with_exp_hash(f_bio, "rev-curr2", 9724, {"c01": {"verdict": "agrees"}}, include_exp_hash=True)
    _git_ts(repo, 1_900_100_300, "Add current hashed reviews")

    monkeypatch.chdir(repo)
    monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)

    # 1. Paper with 1 current hashed review + 1 legacy review still resolves history for the legacy review (kills dfi_finish_skipped)
    rows, _ = desk_feed.review_tasks(repo / "papers")
    assert rows[(p_mix, "review")]["slots"] == 0
    assert rows[(p_mix, "review")]["filed"] == ["rev-curr", "rev-leg"]
    assert rows[(p_bio, "review")]["slots"] == 1
    assert rows[(p_bio, "review")]["filed"] == ["rev-curr2", "rev-leg2"]

    # 2. Pre-warm hitting HistoryUnavailable does not crash review_tasks and affected papers fail closed (kills dfi_prewarm_error_raises)
    orig_exp = reviews._FirstFilings.experiments_for_reviews
    calls = 0

    def fail_prewarm_once(self: reviews._FirstFilings, items: list[tuple[Path, str | None]]) -> dict[Path, tuple[str, bytes | bool | None]]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise reviews.HistoryUnavailable("transient prewarm error")
        return orig_exp(self, items)

    with monkeypatch.context() as mp:
        mp.setattr(reviews._FirstFilings, "experiments_for_reviews", fail_prewarm_once)
        rows_retry, _ = desk_feed.review_tasks(repo / "papers")
    assert calls >= 2
    assert rows_retry[(p_mix, "review")]["slots"] == 0
    assert rows_retry[(p_bio, "review")]["slots"] == 1

    # Persistent HistoryUnavailable during pre-warm and per-paper pass fails closed (slots == 0 for both)
    with monkeypatch.context() as mp:
        mp.setattr(
            reviews._FirstFilings,
            "experiments_for_reviews",
            lambda self, items: (_ for _ in ()).throw(reviews.HistoryUnavailable("persistent error")),
        )
        rows_closed, _ = desk_feed.review_tasks(repo / "papers")
    assert rows_closed[(p_mix, "review")]["slots"] == 0
    assert rows_closed[(p_bio, "review")]["slots"] == 0
