"""KAN-336: Points formula v2 (total_accepted_claims // 20 uncapped + 5 base / +5 full main figure & table coverage via trusted completeness)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import re
import sys
from typing import Any

from jsonschema import Draft202012Validator
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b import paper_check_v02, paper_text, site  # noqa: E402
from a4b.claims_hash import claims_content_sha256  # noqa: E402
from a4b.completeness import check_completeness  # noqa: E402
from a4b.data_tables import ingest_table  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import validate_entry  # noqa: E402
from a4b.trusted_verifications import discover_reconcile_targets, run_trusted_verifications  # noqa: E402
from a4b.verification import (  # noqa: E402
    COMPLETENESS_KEYS,
    VERIFICATION_SCHEMA_VERSION,
    check_claim_verifications,
    completeness_summary_from_check,
    load_claim_verifications,
    read_trusted_completeness,
    write_claim_verifications,
)
from conftest import write_data_entry, write_paper_entry  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE  # noqa: E402
from scripts import publish_trusted_verifications as publisher  # noqa: E402
import web.build as web_build  # noqa: E402

DISEASE = SYNTH_DISEASE

pytestmark = pytest.mark.usefixtures("no_network", "patch_synth_registry")


def _points_schema() -> dict[str, Any]:
    raw = json.loads(site.SCHEMA_FILE.read_text(encoding="utf-8"))
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$defs": raw["$defs"],
        "$ref": "#/$defs/contributorPoints",
    }


def _write_entry(
    papers_root: Path,
    paper_id: str,
    n_claims: int,
    *,
    contributor: str = "fake_v2_user",
    access_status: str = "open_access_reuse",
    license_name: str | None = "CC-BY-4.0",
    open_questions: int = 0,
    figure_or_table: str = "Figure 1",
    quote: str = "SYNTH_GENE_A RNA increased in synthetic fixture condition A donors.",
    claim_id_prefix: str | None = None,
) -> Path:
    dest = write_paper_entry(
        papers_root,
        paper_id,
        schema_version="0.4",
        n_claims=n_claims,
        contributor=contributor,
        model="fake-model-1",
        access_status=access_status,
        license_str=license_name or "all-rights-reserved",
        include_doi=False,
        include_context_disease=False,
        disease_id=None,
        disease_label="FAKE_DISEASE_A",
        comparator_label="FAKE_HEALTHY_GROUP",
        claim_id_prefix=f"{paper_id}." if claim_id_prefix is None else claim_id_prefix,
        empty_context_when_zero_claims=(n_claims == 0 and open_questions == 0),
    )
    if license_name is None:
        pdoc = yaml.safe_load((dest / "paper.yaml").read_text(encoding="utf-8"))
        pdoc["license"] = None
        (dest / "paper.yaml").write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")
    cdoc = yaml.safe_load((dest / "claims.yaml").read_text(encoding="utf-8"))
    for claim in cdoc["claims"]:
        claim["locator"]["figure_or_table"] = figure_or_table
        if access_status == "open_access_reuse":
            claim["locator"]["quote"] = quote
        else:
            claim["locator"] = {"section": "Results", "figure_or_table": figure_or_table}
    for idx in range(open_questions):
        cid = f"{paper_id}.oq{idx + 1:02d}"
        oq: dict[str, Any] = {
            "claim_id": cid,
            "subject": {"kind": "gene", "id": "ENSG00000141510", "label": "TP53"},
            "predicate": "associated_with",
            "object": {"kind": "disease", "id": SYNTH_DISEASE, "label": "synthetic fixture condition A"},
            "direction": "not_stated",
            "context_id": "ctx1",
            "claim_type": "open_question",
            "asserted_strength": "associational",
            "author_certainty": "speculated",
            "backed_by": ["exp1"],
            "rests_on": "text",
            "locator": {"section": "Discussion"},
        }
        if access_status == "open_access_reuse":
            oq["locator"]["quote"] = quote
        cdoc["claims"].append(oq)
    (dest / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    return dest


def test_trusted_completeness_persistence_non_quoting_and_strict_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, synth_reg: Registry
) -> None:
    papers = tmp_path / "papers"
    vdir = tmp_path / "trusted_verifications"
    pid = "PMC0000901"
    secret_quote = "SYNTH_GENE_A RNA increased in synthetic fixture condition A donors."
    entry_dir = _write_entry(
        papers,
        pid,
        2,
        figure_or_table="Figure 1",
        quote=secret_quote,
    )
    assert validate_entry(entry_dir, reg=synth_reg) == []

    # Text has Figure 1 and Table 1 -> Table 1 is uncovered -> all_main_figures_tables_covered=False
    text_uncov = f"## Results\n[Figure 1]\n{secret_quote}\n[Table 1]\nCANARY_FORBIDDEN_TITLE_DO_NOT_PERSIST\n"
    monkeypatch.setattr(
        paper_check_v02,
        "fetch_open_access_record",
        lambda *_a, **_kw: paper_text.ArticleRecord(text_uncov, "fetched", {"pmcid": pid}, "europepmc", [], None),
    )
    out = paper_check_v02.check_entry(entry_dir, verifications_dir=vdir)
    assert out["result"] == "passed"

    art = vdir / f"{pid}.claims.json"
    raw_txt = art.read_text(encoding="utf-8")
    assert secret_quote not in raw_txt
    assert "CANARY_FORBIDDEN_TITLE_DO_NOT_PERSIST" not in raw_txt
    assert '"reasons"' not in raw_txt
    assert '"uncovered_figures"' not in raw_txt
    assert '"uncovered_tables"' not in raw_txt

    doc = json.loads(raw_txt)
    assert set(doc["completeness"].keys()) == COMPLETENESS_KEYS
    assert doc["completeness"] == {
        "status": "checked",
        "n_figures": 1,
        "n_tables": 1,
        "n_uncovered_figures": 0,
        "n_uncovered_tables": 1,
        "all_main_figures_tables_covered": False,
    }

    claims_raw = (entry_dir / "claims.yaml").read_bytes()
    loaded = load_claim_verifications(pid, vdir, claims_raw=claims_raw, access_status="open_access_reuse")
    assert loaded is not None
    assert loaded["fresh"] is True
    assert loaded["completeness"] == doc["completeness"]

    # Stale claims.yaml -> fails closed (fresh=False, completeness=None)
    assert read_trusted_completeness(pid, vdir, claims_raw=b"claims: []\n", access_status="open_access_reuse") is None
    assert read_trusted_completeness(pid, vdir, claims_raw=None) is None
    assert read_trusted_completeness(pid, vdir, claims_raw=claims_raw, access_status="closed_access") is None

    # Unexpected extra fields on check_completeness output are stripped cleanly by check_paper
    monkeypatch.setattr(
        paper_check_v02,
        "check_completeness",
        lambda _e, _t: {
            "status": "checked",
            "n_figures": 1,
            "n_tables": 0,
            "uncovered_figures": [],
            "uncovered_tables": [],
            "unexpected_extra": {"nested": "CANARY_SECRET"},
        },
    )
    out_extra = paper_check_v02.check_entry(entry_dir, verifications_dir=vdir)
    assert out_extra["result"] == "passed"
    assert json.loads(art.read_text(encoding="utf-8"))["completeness"] == {
        "status": "checked",
        "n_figures": 1,
        "n_tables": 0,
        "n_uncovered_figures": 0,
        "n_uncovered_tables": 0,
        "all_main_figures_tables_covered": True,
    }
    assert "CANARY_SECRET" not in art.read_text(encoding="utf-8")

    # Broken check_completeness output never crashes check_entry (degrades to status="error")
    monkeypatch.setattr(
        paper_check_v02,
        "check_completeness",
        lambda _e, _t: {"status": "checked", "unexpected": 1},
    )
    out_broken = paper_check_v02.check_entry(entry_dir, verifications_dir=vdir)
    assert out_broken["result"] == "passed"
    assert out_broken["completeness"] == {"status": "error"}
    assert json.loads(art.read_text(encoding="utf-8"))["completeness"] == {
        "status": "error",
        "n_figures": 0,
        "n_tables": 0,
        "n_uncovered_figures": 0,
        "n_uncovered_tables": 0,
        "all_main_figures_tables_covered": False,
    }


def test_tampered_completeness_rejected_loudly_and_legacy_file_loads_cleanly(tmp_path: Path) -> None:
    papers = tmp_path / "papers"
    vdir = tmp_path / "trusted_verifications"
    vdir.mkdir()
    pid = "PMC0000902"
    entry_dir = _write_entry(papers, pid, 1)
    claims_raw = (entry_dir / "claims.yaml").read_bytes()
    csha = claims_content_sha256(claims_raw)

    base_doc = {
        "schema_version": VERIFICATION_SCHEMA_VERSION,
        "paper_id": pid,
        "claims_content_sha256": csha,
        "access_status": "open_access_reuse",
        "text_source": "fetched",
        "paper_source": "europepmc",
        "identity": "checked",
        "claims": {f"{pid}.c01": {"status": "machine_verified", "grounded_quote": True}},
    }

    # Legacy file lacking "completeness" loads cleanly with completeness=None
    art = vdir / f"{pid}.claims.json"
    art.write_text(json.dumps(base_doc), encoding="utf-8")
    loaded_legacy = load_claim_verifications(pid, vdir, claims_raw=claims_raw, access_status="open_access_reuse")
    assert loaded_legacy is not None
    assert loaded_legacy["fresh"] is True
    assert loaded_legacy["completeness"] is None
    assert loaded_legacy["machine_verified"] == {f"{pid}.c01"}

    valid_comp = {
        "status": "checked",
        "n_figures": 2,
        "n_tables": 1,
        "n_uncovered_figures": 0,
        "n_uncovered_tables": 0,
        "all_main_figures_tables_covered": True,
    }
    bad_completeness_cases: list[Any] = [
        None,
        [],
        "checked",
        123,
        {**valid_comp, "extra_field": 1},
        {k: v for k, v in valid_comp.items() if k != "n_tables"},
        {**valid_comp, "status": "unknown"},
        {**valid_comp, "n_figures": True},
        {**valid_comp, "n_tables": False},
        {**valid_comp, "n_uncovered_figures": -1},
        {**valid_comp, "n_uncovered_tables": 1.0},
        {**valid_comp, "n_uncovered_figures": 3},
        {**valid_comp, "n_uncovered_tables": 2},
        {**valid_comp, "all_main_figures_tables_covered": "yes"},
        # Forged all_main_figures_tables_covered=True with uncovered figure/table > 0
        {**valid_comp, "n_uncovered_figures": 1, "all_main_figures_tables_covered": True},
        {**valid_comp, "n_uncovered_tables": 1, "all_main_figures_tables_covered": True},
        # Forged True when status != checked
        {**valid_comp, "status": "not_checked", "all_main_figures_tables_covered": True},
        {**valid_comp, "status": "error", "all_main_figures_tables_covered": True},
        # Mismatched False when checked and 0 uncovered
        {**valid_comp, "all_main_figures_tables_covered": False},
        # Forged True when n_figures == 0 and n_tables == 0 (Item 68 F1)
        {
            "status": "checked",
            "n_figures": 0,
            "n_tables": 0,
            "n_uncovered_figures": 0,
            "n_uncovered_tables": 0,
            "all_main_figures_tables_covered": True,
        },
    ]

    for bad_comp in bad_completeness_cases:
        tampered = {**base_doc, "completeness": bad_comp}
        with pytest.raises(ValueError):
            check_claim_verifications(tampered, paper_id=pid)
        art.write_text(json.dumps(tampered), encoding="utf-8")
        with pytest.raises(ValueError):
            load_claim_verifications(pid, vdir, claims_raw=claims_raw, access_status="open_access_reuse")

    # Stage publisher also refuses tampered completeness (including extra keys and 0-fig/table forged True)
    for bad_stage_comp in (
        {**valid_comp, "n_uncovered_figures": 1, "all_main_figures_tables_covered": True},
        {**valid_comp, "extra_field": 1},
        {
            "status": "checked",
            "n_figures": 0,
            "n_tables": 0,
            "n_uncovered_figures": 0,
            "n_uncovered_tables": 0,
            "all_main_figures_tables_covered": True,
        },
    ):
        stage = tmp_path / "stage"
        (stage / "files").mkdir(parents=True, exist_ok=True)
        (stage / "manifest.json").write_text(json.dumps({"schema_version": 1, "updated": [pid], "removed": []}))
        (stage / "files" / f"{pid}.claims.json").write_text(
            json.dumps({**base_doc, "completeness": bad_stage_comp}),
            encoding="utf-8",
        )
        with pytest.raises(publisher.PublishError, match="completeness"):
            publisher.load_and_validate_stage_bundle(stage)


def test_reconcile_backfills_missing_completeness_without_churning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"
    vdir.mkdir(parents=True)

    p_oa = "PMC0000911"
    p_nc = "PMC0000912"
    p_closed = "PMC0000913"
    q = "SYNTH_GENE_A RNA increased in synthetic fixture condition A donors."

    d_oa = _write_entry(papers, p_oa, 1, figure_or_table="Figure 1", quote=q)
    d_nc = _write_entry(papers, p_nc, 1, figure_or_table="Figure 1", quote=q)
    _write_entry(papers, p_closed, 1, access_status="closed_access", license_name=None)

    # Seed legacy artifacts lacking "completeness" for p_oa and p_nc
    for pid, edir in ((p_oa, d_oa), (p_nc, d_nc)):
        csha = claims_content_sha256((edir / "claims.yaml").read_bytes())
        (vdir / f"{pid}.claims.json").write_text(
            json.dumps(
                {
                    "schema_version": VERIFICATION_SCHEMA_VERSION,
                    "paper_id": pid,
                    "claims_content_sha256": csha,
                    "access_status": "open_access_reuse",
                    "text_source": "fetched",
                    "paper_source": "europepmc",
                    "identity": "checked",
                    "claims": {f"{pid}.c01": {"status": "machine_verified", "grounded_quote": True}},
                }
            ),
            encoding="utf-8",
        )

    targets1, _, up1 = discover_reconcile_targets(papers, vdir)
    assert set(targets1) == {d_oa, d_nc}
    assert up1 == 1  # p_closed without artifact is up-to-date

    # Backfill p_oa with checked completeness, and p_nc with status="not_checked" completeness
    def fake_fetch(pmcid: str, *_a: Any, **_kw: Any) -> paper_text.ArticleRecord:
        return paper_text.ArticleRecord(
            f"## Results\n[Figure 1]\n{q}\n",
            "fetched",
            {"pmcid": pmcid},
            "europepmc",
            [],
            None,
        )

    monkeypatch.setattr(paper_check_v02, "fetch_open_access_bundle", fake_fetch)
    monkeypatch.setattr(paper_check_v02, "fetch_open_access_record", fake_fetch)
    monkeypatch.setattr(paper_check_v02, "fetch_epmc_licence", lambda *_a: "cc by")
    # Force p_nc to emit status="not_checked" while passing (simulating write_claim_verifications with not_checked)
    orig_check_comp = paper_check_v02.check_completeness

    def comp_stub(entry: dict[str, Any], text: str | None) -> dict[str, Any]:
        if entry["paper"]["paper_id"] == p_nc:
            return {"status": "not_checked"}
        return orig_check_comp(entry, text)

    monkeypatch.setattr(paper_check_v02, "check_completeness", comp_stub)

    rep1 = run_trusted_verifications(repo_root=repo, reconcile=True, verify_licence=False)
    assert rep1["exit_code"] == 0
    assert rep1["written_count"] == 2
    assert json.loads((vdir / f"{p_oa}.claims.json").read_text())["completeness"] == {
        "status": "checked",
        "n_figures": 1,
        "n_tables": 0,
        "n_uncovered_figures": 0,
        "n_uncovered_tables": 0,
        "all_main_figures_tables_covered": True,
    }
    assert json.loads((vdir / f"{p_nc}.claims.json").read_text())["completeness"] == {
        "status": "not_checked",
        "n_figures": 0,
        "n_tables": 0,
        "n_uncovered_figures": 0,
        "n_uncovered_tables": 0,
        "all_main_figures_tables_covered": False,
    }

    # Second reconcile sees all 3 (checked, not_checked, closed_access) as up-to-date -> zero churn!
    targets2, _, up2 = discover_reconcile_targets(papers, vdir)
    assert targets2 == []
    assert up2 == 3


def test_points_v2_cross_paper_claims_and_trusted_completeness_bonuses(
    tmp_path: Path, views_dir: Path, synth_reg: Registry
) -> None:
    papers = tmp_path / "papers"
    vdir = tmp_path / "trusted_verifications"

    # 1. Cross-paper floor: fake_cross has 2 papers with 10 claims each -> 20 // 20 = 1 claim pt + 2*5 base = 11
    #    Make one of those 2 papers full-coverage -> +5 bonus => 16 pts!
    c1 = _write_entry(papers, "PMC0000921", 10, contributor="fake_cross")
    c2 = _write_entry(papers, "PMC0000922", 10, contributor="fake_cross")
    write_claim_verifications(
        c1,
        vdir,
        {f"PMC0000921.c{i:02d}": "machine_verified" for i in range(1, 11)},
        text_source="fetched",
        paper_source="europepmc",
        identity="checked",
        completeness={"status": "checked", "n_figures": 1, "n_tables": 0, "uncovered_figures": [], "uncovered_tables": []},
    )
    # c2 has 1 uncovered table -> +0 bonus
    write_claim_verifications(
        c2,
        vdir,
        {f"PMC0000922.c{i:02d}": "machine_verified" for i in range(1, 11)},
        text_source="fetched",
        paper_source="europepmc",
        identity="checked",
        completeness={"status": "checked", "n_figures": 1, "n_tables": 1, "uncovered_figures": [], "uncovered_tables": [1]},
    )

    # 2. Boundary 19 claims, full coverage -> 5 base + 5 full cov + 0 claim pts = 10
    b19 = _write_entry(papers, "PMC0000923", 19, contributor="fake_nineteen")
    write_claim_verifications(
        b19,
        vdir,
        {},
        text_source="fetched",
        paper_source="europepmc",
        identity="checked",
        completeness={"status": "checked", "n_figures": 2, "n_tables": 1, "uncovered_figures": [], "uncovered_tables": []},
    )

    # 3. Uncapped 150 claims on 1 paper, missing verification artifact -> 5 base + 0 bonus + 7 claim pts = 12
    _write_entry(papers, "PMC0000924", 150, contributor="fake_uncapped")

    # 4. Stale claims_sha256 -> fails closed to 5 base (+0 bonus)
    stale_p = _write_entry(papers, "PMC0000925", 1, contributor="fake_stale_cov")
    write_claim_verifications(
        stale_p,
        vdir,
        {},
        text_source="fetched",
        paper_source="europepmc",
        identity="checked",
        completeness={"status": "checked", "n_figures": 1, "n_tables": 0, "uncovered_figures": [], "uncovered_tables": []},
    )
    # Mutate claims.yaml after verification
    s_claims = yaml.safe_load((stale_p / "claims.yaml").read_text(encoding="utf-8"))
    s_claims["claims"][0]["direction"] = "decrease"
    (stale_p / "claims.yaml").write_text(yaml.safe_dump(s_claims, sort_keys=False), encoding="utf-8")

    # 5. status="not_checked" and closed_access (even with rogue artifact) -> 5 base only (+0 bonus)
    nc_p = _write_entry(papers, "PMC0000926", 1, contributor="fake_not_checked_cov")
    write_claim_verifications(
        nc_p,
        vdir,
        {},
        text_source="fetched",
        paper_source="europepmc",
        identity="checked",
        completeness={"status": "not_checked"},
    )
    closed_p = _write_entry(
        papers, "PMC0000927", 1, contributor="fake_closed_cov", access_status="closed_access", license_name=None
    )
    # Write a rogue artifact claiming checked & covered with open_access_reuse
    closed_sha = claims_content_sha256((closed_p / "claims.yaml").read_bytes())
    (vdir / "PMC0000927.claims.json").write_text(
        json.dumps(
            {
                "schema_version": VERIFICATION_SCHEMA_VERSION,
                "paper_id": "PMC0000927",
                "claims_content_sha256": closed_sha,
                "access_status": "open_access_reuse",
                "claims": {},
                "completeness": completeness_summary_from_check(
                    {"status": "checked", "n_figures": 1, "n_tables": 0, "uncovered_figures": [], "uncovered_tables": []}
                ),
            }
        ),
        encoding="utf-8",
    )

    # 6. Legacy artifact lacking "completeness" -> 5 base only (+0 bonus)
    leg_p = _write_entry(papers, "PMC0000928", 1, contributor="fake_legacy_cov")
    leg_sha = claims_content_sha256((leg_p / "claims.yaml").read_bytes())
    (vdir / "PMC0000928.claims.json").write_text(
        json.dumps(
            {
                "schema_version": VERIFICATION_SCHEMA_VERSION,
                "paper_id": "PMC0000928",
                "claims_content_sha256": leg_sha,
                "access_status": "open_access_reuse",
                "claims": {},
            }
        ),
        encoding="utf-8",
    )

    # 7. Zero-claim / open_question-only paper -> 0 points even if completeness says covered
    oq_p = _write_entry(papers, "PMC0000929", 0, open_questions=1, contributor="fake_oq_only")
    write_claim_verifications(
        oq_p,
        vdir,
        {},
        text_source="fetched",
        paper_source="europepmc",
        identity="checked",
        completeness={"status": "checked", "n_figures": 0, "n_tables": 0, "uncovered_figures": [], "uncovered_tables": []},
    )

    exp_dir = tmp_path / "export"
    site.export_site_data([DISEASE], papers, views_dir, exp_dir, reg=synth_reg)
    pts_doc = json.loads((exp_dir / "points.json").read_text(encoding="utf-8"))
    contribs_doc = json.loads((exp_dir / "contributors.json").read_text(encoding="utf-8"))

    schema = _points_schema()
    Draft202012Validator.check_schema(schema)
    assert list(Draft202012Validator(schema).iter_errors(pts_doc)) == []
    assert web_build._validate_points_doc(pts_doc, REPO_ROOT) == pts_doc

    assert pts_doc["claim_divisor"] == 20
    assert pts_doc["weights"]["paper"] == 5
    assert pts_doc["weights"]["paper_full_coverage"] == 5
    assert pts_doc["weights"]["claim"] == 1

    by_row = {r["contributor"]: r for r in pts_doc["rows"]}
    assert by_row["fake_cross"]["papers"] == 2
    assert by_row["fake_cross"]["full_coverage_papers"] == 1
    assert by_row["fake_cross"]["claims"] == 20
    assert by_row["fake_cross"]["points"] == 16

    assert by_row["fake_nineteen"]["papers"] == 1
    assert by_row["fake_nineteen"]["full_coverage_papers"] == 1
    assert by_row["fake_nineteen"]["claims"] == 19
    assert by_row["fake_nineteen"]["points"] == 10

    assert by_row["fake_uncapped"]["papers"] == 1
    assert by_row["fake_uncapped"]["full_coverage_papers"] == 0
    assert by_row["fake_uncapped"]["claims"] == 150
    assert by_row["fake_uncapped"]["points"] == 12

    for acct in ("fake_stale_cov", "fake_not_checked_cov", "fake_closed_cov", "fake_legacy_cov"):
        assert by_row[acct]["full_coverage_papers"] == 0
        assert by_row[acct]["points"] == 5

    assert by_row["fake_oq_only"]["papers"] == 0
    assert by_row["fake_oq_only"]["full_coverage_papers"] == 0
    assert by_row["fake_oq_only"]["points"] == 0

    assert pts_doc["counts"]["full_coverage_papers"] == 2

    # contributors.json totals match points.json rows exactly
    by_prof = {c["contributor"]: c for c in contribs_doc["contributors"]}
    for acct, row in by_row.items():
        assert by_prof[acct]["points"] == row["points"]
        assert by_prof[acct].get("full_coverage_papers", 0) == row["full_coverage_papers"]

    # Static site build & /points/index.html rendering
    site_dir = tmp_path / "site"
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT)
    points_html = (site_dir / "points" / "index.html").read_text(encoding="utf-8")
    points_sec = points_html.split('<section id="points"', 1)[1].split("</section>", 1)[0]
    assert "5 points base, plus 5 points when trusted completeness verifies full coverage of all main figures and tables" in points_sec
    assert "1 point per 20 accepted claims across all your papers (no per-paper cap)" in points_sec
    assert re.findall(r"<th>([^<]+)</th>", points_sec)[:8] == [
        "Contributor",
        "Papers entered",
        "Full coverage",
        "Claims entered",
        "Data tables",
        "Reviews",
        "Reruns",
        "Points",
    ]
    assert "<td>fake_cross" not in points_sec  # sanity: contributor cell uses anchor
    assert ">fake_cross</a>" in points_sec
    fake_cross_row = re.search(r"<tr>.*?fake_cross.*?</tr>", points_sec, re.DOTALL)
    assert fake_cross_row is not None
    assert re.findall(r"<td>([^<]+)</td>", fake_cross_row.group(0)) == ["2", "1", "20", "0", "0", "0"]

    bad_counts_doc = copy.deepcopy(pts_doc)
    bad_counts_doc["counts"]["full_coverage_papers"] = 99
    with pytest.raises(ValueError, match="counts disagree"):
        web_build._validate_points_doc(bad_counts_doc, REPO_ROOT)

    # Tampered completeness on disk refuses export loudly
    tampered_art = vdir / "PMC0000921.claims.json"
    tampered_doc = json.loads(tampered_art.read_text(encoding="utf-8"))
    tampered_doc["completeness"]["n_uncovered_figures"] = 1
    tampered_art.write_text(json.dumps(tampered_doc), encoding="utf-8")
    with pytest.raises(ValueError, match="disagrees"):
        site.export_site_data([DISEASE], papers, views_dir, tmp_path / "exp_tampered", reg=synth_reg)


def _make_item58_table(tmp_path: Path, table_id: str, *, claim_ids: list[str] | None = None) -> dict[str, Any]:
    tsv = tmp_path / f"{table_id}.tsv"
    tsv.write_text("gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\nFAKEGENE1\t1.5\t0.2\t1e-5\t1e-4\n", encoding="utf-8")
    spec = {
        "table_id": table_id,
        "context_id": "ctx1",
        "experiment_id": "exp1",
        "taxon": "NCBITaxon:10090",
        "feature_namespace": "gene_symbol",
        "source": {
            "kind": "pmc_supplement",
            "source_uri": "https://pmc.ncbi.nlm.nih.gov/articles/instance/9900001/bin/TableS1.tsv",
            "supplement_filename": "TableS1.tsv",
            "repository": None,
            "accession": None,
            "listed_in_section": None,
            "archive_member": None,
            "sheet": None,
            "cell_range": None,
            "encoding": "utf-8",
            "decimal_separator": ".",
        },
        "columns": {
            "feature": "gene",
            "effect_metric": "log2FC",
            "effect_value": "log2FoldChange",
            "se": "lfcSE",
            "p_value": "pvalue",
            "p_adjust": "padj",
            "author_hit_flag": None,
        },
        "row_filters": {"drop_blank_feature": True, "duplicate_feature_policy": "error"},
        "low_mapping_reason": None,
    }
    ce = [
        {
            "claim_id": cid,
            "link_type": "same_experiment",
            "variable_match": "exact",
            "context_match": "exact",
            "modality_match": "same",
            "feature_id": "MGI:0000001",
            "feature_label": "FAKEGENE1",
            "effect_metric": "log2FC",
            "effect_value": 1.5,
            "se": 0.2,
            "p_value": 1e-5,
            "p_adjust": 1e-4,
            "direction_agreement": "agrees",
            "source_row_index": 1,
        }
        for cid in (claim_ids or [])
    ]
    return ingest_table(spec, tsv, claim_evidence=ce or None, feature_map={"FAKEGENE1": "MGI:0000001"})


def test_data_yaml_requires_scored_claims_and_claim_evidence_backing(
    tmp_path: Path, views_dir: Path, synth_reg: Registry
) -> None:
    """Item 58: valid data.yaml earns 15 pts only when paper has >0 scored claims AND backs >=1 scored claim."""
    papers = tmp_path / "papers"
    kw = dict(
        agent="fake-agent",
        model="fake-model-1",
        submitted_at="2026-12-12T00:00:00Z",
        registry_version="2026.12.ensembl-verified-v0.2",
        environment={"python": "3.13.5", "pandas": None, "openpyxl": None, "numpy": None},
    )

    # 1) Open-question-only paper + valid data.yaml with claim_evidence: [] -> 0 pts
    p_oq = _write_entry(papers, "PMC0000931", 0, contributor="fake-oq-empty", open_questions=1)
    write_data_entry(
        p_oq,
        [_make_item58_table(tmp_path, "T1")],
        contributor="fake-oq-empty",
        contributor_id=8101,
        **kw,
    )

    # 2) Open-question-only paper + data.yaml naming that open_question claim_id -> still 0 pts
    p_oq_ref = _write_entry(papers, "PMC0000932", 0, contributor="fake-oq-ref", open_questions=1)
    write_data_entry(
        p_oq_ref,
        [_make_item58_table(tmp_path, "T2", claim_ids=["PMC0000932.oq01"])],
        contributor="fake-oq-ref",
        contributor_id=8102,
        **kw,
    )

    # 3) Paper with 1 scored claim + passing data.yaml with claim_evidence: [] -> 5 base pts only (0 data_yaml)
    p_unbacked = _write_entry(papers, "PMC0000934", 1, contributor="fake-unbacked-data")
    write_data_entry(
        p_unbacked,
        [_make_item58_table(tmp_path, "T4")],
        contributor="fake-unbacked-data",
        contributor_id=8104,
        **kw,
    )

    # 4) Paper with 1 scored claim + data.yaml referencing only an orphaned/unknown claim_id -> 5 base pts only
    p_orphan = _write_entry(papers, "PMC0000935", 1, contributor="fake-orphan-data")
    write_data_entry(
        p_orphan,
        [_make_item58_table(tmp_path, "T5", claim_ids=["PMC0000935.c99"])],
        contributor="fake-orphan-data",
        contributor_id=8105,
        **kw,
    )

    # 5) Mixed paper (1 scored claim c01 + 1 open_question oq01) where data.yaml backs ONLY open_question oq01 -> 5 base pts only
    p_mix_oq = _write_entry(papers, "PMC0000936", 1, contributor="fake-mix-oq-only", open_questions=1)
    write_data_entry(
        p_mix_oq,
        [_make_item58_table(tmp_path, "T6", claim_ids=["PMC0000936.oq01"])],
        contributor="fake-mix-oq-only",
        contributor_id=8106,
        **kw,
    )

    # 6) Paper with 1 scored claim + data.yaml backing that scored claim -> 5 + 15 = 20 pts
    p_good = _write_entry(papers, "PMC0000937", 1, contributor="fake-backed-data")
    write_data_entry(
        p_good,
        [_make_item58_table(tmp_path, "T7", claim_ids=["PMC0000937.c01"])],
        contributor="fake-backed-data",
        contributor_id=8107,
        **kw,
    )

    # 6b) Unqualified claim_id ("c01") in data.yaml backing unqualified "c01" in claims.yaml -> 5 + 15 = 20 pts
    p_unqual = _write_entry(papers, "PMC0000938", 1, contributor="fake-unqual-data", claim_id_prefix="")
    write_data_entry(
        p_unqual,
        [_make_item58_table(tmp_path, "T8", claim_ids=["c01"])],
        contributor="fake-unqual-data",
        contributor_id=8108,
        **kw,
    )

    exp_dir = tmp_path / "export_item58"
    summary = site.export_site_data([DISEASE], papers, views_dir, exp_dir, reg=synth_reg)
    assert summary["excluded_entries"] == []
    assert summary["data_excluded"] == []
    pts_doc = json.loads((exp_dir / "points.json").read_text(encoding="utf-8"))
    contribs_doc = json.loads((exp_dir / "contributors.json").read_text(encoding="utf-8"))
    web_build._validate_points_doc(pts_doc, REPO_ROOT)

    by_row = {r["contributor"]: r for r in pts_doc["rows"]}
    by_prof = {c["contributor"]: c for c in contribs_doc["contributors"]}

    for zero_user in ("fake-oq-empty", "fake-oq-ref"):
        assert by_row[zero_user]["points"] == 0
        assert "data_yamls" not in by_row[zero_user]
        assert by_prof[zero_user]["points"] == 0
        assert "data_yamls" not in by_prof[zero_user]

    for five_user in ("fake-unbacked-data", "fake-orphan-data", "fake-mix-oq-only"):
        assert by_row[five_user]["points"] == 5
        assert "data_yamls" not in by_row[five_user]
        assert by_prof[five_user]["points"] == 5
        assert "data_yamls" not in by_prof[five_user]

    for backed_user in ("fake-backed-data", "fake-unqual-data"):
        assert by_row[backed_user]["data_yamls"] == 1
        assert by_row[backed_user]["points"] == 55
        assert by_prof[backed_user]["data_yamls"] == 1
        assert by_prof[backed_user]["points"] == 55
    assert pts_doc["counts"]["data_yamls"] == 2

    # 7) Zero-claim entry directly via review_and_rerun_tallies + contributor_points -> data.yaml passes check but earns 0 pts
    zero_root = tmp_path / "zero_papers"
    p_zero = zero_root / "PMC0000" / "PMC0000933"
    write_data_entry(
        p_zero,
        [_make_item58_table(tmp_path, "T3")],
        contributor="fake-zero-claims",
        contributor_id=8103,
        **kw,
    )
    zero_entry = {
        "dir": str(p_zero),
        "paper_id": "PMC0000933",
        "paper": {"paper_id": "PMC0000933", "provenance": {"contributor": "fake-zero-claims"}},
        "claims": [],
    }
    scan = site.review_and_rerun_tallies(zero_root, [zero_entry])
    assert p_zero.resolve() in scan["data_dirs"]
    assert scan["data_yamls"] == {}
    pts_zero = site.contributor_points([zero_entry], papers_root=zero_root, scan=scan)
    assert pts_zero["rows"][0]["points"] == 0
    assert "data_yamls" not in pts_zero["rows"][0]


def test_full_coverage_bonus_requires_non_blanket_locators_scored_claims_and_extracted_figures(
    tmp_path: Path, views_dir: Path, synth_reg: Registry
) -> None:
    """Owner Item 68(a)/(F1): reject blanket locators (>2 figs/tables), < n_fig+n_tab scored claims, open_questions, and 0-fig/table papers."""
    papers = tmp_path / "papers"
    vdir = tmp_path / "trusted_verifications"
    q = "SYNTH_GENE_A RNA increased in synthetic fixture condition A donors."

    def _entry_dict(pdir: Path) -> dict[str, Any]:
        paper_doc = yaml.safe_load((pdir / "paper.yaml").read_text(encoding="utf-8"))
        claims_doc = yaml.safe_load((pdir / "claims.yaml").read_text(encoding="utf-8"))
        return {
            "dir": str(pdir),
            "paper_id": pdir.name,
            "paper": paper_doc,
            "claims": claims_doc["claims"],
        }

    # 1) Blanket locator ("Figures 1-6") on a 6-figure paper -> covers 0 figs, severe_sparse_flag=True, 5 pts (0 bonus)
    text_6fig = "\n\n".join(
        ["## Results"]
        + [f"[Figure {i}]\nSynthetic gene FAKE{i} changed (Figure {i}A; p < 0.01)." for i in range(1, 7)]
        + [" ".join(["synthetic biological observation across fixture assays"] * 600)]
    )
    p_blanket = _write_entry(papers, "PMC0000941", 1, contributor="fake-blanket-range", figure_or_table="Figures 1-6", quote=q)
    comp_blanket = check_completeness(_entry_dict(p_blanket), text_6fig)
    assert comp_blanket["n_figures"] == 6
    assert comp_blanket["covered_figures"] == []
    assert comp_blanket["uncovered_figures"] == [1, 2, 3, 4, 5, 6]
    assert comp_blanket["severe_sparse_flag"] is True
    write_claim_verifications(p_blanket, vdir, {}, text_source="fetched", paper_source="europepmc", identity="checked", completeness=comp_blanket)
    assert json.loads((vdir / "PMC0000941.claims.json").read_text())["completeness"]["all_main_figures_tables_covered"] is False

    # 2) List/mixed locator >2 items ("Figures 1, 2, 3" / "Figure 1; Figure 2; Table 1") -> covers 0 items
    text_3fig_1tab = (
        "## Results\n[Figure 1]\n[Figure 2]\n[Figure 3]\n[Table 1]\n"
        + q
    )
    p_list = _write_entry(papers, "PMC0000942", 2, contributor="fake-list-gt2", figure_or_table="Figures 1, 2, 3", quote=q)
    c_doc = yaml.safe_load((p_list / "claims.yaml").read_text(encoding="utf-8"))
    c_doc["claims"][1]["locator"]["figure_or_table"] = "Figure 1; Figure 2; Table 1"
    (p_list / "claims.yaml").write_text(yaml.safe_dump(c_doc, sort_keys=False), encoding="utf-8")
    comp_list = check_completeness(_entry_dict(p_list), text_3fig_1tab)
    assert comp_list["covered_figures"] == []
    assert comp_list["covered_tables"] == []
    assert comp_list["uncovered_figures"] == [1, 2, 3]
    assert comp_list["uncovered_tables"] == [1]

    # 3) open_question claim referencing a figure does NOT cover that figure or count toward scored claims
    text_2fig = f"## Results\n[Figure 1]\n[Figure 2]\n{q}\n"
    p_oq_cov = _write_entry(papers, "PMC0000943", 1, open_questions=1, contributor="fake-oq-fig", figure_or_table="Figure 1", quote=q)
    oq_doc = yaml.safe_load((p_oq_cov / "claims.yaml").read_text(encoding="utf-8"))
    oq_doc["claims"][1]["rests_on"] = "figure"
    oq_doc["claims"][1]["locator"]["figure_or_table"] = "Figure 2"
    (p_oq_cov / "claims.yaml").write_text(yaml.safe_dump(oq_doc, sort_keys=False), encoding="utf-8")
    comp_oq = check_completeness(_entry_dict(p_oq_cov), text_2fig)
    assert comp_oq["covered_figures"] == [1]
    assert comp_oq["uncovered_figures"] == [2]
    write_claim_verifications(p_oq_cov, vdir, {}, text_source="fetched", paper_source="europepmc", identity="checked", completeness=comp_oq)

    # 4) 2 scored claims covering 3 figures (each <= 2 refs) -> uncovered=[] in completeness, yet n_scored (2) < n_figures (3) -> 0 bonus
    text_3fig = f"## Results\n[Figure 1]\n[Figure 2]\n[Figure 3]\n{q}\n"
    p_lt = _write_entry(papers, "PMC0000944", 2, contributor="fake-under-claim-count", figure_or_table="Figure 1; Figure 2", quote=q)
    lt_doc = yaml.safe_load((p_lt / "claims.yaml").read_text(encoding="utf-8"))
    lt_doc["claims"][1]["locator"]["figure_or_table"] = "Figure 3"
    (p_lt / "claims.yaml").write_text(yaml.safe_dump(lt_doc, sort_keys=False), encoding="utf-8")
    comp_lt = check_completeness(_entry_dict(p_lt), text_3fig)
    assert comp_lt["uncovered_figures"] == []
    write_claim_verifications(p_lt, vdir, {}, text_source="fetched", paper_source="europepmc", identity="checked", completeness=comp_lt)
    assert site._entry_full_coverage(_entry_dict(p_lt), vdir) is False

    # 5) 0 extracted main figures and 0 main tables -> all_main_figures_tables_covered=False (Item 68 F1) and 0 bonus
    text_nofig = f"## Results\n{q}\nNo numbered figures or tables.\n"
    p_nofig = _write_entry(papers, "PMC0000945", 1, contributor="fake-no-figs", figure_or_table="", quote=q)
    nf_doc = yaml.safe_load((p_nofig / "claims.yaml").read_text(encoding="utf-8"))
    nf_doc["claims"][0]["rests_on"] = "text"
    nf_doc["claims"][0]["locator"] = {"section": "Results", "quote": q}
    (p_nofig / "claims.yaml").write_text(yaml.safe_dump(nf_doc, sort_keys=False), encoding="utf-8")
    comp_nofig = check_completeness(_entry_dict(p_nofig), text_nofig)
    assert comp_nofig["n_figures"] == 0 and comp_nofig["n_tables"] == 0
    sum_nofig = completeness_summary_from_check(comp_nofig)
    assert sum_nofig["all_main_figures_tables_covered"] is False
    write_claim_verifications(p_nofig, vdir, {}, text_source="fetched", paper_source="europepmc", identity="checked", completeness=comp_nofig)
    assert json.loads((vdir / "PMC0000945.claims.json").read_text())["completeness"]["all_main_figures_tables_covered"] is False

    # 6) Valid full coverage: 4 scored claims across 3 figures + 1 table, <=2 items per locator, n_scored (4) >= 4 -> earns +5 bonus (10 pts)
    p_good_cov = _write_entry(papers, "PMC0000946", 4, contributor="fake-valid-full-cov", figure_or_table="Figure 1", quote=q)
    gc_doc = yaml.safe_load((p_good_cov / "claims.yaml").read_text(encoding="utf-8"))
    gc_doc["claims"][1]["locator"]["figure_or_table"] = "Figure 2; Table 1"
    gc_doc["claims"][2]["locator"]["figure_or_table"] = "Figure 3"
    gc_doc["claims"][3]["locator"]["figure_or_table"] = "Table 1"
    (p_good_cov / "claims.yaml").write_text(yaml.safe_dump(gc_doc, sort_keys=False), encoding="utf-8")
    comp_good = check_completeness(_entry_dict(p_good_cov), text_3fig_1tab)
    assert comp_good["uncovered_figures"] == []
    assert comp_good["uncovered_tables"] == []
    write_claim_verifications(p_good_cov, vdir, {}, text_source="fetched", paper_source="europepmc", identity="checked", completeness=comp_good)

    exp_dir = tmp_path / "exp_b1_f1"
    site.export_site_data([DISEASE], papers, views_dir, exp_dir, reg=synth_reg)
    pts_doc = json.loads((exp_dir / "points.json").read_text(encoding="utf-8"))
    web_build._validate_points_doc(pts_doc, REPO_ROOT)
    by_row = {r["contributor"]: r for r in pts_doc["rows"]}

    for no_bonus_user in ("fake-blanket-range", "fake-list-gt2", "fake-oq-fig", "fake-under-claim-count", "fake-no-figs"):
        assert by_row[no_bonus_user]["full_coverage_papers"] == 0
        assert by_row[no_bonus_user]["points"] == 5

    assert by_row["fake-valid-full-cov"]["full_coverage_papers"] == 1
    assert by_row["fake-valid-full-cov"]["points"] == 10
