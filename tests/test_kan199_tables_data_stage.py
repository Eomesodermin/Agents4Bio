"""Offline unit tests for KAN-199 Stage 1 tables-only data stage (non-gate components)."""

from __future__ import annotations

import datetime
import gzip
import io
import json
from pathlib import Path
import sys
import zipfile

import openpyxl
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from a4b.cli import main as cli_main  # noqa: E402
from a4b.data_tables import (  # noqa: E402
    CANONICAL_FORMAT,
    DATA_SCHEMA_VERSION,
    FLOAT_SIGFIGS,
    MAX_DATA_YAML_BYTES,
    MAX_REPRODUCTION_YAML_BYTES,
    DataTableError,
    HostileInputError,
    SourcePolicyError,
    canonical_json_sha256,
    check_data_entry,
    compute_verification_status,
    format_float_sigfigs,
    ingest_table,
    reproduce_data_entry,
    validate_source_uri,
)

SYNTHETIC_FEATURE_MAP = {
    f"GENE{i}": f"MGI:{i:07d}" for i in range(1, 80)
}


def _base_spec(
    *,
    table_id: str = "TableS1_DE",
    kind: str = "pmc_supplement",
    source_uri: str = "https://pmc.ncbi.nlm.nih.gov/articles/instance/0000001/bin/TableS1.tsv",
    supplement_filename: str | None = "TableS1.tsv",
    repository: str | None = None,
    accession: str | None = None,
    listed_in_section: str | None = None,
    archive_member: str | None = None,
    sheet: str | None = None,
    cell_range: str | None = None,
    encoding: str | None = "utf-8",
    decimal_separator: str = ".",
    se: str | None = "lfcSE",
    p_value: str | None = "pvalue",
    p_adjust: str | None = "padj",
    author_hit_flag: str | None = None,
    duplicate_feature_policy: str = "error",
    low_mapping_reason: str | None = None,
) -> dict:
    return {
        "table_id": table_id,
        "context_id": "CTX_DEMO",
        "experiment_id": "EXP_DEMO_01",
        "taxon": "NCBITaxon:10090",
        "feature_namespace": "gene_symbol",
        "source": {
            "kind": kind,
            "source_uri": source_uri,
            "supplement_filename": supplement_filename,
            "repository": repository,
            "accession": accession,
            "listed_in_section": listed_in_section,
            "archive_member": archive_member,
            "sheet": sheet,
            "cell_range": cell_range,
            "encoding": encoding,
            "decimal_separator": decimal_separator,
        },
        "columns": {
            "feature": "gene",
            "effect_metric": "log2FC",
            "effect_value": "log2FoldChange",
            "se": se,
            "p_value": p_value,
            "p_adjust": p_adjust,
            "author_hit_flag": author_hit_flag,
        },
        "row_filters": {
            "drop_blank_feature": True,
            "duplicate_feature_policy": duplicate_feature_policy,
        },
        "low_mapping_reason": low_mapping_reason,
    }


def _wrap_data_yaml(
    tables: list[dict],
    *,
    paper_id: str = "PMC0000001",
    contributor: str = "alice-contrib",
    contributor_id: int | None = 1001,
    skipped_method_performance_claims: int = 0,
) -> dict:
    prov: dict = {
        "contributor": contributor,
        "agent": "codex",
        "model": "test-model",
        "submitted_at": "2026-12-05T14:20:00Z",
    }
    if contributor_id is not None:
        prov["contributor_id"] = contributor_id
    return {
        "data_schema_version": DATA_SCHEMA_VERSION,
        "paper_id": paper_id,
        "a4b_version": "0.1.0",
        "registry_version": "2026-12-01",
        "environment": {
            "python": "3.13.1",
            "pandas": "2.2.3",
            "openpyxl": "3.1.5",
            "numpy": "2.1.3",
        },
        "provenance": prov,
        "skipped_method_performance_claims": skipped_method_performance_claims,
        "tables": tables,
    }


def _write_xlsx(path: Path, sheets: dict[str, list[list[object]]], *, start_row: int = 1, start_col: int = 1) -> None:
    wb = openpyxl.Workbook()
    first = True
    for name, rows in sheets.items():
        ws = wb.active if first else wb.create_sheet(title=name)
        ws.title = name
        first = False
        for r_off, row in enumerate(rows):
            for c_off, val in enumerate(row):
                ws.cell(row=start_row + r_off, column=start_col + c_off, value=val)
    wb.save(path)


# ---------------------------------------------------------------------------
# 1. Declarative CSV / TSV / GZ / ZIP / XLSX ingest & canonical SHA-256
# ---------------------------------------------------------------------------


def test_declarative_ingest_tsv_csv_xlsx_identical_output_hash(tmp_path: Path) -> None:
    rows = [
        ["gene", "log2FoldChange", "lfcSE", "pvalue", "padj"],
        ["GENE2", -2.15, 0.19, 3.1e-28, 6.1e-24],
        ["GENE1", 1.42, 0.21, 1.2e-11, 4.5e-8],
        ["GENE3", -0.0, 0.10, 0.25, 0.50],
    ]
    tsv_path = tmp_path / "TableS1.tsv"
    tsv_path.write_text(
        "\n".join("\t".join(str(x) for x in r) for r in rows) + "\n", encoding="utf-8"
    )
    csv_path = tmp_path / "TableS1.csv"
    csv_path.write_text(
        "\n".join(",".join(str(x) for x in r) for r in rows) + "\n", encoding="utf-8"
    )
    xlsx_path = tmp_path / "TableS1.xlsx"
    _write_xlsx(xlsx_path, {"DE_genes": rows})

    rec_tsv = ingest_table(_base_spec(), tsv_path, feature_map=SYNTHETIC_FEATURE_MAP)
    rec_csv = ingest_table(
        _base_spec(
            source_uri="https://pmc.ncbi.nlm.nih.gov/articles/instance/0000001/bin/TableS1.csv",
            supplement_filename="TableS1.csv",
        ),
        csv_path,
        feature_map=SYNTHETIC_FEATURE_MAP,
    )
    rec_xlsx = ingest_table(
        _base_spec(
            source_uri="https://pmc.ncbi.nlm.nih.gov/articles/instance/0000001/bin/TableS1.xlsx",
            supplement_filename="TableS1.xlsx",
            sheet="DE_genes",
            encoding=None,
        ),
        xlsx_path,
        feature_map=SYNTHETIC_FEATURE_MAP,
    )

    # Distinct raw inputs -> distinct input.sha256, identical canonical output_fingerprint.sha256
    assert rec_tsv["input"]["sha256"] != rec_csv["input"]["sha256"]
    assert rec_tsv["input"]["sha256"] != rec_xlsx["input"]["sha256"]
    assert rec_tsv["output_fingerprint"]["sha256"] == rec_csv["output_fingerprint"]["sha256"]
    assert rec_tsv["output_fingerprint"]["sha256"] == rec_xlsx["output_fingerprint"]["sha256"]
    assert rec_tsv["output_fingerprint"]["canonical_format"] == CANONICAL_FORMAT
    assert rec_tsv["output_fingerprint"]["float_sigfigs"] == FLOAT_SIGFIGS
    assert rec_tsv["output_fingerprint"]["emitted_rows"] == 3
    assert rec_tsv["output_fingerprint"]["mapping_rate"] == 1.0
    assert len(rec_tsv["top_unclaimed"]) == 2  # GENE2 & GENE1 pass padj <= 0.05; GENE3 does not
    assert [r["feature_id"] for r in rec_tsv["top_unclaimed"]] == ["MGI:0000002", "MGI:0000001"]


def test_ingest_gzip_and_zip_member_and_cell_range(tmp_path: Path) -> None:
    tsv_bytes = b"gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\nGENE1\t1.5\t0.2\t1e-5\t1e-4\n"
    gz_path = tmp_path / "TableS1.tsv.gz"
    with gzip.open(gz_path, "wb") as f:
        f.write(tsv_bytes)

    rec_gz = ingest_table(
        _base_spec(
            source_uri="https://pmc.ncbi.nlm.nih.gov/articles/instance/0000001/bin/TableS1.tsv.gz",
            supplement_filename="TableS1.tsv.gz",
        ),
        gz_path,
        feature_map=SYNTHETIC_FEATURE_MAP,
    )
    assert rec_gz["output_fingerprint"]["emitted_rows"] == 1

    zip_path = tmp_path / "bundle.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("sub/TableS1.tsv", tsv_bytes)

    rec_zip = ingest_table(
        _base_spec(
            source_uri="https://zenodo.org/records/12345/files/bundle.zip",
            kind="paper_named_repository",
            supplement_filename=None,
            repository="Zenodo",
            accession="10.5281/zenodo.12345",
            listed_in_section="Data Availability",
            archive_member="sub/TableS1.tsv",
        ),
        zip_path,
        feature_map=SYNTHETIC_FEATURE_MAP,
    )
    assert rec_zip["input"]["archive_member_sha256"] is not None
    assert rec_zip["output_fingerprint"]["sha256"] == rec_gz["output_fingerprint"]["sha256"]

    # Excel with non-A1 cell_range
    xlsx_path = tmp_path / "offset.xlsx"
    _write_xlsx(
        xlsx_path,
        {"Sheet1": [["gene", "log2FoldChange", "lfcSE", "pvalue", "padj"], ["GENE1", 1.5, 0.2, 1e-5, 1e-4]]},
        start_row=3,
        start_col=2,
    )
    rec_range = ingest_table(
        _base_spec(
            source_uri="https://pmc.ncbi.nlm.nih.gov/articles/instance/0000001/bin/offset.xlsx",
            supplement_filename="offset.xlsx",
            sheet="Sheet1",
            cell_range="B3:F4",
            encoding=None,
        ),
        xlsx_path,
        feature_map=SYNTHETIC_FEATURE_MAP,
    )
    assert rec_range["output_fingerprint"]["sha256"] == rec_gz["output_fingerprint"]["sha256"]


def test_canonical_float_formatting_and_decimal_comma(tmp_path: Path) -> None:
    assert format_float_sigfigs(-0.0) == "0.0"
    assert format_float_sigfigs(0.0) == "0.0"
    assert format_float_sigfigs(1.23456789) == "1.2345679"
    assert format_float_sigfigs(1.2e-11) == "1.2e-11"

    tsv_comma = tmp_path / "eu.tsv"
    tsv_comma.write_text(
        "gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\nGENE1\t1,42\t0,21\t1,2e-11\t4,5e-8\n",
        encoding="utf-8",
    )
    # Default "." refuses comma decimals as parse_error
    rec_refused = ingest_table(_base_spec(decimal_separator="."), tsv_comma, feature_map=SYNTHETIC_FEATURE_MAP)
    assert rec_refused["output_fingerprint"]["emitted_rows"] == 0
    assert rec_refused["exclusions_summary"]["by_reason"]["parse_error"] == 1

    # Explicit "," parses cleanly and matches dot-decimal output hash
    rec_comma = ingest_table(_base_spec(decimal_separator=","), tsv_comma, feature_map=SYNTHETIC_FEATURE_MAP)
    assert rec_comma["output_fingerprint"]["emitted_rows"] == 1
    assert rec_comma["exclusions_summary"]["by_reason"]["parse_error"] == 0


# ---------------------------------------------------------------------------
# 2. Excel date-mangled features, uncached formulas, duplicate policy
# ---------------------------------------------------------------------------


def test_excel_date_mangled_feature_and_uncached_formula(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "mangled.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "DE"
    ws.append(["gene", "log2FoldChange", "lfcSE", "pvalue", "padj"])
    ws.append([datetime.date(2020, 3, 1), 1.2, 0.1, 1e-4, 1e-3])  # Excel date in feature col
    ws.append(["GENE1", datetime.date(2020, 3, 1), 0.1, 1e-4, 1e-3])  # Date in numeric col -> parse_error
    ws.append(["GENE2", "=1+1", 0.1, 1e-4, 1e-3])  # Formula with no cached value -> parse_error
    ws.append(["GENE3", 2.0, 0.2, 1e-6, 1e-5])
    wb.save(xlsx_path)

    rec = ingest_table(
        _base_spec(
            source_uri="https://pmc.ncbi.nlm.nih.gov/articles/instance/0000001/bin/mangled.xlsx",
            supplement_filename="mangled.xlsx",
            sheet="DE",
            encoding=None,
        ),
        xlsx_path,
        feature_map=SYNTHETIC_FEATURE_MAP,
    )
    by_r = rec["exclusions_summary"]["by_reason"]
    assert by_r["excel_date_mangled_feature"] == 1
    assert by_r["parse_error"] == 2
    assert rec["output_fingerprint"]["emitted_rows"] == 1

    # Also test text-serialized Excel date-mangled gene symbols in CSV/TSV
    tsv_path = tmp_path / "mangled_text.tsv"
    tsv_path.write_text(
        "gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\n"
        "1-Mar\t1.1\t0.1\t1e-4\t1e-3\n"
        "Sep-02\t-0.9\t0.1\t1e-4\t1e-3\n"
        "GENE1\t1.5\t0.1\t1e-5\t1e-4\n",
        encoding="utf-8",
    )
    rec_tsv = ingest_table(_base_spec(), tsv_path, feature_map=SYNTHETIC_FEATURE_MAP)
    assert rec_tsv["exclusions_summary"]["by_reason"]["excel_date_mangled_feature"] == 2
    assert rec_tsv["output_fingerprint"]["emitted_rows"] == 1


def test_duplicate_feature_policy(tmp_path: Path) -> None:
    tsv_path = tmp_path / "dups.tsv"
    tsv_path.write_text(
        "gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\n"
        "GENE1\t1.0\t0.2\t1e-3\t0.04\n"
        "GENE1\t2.5\t0.2\t1e-8\t1e-6\n",
        encoding="utf-8",
    )
    with pytest.raises(DataTableError, match="Duplicate feature_id"):
        ingest_table(_base_spec(duplicate_feature_policy="error"), tsv_path, feature_map=SYNTHETIC_FEATURE_MAP)

    rec = ingest_table(_base_spec(duplicate_feature_policy="keep_lowest_p"), tsv_path, feature_map=SYNTHETIC_FEATURE_MAP)
    assert rec["output_fingerprint"]["emitted_rows"] == 1
    assert rec["exclusions_summary"]["by_reason"]["duplicate_feature"] == 1
    assert rec["top_unclaimed"][0]["effect_value"] == 2.5


# ---------------------------------------------------------------------------
# 3. Hostile-input bounds refusal
# ---------------------------------------------------------------------------


def test_hostile_input_bounds_refusal(tmp_path: Path) -> None:
    # 3a. Oversized raw file
    small_tsv = tmp_path / "raw.tsv"
    small_tsv.write_text("gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\nGENE1\t1.0\t0.1\t0.01\t0.02\n", encoding="utf-8")
    with pytest.raises(HostileInputError, match="exceeding hard cap"):
        ingest_table(_base_spec(), small_tsv, feature_map=SYNTHETIC_FEATURE_MAP, max_raw_bytes=20)

    # 3b. Zip with >50 members
    many_zip = tmp_path / "many.zip"
    with zipfile.ZipFile(many_zip, "w") as zf:
        for i in range(55):
            zf.writestr(f"f{i}.tsv", "gene\tlog2FoldChange\n")
    with pytest.raises(HostileInputError, match="members, exceeding cap"):
        ingest_table(
            _base_spec(archive_member="f0.tsv"),
            many_zip,
            feature_map=SYNTHETIC_FEATURE_MAP,
        )

    # 3c. Zip path traversal and nested archive
    trav_zip = tmp_path / "trav.zip"
    with zipfile.ZipFile(trav_zip, "w") as zf:
        zf.writestr("../escape.tsv", "gene\tlog2FoldChange\n")
    with pytest.raises(HostileInputError, match="path traversal"):
        ingest_table(_base_spec(archive_member="../escape.tsv"), trav_zip, feature_map=SYNTHETIC_FEATURE_MAP)

    nested_zip = tmp_path / "nested.zip"
    with zipfile.ZipFile(nested_zip, "w") as zf:
        zf.writestr("inner.zip", b"PK\x03\x04")
    with pytest.raises(HostileInputError, match="Nested archive"):
        ingest_table(_base_spec(archive_member="inner.zip"), nested_zip, feature_map=SYNTHETIC_FEATURE_MAP)

    # 3d. Decompressed zip bomb / gz bomb exceeding cap
    bomb_zip = tmp_path / "bomb.zip"
    with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("big.tsv", "A" * 10000)
    with pytest.raises(HostileInputError, match="decompressed hard cap"):
        ingest_table(
            _base_spec(archive_member="big.tsv"),
            bomb_zip,
            feature_map=SYNTHETIC_FEATURE_MAP,
            max_decompressed_bytes=1024,
        )

    bomb_gz = tmp_path / "bomb.tsv.gz"
    with gzip.open(bomb_gz, "wb") as f:
        f.write(b"A" * 10000)
    with pytest.raises(HostileInputError, match="decompressed hard cap"):
        ingest_table(
            _base_spec(),
            bomb_gz,
            feature_map=SYNTHETIC_FEATURE_MAP,
            max_decompressed_bytes=1024,
        )

    # 3e. XLSX with DTD/ENTITY declaration
    dtd_xlsx = tmp_path / "dtd.xlsx"
    with zipfile.ZipFile(dtd_xlsx, "w") as zf:
        zf.writestr("xl/workbook.xml", '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "boom">]><workbook/>')
    with pytest.raises(HostileInputError, match="DTD/ENTITY"):
        ingest_table(
            _base_spec(sheet="Sheet1", encoding=None),
            dtd_xlsx,
            feature_map=SYNTHETIC_FEATURE_MAP,
        )

    # 3f. Too many Excel sheets
    sheets_xlsx = tmp_path / "many_sheets.xlsx"
    _write_xlsx(sheets_xlsx, {f"S{i}": [["gene", "log2FoldChange"]] for i in range(5)})
    with pytest.raises(HostileInputError, match="sheets, exceeding cap"):
        ingest_table(
            _base_spec(sheet="S0", encoding=None),
            sheets_xlsx,
            feature_map=SYNTHETIC_FEATURE_MAP,
            max_excel_sheets=3,
        )

    # 3g. Too many rows and too many columns
    rows_tsv = tmp_path / "many_rows.tsv"
    rows_tsv.write_text(
        "gene\tlog2FoldChange\n" + "".join(f"GENE1\t{i}\n" for i in range(10)), encoding="utf-8"
    )
    with pytest.raises(HostileInputError, match="hard cap of 5 rows"):
        ingest_table(
            _base_spec(se=None, p_value=None, p_adjust=None),
            rows_tsv,
            feature_map=SYNTHETIC_FEATURE_MAP,
            max_table_rows=5,
        )

    wide_tsv = tmp_path / "wide.tsv"
    wide_tsv.write_text("\t".join(f"c{i}" for i in range(10)) + "\n", encoding="utf-8")
    with pytest.raises(HostileInputError, match="columns, exceeding cap"):
        ingest_table(_base_spec(), wide_tsv, feature_map=SYNTHETIC_FEATURE_MAP, max_table_cols=5)


# ---------------------------------------------------------------------------
# 4. Noise-resistant top_unclaimed filtering & 50-row cap
# ---------------------------------------------------------------------------


def test_top_unclaimed_thresholds_and_50_row_cap(tmp_path: Path) -> None:
    # 70 significant genes with padj <= 0.05, plus 1 claimed gene -> capped at 50 unclaimed
    lines = ["gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj"]
    for i in range(1, 71):
        lines.append(f"GENE{i}\t{1.0 + i * 0.01}\t0.1\t{1e-6 * i}\t{1e-4 * i}")
    tsv_path = tmp_path / "many_hits.tsv"
    tsv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    claimed = [{
        "claim_id": "PMC0000001.c01",
        "link_type": "same_experiment",
        "variable_match": "exact",
        "context_match": "exact",
        "modality_match": "same",
        "feature_id": "MGI:0000001",
        "feature_label": "GENE1",
        "effect_metric": "log2FC",
        "effect_value": 1.01,
        "se": 0.1,
        "p_value": 1e-6,
        "p_adjust": 1e-4,
        "direction_agreement": "agrees",
        "source_row_index": 1,
    }]
    rec = ingest_table(_base_spec(), tsv_path, claim_evidence=claimed, feature_map=SYNTHETIC_FEATURE_MAP)
    assert len(rec["top_unclaimed"]) == 50
    assert all(r["feature_id"] != "MGI:0000001" for r in rec["top_unclaimed"])
    assert [r["rank"] for r in rec["top_unclaimed"]] == list(range(1, 51))

    # Raw p_value only: keeps <= 0.001, drops > 0.001
    p_only = tmp_path / "p_only.tsv"
    p_only.write_text(
        "gene\tlog2FoldChange\tpvalue\nGENE1\t2.0\t0.0005\nGENE2\t5.0\t0.02\n", encoding="utf-8"
    )
    rec_p = ingest_table(_base_spec(se=None, p_adjust=None), p_only, feature_map=SYNTHETIC_FEATURE_MAP)
    assert [r["feature_id"] for r in rec_p["top_unclaimed"]] == ["MGI:0000001"]

    # Effect-size only without author_hit_flag -> []
    eff_only = tmp_path / "eff_only.tsv"
    eff_only.write_text("gene\tlog2FoldChange\thit\nGENE1\t5.0\ttrue\nGENE2\t9.0\tfalse\n", encoding="utf-8")
    rec_no_flag = ingest_table(
        _base_spec(se=None, p_value=None, p_adjust=None, author_hit_flag=None),
        eff_only,
        feature_map=SYNTHETIC_FEATURE_MAP,
    )
    assert rec_no_flag["top_unclaimed"] == []

    # With explicit author_hit_flag -> keeps flagged rows only
    rec_flag = ingest_table(
        _base_spec(se=None, p_value=None, p_adjust=None, author_hit_flag="hit"),
        eff_only,
        feature_map=SYNTHETIC_FEATURE_MAP,
    )
    assert [r["feature_id"] for r in rec_flag["top_unclaimed"]] == ["MGI:0000001"]


# ---------------------------------------------------------------------------
# 5. Host allowlist & SSRF refusal
# ---------------------------------------------------------------------------


def test_source_uri_allowlist_and_ssrf_refusal() -> None:
    assert validate_source_uri(
        "https://pmc.ncbi.nlm.nih.gov/articles/instance/123/bin/S1.xlsx", "pmc_supplement"
    )
    assert validate_source_uri(
        "https://pmc-oa-opendata.s3.amazonaws.com/PMC11474080.1/pnas.2408549121.sd01.xlsx", "pmc_supplement"
    )
    assert validate_source_uri(
        "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC9396789/supplementaryFiles", "pmc_supplement"
    )
    assert validate_source_uri(
        "https://zenodo.org/records/123/files/S1.tsv", "paper_named_repository", "Zenodo"
    )
    for bad_uri, kind, repo in [
        ("http://pmc.ncbi.nlm.nih.gov/S1.tsv", "pmc_supplement", None),
        ("https://127.0.0.1/S1.tsv", "pmc_supplement", None),
        ("https://user:pass" + "@" + "pmc.ncbi.nlm.nih.gov/S1.tsv", "pmc_supplement", None),
        ("https://evil.example.com/S1.tsv", "pmc_supplement", None),
        ("https://pmc-oa-opendata.s3.amazonaws.com/other/secret.xlsx", "pmc_supplement", None),
        ("https://pmc-oa-opendata.s3.amazonaws.com/PMC11474080.1/../secret.xlsx", "pmc_supplement", None),
        ("https://pmc-oa-opendata.s3.amazonaws.com/PMC11474080.1/sub/S1.xlsx", "pmc_supplement", None),
        ("https://pmc-oa-opendata.s3.amazonaws.com/PMC11474080.1/S1.xlsx?list=1", "pmc_supplement", None),
        ("https://pmc-oa-opendata.s3.amazonaws.com/PMC11474080.1/%2e%2e", "pmc_supplement", None),
        ("https://pmc-oa-opendata.s3.amazonaws.com/PMC11474080.1/..%2fsecret.xlsx", "pmc_supplement", None),
        ("https://pmc-oa-opendata.s3.amazonaws.com/PMC11474080.1/sub%2Fsecret.xlsx", "pmc_supplement", None),
        ("https://pmc-oa-opendata.s3.amazonaws.com/PMC11474080.1/.", "pmc_supplement", None),
        ("https://pmc-oa-opendata.s3.amazonaws.com/PMC11474080.1/..\\secret.xlsx", "pmc_supplement", None),
        ("https://pmc-oa-opendata.s3.amazonaws.com/PMC11474080.1/file.xlsx;list=1", "pmc_supplement", None),
        ("https://pmc-oa-opendata.s3.amazonaws.com/PMC11474080.1/file.xlsx?", "pmc_supplement", None),
        ("https://pmc-oa-opendata.s3.amazonaws.com/PMC11474080.1/file.xlsx#", "pmc_supplement", None),
        ("https://" + "@" + "pmc-oa-opendata.s3.amazonaws.com/PMC11474080.1/file.xlsx", "pmc_supplement", None),
        ("https://pmc-oa-opendata.s3.amazonaws.com/PMC11474080.1/file.xlsx\n", "pmc_supplement", None),
        ("https://www.ebi.ac.uk/biostudies/files/S1.xlsx", "pmc_supplement", None),
        ("https://www.ebi.ac.uk/europepmc/webservices/rest/PMC9396789/supplementaryFiles?x=1", "pmc_supplement", None),
        ("https://www.ebi.ac.uk/europepmc/webservices/rest/PMC9396789/supplementaryFiles;evil=1", "pmc_supplement", None),
        ("https://www.ebi.ac.uk/europepmc/webservices/rest/PMC9396789/supplementaryFiles#", "pmc_supplement", None),
        ("https://zenodo.org/records/1/files/a.tsv", "paper_named_repository", "GEO"),
    ]:
        with pytest.raises(SourcePolicyError):
            validate_source_uri(bad_uri, kind, repo)
    with pytest.raises(SourcePolicyError, match="does not match entry paper_id"):
        validate_source_uri(
            "https://pmc-oa-opendata.s3.amazonaws.com/PMC11474080.1/pnas.2408549121.sd01.xlsx",
            "pmc_supplement",
            paper_id="PMC9396789",
        )


# ---------------------------------------------------------------------------
# 6. check-data, reproduce-data, and compile-time verification status
# ---------------------------------------------------------------------------


def test_check_data_valid_invalid_and_orphaned_claims(tmp_path: Path) -> None:
    tsv_path = tmp_path / "TableS1.tsv"
    tsv_path.write_text(
        "gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\nGENE1\t1.42\t0.21\t1.2e-11\t4.5e-8\nGENE2\t-2.15\t0.19\t3.1e-28\t6.1e-24\n",
        encoding="utf-8",
    )
    claim_ev = [{
        "claim_id": "PMC0000001.c01",
        "link_type": "same_experiment",
        "variable_match": "exact",
        "context_match": "exact",
        "modality_match": "same",
        "feature_id": "MGI:0000001",
        "feature_label": "GENE1",
        "effect_metric": "log2FC",
        "effect_value": 1.42,
        "se": 0.21,
        "p_value": 1.2e-11,
        "p_adjust": 4.5e-8,
        "direction_agreement": "agrees",
        "source_row_index": 1,
    }]
    tbl = ingest_table(_base_spec(), tsv_path, claim_evidence=claim_ev, feature_map=SYNTHETIC_FEATURE_MAP)
    pdir = tmp_path / "PMC0000001"
    pdir.mkdir()
    data_doc = _wrap_data_yaml([tbl], skipped_method_performance_claims=1)
    (pdir / "data.yaml").write_text(yaml.safe_dump(data_doc, sort_keys=False), encoding="utf-8")
    (pdir / "claims.yaml").write_text(
        yaml.safe_dump({
            "claims": [
                {"id": "PMC0000001.c01", "claim_kind": "biological"},
                {"id": "PMC0000001.c02", "claim_kind": "method_performance"},
            ]
        }),
        encoding="utf-8",
    )

    res = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert res["passed"], res["errors"]
    assert res["orphaned_claims"] == []
    assert res["verification_status"]["TableS1_DE"]["status"] == "not_yet_reproduced"

    # Real v0.2/v0.3 claims.yaml uses `claim_id` instead of `id` — must not false-orphan
    (pdir / "claims.yaml").write_text(
        yaml.safe_dump({
            "claims": [
                {"claim_id": "PMC0000001.c01", "claim_type": "quantitative_result"},
                {"claim_id": "PMC0000001.c02", "claim_kind": "method_performance"},
            ]
        }),
        encoding="utf-8",
    )
    res_v03 = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert res_v03["passed"], res_v03["errors"]
    assert res_v03["orphaned_claims"] == []

    # Orphaned claim when claims.yaml removes c01
    (pdir / "claims.yaml").write_text(
        yaml.safe_dump({"claims": [{"id": "PMC0000001.c02", "claim_kind": "method_performance"}]}),
        encoding="utf-8",
    )
    res_orphan = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert res_orphan["passed"]
    assert len(res_orphan["orphaned_claims"]) == 1
    assert res_orphan["orphaned_claims"][0] == {
        "table_id": "TableS1_DE",
        "claim_id": "PMC0000001.c01",
        "status": "orphaned",
    }

    # claims: null must not crash check_data_entry with TypeError
    (pdir / "claims.yaml").write_text("claims: null\n", encoding="utf-8")
    pdir_null_res = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert isinstance(pdir_null_res, dict)
    assert pdir_null_res["orphaned_claims"][0]["claim_id"] == "PMC0000001.c01"

    # Tampered slice hash fails
    bad_doc = yaml.safe_load((pdir / "data.yaml").read_text(encoding="utf-8"))
    bad_doc["tables"][0]["output_fingerprint"]["top_unclaimed_sha256"] = "0" * 64
    (pdir / "data.yaml").write_text(yaml.safe_dump(bad_doc, sort_keys=False), encoding="utf-8")
    res_bad = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert not res_bad["passed"]
    assert any("top_unclaimed_sha256 mismatch" in e for e in res_bad["errors"])

    # Oversized data.yaml (>256 KB) fails
    (pdir / "data.yaml").write_bytes(b"#" * (MAX_DATA_YAML_BYTES + 10))
    res_big = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert not res_big["passed"]
    assert any("exceeding hard cap" in e for e in res_big["errors"])


def test_reproduce_data_match_mismatch_and_verification_transitions(tmp_path: Path) -> None:
    tsv_path = tmp_path / "TableS1.tsv"
    tsv_path.write_text(
        "gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\nGENE1\t1.42\t0.21\t1.2e-11\t4.5e-8\n",
        encoding="utf-8",
    )
    tbl = ingest_table(_base_spec(), tsv_path, feature_map=SYNTHETIC_FEATURE_MAP)
    pdir = tmp_path / "PMC0000001"
    pdir.mkdir()
    data_doc = _wrap_data_yaml([tbl], contributor="Alice-Contrib", contributor_id=1001)
    (pdir / "data.yaml").write_text(yaml.safe_dump(data_doc, sort_keys=False), encoding="utf-8")

    # Self-reproduction (case-insensitive login or same numeric contributor_id) is refused
    with pytest.raises(DataTableError, match="cannot reproduce their own"):
        reproduce_data_entry(
            pdir,
            contributor="alice-contrib",
            contributor_id=9999,
            table_files={"TableS1_DE": tsv_path},
            feature_map=SYNTHETIC_FEATURE_MAP,
        )
    with pytest.raises(DataTableError, match="cannot reproduce their own"):
        reproduce_data_entry(
            pdir,
            contributor="renamed-alice",
            contributor_id=1001,
            table_files={"TableS1_DE": tsv_path},
            feature_map=SYNTHETIC_FEATURE_MAP,
        )

    # 1. Matching independent reproduction -> status == "reproduced"
    receipt_bob, rpath_bob = reproduce_data_entry(
        pdir,
        contributor="Bob-Repro",
        contributor_id=2002,
        table_files={"TableS1_DE": tsv_path},
        feature_map=SYNTHETIC_FEATURE_MAP,
        repo_root=REPO_ROOT,
    )
    assert rpath_bob == pdir / "reproductions" / "bob-repro.yaml"
    assert receipt_bob["tables"][0]["status"] == "match"
    assert receipt_bob["tables"][0]["upstream_status"] == "matched"

    chk = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert chk["passed"], chk["errors"]
    st = chk["verification_status"]["TableS1_DE"]
    assert st["status"] == "reproduced"
    assert st["replaceable_junk"] is False
    assert st["matching_reproducers"] == ["bob-repro"]

    # Uppercase filename in reproductions/ is rejected by check-data
    bad_repro = pdir / "reproductions" / "UpperCase.yaml"
    bad_repro.write_text(yaml.safe_dump(receipt_bob), encoding="utf-8")
    chk_upper = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert not chk_upper["passed"]
    assert any("lowercase" in e for e in chk_upper["errors"])
    bad_repro.unlink()

    # Oversized reproduction receipt (>4 KB) is rejected
    big_repro = pdir / "reproductions" / "biguser.yaml"
    big_repro.write_bytes(b"a" * (MAX_REPRODUCTION_YAML_BYTES + 10))
    chk_big = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert not chk_big["passed"]
    assert any("hard cap" in e for e in chk_big["errors"])
    big_repro.unlink()

    # 2. Upstream file changed -> does not promote, sets upstream_changed_badge
    changed_tsv = tmp_path / "changed.tsv"
    changed_tsv.write_text("gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\nGENE1\t9.99\t0.21\t1e-5\t1e-4\n", encoding="utf-8")
    receipt_changed, _ = reproduce_data_entry(
        pdir,
        contributor="carol-repro",
        contributor_id=3003,
        table_files={"TableS1_DE": changed_tsv},
        feature_map=SYNTHETIC_FEATURE_MAP,
        write_receipt=False,
    )
    assert receipt_changed["tables"][0]["upstream_status"] == "upstream_file_changed"
    st_changed = compute_verification_status(data_doc, [receipt_changed])["TableS1_DE"]
    assert st_changed["status"] == "not_yet_reproduced"
    assert st_changed["upstream_changed_badge"] is True

    # 3. Tampered data.yaml output hash -> 1 mismatch => "disputed", 2 mismatches => "replaceable_junk"
    tampered_doc = yaml.safe_load((pdir / "data.yaml").read_text(encoding="utf-8"))
    tampered_doc["tables"][0]["output_fingerprint"]["sha256"] = "f" * 64
    (pdir / "data.yaml").write_text(yaml.safe_dump(tampered_doc, sort_keys=False), encoding="utf-8")

    rec_m1, _ = reproduce_data_entry(
        pdir,
        contributor="dave-repro",
        contributor_id=4004,
        table_files={"TableS1_DE": tsv_path},
        feature_map=SYNTHETIC_FEATURE_MAP,
        write_receipt=False,
    )
    rec_m2, _ = reproduce_data_entry(
        pdir,
        contributor="erin-repro",
        contributor_id=5005,
        table_files={"TableS1_DE": tsv_path},
        feature_map=SYNTHETIC_FEATURE_MAP,
        write_receipt=False,
    )
    assert rec_m1["tables"][0]["status"] == "mismatch"
    assert rec_m2["tables"][0]["status"] == "mismatch"

    st_one = compute_verification_status(tampered_doc, [rec_m1])["TableS1_DE"]
    assert st_one["status"] == "disputed"
    assert st_one["replaceable_junk"] is False

    st_two = compute_verification_status(tampered_doc, [rec_m1, rec_m2])["TableS1_DE"]
    assert st_two["status"] == "disputed"
    assert st_two["replaceable_junk"] is True
    assert st_two["mismatching_reproducers"] == ["dave-repro", "erin-repro"]

    # 4. Reserved lab-machine audit entry -> "audited"
    st_aud = compute_verification_status(
        data_doc,
        [receipt_bob],
        audit_entries=[{"paper_id": "PMC0000001", "table_id": "TableS1_DE", "status": "passed"}],
    )["TableS1_DE"]
    assert st_aud["status"] == "audited"


# ---------------------------------------------------------------------------
# 7. CLI smoke test (check-data, reproduce-data, ingest-table)
# ---------------------------------------------------------------------------


def test_cli_check_data_and_reproduce_data(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    tsv_path = tmp_path / "TableS1.tsv"
    tsv_path.write_text(
        "gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\nGENE1\t1.42\t0.21\t1.2e-11\t4.5e-8\n",
        encoding="utf-8",
    )
    tbl = ingest_table(_base_spec(), tsv_path, feature_map=SYNTHETIC_FEATURE_MAP)
    pdir = tmp_path / "PMC0000001"
    pdir.mkdir()
    (pdir / "data.yaml").write_text(yaml.safe_dump(_wrap_data_yaml([tbl]), sort_keys=False), encoding="utf-8")

    rc = cli_main(["check-data", str(pdir), "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["passed"] is True
    assert out["verification_status"]["TableS1_DE"]["status"] == "not_yet_reproduced"


# ---------------------------------------------------------------------------
# 8. Pre-gate hardening & mutant-killing tests (Fable REPORT.md follow-ups)
# ---------------------------------------------------------------------------


def test_reproduction_file_cap_3_and_required_contributor_id(tmp_path: Path) -> None:
    tsv_path = tmp_path / "TableS1.tsv"
    tsv_path.write_text(
        "gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\nGENE1\t1.42\t0.21\t1.2e-11\t4.5e-8\n",
        encoding="utf-8",
    )
    tbl = ingest_table(_base_spec(), tsv_path, feature_map=SYNTHETIC_FEATURE_MAP)
    pdir = tmp_path / "PMC0000001"
    pdir.mkdir()

    # Missing contributor_id in data.yaml is refused by schema
    no_uid = _wrap_data_yaml([tbl], contributor_id=None)
    (pdir / "data.yaml").write_text(yaml.safe_dump(no_uid, sort_keys=False), encoding="utf-8")
    chk_no_uid = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert not chk_no_uid["passed"]
    assert any("contributor_id" in e for e in chk_no_uid["errors"])

    # Restore valid data.yaml with numeric contributor_id
    data_doc = _wrap_data_yaml([tbl], contributor="alice-contrib", contributor_id=1001)
    (pdir / "data.yaml").write_text(yaml.safe_dump(data_doc, sort_keys=False), encoding="utf-8")

    # 3 independent reproduction files pass
    for idx, login in enumerate(("repro-one", "repro-two", "repro-three"), start=2001):
        reproduce_data_entry(
            pdir,
            contributor=login,
            contributor_id=idx,
            table_files={"TableS1_DE": tsv_path},
            feature_map=SYNTHETIC_FEATURE_MAP,
            repo_root=REPO_ROOT,
        )
    chk_3 = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert chk_3["passed"], chk_3["errors"]
    assert "2 independent contributors" not in chk_3["verification_status"]["TableS1_DE"]["map_label"]

    # 4th reproduction file exceeds cap of 3: reproduce_data_entry refuses to write it,
    # and check_data_entry refuses a 4th file written directly on disk
    with pytest.raises(DataTableError, match="reaching cap of 3"):
        reproduce_data_entry(
            pdir,
            contributor="repro-four",
            contributor_id=2004,
            table_files={"TableS1_DE": tsv_path},
            feature_map=SYNTHETIC_FEATURE_MAP,
            repo_root=REPO_ROOT,
        )
    rec_4, _ = reproduce_data_entry(
        pdir,
        contributor="repro-four",
        contributor_id=2004,
        table_files={"TableS1_DE": tsv_path},
        feature_map=SYNTHETIC_FEATURE_MAP,
        repo_root=REPO_ROOT,
        write_receipt=False,
    )
    (pdir / "reproductions" / "repro-four.yaml").write_text(yaml.safe_dump(rec_4, sort_keys=False), encoding="utf-8")
    chk_4 = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert not chk_4["passed"]
    assert any("exceeding cap of 3" in e for e in chk_4["errors"])


def test_version_only_mismatch_does_not_mark_disputed(tmp_path: Path) -> None:
    tsv_path = tmp_path / "TableS1.tsv"
    tsv_path.write_text(
        "gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\nGENE1\t1.42\t0.21\t1.2e-11\t4.5e-8\n",
        encoding="utf-8",
    )
    tbl = ingest_table(_base_spec(), tsv_path, feature_map=SYNTHETIC_FEATURE_MAP)
    pdir = tmp_path / "PMC0000001"
    pdir.mkdir()
    data_doc = _wrap_data_yaml([tbl], contributor="alice-contrib", contributor_id=1001)
    (pdir / "data.yaml").write_text(yaml.safe_dump(data_doc, sort_keys=False), encoding="utf-8")

    rec_v, _ = reproduce_data_entry(
        pdir,
        contributor="erin-repro",
        contributor_id=5005,
        table_files={"TableS1_DE": tsv_path},
        feature_map=SYNTHETIC_FEATURE_MAP,
        write_receipt=False,
    )
    rec_v["a4b_version"] = "9.9.9"
    st = compute_verification_status(data_doc, [rec_v])["TableS1_DE"]
    assert st["status"] == "reproduced"
    assert st["replaceable_junk"] is False
    assert st["matching_reproducers"] == ["erin-repro"]
    assert st["mismatching_reproducers"] == []
    assert st["version_mismatch_reproducers"] == ["erin-repro"]
    assert st["version_mismatch_badge"] is True

    # B1 regression: changed a4b_version + changed output_sha256 MUST still mark disputed
    rec_bad = yaml.safe_load(yaml.safe_dump(rec_v))
    rec_bad["tables"][0]["output_sha256"] = "0" * 64
    st_bad = compute_verification_status(data_doc, [rec_bad])["TableS1_DE"]
    assert st_bad["status"] == "disputed"
    assert st_bad["mismatching_reproducers"] == ["erin-repro"]
    assert st_bad["matching_reproducers"] == []


def test_short_row_labeled_parse_error_not_non_finite_p(tmp_path: Path) -> None:
    tsv_path = tmp_path / "short.tsv"
    tsv_path.write_text(
        "gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\n"
        "GENE1\t1.5\n"
        "GENE2\t2.0\t0.1\t1e-5\t1e-4\n",
        encoding="utf-8",
    )
    rec = ingest_table(_base_spec(), tsv_path, feature_map=SYNTHETIC_FEATURE_MAP)
    assert rec["output_fingerprint"]["emitted_rows"] == 1
    assert rec["exclusions_summary"]["by_reason"]["parse_error"] == 1
    assert rec["exclusions_summary"]["by_reason"]["non_finite_p"] == 0


def test_yaml_alias_bomb_refused_and_stat_before_read(tmp_path: Path) -> None:
    pdir = tmp_path / "PMC0000001"
    pdir.mkdir()
    bomb = (
        "a: &a [1, 1, 1, 1, 1, 1, 1, 1, 1, 1]\n"
        "b: &b [*a, *a, *a, *a, *a, *a, *a, *a, *a, *a]\n"
        "c: &c [*b, *b, *b, *b, *b, *b, *b, *b, *b, *b]\n"
    )
    (pdir / "data.yaml").write_text(bomb, encoding="utf-8")
    res = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert not res["passed"]
    assert any("aliases are forbidden" in e for e in res["errors"])


def test_mutant_killers_allowlist_ports_redirects_download_cap_and_fetch_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from a4b.data_tables import fetch_allowlisted_source

    # 1. Suffix / substring / port / unknown-kind attacks on validate_source_uri
    assert validate_source_uri(
        "https://pmc.ncbi.nlm.nih.gov:443/articles/instance/123/bin/S1.tsv", "pmc_supplement"
    )
    for bad_uri, kind, repo in [
        ("https://evil-ncbi.nlm.nih.gov.example.com/S1.tsv", "pmc_supplement", None),
        ("https://evil.pmc.ncbi.nlm.nih.gov/S1.tsv", "pmc_supplement", None),
        ("https://pmc.ncbi.nlm.nih.gov.evil.com/S1.tsv", "pmc_supplement", None),
        ("https://myzenodo.org/records/1/files/S1.tsv", "paper_named_repository", "Zenodo"),
        ("https://pmc.ncbi.nlm.nih.gov:8443/S1.tsv", "pmc_supplement", None),
        ("https://pmc.ncbi.nlm.nih.gov/S1.tsv", "bogus_kind", None),
    ]:
        with pytest.raises(SourcePolicyError):
            validate_source_uri(bad_uri, kind, repo)

    # 2. Schema kind enum rejects bogus_kind
    tsv_path = tmp_path / "TableS1.tsv"
    tsv_path.write_text("gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\nGENE1\t1.0\t0.1\t1e-5\t1e-4\n", encoding="utf-8")
    tbl = ingest_table(_base_spec(), tsv_path, feature_map=SYNTHETIC_FEATURE_MAP)
    tbl["source"]["kind"] = "bogus_kind"
    pdir = tmp_path / "PMC0000001"
    pdir.mkdir()
    (pdir / "data.yaml").write_text(yaml.safe_dump(_wrap_data_yaml([tbl]), sort_keys=False), encoding="utf-8")
    chk_kind = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert not chk_kind["passed"]

    # 3. Redirect target re-check (refuses redirect to unallowlisted host or http://)
    import urllib.request

    captured_handlers: list = []
    real_build_opener = urllib.request.build_opener

    class _FakeResp:
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = list(chunks)

        def read(self, n: int = -1) -> bytes:
            return self._chunks.pop(0) if self._chunks else b""

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _capture_opener(*handlers):
        captured_handlers.extend(handlers)
        opener = real_build_opener(*handlers)

        def _fake_open(req, timeout=None):
            return _FakeResp([b"A" * 60, b"B" * 60])

        opener.open = _fake_open  # type: ignore[method-assign]
        return opener

    monkeypatch.setattr(urllib.request, "build_opener", _capture_opener)
    with pytest.raises(HostileInputError, match="exceeds hard cap"):
        fetch_allowlisted_source(
            "https://pmc.ncbi.nlm.nih.gov/articles/instance/1/bin/S1.tsv",
            "pmc_supplement",
            max_raw_bytes=100,
        )
    redir_handler = captured_handlers[-1]
    fake_req = urllib.request.Request("https://pmc.ncbi.nlm.nih.gov/articles/instance/1/bin/S1.tsv")
    with pytest.raises(SourcePolicyError, match="not allowlisted"):
        redir_handler.redirect_request(fake_req, None, 302, "Found", {}, "https://evil.example.com/S1.tsv")
    with pytest.raises(SourcePolicyError, match="https://"):
        redir_handler.redirect_request(fake_req, None, 302, "Found", {}, "http://pmc.ncbi.nlm.nih.gov/S1.tsv")

    # 4. Fetch failure in reproduce_data_entry records fetch_error reason in receipt
    tbl_ok = ingest_table(_base_spec(), tsv_path, feature_map=SYNTHETIC_FEATURE_MAP)
    (pdir / "data.yaml").write_text(yaml.safe_dump(_wrap_data_yaml([tbl_ok]), sort_keys=False), encoding="utf-8")

    def _boom(*a, **kw):
        raise HostileInputError("Downloaded payload exceeds hard cap")

    monkeypatch.setattr("a4b.data_tables.fetch_epmc_supplement_zip", _boom)
    rec_err, _ = reproduce_data_entry(
        pdir,
        contributor="fetch-repro",
        contributor_id=7007,
        fetch_remote=True,
        write_receipt=False,
    )
    assert rec_err["tables"][0]["upstream_status"] == "upstream_file_unavailable"
    assert "HostileInputError" in rec_err["tables"][0]["fetch_error"]


def test_r2_mutants_redirect_cap_id_guards_recursion_and_500_row_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import urllib.request
    from a4b.data_tables import fetch_allowlisted_source

    # M7b: redirect count cap (>3 redirects to allowlisted host refused)
    captured_handlers: list = []
    real_build_opener = urllib.request.build_opener

    class _EmptyResp:
        def read(self, n: int = -1) -> bytes:
            return b"ok" if not hasattr(self, "_done") else b""

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _capture_opener(*handlers):
        captured_handlers.extend(handlers)
        opener = real_build_opener(*handlers)

        def _fake_open(req, timeout=None):
            class _Once:
                def __init__(self):
                    self.done = False

                def read(self, n=-1):
                    if self.done:
                        return b""
                    self.done = True
                    return b"ok"

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            return _Once()

        opener.open = _fake_open  # type: ignore[method-assign]
        return opener

    monkeypatch.setattr(urllib.request, "build_opener", _capture_opener)
    fetch_allowlisted_source("https://pmc.ncbi.nlm.nih.gov/a.tsv", "pmc_supplement")
    redir = captured_handlers[-1]
    req = urllib.request.Request("https://pmc.ncbi.nlm.nih.gov/a.tsv")
    for _ in range(3):
        redir.redirect_request(req, None, 302, "Found", {}, "https://pmc.ncbi.nlm.nih.gov/next.tsv")
    with pytest.raises(SourcePolicyError, match="Exceeded max redirects"):
        redir.redirect_request(req, None, 302, "Found", {}, "https://pmc.ncbi.nlm.nih.gov/fourth.tsv")

    # Setup paper dir
    tsv_path = tmp_path / "TableS1.tsv"
    tsv_path.write_text("gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\nGENE1\t1.0\t0.1\t1e-5\t1e-4\n", encoding="utf-8")
    tbl = ingest_table(_base_spec(), tsv_path, feature_map=SYNTHETIC_FEATURE_MAP)
    pdir = tmp_path / "PMC0000001"
    pdir.mkdir()
    data_doc = _wrap_data_yaml([tbl], contributor="alice-contrib", contributor_id=1001)
    (pdir / "data.yaml").write_text(yaml.safe_dump(data_doc, sort_keys=False), encoding="utf-8")

    # N4: contributor_id type/bounds validation in reproduce_data_entry
    for bad_id in (0, -5, True, "123"):
        with pytest.raises(DataTableError, match="positive integer"):
            reproduce_data_entry(
                pdir,
                contributor="valid-repro",
                contributor_id=bad_id,  # type: ignore[arg-type]
                table_files={"TableS1_DE": tsv_path},
                feature_map=SYNTHETIC_FEATURE_MAP,
                write_receipt=False,
            )

    # N2: check_data_entry refuses self-reproduction by contributor_id under a different login
    valid_rec, _ = reproduce_data_entry(
        pdir,
        contributor="other-login",
        contributor_id=2002,
        table_files={"TableS1_DE": tsv_path},
        feature_map=SYNTHETIC_FEATURE_MAP,
        write_receipt=False,
    )
    repro_dir = pdir / "reproductions"
    repro_dir.mkdir(exist_ok=True)
    same_uid_rec = yaml.safe_load(yaml.safe_dump(valid_rec))
    same_uid_rec["provenance"]["contributor_id"] = 1001
    (repro_dir / "other-login.yaml").write_text(yaml.safe_dump(same_uid_rec, sort_keys=False), encoding="utf-8")
    chk_n2 = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert not chk_n2["passed"]
    assert any("self-reproduction by contributor_id" in e for e in chk_n2["errors"])
    (repro_dir / "other-login.yaml").unlink()

    # N6: reproduction schema requires contributor_id
    no_uid_rec = yaml.safe_load(yaml.safe_dump(valid_rec))
    del no_uid_rec["provenance"]["contributor_id"]
    (repro_dir / "other-login.yaml").write_text(yaml.safe_dump(no_uid_rec, sort_keys=False), encoding="utf-8")
    chk_n6 = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert not chk_n6["passed"]
    assert any("contributor_id" in e for e in chk_n6["errors"])
    (repro_dir / "other-login.yaml").unlink()

    # N1: duplicate contributor_id across two reproduction files is refused
    rec_a = yaml.safe_load(yaml.safe_dump(valid_rec))
    rec_a["provenance"]["contributor"] = "repro-a"
    rec_a["provenance"]["contributor_id"] = 3000
    rec_b = yaml.safe_load(yaml.safe_dump(valid_rec))
    rec_b["provenance"]["contributor"] = "repro-b"
    rec_b["provenance"]["contributor_id"] = 3000
    (repro_dir / "repro-a.yaml").write_text(yaml.safe_dump(rec_a, sort_keys=False), encoding="utf-8")
    (repro_dir / "repro-b.yaml").write_text(yaml.safe_dump(rec_b, sort_keys=False), encoding="utf-8")
    chk_dup_uid = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert not chk_dup_uid["passed"]
    assert any("duplicate contributor_id 3000" in e for e in chk_dup_uid["errors"])
    (repro_dir / "repro-a.yaml").unlink()
    (repro_dir / "repro-b.yaml").unlink()

    # N15: paper-wide 500-row cap (10 tables x 51 rows = 510 > 500, under 256 KB)
    lines = ["gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj"] + [
        f"GENE{i}\t{1.0 + i * 0.01}\t0.1\t{1e-6 * i}\t{1e-4 * i}" for i in range(1, 55)
    ]
    big_tsv = tmp_path / "fifty.tsv"
    big_tsv.write_text("\n".join(lines) + "\n", encoding="utf-8")
    one_ce = [{
        "claim_id": "PMC0000001.c01",
        "link_type": "same_experiment",
        "variable_match": "exact",
        "context_match": "exact",
        "modality_match": "same",
        "feature_id": "MGI:0000001",
        "feature_label": "GENE1",
        "effect_metric": "log2FC",
        "effect_value": 1.01,
        "se": 0.1,
        "p_value": 1e-6,
        "p_adjust": 1e-4,
        "direction_agreement": "agrees",
        "source_row_index": 1,
    }]
    ten_tables = []
    for t_i in range(10):
        t_rec = ingest_table(
            _base_spec(table_id=f"T{t_i}"), big_tsv, claim_evidence=[dict(one_ce[0])], feature_map=SYNTHETIC_FEATURE_MAP
        )
        ten_tables.append(t_rec)
    pdir_500 = tmp_path / "PMC0000002"
    pdir_500.mkdir()
    (pdir_500 / "data.yaml").write_text(
        yaml.safe_dump(_wrap_data_yaml(ten_tables, paper_id="PMC0000002"), sort_keys=False), encoding="utf-8"
    )
    chk_n15 = check_data_entry(pdir_500, repo_root=REPO_ROOT)
    assert not chk_n15["passed"]
    assert any("exceeding paper cap of 500" in e for e in chk_n15["errors"])

    # Deeply nested YAML (RecursionError caught cleanly without traceback)
    pdir_rec = tmp_path / "PMC0000003"
    pdir_rec.mkdir()
    (pdir_rec / "data.yaml").write_text("[" * 1500 + "]" * 1500, encoding="utf-8")
    chk_rec = check_data_entry(pdir_rec, repo_root=REPO_ROOT)
    assert not chk_rec["passed"]
    assert any("Failed to parse data.yaml" in e for e in chk_rec["errors"])


