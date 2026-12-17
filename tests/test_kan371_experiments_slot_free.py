"""KAN-371: free a review slot when an experiments.yaml edit stales an existing review."""

from __future__ import annotations

import hashlib
import os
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
    assert desk_feed._review_doc_is_fresh(yaml.safe_load(base_text.replace(real_exp_sha, other_exp_sha)), raw_sha, content_sha) is True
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
