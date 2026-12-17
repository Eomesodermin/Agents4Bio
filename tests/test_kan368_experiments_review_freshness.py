"""KAN-368: experiments_sha256 in reviews and per-claim freshness on experiments.yaml-only edits."""

from __future__ import annotations

import copy
import hashlib
from pathlib import Path
import shutil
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
from a4b import cli, reviews  # noqa: E402
from a4b.claims_hash import claims_content_sha256  # noqa: E402
from a4b.verification import resolve_papers_verification_statuses  # noqa: E402
from ot_synth_fixture import SYNTH_GENE_B  # noqa: E402
from test_kan199_data_gate import FOLDER, PMCID, FakeGitHubAPI, _git as _gate_git  # noqa: E402
from test_kan216_gate_reviews import (  # noqa: E402,F401
    BOB,
    CAROL,
    _check,
    _main_repo,
    _merge,
    _merge_review_to_main,
    _open_review_pr,
    _refused,
    _review_bytes,
    _summary,
    switches_on_and_no_network,
)
from test_kan246_review_amend import _amend_pr, _flip, _review_path  # noqa: E402
from test_kan359_per_claim_review_freshness import (  # noqa: E402
    HUMAN,
    _claim_with_exp,
    _exp,
    _git,
    _init_repo,
    _write_entry_with_experiments,
)

pytestmark = pytest.mark.usefixtures("no_network")


def _write_review_with_exp_hash(
    folder: Path,
    reviewer: str,
    reviewer_id: int,
    verdict_specs: dict[str, dict[str, Any]],
    *,
    include_exp_hash: bool = True,
) -> Path:
    raw_claims = (folder / "claims.yaml").read_bytes()
    claims = yaml.safe_load(raw_claims)["claims"]
    sample = reviews.review_task(folder.name, reviewer_id, claims)
    verdicts = []
    for cl in sample:
        cid = cl["claim_id"]
        short_cid = cid.split(".", 1)[-1]
        spec = verdict_specs.get(cid) or verdict_specs.get(short_cid)
        if spec is None:
            verdicts.append({"claim_id": cid, "verdict": "conflicts", "quote": "Flipped claim.", "where": "Results", "note": "Planted."})
            continue
        verdict = spec["verdict"]
        item: dict[str, Any] = {"claim_id": cid, "verdict": verdict}
        if verdict == "cannot_check":
            item["note"] = spec.get("note", "Cannot verify.")
        else:
            item["quote"] = spec.get("quote", "A sentence from the paper.")
            item["where"] = spec.get("where", "Results")
            if verdict == "conflicts" or spec.get("overclaim") is True or spec.get("data_supports") in ("no", "unclear"):
                item["note"] = spec.get("note", "Reviewer note.")
            if spec.get("overclaim") is not None:
                item["overclaim"] = spec["overclaim"]
        verdicts.append(item)
    doc: dict[str, Any] = {
        "schema_version": "review-0.1",
        "paper_id": folder.name,
        "claims_sha256": hashlib.sha256(raw_claims).hexdigest(),
        "claims_content_sha256": claims_content_sha256(raw_claims),
    }
    if include_exp_hash and (folder / "experiments.yaml").exists():
        doc["experiments_sha256"] = hashlib.sha256((folder / "experiments.yaml").read_bytes()).hexdigest()
    doc["provenance"] = {
        "reviewer": reviewer,
        "reviewer_id": reviewer_id,
        "model": "fake-model",
        "reviewed_at": "2026-12-16",
    }
    doc["verdicts"] = verdicts
    rpath = folder / "reviews" / f"{reviewer.lower()}.yaml"
    rpath.parent.mkdir(exist_ok=True)
    rpath.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return rpath


def test_review_template_records_experiments_sha256_and_check_review_validates_when_present(tmp_path: Path) -> None:
    papers = tmp_path / "papers"
    pmcid = "PMC9368001"
    claims = [_claim_with_exp("c01", "exp1")]
    folder = _write_entry_with_experiments(papers, pmcid, claims, [_exp("exp1")])

    assert cli.main(["review-template", str(folder), "--reviewer", "synth-rev-1", "--reviewer-id", "9201", "--model", "m"]) == 0
    rev_path = folder / "reviews" / "synth-rev-1.yaml"
    tmpl = yaml.safe_load(rev_path.read_text(encoding="utf-8"))
    expected_exp_sha = hashlib.sha256((folder / "experiments.yaml").read_bytes()).hexdigest()
    assert tmpl["experiments_sha256"] == expected_exp_sha

    for v in tmpl["verdicts"]:
        v["verdict"] = "agrees"
        v["quote"] = "A sentence from the paper."
        v["where"] = "Results"
    rev_path.write_text(yaml.safe_dump(tmpl, sort_keys=False), encoding="utf-8")
    assert reviews.check_review(folder, rev_path) == []

    # Legacy review without experiments_sha256 remains valid
    legacy_path = _write_review_with_exp_hash(folder, "synth-rev-legacy", 9202, {"c01": {"verdict": "agrees"}}, include_exp_hash=False)
    assert reviews.check_review(folder, legacy_path) == []

    # Editing experiments.yaml fails check_review when experiments_sha256 is present, while legacy still passes check_review
    edoc = yaml.safe_load((folder / "experiments.yaml").read_text(encoding="utf-8"))
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    (folder / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    probs = reviews.check_review(folder, rev_path)
    assert any("experiments_sha256 does not match" in p for p in probs), probs
    assert reviews.check_review(folder, legacy_path) == []

    # Missing experiments.yaml when experiments_sha256 is set fails check_review
    (folder / "experiments.yaml").unlink()
    probs_missing = reviews.check_review(folder, rev_path)
    assert any("experiments.yaml is missing" in p for p in probs_missing), probs_missing


def test_gate_verifies_experiments_sha256_on_add_and_amend_while_keeping_legacy_valid(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    exp_sha = hashlib.sha256((repo / FOLDER / "experiments.yaml").read_bytes()).hexdigest()

    # 1. review_add with matching experiments_sha256 merges cleanly
    raw_ok = _review_bytes(repo / FOLDER, BOB, experiments_sha256=exp_sha)
    api, remote, head = _open_review_pr(tmp_path / "ok", repo, pulls, BOB, raw=raw_ok)
    out = _check(api, repo, remote, head)
    assert out is not None and out["verdict"] == "merge", _summary(out)
    assert _merge(api, repo, remote, head)["merged"] == "true"

    # 2. review_add with mismatched experiments_sha256 fails check & merge
    raw_bad = _review_bytes(repo / FOLDER, CAROL, experiments_sha256="0" * 64)
    api_bad, remote_bad, head_bad = _open_review_pr(tmp_path / "bad", repo, pulls, CAROL, number=41, raw=raw_bad)
    _refused(_check(api_bad, repo, remote_bad, head_bad, number=41), "fail", "experiments_sha256 does not match")
    with pytest.raises(gate.GateError, match="experiments_sha256 does not match"):
        _merge(api_bad, repo, remote_bad, head_bad, number=41)

    # 3. review_add omitting experiments_sha256 or passing non-string fails closed when experiments.yaml exists
    raw_omit_doc = yaml.safe_load(raw_ok.decode("utf-8"))
    raw_omit_doc.pop("experiments_sha256")
    raw_omit = yaml.safe_dump(raw_omit_doc, sort_keys=False).encode("utf-8")
    api_omit, remote_omit, head_omit = _open_review_pr(tmp_path / "omit", repo, pulls, CAROL, number=47, raw=raw_omit)
    _refused(_check(api_omit, repo, remote_omit, head_omit, number=47), "fail", "experiments_sha256 must be 64 lowercase hex")
    with pytest.raises(gate.GateError, match="experiments_sha256"):
        _merge(api_omit, repo, remote_omit, head_omit, number=47)

    raw_null = _review_bytes(repo / FOLDER, CAROL, experiments_sha256=None)
    api_null, remote_null, head_null = _open_review_pr(tmp_path / "null", repo, pulls, CAROL, number=42, raw=raw_null)
    _refused(_check(api_null, repo, remote_null, head_null, number=42), "fail", "experiments_sha256")

    # 3b. Direct gate unit checks (missing on main, cross-check mismatch/duplicate, amendment content check)
    id_missing = gate._review_identity_problems(
        raw_ok.decode("utf-8"),
        label="reviews/bob-reviewer.yaml",
        pmcid=PMCID,
        author_login=BOB["login"],
        author_id=BOB["id"],
        claims_raw=(repo / FOLDER / "claims.yaml").read_bytes(),
        experiments_raw=None,
    )
    assert any("experiments.yaml is missing on main" in p for p in id_missing), id_missing

    folded_bytes = raw_ok.decode("utf-8").replace(
        f"experiments_sha256: {exp_sha}",
        f"experiments_sha256: >-\n  {exp_sha}",
    ).encode("utf-8")
    xcheck_mismatch = gate._cross_check_review_identity(folded_bytes, yaml.safe_load(folded_bytes), label="reviews/bob.yaml")
    assert any("experiments_sha256 mismatch" in p for p in xcheck_mismatch), xcheck_mismatch

    dup_bytes = raw_ok.decode("utf-8").replace(
        f"experiments_sha256: {exp_sha}",
        f"experiments_sha256: {exp_sha}\nexperiments_sha256: {exp_sha}",
    ).encode("utf-8")
    xcheck_dup = gate._cross_check_review_identity(dup_bytes, yaml.safe_load(dup_bytes), label="reviews/bob.yaml")
    assert any("duplicate experiments_sha256" in p for p in xcheck_dup), xcheck_dup

    # 4. review_amend on landed review with experiments_sha256:
    #    - amending verdicts while preserving experiments_sha256 merges
    rev_path = repo / FOLDER / "reviews" / f"{BOB['login'].lower()}.yaml"
    rev_path.parent.mkdir(exist_ok=True)
    rev_path.write_bytes(raw_ok)
    _gate_git(repo, "add", "-A")
    _gate_git(repo, "commit", "-qm", "Land review with experiments_sha256")
    sha_landed = _gate_git(repo, "rev-parse", "HEAD")
    pulls[sha_landed] = [{"number": 9, "merged_at": "2026-12-16T00:00:00Z", "merge_commit_sha": sha_landed, "user": BOB}]

    api_am_ok, rem_am_ok, head_am_ok = _amend_pr(tmp_path / "am_ok", repo, pulls, _flip, number=43)
    out_am = _check(api_am_ok, repo, rem_am_ok, head_am_ok, number=43)
    assert out_am is not None and out_am["verdict"] == "merge", _summary(out_am)

    #    - changing or removing experiments_sha256 in an amendment fails
    api_am_chg, rem_am_chg, head_am_chg = _amend_pr(
        tmp_path / "am_chg", repo, pulls, lambda d: d.__setitem__("experiments_sha256", "f" * 64), number=44
    )
    _refused(_check(api_am_chg, repo, rem_am_chg, head_am_chg, number=44), "fail", "an amendment cannot change experiments_sha256")
    api_am_del, rem_am_del, head_am_del = _amend_pr(
        tmp_path / "am_del", repo, pulls, lambda d: d.pop("experiments_sha256"), number=45
    )
    _refused(_check(api_am_del, repo, rem_am_del, head_am_del, number=45), "fail", "an amendment cannot change experiments_sha256")

    #    - editing experiments.yaml on main blocks amending that review
    (repo / FOLDER / "experiments.yaml").write_text('schema_version: "0.4"\nmodels: []\n# edited\n', encoding="utf-8")
    _gate_git(repo, "add", "-A")
    _gate_git(repo, "commit", "-qm", "Edit experiments on main")
    api_am_stale, rem_am_stale, head_am_stale = _amend_pr(tmp_path / "am_stale", repo, pulls, _flip, number=46)
    _refused(_check(api_am_stale, repo, rem_am_stale, head_am_stale, number=46), "fail", "experiments hash no longer matches")
    with pytest.raises(gate.GateError, match="experiments hash no longer matches"):
        _merge(api_am_stale, repo, rem_am_stale, head_am_stale, number=46)

    #    - direct _amendment_content_problems check when raw_blobs['experiments.yaml'] differs from landed hash
    amend_doc = yaml.safe_load(raw_ok.decode("utf-8"))
    _flip(amend_doc)
    amend_cls = gate.FileClassification(
        "review_amend", PMCID, PMCID[:7], FOLDER, {f"reviews/{BOB['login'].lower()}.yaml": {}},
    )
    am_probs, _ = gate._amendment_content_problems(
        amend_cls,
        {
            "claims.yaml": (repo / FOLDER / "claims.yaml").read_bytes(),
            "experiments.yaml": b'schema_version: "0.4"\nmodels: []\n# altered blob\n',
            f"reviews/{BOB['login'].lower()}.yaml": yaml.safe_dump(amend_doc, sort_keys=False).encode("utf-8"),
        },
        repo,
        BOB["id"],
        None,
    )
    assert any("the entry changed after the review: the experiments hash no longer matches" in p for p in am_probs), am_probs


@pytest.mark.parametrize("include_exp_hash", [True, False], ids=["with_experiments_sha256", "legacy_without_experiments_sha256"])
def test_experiments_only_edit_stales_only_affected_claims(tmp_path: Path, include_exp_hash: bool) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    pmcid = "PMC9368002" if include_exp_hash else "PMC9368003"
    c01 = _claim_with_exp("c01", "exp1", direction="increase")
    c02 = _claim_with_exp("c02", "exp2", direction="decrease", label="SYNTH_GENE_B")
    c02["context_id"] = "ctx2"
    c03 = _claim_with_exp("c03", "exp3", direction="decrease")
    c03.pop("backed_by")
    c03["context_id"] = "ctx3"
    c04 = _claim_with_exp("c04", "exp4", direction="increase", label="SYNTH_GENE_B")
    c04["context_id"] = "ctx4"

    e1 = _exp("exp1")
    e2 = _exp("exp2")
    e2["context_id"] = "ctx2"
    e4 = _exp("exp4")
    e4["context_id"] = "ctx4"

    folder = _write_entry_with_experiments(papers, pmcid, [c01, c02, c03, c04], [e1, e2, e4])
    edoc = yaml.safe_load((folder / "experiments.yaml").read_text(encoding="utf-8"))
    base_ctx = edoc["contexts"][0]
    edoc["contexts"] = [
        {**copy.deepcopy(base_ctx), "context_id": "ctx1"},
        {**copy.deepcopy(base_ctx), "context_id": "ctx2", "model_id": "m2"},
        {**copy.deepcopy(base_ctx), "context_id": "ctx3"},
        {**copy.deepcopy(base_ctx), "context_id": "ctx4", "model_id": "m4"},
    ]
    edoc["models"] = [
        {"model_id": "m2", "taxon": HUMAN, "perturbations": []},
        {"model_id": "m4", "taxon": HUMAN, "perturbations": []},
    ]
    (folder / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    _init_repo(repo)

    _write_review_with_exp_hash(
        folder,
        "synth-rev-1",
        9203,
        {c: {"verdict": "agrees"} for c in ("c01", "c02", "c03", "c04")},
        include_exp_hash=include_exp_hash,
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add review")

    # Whitespace/comment-only edit to experiments.yaml keeps ALL claims reader_verified
    (folder / "experiments.yaml").write_text(
        (folder / "experiments.yaml").read_text(encoding="utf-8") + "# formatting note\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "comment edit on experiments.yaml")
    assert resolve_papers_verification_statuses(papers) == {
        f"{pmcid}.c01": "reader_verified",
        f"{pmcid}.c02": "reader_verified",
        f"{pmcid}.c03": "reader_verified",
        f"{pmcid}.c04": "reader_verified",
    }

    # Edit exp1 assay, ctx3 taxon, and m4 perturbation ONLY (claims.yaml untouched!)
    edoc = yaml.safe_load((folder / "experiments.yaml").read_text(encoding="utf-8"))
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    edoc["contexts"][2]["taxon"] = "NCBITaxon:10090"
    edoc["contexts"][2]["model_system"] = "animal_in_vivo"
    edoc["models"][1]["perturbations"] = [
        {"action": "knockout", "entity": {"kind": "gene", "label": "SYNTH_GENE_B", "id": SYNTH_GENE_B}}
    ]
    (folder / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "experiments.yaml-only edit")

    assert resolve_papers_verification_statuses(papers) == {
        f"{pmcid}.c01": "unverified",
        f"{pmcid}.c02": "reader_verified",
        f"{pmcid}.c03": "unverified",
        f"{pmcid}.c04": "unverified",
    }
    # claims.yaml did not change, so review_disagreement still marks claims as current and review_tally still scores it
    dis = reviews.review_disagreement(papers)
    assert all(c["current"] is True for c in dis["papers"][folder]["claims"])
    tally = reviews.review_tally(papers)
    assert tally["synth-rev-1"]["reviews"] == 1


def test_folder_move_and_two_reviews_on_experiments_only_edit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    pmcid = "PMC9368004"
    claims = [
        _claim_with_exp("c01", "exp1", direction="increase"),
        _claim_with_exp("c02", "exp2", direction="decrease", label="SYNTH_GENE_B"),
    ]
    old_folder = papers / "old_topic" / pmcid
    old_folder.parent.mkdir(parents=True, exist_ok=True)
    # Build inside old_topic then git mv to PMC9368/PMC9368004 after reviews land
    built = _write_entry_with_experiments(papers, pmcid, claims, [_exp("exp1"), _exp("exp2")])
    shutil.move(str(built), str(old_folder))
    shutil.rmtree(built.parent)
    _init_repo(repo)

    # Review A before exp1 edit (legacy without experiments_sha256)
    _write_review_with_exp_hash(old_folder, "synth-rev-a", 9204, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "cannot_check"}}, include_exp_hash=False)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "review A before exp1 edit")

    # Edit exp1 only
    edoc = yaml.safe_load((old_folder / "experiments.yaml").read_text(encoding="utf-8"))
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    (old_folder / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit exp1 only")

    # Review B after exp1 edit (with experiments_sha256)
    _write_review_with_exp_hash(old_folder, "synth-rev-b", 9205, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}}, include_exp_hash=True)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "review B after exp1 edit")

    # Move paper folder via git mv
    new_folder = papers / pmcid[:7] / pmcid
    new_folder.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "mv", str(old_folder), str(new_folder))
    _git(repo, "commit", "-q", "-m", "move folder")

    # c01 is reader_verified via review B, c02 is reader_verified via review B
    assert resolve_papers_verification_statuses(papers) == {
        f"{pmcid}.c01": "reader_verified",
        f"{pmcid}.c02": "reader_verified",
    }

    # Removing review B leaves only review A (whose exp1 changed prior to folder move): c01 drops to unverified
    (new_folder / "reviews" / "synth-rev-b.yaml").unlink()
    assert resolve_papers_verification_statuses(papers) == {
        f"{pmcid}.c01": "unverified",
        f"{pmcid}.c02": "unverified",
    }


def test_dispute_order_and_kan348_conflict_hold_on_experiments_only_edits(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    pid = "PMC9368005"
    c01 = _claim_with_exp("c01", "exp1", direction="increase")
    c02 = _claim_with_exp("c02", "exp2", direction="decrease", label="SYNTH_GENE_B")
    folder = _write_entry_with_experiments(papers, pid, [c01, c02], [_exp("exp1"), _exp("exp2")])
    _init_repo(repo)
    orig_exp = (folder / "experiments.yaml").read_text(encoding="utf-8")

    # 1. Two older reviews (B and C) agree on c01 at E1
    _write_review_with_exp_hash(folder, "synth-rev-b", 9206, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}})
    _write_review_with_exp_hash(folder, "synth-rev-c", 9208, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "reviews B and C agree at E1")

    # 2. Edit exp1 to E2, then newer review A disputes c01 at E2
    edoc = yaml.safe_load(orig_exp)
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    (folder / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit exp1 to E2")

    _write_review_with_exp_hash(folder, "synth-rev-a", 9207, {"c01": {"verdict": "conflicts"}, "c02": {"verdict": "agrees"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "review A disputes c01 at E2")

    # KAN-348 O6: revert exp1 to E1 -> A becomes experiments-stale on c01, yet A's unchanged_ids still holds c01
    # and two older supporters (B and C) must NOT clear A's newer dispute!
    (folder / "experiments.yaml").write_text(orig_exp, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "revert exp1 to E1")

    accepted = reviews._accepted_reviews(
        papers, stale_reviews=None, only_dirs={folder.resolve()}, data_changed_reviews=None,
        invalid_reviews=None, history_cache=None, check_plant=True,
    )
    by_name = {a.path.name: a for a in accepted}
    assert by_name["synth-rev-a.yaml"].unchanged_ids == frozenset({"c01", "c02"})
    assert by_name["synth-rev-a.yaml"].unchanged_with_deps_ids == frozenset({"c02"})
    stats_two_supporters = next(iter(reviews.contributor_conflict_stats(papers, only_dirs={folder.resolve()}).values()))
    assert stats_two_supporters["conflicts_reviews_differ"] == 1
    assert stats_two_supporters["conflicts"] == 0
    assert stats_two_supporters["resolved_conflicts"] == 0
    assert resolve_papers_verification_statuses(papers) == {
        f"{pid}.c01": "disputed",
        f"{pid}.c02": "reader_verified",
    }

    # With only 1 older supporter (B), KAN-362 97-O2 keeps c01 in conflicts rather than conflicts_reviews_differ
    (folder / "reviews" / "synth-rev-c.yaml").unlink()
    stats_one_supporter = next(iter(reviews.contributor_conflict_stats(papers, only_dirs={folder.resolve()}).values()))
    assert stats_one_supporter["conflicts"] == 1
    assert stats_one_supporter["conflicts_reviews_differ"] == 0
    assert stats_one_supporter["resolved_conflicts"] == 0
    assert resolve_papers_verification_statuses(papers) == {
        f"{pid}.c01": "disputed",
        f"{pid}.c02": "reader_verified",
    }

    # With only A present, c01 counts as 1 unresolved conflict (KAN-348 O6: unchanged_ids ignores experiment edits)
    (folder / "reviews" / "synth-rev-b.yaml").unlink()
    stats_row = next(iter(reviews.contributor_conflict_stats(papers, only_dirs={folder.resolve()}).values()))
    assert stats_row["conflicts"] == 1
    assert stats_row["conflicts_reviews_differ"] == 0
    assert stats_row["resolved_conflicts"] == 0
    assert resolve_papers_verification_statuses(papers) == {
        f"{pid}.c01": "disputed",
        f"{pid}.c02": "reader_verified",
    }


def test_shallow_clone_and_plain_dir_fail_closed_on_experiments_sha256_mismatch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    pid = "PMC9368006"
    folder = _write_entry_with_experiments(
        papers,
        pid,
        [_claim_with_exp("c01", "exp1"), _claim_with_exp("c02", "exp1", direction="decrease")],
        [_exp("exp1")],
    )
    _init_repo(repo)
    _write_review_with_exp_hash(folder, "synth-rev-sh", 9208, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add review")

    edoc = yaml.safe_load((folder / "experiments.yaml").read_text(encoding="utf-8"))
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    (folder / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit exp1")

    shallow = tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{repo}", str(shallow)], check=True, capture_output=True)
    with pytest.raises(reviews.HistoryUnavailable, match="shallow"):
        resolve_papers_verification_statuses(shallow / "papers")

    plain = tmp_path / "plain"
    shutil.copytree(repo / "papers", plain / "papers")
    assert resolve_papers_verification_statuses(plain / "papers") == {
        f"{pid}.c01": "unverified",
        f"{pid}.c02": "unverified",
    }


def test_docs_document_experiments_sha256_within_budgets() -> None:
    quickref = REPO_ROOT / "docs" / "FORMAT_0_4_QUICKREF.md"
    schema_doc = REPO_ROOT / "docs" / "SCHEMA_V0_4.md"
    join_doc = REPO_ROOT / "docs" / "JOIN.md"
    review_pb = REPO_ROOT / "docs" / "playbooks" / "review.md"
    for path in (quickref, schema_doc, join_doc, review_pb):
        assert "experiments_sha256" in path.read_text(encoding="utf-8"), path
    assert quickref.stat().st_size <= 16384
    assert join_doc.stat().st_size < 25000


def test_legacy_amend_does_not_rebaseline_experiments(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    pid = "PMC9368007"
    c01 = _claim_with_exp("c01", "exp1", direction="increase")
    c02 = _claim_with_exp("c02", "exp2", direction="decrease", label="SYNTH_GENE_B")
    folder = _write_entry_with_experiments(papers, pid, [c01, c02], [_exp("exp1"), _exp("exp2")])
    _init_repo(repo)

    rpath = _write_review_with_exp_hash(
        folder, "synth-rev-leg", 9209, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}}, include_exp_hash=False
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add legacy review at E1")
    assert resolve_papers_verification_statuses(papers) == {
        f"{pid}.c01": "reader_verified",
        f"{pid}.c02": "reader_verified",
    }

    edoc = yaml.safe_load((folder / "experiments.yaml").read_text(encoding="utf-8"))
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    (folder / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit exp1 only")
    assert resolve_papers_verification_statuses(papers) == {
        f"{pid}.c01": "unverified",
        f"{pid}.c02": "reader_verified",
    }

    # Amending a note on c02 after exp1 changed must NOT re-baseline c01 to E2
    doc = yaml.safe_load(rpath.read_text(encoding="utf-8"))
    for v in doc["verdicts"]:
        if v["claim_id"] == "c02":
            v["where"] = "Results, paragraph 2"
    rpath.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "amend note on c02")

    assert resolve_papers_verification_statuses(papers) == {
        f"{pid}.c01": "unverified",
        f"{pid}.c02": "reader_verified",
    }


def test_hashed_restore_amend_missing_exp_and_schema_pattern(tmp_path: Path) -> None:
    from a4b.data_tables import _validate_json_schema

    # 1. Schema pattern rejects non-64-hex experiments_sha256
    bad_schema_doc = {
        "schema_version": "review-0.1",
        "paper_id": "PMC9368008",
        "claims_sha256": "a" * 64,
        "experiments_sha256": "not-a-hex-hash",
        "provenance": {"reviewer": "synth-rev-s", "reviewer_id": 9210, "model": "m", "reviewed_at": "2026-12-16"},
        "verdicts": [{"claim_id": "PMC9368008.c01", "verdict": "agrees", "quote": "q", "where": "Results"}],
    }
    assert _validate_json_schema(bad_schema_doc, reviews._schema()), "schema must enforce 64-hex pattern on experiments_sha256"

    # 2. Deleted + restored hashed review searches earlier add commits for matching experiments_sha256
    #    (kills r_hash_match_off & r_adds_not_candidates)
    repo = tmp_path / "repo"
    papers = repo / "papers"
    pid1 = "PMC9368009"
    f1 = _write_entry_with_experiments(
        papers,
        pid1,
        [_claim_with_exp("c01", "exp1"), _claim_with_exp("c02", "exp2", direction="decrease", label="SYNTH_GENE_B")],
        [_exp("exp1"), _exp("exp2")],
    )
    _init_repo(repo)
    rpath1 = _write_review_with_exp_hash(f1, "synth-rev-rest", 9211, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add hashed review at E1")
    saved_rev1 = rpath1.read_bytes()

    _git(repo, "rm", "-q", str(rpath1))
    _git(repo, "commit", "-q", "-m", "remove review")

    edoc1 = yaml.safe_load((f1 / "experiments.yaml").read_text(encoding="utf-8"))
    edoc1["experiments"][1]["assay"] = "OBI:0000854"
    (f1 / "experiments.yaml").write_text(yaml.safe_dump(edoc1, sort_keys=False), encoding="utf-8")
    rpath1.parent.mkdir(parents=True, exist_ok=True)
    rpath1.write_bytes(saved_rev1)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit exp2 and restore review carrying E1 hash")

    assert resolve_papers_verification_statuses(papers, only_dirs={f1.resolve()}) == {
        f"{pid1}.c01": "reader_verified",
        f"{pid1}.c02": "unverified",
    }

    # 3. Amended hashed review before exp1 edit still tracks exp1 change accurately
    pid2 = "PMC9368010"
    f2 = _write_entry_with_experiments(
        papers,
        pid2,
        [_claim_with_exp("c01", "exp1"), _claim_with_exp("c02", "exp2", direction="decrease", label="SYNTH_GENE_B")],
        [_exp("exp1"), _exp("exp2")],
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add pid2")
    rpath2 = _write_review_with_exp_hash(f2, "synth-rev-am", 9212, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add hashed review on pid2")
    doc2 = yaml.safe_load(rpath2.read_text(encoding="utf-8"))
    doc2["verdicts"][0]["where"] = "Results, figure 1"
    rpath2.write_text(yaml.safe_dump(doc2, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "amend hashed review on pid2")
    edoc2 = yaml.safe_load((f2 / "experiments.yaml").read_text(encoding="utf-8"))
    edoc2["experiments"][0]["assay"] = "OBI:0000854"
    (f2 / "experiments.yaml").write_text(yaml.safe_dump(edoc2, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit exp1 on pid2")
    assert resolve_papers_verification_statuses(papers, only_dirs={f2.resolve()}) == {
        f"{pid2}.c01": "unverified",
        f"{pid2}.c02": "reader_verified",
    }

    # 4. Legacy review filed when experiments.yaml was absent, and experiments.yaml added later -> drops
    #    (kills r_missing_then_added_is_current)
    pid3 = "PMC9368011"
    f3 = _write_entry_with_experiments(papers, pid3, [_claim_with_exp("c01", "exp1")], [_exp("exp1")])
    saved_exp3 = (f3 / "experiments.yaml").read_bytes()
    (f3 / "experiments.yaml").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "pid3 without experiments.yaml")
    _write_review_with_exp_hash(f3, "synth-rev-miss", 9213, {"c01": {"verdict": "agrees"}}, include_exp_hash=False)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "legacy review without experiments.yaml")
    (f3 / "experiments.yaml").write_bytes(saved_exp3)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add experiments.yaml later")
    assert resolve_papers_verification_statuses(papers, only_dirs={f3.resolve()}) == {
        f"{pid3}.c01": "unverified",
    }

    # 5. Claims-stale hashed review whose add commit lacked experiments.yaml while current also lacks it -> drops
    #    (kills r_claims_stale_hash_ignored)
    pid4 = "PMC9368012"
    f4 = _write_entry_with_experiments(
        papers,
        pid4,
        [_claim_with_exp("c01", "exp1"), _claim_with_exp("c02", "exp1", direction="decrease")],
        [_exp("exp1")],
    )
    rpath4 = _write_review_with_exp_hash(f4, "synth-rev-csh", 9214, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}})
    saved_rev4 = rpath4.read_bytes()
    rpath4.unlink()
    (f4 / "experiments.yaml").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "pid4 without experiments.yaml")
    rpath4.parent.mkdir(parents=True, exist_ok=True)
    rpath4.write_bytes(saved_rev4)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "commit hashed review without experiments.yaml in commit")
    cdoc4 = yaml.safe_load((f4 / "claims.yaml").read_text(encoding="utf-8"))
    cdoc4["claims"][1]["notes"] = "edit c02 to make claims stale"
    (f4 / "claims.yaml").write_text(yaml.safe_dump(cdoc4, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit c02")
    assert resolve_papers_verification_statuses(papers, only_dirs={f4.resolve()}) == {
        f"{pid4}.c01": "unverified",
        f"{pid4}.c02": "unverified",
    }

    # 6. Legacy (no-hash) review deleted and re-added at the same path after an experiments.yaml edit
    #    must still use the first-filing add commit (adds[-1]), not adds[0] (kills r2_nohash_uses_latest)
    pid5 = "PMC9368013"
    f5 = _write_entry_with_experiments(
        papers,
        pid5,
        [_claim_with_exp("c01", "exp1"), _claim_with_exp("c02", "exp2", direction="decrease", label="SYNTH_GENE_B")],
        [_exp("exp1"), _exp("exp2")],
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add pid5 at E1")
    rpath5 = _write_review_with_exp_hash(
        f5,
        "synth-rev-readd",
        9215,
        {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}},
        include_exp_hash=False,
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "first-file legacy review on pid5 at E1")
    saved_rev5 = rpath5.read_bytes()

    _git(repo, "rm", "-q", str(rpath5))
    _git(repo, "commit", "-q", "-m", "remove legacy review on pid5")

    edoc5 = yaml.safe_load((f5 / "experiments.yaml").read_text(encoding="utf-8"))
    edoc5["experiments"][1]["assay"] = "OBI:0000854"
    (f5 / "experiments.yaml").write_text(yaml.safe_dump(edoc5, sort_keys=False), encoding="utf-8")
    rpath5.parent.mkdir(parents=True, exist_ok=True)
    rpath5.write_bytes(saved_rev5)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit exp2 and re-add legacy review on pid5")

    assert resolve_papers_verification_statuses(papers, only_dirs={f5.resolve()}) == {
        f"{pid5}.c01": "reader_verified",
        f"{pid5}.c02": "unverified",
    }
