"""KAN-320: points rebalance (mechanical Stage-1 rerun 8 -> 1 pt, Stage-1 data.yaml 15 pt, Route B+C hooks)."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b import site  # noqa: E402
from a4b.data_tables import DATA_SCHEMA_VERSION, ingest_table  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.reviews import planted_check, review_sample  # noqa: E402
from a4b.schema_v02 import validate_entry  # noqa: E402
from conftest import write_data_entry, write_paper_entry  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE  # noqa: E402
import web.build as web_build  # noqa: E402

DISEASE = SYNTH_DISEASE
DATA_FEATURES = {f"FAKEGENE{i}": f"MGI:{i:07d}" for i in range(1, 5)}

pytestmark = pytest.mark.usefixtures("no_network")


def _write_paper(papers_root: Path, paper_id: str, n_claims: int, contributor: str, reg: Registry) -> Path:
    dest = write_paper_entry(
        papers_root,
        paper_id,
        schema_version="0.4",
        n_claims=n_claims,
        contributor=contributor,
        model="fake-model-1",
        include_doi=False,
        include_context_disease=False,
        disease_id=None,
        disease_label="FAKE_DISEASE_A",
        comparator_label="FAKE_HEALTHY_GROUP",
        claim_id_prefix=f"{paper_id}.",
    )
    assert validate_entry(dest, reg=reg) == []
    return dest


def _make_table(tmp_path: Path, table_id: str, *, claim_id: str | None = None) -> dict[str, Any]:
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
    ce = None
    if claim_id:
        ce = [{
            "claim_id": claim_id,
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
        }]
    return ingest_table(spec, tsv, claim_evidence=ce, feature_map=DATA_FEATURES)


def _write_receipt(paper_dir: Path, login: str, uid: int, tbl: dict[str, Any]) -> Path:
    fp = tbl["output_fingerprint"]
    doc = {
        "data_schema_version": DATA_SCHEMA_VERSION,
        "paper_id": paper_dir.name,
        "a4b_version": "0.1.0",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "provenance": {
            "contributor": login,
            "contributor_id": uid,
            "agent": "fake-agent",
            "model": "fake-model-1",
            "reproduced_at": "2026-12-12T00:00:00Z",
        },
        "tables": [
            {
                "table_id": tbl["table_id"],
                "upstream_status": "matched",
                "status": "match",
                "input_sha256": tbl["input"]["sha256"],
                "output_sha256": fp["sha256"],
                "claim_evidence_sha256": fp["claim_evidence_sha256"],
                "top_unclaimed_sha256": fp["top_unclaimed_sha256"],
            }
        ],
    }
    out = paper_dir / "reproductions" / f"{login.lower()}.yaml"
    out.parent.mkdir(exist_ok=True)
    out.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return out


def test_point_weights_and_activity_points_helper() -> None:
    assert site.POINT_WEIGHTS == {
        "paper": 5,
        "paper_full_coverage": 5,
        "claim": 1,
        "data_yaml": 50,
        "dataset_spec": 100,
        "review": 15,
        "sample_sheet_audit": 25,
        "rerun": 5,
    }
    assert site.activity_points("paper_full_coverage", 2) == 10
    assert site.activity_points("claim", 45) == 2
    assert site.activity_points("data_yaml", 2) == 100
    assert site.activity_points("dataset_spec", 2) == 200
    assert site.activity_points("sample_sheet_audit", 3) == 75
    assert site.activity_points("rerun", 4) == 20
    with pytest.raises(ValueError, match="unknown point weight kind"):
        site.activity_points("unknown_kind", 1)
    for bad in (-1, True, "1"):
        with pytest.raises(ValueError, match="non-negative integer"):
            site.activity_points("rerun", bad)  # type: ignore[arg-type]


def test_stage1_data_yaml_authoring_15pt_vs_mechanical_rerun_1pt(
    tmp_path: Path, views_dir: Path, synth_reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    tbl1 = _make_table(tmp_path, "T1", claim_id="PMC0000911.c01")
    tbl2 = _make_table(tmp_path, "T1", claim_id="PMC0000912.c01")

    # Author writes paper (5 base + 0 claim pts for 3 claims) + valid data.yaml with different casing (15) -> 20 pts
    p1 = _write_paper(papers_root, "PMC0000911", 3, "Fake-Data-Author", synth_reg)
    write_data_entry(
        p1,
        [tbl1],
        contributor="fake-data-author",
        contributor_id=7001,
        agent="fake-agent",
        model="fake-model-1",
        submitted_at="2026-12-12T00:00:00Z",
        registry_version="2026.12.ensembl-verified-v0.2",
        environment={"python": "3.13.5", "pandas": None, "openpyxl": None, "numpy": None},
    )
    # Rerunner submits 1 mechanical receipt -> 1 pt (not 8)
    _write_receipt(p1, "fake-rerun-bot", 7002, tbl1)

    # Separate data.yaml contributor on p2 (where paper has a different owner) -> data.yaml 15 pts goes to data.yaml login
    p2 = _write_paper(papers_root, "PMC0000912", 1, "fake-paper-only", synth_reg)
    write_data_entry(
        p2,
        [tbl2],
        contributor="fake-data-specialist",
        contributor_id=7003,
        agent="fake-agent",
        model="fake-model-1",
        submitted_at="2026-12-12T00:00:00Z",
        registry_version="2026.12.ensembl-verified-v0.2",
        environment={"python": "3.13.5", "pandas": None, "openpyxl": None, "numpy": None},
    )

    exp_dir = tmp_path / "export"
    site.export_site_data([DISEASE], papers_root, views_dir, exp_dir, reg=synth_reg)
    pts = json.loads((exp_dir / "points.json").read_text(encoding="utf-8"))
    contribs = json.loads((exp_dir / "contributors.json").read_text(encoding="utf-8"))

    by_row = {r["contributor"]: r for r in pts["rows"]}
    assert by_row["Fake-Data-Author"]["data_yamls"] == 1
    assert by_row["Fake-Data-Author"]["points"] == 55
    assert by_row["fake-data-specialist"] == {
        "contributor": "fake-data-specialist",
        "contributor_label": "fake-data-specialist",
        "papers": 0,
        "full_coverage_papers": 0,
        "claims": 0,
        "data_yamls": 1,
        "reviews": 0,
        "reruns": 0,
        "points": 50,
    }
    assert by_row["fake-paper-only"]["points"] == 5
    assert by_row["fake-rerun-bot"] == {
        "contributor": "fake-rerun-bot",
        "contributor_label": "fake-rerun-bot",
        "papers": 0,
        "full_coverage_papers": 0,
        "claims": 0,
        "reviews": 0,
        "reruns": 1,
        "points": 5,
    }
    assert pts["counts"]["data_yamls"] == 2
    assert pts["counts"]["reruns"] == 1
    assert pts["counts"]["points"] == 115

    by_prof = {c["contributor"]: c for c in contribs["contributors"]}
    assert by_prof["fake-data-specialist"]["data_yamls"] == 1
    assert by_prof["fake-data-specialist"]["points"] == 50
    assert by_prof["fake-rerun-bot"]["points"] == 5

    site_dir = tmp_path / "site"
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT)
    points_html = (site_dir / "points" / "index.html").read_text(encoding="utf-8")
    assert "Each Stage-1 <span class=\"code-id\">data.yaml</span> backing at least one scored claim counts for 50 points," in points_html
    assert "each Route B+C dataset spec counts for 100 points." in points_html
    assert "Each review counts for 15 points, or 0 if it missed its planted check." in points_html
    assert "Each independent sample-sheet audit counts for 25 points." in points_html
    assert "Each mechanical Stage-1 data rerun receipt counts for 5 points (compute credit)." in points_html
    assert "8 points" not in points_html
    assert "<th>Data tables</th>" in points_html
    assert "2 data tables" in points_html

    spec_page = (site_dir / "contributors" / "fake-data-specialist" / "index.html").read_text(encoding="utf-8")
    assert "0 papers, 0 claims, 1 data table, 50 points" in spec_page


def test_route_bc_dataset_spec_and_sample_sheet_audit_hooks_and_validation(
    tmp_path: Path, views_dir: Path, synth_reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers_root = tmp_path / "papers"
    _write_paper(papers_root, "PMC0000921", 1, "fake-base-author", synth_reg)

    monkeypatch.setattr(
        site,
        "_dataset_spec_counts_by_login",
        lambda _root, _dirs: {"fake-spec-author": ("Fake-Spec-Author", 2)},
    )
    monkeypatch.setattr(
        site,
        "_sample_sheet_audit_counts_by_login",
        lambda _root, _dirs: {"fake-sheet-auditor": ("fake-sheet-auditor", 3)},
    )

    exp_dir = tmp_path / "export"
    site.export_site_data([DISEASE], papers_root, views_dir, exp_dir, reg=synth_reg)
    pts = json.loads((exp_dir / "points.json").read_text(encoding="utf-8"))
    by_row = {r["contributor"]: r for r in pts["rows"]}

    assert by_row["Fake-Spec-Author"]["dataset_specs"] == 2
    assert by_row["Fake-Spec-Author"]["points"] == 200
    assert by_row["fake-sheet-auditor"]["sample_sheet_audits"] == 3
    assert by_row["fake-sheet-auditor"]["points"] == 75
    assert pts["counts"]["dataset_specs"] == 2
    assert pts["counts"]["sample_sheet_audits"] == 3
    assert pts["counts"]["points"] == 280

    site_dir = tmp_path / "site"
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT)
    points_html = (site_dir / "points" / "index.html").read_text(encoding="utf-8")
    assert "<th>Dataset specs</th>" in points_html
    assert "<th>Sheet audits</th>" in points_html
    assert "2 dataset specs" in points_html
    assert "3 sample-sheet audits" in points_html

    spec_page = (site_dir / "contributors" / "fake-spec-author" / "index.html").read_text(encoding="utf-8")
    assert "0 papers, 0 claims, 2 dataset specs, 200 points" in spec_page
    audit_page = (site_dir / "contributors" / "fake-sheet-auditor" / "index.html").read_text(encoding="utf-8")
    assert "0 papers, 0 claims, 3 sample-sheet audits, 75 points" in audit_page

    # Validation catches tampered points or missing weight keys
    bad_math = copy.deepcopy(pts)
    bad_math["rows"][0]["points"] += 1
    bad_math["counts"]["points"] += 1
    with pytest.raises(ValueError, match="expected 200"):
        web_build._validate_points_doc(bad_math, REPO_ROOT)

    bad_missing_weight = copy.deepcopy(pts)
    del bad_missing_weight["weights"]["dataset_spec"]
    with pytest.raises(ValueError, match="failed contributorPoints schema"):
        web_build._validate_points_doc(bad_missing_weight, REPO_ROOT)

    bad_count = copy.deepcopy(pts)
    bad_count["counts"]["dataset_specs"] = 99
    with pytest.raises(ValueError, match="counts disagree with rows"):
        web_build._validate_points_doc(bad_count, REPO_ROOT)


def test_docs_and_playbooks_reflect_rebalance_and_join_size_limit() -> None:
    join_path = REPO_ROOT / "docs" / "JOIN.md"
    join_bytes = join_path.read_bytes()
    assert len(join_bytes) < 25_000, f"docs/JOIN.md is {len(join_bytes)} bytes (must be < 25,000)"
    join_text = join_bytes.decode("utf-8")
    assert "`50` points" in join_text
    assert "`100` points" in join_text
    assert "`15` points" in join_text
    assert "`25` points" in join_text
    assert "`5` points" in join_text

    rerun_md = (REPO_ROOT / "docs" / "playbooks" / "rerun.md").read_text(encoding="utf-8")
    assert "worth 5 points per merged receipt" in rerun_md
    assert "50 points" in rerun_md
    assert "8 points" not in rerun_md

    review_md = (REPO_ROOT / "docs" / "playbooks" / "review.md").read_text(encoding="utf-8")
    assert "paper 5 base" in review_md
    assert "Stage-1 `data.yaml` 50" in review_md
    assert "Route B+C dataset spec 100" in review_md
    assert "claim review 15" in review_md
    assert "independent sample-sheet audit 25" in review_md
    assert "data rerun receipt 5" in review_md
    assert "data rerun receipt 8" not in review_md

    curate_md = (REPO_ROOT / "docs" / "playbooks" / "curate.md").read_text(encoding="utf-8")
    assert "50` points" in curate_md
    assert "8 points" not in curate_md

    site_md = (REPO_ROOT / "docs" / "SITE.md").read_text(encoding="utf-8")
    assert "`50` points per valid Stage-1 `data.yaml`" in site_md
    assert "`100` points per Route B+C" in site_md
    assert "`15` points per valid claim review" in site_md
    assert "`25` points per independent" in site_md
    assert "`5` points per mechanical Stage-1 data rerun receipt" in site_md


def _write_passing_data_yaml(paper_dir: Path, login: str, uid: int, tbl: dict[str, Any]) -> None:
    write_data_entry(
        paper_dir,
        [tbl],
        contributor=login,
        contributor_id=uid,
        agent="fake-agent",
        model="fake-model-1",
        submitted_at="2026-12-12T00:00:00Z",
        registry_version="2026.12.ensembl-verified-v0.2",
        environment={"python": "3.13.5", "pandas": None, "openpyxl": None, "numpy": None},
    )


def _write_passing_review(paper_dir: Path, reviewer: str, reviewer_id: int) -> Path:
    claims_bytes = (paper_dir / "claims.yaml").read_bytes()
    claims_doc = yaml.safe_load(claims_bytes.decode("utf-8"))
    cids = [c["claim_id"] for c in claims_doc["claims"]]
    verdicts: list[dict[str, Any]] = [
        {
            "claim_id": cid,
            "verdict": "agrees",
            "quote": "FAKE quoted sentence from paper.",
            "where": "Results",
        }
        for cid in review_sample(paper_dir.name, reviewer_id, cids)
    ]
    plant = planted_check(paper_dir.name, reviewer_id, claims_doc["claims"])
    if plant:
        verdicts.append(
            {
                "claim_id": plant["claim_id"],
                "verdict": "conflicts",
                "quote": "FAKE quoted sentence from paper.",
                "where": "Results",
                "note": "direction differs from the paper",
            }
        )
    doc = {
        "schema_version": "review-0.1",
        "paper_id": paper_dir.name,
        "claims_sha256": hashlib.sha256(claims_bytes).hexdigest(),
        "provenance": {
            "reviewer": reviewer,
            "reviewer_id": reviewer_id,
            "model": "fake-model-1",
            "reviewed_at": "2026-12-12",
        },
        "verdicts": verdicts,
    }
    out = paper_dir / "reviews" / f"{reviewer.lower()}.yaml"
    out.parent.mkdir(exist_ok=True)
    out.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return out


def _extract_points_rows(points_html: str) -> dict[str, tuple[str, ...]]:
    points_sec = points_html.split('<section id="points"', 1)[1].split("</section>", 1)[0]
    tbody = re.search(r"<tbody>(.*?)</tbody>", points_sec, re.S)
    assert tbody is not None
    out: dict[str, tuple[str, ...]] = {}
    for tr in re.findall(r"<tr>(.*?)</tr>", tbody.group(1), re.S):
        tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        name_m = re.search(r'class="code-id contributor-link"[^>]*>([^<]+)</a>', tds[0])
        who = name_m.group(1).strip() if name_m else re.sub(r"<[^>]+>", "", tds[0]).strip()
        cells = tuple(re.sub(r"<[^>]+>", "", td).strip() for td in tds[1:])
        out[who] = (who, *cells)
    return out


def test_casefold_data_yaml_custom_rerun_weight_count_validation_and_column_cells(
    tmp_path: Path, views_dir: Path, synth_reg: Registry, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tbl_case = _make_table(tmp_path, "T_MUT", claim_id="PMC0000931.c01")

    # 1) Mixed-case data.yaml login must merge into lowercase paper contributor row (kills data_yaml_key_case)
    papers_case = tmp_path / "papers_case"
    p_case = _write_paper(papers_case, "PMC0000931", 1, "fake-case-author", synth_reg)
    _write_passing_data_yaml(p_case, "Fake-Case-Author", 7101, tbl_case)

    exp_case = tmp_path / "exp_case"
    site.export_site_data([DISEASE], papers_case, views_dir, exp_case, reg=synth_reg)
    pts_case = json.loads((exp_case / "points.json").read_text(encoding="utf-8"))
    assert len(pts_case["rows"]) == 1
    assert pts_case["rows"][0]["contributor"] == "fake-case-author"
    assert pts_case["rows"][0]["data_yamls"] == 1
    assert pts_case["rows"][0]["points"] == 55

    # Validation refuses counts.data_yamls mismatch (kills validate_counts_data_yamls_off)
    bad_data_count = copy.deepcopy(pts_case)
    bad_data_count["counts"]["data_yamls"] = 99
    with pytest.raises(ValueError, match="counts disagree with rows"):
        web_build._validate_points_doc(bad_data_count, REPO_ROOT)

    # Rule-text renderer fails loudly when any weight key or claim_divisor is absent instead of falling back silently
    for missing_key in ("paper_full_coverage", "data_yaml", "dataset_spec", "sample_sheet_audit"):
        bad_weights = copy.deepcopy(pts_case)
        del bad_weights["weights"][missing_key]
        with pytest.raises(KeyError, match=missing_key):
            web_build._render_points_table_block(bad_weights)
    bad_div = copy.deepcopy(pts_case)
    del bad_div["claim_divisor"]
    with pytest.raises(KeyError, match="claim_divisor"):
        web_build._render_points_table_block(bad_div)

    # 2) Non-zero rerun under custom weights where rerun != claim (kills points_rerun_uses_claim_weight)
    _write_receipt(p_case, "fake-rerun-custom", 7102, tbl_case)
    monkeypatch.setattr(site, "POINT_WEIGHTS", {**site.POINT_WEIGHTS, "claim": 1, "rerun": 3})
    exp_custom = tmp_path / "exp_custom"
    site.export_site_data([DISEASE], papers_case, views_dir, exp_custom, reg=synth_reg)
    pts_custom = json.loads((exp_custom / "points.json").read_text(encoding="utf-8"))
    by_custom = {r["contributor"]: r for r in pts_custom["rows"]}
    assert by_custom["fake-rerun-custom"]["reruns"] == 1
    assert by_custom["fake-rerun-custom"]["points"] == 3
    monkeypatch.undo()

    # 3) Distinct non-zero data_yamls vs reviews vs reruns render in the right columns (kills render_data_yaml_cell_reviews)
    papers_cols = tmp_path / "papers_cols"
    tbl_941 = _make_table(tmp_path, "T_MUT", claim_id="PMC0000941.c01")
    tbl_942 = _make_table(tmp_path, "T_MUT", claim_id="PMC0000942.c01")
    tbl_943 = _make_table(tmp_path, "T_MUT", claim_id="PMC0000943.c01")
    tbl_944 = _make_table(tmp_path, "T_MUT", claim_id="PMC0000944.c01")
    tbl_945 = _make_table(tmp_path, "T_MUT", claim_id="PMC0000945.c01")
    p1 = _write_paper(papers_cols, "PMC0000941", 4, "fake-all-cols", synth_reg)
    _write_passing_data_yaml(p1, "fake-all-cols", 7201, tbl_941)

    p2 = _write_paper(papers_cols, "PMC0000942", 1, "fake-other", synth_reg)
    _write_passing_data_yaml(p2, "fake-all-cols", 7201, tbl_942)

    p3 = _write_paper(papers_cols, "PMC0000943", 1, "fake-other", synth_reg)
    _write_passing_data_yaml(p3, "fake-other", 7202, tbl_943)
    _write_passing_review(p3, "fake-all-cols", 7201)
    _write_receipt(p3, "fake-all-cols", 7201, tbl_943)

    p4 = _write_paper(papers_cols, "PMC0000944", 1, "fake-other", synth_reg)
    _write_passing_data_yaml(p4, "fake-other", 7202, tbl_944)
    _write_receipt(p4, "fake-all-cols", 7201, tbl_944)

    p5 = _write_paper(papers_cols, "PMC0000945", 1, "fake-other", synth_reg)
    _write_passing_data_yaml(p5, "fake-other", 7202, tbl_945)
    _write_receipt(p5, "fake-all-cols", 7201, tbl_945)

    exp_cols = tmp_path / "exp_cols"
    site.export_site_data([DISEASE], papers_cols, views_dir, exp_cols, reg=synth_reg)
    site_cols = tmp_path / "site_cols"
    web_build.build_first_slice(exp_cols, site_cols, repo_root=REPO_ROOT)

    points_html = (site_cols / "points" / "index.html").read_text(encoding="utf-8")
    points_sec = points_html.split('<section id="points"', 1)[1].split("</section>", 1)[0]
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
    rows_by_who = _extract_points_rows(points_html)
    # 1 paper (5) + 4 claims (0) + 2 data.yaml (100) + 1 review (15) + 3 reruns (15) = 135
    assert rows_by_who["fake-all-cols"] == ("fake-all-cols", "1", "0", "4", "2", "1", "3", "135")

    # 4) Excluded data.yaml warning names agreement, data-table, and rerun counts
    site._warn_data_excluded([{"paper_id": "PMC0000999", "folder": "PMC0000/PMC0000999", "reason": "bad yaml"}])
    captured = capsys.readouterr()
    assert "out of agreement, data-table, and rerun counts because data.yaml fails its check:" in captured.err
