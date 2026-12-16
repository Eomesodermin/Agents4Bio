"""KAN-359: per-claim review freshness (item 92c) and joint-perturbation schema doc check (item 93a)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from a4b.registry import Registry  # noqa: E402
from a4b.reviews import (  # noqa: E402
    HistoryUnavailable,
    _accepted_reviews,
    _claim_dependencies_unchanged,
    _exp_snapshot,
    check_review,
    contributor_conflict_stats,
)
from a4b.site import export_site_data  # noqa: E402
from a4b.verification import resolve_papers_verification_statuses  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, SYNTH_GENE_A, SYNTH_GENE_B, with_synth_ot_registry  # noqa: E402
from test_kan103_verification_status import _bio_claim, _write_review, views  # noqa: E402,F401

pytestmark = pytest.mark.usefixtures("no_network")

HUMAN = "NCBITaxon:9606"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=fake", "-c", "user.email=fake", "-c", "commit.gpgsign=false", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path) -> None:
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")


def _write_entry_with_experiments(
    papers_root: Path,
    paper_id: str,
    claims: list[dict[str, Any]],
    experiments: list[dict[str, Any]],
    *,
    contributor: str = "synth-author",
) -> Path:
    folder = papers_root / paper_id[:7] / paper_id
    folder.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": "0.4", "paper_id": paper_id}
    paper_doc = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "pmcid": paper_id,
        "title": f"Fixture study {paper_id}",
        "year": 2026,
        "journal": "Journal of Synthetic Tests",
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": False,
        "provenance": {"contributor": contributor, "agent": "synth-agent", "model": "synth-model"},
    }
    contexts = [
        {
            "context_id": "ctx1",
            "taxon": HUMAN,
            "anatomy": [{"kind": "anatomy", "label": "kidney", "id": "UBERON:0002113"}],
            "cell_type": [],
            "disease_state": {"kind": "disease", "label": "synthetic fixture condition A", "id": SYNTH_DISEASE},
            "model_system": "human_in_vivo",
            "sex": "not_reported",
            "age_or_stage": "not_reported",
        }
    ]
    (folder / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")
    (folder / "experiments.yaml").write_text(
        yaml.safe_dump({**head, "models": [], "contexts": contexts, "experiments": experiments}, sort_keys=False),
        encoding="utf-8",
    )
    (folder / "claims.yaml").write_text(
        yaml.safe_dump({**head, "claims": claims, "citations": []}, sort_keys=False),
        encoding="utf-8",
    )
    return folder


def _exp(eid: str, assay: str = "UNRESOLVED:SYNTH_ASSAY_A") -> dict[str, Any]:
    return {
        "experiment_id": eid,
        "locator": "Figure 1",
        "assay": assay,
        "design": "cross_sectional",
        "context_id": "ctx1",
        "reported_n": "not_reported",
        "reported_unit": "not_reported",
        "data_availability": {"kind": "not_deposited", "accession_or_file": None},
    }


def _claim_with_exp(cid: str, eid: str, *, direction: str = "increase", label: str = "SYNTH_GENE_A") -> dict[str, Any]:
    cl = _bio_claim(
        cid,
        gene_id=SYNTH_GENE_A if label == "SYNTH_GENE_A" else SYNTH_GENE_B,
        gene_label=label,
        direction=direction,
        quote=f"{label} RNA changed in synthetic fixture condition A ({cid}).",
    )
    cl["backed_by"] = [eid]
    return cl


def test_unchanged_claims_keep_reader_verified_while_edited_and_added_drop(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    pmcid = "PMC9359001"
    claims = [
        _claim_with_exp("c01", "exp1", direction="increase"),
        _claim_with_exp("c02", "exp1", direction="decrease"),
        _claim_with_exp("c03", "exp2", direction="increase", label="SYNTH_GENE_B"),
        _claim_with_exp("c04", "exp2", direction="decrease", label="SYNTH_GENE_B"),
    ]
    folder = _write_entry_with_experiments(papers, pmcid, claims, [_exp("exp1"), _exp("exp2")])
    _init_repo(repo)

    _write_review(
        folder,
        "synth-rev-1",
        9101,
        {
            "c01": {"verdict": "agrees"},
            "c02": {"verdict": "different_form"},
            "c03": {"verdict": "agrees"},
            "c04": {"verdict": "agrees"},
        },
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add review")

    assert resolve_papers_verification_statuses(papers) == {
        f"{pmcid}.c01": "reader_verified",
        f"{pmcid}.c02": "reader_verified",
        f"{pmcid}.c03": "reader_verified",
        f"{pmcid}.c04": "reader_verified",
    }

    # Edit c01, delete c04, add c05, reorder c03/c02, and change YAML key order on c02 -> c02 & c03 keep reader_verified
    cdoc = yaml.safe_load((folder / "claims.yaml").read_text(encoding="utf-8"))
    edited_c01 = copy.deepcopy(cdoc["claims"][0])
    edited_c01["notes"] = "migrated label clarification"
    reordered_c02 = {k: cdoc["claims"][1][k] for k in reversed(list(cdoc["claims"][1]))}
    unchanged_c03 = copy.deepcopy(cdoc["claims"][2])
    added_c05 = _claim_with_exp("c05", "exp1", direction="increase")
    cdoc["claims"] = [unchanged_c03, edited_c01, reordered_c02, added_c05]
    (folder / "claims.yaml").write_text(
        "# migrated claims\n" + yaml.safe_dump(cdoc, sort_keys=False),
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit c01, delete c04, add c05")

    assert resolve_papers_verification_statuses(papers) == {
        f"{pmcid}.c01": "unverified",
        f"{pmcid}.c02": "reader_verified",
        f"{pmcid}.c03": "reader_verified",
        f"{pmcid}.c05": "unverified",
    }

    # Gate / check-review still enforces file-level claims_content_sha256 for newly submitted or stale review files
    problems = check_review(folder, folder / "reviews" / "synth-rev-1.yaml")
    assert any("claims_content_sha256 does not match" in p for p in problems), problems


def test_experiment_edit_drops_dependent_claims_while_keeping_unrelated_claims_reader_verified(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    pmcid = "PMC9359002"
    claims = [
        _claim_with_exp("c01", "exp1", direction="increase"),
        _claim_with_exp("c02", "exp2", direction="decrease", label="SYNTH_GENE_B"),
        _claim_with_exp("c03", "exp1", direction="decrease"),
    ]
    folder = _write_entry_with_experiments(papers, pmcid, claims, [_exp("exp1"), _exp("exp2")])
    _init_repo(repo)

    _write_review(
        folder,
        "synth-rev-exp",
        9102,
        {
            "c01": {"verdict": "agrees"},
            "c02": {"verdict": "agrees"},
            "c03": {"verdict": "agrees"},
        },
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add review")

    # Edit exp1 in experiments.yaml AND edit c03 in claims.yaml (making review file-stale):
    # c01 is untouched in claims.yaml, BUT exp1 changed -> c01 drops to unverified!
    # c02 is untouched in claims.yaml AND exp2 is untouched -> c02 stays reader_verified!
    edoc = yaml.safe_load((folder / "experiments.yaml").read_text(encoding="utf-8"))
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    (folder / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")

    cdoc = yaml.safe_load((folder / "claims.yaml").read_text(encoding="utf-8"))
    cdoc["claims"][2]["notes"] = "edited c03"
    (folder / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit exp1 and c03")

    assert resolve_papers_verification_statuses(papers) == {
        f"{pmcid}.c01": "unverified",
        f"{pmcid}.c02": "reader_verified",
        f"{pmcid}.c03": "unverified",
    }


def test_two_reviews_of_same_claims_with_intermediate_experiment_edit_use_own_commit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    pmcid = "PMC9359003"
    claims = [
        _claim_with_exp("c01", "exp1", direction="increase"),
        _claim_with_exp("c02", "exp2", direction="decrease", label="SYNTH_GENE_B"),
    ]
    folder = _write_entry_with_experiments(papers, pmcid, claims, [_exp("exp1"), _exp("exp2")])
    _init_repo(repo)

    # Reviewer 1 reviews c01 + c02 while exp1 has original assay
    _write_review(folder, "synth-rev-a", 9103, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "cannot_check"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "review A before exp1 edit")

    # Edit exp1 without touching claims.yaml
    edoc = yaml.safe_load((folder / "experiments.yaml").read_text(encoding="utf-8"))
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    (folder / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit exp1")

    # Reviewer 2 reviews the SAME claims.yaml after exp1 edit
    _write_review(folder, "synth-rev-b", 9104, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "cannot_check"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "review B after exp1 edit")

    # Now edit c02 so both reviews have stale claims_content_sha256:
    # Review A's c01 saw old exp1 -> stale; Review B's c01 saw current exp1 -> stays reader_verified!
    cdoc = yaml.safe_load((folder / "claims.yaml").read_text(encoding="utf-8"))
    cdoc["claims"][1]["notes"] = "edited c02"
    (folder / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit c02")

    assert resolve_papers_verification_statuses(papers) == {
        f"{pmcid}.c01": "reader_verified",
        f"{pmcid}.c02": "unverified",
    }

    # Removing review B leaves only review A (whose exp1 changed) -> c01 drops to unverified
    (folder / "reviews" / "synth-rev-b.yaml").unlink()
    assert resolve_papers_verification_statuses(papers) == {
        f"{pmcid}.c01": "unverified",
        f"{pmcid}.c02": "unverified",
    }


def test_legacy_review_without_content_hash_and_fallback_scan_preserve_unchanged_claims(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    pmcid = "PMC9359004"
    claims = [
        _claim_with_exp("c01", "exp1", direction="increase"),
        _claim_with_exp("c02", "exp2", direction="decrease", label="SYNTH_GENE_B"),
    ]
    folder = _write_entry_with_experiments(papers, pmcid, claims, [_exp("exp1"), _exp("exp2")])
    _init_repo(repo)

    # Legacy review (no claims_content_sha256)
    _write_review(
        folder,
        "synth-rev-legacy",
        9105,
        {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}},
        use_content_hash=False,
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "legacy review")

    # Comment-only edit makes legacy claims_sha256 stale, yet all canonical claims + experiments match -> both reader_verified
    (folder / "claims.yaml").write_text(
        (folder / "claims.yaml").read_text(encoding="utf-8") + "# whitespace/comment edit\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "comment edit")
    assert resolve_papers_verification_statuses(papers) == {
        f"{pmcid}.c01": "reader_verified",
        f"{pmcid}.c02": "reader_verified",
    }

    # Edit c01 -> c01 drops to unverified, c02 stays reader_verified
    cdoc = yaml.safe_load((folder / "claims.yaml").read_text(encoding="utf-8"))
    cdoc["claims"][0]["notes"] = "edited c01"
    (folder / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit c01")
    assert resolve_papers_verification_statuses(papers) == {
        f"{pmcid}.c01": "unverified",
        f"{pmcid}.c02": "reader_verified",
    }

    # Also test fallback scan (claims_versions_from_git): review added AFTER claims & experiments changed
    # Create a second legacy review against the original claims.yaml (by resetting to initial commit in memory or
    # creating a separate paper where the review is generated before edits and committed after edits)
    pmcid_fb = "PMC9359014"
    claims_fb = [
        _claim_with_exp("c01", "exp1", direction="increase"),
        _claim_with_exp("c02", "exp2", direction="decrease", label="SYNTH_GENE_B"),
        _claim_with_exp("c03", "exp1", direction="decrease"),
    ]
    folder_fb = _write_entry_with_experiments(papers, pmcid_fb, claims_fb, [_exp("exp1"), _exp("exp2")])
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add fallback paper")
    _write_review(
        folder_fb,
        "synth-rev-fallback",
        9109,
        {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}, "c03": {"verdict": "agrees"}},
        use_content_hash=False,
    )
    raw_fb = (folder_fb / "reviews" / "synth-rev-fallback.yaml").read_bytes()
    (folder_fb / "reviews" / "synth-rev-fallback.yaml").unlink()

    # Edit exp2 and c01 BEFORE committing the review file so its add commit does not match its claims_sha256
    edoc_fb = yaml.safe_load((folder_fb / "experiments.yaml").read_text(encoding="utf-8"))
    edoc_fb["experiments"][1]["assay"] = "OBI:0000854"
    (folder_fb / "experiments.yaml").write_text(yaml.safe_dump(edoc_fb, sort_keys=False), encoding="utf-8")
    cdoc_fb = yaml.safe_load((folder_fb / "claims.yaml").read_text(encoding="utf-8"))
    cdoc_fb["claims"][0]["notes"] = "edited c01 before review commit"
    (folder_fb / "claims.yaml").write_text(yaml.safe_dump(cdoc_fb, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit c01 and exp2 before review add")

    (folder_fb / "reviews" / "synth-rev-fallback.yaml").write_bytes(raw_fb)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add review after edits")

    # Fallback scan finds initial claims.yaml + exp2 commit, detects c01 and exp2 changed, while c03 stays reader_verified!
    fb_statuses = resolve_papers_verification_statuses(papers, only_dirs={folder_fb.resolve()})
    assert fb_statuses == {
        f"{pmcid_fb}.c01": "unverified",
        f"{pmcid_fb}.c02": "unverified",
        f"{pmcid_fb}.c03": "reader_verified",
    }


def test_missed_plant_stale_review_never_keeps_reader_verified_on_unchanged_claims(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    pmcid = "PMC9359005"
    claims = [
        _claim_with_exp("c01", "exp1", direction="increase"),
        _claim_with_exp("c02", "exp1", direction="decrease"),
    ]
    folder = _write_entry_with_experiments(papers, pmcid, claims, [_exp("exp1")])
    _init_repo(repo)

    _write_review(
        folder,
        "synth-rev-missed",
        9106,
        {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}},
        planted_verdict="agrees",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "missed-plant review")

    cdoc = yaml.safe_load((folder / "claims.yaml").read_text(encoding="utf-8"))
    cdoc["claims"][0]["notes"] = "edited c01"
    (folder / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit c01")

    assert resolve_papers_verification_statuses(papers) == {
        f"{pmcid}.c01": "unverified",
        f"{pmcid}.c02": "unverified",
    }


def test_history_unavailable_fails_loud_and_plain_dir_without_git_stays_unverified(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    pmcid = "PMC9359006"
    claims = [
        _claim_with_exp("c01", "exp1", direction="increase"),
        _claim_with_exp("c02", "exp1", direction="decrease"),
    ]
    folder = _write_entry_with_experiments(papers, pmcid, claims, [_exp("exp1")])
    _init_repo(repo)
    _write_review(folder, "synth-rev-hist", 9107, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add review")

    cdoc = yaml.safe_load((folder / "claims.yaml").read_text(encoding="utf-8"))
    cdoc["claims"][0]["notes"] = "edited c01"
    (folder / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit c01")

    # Shallow clone raises HistoryUnavailable loudly
    shallow = tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{repo}", str(shallow)], check=True, capture_output=True)
    with pytest.raises(HistoryUnavailable, match="shallow"):
        resolve_papers_verification_statuses(shallow / "papers")

    # Broken .git raises HistoryUnavailable loudly
    broken = tmp_path / "broken"
    shutil.copytree(repo, broken)
    shutil.rmtree(broken / ".git")
    (broken / ".git").write_text("not a valid gitdir", encoding="utf-8")
    with pytest.raises(HistoryUnavailable):
        resolve_papers_verification_statuses(broken / "papers")

    # Plain directory (no .git anywhere above) skips stale review without raising HistoryUnavailable
    plain = tmp_path / "plain"
    shutil.copytree(repo / "papers", plain / "papers")
    assert resolve_papers_verification_statuses(plain / "papers") == {
        f"{pmcid}.c01": "unverified",
        f"{pmcid}.c02": "unverified",
    }


def test_per_claim_freshness_propagates_to_site_export(
    tmp_path: Path, views: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = with_synth_ot_registry(Registry.load(REPO_ROOT))
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("registry", "schema", "src"):
        (repo / name).symlink_to(REPO_ROOT / name, target_is_directory=True)
    shutil.copy2(REPO_ROOT / "LICENSE-DATA.md", repo / "LICENSE-DATA.md")
    (repo / "scripts").mkdir()
    shutil.copy2(REPO_ROOT / "scripts" / "check_path_leaks.py", repo / "scripts" / "check_path_leaks.py")

    papers = repo / "papers"
    pmcid = "PMC9359007"
    claims = [
        _claim_with_exp("c01", "exp1", direction="increase"),
        _claim_with_exp("c02", "exp1", direction="decrease"),
    ]
    folder = _write_entry_with_experiments(papers, pmcid, claims, [_exp("exp1")])
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "papers")
    _git(repo, "commit", "-q", "-m", "init entry")

    _write_review(folder, "synth-rev-site", 9108, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}})
    _git(repo, "add", "papers")
    _git(repo, "commit", "-q", "-m", "add review")

    # Edit only c01
    cdoc = yaml.safe_load((folder / "claims.yaml").read_text(encoding="utf-8"))
    cdoc["claims"][0]["notes"] = "migrated label"
    (folder / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "papers")
    _git(repo, "commit", "-q", "-m", "edit c01 only")

    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1796774400")
    monkeypatch.setenv("GITHUB_SHA", "abcdef1")
    exp_dir = tmp_path / "export"
    export_site_data([SYNTH_DISEASE], papers, views, exp_dir, reg=reg, repo_root=repo)

    disease_doc = json.loads((exp_dir / f"{SYNTH_DISEASE.replace(':', '_')}.json").read_text(encoding="utf-8"))
    statuses_disease = {c["claim_id"]: c["status"] for c in disease_doc["claims"]}
    assert statuses_disease == {
        f"{pmcid}.c01": "unverified",
        f"{pmcid}.c02": "reader_verified",
    }

    cm_doc = json.loads((exp_dir / "claims_map.json").read_text(encoding="utf-8"))
    statuses_cmap = {
        c["claim_id"]: c["verification_status"]
        for lk in cm_doc["links"]
        for p in lk["papers"]
        for c in p["claims"]
    }
    assert statuses_cmap == {
        f"{pmcid}.c01": "unverified",
        f"{pmcid}.c02": "reader_verified",
    }


def test_schema_v0_4_documents_joint_perturbations_and_doc_budgets() -> None:
    schema_doc = (REPO_ROOT / "docs" / "SCHEMA_V0_4.md").read_text(encoding="utf-8")
    assert "Joint perturbations" in schema_doc
    assert "role: with" in schema_doc
    assert "double knockout" in schema_doc
    assert "filed after the dispute" in schema_doc
    assert (REPO_ROOT / "docs" / "FORMAT_0_4_QUICKREF.md").stat().st_size <= 16384
    assert (REPO_ROOT / "docs" / "JOIN.md").stat().st_size < 25000


def test_context_and_model_edits_drop_dependent_claims_while_keeping_unrelated(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    pmcid = "PMC9359010"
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
    ctx1 = {**copy.deepcopy(base_ctx), "model_id": "m1"}
    ctx2 = {**copy.deepcopy(base_ctx), "context_id": "ctx2", "model_id": "m2"}
    ctx3 = {**copy.deepcopy(base_ctx), "context_id": "ctx3"}
    ctx4 = {**copy.deepcopy(base_ctx), "context_id": "ctx4", "model_id": "m4"}
    edoc["contexts"] = [ctx1, ctx2, ctx3, ctx4]
    edoc["models"] = [
        {"model_id": "m1", "taxon": HUMAN, "perturbations": []},
        {"model_id": "m2", "taxon": HUMAN, "perturbations": []},
        {"model_id": "m4", "taxon": HUMAN, "perturbations": []},
    ]
    (folder / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    _init_repo(repo)

    _write_review(
        folder,
        "synth-rev-dep",
        9110,
        {c: {"verdict": "agrees"} for c in ("c01", "c02", "c03", "c04")},
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add review")

    # Mutate m1 (c01's model), ctx3 (c03's own context_id, no backed_by), and c04's notes; leave exp2/ctx2/m2 untouched
    edoc = yaml.safe_load((folder / "experiments.yaml").read_text(encoding="utf-8"))
    edoc["models"][0]["perturbations"] = [
        {"action": "knockout", "entity": {"kind": "gene", "label": "SYNTH_GENE_B", "id": SYNTH_GENE_B}}
    ]
    edoc["contexts"][2]["taxon"] = "NCBITaxon:10090"
    edoc["contexts"][2]["model_system"] = "animal_in_vivo"
    (folder / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")

    cdoc = yaml.safe_load((folder / "claims.yaml").read_text(encoding="utf-8"))
    cdoc["claims"][3]["notes"] = "edited c04"
    (folder / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit m1, ctx3, and c04")

    assert resolve_papers_verification_statuses(papers) == {
        f"{pmcid}.c01": "unverified",
        f"{pmcid}.c02": "reader_verified",
        f"{pmcid}.c03": "unverified",
        f"{pmcid}.c04": "unverified",
    }


def test_only_support_filed_after_dispute_clears_stale_dispute(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    pmcid = "PMC9359011"
    claims = [
        _claim_with_exp("c01", "exp1", direction="increase"),
        _claim_with_exp("c02", "exp2", direction="decrease", label="SYNTH_GENE_B"),
    ]
    folder = _write_entry_with_experiments(papers, pmcid, claims, [_exp("exp1"), _exp("exp2")])
    _init_repo(repo)
    original_claims = (folder / "claims.yaml").read_text(encoding="utf-8")

    # 1. Older review B agrees on c01
    _write_review(folder, "synth-rev-older", 9111, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "older review B agrees")

    # 2. c01 is edited, then newer review A disputes edited c01
    cdoc = yaml.safe_load(original_claims)
    cdoc["claims"][0]["direction"] = "decrease"
    (folder / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit c01")

    _write_review(folder, "synth-rev-disputer", 9112, {"c01": {"verdict": "conflicts"}, "c02": {"verdict": "agrees"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "newer review A disputes c01")
    assert resolve_papers_verification_statuses(papers)[f"{pmcid}.c01"] == "disputed"

    # 3. Revert c01 to B's version AND edit c02: B's older support must NOT clear A's newer dispute!
    reverted = yaml.safe_load(original_claims)
    reverted["claims"][1]["notes"] = "edited c02"
    (folder / "claims.yaml").write_text(yaml.safe_dump(reverted, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "revert c01 and edit c02")
    assert resolve_papers_verification_statuses(papers)[f"{pmcid}.c01"] == "disputed"

    # 4. Also check reverting c01 cleanly without editing c02 (B looks file-current, still older than A): stays disputed
    (folder / "claims.yaml").write_text(original_claims, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "revert c01 without c02 edit")
    assert resolve_papers_verification_statuses(papers)[f"{pmcid}.c01"] == "disputed"

    # 5. Legitimate sequence: re-edit c01, newer review C agrees on c01, then unrelated edit to c02 (C becomes stale):
    # C was filed AFTER disputer A and saw current c01 unchanged -> clears A's stale dispute to reader_verified!
    cdoc_new = yaml.safe_load(original_claims)
    cdoc_new["claims"][0]["notes"] = "clarified c01 for re-review"
    (folder / "claims.yaml").write_text(yaml.safe_dump(cdoc_new, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "clarify c01")

    _write_review(folder, "synth-rev-after", 9113, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "cannot_check"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "newer review C agrees after dispute")

    cdoc_new["claims"][1]["notes"] = "unrelated c02 edit after C"
    (folder / "claims.yaml").write_text(yaml.safe_dump(cdoc_new, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "unrelated edit to c02")
    assert resolve_papers_verification_statuses(papers) == {
        f"{pmcid}.c01": "reader_verified",
        f"{pmcid}.c02": "unverified",
    }


def test_edge_cases_for_review_add_commit_matching_and_experiments_validation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"

    # 1. Deleted + restored review whose newest add commit holds mismatched claims & edited experiments
    #    (kills r_review_commit_recorded_without_match)
    p1b = "PMC9359013"
    claims1 = [_claim_with_exp("c01", "exp1"), _claim_with_exp("c02", "exp2", direction="decrease", label="SYNTH_GENE_B")]
    f1b = _write_entry_with_experiments(papers, p1b, claims1, [_exp("exp1"), _exp("exp2")])
    _init_repo(repo)
    _write_review(f1b, "synth-rev-a", 9116, {"c01": {"verdict": "cannot_check"}, "c02": {"verdict": "cannot_check"}})
    _write_review(f1b, "synth-rev-c", 9117, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "cannot_check"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add rev A and C on V1/E1")
    rev_c_b = (f1b / "reviews" / "synth-rev-c.yaml").read_bytes()
    _git(repo, "rm", "-q", str(f1b / "reviews" / "synth-rev-c.yaml"))
    _git(repo, "commit", "-q", "-m", "delete rev C on p1b")
    edoc1b = yaml.safe_load((f1b / "experiments.yaml").read_text(encoding="utf-8"))
    edoc1b["experiments"][0]["assay"] = "OBI:0000854"
    (f1b / "experiments.yaml").write_text(yaml.safe_dump(edoc1b, sort_keys=False), encoding="utf-8")
    cdoc1b = yaml.safe_load((f1b / "claims.yaml").read_text(encoding="utf-8"))
    cdoc1b["claims"][0]["notes"] = "V2 edit"
    (f1b / "claims.yaml").write_text(yaml.safe_dump(cdoc1b, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "V2 and E2 on p1b")
    (f1b / "reviews" / "synth-rev-c.yaml").write_bytes(rev_c_b)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "restore rev C on V2/E2 p1b")
    cdoc1b_v3 = yaml.safe_load((f1b / "claims.yaml").read_text(encoding="utf-8"))
    cdoc1b_v3["claims"][0].pop("notes")
    cdoc1b_v3["claims"][1]["notes"] = "V3 edit"
    (f1b / "claims.yaml").write_text(yaml.safe_dump(cdoc1b_v3, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "V3 on p1b")
    assert resolve_papers_verification_statuses(papers, only_dirs={f1b.resolve()}) == {
        f"{p1b}.c01": "unverified",
        f"{p1b}.c02": "unverified",
    }

    # 2. experiments.yaml missing at review commit, added later -> drops (kills r_exp_either_none_keeps)
    p2 = "PMC9359015"
    f2 = _write_entry_with_experiments(papers, p2, [_claim_with_exp("c01", "exp1"), _claim_with_exp("c02", "exp1", direction="decrease")], [_exp("exp1")])
    saved_exp2 = (f2 / "experiments.yaml").read_bytes()
    (f2 / "experiments.yaml").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "p2 without experiments.yaml")
    _write_review(f2, "synth-rev-noexp", 9118, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "review p2 without experiments.yaml")
    (f2 / "experiments.yaml").write_bytes(saved_exp2)
    cdoc2 = yaml.safe_load((f2 / "claims.yaml").read_text(encoding="utf-8"))
    cdoc2["claims"][1]["notes"] = "edit c02"
    (f2 / "claims.yaml").write_text(yaml.safe_dump(cdoc2, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add experiments.yaml and edit c02")
    assert resolve_papers_verification_statuses(papers, only_dirs={f2.resolve()}) == {
        f"{p2}.c01": "unverified",
        f"{p2}.c02": "unverified",
    }

    # 3. Historical experiments.yaml is invalid/non-mapping AND current is absent -> drops
    #    (kills r_exp_not_mapping_keeps & r_exp_parse_fail_as_absent)
    for idx, (pid, bad_exp) in enumerate((("PMC9359016", "- not_a_mapping\n"), ("PMC9359017", "experiments: [\n")), start=1):
        fx = _write_entry_with_experiments(papers, pid, [_claim_with_exp("c01", "exp1"), _claim_with_exp("c02", "exp1", direction="decrease")], [_exp("exp1")])
        (fx / "experiments.yaml").write_text(bad_exp, encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", f"bad exp {idx}")
        _write_review(fx, "synth-rev-badexp", 9120 + idx, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}})
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", f"review bad exp {idx}")
        (fx / "experiments.yaml").unlink()
        cdocx = yaml.safe_load((fx / "claims.yaml").read_text(encoding="utf-8"))
        cdocx["claims"][1]["notes"] = "edit c02"
        (fx / "claims.yaml").write_text(yaml.safe_dump(cdocx, sort_keys=False), encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", f"unlink bad exp {idx}")
        assert resolve_papers_verification_statuses(papers, only_dirs={fx.resolve()}) == {
            f"{pid}.c01": "unverified",
            f"{pid}.c02": "unverified",
        }

    # 4. Missing backed_by ID (missing on both versions, OR missing at review time & added later)
    #    AND duplicate experiment_id -> all drop; unrelated exp_ok stays reader_verified
    #    (kills r_exp_missing_id_on_both_keeps & r_exp_dup_id_keeps_first)
    p4 = "PMC9359018"
    f4 = _write_entry_with_experiments(
        papers,
        p4,
        [
            _claim_with_exp("c01", "missing_exp"),
            _claim_with_exp("c02", "dup_exp", direction="decrease"),
            _claim_with_exp("c03", "exp_ok"),
            _claim_with_exp("c04", "exp_later", direction="decrease", label="SYNTH_GENE_B"),
        ],
        [_exp("dup_exp", "UNRESOLVED:A"), _exp("dup_exp", "UNRESOLVED:B"), _exp("exp_ok")],
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "p4 missing and dup")
    _write_review(f4, "synth-rev-dup", 9125, {c: {"verdict": "agrees"} for c in ("c01", "c02", "c03", "c04")})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "review p4")
    edoc4 = yaml.safe_load((f4 / "experiments.yaml").read_text(encoding="utf-8"))
    edoc4["experiments"].append(_exp("exp_later"))
    (f4 / "experiments.yaml").write_text(yaml.safe_dump(edoc4, sort_keys=False), encoding="utf-8")
    cdoc4 = yaml.safe_load((f4 / "claims.yaml").read_text(encoding="utf-8"))
    cdoc4["claims"].append(_claim_with_exp("c05", "exp_ok", direction="decrease"))
    (f4 / "claims.yaml").write_text(yaml.safe_dump(cdoc4, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add exp_later and c05 to make review stale")
    assert resolve_papers_verification_statuses(papers, only_dirs={f4.resolve()}) == {
        f"{p4}.c01": "unverified",
        f"{p4}.c02": "unverified",
        f"{p4}.c03": "reader_verified",
        f"{p4}.c04": "unverified",
        f"{p4}.c05": "unverified",
    }

    # 5. Duplicate claim_id in reviewed claims.yaml drops that claim even when current claims.yaml matches the first copy
    #    (kills r_claim_dup_id_keeps_first)
    p5 = "PMC9359019"
    f5 = _write_entry_with_experiments(
        papers,
        p5,
        [
            _claim_with_exp("c01", "exp1", direction="increase"),
            _claim_with_exp("c01", "exp1", direction="decrease", label="SYNTH_GENE_B"),
            _claim_with_exp("c02", "exp1", direction="decrease"),
        ],
        [_exp("exp1")],
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "p5 dup claim_id")
    _write_review(f5, "synth-rev-dupclaim", 9126, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "review p5")
    cdoc5 = yaml.safe_load((f5 / "claims.yaml").read_text(encoding="utf-8"))
    cdoc5["claims"] = [cdoc5["claims"][0], cdoc5["claims"][2]]
    cdoc5["claims"][1]["notes"] = "edited c02"
    (f5 / "claims.yaml").write_text(yaml.safe_dump(cdoc5, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "dedup c01 and edit c02")
    assert resolve_papers_verification_statuses(papers, only_dirs={f5.resolve()}) == {
        f"{p5}.c01": "unverified",
        f"{p5}.c02": "unverified",
    }


def test_amended_dispute_ranked_at_latest_change_and_supports_around_dispute(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"

    # 1. Amended dispute added after another reviewer's support stays disputed (B4 / Probe 04 / kills r2_rank_newest_add)
    pid1 = "PMC9359101"
    claims1 = [_claim_with_exp("c01", "exp1"), _claim_with_exp("c02", "exp2", direction="decrease", label="SYNTH_GENE_B")]
    f1 = _write_entry_with_experiments(papers, pid1, claims1, [_exp("exp1"), _exp("exp2")])
    _init_repo(repo)
    v_d = (f1 / "claims.yaml").read_text(encoding="utf-8")
    _write_review(f1, "synth-rev-x", 9141, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "review X agrees at vD")

    cdoc1 = yaml.safe_load(v_d)
    cdoc1["claims"][0]["direction"] = "decrease"
    v_s = yaml.safe_dump(cdoc1, sort_keys=False)
    (f1 / "claims.yaml").write_text(v_s, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c01 to vS")

    _write_review(f1, "synth-rev-y", 9142, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "review Y agrees at vS")

    (f1 / "claims.yaml").write_text(v_d, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c01 back to vD")

    _write_review(f1, "synth-rev-x", 9141, {"c01": {"verdict": "conflicts"}, "c02": {"verdict": "agrees"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "X amends review to conflicts on c01")
    assert resolve_papers_verification_statuses(papers, only_dirs={f1.resolve()})[f"{pid1}.c01"] == "disputed"

    cdoc1_after = yaml.safe_load(v_s)
    cdoc1_after["claims"][1]["notes"] = "edited c02"
    (f1 / "claims.yaml").write_text(yaml.safe_dump(cdoc1_after, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c01 to vS, edit c02")
    assert resolve_papers_verification_statuses(papers, only_dirs={f1.resolve()}) == {
        f"{pid1}.c01": "disputed",
        f"{pid1}.c02": "unverified",
    }

    # 2. Two supports on opposite sides of a dispute (both matching current c01):
    #    older support before + newer support after -> cleared (kills r2_rank_best_is_oldest)
    pid2 = "PMC9359102"
    f2 = _write_entry_with_experiments(papers, pid2, claims1, [_exp("exp1"), _exp("exp2")])
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add pid2 vS")
    v2_s = (f2 / "claims.yaml").read_text(encoding="utf-8")
    _write_review(f2, "synth-rev-s1", 9143, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "S1 agrees on vS before dispute")

    cdoc2 = yaml.safe_load(v2_s)
    cdoc2["claims"][0]["direction"] = "decrease"
    (f2 / "claims.yaml").write_text(yaml.safe_dump(cdoc2, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit c01 to vD before dispute")
    _write_review(f2, "synth-rev-d", 9144, {"c01": {"verdict": "conflicts"}, "c02": {"verdict": "agrees"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "dispute D on vD after S1")

    (f2 / "claims.yaml").write_text(v2_s, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "restore c01 to vS after dispute")
    _write_review(f2, "synth-rev-s2", 9145, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "cannot_check"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "S2 agrees on vS after dispute")

    cdoc2_after = yaml.safe_load(v2_s)
    cdoc2_after["claims"][1]["notes"] = "unrelated edit making S1 and S2 stale"
    (f2 / "claims.yaml").write_text(yaml.safe_dump(cdoc2_after, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "unrelated c02 edit after S2")
    assert resolve_papers_verification_statuses(papers, only_dirs={f2.resolve()}) == {
        f"{pid2}.c01": "reader_verified",
        f"{pid2}.c02": "unverified",
    }

    # 3. Support and dispute filed in the SAME commit (equal rank -> dispute stays via strict >, kills r2_rank_ties_clear)
    pid3 = "PMC9359103"
    f3 = _write_entry_with_experiments(papers, pid3, claims1, [_exp("exp1"), _exp("exp2")])
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add pid3 v1")
    _write_review(f3, "synth-rev-tie-d", 9146, {"c01": {"verdict": "conflicts"}, "c02": {"verdict": "cannot_check"}})
    tie_d_bytes = (f3 / "reviews" / "synth-rev-tie-d.yaml").read_bytes()
    (f3 / "reviews" / "synth-rev-tie-d.yaml").unlink()
    cdoc3 = yaml.safe_load((f3 / "claims.yaml").read_text(encoding="utf-8"))
    cdoc3["claims"][0]["direction"] = "decrease"
    (f3 / "claims.yaml").write_text(yaml.safe_dump(cdoc3, sort_keys=False), encoding="utf-8")
    _write_review(f3, "synth-rev-tie-s", 9147, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "cannot_check"}})
    (f3 / "reviews" / "synth-rev-tie-d.yaml").write_bytes(tie_d_bytes)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add both stale disputer D and support S in same commit")
    assert resolve_papers_verification_statuses(papers, only_dirs={f3.resolve()})[f"{pid3}.c01"] == "disputed"

    # 4. Untracked support clears a committed dispute (ranks above all commits; kills r2_rank_untracked_lowest/none)
    pid4 = "PMC9359105"
    f4 = _write_entry_with_experiments(papers, pid4, claims1, [_exp("exp1"), _exp("exp2")])
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add pid4")
    _write_review(f4, "synth-rev-d4", 9148, {"c01": {"verdict": "conflicts"}, "c02": {"verdict": "agrees"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "committed dispute on pid4")
    cdoc4 = yaml.safe_load((f4 / "claims.yaml").read_text(encoding="utf-8"))
    cdoc4["claims"][0]["notes"] = "edited after dispute"
    (f4 / "claims.yaml").write_text(yaml.safe_dump(cdoc4, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit c01 on pid4")
    _write_review(f4, "synth-rev-untracked", 9149, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "cannot_check"}})
    assert resolve_papers_verification_statuses(papers, only_dirs={f4.resolve()})[f"{pid4}.c01"] == "reader_verified"


def test_experiment_in_different_context_and_rename_tab_n3(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"

    # 1. Claim rests on ctx_claim while backed_by exp1 rests on a different ctx_exp (kills r2_exp_ctx_not_followed)
    pid1 = "PMC9359106"
    c01 = _claim_with_exp("c01", "exp1")
    c01["context_id"] = "ctx_claim"
    c02 = _claim_with_exp("c02", "exp2", direction="decrease", label="SYNTH_GENE_B")
    c02["context_id"] = "ctx_other"
    e1 = _exp("exp1")
    e1["context_id"] = "ctx_exp"
    e2 = _exp("exp2")
    e2["context_id"] = "ctx_other"
    f1 = _write_entry_with_experiments(papers, pid1, [c01, c02], [e1, e2])
    edoc1 = yaml.safe_load((f1 / "experiments.yaml").read_text(encoding="utf-8"))
    base_ctx = edoc1["contexts"][0]
    edoc1["contexts"] = [
        {**copy.deepcopy(base_ctx), "context_id": "ctx_claim"},
        {**copy.deepcopy(base_ctx), "context_id": "ctx_exp"},
        {**copy.deepcopy(base_ctx), "context_id": "ctx_other"},
    ]
    (f1 / "experiments.yaml").write_text(yaml.safe_dump(edoc1, sort_keys=False), encoding="utf-8")
    _init_repo(repo)
    _write_review(f1, "synth-rev-diffctx", 9150, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "review diffctx")

    edoc1 = yaml.safe_load((f1 / "experiments.yaml").read_text(encoding="utf-8"))
    edoc1["contexts"][1]["taxon"] = "NCBITaxon:10090"
    edoc1["contexts"][1]["model_system"] = "animal_in_vivo"
    (f1 / "experiments.yaml").write_text(yaml.safe_dump(edoc1, sort_keys=False), encoding="utf-8")
    cdoc1 = yaml.safe_load((f1 / "claims.yaml").read_text(encoding="utf-8"))
    cdoc1["claims"][1]["notes"] = "edit c02"
    (f1 / "claims.yaml").write_text(yaml.safe_dump(cdoc1, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit ctx_exp and c02")
    assert resolve_papers_verification_statuses(papers, only_dirs={f1.resolve()}) == {
        f"{pid1}.c01": "unverified",
        f"{pid1}.c02": "unverified",
    }

    # 2. Exact R100 folder rename across disease folders in fallback history scan (kills r2_n3_rename_tab_kept)
    pid2 = "PMC9359107"
    old_papers = repo / "old_papers"
    f2_old = _write_entry_with_experiments(
        old_papers,
        pid2,
        [_claim_with_exp("c01", "exp1"), _claim_with_exp("c02", "exp1", direction="decrease")],
        [_exp("exp1")],
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "create pid2 in old_papers with V1 and E1")
    _write_review(f2_old, "synth-rev-mv", 9151, {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}})
    rev_mv_path = f2_old / "reviews" / "synth-rev-mv.yaml"
    rev_mv_bytes = rev_mv_path.read_bytes()
    rev_mv_path.unlink()
    (f2_old / "reviews").rmdir()

    f2_new = papers / "parkinson" / pid2
    f2_new.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "mv", str(f2_old), str(f2_new))
    _git(repo, "commit", "-q", "-m", "R100 rename folder across trees")

    (f2_new / "experiments.yaml").unlink()
    cdoc2 = yaml.safe_load((f2_new / "claims.yaml").read_text(encoding="utf-8"))
    cdoc2["claims"][1]["notes"] = "edit c02 to V2"
    (f2_new / "claims.yaml").write_text(yaml.safe_dump(cdoc2, sort_keys=False), encoding="utf-8")
    (f2_new / "reviews").mkdir(parents=True, exist_ok=True)
    (f2_new / "reviews" / "synth-rev-mv.yaml").write_bytes(rev_mv_bytes)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "drop experiments.yaml, edit c02, add V1 review on V2 commit")

    assert resolve_papers_verification_statuses(papers, only_dirs={f2_new.resolve()}) == {
        f"{pid2}.c01": "unverified",
        f"{pid2}.c02": "unverified",
    }


def test_claim_dependency_fail_closed_and_kan348_unchanged_ids_contract(tmp_path: Path) -> None:
    base_snap = _exp_snapshot(
        {
            "schema_version": "0.4",
            "experiments": [{"experiment_id": "exp1", "context_id": "ctx1"}],
            "contexts": [{"context_id": "ctx1", "model_id": "m1"}],
            "models": [{"model_id": "m1"}],
        }
    )
    assert _claim_dependencies_unchanged({"claim_id": "c1", "backed_by": "exp1"}, base_snap, base_snap) is False
    assert _claim_dependencies_unchanged({"claim_id": "c1", "context_id": 123}, base_snap, base_snap) is False
    assert (
        _claim_dependencies_unchanged(
            {"claim_id": "c1", "backed_by": ["exp_bad_ctx"]},
            _exp_snapshot({"experiments": [{"experiment_id": "exp_bad_ctx", "context_id": ""}]}),
            _exp_snapshot({"experiments": [{"experiment_id": "exp_bad_ctx", "context_id": ""}]}),
        )
        is False
    )
    assert (
        _claim_dependencies_unchanged(
            {"claim_id": "c1", "context_id": "ctx_missing"},
            base_snap,
            base_snap,
        )
        is False
    )
    assert (
        _claim_dependencies_unchanged(
            {"claim_id": "c1", "context_id": "ctx_bad_mod"},
            _exp_snapshot({"contexts": [{"context_id": "ctx_bad_mod", "model_id": ""}]}),
            _exp_snapshot({"contexts": [{"context_id": "ctx_bad_mod", "model_id": ""}]}),
        )
        is False
    )
    assert (
        _claim_dependencies_unchanged(
            {"claim_id": "c1", "context_id": "ctx_miss_mod"},
            _exp_snapshot({"contexts": [{"context_id": "ctx_miss_mod", "model_id": "m_missing"}], "models": []}),
            _exp_snapshot({"contexts": [{"context_id": "ctx_miss_mod", "model_id": "m_missing"}], "models": []}),
        )
        is False
    )

    # KAN-348 conflict-hold contract: context/model/experiment edits must NOT shrink review.unchanged_ids
    # (only review.unchanged_with_deps_ids shrinks), so a shared dependency edit + unrelated claim edit
    # drops reader_verified while keeping conflicts on the held claim unresolved.
    repo = tmp_path / "repo"
    papers = repo / "papers"
    pid = "PMC9359108"
    c01 = _claim_with_exp("c01", "exp1", direction="increase")
    c02 = _claim_with_exp("c02", "exp2", direction="decrease", label="SYNTH_GENE_B")
    folder = _write_entry_with_experiments(papers, pid, [c01, c02], [_exp("exp1"), _exp("exp2")])
    _init_repo(repo)
    _write_review(folder, "synth-rev-hold", 9152, {"c01": {"verdict": "conflicts"}, "c02": {"verdict": "agrees"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "review hold paper")

    edoc = yaml.safe_load((folder / "experiments.yaml").read_text(encoding="utf-8"))
    edoc["experiments"][0]["assay"] = "OBI:0000854"
    (folder / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    cdoc = yaml.safe_load((folder / "claims.yaml").read_text(encoding="utf-8"))
    cdoc["claims"][1]["notes"] = "edit c02 only"
    (folder / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "edit exp1 and c02")

    accepted = _accepted_reviews(
        papers,
        stale_reviews=None,
        only_dirs={folder.resolve()},
        data_changed_reviews=None,
        invalid_reviews=None,
        history_cache=None,
        check_plant=True,
    )
    assert len(accepted) == 1
    assert accepted[0].unchanged_ids == frozenset({"c01"})
    assert accepted[0].unchanged_with_deps_ids == frozenset()
    stats_row = next(iter(contributor_conflict_stats(papers, only_dirs={folder.resolve()}).values()))
    assert stats_row["conflicts"] == 1
    assert stats_row["resolved_conflicts"] == 0
    assert resolve_papers_verification_statuses(papers, only_dirs={folder.resolve()}) == {
        f"{pid}.c01": "disputed",
        f"{pid}.c02": "unverified",
    }
