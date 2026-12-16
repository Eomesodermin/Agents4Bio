"""KAN-94: Shared bulk RNA-seq counts (Route C), pilot species coverage, m0 approximate_reconstruction,
missing-sample exclusions, and zero-parse.py import-hook verification."""

from __future__ import annotations

import csv
import gzip
import hashlib
import importlib.abc
import importlib.util
import json
from pathlib import Path
import shutil
import sqlite3
import sys
from typing import Any

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_ROOT = REPO_ROOT / "examples"
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import checker, route_c, triage  # noqa: E402
from a4b.cli import main as cli_main  # noqa: E402
from a4b.compiler import (  # noqa: E402
    _link_reproduction,
    classify_claim_reproduction,
    compile_map,
    render_question_view,
)
from a4b.data_fetch import InsecureSourceError  # noqa: E402
from a4b.models import run_dataset_models, run_models_from_tables  # noqa: E402
from a4b.schema_validator import load_and_validate  # noqa: E402

pytestmark = pytest.mark.usefixtures("no_network")

HUMAN_TAXON = "NCBITaxon:9606"
MOUSE_TAXON = "NCBITaxon:10090"
RNA_SEQ_MODALITY = "OBI:0001271"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _ForbidParseImportFinder(importlib.abc.MetaPathFinder):
    """MetaPathFinder that fails loudly if any contributor `parse` module is ever imported."""

    def __init__(self) -> None:
        self.attempted: list[str] = []

    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> None:
        if fullname == "parse" or fullname.endswith(".parse"):
            self.attempted.append(fullname)
            raise AssertionError(f"Forbidden contributor parse module import attempted: {fullname!r}")
        return None


def _install_no_parse_import_guards(monkeypatch: pytest.MonkeyPatch) -> _ForbidParseImportFinder:
    finder = _ForbidParseImportFinder()
    monkeypatch.setattr(sys, "meta_path", [finder, *sys.meta_path])

    orig_spec_from_file = importlib.util.spec_from_file_location

    def _guarded_spec_from_file(name: str, location: Any = None, *args: Any, **kwargs: Any):
        loc_str = str(location or "")
        if Path(loc_str).name == "parse.py" or name == "parse":
            raise AssertionError(f"Forbidden spec_from_file_location on contributor parse.py: {loc_str}")
        return orig_spec_from_file(name, location, *args, **kwargs)

    monkeypatch.setattr(importlib.util, "spec_from_file_location", _guarded_spec_from_file)

    def _forbid_exec(*args: Any, **kwargs: Any):
        raise AssertionError("Forbidden _execute_adapter invocation during manifest-only run")

    monkeypatch.setattr(checker, "_execute_adapter", _forbid_exec)
    return finder


def _write_geo_bulk_dataset(
    base_dir: Path,
    *,
    dataset_id: str,
    taxon: str,
    route_c_cfg: dict[str, Any],
    samples_rows: list[dict[str, Any]],
    comp_marker: str | None = None,
) -> Path:
    ds_dir = base_dir / dataset_id
    (ds_dir / "contrasts").mkdir(parents=True, exist_ok=True)
    (ds_dir / "fixtures").mkdir(parents=True, exist_ok=True)

    samples_file = route_c_cfg.get("samples_file", "samples.tsv")
    samples_bytes = pd.DataFrame(samples_rows).to_csv(sep="\t", index=False).encode("utf-8")
    (ds_dir / samples_file).write_bytes(samples_bytes)

    manifest: dict[str, Any] = {
        "schema_version": "0.1",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "dataset_id": dataset_id,
        "taxon": taxon,
        "modality": RNA_SEQ_MODALITY,
        "declared_scale": "raw_counts",
        "unit_of_replication": "donor" if taxon == HUMAN_TAXON else "animal",
        "replicate_unit_evidence": "repository_metadata",
        "sex_evidence": "repository_metadata",
        "expected_sample_count": len(samples_rows),
        "sources": [
            {
                "kind": "contributor_sample_sheet",
                "url": None,
                "local_name": samples_file,
                "sha256": _sha256_bytes(samples_bytes),
                "bytes": len(samples_bytes),
            }
        ],
        "exclusions": [],
        "positive_controls": [],
        "route_c": route_c_cfg,
    }
    (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

    contrast: dict[str, Any] = {
        "schema_version": "0.1",
        "contrast_id": f"{dataset_id}.treat_vs_ctrl",
        "dataset_id": dataset_id,
        "question_title": "Treatment vs control bulk RNA-seq",
        "variable": {"kind": "drug", "target": "CHEBI:9168"},
        "variable_type": "two_group",
        "group_column": "treatment",
        "case_value": "treated",
        "reference_value": "control",
        "unit_of_replication": manifest["unit_of_replication"],
        "author_model_spec": {"unit": "replicate", "test": "ols_log1p"},
        "context": {"taxon": taxon},
    }
    if comp_marker is not None:
        contrast["composition_marker_column"] = comp_marker
    (ds_dir / "contrasts" / "treat_vs_ctrl.yaml").write_text(
        yaml.safe_dump(contrast, sort_keys=False), encoding="utf-8"
    )
    return ds_dir


# --- 1. Pilot species coverage & default shared counts policy ---


def test_pilot_species_defaults_cover_registry_and_exclude_dee2_share_alike(tmp_path: Path) -> None:
    species_doc = yaml.safe_load((REPO_ROOT / "registry" / "species.yaml").read_text(encoding="utf-8"))
    for entry in species_doc["species"]:
        pol = route_c.get_default_shared_counts_resource(entry["taxon"], repo_root=REPO_ROOT)
        assert pol["taxon"] == entry["taxon"]
        if entry["taxon"] in (HUMAN_TAXON, MOUSE_TAXON):
            assert pol["route"] == "route_c"
            assert pol["default_provider"] == "recount3"
            assert set(pol["supported_providers"]) == {
                "recount3",
                "archs4",
                "geo_rnaseq_counts",
                "cellxgene_census",
            }
            assert pol["geo_rnaseq_counts_live"] is True
        else:
            assert pol["route"] == "route_b"
            assert pol["default_provider"] is None
            assert pol["fallback_route"] == "dataset_spec.yaml"
            assert "CC BY-SA 4.0" in pol["excluded_shared_resources"]["dee2"]

    for sp_name in ("rat", "c_elegans", "fruit_fly", "budding_yeast", "NCBITaxon:6239", "NCBITaxon:7227"):
        pol = route_c.get_default_shared_counts_resource(sp_name, repo_root=REPO_ROOT)
        assert pol["route"] == "route_b"
        with pytest.raises(route_c.RouteCError, match="only human"):
            route_c.normalize_route_c_species(sp_name)

    for bad_lic in ("CC BY-SA 4.0", "GPL-3.0", "NCBI-GEO"):
        with pytest.raises(route_c.RouteCLicenseError):
            route_c.validate_route_c_licence(bad_lic)

    assert route_c.validate_route_c_licence("NCBI-GEO", provider="geo_rnaseq_counts") == "NCBI-GEO"
    for bad_geo_lic in ("CC0 1.0", "CC BY 4.0", "MIT"):
        with pytest.raises(route_c.RouteCLicenseError):
            route_c.validate_route_c_licence(bad_geo_lic, provider="geo_rnaseq_counts")

    # N8: taxon_aliases in registry/species.yaml resolve cleanly
    yeast_alias = route_c.get_default_shared_counts_resource("NCBITaxon:559292", repo_root=REPO_ROOT)
    assert yeast_alias["species_key"] == "budding_yeast"
    assert yeast_alias["taxon"] == "NCBITaxon:4932"
    assert yeast_alias["route"] == "route_b"

    # N6: missing registry/species.yaml raises a clear error instead of misleading "unknown species"
    empty_repo = tmp_path / "no_species_repo"
    (empty_repo / "registry").mkdir(parents=True)
    (empty_repo / "registry" / "seed_terms.yaml").write_text("terms: []\n", encoding="utf-8")
    with pytest.raises(route_c.RouteCError, match="Missing species registry"):
        route_c.get_default_shared_counts_resource("rat", repo_root=empty_repo)

    # N8: triage recognizes geo_rnaseq_counts as Route C
    assert triage._resolve_accession_route(
        {"accession_id": "GSE164073", "provider": "geo_rnaseq_counts"}
    ) == ("route_c", "geo_rnaseq_counts")

    with pytest.raises(route_c.RouteCError):
        route_c.get_default_shared_counts_resource("unknown_organism_xyz", repo_root=REPO_ROOT)


def test_b1_colliding_numeric_gene_ids_resolve_via_ncbigene_first(tmp_path: Path) -> None:
    """B1 (Probes 01 & 02): all-digit Entrez GeneIDs must check NCBIGene:<id> before synonym lookup."""
    samples = pd.DataFrame(
        {"sample_id": ["S1", "S2", "S3"], "replicate_unit_id": ["S1", "S2", "S3"]}
    )

    # Human colliding IDs (1728=NQO1, 5071=PRKN, 5058=PAK1, 7157=TP53, plus unmapped 999999999)
    human_ids = ["1728", "5071", "5058", "7157", "999999999"]
    human_extracted = {
        f"S{j}": np.arange(len(human_ids), dtype=float) + float(j * 10 + 1)
        for j in (1, 2, 3)
    }
    h_df, h_meta = route_c._build_matrix_dataframe(
        human_ids,
        samples,
        ["S1", "S2", "S3"],
        human_extracted,
        taxon=HUMAN_TAXON,
        declared_scale="raw_counts",
        repo_root=REPO_ROOT,
        ncbi_gene_id_fallback=True,
    )
    assert list(h_df.index) == [
        "ENSG00000181019",
        "ENSG00000185345",
        "ENSG00000149269",
        "ENSG00000141510",
        "UNRESOLVED:999999999",
    ]
    assert h_meta["feature_mapping_rate"] == round(4 / 5, 4)

    # Mouse colliding IDs (666329, 100040870, 100101491 collide with numeric synonyms of other mouse genes)
    mouse_ids = ["666329", "100040870", "100101491", "11651"]
    mouse_extracted = {
        f"S{j}": np.arange(len(mouse_ids), dtype=float) + float(j * 10 + 1)
        for j in (1, 2, 3)
    }
    m_df, m_meta = route_c._build_matrix_dataframe(
        mouse_ids,
        samples,
        ["S1", "S2", "S3"],
        mouse_extracted,
        taxon=MOUSE_TAXON,
        declared_scale="raw_counts",
        repo_root=REPO_ROOT,
        ncbi_gene_id_fallback=True,
    )
    assert list(m_df.index) == [
        "ENSMUSG00000095912",
        "ENSMUSG00000095195",
        "ENSMUSG00000105953",
        "ENSMUSG00000001729",
    ]
    assert m_meta["feature_mapping_rate"] == 1.0

    # N5: duplicate mapped rows record merge count in feat_meta
    dup_df, dup_meta = route_c._build_matrix_dataframe(
        ["7157", "TP53"],
        samples,
        ["S1", "S2", "S3"],
        {"S1": np.array([10.0, 5.0]), "S2": np.array([20.0, 5.0]), "S3": np.array([30.0, 5.0])},
        taxon=HUMAN_TAXON,
        declared_scale="raw_counts",
        repo_root=REPO_ROOT,
        ncbi_gene_id_fallback=True,
    )
    assert list(dup_df.index) == ["ENSG00000141510"]
    assert float(dup_df.loc["ENSG00000141510", "S1"]) == 15.0
    assert dup_meta["n_raw_features"] == 2
    assert dup_meta["n_features"] == 1
    assert dup_meta["n_duplicate_mapped_rows_merged"] == 1


# --- 2. End-to-end GEO bulk RNA-seq without parse.py + import-hook proof ---


def test_geo_rnaseq_counts_host_allowlist_pinned() -> None:
    """Pin the NCBI GEO host allowlist and reject non-GEO hosts on /geo/download/?type=rnaseq_counts."""
    assert route_c.ROUTE_C_ALLOWED_HOSTS["geo_rnaseq_counts"] == frozenset({"www.ncbi.nlm.nih.gov"})

    for ok_url in (
        "https://www.ncbi.nlm.nih.gov/geo/download/?type=rnaseq_counts&acc=GSE164073&format=file&file=GSE164073_raw_counts_GRCh38.p13_NCBI.tsv.gz",
        "https://WWW.NCBI.NLM.NIH.GOV/geo/download/?type=rnaseq_counts&acc=GSE164073",
    ):
        assert route_c.validate_route_c_url(ok_url, provider="geo_rnaseq_counts") == ok_url

    for bad_url in (
        "https://evil.example/geo/download/?type=rnaseq_counts&acc=GSE164073&format=file&file=GSE164073_raw_counts_GRCh38.p13_NCBI.tsv.gz",
        "https://ftp.ncbi.nlm.nih.gov/geo/download/?type=rnaseq_counts&acc=GSE164073",
        "https://ncbi.nlm.nih.gov/geo/download/?type=rnaseq_counts&acc=GSE164073",
        "https://www.ncbi.nlm.nih.gov.evil.example/geo/download/?type=rnaseq_counts&acc=GSE164073",
        "https://recount-opendata.s3.amazonaws.com/geo/download/?type=rnaseq_counts&acc=GSE164073",
        "http://www.ncbi.nlm.nih.gov/geo/download/?type=rnaseq_counts&acc=GSE164073",
        "https://www.ncbi.nlm.nih.gov/geo/download/?type=other&acc=GSE164073&file=x.tsv.gz",
        "https://www.ncbi.nlm.nih.gov/geo/series/GSE164nnn/GSE164073/suppl/GSE164073_author_counts.txt.gz",
    ):
        with pytest.raises(InsecureSourceError):
            route_c.validate_route_c_url(bad_url, provider="geo_rnaseq_counts")


def test_geo_rnaseq_counts_end_to_end_and_never_imports_parse_py(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    finder = _install_no_parse_import_guards(monkeypatch)

    # Realistic human GEO bulk RNA-seq series using NCBI GEO raw counts (Entrez GeneIDs -> NCBIGene -> Ensembl)
    # Verified human Entrez GeneIDs from registry/registry_v1_terms.jsonl.gz:
    #   7157=TP53 (ENSG00000141510), 1649=DDIT3 (ENSG00000175197), 7248=TSC1 (ENSG00000165699),
    #   1485=CTAG1B (ENSG00000184033), 5453=POU3F1 (ENSG00000185668), 79711=IPO4 (ENSG00000196497),
    #   7503=XIST (ENSG00000229807), 8653=DDX3Y (ENSG00000067048)
    depths = [20_200_000, 21_800_000, 20_900_000, 22_700_000, 20_500_000, 22_100_000, 21_300_000, 22_400_000]
    samples = []
    for i in range(1, 9):
        is_case = i <= 4
        is_fem = i % 2 == 1
        samples.append(
            {
                "sample_id": f"GSM49963{89 + i}",
                "gsm": f"GSM49963{89 + i}",
                "replicate_unit_id": f"D{i:02d}",
                "treatment": "treated" if is_case else "control",
                "sex": "female" if is_fem else "male",
                "batch": "B1" if i in (1, 2, 5, 6) else "B2",
                "depth": str(depths[i - 1]),
            }
        )

    gene_ids = ["7157", "1649", "7248", "1485", "5453", "79711", "7503", "8653", "999999999"]
    # Use non-GeneID column header ("entrez_id") to verify geo_rnaseq_counts sets NCBI fallback independently.
    rows: dict[str, list[int]] = {"entrez_id": gene_ids}
    for idx, s in enumerate(samples):
        is_case = idx < 4
        is_fem = idx % 2 == 0
        rows[s["gsm"]] = [
            800 if is_case else 200,   # TP53 (up 4x)
            600 if is_case else 150,   # DDIT3 (up 4x)
            400 + idx * 10,            # TSC1
            120,                       # CTAG1B
            220 if not is_case else 20,  # POU3F1 (balances library size)
            310 if not is_case else 60,  # IPO4 (balances library size)
            900 if is_fem else 2,      # XIST
            2 if is_fem else 850,      # DDX3Y
            1000 if not is_case else 400,  # unmapped Entrez ID (balances library size)
        ]
    gz_bytes = gzip.compress(pd.DataFrame(rows).to_csv(sep="\t", index=False).encode("utf-8"))

    geo_url = (
        "https://www.ncbi.nlm.nih.gov/geo/download/"
        "?type=rnaseq_counts&acc=GSE164073&format=file&file=GSE164073_raw_counts_GRCh38.p13_NCBI.tsv.gz"
    )
    assert route_c.validate_route_c_url(geo_url, provider="geo_rnaseq_counts") == geo_url
    for bad_geo_url in (
        "https://evil.example/GSE164073.tsv.gz",
        "https://ftp.ncbi.nlm.nih.gov/geo/series/GSE164nnn/GSE164073/suppl/GSE164073_author_counts.txt.gz",
        "https://www.ncbi.nlm.nih.gov/geo/download/?type=other&acc=GSE164073&file=x.tsv.gz",
    ):
        with pytest.raises(InsecureSourceError):
            route_c.validate_route_c_url(bad_geo_url, provider="geo_rnaseq_counts")

    ds_dir = _write_geo_bulk_dataset(
        tmp_path,
        dataset_id="GSE164073",
        taxon=HUMAN_TAXON,
        route_c_cfg={
            "provider": "geo_rnaseq_counts",
            "study_accession": "GSE164073",
            "release": "geo_rnaseq_counts@2025-01-01",
            "species": "human",
            "licence": "NCBI-GEO",
            "local_cache_path": "GSE164073_raw_counts_GRCh38.p13_NCBI.tsv.gz",
            "source_url": geo_url,
            "sha256": _sha256_bytes(gz_bytes),
            "bytes": len(gz_bytes),
        },
        samples_rows=samples,
        comp_marker="ENSG00000165699",
    )
    assert not (ds_dir / "parse.py").exists()
    in_dir = tmp_path / "staged"
    in_dir.mkdir()
    (in_dir / "GSE164073_raw_counts_GRCh38.p13_NCBI.tsv.gz").write_bytes(gz_bytes)

    # N8: when local_cache_path is omitted on a GEO download URL, ?file=... determines staged filename
    spec_q = route_c.validate_route_c_spec(
        {
            "provider": "geo_rnaseq_counts",
            "study_accession": "GSE164073",
            "release": "geo_rnaseq_counts@2025-01-01",
            "species": "human",
            "licence": "NCBI-GEO",
            "source_url": geo_url,
            "sha256": _sha256_bytes(gz_bytes),
            "bytes": len(gz_bytes),
        },
        taxon=HUMAN_TAXON,
    )
    resolved_q, _ = route_c._resolve_resource_path(
        ds_dir,
        in_dir,
        spec_q,
        None,
        max_bytes=10_000_000,
        timeout=5.0,
        allow_loopback_http=False,
        input_dir_explicit=True,
    )
    assert resolved_q is not None and resolved_q.name == "GSE164073_raw_counts_GRCh38.p13_NCBI.tsv.gz"

    # N7: empty geo_rnaseq_counts matrix reports geo_rnaseq_counts (not recount3)
    empty_gz = tmp_path / "empty_geo.tsv.gz"
    empty_gz.write_bytes(gzip.compress(b"# empty\n"))
    with pytest.raises(route_c.RouteCError, match="geo_rnaseq_counts"):
        route_c._extract_geo_rnaseq_counts(empty_gz, spec_q, ["GSM4996390"], max_bytes=1024 * 1024)

    man_doc = yaml.safe_load((ds_dir / "manifest.yaml").read_text(encoding="utf-8"))
    assert load_and_validate(man_doc, "dataset_manifest.schema.json", REPO_ROOT) == []

    res_static, _ = checker.check_dataset_dir(ds_dir, input_dir=in_dir, repo_root=REPO_ROOT, static_only=True)
    assert res_static.passed, res_static.hard_errors

    res_full, _ = checker.check_dataset_dir(ds_dir, input_dir=in_dir, repo_root=REPO_ROOT, static_only=False)
    assert res_full.passed, res_full.hard_errors
    assert res_full.info["route"] == "route_c"
    assert res_full.info["prequantified_source"]["provider"] == "geo_rnaseq_counts"
    assert res_full.info["prequantified_source"]["feature_mapping_rate"] == round(8 / 9, 4)

    tables_dir = tmp_path / "tables"
    out_dir = tmp_path / "out"
    rec_step1 = checker.parse_dataset_to_tables(ds_dir, tables_dir, input_dir=in_dir, repo_root=REPO_ROOT)
    assert rec_step1["route"] == "route_c"
    assert rec_step1["prequantified_source"]["feature_mapping_rate"] == round(8 / 9, 4)
    receipt = run_models_from_tables(
        ds_dir, tables_dir, out_dir, checker.hash_tables(tables_dir), repo_root=REPO_ROOT
    )
    assert load_and_validate(receipt, "receipt.schema.json", REPO_ROOT) == []
    assert receipt["info"]["source_provenance"] == "contributor-supplied, derived from geo_rnaseq_counts@2025-01-01"

    obs = pq.read_table(out_dir / "GSE164073.treat_vs_ctrl.parquet").to_pandas()
    m1 = obs[(obs["model_id"] == "m1_replicate_adjusted") & (obs["feature_type"] == "molecular_or_trait")].set_index("feature_id")
    assert "ENSG00000141510" in m1.index  # TP53 resolved via NCBIGene:7157
    assert "ENSG00000175197" in m1.index  # DDIT3 resolved via NCBIGene:1649
    assert float(m1.loc["ENSG00000141510", "effect"]) > 1.0
    assert bool(m1.loc["UNRESOLVED:999999999", "mapped"]) is False
    assert finder.attempted == []


def test_declarative_dataset_spec_also_never_imports_parse_py(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    finder = _install_no_parse_import_guards(monkeypatch)
    demo_ds = DEMO_ROOT / "datasets" / "GSE_DEMO_01"
    ds_dir = tmp_path / "GSE_DECL_NO_PARSE"
    (ds_dir / "contrasts").mkdir(parents=True)
    (ds_dir / "fixtures").mkdir(parents=True)

    sample_bytes = (demo_ds / "fixtures" / "sample_sheet.tsv").read_bytes()
    counts_bytes = (demo_ds / "fixtures" / "raw_counts.tsv").read_bytes()
    (ds_dir / "samples.tsv").write_bytes(sample_bytes)
    (ds_dir / "fixtures" / "raw_counts.tsv").write_bytes(counts_bytes)

    manifest = {
        "schema_version": "0.1",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "dataset_id": "GSE_DECL_NO_PARSE",
        "taxon": MOUSE_TAXON,
        "modality": RNA_SEQ_MODALITY,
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
                "url": "https://example.org/raw_counts.tsv",
                "local_name": "raw_counts.tsv",
                "sha256": _sha256_bytes(counts_bytes),
                "bytes": len(counts_bytes),
            },
        ],
        "exclusions": [],
        "positive_controls": [],
        "dataset_spec": "dataset_spec.yaml",
    }
    (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    spec = {
        "schema_version": "0.1",
        "dataset_id": "GSE_DECL_NO_PARSE",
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
    (ds_dir / "dataset_spec.yaml").write_text(yaml.safe_dump(spec, sort_keys=False), encoding="utf-8")
    contrast = yaml.safe_load((demo_ds / "contrasts" / "rapa_vs_veh_liver.yaml").read_text(encoding="utf-8"))
    contrast["dataset_id"] = "GSE_DECL_NO_PARSE"
    contrast["contrast_id"] = "GSE_DECL_NO_PARSE.rapa_vs_veh_liver"
    contrast["donor_pool_id"] = "GSE_DECL_NO_PARSE_mouse_cohort_1"
    contrast["shared_control_group_id"] = "GSE_DECL_NO_PARSE_vehicle_liver"
    (ds_dir / "contrasts" / "rapa_vs_veh_liver.yaml").write_text(
        yaml.safe_dump(contrast, sort_keys=False), encoding="utf-8"
    )

    out_dir = tmp_path / "decl_out"
    receipt = run_dataset_models(ds_dir, out_dir=out_dir, repo_root=DEMO_ROOT)
    assert receipt["dataset_id"] == "GSE_DECL_NO_PARSE"
    assert (out_dir / "GSE_DECL_NO_PARSE.rapa_vs_veh_liver.parquet").is_file()
    assert finder.attempted == []


# --- 3. m0 approximate_reconstruction enforcement on shared counts ---


def test_classify_claim_reproduction_caps_shared_counts_at_approximate_reconstruction() -> None:
    link_kw = dict(
        effect_metric="log2FC",
        model_status="estimable",
        measured=True,
        link_status="rubric_confirmed",
        link_type="same_experiment",
        modality_match="same",
        context_match="exact",
    )
    # Exact numerical match on author-supplied matrix -> reproduced_exact
    exact_author = classify_claim_reproduction(
        "increase", None, {"log2_fold_change": 2.0}, 2.0, 0.1, **link_kw, is_shared_reconstruction=False
    )
    assert exact_author["reproduction_status"] == "reproduced_exact"

    # Identical numerical match on shared reconstructed counts -> MUST be approximate_reconstruction
    exact_shared = classify_claim_reproduction(
        "increase", None, {"log2_fold_change": 2.0}, 2.0, 0.1, **link_kw, is_shared_reconstruction=True
    )
    assert exact_shared["direction_agreement"] == "agrees"
    assert exact_shared["reproduction_status"] == "approximate_reconstruction"
    assert "shared reconstructed counts" in exact_shared["detail"]

    # Direction disagreement or > 50% difference on shared counts must still fail as not_reproduced
    wrong_dir = classify_claim_reproduction(
        "increase", None, {"log2_fold_change": 2.0}, -2.0, 0.1, **link_kw, is_shared_reconstruction=True
    )
    assert wrong_dir["reproduction_status"] == "not_reproduced"
    far_off = classify_claim_reproduction(
        "increase", None, {"log2_fold_change": 2.0}, 3.5, 0.1, **link_kw, is_shared_reconstruction=True
    )
    assert far_off["reproduction_status"] == "not_reproduced"

    # Proxy and non-estimable links stay not_applicable / not_computable even on route_c
    proxy = classify_claim_reproduction(
        "increase",
        None,
        {"log2_fold_change": 2.0},
        2.0,
        0.1,
        **{**link_kw, "link_type": "independent_dataset"},
        is_shared_reconstruction=True,
    )
    assert proxy["reproduction_status"] == "not_applicable"
    low_n = classify_claim_reproduction(
        "increase",
        None,
        {"log2_fold_change": 2.0},
        2.0,
        float("nan"),
        **{**link_kw, "model_status": "low_n_descriptive"},
        is_shared_reconstruction=True,
    )
    assert low_n["reproduction_status"] == "not_computable"

    # _link_reproduction auto-detects route="route_c", prequantified_source, or source_provenance individually
    for m0_tag in (
        {"route": "route_c"},
        {"prequantified_source": json.dumps({"provider": "recount3", "release": "2023-05-15"})},
        {"source_provenance": "contributor-supplied, derived from recount3@2023-05-15"},
    ):
        auto_res = _link_reproduction(
            {"direction": "increase", "magnitude": None, "reported_stats_json": json.dumps({"log2_fold_change": 2.0})},
            {"effect": 2.0, "std_error": 0.1, "effect_metric": "log2FC", "model_status": "estimable", "measured": True, **m0_tag},
            {"link_status": "rubric_confirmed", "link_type": "same_experiment", "modality_match": "same", "context_match": "exact"},
        )
        assert auto_res["reproduction_status"] == "approximate_reconstruction", m0_tag


@pytest.mark.slow
def test_compile_map_and_question_view_mark_route_c_m0_as_approximate_reconstruction(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("registry", "schema"):
        (repo / name).symlink_to(REPO_ROOT / name, target_is_directory=True)

    # Copy demo paper and point it at a Route C recount3 mouse dataset
    p_dst = repo / "papers" / "PMC_SYN" / "PMC0000001"
    shutil.copytree(DEMO_ROOT / "papers" / "PMC_DEMO" / "PMC0000001", p_dst)

    samples = []
    for i in range(1, 9):
        is_case = i <= 4
        samples.append(
            {
                "sample_id": f"M{i:02d}",
                "replicate_unit_id": f"M{i:02d}",
                "srs": f"SRS{200 + i}",
                "treatment": "treated" if is_case else "control",
                "sex": "female" if i % 2 == 1 else "male",
                "batch": "B1" if i in (1, 2, 5, 6) else "B2",
                "depth": str(10_000 + i * 300),
            }
        )
    # Use verified mouse Ensembl IDs from DEMO_ROOT/datasets/GSE_DEMO_01 + Asns/Gdf15 matching PMC0000001 links
    counts_rows = {
        "gene_id": [
            "ENSMUSG00000029752",  # Asns (c01)
            "ENSMUSG00000038508",  # Gdf15 (c02)
            "ENSMUSG00000029368",  # Alb
            "ENSMUSG00000024621",  # Csf1r
            "ENSMUSG00000086503",  # Xist
            "ENSMUSG00000069045",  # Ddx3y
            "ENSMUSG00000042406",  # Atf4
            "ENSMUSG00000029580",  # Actb
            "ENSMUSG00000057666",  # Gapdh
        ]
    }
    for idx, s in enumerate(samples):
        is_case = idx < 4
        is_fem = idx % 2 == 0
        counts_rows[s["srs"]] = [
            100 if is_case else 400,  # Asns decreased
            150 if is_case else 450,  # Gdf15 decreased
            1000 + idx * 10,
            300 + idx * 5,
            500 if is_fem else 2,
            2 if is_fem else 480,
            350,
            600,
            550,
        ]
    gz_bytes = gzip.compress(pd.DataFrame(counts_rows).to_csv(sep="\t", index=False).encode("utf-8"))
    ds_dir = _write_geo_bulk_dataset(
        repo / "datasets",
        dataset_id="SRP_COMP_RC",
        taxon=MOUSE_TAXON,
        route_c_cfg={
            "provider": "recount3",
            "study_accession": "SRP_COMP_RC",
            "release": "recount3@2023-05-15",
            "species": "mouse",
            "licence": "CC BY 4.0",
            "local_cache_path": "recount3_SRP_COMP_RC.tsv.gz",
            "sha256": _sha256_bytes(gz_bytes),
            "bytes": len(gz_bytes),
        },
        samples_rows=samples,
        comp_marker="ENSMUSG00000024621",
    )
    (ds_dir / "fixtures" / "recount3_SRP_COMP_RC.tsv.gz").write_bytes(gz_bytes)

    vdir = tmp_path / "vectors"
    run_dataset_models(ds_dir, out_dir=vdir, repo_root=repo)
    obs = pq.read_table(vdir / "SRP_COMP_RC.treat_vs_ctrl.parquet").to_pandas()
    m0 = obs[obs["model_id"] == "m0_author"].set_index("feature_id")
    asns_lfc = float(m0.loc["ENSMUSG00000029752", "effect"])
    gdf15_lfc = float(m0.loc["ENSMUSG00000038508", "effect"])

    # Set claims.yaml reported log2_fold_change to the EXACT m0 value (rel_diff == 0.0)
    cdoc = yaml.safe_load((p_dst / "claims.yaml").read_text(encoding="utf-8"))
    cdoc["claims"][0]["magnitude"] = None
    cdoc["claims"][0]["reported_stats"] = {"log2_fold_change": round(asns_lfc, 6)}
    cdoc["claims"][1]["magnitude"] = None
    cdoc["claims"][1]["reported_stats"] = {"log2_fold_change": round(gdf15_lfc, 6)}
    (p_dst / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")

    ldoc = yaml.safe_load((p_dst / "links.yaml").read_text(encoding="utf-8"))
    for lk in ldoc["links"]:
        lk["contrast_id"] = "SRP_COMP_RC.treat_vs_ctrl"
    (p_dst / "links.yaml").write_text(yaml.safe_dump(ldoc, sort_keys=False), encoding="utf-8")

    db = tmp_path / "a4b_rc.sqlite"
    summary = compile_map(vdir, db, repo_root=repo)
    assert summary["link_reproduction_counts"].get("reproduced_exact", 0) == 0
    assert summary["link_reproduction_counts"]["approximate_reconstruction"] == 2

    conn = sqlite3.connect(db)
    try:
        rows = dict(
            conn.execute(
                "SELECT claim_id, reproduction_status FROM links WHERE paper_id = 'PMC0000001'"
            ).fetchall()
        )
    finally:
        conn.close()
    assert rows["PMC0000001.c01"] == "approximate_reconstruction"
    assert rows["PMC0000001.c02"] == "approximate_reconstruction"
    assert rows["PMC0000001.c03"] == "not_applicable"

    view = render_question_view(db)
    assert "Reproduction: [approximate_reconstruction]" in view
    assert "Reproduction: [reproduced_exact]" not in view

    # N8 (compile_map_manifest_flag_off): manifest route_c still caps even if parquet lacks route_c tag columns
    vec_path = vdir / "SRP_COMP_RC.treat_vs_ctrl.parquet"
    untagged = obs.drop(columns=[c for c in ("route", "source_provenance", "prequantified_source") if c in obs.columns])
    untagged.to_parquet(vec_path, index=False)
    db_untagged = tmp_path / "a4b_rc_untagged.sqlite"
    sum_untagged = compile_map(vdir, db_untagged, repo_root=repo)
    assert sum_untagged["link_reproduction_counts"].get("reproduced_exact", 0) == 0
    assert sum_untagged["link_reproduction_counts"]["approximate_reconstruction"] == 2

    # N2: Route B manifest pointing at a shared-counts URL (recount3 / ARCHS4 / GEO rnaseq_counts) is also capped
    b_man = yaml.safe_load((ds_dir / "manifest.yaml").read_text(encoding="utf-8"))
    b_man.pop("route_c")
    b_man["parser"] = {"entrypoint": "parse.py:load_dataset"}
    b_man["sources"] = [
        {
            "kind": "remote_file",
            "url": "https://recount-opendata.s3.amazonaws.com/data/mouse/SRP_COMP_RC.tsv.gz",
            "local_name": "recount3_SRP_COMP_RC.tsv.gz",
            "sha256": _sha256_bytes(gz_bytes),
            "bytes": len(gz_bytes),
        }
    ]
    (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(b_man, sort_keys=False), encoding="utf-8")
    db_route_b_shared = tmp_path / "a4b_rb_shared.sqlite"
    sum_rb_shared = compile_map(vdir, db_route_b_shared, repo_root=repo)
    assert sum_rb_shared["link_reproduction_counts"].get("reproduced_exact", 0) == 0
    assert sum_rb_shared["link_reproduction_counts"]["approximate_reconstruction"] == 2

    # Negative control: Route B manifest with author supplementary matrix URL keeps reproduced_exact
    b_man["sources"][0]["url"] = "https://ftp.ncbi.nlm.nih.gov/geo/series/GSE164nnn/GSE164073/suppl/author_counts.tsv.gz"
    (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(b_man, sort_keys=False), encoding="utf-8")
    db_route_b_author = tmp_path / "a4b_rb_author.sqlite"
    sum_rb_author = compile_map(vdir, db_route_b_author, repo_root=repo)
    assert sum_rb_author["link_reproduction_counts"]["reproduced_exact"] == 2


# --- 4. Technical-replicate exclusions.csv, low-replicate failure, CLI & missing group_column ---


def test_technical_replicate_exclusions_low_n_cli_and_missing_group_col(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 3 biological replicate units per arm, 2 technical lanes for unit M01 (7 rows total)
    samples = [
        {"sample_id": "M01_L1", "replicate_unit_id": "M01", "srs": "SRS301a", "treatment": "treated", "sex": "female", "batch": "B1", "depth": "10000"},
        {"sample_id": "M01_L2", "replicate_unit_id": "M01", "srs": "SRS301b", "treatment": "treated", "sex": "female", "batch": "B1", "depth": "10000"},
        {"sample_id": "M02", "replicate_unit_id": "M02", "srs": "SRS302", "treatment": "treated", "sex": "male", "batch": "B2", "depth": "11000"},
        {"sample_id": "M03", "replicate_unit_id": "M03", "srs": "SRS303", "treatment": "treated", "sex": "female", "batch": "B1", "depth": "12000"},
        {"sample_id": "M04", "replicate_unit_id": "M04", "srs": "SRS304", "treatment": "control", "sex": "male", "batch": "B2", "depth": "10500"},
        {"sample_id": "M05", "replicate_unit_id": "M05", "srs": "SRS305", "treatment": "control", "sex": "female", "batch": "B1", "depth": "11500"},
        {"sample_id": "M06", "replicate_unit_id": "M06", "srs": "SRS306", "treatment": "control", "sex": "male", "batch": "B2", "depth": "12500"},
    ]
    # Drop only lane SRS301b -> M01 still has lane SRS301a -> 3 vs 3 replicate units passes and writes exclusions.csv
    present_keys = ["SRS301a", "SRS302", "SRS303", "SRS304", "SRS305", "SRS306"]
    mat = pd.DataFrame(
        {
            "gene_id": [
                "ENSMUSG00000029752",
                "ENSMUSG00000038508",
                "ENSMUSG00000029368",
                "ENSMUSG00000024621",
                "ENSMUSG00000086503",
                "ENSMUSG00000069045",
            ],
            **{
                k: [
                    400 if i < 3 else 100,
                    200,
                    1000 + i * 20,
                    300 + i * 10,
                    500 if (samples[0 if i == 0 else i + 1]["sex"] == "female") else 2,
                    2 if (samples[0 if i == 0 else i + 1]["sex"] == "female") else 480,
                ]
                for i, k in enumerate(present_keys)
            },
        }
    )
    tsv_bytes = mat.to_csv(sep="\t", index=False).encode("utf-8")
    ds_dir = _write_geo_bulk_dataset(
        tmp_path,
        dataset_id="SRP_TECH_LANE",
        taxon=MOUSE_TAXON,
        route_c_cfg={
            "provider": "recount3",
            "study_accession": "SRP_TECH_LANE",
            "release": "2023-05-15",
            "species": "mouse",
            "licence": "CC BY 4.0",
            "local_cache_path": "counts.tsv",
            "sha256": _sha256_bytes(tsv_bytes),
            "bytes": len(tsv_bytes),
        },
        samples_rows=samples,
        comp_marker="ENSMUSG00000024621",
    )
    (ds_dir / "fixtures" / "counts.tsv").write_bytes(tsv_bytes)

    out_ok = tmp_path / "out_ok"
    receipt = run_dataset_models(ds_dir, out_dir=out_ok, repo_root=DEMO_ROOT)
    assert receipt["exclusions_file"] == "exclusions.csv"
    assert receipt["info"]["exclusions_file"] == "exclusions.csv"
    assert receipt["info"]["n_excluded_samples"] == 1
    with (out_ok / "exclusions.csv").open("r", encoding="utf-8") as fh:
        rows_ok = list(csv.DictReader(fh))
    assert len(rows_ok) == 1
    assert rows_ok[0]["sample_id"] == "M01_L2"
    assert rows_ok[0]["replicate_unit_id"] == "M01"
    assert rows_ok[0]["reason"] == "missing_from_shared_resource"

    # Drop SRS301a as well -> M01 loses both lanes -> treated drops to 2 < MIN_REPLICATES_PER_LEVEL=3
    mat_low = mat.drop(columns=["SRS301a"])
    low_bytes = mat_low.to_csv(sep="\t", index=False).encode("utf-8")
    (ds_dir / "fixtures" / "counts.tsv").write_bytes(low_bytes)
    man = yaml.safe_load((ds_dir / "manifest.yaml").read_text(encoding="utf-8"))
    man["route_c"]["sha256"] = _sha256_bytes(low_bytes)
    man["route_c"]["bytes"] = len(low_bytes)
    (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")

    out_cli = tmp_path / "out_cli_low"
    rc_exit = cli_main(
        [
            "route-c-fetch",
            str(ds_dir),
            "--tables-dir",
            str(tmp_path / "t_cli_low"),
            "--out-dir",
            str(out_cli),
        ]
    )
    capsys.readouterr()
    assert rc_exit == 1
    assert (out_cli / "exclusions.csv").is_file()
    with (out_cli / "exclusions.csv").open("r", encoding="utf-8") as fh:
        low_rows = list(csv.DictReader(fh))
    assert [r["sample_id"] for r in low_rows] == ["M01_L1", "M01_L2"]

    # N4: clean run 2 with all samples present removes stale exclusions.csv from --out-dir
    out_stale = tmp_path / "out_stale"
    full_tsv_bytes = pd.DataFrame(
        {
            "gene_id": list(mat["gene_id"]),
            **{
                k: [
                    400 if i < 4 else 100,
                    200,
                    1000 + i * 20,
                    300 + i * 10,
                    500 if (samples[i]["sex"] == "female") else 2,
                    2 if (samples[i]["sex"] == "female") else 480,
                ]
                for i, k in enumerate(["SRS301a", "SRS301b", *present_keys[1:]])
            },
        }
    ).to_csv(sep="\t", index=False).encode("utf-8")
    (ds_dir / "fixtures" / "counts.tsv").write_bytes(tsv_bytes)
    man["route_c"]["sha256"] = _sha256_bytes(tsv_bytes)
    man["route_c"]["bytes"] = len(tsv_bytes)
    (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")
    assert cli_main(["route-c-fetch", str(ds_dir), "--tables-dir", str(tmp_path / "t_s1"), "--out-dir", str(out_stale)]) == 0
    capsys.readouterr()
    assert (out_stale / "exclusions.csv").is_file()

    (ds_dir / "fixtures" / "counts.tsv").write_bytes(full_tsv_bytes)
    man["route_c"]["sha256"] = _sha256_bytes(full_tsv_bytes)
    man["route_c"]["bytes"] = len(full_tsv_bytes)
    (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")
    assert cli_main(["route-c-fetch", str(ds_dir), "--tables-dir", str(tmp_path / "t_s2"), "--out-dir", str(out_stale)]) == 0
    capsys.readouterr()
    assert not (out_stale / "exclusions.csv").exists()

    # Restore low-replicate matrix for N3 symlink check + missing group_column / malformed contrast tests
    (ds_dir / "fixtures" / "counts.tsv").write_bytes(low_bytes)
    man["route_c"]["sha256"] = _sha256_bytes(low_bytes)
    man["route_c"]["bytes"] = len(low_bytes)
    (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")

    # N3: symlinked --out-dir must NOT hide RouteCLowReplicatesError (MIN_REPLICATES)
    real_out = tmp_path / "real_out_for_sym"
    real_out.mkdir()
    sym_out = tmp_path / "sym_out"
    sym_out.symlink_to(real_out, target_is_directory=True)
    rc_sym = cli_main(
        ["route-c-fetch", str(ds_dir), "--tables-dir", str(tmp_path / "t_sym_low"), "--out-dir", str(sym_out)]
    )
    err_sym = capsys.readouterr().err
    assert rc_sym == 1
    assert "MIN_REPLICATES" in err_sym

    # Missing group_column in two_group and multi_level contrasts fails loudly instead of silently skipping
    bad_c_path = ds_dir / "contrasts" / "treat_vs_ctrl.yaml"
    bad_c = yaml.safe_load(bad_c_path.read_text(encoding="utf-8"))
    bad_c["group_column"] = "nonexistent_arm_col"
    bad_c_path.write_text(yaml.safe_dump(bad_c, sort_keys=False), encoding="utf-8")
    with pytest.raises(route_c.RouteCError, match="nonexistent_arm_col"):
        route_c.extract_route_c_dataset(ds_dir, repo_root=DEMO_ROOT)

    bad_c["variable_type"] = "multi_level"
    bad_c["levels"] = ["treated", "control"]
    bad_c_path.write_text(yaml.safe_dump(bad_c, sort_keys=False), encoding="utf-8")
    with pytest.raises(route_c.RouteCError, match="nonexistent_arm_col"):
        route_c.extract_route_c_dataset(ds_dir, repo_root=DEMO_ROOT)

    # Non-mapping contrast YAML raises RouteCError loudly
    bad_c_path.write_text("- not_a_mapping\n", encoding="utf-8")
    with pytest.raises(route_c.RouteCError, match="must be a YAML mapping"):
        route_c.extract_route_c_dataset(ds_dir, repo_root=DEMO_ROOT)


# --- 5. docs/PROJECT_PLAN.md reflects implemented Route C + Route B defaults ---


def test_project_plan_documents_kan94_default_paths() -> None:
    plan = (REPO_ROOT / "docs" / "PROJECT_PLAN.md").read_text(encoding="utf-8")
    for required in (
        "Route C",
        "recount3",
        "archs4",
        "geo_rnaseq_counts",
        "cellxgene_census",
        "dataset_spec.yaml",
        "CC BY-SA 4.0",
        "approximate_reconstruction",
        "exclusions.csv",
        "MIN_REPLICATES_PER_LEVEL",
    ):
        assert required in plan
