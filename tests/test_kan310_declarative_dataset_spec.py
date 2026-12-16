"""KAN-310: Route B declarative `dataset_spec.yaml`, gate auto-merge path, and contributor points hook."""

from __future__ import annotations

import csv
import datetime
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import zipfile

import numpy as np
import openpyxl
import pandas as pd
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_DS = REPO_ROOT / "examples" / "datasets" / "GSE_DEMO_01"
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import ci_paper_gate as gate  # noqa: E402
import merge_worker as mw  # noqa: E402
from a4b import checker, models  # noqa: E402
from a4b.cli import main as cli_main  # noqa: E402
from a4b.dataset_spec import (  # noqa: E402
    DatasetSpecError,
    count_dataset_specs_by_login,
    execute_dataset_spec,
    load_dataset_spec,
    validate_safe_regex,
    write_dataset_exclusions_csv,
)
from conftest import init_git_repo as _init_repo_with_main, run_git as _git  # noqa: E402

pytestmark = pytest.mark.usefixtures("no_network")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_yaml(path: Path, doc: dict) -> bytes:
    raw = yaml.safe_dump(doc, sort_keys=False).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return raw


def _build_demo_declarative_dataset(
    base_dir: Path,
    *,
    dataset_id: str = "GSE_DECL_01",
    attributed_to: str | None = None,
) -> Path:
    """Create a declarative copy of GSE_DEMO_01 using dataset_spec.yaml + samples.tsv (no parse.py)."""
    ds = base_dir / dataset_id
    (ds / "contrasts").mkdir(parents=True, exist_ok=True)
    (ds / "fixtures").mkdir(parents=True, exist_ok=True)

    sample_bytes = (DEMO_DS / "fixtures" / "sample_sheet.tsv").read_bytes()
    counts_bytes = (DEMO_DS / "fixtures" / "raw_counts.tsv").read_bytes()
    (ds / "samples.tsv").write_bytes(sample_bytes)
    (ds / "fixtures" / "raw_counts.tsv").write_bytes(counts_bytes)

    manifest = {
        "schema_version": "0.1",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "dataset_id": dataset_id,
        "taxon": "NCBITaxon:10090",
        "modality": "OBI:0001271",
        "declared_scale": "raw_counts",
        "unit_of_replication": "animal",
        "replicate_unit_evidence": "repository_metadata",
        "sex_evidence": "repository_metadata",
        "expected_sample_count": 20,
        "sources": [
            {
                "kind": "contributor_sample_sheet",
                "url": None,
                "local_name": "samples.tsv",
                "sha256": _sha256_bytes(sample_bytes),
                "bytes": len(sample_bytes),
            },
            {
                "kind": "remote_file",
                "url": "https://ftp.ncbi.nlm.nih.gov/geo/series/GSE_DECL_01/raw_counts.tsv",
                "local_name": "raw_counts.tsv",
                "sha256": _sha256_bytes(counts_bytes),
                "bytes": len(counts_bytes),
            },
        ],
        "exclusions": [],
        "positive_controls": [
            {
                "kind": "perturbation_target",
                "target_feature": "ENSMUSG00000042406",
                "group_column": "treatment",
                "case_value": "rapamycin",
                "reference_value": "vehicle",
                "expected_direction": "decrease",
            }
        ],
        "dataset_spec": "dataset_spec.yaml",
    }
    if attributed_to is not None:
        manifest["attributed_to"] = attributed_to
    _write_yaml(ds / "manifest.yaml", manifest)

    spec = {
        "schema_version": "0.1",
        "dataset_id": dataset_id,
        "samples": {
            "source": "samples.tsv",
            "sample_id_column": "sample_id",
            "replicate_unit_column": "replicate_unit_id",
        },
        "matrix": {
            "source": "raw_counts.tsv",
            "format": "tsv",
            "layout": "wide_matrix",
            "feature_column": "gene_symbol",
            "feature_id": {"map_to_registry": True},
        },
    }
    _write_yaml(ds / "dataset_spec.yaml", spec)

    contrast = yaml.safe_load((DEMO_DS / "contrasts" / "rapa_vs_veh_liver.yaml").read_text(encoding="utf-8"))
    contrast["dataset_id"] = dataset_id
    contrast["contrast_id"] = f"{dataset_id}.rapa_vs_veh_liver"
    contrast["donor_pool_id"] = f"{dataset_id}_mouse_cohort_1"
    contrast["shared_control_group_id"] = f"{dataset_id}_vehicle_liver"
    _write_yaml(ds / "contrasts" / "rapa_vs_veh_liver.yaml", contrast)
    return ds


# ---------------------------------------------------------------------------
# 1. Schema, mutual exclusion, and end-to-end execution without opt-in
# ---------------------------------------------------------------------------


def test_declarative_end_to_end_without_opt_in_and_matches_demo(tmp_path: Path) -> None:
    ds = _build_demo_declarative_dataset(tmp_path / "datasets")

    # Static check works cleanly
    res_static, loaded_static = checker.check_dataset_dir(ds, repo_root=REPO_ROOT, static_only=True)
    assert res_static.passed, res_static.hard_errors
    assert res_static.info["mode"] == "static_only"
    assert res_static.info["dataset_mode"] == "declarative"
    assert loaded_static is None

    # Full check works WITHOUT execute_untrusted=True / --i-wrote-this-adapter
    res_exec, loaded_exec = checker.check_dataset_dir(ds, repo_root=REPO_ROOT, execute_untrusted=False)
    assert res_exec.passed, res_exec.hard_errors
    assert res_exec.info["mode"] == "executed"
    assert res_exec.info["dataset_mode"] == "declarative"
    assert loaded_exec is not None

    # CLI check-dataset, parse-dataset, model-dataset, run-dataset work WITHOUT --i-wrote-this-adapter
    assert cli_main(["check-dataset", str(ds)]) == 0
    tables_dir = tmp_path / "tables"
    rec = checker.parse_dataset_to_tables(ds, tables_dir, repo_root=REPO_ROOT, execute_untrusted=False)
    assert rec["dataset_mode"] == "declarative"
    assert rec["exclusions_file"] == "exclusions.csv"
    assert (tables_dir / "samples.parquet").is_file()
    assert (tables_dir / "matrix.parquet").is_file()
    assert (tables_dir / "exclusions.csv").is_file()

    out_two_step = tmp_path / "out_two_step"
    r2 = models.run_models_from_tables(ds, tables_dir, out_two_step, checker.hash_tables(tables_dir), repo_root=REPO_ROOT)
    assert r2["exclusions_file"] == "exclusions.csv"
    assert (out_two_step / "exclusions.csv").is_file()

    out_single = tmp_path / "out_single"
    assert cli_main(["run-dataset", str(ds), "--out-dir", str(out_single)]) == 0
    df_two = pd.read_parquet(out_two_step / "GSE_DECL_01.rapa_vs_veh_liver.parquet")
    df_one = pd.read_parquet(out_single / "GSE_DECL_01.rapa_vs_veh_liver.parquet")
    pd.testing.assert_frame_equal(df_two, df_one, check_exact=True)


def test_mutual_exclusion_with_parse_py_and_route_c(tmp_path: Path) -> None:
    ds = _build_demo_declarative_dataset(tmp_path / "datasets")

    # 1. parse.py present beside dataset_spec.yaml -> hard error
    (ds / "parse.py").write_text("def load_dataset(d): return None, None\n", encoding="utf-8")
    res_py, _ = checker.check_dataset_dir(ds, repo_root=REPO_ROOT, static_only=True)
    assert not res_py.passed
    assert any("mutually exclusive" in e for e in res_py.hard_errors)
    (ds / "parse.py").unlink()

    # 2. Both dataset_spec and parser in manifest.yaml -> hard error
    man_path = ds / "manifest.yaml"
    man = yaml.safe_load(man_path.read_text(encoding="utf-8"))
    man["parser"] = {"entrypoint": "parse.py:load_dataset"}
    _write_yaml(man_path, man)
    res_both, _ = checker.check_dataset_dir(ds, repo_root=REPO_ROOT, static_only=True)
    assert not res_both.passed
    assert any("mutually exclusive" in e for e in res_both.hard_errors)
    del man["parser"]

    # 3. route_c beside dataset_spec -> hard error
    man["route_c"] = {"enabled": True}
    _write_yaml(man_path, man)
    res_rc, _ = checker.check_dataset_dir(ds, repo_root=REPO_ROOT, static_only=True)
    assert not res_rc.passed
    assert any("mutually exclusive" in e for e in res_rc.hard_errors)


# ---------------------------------------------------------------------------
# 2. Format coverage: CSV.gz + comma decimal + log2_intensity, GEO, Excel, long_to_wide
# ---------------------------------------------------------------------------


def test_csv_gz_comma_decimal_log2_intensity_and_feature_cleanup(tmp_path: Path) -> None:
    ds = tmp_path / "datasets" / "GSE_PROT_GZ"
    (ds / "contrasts").mkdir(parents=True)
    (ds / "fixtures").mkdir(parents=True)

    samples_txt = (
        "sample_id\trep_grp\tgroup\n"
        "S1_L1\tU1\tcase\n"
        "S2_L1\tU2\tcase\n"
        "S3_L1\tU3\tcase\n"
        "C1_L1\tU4\tctrl\n"
        "C2_L1\tU5\tctrl\n"
        "C3_L1\tU6\tctrl\n"
    )
    (ds / "samples.tsv").write_text(samples_txt, encoding="utf-8")

    # Note: comma decimal separator, NA kept as NaN, split_delimiter + Ensembl version cleanup
    csv_txt = (
        "probe_id,S1_L1,S2_L1,S3_L1,C1_L1,C2_L1,C3_L1\n"
        '"ENSMUSG00000042406.12|Tsc2","10,5","10,2","10,8","8,1","8,0","8,2"\n'
        '"ENSMUSG00000024621.5|Csf1r","9,1",NA,"9,4","7,2","7,0",NA\n'
        '"UNMAPPED_PROT_1|foo","5,0","5,5","5,2","4,0","4,1","4,2"\n'
    )
    gz_buf = io.BytesIO()
    with gzip.GzipFile(fileobj=gz_buf, mode="wb") as gz:
        gz.write(csv_txt.encode("utf-8"))
    gz_bytes = gz_buf.getvalue()
    (ds / "fixtures" / "proteomics.csv.gz").write_bytes(gz_bytes)

    s_bytes = (ds / "samples.tsv").read_bytes()
    _write_yaml(
        ds / "manifest.yaml",
        {
            "schema_version": "0.1",
            "registry_version": "2026.12.ensembl-verified-v0.2",
            "dataset_id": "GSE_PROT_GZ",
            "taxon": "NCBITaxon:10090",
            "modality": "OBI:0001271",
            "declared_scale": "log2_intensity",
            "unit_of_replication": "animal",
            "replicate_unit_evidence": "paper_text",
            "expected_sample_count": 6,
            "sources": [
                {"kind": "contributor_sample_sheet", "url": None, "local_name": "samples.tsv", "sha256": _sha256_bytes(s_bytes), "bytes": len(s_bytes)},
                {"kind": "remote_file", "url": "https://example.org/proteomics.csv.gz", "local_name": "proteomics.csv.gz", "sha256": _sha256_bytes(gz_bytes), "bytes": len(gz_bytes)},
            ],
            "dataset_spec": "dataset_spec.yaml",
        },
    )
    _write_yaml(
        ds / "dataset_spec.yaml",
        {
            "schema_version": "0.1",
            "dataset_id": "GSE_PROT_GZ",
            "samples": {
                "source": "samples.tsv",
                "sample_id_column": "sample_id",
                "replicate_unit_column": "rep_grp",
            },
            "matrix": {
                "source": "proteomics.csv.gz",
                "format": "csv",
                "layout": "wide_matrix",
                "feature_column": "probe_id",
                "numeric": {"decimal_separator": ","},
                "feature_id": {
                    "split_delimiter": "|",
                    "split_index": 0,
                    "strip_ensembl_version": True,
                    "map_to_registry": True,
                },
            },
        },
    )
    _write_yaml(
        ds / "contrasts" / "case_vs_ctrl.yaml",
        {
            "schema_version": "0.1",
            "contrast_id": "GSE_PROT_GZ.case_vs_ctrl",
            "dataset_id": "GSE_PROT_GZ",
            "question_title": "Test proteomics log2_intensity contrast",
            "variable": {"kind": "genotype"},
            "variable_type": "two_group",
            "group_column": "group",
            "case_value": "case",
            "reference_value": "ctrl",
            "unit_of_replication": "animal",
            "context": {"taxon": "NCBITaxon:10090"},
        },
    )

    res, loaded = checker.check_dataset_dir(ds, repo_root=REPO_ROOT)
    assert res.passed, res.hard_errors
    assert loaded is not None
    _, mat_df = loaded
    assert "ENSMUSG00000042406" in mat_df.index
    assert "UNRESOLVED:UNMAPPED_PROT_1" in mat_df.index
    assert np.isnan(mat_df.loc["ENSMUSG00000024621", "S2_L1"])
    assert mat_df.loc["ENSMUSG00000042406", "S1_L1"] == pytest.approx(10.5)


def test_geo_series_matrix_extraction(tmp_path: Path) -> None:
    ds = tmp_path / "datasets" / "GSE_GEO_01"
    (ds / "contrasts").mkdir(parents=True)
    (ds / "fixtures").mkdir(parents=True)

    samples_txt = (
        "sample_id\tdonor\tarm\n"
        "GSM101\tD1\tcase\n"
        "GSM102\tD2\tcase\n"
        "GSM103\tD3\tcase\n"
        "GSM104\tD4\tctrl\n"
        "GSM105\tD5\tctrl\n"
        "GSM106\tD6\tctrl\n"
    )
    (ds / "samples.tsv").write_text(samples_txt, encoding="utf-8")

    geo_txt = (
        '!Series_title\t"Synthetic GEO Series"\n'
        '!Sample_geo_accession\t"GSM101"\t"GSM102"\t"GSM103"\t"GSM104"\t"GSM105"\t"GSM106"\n'
        "!series_matrix_table_begin\n"
        '"ID_REF"\t"GSM101"\t"GSM102"\t"GSM103"\t"GSM104"\t"GSM105"\t"GSM106"\n'
        '"ENSMUSG00000042406"\t12.1\t12.3\t12.5\t8.1\t8.2\t8.0\n'
        '"ENSMUSG00000024621"\t9.1\t9.2\t9.0\t7.1\t7.2\t7.3\n'
        "!series_matrix_table_end\n"
    )
    geo_bytes = gzip.compress(geo_txt.encode("utf-8"))
    (ds / "fixtures" / "GSE_GEO_01_series_matrix.txt.gz").write_bytes(geo_bytes)

    s_bytes = (ds / "samples.tsv").read_bytes()
    _write_yaml(
        ds / "manifest.yaml",
        {
            "schema_version": "0.1",
            "registry_version": "2026.12.ensembl-verified-v0.2",
            "dataset_id": "GSE_GEO_01",
            "taxon": "NCBITaxon:10090",
            "modality": "OBI:0001271",
            "declared_scale": "cpm",
            "unit_of_replication": "animal",
            "replicate_unit_evidence": "repository_metadata",
            "expected_sample_count": 6,
            "sources": [
                {"kind": "contributor_sample_sheet", "url": None, "local_name": "samples.tsv", "sha256": _sha256_bytes(s_bytes), "bytes": len(s_bytes)},
                {"kind": "remote_file", "url": "https://ftp.ncbi.nlm.nih.gov/geo/series/GSE_GEO_01_series_matrix.txt.gz", "local_name": "GSE_GEO_01_series_matrix.txt.gz", "sha256": _sha256_bytes(geo_bytes), "bytes": len(geo_bytes)},
            ],
            "dataset_spec": "dataset_spec.yaml",
        },
    )
    _write_yaml(
        ds / "dataset_spec.yaml",
        {
            "schema_version": "0.1",
            "dataset_id": "GSE_GEO_01",
            "samples": {
                "source": "samples.tsv",
                "sample_id_column": "sample_id",
                "replicate_unit_column": "donor",
            },
            "matrix": {
                "source": "GSE_GEO_01_series_matrix.txt.gz",
                "format": "geo_series_matrix",
                "feature_id": {"map_to_registry": True},
            },
        },
    )
    _write_yaml(
        ds / "contrasts" / "case_vs_ctrl.yaml",
        {
            "schema_version": "0.1",
            "contrast_id": "GSE_GEO_01.case_vs_ctrl",
            "dataset_id": "GSE_GEO_01",
            "question_title": "GEO series matrix test",
            "variable": {"kind": "genotype"},
            "variable_type": "two_group",
            "group_column": "arm",
            "case_value": "case",
            "reference_value": "ctrl",
            "unit_of_replication": "animal",
            "context": {"taxon": "NCBITaxon:10090"},
        },
    )

    res, loaded = checker.check_dataset_dir(ds, repo_root=REPO_ROOT)
    assert res.passed, res.hard_errors
    assert loaded is not None and list(loaded[1].index) == ["ENSMUSG00000042406", "ENSMUSG00000024621"]


def test_excel_and_long_to_wide_and_exclusions_csv(tmp_path: Path) -> None:
    # 1. Excel with date-mangled gene & shared feature excluded -> recorded in exclusions.csv
    ds = tmp_path / "datasets" / "GSE_XLSX_01"
    (ds / "contrasts").mkdir(parents=True)
    (ds / "fixtures").mkdir(parents=True)

    (ds / "samples.tsv").write_text(
        "sample_id\theader_col\tarm\n"
        "GSM1\tCol_A\tcase\n"
        "GSM2\tCol_B\tcase\n"
        "GSM3\tCol_C\tcase\n"
        "GSM4\tCol_D\tctrl\n"
        "GSM5\tCol_E\tctrl\n"
        "GSM6\tCol_F\tctrl\n",
        encoding="utf-8",
    )

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Counts"
    ws.append(["", "Col_A", "Col_B", "Col_C", "Col_D", "Col_E", "Col_F"])
    ws.append(["ENSMUSG00000042406", 10.5, 11.2, 10.8, 5.1, 5.2, 5.3])
    ws.append(["ENSMUSG00000024621", 8.1, 8.3, 8.2, 4.1, 4.0, 4.2])
    ws.append(["1-Mar", 2.1, 2.2, 2.3, 1.1, 1.2, 1.3])  # Excel date mangled -> excluded
    ws.append(["Tsc2", 3.1, 3.2, 3.3, 1.1, 1.2, 1.3])  # Collides with ENSMUSG00000042406? No, Tsc2 IS ENSMUSG00000002496; add duplicate symbol!
    ws.append(["DupGene", 1.1, 1.2, 1.3, 1.4, 1.5, 1.6])
    ws.append(["DupGene", 2.1, 2.2, 2.3, 2.4, 2.5, 2.6])
    xlsx_path = ds / "fixtures" / "counts.xlsx"
    wb.save(xlsx_path)

    s_bytes = (ds / "samples.tsv").read_bytes()
    x_bytes = xlsx_path.read_bytes()
    _write_yaml(
        ds / "manifest.yaml",
        {
            "schema_version": "0.1",
            "registry_version": "2026.12.ensembl-verified-v0.2",
            "dataset_id": "GSE_XLSX_01",
            "taxon": "NCBITaxon:10090",
            "modality": "OBI:0001271",
            "declared_scale": "normalized_counts",
            "unit_of_replication": "animal",
            "replicate_unit_evidence": "repository_metadata",
            "expected_sample_count": 6,
            "sources": [
                {"kind": "contributor_sample_sheet", "url": None, "local_name": "samples.tsv", "sha256": _sha256_bytes(s_bytes), "bytes": len(s_bytes)},
                {
                    "kind": "remote_file",
                    "url": "https://example.org/counts.xlsx",
                    "local_name": "counts.xlsx",
                    "sha256": _sha256_bytes(x_bytes),
                    "bytes": len(x_bytes),
                    "sheets": [{"sheet": "Counts", "cell_range": "A1:G7"}],
                },
            ],
            "dataset_spec": "dataset_spec.yaml",
        },
    )
    _write_yaml(
        ds / "dataset_spec.yaml",
        {
            "schema_version": "0.1",
            "dataset_id": "GSE_XLSX_01",
            "samples": {
                "source": "samples.tsv",
                "sample_id_column": "sample_id",
                "matrix_column": "header_col",
                "replicate_unit_from_sample": True,
            },
            "matrix": {
                "source": "counts.xlsx",
                "format": "excel",
                "sheet": "Counts",
                "cell_range": "A1:G7",
                "feature_column_index": 0,
                "feature_id": {
                    "excel_date_policy": "exclude",
                    "duplicate_feature_policy": "drop_shared",
                    "map_to_registry": True,
                },
            },
        },
    )
    _write_yaml(
        ds / "contrasts" / "case_vs_ctrl.yaml",
        {
            "schema_version": "0.1",
            "contrast_id": "GSE_XLSX_01.case_vs_ctrl",
            "dataset_id": "GSE_XLSX_01",
            "question_title": "XLSX test",
            "variable": {"kind": "genotype"},
            "variable_type": "two_group",
            "group_column": "arm",
            "case_value": "case",
            "reference_value": "ctrl",
            "unit_of_replication": "animal",
            "context": {"taxon": "NCBITaxon:10090"},
        },
    )

    tables_dir = tmp_path / "xlsx_tables"
    rec = checker.parse_dataset_to_tables(ds, tables_dir, repo_root=REPO_ROOT)
    assert rec["n_exclusions"] == 3
    excl_rows = list(csv.DictReader((tables_dir / "exclusions.csv").open(encoding="utf-8")))
    reasons = [r["reason"] for r in excl_rows]
    assert reasons.count("excel_date_mangled_feature") == 1
    assert reasons.count("shared_feature_id") == 2

    # 2. long_to_wide layout + CSV formula sanitization in exclusions.csv
    ds_long = tmp_path / "datasets" / "GSE_LONG_01"
    (ds_long / "contrasts").mkdir(parents=True)
    (ds_long / "fixtures").mkdir(parents=True)
    (ds_long / "samples.tsv").write_text(
        "sample_id\tarm\n"
        "S1_L1\tcase\nS1_L2\tcase\n"
        "S2_L1\tcase\nS2_L2\tcase\n"
        "S3_L1\tcase\nS3_L2\tcase\n"
        "C1_L1\tctrl\nC1_L2\tctrl\n"
        "C2_L1\tctrl\nC2_L2\tctrl\n"
        "C3_L1\tctrl\nC3_L2\tctrl\n",
        encoding="utf-8",
    )
    long_rows = ["gene,sample,val"]
    for sid in ("S1_L1", "S1_L2", "S2_L1", "S2_L2", "S3_L1", "S3_L2", "C1_L1", "C1_L2", "C2_L1", "C2_L2", "C3_L1", "C3_L2"):
        long_rows.append(f"ENSMUSG00000042406,{sid},5.5")
        long_rows.append(f"ENSMUSG00000024621,{sid},3.5")
    (ds_long / "fixtures" / "long.csv").write_text("\n".join(long_rows) + "\n", encoding="utf-8")
    ls_bytes = (ds_long / "samples.tsv").read_bytes()
    lm_bytes = (ds_long / "fixtures" / "long.csv").read_bytes()
    _write_yaml(
        ds_long / "manifest.yaml",
        {
            "schema_version": "0.1",
            "registry_version": "2026.12.ensembl-verified-v0.2",
            "dataset_id": "GSE_LONG_01",
            "taxon": "NCBITaxon:10090",
            "modality": "OBI:0001271",
            "declared_scale": "tpm",
            "unit_of_replication": "animal",
            "replicate_unit_evidence": "repository_metadata",
            "expected_sample_count": 12,
            "sources": [
                {"kind": "contributor_sample_sheet", "url": None, "local_name": "samples.tsv", "sha256": _sha256_bytes(ls_bytes), "bytes": len(ls_bytes)},
                {"kind": "remote_file", "url": "https://example.org/long.csv", "local_name": "long.csv", "sha256": _sha256_bytes(lm_bytes), "bytes": len(lm_bytes)},
            ],
            "dataset_spec": "dataset_spec.yaml",
        },
    )
    _write_yaml(
        ds_long / "dataset_spec.yaml",
        {
            "schema_version": "0.1",
            "dataset_id": "GSE_LONG_01",
            "samples": {
                "source": "samples.tsv",
                "sample_id_column": "sample_id",
                "technical_replicate_grouping": {
                    "source_column": "sample_id",
                    "split_delimiter": "_",
                    "split_index": 0,
                },
            },
            "matrix": {
                "source": "long.csv",
                "format": "csv",
                "layout": "long_to_wide",
                "feature_column": "gene",
                "sample_column": "sample",
                "value_column": "val",
            },
        },
    )
    _write_yaml(
        ds_long / "contrasts" / "case_vs_ctrl.yaml",
        {
            "schema_version": "0.1",
            "contrast_id": "GSE_LONG_01.case_vs_ctrl",
            "dataset_id": "GSE_LONG_01",
            "question_title": "Long to wide test",
            "variable": {"kind": "genotype"},
            "variable_type": "two_group",
            "group_column": "arm",
            "case_value": "case",
            "reference_value": "ctrl",
            "unit_of_replication": "animal",
            "context": {"taxon": "NCBITaxon:10090"},
        },
    )
    res_long, loaded_long = checker.check_dataset_dir(ds_long, repo_root=REPO_ROOT)
    assert res_long.passed, res_long.hard_errors
    assert loaded_long is not None and res_long.info["n_replicate_units"] == 6


# ---------------------------------------------------------------------------
# 3. Hostile input & security refusals
# ---------------------------------------------------------------------------


def test_hostile_inputs_symlinks_bombs_redos_and_undeclared_reads_refused(tmp_path: Path) -> None:
    # 1. ReDoS regex patterns refused loudly (exponential nested alternation + polynomial multi-quantifier)
    for bad_pat in (
        "(a+)+b",
        "(a|aa)+",
        "(?:x*)*y",
        "^((?:a|aa))+$",
        "^((?:a|b)c)+$",
        ".*a.*a.*a.*a.*a.*b",
        ".*a.*b",
        ".*a+",
        "[a-z]+.*",
        "a+a+a+",
        r"(a)\1",
        "(?=a)a",
        "a" * 129,
        r"^.{1,200}.{1,200}.{1,200}.{1,200}b$",
        r"^[a-z]{1,200}[a-z]{1,200}[a-z]{1,200}[a-z]{1,200}b$",
        r"^.{,5}.{,5}b$",
        r"^[a-z]{2,}[a-z]{2,}[a-z]{2,}$",
        r"[\s\S]*a[\s\S]*b",
        r"[\d\D]*a[\d\D]*b",
        r"[\w\W]*a[\w\W]*b",
        r"[^\n]*a[^\n]*b",
        "a?" * 34 + "a" * 34,
        "(a?){34}a{34}",
        "(?:a?){34}a{34}",
        r"\d+\d+x|y",
        r"^\d+\d+x$",
        r"\d+[a-z]*\d+x|y",
        r"\d+[a-z]?\d+x|y",
    ):
        with pytest.raises(DatasetSpecError):
            validate_safe_regex(bad_pat)
    with pytest.raises(DatasetSpecError, match="capture groups"):
        validate_safe_regex(r"(a)_(b)", max_groups=1)
    for good_pat in (
        r"\.[0-9]+$",
        r"^ENSG",
        r"_v[0-9]+$",
        r"[\s]+$",
        r"\..*$",
        r"^([A-Za-z0-9]+)_v[0-9]+$",
        r"([|])+",
        r"(\(\))+",
        r"\(\)([a-z]+)",
        r"^[A-Z]{4}[0-9]{2,2}$",
    ):
        assert validate_safe_regex(good_pat) is not None
    assert validate_safe_regex(r"^([A-Za-z0-9]+)_v[0-9]+$").groups == 1

    # 1b. Invalid regex_replace.repl fails loudly with DatasetSpecError / check failure (no unhandled PatternError)
    ds_repl = _build_demo_declarative_dataset(tmp_path / "bad_repl_ds", dataset_id="GSE_BAD_REPL")
    spec_repl = yaml.safe_load((ds_repl / "dataset_spec.yaml").read_text(encoding="utf-8"))
    for bad_repl in (r"\1", r"\g<missing>"):
        spec_repl["matrix"]["feature_id"] = {
            "regex_replace": {"pattern": "Tsc2", "repl": bad_repl},
            "map_to_registry": True,
        }
        _write_yaml(ds_repl / "dataset_spec.yaml", spec_repl)
        res_repl, _ = checker.check_dataset_dir(ds_repl, repo_root=REPO_ROOT, static_only=False)
        assert not res_repl.passed and any("regex_replace" in e for e in res_repl.hard_errors)
        man_repl = yaml.safe_load((ds_repl / "manifest.yaml").read_text(encoding="utf-8"))
        with pytest.raises(DatasetSpecError):
            execute_dataset_spec(ds_repl, ds_repl / "fixtures", man_repl, repo_root=REPO_ROOT)

    # 2. Symlinked dataset_spec.yaml refused
    ds = _build_demo_declarative_dataset(tmp_path / "sym_ds")
    real_spec = tmp_path / "real_spec.yaml"
    shutil.copy(ds / "dataset_spec.yaml", real_spec)
    (ds / "dataset_spec.yaml").unlink()
    (ds / "dataset_spec.yaml").symlink_to(real_spec)
    res_sym, _ = checker.check_dataset_dir(ds, repo_root=REPO_ROOT)
    assert not res_sym.passed and any("symlink" in e.lower() for e in res_sym.hard_errors)

    # 3. FIFO at dataset_spec.yaml fails fast without hanging
    (ds / "dataset_spec.yaml").unlink()
    os.mkfifo(ds / "dataset_spec.yaml")
    res_fifo, _ = checker.check_dataset_dir(ds, repo_root=REPO_ROOT)
    assert not res_fifo.passed

    # 4. Undeclared source in dataset_spec.yaml refused
    ds2 = _build_demo_declarative_dataset(tmp_path / "undec_ds")
    spec2 = yaml.safe_load((ds2 / "dataset_spec.yaml").read_text(encoding="utf-8"))
    spec2["matrix"]["source"] = "secret_undeclared.tsv"
    _write_yaml(ds2 / "dataset_spec.yaml", spec2)
    res_undec, _ = checker.check_dataset_dir(ds2, repo_root=REPO_ROOT, static_only=True)
    assert not res_undec.passed and any("not declared" in e for e in res_undec.hard_errors)

    # 5. Gzip decompression bomb refused with bounded cap
    ds3 = _build_demo_declarative_dataset(tmp_path / "bomb_ds")
    bomb_bytes = gzip.compress(b"A" * 50_000)
    (ds3 / "fixtures" / "raw_counts.tsv.gz").write_bytes(bomb_bytes)
    man3 = yaml.safe_load((ds3 / "manifest.yaml").read_text(encoding="utf-8"))
    man3["sources"][1]["local_name"] = "raw_counts.tsv.gz"
    man3["sources"][1]["sha256"] = _sha256_bytes(bomb_bytes)
    man3["sources"][1]["bytes"] = len(bomb_bytes)
    _write_yaml(ds3 / "manifest.yaml", man3)
    spec3 = yaml.safe_load((ds3 / "dataset_spec.yaml").read_text(encoding="utf-8"))
    spec3["matrix"]["source"] = "raw_counts.tsv.gz"
    _write_yaml(ds3 / "dataset_spec.yaml", spec3)
    with pytest.raises(DatasetSpecError, match="decompression bomb"):
        execute_dataset_spec(ds3, ds3 / "fixtures", man3, repo_root=REPO_ROOT, max_decompressed_bytes=4096)

    # 6. Duplicate matrix column and "inf" value refused loudly
    ds4 = _build_demo_declarative_dataset(tmp_path / "dupcol_ds")
    bad_mat = "gene_symbol\tM01_L1\tM01_L1\nTsc2\t10\t20\n".encode("utf-8")
    (ds4 / "fixtures" / "raw_counts.tsv").write_bytes(bad_mat)
    man4 = yaml.safe_load((ds4 / "manifest.yaml").read_text(encoding="utf-8"))
    man4["sources"][1]["sha256"] = _sha256_bytes(bad_mat)
    man4["sources"][1]["bytes"] = len(bad_mat)
    _write_yaml(ds4 / "manifest.yaml", man4)
    res_dup, _ = checker.check_dataset_dir(ds4, repo_root=REPO_ROOT)
    assert not res_dup.passed and any("duplicate column" in e.lower() for e in res_dup.hard_errors)

    # 7. F8: regex_replace output length capped at MAX_FEATURE_STR_CHARS
    ds_f8 = _build_demo_declarative_dataset(tmp_path / "f8_ds", dataset_id="GSE_F8_01")
    f8_raw = (DEMO_DS / "fixtures" / "raw_counts.tsv").read_bytes().replace(b"\nAtf4\t", b"\n" + (b"a" * 500) + b"\t", 1)
    (ds_f8 / "fixtures" / "raw_counts.tsv").write_bytes(f8_raw)
    man_f8 = yaml.safe_load((ds_f8 / "manifest.yaml").read_text(encoding="utf-8"))
    man_f8["sources"][1]["sha256"] = _sha256_bytes(f8_raw)
    man_f8["sources"][1]["bytes"] = len(f8_raw)
    _write_yaml(ds_f8 / "manifest.yaml", man_f8)
    spec_f8 = yaml.safe_load((ds_f8 / "dataset_spec.yaml").read_text(encoding="utf-8"))
    spec_f8["matrix"]["feature_id"] = {"regex_replace": {"pattern": "a", "repl": "x" * 64}, "map_to_registry": False}
    _write_yaml(ds_f8 / "dataset_spec.yaml", spec_f8)
    with pytest.raises(DatasetSpecError, match="regex_replace"):
        execute_dataset_spec(ds_f8, ds_f8 / "fixtures", man_f8, repo_root=REPO_ROOT)

    # 8. F5: multi-character delimiter fails loudly in load_dataset_spec and check_dataset_dir (never TypeError)
    ds_f5 = _build_demo_declarative_dataset(tmp_path / "f5_ds", dataset_id="GSE_F5_01")
    spec_f5 = yaml.safe_load((ds_f5 / "dataset_spec.yaml").read_text(encoding="utf-8"))
    spec_f5["matrix"]["delimiter"] = "\t\t"
    _write_yaml(ds_f5 / "dataset_spec.yaml", spec_f5)
    man_f5 = yaml.safe_load((ds_f5 / "manifest.yaml").read_text(encoding="utf-8"))
    _, f5_errs = load_dataset_spec(ds_f5, man_f5, REPO_ROOT)
    assert f5_errs
    res_f5, _ = checker.check_dataset_dir(ds_f5, repo_root=REPO_ROOT, static_only=False)
    assert not res_f5.passed

    # 9. dataset_spec.yaml dataset_id mismatch with manifest.yaml refused (kills ck_spec_id_mismatch_ok)
    ds_idmm = _build_demo_declarative_dataset(tmp_path / "idmm_ds", dataset_id="GSE_IDMM_01")
    spec_idmm = yaml.safe_load((ds_idmm / "dataset_spec.yaml").read_text(encoding="utf-8"))
    spec_idmm["dataset_id"] = "GSE_OTHER_ID"
    _write_yaml(ds_idmm / "dataset_spec.yaml", spec_idmm)
    res_idmm, _ = checker.check_dataset_dir(ds_idmm, repo_root=REPO_ROOT, static_only=True)
    assert not res_idmm.passed and any("dataset_id" in e for e in res_idmm.hard_errors)


# ---------------------------------------------------------------------------
# 4. Gate classification, auto-merge, and parse.py hold
# ---------------------------------------------------------------------------


def _make_bare_pr_remote(
    tmp_path: Path,
    base_repo: Path,
    pr_number: int,
    files_to_write: dict[str, bytes],
    *,
    symlinks: dict[str, str] | None = None,
    executables: set[str] | None = None,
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
        if executables and rel in executables:
            p.chmod(0o755)
    for rel, target in (symlinks or {}).items():
        p = work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.symlink_to(target)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", f"PR {pr_number}")
    head_sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", str(remote), f"HEAD:refs/pull/{pr_number}/head")
    blob_shas = {rel: _git(work, "rev-parse", f"HEAD:{rel}") for rel in list(files_to_write) + list(symlinks or {})}
    return str(remote), head_sha, blob_shas


class _FakeGateAPI(gate.GitHubAPI):
    def __init__(
        self,
        pr: dict,
        files: list[dict],
        commit_pulls: dict | None = None,
        comments_by_id: dict[int, dict] | None = None,
    ) -> None:
        super().__init__("Harlan144/Agents4Bio", token="fake-token")
        self.pr = dict(pr)
        self.pr.setdefault("commits", 1)
        self.files = list(files)
        self.commit_pulls = dict(commit_pulls or {})
        self.comments_by_id = dict(comments_by_id or {})
        self.merged_calls: list[dict] = []
        self.dispatched_refs: list[str] = []

    def get_pr(self, pr_number: int) -> dict:
        return self.pr

    def list_pr_files(self, pr_number: int, max_files: int = gate.MAX_PR_FILES) -> list[dict]:
        return list(self.files)

    def get_comment(self, comment_id: int) -> dict:
        return dict(self.comments_by_id[comment_id])

    def get_commit(self, commit_sha: str) -> dict:
        return {"sha": commit_sha, "parents": [], "files": list(self.files)}

    def list_commit_pulls(self, commit_sha: str) -> list[dict]:
        return list(self.commit_pulls.get(commit_sha, []))

    def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict:
        self.merged_calls.append({"pr": pr_number, "sha": sha, "title": title, "message": message})
        return {"merged": True, "sha": "e" * 40}

    def dispatch_pages(self, ref: str = "main") -> None:
        self.dispatched_refs.append(ref)

    def dispatch_trusted_verifications(self, ref: str = "main", inputs: dict | None = None) -> None:
        return None


def _prepare_gate_repo(tmp_path: Path) -> Path:
    repo = _init_repo_with_main(tmp_path / "repo")
    (repo / "scripts").mkdir(exist_ok=True)
    shutil.copy(REPO_ROOT / "scripts" / "check_path_leaks.py", repo / "scripts" / "check_path_leaks.py")
    (repo / "schema").symlink_to(REPO_ROOT / "schema", target_is_directory=True)
    (repo / "registry").symlink_to(REPO_ROOT / "registry", target_is_directory=True)
    return repo


def test_gate_classifies_auto_merges_declarative_and_holds_parse_py(tmp_path: Path) -> None:
    repo = _prepare_gate_repo(tmp_path)
    staged_ds = _build_demo_declarative_dataset(tmp_path / "src_ds", dataset_id="GSE_GATE_01", attributed_to="alice-bio")

    ds_files = {
        f"datasets/GSE_GATE_01/{rel.as_posix()}": (staged_ds / rel).read_bytes()
        for rel in (
            Path("manifest.yaml"),
            Path("dataset_spec.yaml"),
            Path("samples.tsv"),
            Path("contrasts/rapa_vs_veh_liver.yaml"),
            Path("fixtures/raw_counts.tsv"),
        )
    }

    # 1. Pure declarative dataset_add passes full real stage_runner (check_dataset_dir + parse_dataset_to_tables + run_models_from_tables + leak check) and merges!
    r_ok, sha_ok, shas_ok = _make_bare_pr_remote(tmp_path, repo, 101, ds_files)
    files_ok = [{"filename": k, "status": "added", "sha": shas_ok[k]} for k in sorted(ds_files)]
    pr_ok = {
        "number": 101,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": sha_ok},
        "user": {"login": "alice-bio", "id": 1001},
        "changed_files": len(files_ok),
        "body": "Dataset: GSE_GATE_01\nBlocked: none\n",
    }
    api_ok = _FakeGateAPI(
        pr_ok,
        files_ok,
        comments_by_id={
            999: {
                "id": 999,
                "body": f"Approved @{sha_ok}",
                "user": {"login": "Harlan144"},
                "author_association": "OWNER",
            }
        },
    )
    verdict_path = tmp_path / "verdict_101.json"
    out = gate.run_check(
        api_ok,
        repo,
        101,
        "pull_request_target",
        expected_sha=sha_ok,
        remote_url=r_ok,
        allow_local_remote=True,
        verdict_out=verdict_path,
    )
    assert out is not None and out["verdict"] == "merge", gate.decode_summary(out["summary_b64"])
    v_payload = json.loads(verdict_path.read_text(encoding="utf-8"))
    assert v_payload["dataset_id"] == "GSE_GATE_01" and v_payload["approval_comment_id"] is None
    v_rec = mw.validate_verdict_record(v_payload)
    assert v_rec.dataset_id == "GSE_GATE_01"
    # Valid a4b-approve issue_comment on dataset_add and dataset_edit MUST return None (never auto-merge; kills chk_issue_comment_ok)
    api_ok.comments_by_id[1000] = {
        "id": 1000,
        "body": f"a4b-approve {sha_ok}",
        "user": {"login": "Harlan144", "id": 1},
        "author_association": "OWNER",
    }
    assert gate.run_check(api_ok, repo, 101, "issue_comment", comment_id=1000, remote_url=r_ok, allow_local_remote=True) is None
    with pytest.raises(gate.GateError, match="never merged"):
        gate.run_merge(api_ok, repo, 101, sha_ok, "issue_comment", comment_id=1000, remote_url=r_ok, allow_local_remote=True)

    # Missing/wrong Dataset: body line flags on check (chk_body_flag_off) and refuses on merge (mrg_body_off)
    pr_no_body = {**pr_ok, "body": "No dataset line\n"}
    out_nobody = gate.run_check(
        _FakeGateAPI(pr_no_body, files_ok), repo, 101, "pull_request_target",
        expected_sha=sha_ok, remote_url=r_ok, allow_local_remote=True,
    )
    assert out_nobody is not None and out_nobody["verdict"] == "flag"
    with pytest.raises(gate.GateError, match="body rules"):
        gate.run_merge(_FakeGateAPI(pr_no_body, files_ok), repo, 101, sha_ok, "pull_request_target", remote_url=r_ok, allow_local_remote=True)

    # body_dataset_any + body_blocked_ok unit guards
    assert gate.check_dataset_body_rules("Dataset: WRONG_ID\n", "GSE_GATE_01")
    assert gate.check_dataset_body_rules("Dataset: GSE_GATE_01\nBlocked: missing metadata\n", "GSE_GATE_01")
    assert gate.check_dataset_body_rules("Dataset: GSE_GATE_01\nBlocked: none\n", "GSE_GATE_01") == []

    # Attributed_to / provenance.contributor_id / samples.tsv kind mismatches fail loudly (kills chk_attr_ok, chk_contrib_id_ok, chk_samples_kind_ok)
    pr_wrong_author = {**pr_ok, "user": {"login": "bob-other", "id": 1001}}
    out_wrong_attr = gate.run_check(
        _FakeGateAPI(pr_wrong_author, files_ok), repo, 101, "pull_request_target",
        expected_sha=sha_ok, remote_url=r_ok, allow_local_remote=True,
    )
    assert out_wrong_attr is not None and out_wrong_attr["verdict"] == "fail"

    bad_uid_files = dict(ds_files)
    bad_uid_spec = yaml.safe_load(bad_uid_files["datasets/GSE_GATE_01/dataset_spec.yaml"].decode("utf-8"))
    bad_uid_spec["provenance"] = {"contributor": "alice-bio", "contributor_id": 9999}
    bad_uid_files["datasets/GSE_GATE_01/dataset_spec.yaml"] = yaml.safe_dump(bad_uid_spec, sort_keys=False).encode("utf-8")
    r_uid, sha_uid, shas_uid = _make_bare_pr_remote(tmp_path, repo, 106, bad_uid_files)
    files_uid = [{"filename": k, "status": "added", "sha": shas_uid[k]} for k in sorted(bad_uid_files)]
    pr_uid = {**pr_ok, "number": 106, "head": {"sha": sha_uid}, "changed_files": len(files_uid)}
    out_uid = gate.run_check(
        _FakeGateAPI(pr_uid, files_uid), repo, 106, "pull_request_target",
        expected_sha=sha_uid, remote_url=r_uid, allow_local_remote=True,
    )
    assert out_uid is not None and out_uid["verdict"] == "fail"
    assert any("contributor_id" in r for r in gate.decode_summary(out_uid["summary_b64"])["reasons"])

    bad_kind_files = dict(ds_files)
    bad_kind_man = yaml.safe_load(bad_kind_files["datasets/GSE_GATE_01/manifest.yaml"].decode("utf-8"))
    bad_kind_man["sources"][0]["kind"] = "remote_file"
    bad_kind_man["sources"][0]["url"] = "https://example.org/samples.tsv"
    bad_kind_files["datasets/GSE_GATE_01/manifest.yaml"] = yaml.safe_dump(bad_kind_man, sort_keys=False).encode("utf-8")
    r_skind, sha_skind, shas_skind = _make_bare_pr_remote(tmp_path, repo, 107, bad_kind_files)
    files_skind = [{"filename": k, "status": "added", "sha": shas_skind[k]} for k in sorted(bad_kind_files)]
    pr_skind = {**pr_ok, "number": 107, "head": {"sha": sha_skind}, "changed_files": len(files_skind)}
    out_skind = gate.run_check(
        _FakeGateAPI(pr_skind, files_skind), repo, 107, "pull_request_target",
        expected_sha=sha_skind, remote_url=r_skind, allow_local_remote=True,
    )
    assert out_skind is not None and out_skind["verdict"] == "fail"
    assert any("contributor_sample_sheet" in r for r in gate.decode_summary(out_skind["summary_b64"])["reasons"])

    # Head tree extra file on dataset_add omitted from API file list -> fail (kills fetch_add_tree_any)
    extra_tree_files = dict(ds_files)
    extra_tree_files["datasets/GSE_GATE_01/fixtures/sneaky.tsv"] = b"a\tb\n1\t2\n"
    r_xtree, sha_xtree, shas_xtree = _make_bare_pr_remote(tmp_path, repo, 108, extra_tree_files)
    files_xtree = [{"filename": k, "status": "added", "sha": shas_xtree[k]} for k in sorted(ds_files)]
    pr_xtree = {**pr_ok, "number": 108, "head": {"sha": sha_xtree}, "changed_files": len(files_xtree)}
    out_xtree = gate.run_check(
        _FakeGateAPI(pr_xtree, files_xtree), repo, 108, "pull_request_target",
        expected_sha=sha_xtree, remote_url=r_xtree, allow_local_remote=True,
    )
    assert out_xtree is not None and out_xtree["verdict"] == "fail"

    merge_out = gate.run_merge(api_ok, repo, 101, sha_ok, "pull_request_target", remote_url=r_ok, allow_local_remote=True)
    assert merge_out["merged"] == "true"
    assert len(api_ok.merged_calls) == 1
    assert "Add declarative dataset GSE_GATE_01" in api_ok.merged_calls[0]["title"]

    # 2. parse.py PR (no dataset_spec.yaml) MUST classify as flag (needs-owner) and NEVER auto-merge!
    cls_py = gate.classify_pr_files(
        [
            {"filename": "datasets/GSE_PY_01/manifest.yaml", "status": "added"},
            {"filename": "datasets/GSE_PY_01/parse.py", "status": "added"},
            {"filename": "datasets/GSE_PY_01/contrasts/c1.yaml", "status": "added"},
        ],
        3,
        repo,
    )
    assert cls_py.kind == "flag"
    assert any("parse.py" in r for r in cls_py.reasons)

    # Multiple dataset folders in one PR -> fail (kills cls_multi_folder_ok)
    cls_multi = gate.classify_pr_files(
        [
            {"filename": "datasets/GSE_A/manifest.yaml", "status": "added"},
            {"filename": "datasets/GSE_A/dataset_spec.yaml", "status": "added"},
            {"filename": "datasets/GSE_A/contrasts/c1.yaml", "status": "added"},
            {"filename": "datasets/GSE_B/manifest.yaml", "status": "added"},
            {"filename": "datasets/GSE_B/dataset_spec.yaml", "status": "added"},
            {"filename": "datasets/GSE_B/contrasts/c1.yaml", "status": "added"},
        ],
        6,
        repo,
    )
    assert cls_multi.kind == "fail"

    # F6: unsafe '..' and '.' dataset_id rejected consistently in gate and worker
    for bad_ds_id in ("a..b", "a.b"):
        cls_bad_id = gate.classify_pr_files(
            [
                {"filename": f"datasets/{bad_ds_id}/manifest.yaml", "status": "added"},
                {"filename": f"datasets/{bad_ds_id}/dataset_spec.yaml", "status": "added"},
                {"filename": f"datasets/{bad_ds_id}/contrasts/x.yaml", "status": "added"},
            ],
            3,
            repo,
        )
        assert cls_bad_id.kind == "fail"
        assert gate.check_dataset_body_rules(f"Dataset: {bad_ds_id}\n", bad_ds_id)

    # 3. Mixing dataset_spec.yaml + parse.py (or arbitrary .py) -> fail!
    cls_mix = gate.classify_pr_files(
        [
            {"filename": "datasets/GSE_MIX_01/manifest.yaml", "status": "added"},
            {"filename": "datasets/GSE_MIX_01/dataset_spec.yaml", "status": "added"},
            {"filename": "datasets/GSE_MIX_01/parse.py", "status": "added"},
            {"filename": "datasets/GSE_MIX_01/contrasts/c1.yaml", "status": "added"},
        ],
        4,
        repo,
    )
    assert cls_mix.kind == "fail"

    cls_arb_py = gate.classify_pr_files(
        [
            {"filename": "datasets/GSE_MIX_02/manifest.yaml", "status": "added"},
            {"filename": "datasets/GSE_MIX_02/dataset_spec.yaml", "status": "added"},
            {"filename": "datasets/GSE_MIX_02/helper.py", "status": "added"},
            {"filename": "datasets/GSE_MIX_02/contrasts/c1.yaml", "status": "added"},
        ],
        4,
        repo,
    )
    assert cls_arb_py.kind == "fail"

    # 4. Unpinned fixture, symlinked blob, and disallowed .xlsx in fixtures -> fail!
    bad_files = dict(ds_files)
    bad_files["datasets/GSE_GATE_01/fixtures/extra_unpinned.tsv"] = b"a\tb\n1\t2\n"
    r_unpin, sha_unpin, shas_unpin = _make_bare_pr_remote(tmp_path, repo, 102, bad_files)
    files_unpin = [{"filename": k, "status": "added", "sha": shas_unpin[k]} for k in sorted(bad_files)]
    pr_unpin = {**pr_ok, "number": 102, "head": {"sha": sha_unpin}, "changed_files": len(files_unpin)}
    out_unpin = gate.run_check(
        _FakeGateAPI(pr_unpin, files_unpin), repo, 102, "pull_request_target",
        expected_sha=sha_unpin, remote_url=r_unpin, allow_local_remote=True,
    )
    assert out_unpin is not None and out_unpin["verdict"] == "fail"
    assert any("not pinned" in r for r in gate.decode_summary(out_unpin["summary_b64"])["reasons"])

    r_sym, sha_sym, shas_sym = _make_bare_pr_remote(
        tmp_path, repo, 103,
        {k: v for k, v in ds_files.items() if not k.endswith("samples.tsv")},
        symlinks={"datasets/GSE_GATE_01/samples.tsv": "/etc/passwd"},
    )
    files_sym = [{"filename": k, "status": "added", "sha": shas_sym[k]} for k in sorted(ds_files)]
    pr_sym = {**pr_ok, "number": 103, "head": {"sha": sha_sym}, "changed_files": len(files_sym)}
    out_sym = gate.run_check(
        _FakeGateAPI(pr_sym, files_sym), repo, 103, "pull_request_target",
        expected_sha=sha_sym, remote_url=r_sym, allow_local_remote=True,
    )
    assert out_sym is not None and out_sym["verdict"] == "fail"

    # 5. dataset_edit: own edit merges, third-party edit flags to needs-owner
    for rel, content in ds_files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
    _git(repo, "add", "datasets/GSE_GATE_01")
    _git(repo, "commit", "-qm", "Land GSE_GATE_01")
    add_sha = _git(repo, "rev-parse", "HEAD")
    commit_pulls = {
        add_sha: [{"number": 101, "merged_at": "2026-12-12T00:00:00Z", "merge_commit_sha": add_sha, "user": {"login": "alice-bio", "id": 1001}}],
    }
    edited_contrast = yaml.safe_load(ds_files["datasets/GSE_GATE_01/contrasts/rapa_vs_veh_liver.yaml"].decode("utf-8"))
    edited_contrast["question_title"] = "Updated declarative question title"
    ed_bytes = yaml.safe_dump(edited_contrast, sort_keys=False).encode("utf-8")
    r_ed, sha_ed, shas_ed = _make_bare_pr_remote(
        tmp_path, repo, 104, {"datasets/GSE_GATE_01/contrasts/rapa_vs_veh_liver.yaml": ed_bytes}
    )
    files_ed = [{"filename": "datasets/GSE_GATE_01/contrasts/rapa_vs_veh_liver.yaml", "status": "modified", "sha": shas_ed["datasets/GSE_GATE_01/contrasts/rapa_vs_veh_liver.yaml"]}]
    pr_ed_alice = {
        "number": 104, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": sha_ed},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": 1, "body": "Dataset: GSE_GATE_01\n",
    }
    api_ed_alice = _FakeGateAPI(pr_ed_alice, files_ed, commit_pulls=commit_pulls)
    verdict_ed_path = tmp_path / "verdict_104.json"
    out_ed_alice = gate.run_check(
        api_ed_alice,
        repo,
        104,
        "pull_request_target",
        expected_sha=sha_ed,
        remote_url=r_ed,
        allow_local_remote=True,
        verdict_out=verdict_ed_path,
    )
    assert out_ed_alice is not None and out_ed_alice["verdict"] == "merge"
    assert json.loads(verdict_ed_path.read_text(encoding="utf-8"))["dataset_id"] == "GSE_GATE_01"

    pr_ed_bob = {**pr_ed_alice, "user": {"login": "bob-other", "id": 2002}}
    verdict_bob_path = tmp_path / "verdict_104_bob.json"
    out_ed_bob = gate.run_check(
        _FakeGateAPI(pr_ed_bob, files_ed, commit_pulls=commit_pulls),
        repo,
        104,
        "pull_request_target",
        expected_sha=sha_ed,
        remote_url=r_ed,
        allow_local_remote=True,
        verdict_out=verdict_bob_path,
    )
    assert out_ed_bob is not None and out_ed_bob["verdict"] == "flag"
    assert json.loads(verdict_bob_path.read_text(encoding="utf-8"))["approval_comment_id"] is None
    # Non-owner dataset_edit MUST also be refused by run_merge (kills mrg_edit_owner_ok)
    with pytest.raises(gate.GateError, match="dataset_edit"):
        gate.run_merge(
            _FakeGateAPI(pr_ed_bob, files_ed, commit_pulls=commit_pulls),
            repo,
            104,
            sha_ed,
            "pull_request_target",
            remote_url=r_ed,
            allow_local_remote=True,
        )
    # Valid a4b-approve issue_comment on dataset_edit returns None (kills chk_issue_comment_ok on edit)
    assert (
        gate.run_check(
            _FakeGateAPI(
                pr_ed_bob,
                files_ed,
                commit_pulls=commit_pulls,
                comments_by_id={
                    1001: {
                        "id": 1001,
                        "body": f"a4b-approve {sha_ed}",
                        "user": {"login": "Harlan144", "id": 1},
                        "author_association": "OWNER",
                    }
                },
            ),
            repo,
            104,
            "issue_comment",
            comment_id=1001,
            remote_url=r_ed,
            allow_local_remote=True,
        )
        is None
    )

    # Head tree deleting/extra file on dataset_edit -> fail (kills fetch_edit_tree_any)
    r_ed_badtree, sha_ed_badtree, shas_ed_badtree = _make_bare_pr_remote(
        tmp_path,
        repo,
        109,
        {
            "datasets/GSE_GATE_01/contrasts/rapa_vs_veh_liver.yaml": ed_bytes,
            "datasets/GSE_GATE_01/fixtures/unlisted_extra.tsv": b"x\ty\n1\t2\n",
        },
    )
    files_ed_badtree = [
        {
            "filename": "datasets/GSE_GATE_01/contrasts/rapa_vs_veh_liver.yaml",
            "status": "modified",
            "sha": shas_ed_badtree["datasets/GSE_GATE_01/contrasts/rapa_vs_veh_liver.yaml"],
        }
    ]
    pr_ed_badtree = {**pr_ed_alice, "number": 109, "head": {"sha": sha_ed_badtree}}
    out_ed_badtree = gate.run_check(
        _FakeGateAPI(pr_ed_badtree, files_ed_badtree, commit_pulls=commit_pulls),
        repo,
        109,
        "pull_request_target",
        expected_sha=sha_ed_badtree,
        remote_url=r_ed_badtree,
        allow_local_remote=True,
    )
    assert out_ed_badtree is not None and out_ed_badtree["verdict"] == "fail"

    # 6. Early-return fail path with verdict_out does not hit NameError on approved_by_comment
    fail_verdict_path = tmp_path / "verdict_fail_base.json"
    api_bad_base = _FakeGateAPI(
        {
            "number": 105,
            "state": "open",
            "draft": False,
            "base": {"ref": "dev"},
            "head": {"sha": sha_ed},
            "user": {"login": "alice-bio", "id": 1001},
            "changed_files": 1,
            "commits": 1,
            "body": "Dataset: GSE_GATE_01\n",
        },
        [],
    )
    out_bad_base = gate.run_check(api_bad_base, repo, 105, "pull_request_target", verdict_out=fail_verdict_path)
    assert out_bad_base is not None and out_bad_base["verdict"] == "fail"
    assert json.loads(fail_verdict_path.read_text(encoding="utf-8"))["approval_comment_id"] is None


# ---------------------------------------------------------------------------
# 5. Contributor points hook (_dataset_spec_counts_by_login)
# ---------------------------------------------------------------------------


def test_dataset_spec_counts_by_login_credits_verified_and_excludes_maintainers_and_failures(tmp_path: Path) -> None:
    ds_root = tmp_path / "datasets"
    ds_root.mkdir()

    # 1. Valid declarative dataset attributed to Alice_Bio + 2nd distinct valid dataset -> 2 counts under casefold
    _build_demo_declarative_dataset(ds_root, dataset_id="GSE_PTS_01", attributed_to="Alice_Bio")
    ds2 = _build_demo_declarative_dataset(ds_root, dataset_id="GSE_PTS_02", attributed_to="alice_bio")
    ds2_counts = (DEMO_DS / "fixtures" / "raw_counts.tsv").read_bytes().replace(b"\nAtf4\t367\t", b"\nAtf4\t368\t", 1)
    (ds2 / "fixtures" / "raw_counts.tsv").write_bytes(ds2_counts)
    man2 = yaml.safe_load((ds2 / "manifest.yaml").read_text(encoding="utf-8"))
    man2["sources"][1]["sha256"] = _sha256_bytes(ds2_counts)
    man2["sources"][1]["bytes"] = len(ds2_counts)
    _write_yaml(ds2 / "manifest.yaml", man2)

    # 1b. F3: byte-identical dataset copy under a new dataset_id does NOT earn a duplicate credit
    _build_demo_declarative_dataset(ds_root, dataset_id="GSE_PTS_COPY", attributed_to="alice_bio")

    # 2. Valid declarative dataset attributed to excluded maintainer Harlan144 -> 0 credit
    _build_demo_declarative_dataset(ds_root, dataset_id="GSE_PTS_EXCL", attributed_to="Harlan144")

    # 3. Failing dataset (tampered counts SHA256) attributed to Bob -> 0 credit
    bad_ds = _build_demo_declarative_dataset(ds_root, dataset_id="GSE_PTS_FAIL", attributed_to="bob-fail")
    (bad_ds / "fixtures" / "raw_counts.tsv").write_text("tampered\n", encoding="utf-8")

    # 4. parse.py adapter dataset (even if attributed) -> 0 credit
    py_ds = _build_demo_declarative_dataset(ds_root, dataset_id="GSE_PTS_PY", attributed_to="carol-py")
    (py_ds / "parse.py").write_text("def load_dataset(d): return None, None\n", encoding="utf-8")

    # 5. F2: NO git-author fallback when attributed_to/provenance are absent; strict provenance.contributor works
    git_repo = _init_repo_with_main(tmp_path / "git_ds_repo")
    git_ds_root = git_repo / "datasets"
    git_ds_root.mkdir()
    git_papers_root = git_repo / "papers"
    git_papers_root.mkdir(exist_ok=True)
    _build_demo_declarative_dataset(git_ds_root, dataset_id="GSE_PTS_GIT", attributed_to=None)
    _git(git_repo, "config", "user.name", "spoofed-author-x")
    _git(git_repo, "config", "user.email", "user@example.org")
    _git(git_repo, "add", "datasets/GSE_PTS_GIT")
    _git(git_repo, "commit", "-qm", "Add GSE_PTS_GIT")

    counts = count_dataset_specs_by_login(tmp_path / "papers", set(), datasets_root=ds_root, repo_root=REPO_ROOT)
    assert counts == {"alice_bio": ("Alice_Bio", 2)}

    git_counts_none = count_dataset_specs_by_login(git_papers_root, {git_papers_root / "x"}, repo_root=REPO_ROOT)
    assert git_counts_none == {}

    # With strict provenance.contributor, auto-derived datasets_root credits provenance contributor
    prov_ds = _build_demo_declarative_dataset(git_ds_root, dataset_id="GSE_PTS_PROV", attributed_to=None)
    spec_prov = yaml.safe_load((prov_ds / "dataset_spec.yaml").read_text(encoding="utf-8"))
    spec_prov["provenance"] = {"contributor": "dana-prov", "contributor_id": 4444}
    _write_yaml(prov_ds / "dataset_spec.yaml", spec_prov)
    git_counts = count_dataset_specs_by_login(git_papers_root, {git_papers_root / "x"}, repo_root=REPO_ROOT)
    assert git_counts == {"dana-prov": ("dana-prov", 1)}


def test_duplicate_yaml_keys_checker_read_yaml_and_strip_whitespace_consistency(tmp_path: Path) -> None:
    # 1. Duplicate YAML keys in dataset_spec.yaml refused by _StrictSpecYamlLoader
    ds = _build_demo_declarative_dataset(tmp_path / "dup_ds", dataset_id="GSE_DUP_01")
    manifest = yaml.safe_load((ds / "manifest.yaml").read_text(encoding="utf-8"))
    orig_spec = (ds / "dataset_spec.yaml").read_text(encoding="utf-8")
    (ds / "dataset_spec.yaml").write_text(
        orig_spec + "\nattributed_to: victim\nattributed_to: attacker\n",
        encoding="utf-8",
    )
    _, errs = load_dataset_spec(ds, manifest, REPO_ROOT)
    assert errs and any("duplicate key" in e.lower() for e in errs)

    # 2. checker._read_yaml refuses YAML alias bombs, depth > 12, and >64-char ints
    alias_yaml = tmp_path / "alias.yaml"
    alias_yaml.write_text("a: &x ['lol', 'lol']\nb: *x\n", encoding="utf-8")
    doc, err = checker._read_yaml(alias_yaml, "alias.yaml")
    assert doc is None and err is not None and "alias" in err.lower()

    deep_yaml = tmp_path / "deep.yaml"
    deep_yaml.write_text("a:\n" + "".join("  " * i + f"k{i}:\n" for i in range(1, 15)) + "  " * 15 + "v: 1\n", encoding="utf-8")
    doc_d, err_d = checker._read_yaml(deep_yaml, "deep.yaml")
    assert doc_d is None and err_d is not None and "depth" in err_d.lower()

    big_int_yaml = tmp_path / "bigint.yaml"
    big_int_yaml.write_text("x: " + ("9" * 70) + "\n", encoding="utf-8")
    doc_i, err_i = checker._read_yaml(big_int_yaml, "bigint.yaml")
    assert doc_i is None and err_i is not None and "64" in err_i

    # 3. strip_whitespace: false + map_to_registry: true preserves unstripped IDs without Internal error or silent strip
    ds_ws = _build_demo_declarative_dataset(tmp_path / "ws_ds", dataset_id="GSE_WS_01")
    raw_lines = (ds_ws / "fixtures" / "raw_counts.tsv").read_text(encoding="utf-8").splitlines()
    # Pad one feature ID with surrounding whitespace
    parts = raw_lines[1].split("\t")
    padded_feat = f" {parts[0]} "
    raw_lines[1] = "\t".join([padded_feat] + parts[1:])
    new_raw = ("\n".join(raw_lines) + "\n").encode("utf-8")
    (ds_ws / "fixtures" / "raw_counts.tsv").write_bytes(new_raw)
    man_ws = yaml.safe_load((ds_ws / "manifest.yaml").read_text(encoding="utf-8"))
    man_ws["sources"][1]["sha256"] = _sha256_bytes(new_raw)
    man_ws["sources"][1]["bytes"] = len(new_raw)
    _write_yaml(ds_ws / "manifest.yaml", man_ws)
    spec_ws = yaml.safe_load((ds_ws / "dataset_spec.yaml").read_text(encoding="utf-8"))
    spec_ws["matrix"]["feature_id"] = {"strip_whitespace": False, "map_to_registry": True}
    _write_yaml(ds_ws / "dataset_spec.yaml", spec_ws)
    _, mat_ws, _ = execute_dataset_spec(ds_ws, ds_ws / "fixtures", man_ws, repo_root=REPO_ROOT)
    assert f"UNRESOLVED:{padded_feat}" in mat_ws.index

    # Whitespace-only feature ID under strip_whitespace: false + map_to_registry: true fails loudly
    raw_lines_blank = list(raw_lines)
    raw_lines_blank[1] = "\t".join(["   "] + parts[1:])
    blank_bytes = ("\n".join(raw_lines_blank) + "\n").encode("utf-8")
    (ds_ws / "fixtures" / "raw_counts.tsv").write_bytes(blank_bytes)
    man_ws["sources"][1]["sha256"] = _sha256_bytes(blank_bytes)
    man_ws["sources"][1]["bytes"] = len(blank_bytes)
    _write_yaml(ds_ws / "manifest.yaml", man_ws)
    with pytest.raises(DatasetSpecError, match="Whitespace-only"):
        execute_dataset_spec(ds_ws, ds_ws / "fixtures", man_ws, repo_root=REPO_ROOT)


def test_merge_worker_dataset_id_sticky_comment_and_batch_transitions(tmp_path: Path) -> None:
    head_sha = "a" * 40
    base_0 = "b" * 40
    base_1 = "c" * 40

    # 1. validate_verdict_record preserves dataset_id and rejects unsafe dataset_id
    rec = mw.validate_verdict_record(
        {
            "pr_number": 77,
            "head_sha": head_sha,
            "checker_main_sha": base_0,
            "verdict": "merge",
            "mode": "dataset_add",
            "dataset_id": "GSE_GATE_99",
        }
    )
    assert rec.dataset_id == "GSE_GATE_99"
    for bad_id in ("../evil", "a..b", "a.b", "GSE bad", "_GSE"):
        with pytest.raises(mw.MergeWorkerError, match="dataset_id"):
            mw.validate_verdict_record(
                {
                    "pr_number": 77,
                    "head_sha": head_sha,
                    "checker_main_sha": base_0,
                    "verdict": "merge",
                    "dataset_id": bad_id,
                }
            )

    # 1b. _check_base_move git/compare diff catches base move touching target dataset (kills mw_base_move_dataset_off)
    class _FakeCompareAPI:
        def compare_commits(self, _a: str, _b: str) -> dict:
            return {"status": "ahead", "files": [{"filename": "datasets/GSE_GATE_99/samples.tsv"}]}

    ok_cmp, reason_cmp, _ = mw._check_base_move(_FakeCompareAPI(), None, rec, base_1, base_0, {})
    assert not ok_cmp and reason_cmp == "stale_base"

    # 2. _record_pr_outcome renders dataset_id in sticky comment (never empty '')
    posted: list[str] = []

    class _FakeOutcomeAPI:
        def list_issue_comments(self, _pr: int, _total: int | None = None) -> list[dict]:
            return []

        def create_comment(self, _pr: int, body: str) -> None:
            posted.append(body)

    mw._record_pr_outcome(
        _FakeOutcomeAPI(),
        rec,
        outcome_kind="merged",
        pmcid="",
        mode="dataset_add",
        dataset_id="GSE_GATE_99",
    )
    assert len(posted) == 1
    assert "(`GSE_GATE_99`, `" in posted[0]
    assert "(``" not in posted[0]

    # 3. _check_base_move catches same-dataset overlap in batch_transitions
    batch = {
        base_0: {
            "next_base": base_1,
            "pmcid": "",
            "dataset_id": "GSE_GATE_99",
            "files": {"datasets/GSE_GATE_99/manifest.yaml"},
            "pmid": None,
            "doi": None,
        }
    }
    ok, reason, detail = mw._check_base_move(None, None, rec, base_1, base_0, batch)
    assert not ok and reason == "stale_base" and "GSE_GATE_99" in detail

    # Non-overlapping dataset passes batch_transitions check
    rec_other = mw.validate_verdict_record(
        {
            "pr_number": 78,
            "head_sha": head_sha,
            "checker_main_sha": base_0,
            "verdict": "merge",
            "mode": "dataset_add",
            "dataset_id": "GSE_OTHER_01",
        }
    )
    ok_other, _, _ = mw._check_base_move(None, None, rec_other, base_1, base_0, batch)
    assert ok_other

    # 4. Step summary formats dataset_id cleanly
    summary_md = mw._format_step_summary(
        {
            "status": "ok",
            "queued_count": 1,
            "merged_count": 1,
            "skipped_count": 0,
            "errored_count": 0,
            "pages_dispatched": False,
            "merged": [{"pr_number": 77, "dataset_id": "GSE_GATE_99", "head_sha": head_sha, "merge_sha": base_1}],
            "skipped": [],
            "errored": [],
        }
    )
    assert "`GSE_GATE_99`" in summary_md


# ---------------------------------------------------------------------------
# 6. F1 exclusions parity, F11 mutant coverage, and B1/F7 subprocess limits
# ---------------------------------------------------------------------------


def test_declarative_drop_knobs_record_exclusions_and_refuse_numeric_na(tmp_path: Path) -> None:
    sample_lines = (DEMO_DS / "fixtures" / "sample_sheet.tsv").read_text(encoding="utf-8").splitlines()
    samples_minus_one = ("\n".join(ln for ln in sample_lines if not ln.startswith("M10_L2\t")) + "\n").encode("utf-8")

    # 1. comment_prefix writes feature_row exclusion
    ds_cmt = _build_demo_declarative_dataset(tmp_path / "cmt", dataset_id="GSE_F1_CMT")
    spec_cmt = yaml.safe_load((ds_cmt / "dataset_spec.yaml").read_text(encoding="utf-8"))
    spec_cmt["matrix"]["comment_prefix"] = "Gdf"
    _write_yaml(ds_cmt / "dataset_spec.yaml", spec_cmt)
    man_cmt = yaml.safe_load((ds_cmt / "manifest.yaml").read_text(encoding="utf-8"))
    _, mat_cmt, excl_cmt = execute_dataset_spec(ds_cmt, ds_cmt / "fixtures", man_cmt, repo_root=REPO_ROOT)
    assert mat_cmt.shape[0] < 43
    assert any(e["kind"] == "feature_row" and e["reason"] == "comment_prefix_skipped" for e in excl_cmt)

    # 2. require_exact_sample_match: false writes matrix_column exclusion (wide) and feature_row exclusion (long)
    ds_req = _build_demo_declarative_dataset(tmp_path / "req", dataset_id="GSE_F1_REQ")
    (ds_req / "samples.tsv").write_bytes(samples_minus_one)
    man_req = yaml.safe_load((ds_req / "manifest.yaml").read_text(encoding="utf-8"))
    man_req["expected_sample_count"] = 19
    man_req["sources"][0]["sha256"] = _sha256_bytes(samples_minus_one)
    man_req["sources"][0]["bytes"] = len(samples_minus_one)
    _write_yaml(ds_req / "manifest.yaml", man_req)
    spec_req = yaml.safe_load((ds_req / "dataset_spec.yaml").read_text(encoding="utf-8"))
    # Default require_exact_sample_match=true fails loudly (kills require_exact_off)
    with pytest.raises(DatasetSpecError, match="unmapped columns"):
        execute_dataset_spec(ds_req, ds_req / "fixtures", man_req, repo_root=REPO_ROOT)
    spec_req["samples"]["require_exact_sample_match"] = False
    _write_yaml(ds_req / "dataset_spec.yaml", spec_req)
    _, mat_req, excl_req = execute_dataset_spec(ds_req, ds_req / "fixtures", man_req, repo_root=REPO_ROOT)
    assert mat_req.shape[1] == 19
    assert any(e["kind"] == "matrix_column" and e["id"] == "M10_L2" and e["reason"] == "unmatched_matrix_column" for e in excl_req)

    # Long layout unmatched sample row with require_exact_sample_match: false
    ds_long_req = tmp_path / "long_req" / "GSE_F1_LONG"
    (ds_long_req / "contrasts").mkdir(parents=True)
    (ds_long_req / "fixtures").mkdir(parents=True)
    (ds_long_req / "samples.tsv").write_text(
        "sample_id\trep\tarm\nS1\tU1\tcase\nS2\tU2\tcase\nS3\tU3\tcase\nC1\tU4\tctrl\nC2\tU5\tctrl\nC3\tU6\tctrl\n",
        encoding="utf-8",
    )
    long_csv = (
        "gene,sample,val\n"
        + "\n".join(f"ENSMUSG00000042406,{s},5.0" for s in ("S1", "S2", "S3", "C1", "C2", "C3", "EXTRA_S"))
        + "\n"
    ).encode("utf-8")
    (ds_long_req / "fixtures" / "long.csv").write_bytes(long_csv)
    ls_b = (ds_long_req / "samples.tsv").read_bytes()
    man_lr = {
        "schema_version": "0.1",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "dataset_id": "GSE_F1_LONG",
        "taxon": "NCBITaxon:10090",
        "modality": "OBI:0001271",
        "declared_scale": "tpm",
        "unit_of_replication": "animal",
        "replicate_unit_evidence": "repository_metadata",
        "expected_sample_count": 6,
        "sources": [
            {"kind": "contributor_sample_sheet", "url": None, "local_name": "samples.tsv", "sha256": _sha256_bytes(ls_b), "bytes": len(ls_b)},
            {"kind": "remote_file", "url": "https://example.org/long.csv", "local_name": "long.csv", "sha256": _sha256_bytes(long_csv), "bytes": len(long_csv)},
        ],
        "dataset_spec": "dataset_spec.yaml",
    }
    _write_yaml(ds_long_req / "manifest.yaml", man_lr)
    _write_yaml(
        ds_long_req / "dataset_spec.yaml",
        {
            "schema_version": "0.1",
            "dataset_id": "GSE_F1_LONG",
            "samples": {
                "source": "samples.tsv",
                "sample_id_column": "sample_id",
                "replicate_unit_column": "rep",
                "require_exact_sample_match": False,
            },
            "matrix": {
                "source": "long.csv",
                "format": "csv",
                "layout": "long_to_wide",
                "feature_column": "gene",
                "sample_column": "sample",
                "value_column": "val",
            },
        },
    )
    _, _, excl_lr = execute_dataset_spec(ds_long_req, ds_long_req / "fixtures", man_lr, repo_root=REPO_ROOT)
    assert any(e["kind"] == "feature_row" and e["reason"] == "unmatched_sample_row" for e in excl_lr)

    # 3. drop_columns writes matrix_column exclusion
    ds_drop = _build_demo_declarative_dataset(tmp_path / "drop", dataset_id="GSE_F1_DROP")
    (ds_drop / "samples.tsv").write_bytes(samples_minus_one)
    man_drop = yaml.safe_load((ds_drop / "manifest.yaml").read_text(encoding="utf-8"))
    man_drop["expected_sample_count"] = 19
    man_drop["sources"][0]["sha256"] = _sha256_bytes(samples_minus_one)
    man_drop["sources"][0]["bytes"] = len(samples_minus_one)
    _write_yaml(ds_drop / "manifest.yaml", man_drop)
    spec_drop = yaml.safe_load((ds_drop / "dataset_spec.yaml").read_text(encoding="utf-8"))
    spec_drop["matrix"]["drop_columns"] = ["M10_L2"]
    _write_yaml(ds_drop / "dataset_spec.yaml", spec_drop)
    _, mat_drop, excl_drop = execute_dataset_spec(ds_drop, ds_drop / "fixtures", man_drop, repo_root=REPO_ROOT)
    assert mat_drop.shape[1] == 19
    assert any(e["kind"] == "matrix_column" and e["id"] == "M10_L2" and e["reason"] == "dropped_matrix_column" for e in excl_drop)

    # 4. exclude_samples naming a column absent from samples.tsv AND a sample present in samples.tsv
    ds_ex = _build_demo_declarative_dataset(tmp_path / "excl_col", dataset_id="GSE_F1_EX")
    (ds_ex / "samples.tsv").write_bytes(samples_minus_one)
    man_ex = yaml.safe_load((ds_ex / "manifest.yaml").read_text(encoding="utf-8"))
    man_ex["expected_sample_count"] = 19
    man_ex["sources"][0]["sha256"] = _sha256_bytes(samples_minus_one)
    man_ex["sources"][0]["bytes"] = len(samples_minus_one)
    _write_yaml(ds_ex / "manifest.yaml", man_ex)
    spec_ex = yaml.safe_load((ds_ex / "dataset_spec.yaml").read_text(encoding="utf-8"))
    spec_ex["samples"]["exclude_samples"] = ["M10_L2", "M09_L2"]
    _write_yaml(ds_ex / "dataset_spec.yaml", spec_ex)
    _, mat_ex, excl_ex = execute_dataset_spec(ds_ex, ds_ex / "fixtures", man_ex, repo_root=REPO_ROOT)
    assert mat_ex.shape[1] == 18
    assert any(e["kind"] == "matrix_column" and e["id"] == "M10_L2" for e in excl_ex)
    assert any(e["kind"] == "sample" and e["id"] == "M09_L2" for e in excl_ex)

    # 5. Numeric-looking na_values refused
    ds_na = _build_demo_declarative_dataset(tmp_path / "na_num", dataset_id="GSE_F1_NA")
    spec_na = yaml.safe_load((ds_na / "dataset_spec.yaml").read_text(encoding="utf-8"))
    man_na = yaml.safe_load((ds_na / "manifest.yaml").read_text(encoding="utf-8"))
    for bad_na in ("367", "-1.5", "1,5"):
        spec_na["matrix"]["numeric"] = {"na_values": [bad_na]}
        _write_yaml(ds_na / "dataset_spec.yaml", spec_na)
        _, errs_na = load_dataset_spec(ds_na, man_na, REPO_ROOT)
        assert errs_na and any("numeric text" in e for e in errs_na)
        with pytest.raises(DatasetSpecError, match="numeric text"):
            execute_dataset_spec(ds_na, ds_na / "fixtures", man_na, repo_root=REPO_ROOT)


def test_declarative_shape_value_types_and_exclusion_mutants(tmp_path: Path) -> None:
    # 1. GEO !Sample_geo_accession order mismatch refused (kills geo_order_off)
    ds_geo = tmp_path / "geo_bad" / "GSE_GEO_BAD"
    (ds_geo / "contrasts").mkdir(parents=True)
    (ds_geo / "fixtures").mkdir(parents=True)
    (ds_geo / "samples.tsv").write_text(
        "sample_id\tdonor\tarm\nGSM1\tD1\tcase\nGSM2\tD2\tctrl\n",
        encoding="utf-8",
    )
    geo_txt = (
        '!Sample_geo_accession\t"GSM2"\t"GSM1"\n'
        "!series_matrix_table_begin\n"
        '"ID_REF"\t"GSM1"\t"GSM2"\n'
        '"ENSMUSG00000042406"\t10.0\t5.0\n'
        "!series_matrix_table_end\n"
    ).encode("utf-8")
    (ds_geo / "fixtures" / "geo.txt").write_bytes(geo_txt)
    gs_b = (ds_geo / "samples.tsv").read_bytes()
    man_geo = {
        "schema_version": "0.1",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "dataset_id": "GSE_GEO_BAD",
        "taxon": "NCBITaxon:10090",
        "modality": "OBI:0001271",
        "declared_scale": "cpm",
        "unit_of_replication": "animal",
        "replicate_unit_evidence": "repository_metadata",
        "sources": [
            {"kind": "contributor_sample_sheet", "url": None, "local_name": "samples.tsv", "sha256": _sha256_bytes(gs_b), "bytes": len(gs_b)},
            {"kind": "remote_file", "url": "https://example.org/geo.txt", "local_name": "geo.txt", "sha256": _sha256_bytes(geo_txt), "bytes": len(geo_txt)},
        ],
        "dataset_spec": "dataset_spec.yaml",
    }
    _write_yaml(ds_geo / "manifest.yaml", man_geo)
    _write_yaml(
        ds_geo / "dataset_spec.yaml",
        {
            "schema_version": "0.1",
            "dataset_id": "GSE_GEO_BAD",
            "samples": {"source": "samples.tsv", "sample_id_column": "sample_id", "replicate_unit_column": "donor"},
            "matrix": {"source": "geo.txt", "format": "geo_series_matrix", "feature_id": {"map_to_registry": False}},
        },
    )
    with pytest.raises(DatasetSpecError, match="accession"):
        execute_dataset_spec(ds_geo, ds_geo / "fixtures", man_geo, repo_root=REPO_ROOT)

    # 2. Excel uncached formula, boolean cell, and date cell refused (kills excel_formula_ok, num_bool_date_ok)
    def _run_xlsx_with_cell(tag: str, cell_val: object) -> None:
        ds_x = tmp_path / f"xlsx_{tag}" / f"GSE_X_{tag}"
        (ds_x / "contrasts").mkdir(parents=True)
        (ds_x / "fixtures").mkdir(parents=True)
        (ds_x / "samples.tsv").write_text("sample_id\trep\nS1\tU1\nS2\tU2\n", encoding="utf-8")
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Sheet1"
        ws.append(["gene", "S1", "S2"])
        ws.append(["G1", cell_val, 2.0])
        xp = ds_x / "fixtures" / "m.xlsx"
        wb.save(xp)
        sb = (ds_x / "samples.tsv").read_bytes()
        xb = xp.read_bytes()
        man_x = {
            "schema_version": "0.1",
            "registry_version": "2026.12.ensembl-verified-v0.2",
            "dataset_id": f"GSE_X_{tag}",
            "taxon": "NCBITaxon:10090",
            "modality": "OBI:0001271",
            "declared_scale": "cpm",
            "unit_of_replication": "animal",
            "replicate_unit_evidence": "repository_metadata",
            "sources": [
                {"kind": "contributor_sample_sheet", "url": None, "local_name": "samples.tsv", "sha256": _sha256_bytes(sb), "bytes": len(sb)},
                {"kind": "remote_file", "url": "https://example.org/m.xlsx", "local_name": "m.xlsx", "sha256": _sha256_bytes(xb), "bytes": len(xb), "sheets": [{"sheet": "Sheet1"}]},
            ],
            "dataset_spec": "dataset_spec.yaml",
        }
        _write_yaml(ds_x / "manifest.yaml", man_x)
        _write_yaml(
            ds_x / "dataset_spec.yaml",
            {
                "schema_version": "0.1",
                "dataset_id": f"GSE_X_{tag}",
                "samples": {"source": "samples.tsv", "sample_id_column": "sample_id", "replicate_unit_column": "rep"},
                "matrix": {"source": "m.xlsx", "format": "excel", "sheet": "Sheet1", "feature_column": "gene", "feature_id": {"map_to_registry": False}},
            },
        )
        with pytest.raises(DatasetSpecError):
            execute_dataset_spec(ds_x, ds_x / "fixtures", man_x, repo_root=REPO_ROOT)

    _run_xlsx_with_cell("FORMULA", "=SUM(1,2)")
    _run_xlsx_with_cell("BOOL", True)
    _run_xlsx_with_cell("DATE", datetime.date(2024, 1, 1))

    # 3. keep_first exclusion row + formula neutralization in exclusions.csv + symlink refusal
    ds_kf = _build_demo_declarative_dataset(tmp_path / "kf_ds", dataset_id="GSE_KF_01")
    base_txt = (DEMO_DS / "fixtures" / "raw_counts.tsv").read_text(encoding="utf-8")
    dup_line = base_txt.splitlines()[1]
    formula_dup = "=SUM(A1)\t" + "\t".join(dup_line.split("\t")[1:])
    kf_bytes = (base_txt + formula_dup + "\n" + formula_dup + "\n").encode("utf-8")
    (ds_kf / "fixtures" / "raw_counts.tsv").write_bytes(kf_bytes)
    man_kf = yaml.safe_load((ds_kf / "manifest.yaml").read_text(encoding="utf-8"))
    man_kf["sources"][1]["sha256"] = _sha256_bytes(kf_bytes)
    man_kf["sources"][1]["bytes"] = len(kf_bytes)
    _write_yaml(ds_kf / "manifest.yaml", man_kf)
    spec_kf = yaml.safe_load((ds_kf / "dataset_spec.yaml").read_text(encoding="utf-8"))
    spec_kf["matrix"]["feature_id"] = {"map_to_registry": False, "duplicate_feature_policy": "keep_first"}
    _write_yaml(ds_kf / "dataset_spec.yaml", spec_kf)
    tables_kf = tmp_path / "kf_tables"
    rec_kf = checker.parse_dataset_to_tables(ds_kf, tables_kf, repo_root=REPO_ROOT)
    assert rec_kf["n_exclusions"] == 1
    excl_kf = list(csv.DictReader((tables_kf / "exclusions.csv").open(encoding="utf-8")))
    assert excl_kf[0]["reason"] == "duplicate_feature_keep_first"
    assert excl_kf[0]["id"] == "'=SUM(A1)"

    sym_out = tmp_path / "sym_excl"
    sym_out.mkdir()
    (sym_out / "exclusions.csv").symlink_to(tmp_path / "target_does_not_exist.csv")
    with pytest.raises(DatasetSpecError, match="symlink"):
        write_dataset_exclusions_csv(sym_out, "GSE_KF_01", [])


def test_declarative_spec_subprocess_timeout_and_memory_limits(tmp_path: Path) -> None:
    ds = _build_demo_declarative_dataset(tmp_path / "datasets", dataset_id="GSE_LIM_01")
    # Warm SQLite index once so cold index build doesn't obscure small timeout test
    from a4b.registry import Registry
    Registry.load(REPO_ROOT)

    # 1. Wall-clock timeout enforcement in supervised subprocess across all entry points
    t0 = time.monotonic()
    with pytest.raises(checker.AdapterExecutionError) as exc_info:
        execute_dataset_spec(ds, ds / "fixtures", yaml.safe_load((ds / "manifest.yaml").read_text(encoding="utf-8")), repo_root=REPO_ROOT, timeout_seconds=0.005)
    assert time.monotonic() - t0 < 20.0
    assert isinstance(exc_info.value, DatasetSpecError)
    assert exc_info.value.kind == "timeout"

    res_to, _ = checker.check_dataset_dir(ds, repo_root=REPO_ROOT, timeout_seconds=0.005)
    assert not res_to.passed
    assert res_to.info.get("adapter_error", {}).get("kind") == "timeout"

    with pytest.raises(checker.AdapterExecutionError) as parse_to:
        checker.parse_dataset_to_tables(ds, tmp_path / "t_to", repo_root=REPO_ROOT, timeout_seconds=0.005)
    assert parse_to.value.kind == "timeout"

    assert cli_main(["check-dataset", str(ds), "--timeout-seconds", "0.005"]) == 1

    # 2. Memory cap (RLIMIT_AS / RLIMIT_DATA / tree_oom) kills F7-style memory expansion cleanly
    with pytest.raises(checker.AdapterExecutionError) as oom_exc:
        execute_dataset_spec(
            ds,
            ds / "fixtures",
            yaml.safe_load((ds / "manifest.yaml").read_text(encoding="utf-8")),
            repo_root=REPO_ROOT,
            max_memory_gb=0.05,
        )
    assert oom_exc.value.kind == "oom"

    res_oom, _ = checker.check_dataset_dir(ds, repo_root=REPO_ROOT, max_memory_gb=0.05)
    assert not res_oom.passed
    assert res_oom.info.get("adapter_error", {}).get("kind") == "oom"


def test_merge_worker_batch_transitions_records_dataset_id(tmp_path: Path) -> None:
    repo = _prepare_gate_repo(tmp_path)
    staged_ds = _build_demo_declarative_dataset(tmp_path / "src_ds", dataset_id="GSE_BATCH_01", attributed_to="alice-bio")
    ds_files = {
        f"datasets/GSE_BATCH_01/{rel.as_posix()}": (staged_ds / rel).read_bytes()
        for rel in (
            Path("manifest.yaml"),
            Path("dataset_spec.yaml"),
            Path("samples.tsv"),
            Path("contrasts/rapa_vs_veh_liver.yaml"),
            Path("fixtures/raw_counts.tsv"),
        )
    }
    for rel, content in ds_files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
    _git(repo, "add", "datasets/GSE_BATCH_01")
    _git(repo, "commit", "-qm", "Land GSE_BATCH_01")
    base_sha = _git(repo, "rev-parse", "HEAD")

    c1 = yaml.safe_load(ds_files["datasets/GSE_BATCH_01/contrasts/rapa_vs_veh_liver.yaml"].decode("utf-8"))
    c1["question_title"] = "Batch edit 1"
    c1_b = yaml.safe_dump(c1, sort_keys=False).encode("utf-8")
    c2 = dict(c1)
    c2["contrast_id"] = "GSE_BATCH_01.contrast_two"
    c2["question_title"] = "Batch edit 2"
    c2_b = yaml.safe_dump(c2, sort_keys=False).encode("utf-8")

    r1, h1, shas1 = _make_bare_pr_remote(tmp_path, repo, 201, {"datasets/GSE_BATCH_01/contrasts/rapa_vs_veh_liver.yaml": c1_b})
    r2, h2, shas2 = _make_bare_pr_remote(tmp_path, repo, 202, {"datasets/GSE_BATCH_01/contrasts/contrast_two.yaml": c2_b})
    f1 = [{"filename": "datasets/GSE_BATCH_01/contrasts/rapa_vs_veh_liver.yaml", "status": "modified", "sha": shas1["datasets/GSE_BATCH_01/contrasts/rapa_vs_veh_liver.yaml"]}]
    f2 = [{"filename": "datasets/GSE_BATCH_01/contrasts/contrast_two.yaml", "status": "added", "sha": shas2["datasets/GSE_BATCH_01/contrasts/contrast_two.yaml"]}]

    class _BatchAPI(_FakeGateAPI):
        def __init__(self, prs: dict[int, dict], files_map: dict[int, list[dict]]) -> None:
            super().__init__(prs[201], files_map[201], commit_pulls={base_sha: [{"number": 100, "merged_at": "2026-12-12T00:00:00Z", "merge_commit_sha": base_sha, "user": {"login": "alice-bio", "id": 1001}}]})
            self._prs = prs
            self._files_map = files_map
            self._base = base_sha

        def get_pr(self, pr_number: int) -> dict:
            return self._prs[pr_number]

        def list_pr_files(self, pr_number: int, max_files: int = gate.MAX_PR_FILES) -> list[dict]:
            return list(self._files_map[pr_number])

        def list_issue_comments(self, _pr: int, _total: int | None = None) -> list[dict]:
            return []

        def create_comment(self, _pr: int, _body: str) -> None:
            return None

        def get_ref(self, _ref: str) -> dict:
            return {"object": {"sha": self._base}}

        def dispatch_paper_gate(self, *_args: object, **_kwargs: object) -> None:
            return None

        def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict:
            self.merged_calls.append({"pr": pr_number, "sha": sha, "title": title, "message": message})
            new_sha = f"{pr_number:040x}"
            self._base = new_sha
            return {"merged": True, "sha": new_sha}

    pr_201 = {
        "number": 201, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": h1},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": 1, "commits": 1, "body": "Dataset: GSE_BATCH_01\n",
    }
    pr_202 = {
        "number": 202, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": h2},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": 1, "commits": 1, "body": "Dataset: GSE_BATCH_01\n",
    }
    batch_api = _BatchAPI({201: pr_201, 202: pr_202}, {201: f1, 202: f2})
    v1 = mw.validate_verdict_record({"pr_number": 201, "head_sha": h1, "checker_main_sha": base_sha, "verdict": "merge", "mode": "dataset_edit", "dataset_id": "GSE_BATCH_01"})
    v2 = mw.validate_verdict_record({"pr_number": 202, "head_sha": h2, "checker_main_sha": base_sha, "verdict": "merge", "mode": "dataset_edit", "dataset_id": "GSE_BATCH_01"})

    batch_transitions: dict[str, dict] = {}
    merged_sink: list[dict] = []
    errored_sink: list[dict] = []
    merged_prs: set[int] = set()
    dispatched_stale: set[tuple[int, str, str]] = set()
    st1, _, next_base = mw._evaluate_and_merge_one(
        batch_api,
        v1,
        repo_root=repo,
        target_branch="main",
        merged_prs=merged_prs,
        merged_sink=merged_sink,
        errored_sink=errored_sink,
        batch_transitions=batch_transitions,
        expected_base=base_sha,
        dispatched_stale=dispatched_stale,
        dry_run=False,
        refresh_main=False,
        verify_repo=True,
        verify_post_merge=False,
        remote_url=r1,
        allow_local_remote=True,
        owner_login="Harlan144",
        max_external_race_retries=0,
        strict_base_match=False,
    )
    assert st1 == "merged"
    assert batch_transitions[base_sha]["dataset_id"] == "GSE_BATCH_01"
    st2, skip2, _ = mw._evaluate_and_merge_one(
        batch_api,
        v2,
        repo_root=repo,
        target_branch="main",
        merged_prs=merged_prs,
        merged_sink=merged_sink,
        errored_sink=errored_sink,
        batch_transitions=batch_transitions,
        expected_base=next_base,
        dispatched_stale=dispatched_stale,
        dry_run=False,
        refresh_main=False,
        verify_repo=True,
        verify_post_merge=False,
        remote_url=r2,
        allow_local_remote=True,
        owner_login="Harlan144",
        max_external_race_retries=0,
        strict_base_match=False,
    )
    assert st2 == "skipped" and skip2 is not None and skip2["reason"] == "stale_base"


def test_probe_map_geo_platform_annot_and_numeric_transform(tmp_path: Path) -> None:
    ds = tmp_path / "datasets" / "GSE_PROBE_01"
    (ds / "contrasts").mkdir(parents=True)
    (ds / "fixtures").mkdir(parents=True)

    (ds / "samples.tsv").write_text(
        "sample_id\tdonor\tarm\n"
        "GSM1\tD1\tcase\n"
        "GSM2\tD2\tcase\n"
        "GSM3\tD3\tcase\n"
        "GSM4\tD4\tctrl\n"
        "GSM5\tD5\tctrl\n"
        "GSM6\tD6\tctrl\n",
        encoding="utf-8",
    )

    # Linear microarray intensities (strictly > 0) for log2 transform + duplicate gene averaging
    geo_txt = (
        '!Series_title\t"Synthetic Microarray Series"\n'
        '!Sample_geo_accession\t"GSM1"\t"GSM2"\t"GSM3"\t"GSM4"\t"GSM5"\t"GSM6"\n'
        "!series_matrix_table_begin\n"
        '"ID_REF"\t"GSM1"\t"GSM2"\t"GSM3"\t"GSM4"\t"GSM5"\t"GSM6"\n'
        '"1053_at"\t16.0\t16.0\t16.0\t4.0\t4.0\t4.0\n'
        '"1054_at"\t64.0\t64.0\t64.0\t4.0\t4.0\t4.0\n'
        '"117_at"\t8.0\t8.0\t8.0\t8.0\t8.0\t8.0\n'
        '"1007_s_at"\t32.0\t32.0\t32.0\t32.0\t32.0\t32.0\n'
        '"999_unmapped"\t10.0\t10.0\t10.0\t10.0\t10.0\t10.0\n'
        "!series_matrix_table_end\n"
    )
    geo_bytes = gzip.compress(geo_txt.encode("utf-8"))
    (ds / "fixtures" / "GSE_PROBE_01_series_matrix.txt.gz").write_bytes(geo_bytes)

    # Include an unclosed leading quote in Gene title (real GEO .annot behavior -> requires QUOTE_NONE),
    # a duplicate identical delimited token (1956///1956 -> deduplicated single target),
    # a distinct multi-target (///), and a blank Gene ID
    gpl_txt = (
        "^PLATFORM = GPL9999\n"
        "!platform_table_begin\n"
        "ID\tGene title\tGene symbol\tGene ID\n"
        '1053_at\t"tumor protein p53\tTP53\t7157\n'
        "1054_at\ttumor protein p53\tTP53\t7157\n"
        "117_at\tepidermal growth factor receptor\tEGFR\t1956///1956\n"
        "1007_s_at\tMIR4640///DDR1\tMIR4640///DDR1\t100616237///780\n"
        "999_unmapped\t\t\t\n"
        "!platform_table_end\n"
    )
    gpl_bytes = gzip.compress(gpl_txt.encode("utf-8"))
    (ds / "fixtures" / "GPL9999.annot.gz").write_bytes(gpl_bytes)

    s_bytes = (ds / "samples.tsv").read_bytes()
    manifest = {
        "schema_version": "0.1",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "dataset_id": "GSE_PROBE_01",
        "taxon": "NCBITaxon:9606",
        "modality": "EFO:0002768",
        "declared_scale": "log2_intensity",
        "unit_of_replication": "donor",
        "replicate_unit_evidence": "repository_metadata",
        "expected_sample_count": 6,
        "sources": [
            {"kind": "contributor_sample_sheet", "url": None, "local_name": "samples.tsv", "sha256": _sha256_bytes(s_bytes), "bytes": len(s_bytes)},
            {"kind": "remote_file", "url": "https://ftp.ncbi.nlm.nih.gov/geo/series/GSE_PROBE_01_series_matrix.txt.gz", "local_name": "GSE_PROBE_01_series_matrix.txt.gz", "sha256": _sha256_bytes(geo_bytes), "bytes": len(geo_bytes), "licence": "NCBI-GEO"},
            {"kind": "remote_file", "url": "https://ftp.ncbi.nlm.nih.gov/geo/platforms/GPL9999.annot.gz", "local_name": "GPL9999.annot.gz", "sha256": _sha256_bytes(gpl_bytes), "bytes": len(gpl_bytes), "licence": "NCBI-GEO"},
        ],
        "dataset_spec": "dataset_spec.yaml",
    }
    _write_yaml(ds / "manifest.yaml", manifest)
    spec = {
        "schema_version": "0.1",
        "dataset_id": "GSE_PROBE_01",
        "samples": {"source": "samples.tsv", "sample_id_column": "sample_id", "replicate_unit_column": "donor"},
        "matrix": {
            "source": "GSE_PROBE_01_series_matrix.txt.gz",
            "format": "geo_series_matrix",
            "numeric": {"transform": "log2"},
            "feature_id": {
                "probe_map": {
                    "source": "GPL9999.annot.gz",
                    "format": "geo_platform_annot",
                    "probe_column": "ID",
                    "target_column": "Gene ID",
                    "multi_target_delimiter": "///",
                    "multi_target_policy": "drop_ambiguous",
                    "unmapped_probe_policy": "drop",
                    "target_prefix": "NCBIGene:",
                },
                "duplicate_feature_policy": "mean",
                "map_to_registry": True,
            },
        },
    }
    _write_yaml(ds / "dataset_spec.yaml", spec)
    _write_yaml(
        ds / "contrasts" / "case_vs_ctrl.yaml",
        {
            "schema_version": "0.1",
            "contrast_id": "GSE_PROBE_01.case_vs_ctrl",
            "dataset_id": "GSE_PROBE_01",
            "question_title": "Probe map and log2 transform test",
            "variable": {"kind": "disease"},
            "variable_type": "two_group",
            "group_column": "arm",
            "case_value": "case",
            "reference_value": "ctrl",
            "unit_of_replication": "donor",
            "context": {"taxon": "NCBITaxon:9606"},
        },
    )

    tables_dir = tmp_path / "probe_tables"
    rec = checker.parse_dataset_to_tables(ds, tables_dir, repo_root=REPO_ROOT)
    assert rec["n_exclusions"] == 2
    excl_rows = list(csv.DictReader((tables_dir / "exclusions.csv").open(encoding="utf-8")))
    reasons = {r["id"]: r["reason"] for r in excl_rows}
    assert reasons == {"1007_s_at": "ambiguous_multi_target_probe", "999_unmapped": "unmapped_probe"}

    res, loaded = checker.check_dataset_dir(ds, repo_root=REPO_ROOT)
    assert res.passed, res.hard_errors
    assert loaded is not None
    _, mat_df = loaded
    assert list(mat_df.index) == ["ENSG00000141510", "ENSG00000146648"]
    # TP53 has two probes: log2(16)=4 and log2(64)=6 -> mean 5.0 in case; log2(4)=2 -> 2.0 in ctrl
    assert mat_df.loc["ENSG00000141510", "GSM1"] == pytest.approx(5.0)
    assert mat_df.loc["ENSG00000141510", "GSM4"] == pytest.approx(2.0)
    assert mat_df.loc["ENSG00000146648", "GSM1"] == pytest.approx(3.0)

    # Error policies: multi_target_policy=error and unmapped_probe_policy=error refuse loudly
    spec_err = yaml.safe_load((ds / "dataset_spec.yaml").read_text(encoding="utf-8"))
    spec_err["matrix"]["feature_id"]["probe_map"]["multi_target_policy"] = "error"
    _write_yaml(ds / "dataset_spec.yaml", spec_err)
    with pytest.raises(DatasetSpecError, match="Ambiguous multi-target"):
        execute_dataset_spec(ds, ds / "fixtures", manifest, repo_root=REPO_ROOT)

    spec_err["matrix"]["feature_id"]["probe_map"]["multi_target_policy"] = "drop_ambiguous"
    spec_err["matrix"]["feature_id"]["probe_map"]["unmapped_probe_policy"] = "error"
    _write_yaml(ds / "dataset_spec.yaml", spec_err)
    with pytest.raises(DatasetSpecError, match="Unmapped probe"):
        execute_dataset_spec(ds, ds / "fixtures", manifest, repo_root=REPO_ROOT)

    # Unpinned / undeclared probe_map.source refused loudly
    spec_unpinned = yaml.safe_load((ds / "dataset_spec.yaml").read_text(encoding="utf-8"))
    spec_unpinned["matrix"]["feature_id"]["probe_map"]["source"] = "undeclared.annot.gz"
    _write_yaml(ds / "dataset_spec.yaml", spec_unpinned)
    res_unp, _ = checker.check_dataset_dir(ds, repo_root=REPO_ROOT, static_only=True)
    assert not res_unp.passed and any("not declared" in e for e in res_unp.hard_errors)

    # Missing !platform_table_begin / !platform_table_end markers refused loudly
    _write_yaml(ds / "dataset_spec.yaml", spec)
    bad_gpl = gzip.compress(b"ID\tGene ID\n1053_at\t7157\n")
    (ds / "fixtures" / "GPL9999.annot.gz").write_bytes(bad_gpl)
    manifest["sources"][2]["sha256"] = _sha256_bytes(bad_gpl)
    manifest["sources"][2]["bytes"] = len(bad_gpl)
    _write_yaml(ds / "manifest.yaml", manifest)
    with pytest.raises(DatasetSpecError, match="platform_table_begin"):
        execute_dataset_spec(ds, ds / "fixtures", manifest, repo_root=REPO_ROOT)

    # Non-positive value refused under numeric.transform=log2, allowed under log2p1 (refusing negative)
    (ds / "fixtures" / "GPL9999.annot.gz").write_bytes(gpl_bytes)
    manifest["sources"][2]["sha256"] = _sha256_bytes(gpl_bytes)
    manifest["sources"][2]["bytes"] = len(gpl_bytes)
    zero_geo = gzip.compress(geo_txt.replace("16.0", "0.0", 1).encode("utf-8"))
    (ds / "fixtures" / "GSE_PROBE_01_series_matrix.txt.gz").write_bytes(zero_geo)
    manifest["sources"][1]["sha256"] = _sha256_bytes(zero_geo)
    manifest["sources"][1]["bytes"] = len(zero_geo)
    _write_yaml(ds / "manifest.yaml", manifest)
    with pytest.raises(DatasetSpecError, match="non-positive"):
        execute_dataset_spec(ds, ds / "fixtures", manifest, repo_root=REPO_ROOT)

    spec_p1 = yaml.safe_load((ds / "dataset_spec.yaml").read_text(encoding="utf-8"))
    spec_p1["matrix"]["numeric"]["transform"] = "log2p1"
    _write_yaml(ds / "dataset_spec.yaml", spec_p1)
    _, mat_p1, _ = execute_dataset_spec(ds, ds / "fixtures", manifest, repo_root=REPO_ROOT)
    assert mat_p1.loc["ENSG00000146648", "GSM1"] == pytest.approx(np.log2(9.0))

    # Direct load_dataset_spec pin check on probe_map.source (when called outside manifest schema validation)
    _write_yaml(ds / "dataset_spec.yaml", spec)
    (ds / "fixtures" / "GSE_PROBE_01_series_matrix.txt.gz").write_bytes(geo_bytes)
    manifest["sources"][1]["sha256"] = _sha256_bytes(geo_bytes)
    manifest["sources"][1]["bytes"] = len(geo_bytes)
    unpinned_man = yaml.safe_load(yaml.safe_dump(manifest))
    unpinned_man["sources"][2]["sha256"] = ""
    unpinned_man["sources"][2]["bytes"] = None
    _, pin_errs = load_dataset_spec(ds, unpinned_man, REPO_ROOT)
    assert any("must be pinned with sha256 and bytes" in e for e in pin_errs), pin_errs

    # Conflicting probe_id -> target mappings in probe_map fail loudly
    conflict_gpl = gzip.compress(
        (
            "^PLATFORM = GPL9999\n"
            "!platform_table_begin\n"
            "ID\tGene title\tGene symbol\tGene ID\n"
            "1053_at\ttumor protein p53\tTP53\t7157\n"
            "1053_at\tepidermal growth factor receptor\tEGFR\t1956\n"
            "!platform_table_end\n"
        ).encode("utf-8")
    )
    (ds / "fixtures" / "GPL9999.annot.gz").write_bytes(conflict_gpl)
    manifest["sources"][2]["sha256"] = _sha256_bytes(conflict_gpl)
    manifest["sources"][2]["bytes"] = len(conflict_gpl)
    _write_yaml(ds / "manifest.yaml", manifest)
    with pytest.raises(DatasetSpecError, match="conflicting targets"):
        execute_dataset_spec(ds, ds / "fixtures", manifest, repo_root=REPO_ROOT)
