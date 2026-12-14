"""KAN-112: partial author summary tables (no effect_value) and Stage-1 compiler/disease_view integration."""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path
import shutil
import sqlite3
import sys
from typing import Any

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from a4b.claim_identity import summarize_recomputed_support  # noqa: E402
from a4b.compiler import compile_map, render_question_view  # noqa: E402
from a4b.data_tables import (  # noqa: E402
    DATA_SCHEMA_VERSION,
    DataTableError,
    canonical_json_sha256,
    check_data_entry,
    epmc_supplement_uri,
    ingest_table,
    recompute_data_dir,
    reproduce_data_entry,
    stage1_tables_and_observations_for_dirs,
)
from a4b.disease_view import disease_view, render_disease_view  # noqa: E402
from a4b.imports import load_licence_table  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.site import _check_view  # noqa: E402
from conftest import build_data_doc, write_data_entry, write_paper_entry  # noqa: E402
from ot_synth_fixture import (  # noqa: E402
    HUMAN,
    SYNTH_DISEASE,
    SYNTH_GENE_A,
    SYNTH_GENE_B,
    SYNTH_GENE_C,
    SYNTH_GENE_D,
    SYNTH_GENE_E,
    patch_registry_load,
)

pytestmark = pytest.mark.usefixtures("no_network")

SYNTH_FEATURE_MAP = {
    "SYNTH_GENE_A": SYNTH_GENE_A,
    "SYNTH_GENE_B": SYNTH_GENE_B,
    "SYNTH_GENE_C": SYNTH_GENE_C,
    "SYNTH_GENE_D": SYNTH_GENE_D,
    "SYNTH_GENE_E": SYNTH_GENE_E,
    **{f"GENE{i}": f"ENSG9990000{i:04d}" for i in range(1, 20)},
}


def _partial_spec(
    *,
    table_id: str = "TableS1_Partial",
    columns: dict[str, Any],
    duplicate_feature_policy: str = "error",
) -> dict[str, Any]:
    return {
        "table_id": table_id,
        "context_id": "ctx1",
        "experiment_id": "exp1",
        "taxon": HUMAN,
        "feature_namespace": "gene_symbol",
        "source": {
            "kind": "pmc_supplement",
            "source_uri": "https://pmc.ncbi.nlm.nih.gov/articles/instance/9900129/bin/TableS1.tsv",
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
        "columns": columns,
        "row_filters": {
            "drop_blank_feature": True,
            "duplicate_feature_policy": duplicate_feature_policy,
        },
        "low_mapping_reason": None,
    }


def _setup_mini_repo(tmp_path: Path, *, include_data_schema: bool = True) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "pyproject.toml").write_text("[project]\nname = 'a4b'\n", encoding="utf-8")
    shutil.copytree(REPO_ROOT / "registry", repo / "registry")
    for rel in ("schema/v0.1", "schema/v0.2", "schema/v0.3", "schema/v0.4"):
        if (REPO_ROOT / rel).is_dir():
            shutil.copytree(REPO_ROOT / rel, repo / rel)
    if include_data_schema:
        shutil.copytree(REPO_ROOT / "schema" / "data_v0.1", repo / "schema" / "data_v0.1")
    (repo / "papers").mkdir(exist_ok=True)
    (repo / "datasets").mkdir(exist_ok=True)
    return repo


def _write_synth_vectors(
    vdir: Path,
    contrast_id: str,
    rows: list[dict[str, Any]],
) -> None:
    cdir = vdir / contrast_id.split(".", 1)[0]
    cdir.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(rows)
    pq.write_table(pa.Table.from_pandas(df, preserve_index=False), cdir / f"{contrast_id}.parquet")
    receipt = {
        "dataset_id": contrast_id.split(".", 1)[0],
        "soft_flags": [],
        "vector_files": [f"{contrast_id}.parquet"],
    }
    (cdir / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. Partial author summary tables in data.schema.json + data_tables.py
# ---------------------------------------------------------------------------


def test_z_score_only_ingest_check_and_reproduce(tmp_path: Path) -> None:
    tsv_path = tmp_path / "z_only.tsv"
    tsv_path.write_text(
        "gene\tz\n"
        "GENE1\t4.5\n"
        "GENE2\t-5.2\n"
        "GENE3\t1.1\n"
        "GENE4\t3.9\n",
        encoding="utf-8",
    )
    spec = _partial_spec(
        table_id="TableS1_Z",
        columns={"feature": "gene", "z_score": "z"},
    )
    claim_ev = [{
        "claim_id": "PMC9900129.c01",
        "link_type": "same_experiment",
        "variable_match": "exact",
        "context_match": "exact",
        "modality_match": "same",
        "feature_id": SYNTH_FEATURE_MAP["GENE1"],
        "feature_label": "GENE1",
        "effect_metric": None,
        "effect_value": None,
        "se": None,
        "p_value": None,
        "p_adjust": None,
        "z_score": 4.5,
        "direction_agreement": "agrees",
        "source_row_index": 1,
    }]
    tbl = ingest_table(spec, tsv_path, claim_evidence=claim_ev, feature_map=SYNTH_FEATURE_MAP)
    assert tbl["columns"]["effect_value"] is None
    assert tbl["columns"]["effect_metric"] is None
    assert tbl["columns"]["z_score"] == "z"
    assert tbl["claim_evidence"][0]["effect_value"] is None
    assert tbl["claim_evidence"][0]["z_score"] == 4.5

    # GENE2 (|-5.2|) and GENE4 (3.9) pass two-sided p <= 0.001; GENE3 (1.1) is filtered; GENE1 is claimed.
    tu = tbl["top_unclaimed"]
    assert [r["feature_label"] for r in tu] == ["GENE2", "GENE4"]
    assert [r["effect_value"] for r in tu] == [None, None]
    assert [r["z_score"] for r in tu] == [-5.2, 3.9]

    pdir = tmp_path / "PMC9900129"
    write_data_entry(pdir, [tbl], paper_id="PMC9900129", contributor="alice-contrib", contributor_id=1001)
    res = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert res["passed"], res["errors"]

    receipt, rpath = reproduce_data_entry(
        pdir,
        contributor="bob-repro",
        contributor_id=2002,
        table_files={"TableS1_Z": tsv_path},
        feature_map=SYNTH_FEATURE_MAP,
        repo_root=REPO_ROOT,
    )
    assert rpath is not None and rpath.is_file()
    assert receipt["tables"][0]["status"] == "match"


def test_z_score_duplicate_keep_lowest_p_uses_abs_z_without_crashing(tmp_path: Path) -> None:
    tsv_path = tmp_path / "z_dup.tsv"
    tsv_path.write_text(
        "gene\tz\n"
        "GENE1\t2.1\n"
        "GENE1\t-4.8\n",
        encoding="utf-8",
    )
    spec = _partial_spec(
        columns={"feature": "gene", "z_score": "z"},
        duplicate_feature_policy="keep_lowest_p",
    )
    tbl = ingest_table(spec, tsv_path, feature_map=SYNTH_FEATURE_MAP)
    assert tbl["output_fingerprint"]["emitted_rows"] == 1
    assert tbl["exclusions_summary"]["by_reason"]["duplicate_feature"] == 1
    assert tbl["top_unclaimed"][0]["z_score"] == -4.8


def test_p_only_and_padj_only_emission_ranking_and_unsigned_direction_safety(tmp_path: Path) -> None:
    tsv_path = tmp_path / "p_only.tsv"
    tsv_path.write_text(
        "gene\tpval\n"
        "GENE1\t1e-5\n"
        "GENE2\t0.0\n"
        "GENE3\t0.02\n"
        "GENE4\t5e-4\n",
        encoding="utf-8",
    )
    spec = _partial_spec(
        table_id="TableS1_P",
        columns={"feature": "gene", "p_value": "pval"},
    )
    # Unsigned p-only summary allows not_comparable
    ce_safe = [{
        "claim_id": "PMC9900129.c01",
        "link_type": "same_experiment",
        "variable_match": "exact",
        "context_match": "exact",
        "modality_match": "same",
        "feature_id": SYNTH_FEATURE_MAP["GENE1"],
        "feature_label": "GENE1",
        "effect_metric": None,
        "effect_value": None,
        "se": None,
        "p_value": 1e-5,
        "p_adjust": None,
        "direction_agreement": "not_comparable",
        "source_row_index": 1,
    }]
    tbl = ingest_table(spec, tsv_path, claim_evidence=ce_safe, feature_map=SYNTH_FEATURE_MAP)
    assert tbl["columns"]["effect_value"] is None
    assert tbl["columns"]["p_value"] == "pval"
    # GENE2 (p=0.0) ranks first, then GENE4 (5e-4); GENE3 (0.02 > 0.001) dropped; GENE1 claimed.
    assert [r["feature_label"] for r in tbl["top_unclaimed"]] == ["GENE2", "GENE4"]
    assert all(r["effect_value"] is None for r in tbl["top_unclaimed"])

    pdir = tmp_path / "PMC9900129"
    write_data_entry(pdir, [tbl], paper_id="PMC9900129")
    res = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert res["passed"], res["errors"]

    # Unsigned p-only summary MUST NOT fabricate directional agrees/disagrees
    for bad_da in ("agrees", "disagrees"):
        ce_bad = [{**ce_safe[0], "direction_agreement": bad_da}]
        with pytest.raises(DataTableError, match="unsigned author summary"):
            ingest_table(spec, tsv_path, claim_evidence=ce_bad, feature_map=SYNTH_FEATURE_MAP)

        bad_tbl = ingest_table(spec, tsv_path, claim_evidence=copy.deepcopy(ce_safe), feature_map=SYNTH_FEATURE_MAP)
        bad_tbl["claim_evidence"][0]["direction_agreement"] = bad_da
        bad_tbl["output_fingerprint"]["claim_evidence_sha256"] = canonical_json_sha256(bad_tbl["claim_evidence"])
        write_data_entry(pdir, [bad_tbl], paper_id="PMC9900129")
        res_bad = check_data_entry(pdir, repo_root=REPO_ROOT)
        assert not res_bad["passed"]
        assert any("unsigned author summary" in e for e in res_bad["errors"])

    # Adjusted-p-only summary (p_adjust <= 0.05 threshold)
    padj_tsv = tmp_path / "padj_only.tsv"
    padj_tsv.write_text("gene\tfdr\nGENE1\t0.01\nGENE2\t0.20\n", encoding="utf-8")
    padj_spec = _partial_spec(table_id="TableS1_Padj", columns={"feature": "gene", "p_adjust": "fdr"})
    padj_tbl = ingest_table(padj_spec, padj_tsv, feature_map=SYNTH_FEATURE_MAP)
    assert [r["feature_label"] for r in padj_tbl["top_unclaimed"]] == ["GENE1"]
    assert padj_tbl["top_unclaimed"][0]["effect_value"] is None


def test_stat_value_signed_vs_unsigned_and_column_validation_rejections(tmp_path: Path) -> None:
    tsv_path = tmp_path / "stats.tsv"
    tsv_path.write_text("gene\tstat\tpval\nGENE1\t-3.5\t0.0005\nGENE2\t4.2\t0.0001\n", encoding="utf-8")

    # Signed stat_value (t_stat) allows directional agreement
    signed_spec = _partial_spec(
        columns={"feature": "gene", "stat_value": "stat", "stat_metric": "t_stat", "p_value": "pval"},
    )
    ce_signed = [{
        "claim_id": "PMC9900129.c01",
        "link_type": "same_experiment",
        "variable_match": "exact",
        "context_match": "exact",
        "modality_match": "same",
        "feature_id": SYNTH_FEATURE_MAP["GENE1"],
        "feature_label": "GENE1",
        "effect_metric": None,
        "effect_value": None,
        "se": None,
        "p_value": 0.0005,
        "p_adjust": None,
        "stat_value": -3.5,
        "stat_metric": "t_stat",
        "direction_agreement": "agrees",
        "source_row_index": 1,
    }]
    tbl_signed = ingest_table(signed_spec, tsv_path, claim_evidence=ce_signed, feature_map=SYNTH_FEATURE_MAP)
    pdir = tmp_path / "PMC9900129"
    write_data_entry(pdir, [tbl_signed], paper_id="PMC9900129")
    assert check_data_entry(pdir, repo_root=REPO_ROOT)["passed"]

    # Unsigned stat_metric (chi2): negative values are excluded, and directional agrees is rejected
    chi2_spec = _partial_spec(
        columns={"feature": "gene", "stat_value": "stat", "stat_metric": "chi2", "p_value": "pval"},
    )
    tbl_chi2 = ingest_table(chi2_spec, tsv_path, feature_map=SYNTH_FEATURE_MAP)
    assert tbl_chi2["exclusions_summary"]["by_reason"]["non_finite_effect"] == 1
    assert [r["feature_label"] for r in tbl_chi2["top_unclaimed"]] == ["GENE2"]
    with pytest.raises(DataTableError, match="unsigned author summary"):
        ingest_table(
            chi2_spec,
            tsv_path,
            claim_evidence=[{**ce_signed[0], "stat_value": 4.2, "stat_metric": "chi2", "feature_id": SYNTH_FEATURE_MAP["GENE2"], "feature_label": "GENE2", "source_row_index": 2}],
            feature_map=SYNTH_FEATURE_MAP,
        )

    # Reject columns with neither effect_value nor any quantitative stat/p column
    for bad_cols in (
        {"feature": "gene"},
        {"feature": "gene", "effect_value": None, "p_value": None, "p_adjust": None},
        {"feature": "gene", "se": "stat"},
        {"feature": "gene", "author_hit_flag": "stat"},
        {"feature": "gene", "effect_value": "stat", "effect_metric": None},
        {"feature": "gene", "z_score": "stat", "stat_value": "stat"},
    ):
        with pytest.raises(DataTableError):
            ingest_table(_partial_spec(columns=bad_cols), tsv_path, feature_map=SYNTH_FEATURE_MAP)

    # check_data_entry also rejects schema-invalid columns with no effect and no stat column
    doc = build_data_doc([tbl_chi2], paper_id="PMC9900129")
    doc["tables"][0]["columns"] = {
        "feature": "gene",
        "effect_metric": None,
        "effect_value": None,
        "se": None,
        "p_value": None,
        "p_adjust": None,
        "author_hit_flag": None,
    }
    (pdir / "data.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    res_bad_cols = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert not res_bad_cols["passed"]


def test_fail_loud_on_negative_out_of_range_and_non_finite_p_values(tmp_path: Path) -> None:
    tsv_path = tmp_path / "bad_p.tsv"
    tsv_path.write_text(
        "gene\tpval\n"
        "GENE1\t-0.01\n"
        "GENE2\t1.5\n"
        "GENE3\tNaN\n"
        "GENE4\t0.0005\n",
        encoding="utf-8",
    )
    spec = _partial_spec(columns={"feature": "gene", "p_value": "pval"})
    rec = ingest_table(spec, tsv_path, feature_map=SYNTH_FEATURE_MAP)
    assert rec["exclusions_summary"]["by_reason"]["non_finite_p"] == 3
    assert [r["feature_label"] for r in rec["top_unclaimed"]] == ["GENE4"]

    for bad_p in (-1e-4, 1.2, float("nan"), float("inf")):
        ce_bad_p = [{
            "claim_id": "PMC9900129.c01",
            "link_type": "same_experiment",
            "variable_match": "exact",
            "context_match": "exact",
            "modality_match": "same",
            "feature_id": SYNTH_FEATURE_MAP["GENE4"],
            "feature_label": "GENE4",
            "effect_metric": None,
            "effect_value": None,
            "se": None,
            "p_value": bad_p,
            "p_adjust": None,
            "direction_agreement": "not_comparable",
            "source_row_index": 4,
        }]
        with pytest.raises(DataTableError):
            ingest_table(spec, tsv_path, claim_evidence=ce_bad_p, feature_map=SYNTH_FEATURE_MAP)


# ---------------------------------------------------------------------------
# 2. compiler.py & disease_view.py integration + strict failure modes
# ---------------------------------------------------------------------------


def test_compiler_and_disease_view_integrate_stage1_and_distinguish_from_stage2(
    tmp_path: Path,
    synth_reg: Registry,
    views_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_registry_load(monkeypatch)
    repo = _setup_mini_repo(tmp_path)

    # Paper 1 (PMC9900129): Stage-1 z-score-only AND Stage-2 vectors_dir on SYNTH_GENE_A,
    # plus Stage-1 p-value-only on SYNTH_GENE_B.
    pdir1 = write_paper_entry(
        repo / "papers",
        "PMC9900129",
        schema_version="0.4",
        contributor="alice-contrib",
        agent="a4b",
        model="test",
        title="Synthetic Stage1 + Stage2 paper",
        year=2025,
        include_doi=False,
        disease_id=SYNTH_DISEASE,
        disease_label="synthetic fixture condition A",
        include_context_disease=True,
        dataset_ids=["GSE_SYNTH_1"],
        experiments_override=[{
            "experiment_id": "exp1",
            "locator": "Results",
            "assay": "EFO:0008913",
            "design": "controlled_laboratory_experiment",
            "context_id": "ctx1",
            "variable": {
                "action": "knockout",
                "entity": {"kind": "gene", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"},
                "delivery": {"mode": "not_stated"},
            },
            "reported_n": 8,
            "reported_unit": "donor",
            "data_availability": {"kind": "deposited_accession", "accession_or_file": "GSE_SYNTH_1"},
            "datasets": [{
                "dataset_id": "GSE_SYNTH_1",
                "source_kind": "repository",
                "repository": "GEO",
                "described_as": "synthetic test dataset",
                "locatable": True,
                "use": "reused",
            }],
        }],
        claims_override=[
            {
                "claim_id": "PMC9900129.c01",
                "subject": {"action": "knockout", "entity": {"kind": "gene", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"}},
                "predicate": "increases",
                "object": {"kind": "disease", "id": SYNTH_DISEASE, "label": "synthetic fixture condition A"},
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": "WT"}},
                "context_id": "ctx1",
                "significance": "significant",
                "claim_type": "quantitative_result",
                "asserted_strength": "causal",
                "author_certainty": "demonstrated",
                "backed_by": ["exp1"],
                "rests_on": "text",
                "locator": {"section": "Results"},
            },
            {
                "claim_id": "PMC9900129.c02",
                "subject": {"action": "knockout", "entity": {"kind": "gene", "id": SYNTH_GENE_B, "label": "SYNTH_GENE_B"}},
                "predicate": "increases",
                "object": {"kind": "disease", "id": SYNTH_DISEASE, "label": "synthetic fixture condition A"},
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": "WT"}},
                "context_id": "ctx1",
                "significance": "significant",
                "claim_type": "quantitative_result",
                "asserted_strength": "causal",
                "author_certainty": "demonstrated",
                "backed_by": ["exp1"],
                "rests_on": "text",
                "locator": {"section": "Results"},
            },
        ],
    )
    # Write links.yaml for c01 -> Stage-2 contrast
    links_doc = {
        "schema_version": "0.4",
        "paper_id": "PMC9900129",
        "links": [{
            "claim_id": "PMC9900129.c01",
            "contrast_id": "GSE_SYNTH_1.ko_vs_wt",
            "feature_id": SYNTH_GENE_A,
            "link_status": "rubric_confirmed",
            "link_type": "same_experiment",
            "variable_match": "exact",
            "context_match": "exact",
            "modality_match": "same",
        }],
    }
    (pdir1 / "links.yaml").write_text(yaml.safe_dump(links_doc, sort_keys=False), encoding="utf-8")

    # Contrast YAML + manifest for Stage-2
    ds_dir = repo / "datasets" / "GSE_SYNTH_1"
    (ds_dir / "contrasts").mkdir(parents=True)
    (ds_dir / "manifest.yaml").write_text(
        yaml.safe_dump({"dataset_id": "GSE_SYNTH_1", "modality": "EFO:0008913", "taxon": HUMAN}),
        encoding="utf-8",
    )
    (ds_dir / "contrasts" / "ko_vs_wt.yaml").write_text(
        yaml.safe_dump({
            "contrast_id": "GSE_SYNTH_1.ko_vs_wt",
            "dataset_id": "GSE_SYNTH_1",
            "question_title": "KO vs WT",
            "unit_of_replication": "donor",
        }),
        encoding="utf-8",
    )
    vdir = tmp_path / "vectors"
    _write_synth_vectors(
        vdir,
        "GSE_SYNTH_1.ko_vs_wt",
        [
            {
                "contrast_id": "GSE_SYNTH_1.ko_vs_wt",
                "feature_id": SYNTH_GENE_A,
                "model_id": "m0_author",
                "model_status": "estimable",
                "measured": True,
                "mapped": True,
                "effect_metric": "log2FC",
                "effect": 1.8,
                "std_error": 0.3,
                "p_value": 1e-6,
                "q_value": 1e-5,
                "z_stat": 6.0,
                "n_units_case": 4,
                "n_units_ref": 4,
            },
            {
                "contrast_id": "GSE_SYNTH_1.ko_vs_wt",
                "feature_id": SYNTH_GENE_A,
                "model_id": "m1_replicate_adjusted",
                "model_status": "estimable",
                "measured": True,
                "mapped": True,
                "effect_metric": "log2FC",
                "effect": 1.75,
                "std_error": 0.31,
                "p_value": 2e-6,
                "q_value": 2e-5,
                "z_stat": 5.65,
                "n_units_case": 4,
                "n_units_ref": 4,
            },
        ],
    )

    # Stage-1 partial tables: z-only (c01) and p-only (c02)
    z_tsv = tmp_path / "stage1_z.tsv"
    z_tsv.write_text("gene\tz\nSYNTH_GENE_A\t4.1\nSYNTH_GENE_C\t-4.5\n", encoding="utf-8")
    p_tsv = tmp_path / "stage1_p.tsv"
    p_tsv.write_text("gene\tpval\nSYNTH_GENE_B\t0.0002\nSYNTH_GENE_D\t0.0001\n", encoding="utf-8")

    tbl_z = ingest_table(
        _partial_spec(table_id="TableS1_Z", columns={"feature": "gene", "z_score": "z"}),
        z_tsv,
        claim_evidence=[{
            "claim_id": "PMC9900129.c01",
            "link_type": "same_experiment",
            "variable_match": "exact",
            "context_match": "exact",
            "modality_match": "same",
            "feature_id": SYNTH_GENE_A,
            "feature_label": "SYNTH_GENE_A",
            "effect_metric": None,
            "effect_value": None,
            "se": None,
            "p_value": None,
            "p_adjust": None,
            "z_score": 4.1,
            "direction_agreement": "agrees",
            "source_row_index": 1,
        }],
        feature_map=SYNTH_FEATURE_MAP,
    )
    tbl_p = ingest_table(
        _partial_spec(table_id="TableS2_P", columns={"feature": "gene", "p_value": "pval"}),
        p_tsv,
        claim_evidence=[{
            "claim_id": "PMC9900129.c02",
            "link_type": "same_experiment",
            "variable_match": "exact",
            "context_match": "exact",
            "modality_match": "same",
            "feature_id": SYNTH_GENE_B,
            "feature_label": "SYNTH_GENE_B",
            "effect_metric": None,
            "effect_value": None,
            "se": None,
            "p_value": 0.0002,
            "p_adjust": None,
            "direction_agreement": "not_comparable",
            "source_row_index": 1,
        }],
        feature_map=SYNTH_FEATURE_MAP,
    )
    write_data_entry(pdir1, [tbl_z, tbl_p], paper_id="PMC9900129")

    # 1. compile_map integrates Stage-1 tables + observations alongside vectors_dir without polluting Stage-2 observations
    db_path = tmp_path / "a4b.sqlite"
    summary = compile_map(vdir, db_path, repo_root=repo)
    assert summary["n_stage1_tables"] == 2
    assert summary["n_stage1_author_observations"] == 4  # 2 claim_evidence + 2 top_unclaimed
    assert summary["n_observations"] == 2  # only Stage-2 parquet rows

    conn = sqlite3.connect(db_path)
    try:
        s1_tbls = pd.read_sql_query("SELECT * FROM stage1_author_tables ORDER BY table_id", conn)
        s1_obs = pd.read_sql_query("SELECT * FROM stage1_author_observations ORDER BY table_id, row_kind", conn)
        s2_obs = pd.read_sql_query("SELECT * FROM observations", conn)
    finally:
        conn.close()

    assert list(s1_tbls["stage"]) == ["author_table_only", "author_table_only"]
    assert list(s1_tbls["evidence_tier"]) == ["author_summary", "author_summary"]
    assert list(s1_tbls["is_signed_summary"]) == [1, 0]
    assert s1_obs["effect_value"].isna().all()
    assert set(s1_obs["evidence_tier"]) == {"author_summary"}
    assert set(s2_obs["model_id"]) == {"m0_author", "m1_replicate_adjusted"}

    qv = render_question_view(db_path)
    assert "STAGE-1 AUTHOR SUMMARY TABLES (author_table_only / author_summary; not Stage-2 replicate-recomputed):" in qv
    assert "z_score=4.1" in qv
    assert "unsigned (no direction)" in qv

    # Also compiles cleanly with NO vectors_dir parquet files (Stage-1 only)
    empty_vdir = tmp_path / "empty_vectors"
    empty_vdir.mkdir()
    db_s1_only = tmp_path / "a4b_s1_only.sqlite"
    summary_s1 = compile_map(empty_vdir, db_s1_only, repo_root=repo)
    assert summary_s1["n_observations"] == 0
    assert summary_s1["n_stage1_tables"] == 2
    assert summary_s1["n_stage1_author_observations"] == 4

    # 2. disease_view attaches both Stage-2 recomputed_evidence and Stage-1 author_summary_evidence distinctly
    dv = disease_view(
        SYNTH_DISEASE,
        repo / "papers",
        views_dir,
        layer="open_core",
        reg=synth_reg,
        vectors_dir=vdir,
        repo_root=repo,
    )
    assert dv["recomputed_vectors_loaded"] is True
    assert dv["n_recomputed_links"] == 1
    assert dv["stage1_author_tables_loaded"] is True
    assert dv["n_author_summary_links"] == 2

    # site._check_view must pass cleanly (Stage-1 items must not trigger Open Targets source check)
    _check_view(dv, ("open_core",), load_licence_table())

    rows_by_gid = {g["gene_id"]: g for g in dv["parts"]["genes_associated"]["rows"]}
    c01 = rows_by_gid[SYNTH_GENE_A]["linked_claims"][0]
    assert len(c01["recomputed_evidence"]) == 1
    assert c01["recomputed_evidence"][0]["models"]["m1_replicate_adjusted"]["effect"] == pytest.approx(1.75)
    assert len(c01["author_summary_evidence"]) == 1
    s1_a = c01["author_summary_evidence"][0]
    assert s1_a["stage"] == "author_table_only"
    assert s1_a["evidence_tier"] == "author_summary"
    assert s1_a["is_recomputed"] is False
    assert s1_a["primary_model"] is None
    assert "models" not in s1_a
    assert s1_a["effect_value"] is None
    assert s1_a["z_score"] == pytest.approx(4.1)
    assert s1_a["agreement_label"] == "agrees"

    c02 = rows_by_gid[SYNTH_GENE_B]["linked_claims"][0]
    assert c02["recomputed_evidence"] == []
    assert len(c02["author_summary_evidence"]) == 1
    s1_b = c02["author_summary_evidence"][0]
    assert s1_b["stage"] == "author_table_only"
    assert s1_b["evidence_tier"] == "author_summary"
    assert s1_b["effect_value"] is None
    assert s1_b["p_value"] == pytest.approx(0.0002)
    assert s1_b["agreement_label"] == "not testable"
    assert "unsigned author summary" in (s1_b["not_testable_reason"] or "")

    # Also works with vectors_dir=None (Stage-1 only)
    dv_no_vec = disease_view(
        SYNTH_DISEASE,
        repo / "papers",
        views_dir,
        layer="open_core",
        reg=synth_reg,
        repo_root=repo,
    )
    assert "recomputed_vectors_loaded" not in dv_no_vec
    assert dv_no_vec["stage1_author_tables_loaded"] is True
    assert dv_no_vec["n_author_summary_links"] == 2
    txt = render_disease_view(dv_no_vec)
    assert "author summary [author_table_only/author_summary; table=TableS1_Z" in txt
    assert "effect_value=NA, z_score=4.1" in txt
    assert "author summary [author_table_only/author_summary; table=TableS2_P" in txt
    assert "models (" not in txt


def test_compiler_and_disease_view_refuse_symlink_malformed_and_missing_schema(
    tmp_path: Path,
    synth_reg: Registry,
    views_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_registry_load(monkeypatch)
    repo = _setup_mini_repo(tmp_path)
    pdir = write_paper_entry(
        repo / "papers",
        "PMC9900130",
        schema_version="0.4",
        contributor="alice-contrib",
        agent="a4b",
        model="test",
        title="Fail-loud Stage-1 check",
        year=2025,
        include_doi=False,
        disease_id=SYNTH_DISEASE,
        disease_label="synthetic fixture condition A",
        include_context_disease=True,
        gene_id=SYNTH_GENE_A,
    )
    empty_vdir = tmp_path / "empty_vdir"
    empty_vdir.mkdir()

    # 1. Symlinked data.yaml refused in both compile_map and disease_view
    target = tmp_path / "outside.yaml"
    target.write_text("paper_id: PMC9900130\n", encoding="utf-8")
    (pdir / "data.yaml").symlink_to(target)
    with pytest.raises(DataTableError, match="symlink"):
        compile_map(empty_vdir, tmp_path / "sym.sqlite", repo_root=repo)
    with pytest.raises(DataTableError, match="symlink"):
        disease_view(SYNTH_DISEASE, repo / "papers", views_dir, reg=synth_reg, repo_root=repo)

    # 2. Malformed YAML refused in both compile_map and disease_view
    (pdir / "data.yaml").unlink()
    (pdir / "data.yaml").write_text("tables: [unclosed\n", encoding="utf-8")
    with pytest.raises(DataTableError, match="Failed to parse data.yaml"):
        compile_map(empty_vdir, tmp_path / "bad.sqlite", repo_root=repo)
    with pytest.raises(DataTableError, match="Failed to parse data.yaml"):
        disease_view(SYNTH_DISEASE, repo / "papers", views_dir, reg=synth_reg, repo_root=repo)

    # 3. Missing schema refused cleanly when data.yaml exists
    (pdir / "data.yaml").write_text("data_schema_version: '0.1'\npaper_id: PMC9900130\n", encoding="utf-8")
    shutil.rmtree(repo / "schema" / "data_v0.1")
    with pytest.raises(FileNotFoundError, match="data.schema.json"):
        compile_map(empty_vdir, tmp_path / "noschema.sqlite", repo_root=repo)
    with pytest.raises(FileNotFoundError, match="data.schema.json"):
        disease_view(SYNTH_DISEASE, repo / "papers", views_dir, reg=synth_reg, repo_root=repo)


# ---------------------------------------------------------------------------
# 3. Regression tests for R2 findings: signed allowlist, duplicate YAML keys,
#    all-null top_unclaimed & undeclared quantitative fields, stat_metric parity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "stat_metric",
    [
        None,
        "W",
        "wilcoxon_w",
        "U",
        "mann_whitney_u",
        "H",
        "kruskal_h",
        "F",
        "F_stat",
        "F-statistic",
        "chi2",
        "chi-square",
        "lr",
        "lrt",
        "neg_log10_p",
        "unknown_metric",
    ],
)
def test_fail_closed_signed_stat_metric_allowlist_rejects_directional_assertions(
    tmp_path: Path,
    synth_reg: Registry,
    views_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    stat_metric: str | None,
) -> None:
    patch_registry_load(monkeypatch)
    repo = _setup_mini_repo(tmp_path)
    pdir = write_paper_entry(
        repo / "papers",
        "PMC9900131",
        schema_version="0.4",
        contributor="alice-contrib",
        agent="a4b",
        model="test",
        title="Fail-closed stat_metric probe",
        year=2025,
        include_doi=False,
        disease_id=SYNTH_DISEASE,
        disease_label="synthetic fixture condition A",
        include_context_disease=True,
        gene_id=SYNTH_GENE_A,
    )
    tsv_path = tmp_path / "stat.tsv"
    tsv_path.write_text("gene\tstat\tpval\nSYNTH_GENE_A\t42.0\t0.0001\nGENE2\t12.0\t0.0002\n", encoding="utf-8")
    cols: dict[str, Any] = {"feature": "gene", "stat_value": "stat", "p_value": "pval"}
    if stat_metric is not None:
        cols["stat_metric"] = stat_metric

    base_ce = {
        "claim_id": "PMC9900131.c01",
        "link_type": "same_experiment",
        "variable_match": "exact",
        "context_match": "exact",
        "modality_match": "same",
        "feature_id": SYNTH_GENE_A,
        "feature_label": "SYNTH_GENE_A",
        "effect_metric": None,
        "effect_value": None,
        "se": None,
        "p_value": 0.0001,
        "p_adjust": None,
        "stat_value": 42.0,
        **({"stat_metric": stat_metric} if stat_metric is not None else {}),
        "source_row_index": 1,
    }

    for bad_da in ("agrees", "disagrees"):
        with pytest.raises(DataTableError, match="unsigned author summary"):
            ingest_table(_partial_spec(columns=cols), tsv_path, claim_evidence=[{**base_ce, "direction_agreement": bad_da}], feature_map=SYNTH_FEATURE_MAP)

    safe_tbl = ingest_table(
        _partial_spec(columns=cols),
        tsv_path,
        claim_evidence=[{**base_ce, "direction_agreement": "not_comparable"}],
        feature_map=SYNTH_FEATURE_MAP,
    )
    write_data_entry(pdir, [safe_tbl], paper_id="PMC9900131")
    assert check_data_entry(pdir, repo_root=repo)["passed"]

    empty_vdir = tmp_path / "empty_vdir"
    empty_vdir.mkdir()
    db_path = tmp_path / "unsigned.sqlite"
    summary = compile_map(empty_vdir, db_path, repo_root=repo)
    assert summary["n_stage1_tables"] == 1
    conn = sqlite3.connect(db_path)
    try:
        s1_tbls = pd.read_sql_query("SELECT is_signed_summary FROM stage1_author_tables", conn)
        assert list(s1_tbls["is_signed_summary"]) == [0]
    finally:
        conn.close()

    dv = disease_view(SYNTH_DISEASE, repo / "papers", views_dir, reg=synth_reg, repo_root=repo)
    g_a = next(g for g in dv["parts"]["genes_associated"]["rows"] if g["gene_id"] == SYNTH_GENE_A)
    ev = g_a["linked_claims"][0]["author_summary_evidence"][0]
    assert ev["is_signed_summary"] is False
    assert ev["agreement_label"] == "not testable"

    # Tampered data.yaml asserting directional agreement must fail everywhere
    tampered = copy.deepcopy(safe_tbl)
    tampered["claim_evidence"][0]["direction_agreement"] = "agrees"
    tampered["output_fingerprint"]["claim_evidence_sha256"] = canonical_json_sha256(tampered["claim_evidence"])
    write_data_entry(pdir, [tampered], paper_id="PMC9900131")
    res_bad = check_data_entry(pdir, repo_root=repo)
    assert not res_bad["passed"]
    assert any("unsigned author summary" in e for e in res_bad["errors"])
    with pytest.raises(DataTableError):
        stage1_tables_and_observations_for_dirs([pdir], repo_root=repo, strict=True)
    with pytest.raises(DataTableError):
        compile_map(empty_vdir, tmp_path / "tampered.sqlite", repo_root=repo)
    with pytest.raises(DataTableError):
        disease_view(SYNTH_DISEASE, repo / "papers", views_dir, reg=synth_reg, repo_root=repo)


def test_disease_view_forces_unsigned_stat_metric_w_not_testable_even_on_crafted_record(
    tmp_path: Path,
    synth_reg: Registry,
    views_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_registry_load(monkeypatch)
    repo = _setup_mini_repo(tmp_path)
    write_paper_entry(
        repo / "papers",
        "PMC9900132",
        schema_version="0.4",
        contributor="alice-contrib",
        agent="a4b",
        model="test",
        title="Crafted recomputed_by_claim guard",
        year=2025,
        include_doi=False,
        disease_id=SYNTH_DISEASE,
        disease_label="synthetic fixture condition A",
        include_context_disease=True,
        gene_id=SYNTH_GENE_A,
    )
    dv = disease_view(
        SYNTH_DISEASE,
        repo / "papers",
        views_dir,
        reg=synth_reg,
        repo_root=repo,
        recomputed_by_claim={
            ("PMC9900132", "PMC9900132.c01"): [{
                "source": "stage1_data_table",
                "paper_id": "PMC9900132",
                "claim_id": "PMC9900132.c01",
                "table_id": "TableS1",
                "feature_id": SYNTH_GENE_A,
                "feature_label": "SYNTH_GENE_A",
                "stat_value": 42.0,
                "stat_metric": "W",
                "p_value": 0.0001,
                "is_signed_summary": True,
                "direction_agreement": "agrees",
                "verification_status": "not_yet_reproduced",
            }]
        },
    )
    g_a = next(g for g in dv["parts"]["genes_associated"]["rows"] if g["gene_id"] == SYNTH_GENE_A)
    ev = g_a["linked_claims"][0]["author_summary_evidence"][0]
    assert ev["is_signed_summary"] is False
    assert ev["agreement_label"] == "not testable"
    assert ev["direction_agreement"] == "not_comparable"


@pytest.mark.parametrize(
    "stat_metric",
    ["t", "t_stat", "t-statistic", "moderated_t", "z-score", "wald_z", "signed_rank_z", "log2fc", "beta", "spearman_rho", "signed"],
)
def test_signed_stat_metric_allowlist_and_z_score_stat_metric_parity(
    tmp_path: Path, stat_metric: str
) -> None:
    tsv_path = tmp_path / "signed.tsv"
    tsv_path.write_text("gene\tstat\tpval\nSYNTH_GENE_A\t-3.5\t0.0001\n", encoding="utf-8")
    tbl = ingest_table(
        _partial_spec(columns={"feature": "gene", "stat_value": "stat", "stat_metric": stat_metric, "p_value": "pval"}),
        tsv_path,
        claim_evidence=[{
            "claim_id": "PMC9900133.c01",
            "link_type": "same_experiment",
            "variable_match": "exact",
            "context_match": "exact",
            "modality_match": "same",
            "feature_id": SYNTH_GENE_A,
            "feature_label": "SYNTH_GENE_A",
            "effect_metric": None,
            "effect_value": None,
            "se": None,
            "p_value": 0.0001,
            "p_adjust": None,
            "stat_value": -3.5,
            "stat_metric": stat_metric,
            "direction_agreement": "agrees",
            "source_row_index": 1,
        }],
        feature_map=SYNTH_FEATURE_MAP,
    )
    pdir = tmp_path / "PMC9900133"
    write_data_entry(pdir, [tbl], paper_id="PMC9900133")
    assert check_data_entry(pdir, repo_root=REPO_ROOT)["passed"]


def test_z_score_stat_metric_parity_in_ingest_and_recompute(tmp_path: Path) -> None:
    import io
    import zipfile

    z_tsv = tmp_path / "z_parity.tsv"
    z_bytes = b"gene\tz\nSYNTH_GENE_A\t4.5\nGENE2\t-5.0\n"
    z_tsv.write_bytes(z_bytes)
    spec = _partial_spec(table_id="TableS1_Z", columns={"feature": "gene", "z_score": "z"})
    spec["source"]["source_uri"] = epmc_supplement_uri("PMC9900134")
    tbl = ingest_table(
        spec,
        z_tsv,
        claim_evidence=[{
            "claim_id": "PMC9900134.c01",
            "link_type": "same_experiment",
            "variable_match": "exact",
            "context_match": "exact",
            "modality_match": "same",
            "feature_id": SYNTH_GENE_A,
            "feature_label": "SYNTH_GENE_A",
            "effect_metric": None,
            "effect_value": None,
            "se": None,
            "p_value": None,
            "p_adjust": None,
            "z_score": 4.5,
            "stat_metric": "z_score",
            "direction_agreement": "agrees",
            "source_row_index": 1,
        }],
        feature_map=SYNTH_FEATURE_MAP,
    )
    assert tbl["columns"]["stat_metric"] == "z_score"
    assert tbl["top_unclaimed"][0]["stat_metric"] == "z_score"
    pdir = tmp_path / "PMC9900134"
    write_data_entry(pdir, [tbl], paper_id="PMC9900134")
    assert check_data_entry(pdir, repo_root=REPO_ROOT)["passed"]

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("TableS1.tsv", z_bytes)
    pkg = buf.getvalue()
    recomp = recompute_data_dir(
        pdir,
        holder_id=7,
        fetcher=lambda _: pkg,
        feature_map=SYNTH_FEATURE_MAP,
        repo_root=REPO_ROOT,
    )
    assert recomp["status"] == "ok", recomp["reasons"]


def test_duplicate_and_unhashable_yaml_keys_fail_loud(
    tmp_path: Path,
    synth_reg: Registry,
    views_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_registry_load(monkeypatch)
    repo = _setup_mini_repo(tmp_path)
    pdir = write_paper_entry(
        repo / "papers",
        "PMC9900135",
        schema_version="0.4",
        contributor="alice-contrib",
        agent="a4b",
        model="test",
        title="Duplicate YAML key regression",
        year=2025,
        include_doi=False,
        disease_id=SYNTH_DISEASE,
        disease_label="synthetic fixture condition A",
        include_context_disease=True,
        gene_id=SYNTH_GENE_A,
    )
    tsv_path = tmp_path / "p.tsv"
    tsv_path.write_text("gene\tpval\nSYNTH_GENE_A\t0.0001\nGENE2\t0.0002\n", encoding="utf-8")
    tbl = ingest_table(
        _partial_spec(columns={"feature": "gene", "p_value": "pval"}),
        tsv_path,
        claim_evidence=[{
            "claim_id": "PMC9900135.c01",
            "link_type": "same_experiment",
            "variable_match": "exact",
            "context_match": "exact",
            "modality_match": "same",
            "feature_id": SYNTH_GENE_A,
            "feature_label": "SYNTH_GENE_A",
            "effect_metric": None,
            "effect_value": None,
            "se": None,
            "p_value": 0.0001,
            "p_adjust": None,
            "direction_agreement": "not_comparable",
            "source_row_index": 1,
        }],
        feature_map=SYNTH_FEATURE_MAP,
    )
    doc = build_data_doc([tbl], paper_id="PMC9900135")
    lines = yaml.safe_dump(doc, sort_keys=False).splitlines()
    new_lines: list[str] = []
    injected = False
    for line in lines:
        if not injected and line.lstrip().startswith("direction_agreement:"):
            indent = line[: len(line) - len(line.lstrip())]
            new_lines.append(f"{indent}direction_agreement: agrees")
            injected = True
        new_lines.append(line)
    assert injected
    (pdir / "data.yaml").write_text("\n".join(new_lines) + "\n", encoding="utf-8")

    res = check_data_entry(pdir, repo_root=repo)
    assert not res["passed"]
    assert any("duplicate key" in e for e in res["errors"])

    empty_vdir = tmp_path / "empty_vdir"
    empty_vdir.mkdir()
    with pytest.raises(DataTableError, match="duplicate key"):
        stage1_tables_and_observations_for_dirs([pdir], repo_root=repo, strict=True)
    with pytest.raises(DataTableError, match="duplicate key"):
        compile_map(empty_vdir, tmp_path / "dup.sqlite", repo_root=repo)
    with pytest.raises(DataTableError, match="duplicate key"):
        disease_view(SYNTH_DISEASE, repo / "papers", views_dir, reg=synth_reg, repo_root=repo)
    with pytest.raises(DataTableError, match="duplicate key"):
        reproduce_data_entry(pdir, contributor="bob-repro", contributor_id=2002, repo_root=repo)
    recomp = recompute_data_dir(pdir, holder_id=7, fetcher=lambda _: b"", repo_root=repo)
    assert recomp["status"] == "fail"

    # Unhashable mapping key fails cleanly with passed=False
    (pdir / "data.yaml").write_text("{[1, 2]: bad}\n", encoding="utf-8")
    res_unhash = check_data_entry(pdir, repo_root=repo)
    assert not res_unhash["passed"]
    assert any("unhashable mapping key" in e for e in res_unhash["errors"])


def test_reject_all_null_top_unclaimed_and_undeclared_quantitative_fields(tmp_path: Path) -> None:
    tsv_path = tmp_path / "p.tsv"
    tsv_path.write_text("gene\tpval\nSYNTH_GENE_A\t0.0001\nGENE2\t0.0002\n", encoding="utf-8")
    tbl = ingest_table(
        _partial_spec(columns={"feature": "gene", "p_value": "pval"}),
        tsv_path,
        claim_evidence=[{
            "claim_id": "PMC9900136.c01",
            "link_type": "same_experiment",
            "variable_match": "exact",
            "context_match": "exact",
            "modality_match": "same",
            "feature_id": SYNTH_GENE_A,
            "feature_label": "SYNTH_GENE_A",
            "effect_metric": None,
            "effect_value": None,
            "se": None,
            "p_value": 0.0001,
            "p_adjust": None,
            "direction_agreement": "not_comparable",
            "source_row_index": 1,
        }],
        feature_map=SYNTH_FEATURE_MAP,
    )
    pdir = tmp_path / "PMC9900136"

    # 1. All-null top_unclaimed row rejected
    all_null_tu = copy.deepcopy(tbl)
    all_null_tu["top_unclaimed"] = [{
        "rank": 1,
        "feature_id": SYNTH_FEATURE_MAP["GENE2"],
        "feature_label": "GENE2",
        "effect_metric": None,
        "effect_value": None,
        "se": None,
        "p_value": None,
        "p_adjust": None,
        "source_row_index": 2,
    }]
    all_null_tu["output_fingerprint"]["top_unclaimed_sha256"] = canonical_json_sha256(all_null_tu["top_unclaimed"])
    write_data_entry(pdir, [all_null_tu], paper_id="PMC9900136")
    res_null = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert not res_null["passed"]
    assert any("mapped quantitative value" in e for e in res_null["errors"])

    # 2. Undeclared quantitative fields in top_unclaimed or claim_evidence rejected
    for field, val in (("z_score", 4.0), ("stat_value", 5.0), ("p_adjust", 0.01), ("se", 0.2)):
        bad_tu = copy.deepcopy(tbl)
        bad_tu["top_unclaimed"][0][field] = val
        bad_tu["output_fingerprint"]["top_unclaimed_sha256"] = canonical_json_sha256(bad_tu["top_unclaimed"])
        write_data_entry(pdir, [bad_tu], paper_id="PMC9900136")
        res_tu = check_data_entry(pdir, repo_root=REPO_ROOT)
        assert not res_tu["passed"], f"top_unclaimed with undeclared {field} passed check_data_entry"

        bad_ce = copy.deepcopy(tbl)
        bad_ce["claim_evidence"][0][field] = val
        bad_ce["output_fingerprint"]["claim_evidence_sha256"] = canonical_json_sha256(bad_ce["claim_evidence"])
        write_data_entry(pdir, [bad_ce], paper_id="PMC9900136")
        res_ce = check_data_entry(pdir, repo_root=REPO_ROOT)
        assert not res_ce["passed"], f"claim_evidence with undeclared {field} passed check_data_entry"

    # Undeclared effect_value + effect_metric in p-only table also rejected
    bad_eff = copy.deepcopy(tbl)
    bad_eff["claim_evidence"][0]["effect_value"] = 2.0
    bad_eff["claim_evidence"][0]["effect_metric"] = "log2FC"
    bad_eff["output_fingerprint"]["claim_evidence_sha256"] = canonical_json_sha256(bad_eff["claim_evidence"])
    write_data_entry(pdir, [bad_eff], paper_id="PMC9900136")
    res_eff = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert not res_eff["passed"]


@pytest.mark.parametrize(
    "rec",
    [
        {
            "source": "stage1_data_table",
            "paper_id": "PMC9900137",
            "claim_id": "PMC9900137.c01",
            "table_id": "TableS1",
            "feature_id": SYNTH_GENE_A,
            "feature_label": "SYNTH_GENE_A",
            "p_value": 0.0001,
            "is_signed_summary": 0,
            "direction_agreement": "agrees",
            "verification_status": "reproduced",
        },
        {
            "source": "stage1_data_table",
            "paper_id": "PMC9900137",
            "claim_id": "PMC9900137.c01",
            "table_id": "TableS1",
            "feature_id": SYNTH_GENE_A,
            "feature_label": "SYNTH_GENE_A",
            "stat_value": 42.0,
            "stat_metric": "W",
            "p_value": 0.0001,
            "is_signed_summary": True,
            "direction_agreement": "agrees",
            "verification_status": "reproduced",
        },
        {
            "source": "stage1_data_table",
            "paper_id": "PMC9900137",
            "claim_id": "PMC9900137.c01",
            "table_id": "TableS1",
            "feature_id": SYNTH_GENE_A,
            "feature_label": "SYNTH_GENE_A",
            "stat_value": 42.0,
            "stat_metric": "unknown_metric",
            "p_value": 0.0001,
            "direction_agreement": "agrees",
            "verification_status": "reproduced",
        },
        {
            "source": "stage1_data_table",
            "paper_id": "PMC9900137",
            "claim_id": "PMC9900137.c01",
            "table_id": "TableS1",
            "feature_id": SYNTH_GENE_A,
            "feature_label": "SYNTH_GENE_A",
            "z_score": 4.0,
            "stat_metric": "p_value",
            "is_signed_summary": True,
            "direction_agreement": "agrees",
            "verification_status": "reproduced",
        },
    ],
)
def test_summarize_recomputed_support_fails_closed_on_sqlite_zero_and_unsigned_crafted_records(
    rec: dict[str, Any],
) -> None:
    sup = summarize_recomputed_support([rec])
    assert sup["supported"] is False
    assert sup["status"] == "not_comparable"
    assert sup["n_agrees"] == 0
    assert sup["n_not_comparable"] == 1

    # Stage-2 vector_link_reproduction records remain unaffected.
    s2 = summarize_recomputed_support([{
        "source": "vector_link_reproduction",
        "paper_id": "PMC9900137",
        "claim_id": "PMC9900137.c01",
        "verification_status": "reproduced",
        "direction_agreement": "agrees",
        "reproduction_status": "reproduced",
    }])
    assert s2["supported"] is True
    assert s2["status"] == "supported"
    assert s2["n_agrees"] == 1


@pytest.mark.parametrize("bad_z_metric", ["p_value", "fdr", "unknown_metric", "beta", "W"])
def test_z_score_columns_reject_non_z_stat_metric_in_ingest_and_check(
    tmp_path: Path, bad_z_metric: str
) -> None:
    tsv_path = tmp_path / "z_bad.tsv"
    tsv_path.write_text("gene\tz\tpval\nSYNTH_GENE_A\t4.0\t0.0001\n", encoding="utf-8")
    spec = _partial_spec(
        columns={"feature": "gene", "z_score": "z", "stat_metric": bad_z_metric, "p_value": "pval"},
    )
    ce = [{
        "claim_id": "PMC9900138.c01",
        "link_type": "same_experiment",
        "variable_match": "exact",
        "context_match": "exact",
        "modality_match": "same",
        "feature_id": SYNTH_GENE_A,
        "feature_label": "SYNTH_GENE_A",
        "effect_metric": None,
        "effect_value": None,
        "se": None,
        "p_value": 0.0001,
        "p_adjust": None,
        "z_score": 4.0,
        "stat_metric": bad_z_metric,
        "direction_agreement": "agrees",
        "source_row_index": 1,
    }]
    with pytest.raises(DataTableError, match="columns.z_score cannot be paired with stat_metric"):
        ingest_table(spec, tsv_path, claim_evidence=ce, feature_map=SYNTH_FEATURE_MAP)

    valid_tbl = ingest_table(
        _partial_spec(columns={"feature": "gene", "z_score": "z", "p_value": "pval"}),
        tsv_path,
        claim_evidence=[{**ce[0], "stat_metric": "z_score"}],
        feature_map=SYNTH_FEATURE_MAP,
    )
    tampered = copy.deepcopy(valid_tbl)
    tampered["columns"]["stat_metric"] = bad_z_metric
    tampered["claim_evidence"][0]["stat_metric"] = bad_z_metric
    tampered["output_fingerprint"]["claim_evidence_sha256"] = canonical_json_sha256(tampered["claim_evidence"])
    pdir = tmp_path / "PMC9900138"
    write_data_entry(pdir, [tampered], paper_id="PMC9900138")
    res = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert not res["passed"]
    assert any("columns.z_score cannot be paired with stat_metric" in e for e in res["errors"])

