"""KAN-90: Deterministic corrupted-variant harness covering all data-bearing adapters, declarative specs, and Route C."""

from __future__ import annotations

import copy
import datetime
import gzip
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import shutil
import sys
from typing import Any
import zipfile

import h5py
import numpy as np
import openpyxl
import pandas as pd
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_ROOT = REPO_ROOT / "examples"
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from a4b import checker, models  # noqa: E402
from a4b.dataset_spec import DatasetSpecError, _execute_dataset_spec_in_process  # noqa: E402
from a4b.registry import Registry  # noqa: E402

pytestmark = pytest.mark.usefixtures("no_network")

DEMO_DS = DEMO_ROOT / "datasets" / "GSE_DEMO_01"
GSE229549_DIR = REPO_ROOT / "datasets" / "GSE229549"
GSE229552_DIR = REPO_ROOT / "datasets" / "GSE229552"
GSE261899_DIR = REPO_ROOT / "datasets" / "GSE261899"

GSE229549_LIBRARIES: tuple[tuple[str, str, str], ...] = (
    ("GSM7165379", "2488", "WTWT"),
    ("GSM7165380", "2491", "WTWT"),
    ("GSM7165381", "2492", "WTWT"),
    ("GSM7165382", "2493", "WTWT"),
    ("GSM7165383", "2476", "FLFL"),
    ("GSM7165384", "2478", "FLFL"),
    ("GSM7165385", "2484", "FLFL"),
    ("GSM7165386", "2486", "FLFL"),
)

GSE229552_HEADERS = (
    "12580WTWTNSCtrimmed",
    "22582WTWTNSCtrimmed",
    "42585WTWTNSCtrimmed",
    "2TSC2FLFLNSCtrimmed",
    "1TSC2FLFLNSCtrimmed",
    "3TSC2FLFLNSCtrimmed",
)
GSE229552_Y_MARKERS = (
    "ENSMUSG00000069045",
    "ENSMUSG00000069049",
    "ENSMUSG00000056673",
    "ENSMUSG00000068457",
)

GSE261899_HEADER = [
    "Gene",
    "sgRNA",
    "EtOH|beta",
    "EtOH|z",
    "EtOH|p-value",
    "EtOH|fdr",
    "EtOH|wald-p-value",
    "EtOH|wald-fdr",
    "treatmentAct|beta",
    "treatmentAct|z",
    "treatmentAct|p-value",
    "treatmentAct|fdr",
    "treatmentAct|wald-p-value",
    "treatmentAct|wald-fdr",
    "treatmentCAP|beta",
    "treatmentCAP|z",
    "treatmentCAP|p-value",
    "treatmentCAP|fdr",
    "treatmentCAP|wald-p-value",
    "treatmentCAP|wald-fdr",
    "treatmentACTCa|beta",
    "treatmentACTCa|z",
    "treatmentACTCa|p-value",
    "treatmentACTCa|fdr",
    "treatmentACTCa|wald-p-value",
    "treatmentACTCa|wald-fdr",
]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _gz_bytes(data: bytes) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz:
        gz.write(data)
    return buf.getvalue()


def _write_yaml(path: Path, doc: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def _load_parse_module(parse_py: Path, mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, parse_py)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _repin_sources(ds_dir: Path, *, search_dirs: tuple[Path, ...] = ()) -> None:
    man_path = ds_dir / "manifest.yaml"
    man = yaml.safe_load(man_path.read_text(encoding="utf-8"))
    dirs = search_dirs or (ds_dir / "fixtures", ds_dir)
    for src in man.get("sources", []):
        lname = src["local_name"]
        for base in dirs:
            cand = base / lname
            if cand.is_file():
                raw = cand.read_bytes()
                src["sha256"] = _sha256_bytes(raw)
                src["bytes"] = len(raw)
                break
    _write_yaml(man_path, man)


def _assert_check_fails(
    ds_dir: Path,
    *,
    expected_substrings: tuple[str, ...],
    input_dir: Path | None = None,
    repo_root: Path = REPO_ROOT,
    execute_untrusted: bool = True,
) -> checker.CheckResult:
    res, _ = checker.check_dataset_dir(
        ds_dir,
        input_dir=input_dir,
        repo_root=repo_root,
        execute_untrusted=execute_untrusted,
    )
    assert not res.passed, f"Expected failure for {ds_dir}, got passed=True (flags={res.soft_flags})"
    joined = " | ".join(res.hard_errors)
    assert any(sub.lower() in joined.lower() for sub in expected_substrings), (
        f"Expected one of {expected_substrings!r} in hard_errors: {res.hard_errors!r}"
    )
    return res


def _assert_tables_fail(
    manifest: dict[str, Any],
    contrast_docs: list[dict[str, Any]],
    samples_df: pd.DataFrame,
    matrix_df: pd.DataFrame,
    reg: Registry,
    expected_substrings: tuple[str, ...],
) -> checker.CheckResult:
    res, _ = checker.check_dataset_tables(manifest, contrast_docs, samples_df, matrix_df, reg)
    assert not res.passed, f"Expected check_dataset_tables failure, got passed=True (flags={res.soft_flags})"
    joined = " | ".join(res.hard_errors)
    assert any(sub.lower() in joined.lower() for sub in expected_substrings), (
        f"Expected one of {expected_substrings!r} in hard_errors: {res.hard_errors!r}"
    )
    return res


def _copy_demo_dataset(tmp_path: Path, name: str = "GSE_DEMO_01") -> Path:
    ds = tmp_path / "datasets" / name
    shutil.copytree(DEMO_DS, ds)
    if name != "GSE_DEMO_01":
        man = yaml.safe_load((ds / "manifest.yaml").read_text(encoding="utf-8"))
        man["dataset_id"] = name
        _write_yaml(ds / "manifest.yaml", man)
        cfile = ds / "contrasts" / "rapa_vs_veh_liver.yaml"
        cdoc = yaml.safe_load(cfile.read_text(encoding="utf-8"))
        cdoc["dataset_id"] = name
        cdoc["contrast_id"] = f"{name}.rapa_vs_veh_liver"
        cdoc["donor_pool_id"] = f"{name}_mouse_cohort_1"
        cdoc["shared_control_group_id"] = f"{name}_vehicle_liver"
        _write_yaml(cfile, cdoc)
    return ds


def _build_declarative_demo(
    tmp_path: Path,
    *,
    dataset_id: str = "GSE_DECL_K90",
    declared_scale: str = "raw_counts",
    with_positive_control: bool = True,
    map_to_registry: bool = True,
) -> Path:
    ds = tmp_path / "datasets" / dataset_id
    (ds / "contrasts").mkdir(parents=True, exist_ok=True)
    (ds / "fixtures").mkdir(parents=True, exist_ok=True)

    sample_bytes = (DEMO_DS / "fixtures" / "sample_sheet.tsv").read_bytes()
    counts_bytes = (DEMO_DS / "fixtures" / "raw_counts.tsv").read_bytes()
    (ds / "samples.tsv").write_bytes(sample_bytes)
    (ds / "fixtures" / "raw_counts.tsv").write_bytes(counts_bytes)

    manifest: dict[str, Any] = {
        "schema_version": "0.1",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "dataset_id": dataset_id,
        "taxon": "NCBITaxon:10090",
        "modality": "OBI:0001271",
        "declared_scale": declared_scale,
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
                "url": f"https://example.org/{dataset_id}/raw_counts.tsv",
                "local_name": "raw_counts.tsv",
                "sha256": _sha256_bytes(counts_bytes),
                "bytes": len(counts_bytes),
            },
        ],
        "exclusions": [],
        "positive_controls": (
            [
                {
                    "kind": "perturbation_target",
                    "target_feature": "ENSMUSG00000042406",
                    "group_column": "treatment",
                    "case_value": "rapamycin",
                    "reference_value": "vehicle",
                    "expected_direction": "decrease",
                }
            ]
            if with_positive_control
            else []
        ),
        "dataset_spec": "dataset_spec.yaml",
    }
    _write_yaml(ds / "manifest.yaml", manifest)
    _write_yaml(
        ds / "dataset_spec.yaml",
        {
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
                "feature_id": {"map_to_registry": map_to_registry},
            },
        },
    )
    cdoc = yaml.safe_load((DEMO_DS / "contrasts" / "rapa_vs_veh_liver.yaml").read_text(encoding="utf-8"))
    cdoc["dataset_id"] = dataset_id
    cdoc["contrast_id"] = f"{dataset_id}.rapa_vs_veh_liver"
    cdoc["donor_pool_id"] = f"{dataset_id}_mouse_cohort_1"
    cdoc["shared_control_group_id"] = f"{dataset_id}_vehicle_liver"
    _write_yaml(ds / "contrasts" / "rapa_vs_veh_liver.yaml", cdoc)
    return ds


# ---------------------------------------------------------------------------
# 1. GSE_DEMO_01 (parse.py TSV raw_counts adapter) corrupted variants
# ---------------------------------------------------------------------------


def test_gse_demo_01_baseline_and_label_or_design_corruptions(
    tmp_path: Path, session_reg: Registry
) -> None:
    base = _copy_demo_dataset(tmp_path / "base")
    res_ok, tables_ok = checker.check_dataset_dir(base, repo_root=REPO_ROOT, execute_untrusted=True)
    assert res_ok.passed, res_ok.hard_errors
    assert tables_ok is not None
    samples_ok, matrix_ok = tables_ok
    man_ok, cdocs_ok, errs_ok = checker.load_dataset_docs(base, REPO_ROOT)
    assert errs_ok == []

    # 1. Swapped sex labels -> Layer 5 mandatory sex-label check fails loudly
    s_sex = samples_ok.copy()
    s_sex["sex"] = s_sex["sex"].map({"female": "male", "male": "female"})
    _assert_tables_fail(man_ok, cdocs_ok, s_sex, matrix_ok, session_reg, ("Mandatory sex-label check failed (swapped labels)",))

    # 2. Swapped case/control labels -> positive_controls anomaly + sign-flipped Stage-2 model effect
    ds_arm = _copy_demo_dataset(tmp_path / "arm_swap")
    s_arm_file = pd.read_csv(ds_arm / "fixtures" / "sample_sheet.tsv", sep="\t")
    s_arm_file["treatment"] = s_arm_file["treatment"].map({"vehicle": "rapamycin", "rapamycin": "vehicle"})
    s_arm_file.to_csv(ds_arm / "fixtures" / "sample_sheet.tsv", sep="\t", index=False)
    _repin_sources(ds_arm)
    res_arm, _ = checker.check_dataset_tables(man_ok, cdocs_ok, s_arm_file, matrix_ok, session_reg)
    assert any("target ENSMUSG00000042406 did not decrease" in f for f in res_arm.soft_flags), res_arm.soft_flags

    vec_base = tmp_path / "vec_base"
    vec_swap = tmp_path / "vec_swap"
    base_rec = models.run_dataset_models(base, vec_base, repo_root=REPO_ROOT, execute_untrusted=True)
    swap_rec = models.run_dataset_models(ds_arm, vec_swap, repo_root=REPO_ROOT, execute_untrusted=True)
    df_b = pd.read_parquet(vec_base / base_rec["vector_files"][0])
    df_s = pd.read_parquet(vec_swap / swap_rec["vector_files"][0])
    eff_b = float(df_b[(df_b["model_id"] == "m1_replicate_adjusted") & (df_b["feature_id"] == "ENSMUSG00000042406")]["effect"].iloc[0])
    eff_s = float(df_s[(df_s["model_id"] == "m1_replicate_adjusted") & (df_s["feature_id"] == "ENSMUSG00000042406")]["effect"].iloc[0])
    assert eff_b < 0.0 and eff_s > 0.0

    # 3. Corrupted group label value -> matches no sample
    s_grp = samples_ok.copy()
    s_grp["treatment"] = s_grp["treatment"].replace({"rapamycin": "rapa_corrupted"})
    _assert_tables_fail(man_ok, cdocs_ok, s_grp, matrix_ok, session_reg, ("matches no sample in column 'treatment'",))

    # 4. Technical replicates declared as separate animals (stem-based)
    s_stem = samples_ok.copy()
    s_stem.loc[s_stem["sample_id"] == "M01_L1", "replicate_unit_id"] = "M01_A"
    s_stem.loc[s_stem["sample_id"] == "M01_L2", "replicate_unit_id"] = "M01_B"
    _assert_tables_fail(man_ok, cdocs_ok, s_stem, matrix_ok, session_reg, ("Undeclared technical replicates",))

    # 5. Disguised/renamed technical replicates -> Poisson dispersion clone detector
    # Dispersion clone detector requires every sample to declare its own replicate_unit_id.
    s_clone = samples_ok.copy()
    rename_map = {sid: f"ANIMAL_{idx + 1:02d}" for idx, sid in enumerate(s_clone["sample_id"])}
    s_clone["sample_id"] = s_clone["sample_id"].replace(rename_map)
    s_clone["replicate_unit_id"] = s_clone["sample_id"]
    m_clone = matrix_ok.rename(columns=rename_map)
    _assert_tables_fail(man_ok, cdocs_ok, s_clone, m_clone, session_reg, ("Suspected undeclared technical replicates",))

    # 6. Sample-sheet batch conflicts: varying across lanes, partly missing, or misdeclared dropped_covariates
    s_blane = samples_ok.copy()
    s_blane.loc[s_blane["sample_id"] == "M01_L2", "batch"] = "B2"
    _assert_tables_fail(man_ok, cdocs_ok, s_blane, matrix_ok, session_reg, ("varies across lanes of replicate_unit_id",))

    s_bpart = samples_ok.copy()
    s_bpart.loc[s_bpart["sample_id"].isin(["M01_L1", "M01_L2"]), "batch"] = ""
    _assert_tables_fail(man_ok, cdocs_ok, s_bpart, matrix_ok, session_reg, ("house covariate 'batch' is partly missing",))

    s_bdrop = samples_ok.drop(columns=["batch"])
    c_bdrop = [copy.deepcopy(cdocs_ok[0])]
    c_bdrop[0]["dropped_covariates"] = {"batch": "collinear_with_group: claimed"}
    _assert_tables_fail(man_ok, c_bdrop, s_bdrop, matrix_ok, session_reg, ("column 'batch' is absent from samples_df (use 'not_measured')",))

    # 7. Undeclared excluded sample -> Sample count mismatch
    s_excl = samples_ok[~samples_ok["sample_id"].isin(["M10_L1", "M10_L2"])].copy()
    _assert_tables_fail(man_ok, cdocs_ok, s_excl, matrix_ok, session_reg, ("Sample count mismatch",))


def test_gse_demo_01_scale_feature_table_and_sha_corruptions(
    tmp_path: Path, session_reg: Registry
) -> None:
    base = _copy_demo_dataset(tmp_path / "base")
    parse_mod = _load_parse_module(base / "parse.py", "kan90_demo_parse")
    samples_ok, matrix_ok = parse_mod.load_dataset(str(base / "fixtures"))
    man_ok, cdocs_ok, errs_ok = checker.load_dataset_docs(base, REPO_ROOT)
    assert errs_ok == []

    # 1. Log-scale floats declared as raw_counts
    m_log = np.log2(matrix_ok.astype(float) + 1.0)
    _assert_tables_fail(man_ok, cdocs_ok, samples_ok, m_log, session_reg, ("non-integer floats",))

    # 2. NaN, Inf, negative, and text cells in raw_counts
    for bad_val, err_match in (
        (np.nan, "missing (NaN) values"),
        (np.inf, "infinite values"),
        (-5.0, "negative values"),
        ("not_a_num", "holds text, not numbers"),
    ):
        m_bad = matrix_ok.astype(object).copy()
        m_bad.iloc[0, 0] = bad_val
        _assert_tables_fail(man_ok, cdocs_ok, samples_ok, m_bad, session_reg, (err_match,))

    # 3. Wrong species gene IDs (human ENSG in mouse), wrong ID type (ENSMUST), duplicate gene, blank gene
    human_ids = [tid for tid, t in session_reg.terms.items() if t.get("taxon") == "NCBITaxon:9606" and tid.startswith("ENSG")][: len(matrix_ok)]
    m_sp = matrix_ok.copy()
    m_sp.index = pd.Index(human_ids, name="feature_id")
    _assert_tables_fail(man_ok, cdocs_ok, samples_ok, m_sp, session_reg, ("Species mismatch",))

    m_tid = matrix_ok.copy()
    m_tid.index = pd.Index([f"ENSMUST{100000 + i:06d}" for i in range(len(matrix_ok))], name="feature_id")
    _assert_tables_fail(man_ok, cdocs_ok, samples_ok, m_tid, session_reg, ("Wrong feature ID type",))

    m_dup = matrix_ok.copy()
    m_dup.index = pd.Index([m_dup.index[0], m_dup.index[0]] + list(m_dup.index[2:]), name="feature_id")
    _assert_tables_fail(man_ok, cdocs_ok, samples_ok, m_dup, session_reg, ("Duplicate feature_id",))

    m_blank = matrix_ok.copy()
    m_blank.index = pd.Index([""] + list(m_blank.index[1:]), name="feature_id")
    _assert_tables_fail(man_ok, cdocs_ok, samples_ok, m_blank, session_reg, ("Empty or non-string feature identifier",))

    # 4. Empty table, header-only table, missing sample column, and SHA-256 tamper
    _assert_tables_fail(man_ok, cdocs_ok, samples_ok, matrix_ok.iloc[0:0], session_reg, ("matrix_df has no features (0 rows)",))
    _assert_tables_fail(man_ok, cdocs_ok, samples_ok, matrix_ok.drop(columns=["M10_L2"]), session_reg, ("matrix_df missing sample columns",))

    ds_empty = _copy_demo_dataset(tmp_path / "empty_tbl")
    (ds_empty / "fixtures" / "raw_counts.tsv").write_text("", encoding="utf-8")
    _repin_sources(ds_empty)
    _assert_check_fails(ds_empty, expected_substrings=("Adapter execution failed", "EmptyDataError"))

    ds_sha = _copy_demo_dataset(tmp_path / "sha_tamper")
    (ds_sha / "fixtures" / "raw_counts.tsv").write_bytes(
        (ds_sha / "fixtures" / "raw_counts.tsv").read_bytes() + b"\n"
    )
    _assert_check_fails(ds_sha, expected_substrings=("SHA256 mismatch",))


# ---------------------------------------------------------------------------
# 2. GSE229549 (parse.py 10x MTX pseudobulk raw_counts adapter)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def gse229549_clean_bundle(tmp_path_factory: pytest.TempPathFactory, session_reg: Registry) -> tuple[Path, Path]:
    """Synthetic 8-library 10x MTX fixture matching GSE229549/parse.py documented counts."""
    base = tmp_path_factory.mktemp("gse229549_clean")
    ds_dir = base / "datasets" / "GSE229549"
    shutil.copytree(GSE229549_DIR, ds_dir)
    raw_dir = base / "raw"
    raw_dir.mkdir()

    mouse_ids = sorted(
        tid for tid, t in session_reg.terms.items() if t.get("taxon") == "NCBITaxon:10090" and tid.startswith("ENSMUSG")
    )
    tsc2_id = "ENSMUSG00000002496"
    other_mapped = [gid for gid in mouse_ids if gid != tsc2_id][:31721]
    mapped_31722 = [tsc2_id] + other_mapped
    unresolved_563 = [f"ENSMUSG99900{i:05d}" for i in range(563)]
    all_features = mapped_31722 + unresolved_563
    assert len(all_features) == 32285

    feat_bytes = _gz_bytes(
        ("".join(f"{gid}\tG_{i}\tGene Expression\n" for i, gid in enumerate(all_features))).encode("utf-8")
    )
    bc_bytes = _gz_bytes(("".join(f"AAACCCAAG{i:07d}-1\n" for i in range(60000))).encode("utf-8"))

    for idx, (gsm, mouse_id, arm_tag) in enumerate(GSE229549_LIBRARIES):
        prefix = f"{gsm}_{mouse_id}_{arm_tag}"
        (raw_dir / f"{prefix}_features.tsv.gz").write_bytes(feat_bytes)
        (raw_dir / f"{prefix}_barcodes.tsv.gz").write_bytes(bc_bytes)
        tsc2_cnt = 400 + idx * 10 if arm_tag == "WTWT" else 40 + idx * 5
        mtx_lines = [
            "%%MatrixMarket matrix coordinate integer general",
            "%",
            "32285 60000 4",
            f"1 1 {tsc2_cnt}",
            f"2 2 {250 + idx}",
            f"3 3 {500 + idx}",
            f"4 4 {750 + idx}",
        ]
        (raw_dir / f"{prefix}_matrix.mtx.gz").write_bytes(_gz_bytes(("\n".join(mtx_lines) + "\n").encode("utf-8")))

    _repin_sources(ds_dir, search_dirs=(raw_dir,))
    return ds_dir, raw_dir


def _clone_gse229549(tmp_path: Path, tag: str, clean_bundle: tuple[Path, Path]) -> tuple[Path, Path]:
    src_ds, src_raw = clean_bundle
    dst = tmp_path / tag
    ds_dir = dst / "datasets" / "GSE229549"
    raw_dir = dst / "raw"
    shutil.copytree(src_ds, ds_dir)
    raw_dir.mkdir()
    for f in src_raw.iterdir():
        os.link(f, raw_dir / f.name)
    return ds_dir, raw_dir


def test_gse229549_baseline_and_corrupted_variants(
    tmp_path: Path, gse229549_clean_bundle: tuple[Path, Path], session_reg: Registry
) -> None:
    ds_ok, raw_ok = gse229549_clean_bundle
    res_ok, tables_ok = checker.check_dataset_dir(ds_ok, input_dir=raw_ok, repo_root=REPO_ROOT, execute_untrusted=True)
    assert res_ok.passed, res_ok.hard_errors
    assert tables_ok is not None
    samples_49, matrix_49 = tables_ok
    assert matrix_49.shape == (32285, 8)
    man_49, cdocs_49, errs_49 = checker.load_dataset_docs(ds_ok, REPO_ROOT)
    assert errs_49 == []

    parse_mod = _load_parse_module(GSE229549_DIR / "parse.py", "kan90_gse229549_parse")

    # 1. Corrupted MatrixMarket header, truncated MTX, negative MTX entry -> fail loudly at reader
    for tag, mtx_body, err_pat in (
        ("mtx_hdr", b"%%MatrixMarket matrix array integer general\n32285 60000\n", "Unsupported MatrixMarket format"),
        ("mtx_trunc", b"%%MatrixMarket matrix coordinate integer general\n%\n32285 60000 10\n1 1 5\n", "header declares 10 entries"),
        ("mtx_neg", b"%%MatrixMarket matrix coordinate integer general\n%\n32285 60000 1\n1 1 -5\n", "Negative count"),
    ):
        _, raw_m = _clone_gse229549(tmp_path, tag, gse229549_clean_bundle)
        target = raw_m / "GSM7165379_2488_WTWT_matrix.mtx.gz"
        target.unlink()
        target.write_bytes(_gz_bytes(mtx_body))
        with pytest.raises(ValueError, match=err_pat):
            parse_mod.load_dataset(str(raw_m))

    # 2. Real-valued MatrixMarket with fractional floats declared as raw_counts -> Scale check failed via full check_dataset_dir
    ds_frac, raw_frac = _clone_gse229549(tmp_path, "mtx_frac", gse229549_clean_bundle)
    tgt_frac = raw_frac / "GSM7165379_2488_WTWT_matrix.mtx.gz"
    tgt_frac.unlink()
    tgt_frac.write_bytes(_gz_bytes(b"%%MatrixMarket matrix coordinate real general\n%\n32285 60000 2\n1 1 12.75\n2 2 4.25\n"))
    _repin_sources(ds_frac, search_dirs=(raw_frac,))
    _assert_check_fails(ds_frac, input_dir=raw_frac, expected_substrings=("Scale check failed", "fractional"))

    # 3. Wrong feature count, wrong cell count, mismatched feature index across libraries
    _, raw_fcnt = _clone_gse229549(tmp_path, "feat_cnt", gse229549_clean_bundle)
    (raw_fcnt / "GSM7165379_2488_WTWT_features.tsv.gz").unlink()
    (raw_fcnt / "GSM7165379_2488_WTWT_features.tsv.gz").write_bytes(_gz_bytes(b"ENSMUSG00000002496\tTsc2\tGene Expression\n"))
    (raw_fcnt / "GSM7165379_2488_WTWT_matrix.mtx.gz").unlink()
    (raw_fcnt / "GSM7165379_2488_WTWT_matrix.mtx.gz").write_bytes(_gz_bytes(b"%%MatrixMarket matrix coordinate integer general\n%\n1 60000 1\n1 1 10\n"))
    with pytest.raises(ValueError, match="unexpected feature counts"):
        parse_mod.load_dataset(str(raw_fcnt))

    _, raw_ccnt = _clone_gse229549(tmp_path, "cell_cnt", gse229549_clean_bundle)
    (raw_ccnt / "GSM7165379_2488_WTWT_barcodes.tsv.gz").unlink()
    (raw_ccnt / "GSM7165379_2488_WTWT_barcodes.tsv.gz").write_bytes(_gz_bytes(b"AAAC-1\n"))
    (raw_ccnt / "GSM7165379_2488_WTWT_matrix.mtx.gz").unlink()
    (raw_ccnt / "GSM7165379_2488_WTWT_matrix.mtx.gz").write_bytes(_gz_bytes(b"%%MatrixMarket matrix coordinate integer general\n%\n32285 1 1\n1 1 10\n"))
    with pytest.raises(ValueError, match="unexpected cell counts"):
        parse_mod.load_dataset(str(raw_ccnt))

    _, raw_fidx = _clone_gse229549(tmp_path, "feat_order", gse229549_clean_bundle)
    with gzip.open(raw_fidx / "GSM7165380_2491_WTWT_features.tsv.gz", "rt", encoding="utf-8") as fh:
        f_lines = fh.readlines()
    f_lines[0], f_lines[1] = f_lines[1], f_lines[0]
    (raw_fidx / "GSM7165380_2491_WTWT_features.tsv.gz").unlink()
    (raw_fidx / "GSM7165380_2491_WTWT_features.tsv.gz").write_bytes(_gz_bytes("".join(f_lines).encode("utf-8")))
    with pytest.raises(ValueError, match="feature index differs from first library"):
        parse_mod.load_dataset(str(raw_fidx))

    # 4. Layer 4-6 corruptions on GSE229549 tables: wrong species (human ENSG), NaN, negative, float, missing sample col
    bad_sp = matrix_49.iloc[:10].copy()
    bad_sp.index = pd.Index(
        [tid for tid, t in session_reg.terms.items() if t.get("taxon") == "NCBITaxon:9606" and tid.startswith("ENSG")][:10],
        name="feature_id",
    )
    _assert_tables_fail(man_49, cdocs_49, samples_49, bad_sp, session_reg, ("Species mismatch",))

    sub_m = matrix_49.iloc[:30].copy()
    m_nan = sub_m.copy()
    m_nan.iloc[0, 0] = np.nan
    _assert_tables_fail(man_49, cdocs_49, samples_49, m_nan, session_reg, ("missing (NaN) values",))
    _assert_tables_fail(man_49, cdocs_49, samples_49, sub_m.drop(columns=["GSM7165386"]), session_reg, ("missing sample columns",))

    # 5. SHA-256 mismatch on staged file
    ds_sha, raw_sha = _clone_gse229549(tmp_path, "sha_tamper", gse229549_clean_bundle)
    (raw_sha / "GSM7165379_2488_WTWT_matrix.mtx.gz").unlink()
    (raw_sha / "GSM7165379_2488_WTWT_matrix.mtx.gz").write_bytes(b"corrupted")
    _assert_check_fails(ds_sha, input_dir=raw_sha, expected_substrings=("SHA256 mismatch",))


# ---------------------------------------------------------------------------
# 3. GSE229552 (parse.py Excel normalized_counts + Y-sex-inference adapter)
# ---------------------------------------------------------------------------


def _write_gse229552_xlsx(path: Path, rows: list[list[Any]], *, sheet_name: str = "WTWT_vs_FLFL.genes.deseq.counts") -> None:
    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet(title=sheet_name)
    for row in rows:
        ws.append(row)
    wb.save(path)


def _patch_xlsx_sheet_xml(src_xlsx: Path, dst_xlsx: Path, replacements: dict[str, str]) -> None:
    with zipfile.ZipFile(src_xlsx, "r") as zin, zipfile.ZipFile(dst_xlsx, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename.startswith("xl/worksheets/sheet") and item.filename.endswith(".xml"):
                text = data.decode("utf-8")
                for old, new in replacements.items():
                    assert old in text, f"Expected XML token {old!r} in {item.filename}"
                    text = text.replace(old, new, 1)
                data = text.encode("utf-8")
            zout.writestr(item, data)


@pytest.fixture(scope="module")
def gse229552_clean_bundle(tmp_path_factory: pytest.TempPathFactory, session_reg: Registry) -> tuple[Path, Path, list[list[Any]]]:
    """Synthetic 24,973-row Excel workbook matching GSE229552/parse.py documented counts."""
    from a4b import sdk

    base = tmp_path_factory.mktemp("gse229552_clean")
    ds_dir = base / "datasets" / "GSE229552"
    shutil.copytree(GSE229552_DIR, ds_dir)
    raw_dir = base / "raw"
    raw_dir.mkdir()

    excluded_ids = set(GSE229552_Y_MARKERS) | {"ENSMUSG00000002496", "ENSMUSG00000086503"}
    name_counts: dict[str, list[str]] = {}
    for tid, term in session_reg.terms.items():
        if term.get("taxon") == "NCBITaxon:10090" and tid.startswith("ENSMUSG"):
            nm = str(term.get("name", "")).strip().lower()
            if nm:
                name_counts.setdefault(nm, []).append(tid)
    cand_pairs: list[tuple[str, str]] = []
    for tid, term in sorted(session_reg.terms.items()):
        if len(cand_pairs) >= 300:
            break
        if tid in excluded_ids or term.get("taxon") != "NCBITaxon:10090" or not tid.startswith("ENSMUSG"):
            continue
        nm = str(term.get("name", "")).strip()
        if nm and len(name_counts.get(nm.lower(), [])) == 1 and nm.lower() != tid.lower():
            cand_pairs.append((tid, nm))

    hits, _ = sdk.map_features([x for pair in cand_pairs for x in pair], taxon="NCBITaxon:10090", repo_root=REPO_ROOT)
    shared_pairs: list[tuple[str, str]] = []
    used_ids: set[str] = set(excluded_ids)
    for tid, nm in cand_pairs:
        if hits.get(tid) == tid and hits.get(nm) == tid:
            shared_pairs.append((tid, nm))
            used_ids.add(tid)
            if len(shared_pairs) >= 79:
                break

    assert len(shared_pairs) == 79
    unique_candidates = [
        tid
        for tid, term in sorted(session_reg.terms.items())
        if term.get("taxon") == "NCBITaxon:10090" and tid.startswith("ENSMUSG") and tid not in used_ids
    ]
    unique_mapped = list(GSE229552_Y_MARKERS) + ["ENSMUSG00000002496", "ENSMUSG00000086503"] + unique_candidates[: 24475 - 6]
    assert len(unique_mapped) == 24475

    rows: list[list[Any]] = [[None, *GSE229552_HEADERS]]
    for gid in unique_mapped:
        if gid in GSE229552_Y_MARKERS:
            vals = [520.5, 510.25, 530.75, 10.5, 12.25, 11.75]
        elif gid == "ENSMUSG00000086503":
            vals = [5.5, 5.25, 5.75, 510.5, 520.25, 515.75]
        elif gid == "ENSMUSG00000002496":
            vals = [420.5, 415.25, 430.75, 45.5, 48.25, 44.75]
        else:
            vals = [100.25, 101.5, 99.75, 100.5, 101.25, 100.75]
        rows.append([gid, *vals])
    for i in range(311):
        rows.append([f"UNMAPPED_KAN90_SYM_{i}", 50.25, 51.5, 49.75, 50.5, 51.25, 50.75])
    for sym in ("Mira", "Nrp"):
        rows.append([sym, 50.25, 51.5, 49.75, 50.5, 51.25, 50.75])
    for tid, nm in shared_pairs:
        rows.append([tid, 80.25, 81.5, 79.75, 80.5, 81.25, 80.75])
        rows.append([nm, 82.25, 83.5, 81.75, 82.5, 83.25, 82.75])
    for i in range(26):
        rows.append([datetime.date(2026, 3, (i % 28) + 1), 10.5, 11.5, 12.5, 13.5, 14.5, 15.5])
    assert len(rows) == 24973

    xlsx_path = raw_dir / "GSE229552_NSC_bulk_transcriptome.xlsx"
    _write_gse229552_xlsx(xlsx_path, rows)
    _repin_sources(ds_dir, search_dirs=(raw_dir,))
    return ds_dir, raw_dir, rows


def test_gse229552_baseline_and_corrupted_variants(
    tmp_path: Path, gse229552_clean_bundle: tuple[Path, Path, list[list[Any]]], session_reg: Registry
) -> None:
    ds_ok, raw_ok, clean_rows = gse229552_clean_bundle
    clean_xlsx = raw_ok / "GSE229552_NSC_bulk_transcriptome.xlsx"
    res_ok, tables_ok = checker.check_dataset_dir(ds_ok, input_dir=raw_ok, repo_root=REPO_ROOT, execute_untrusted=True)
    assert res_ok.passed, res_ok.hard_errors
    assert tables_ok is not None
    samples_52, matrix_52 = tables_ok
    assert matrix_52.shape == (24788, 6)
    man_52, cdocs_52, errs_52 = checker.load_dataset_docs(ds_ok, REPO_ROOT)
    assert errs_52 == []

    parse_mod = _load_parse_module(GSE229552_DIR / "parse.py", "kan90_gse229552_parse")

    # 1. Truncated worksheet & wrong sheet name (tiny workbooks -> instant)
    d_trunc = tmp_path / "trunc"
    d_trunc.mkdir()
    _write_gse229552_xlsx(d_trunc / "GSE229552_NSC_bulk_transcriptome.xlsx", clean_rows[:20])
    with pytest.raises(ValueError, match="extends beyond the used area"):
        parse_mod.load_dataset(str(d_trunc))

    d_sheet = tmp_path / "wrong_sheet"
    d_sheet.mkdir()
    _write_gse229552_xlsx(d_sheet / "GSE229552_NSC_bulk_transcriptome.xlsx", clean_rows[:5], sheet_name="WrongSheet")
    with pytest.raises(KeyError, match="Sheet 'WTWT_vs_FLFL.genes.deseq.counts' not found"):
        parse_mod.load_dataset(str(d_sheet))

    # 2. Sparse A1:G24973 workbooks for fast header/formula/cell rejection (0.05s each instead of 25k-row parse)
    def _write_sparse_52(path: Path, row1: list[Any], row2: list[Any]) -> None:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "WTWT_vs_FLFL.genes.deseq.counts"
        for col_i, val in enumerate(row1, start=1):
            if val is not None:
                ws.cell(row=1, column=col_i, value=val)
        for col_i, val in enumerate(row2, start=1):
            if val is not None:
                ws.cell(row=2, column=col_i, value=val)
        ws.cell(row=24973, column=7, value=1.5)
        wb.save(path)

    for tag, r1, r2, err_pat in (
        ("bad_a1", ["NOT_BLANK_A1", *GSE229552_HEADERS], ["X", 1.5, 1.5, 1.5, 1.5, 1.5, 1.5], "Expected a blank A1"),
        ("bad_hdr", [None, "SWAPPED_WT_COL", *GSE229552_HEADERS[1:]], ["X", 1.5, 1.5, 1.5, 1.5, 1.5, 1.5], "Header cell B1"),
        ("formula", [None, *GSE229552_HEADERS], ["ENSMUSG00000069045", "=1+1", 2.5, 3.5, 4.5, 5.5, 6.5], "Formula cell"),
        ("bad_txt", [None, *GSE229552_HEADERS], ["ENSMUSG00000069045", "bad_txt", 2.5, 3.5, 4.5, 5.5, 6.5], "Column B: 1 non-numeric"),
    ):
        d_sp = tmp_path / tag
        d_sp.mkdir()
        _write_sparse_52(d_sp / "GSE229552_NSC_bulk_transcriptome.xlsx", r1, r2)
        with pytest.raises(ValueError, match=err_pat):
            parse_mod.load_dataset(str(d_sp))

    # 3. Full-workbook patched variants for missing Y-linked marker and altered drop/unresolved counts
    extra_mapped_id = next(
        tid
        for tid, t in sorted(session_reg.terms.items(), reverse=True)
        if t.get("taxon") == "NCBITaxon:10090" and tid.startswith("ENSMUSG") and tid not in set(r[0] for r in clean_rows[1:] if isinstance(r[0], str))
    )
    d_noy = tmp_path / "no_ymarker"
    d_noy.mkdir()
    _patch_xlsx_sheet_xml(clean_xlsx, d_noy / "GSE229552_NSC_bulk_transcriptome.xlsx", {"ENSMUSG00000069045": extra_mapped_id})
    with pytest.raises(ValueError, match="Missing Y-linked sex markers"):
        parse_mod.load_dataset(str(d_noy))

    d_drop = tmp_path / "bad_drop"
    d_drop.mkdir()
    _patch_xlsx_sheet_xml(clean_xlsx, d_drop / "GSE229552_NSC_bulk_transcriptome.xlsx", {"UNMAPPED_KAN90_SYM_0": "ENSMUSG00000069045"})
    with pytest.raises(ValueError, match="Dropped rows|Unresolved rows"):
        parse_mod.load_dataset(str(d_drop))

    # 4. Layer 4-6 corruptions on GSE229552 tables: integer-only counts, negative, Inf, all-zero sample, swapped sex, wrong species
    sub_m = matrix_52.iloc[:50].copy()
    _assert_tables_fail(man_52, cdocs_52, samples_52, sub_m.round(), session_reg, ("every non-zero value is an integer",))

    m_neg = sub_m.copy()
    m_neg.iloc[0, 0] = -2.5
    _assert_tables_fail(man_52, cdocs_52, samples_52, m_neg, session_reg, ("contains negative values",))

    m_inf = sub_m.copy()
    m_inf.iloc[0, 0] = np.inf
    _assert_tables_fail(man_52, cdocs_52, samples_52, m_inf, session_reg, ("contains infinite values",))

    m_zero = sub_m.copy()
    m_zero.iloc[:, 0] = 0.0
    _assert_tables_fail(man_52, cdocs_52, samples_52, m_zero, session_reg, ("samples with all values zero",))

    s_swap_52 = samples_52.copy()
    s_swap_52["sex"] = s_swap_52["sex"].map({"male": "female", "female": "male"})
    _assert_tables_fail(man_52, cdocs_52, s_swap_52, matrix_52, session_reg, ("Mandatory sex-label check failed (swapped labels)",))

    m_sp = sub_m.iloc[:10].copy()
    m_sp.index = pd.Index(
        [tid for tid, t in session_reg.terms.items() if t.get("taxon") == "NCBITaxon:9606" and tid.startswith("ENSG")][:10],
        name="feature_id",
    )
    _assert_tables_fail(man_52, cdocs_52, samples_52, m_sp, session_reg, ("Species mismatch",))


# ---------------------------------------------------------------------------
# 4. GSE261899 (parse.py MAGeCK-MLE summary_statistics adapter)
# ---------------------------------------------------------------------------


def _build_gse261899_bundle(tmp_path: Path, tag: str, rows: list[list[str]], *, raw_bytes: bytes | None = None) -> tuple[Path, Path]:
    ds_dir = tmp_path / tag / "datasets" / "GSE261899"
    raw_dir = tmp_path / tag / "raw"
    shutil.copytree(GSE261899_DIR, ds_dir)
    raw_dir.mkdir(parents=True)
    if raw_bytes is None:
        tsv = ("\n".join(["\t".join(GSE261899_HEADER), *["\t".join(r) for r in rows]]) + "\n").encode("latin-1")
        raw_bytes = _gz_bytes(tsv)
    (raw_dir / "mle_gene_summary.txt.gz").write_bytes(raw_bytes)
    _repin_sources(ds_dir, search_dirs=(raw_dir,))
    return ds_dir, raw_dir


def test_gse261899_corrupted_variants_fail_loudly(tmp_path: Path, session_reg: Registry) -> None:
    col_idx = {c: i for i, c in enumerate(GSE261899_HEADER)}
    base_rows = [
        ["ATP6AP1", "4"] + ["-0.80", "-5.00", "0", "0", "5.73E-07", "1e-05"] * 4,
        ["ATP6AP2", "4"] + ["0.25", "1.50", "0.05", "0.10", "0.13361", "0.20"] * 4,
    ]
    ds_ok, raw_ok = _build_gse261899_bundle(tmp_path, "ok", base_rows)
    res_ok, tables_ok = checker.check_dataset_dir(ds_ok, input_dir=raw_ok, repo_root=REPO_ROOT, execute_untrusted=True)
    assert res_ok.passed, res_ok.hard_errors
    assert tables_ok is not None
    samples_99, matrix_99 = tables_ok
    man_99, cdocs_99, errs_99 = checker.load_dataset_docs(ds_ok, REPO_ROOT)
    assert errs_99 == []

    parse_mod = _load_parse_module(GSE261899_DIR / "parse.py", "kan90_gse261899_parse")

    # 1. Missing required column, blank Gene, duplicate Gene, truncated gzip (fail before map_features)
    d_mcol = tmp_path / "mcol"
    d_mcol.mkdir()
    (d_mcol / "mle_gene_summary.txt.gz").write_bytes(
        _gz_bytes(("\t".join(GSE261899_HEADER[:-2]) + "\n" + "\t".join(base_rows[0][:-2]) + "\n").encode("latin-1"))
    )
    with pytest.raises(ValueError, match="Missing required columns"):
        parse_mod.load_dataset(str(d_mcol))

    for tag, bad_rows, err_pat in (
        ("blank_gene", [["   ", *base_rows[0][1:]]], "blank Gene|missing Gene"),
        ("dup_gene", [base_rows[0], base_rows[0]], "duplicate Gene symbols"),
    ):
        d_g = tmp_path / tag
        d_g.mkdir()
        tsv = ("\n".join(["\t".join(GSE261899_HEADER), *["\t".join(r) for r in bad_rows]]) + "\n").encode("latin-1")
        (d_g / "mle_gene_summary.txt.gz").write_bytes(_gz_bytes(tsv))
        with pytest.raises(ValueError, match=err_pat):
            parse_mod.load_dataset(str(d_g))

    d_trunc = tmp_path / "trunc_gz"
    d_trunc.mkdir()
    good_gz = (raw_ok / "mle_gene_summary.txt.gz").read_bytes()
    (d_trunc / "mle_gene_summary.txt.gz").write_bytes(good_gz[: len(good_gz) // 2])
    with pytest.raises(Exception):
        parse_mod.load_dataset(str(d_trunc))

    # 2. Out-of-range p-values, Inf, NaN, and unwhitelisted garbage text (fail in parser)
    for tag, col_name, bad_val, err_pat in (
        ("p_neg", "EtOH|wald-p-value", "-0.01", "out-of-range p-values"),
        ("p_gt1", "EtOH|wald-p-value", "1.2", "out-of-range p-values"),
        ("p_inf", "EtOH|wald-p-value", "inf", "missing or non-finite p-values"),
        ("beta_inf", "EtOH|beta", "inf", "Unexpected non-date text|infinite"),
        ("beta_nan", "EtOH|beta", "NaN", "Unexpected non-date text|missing or NaN"),
        ("z_garbage", "treatmentAct|z", "Foo-71", "Unexpected non-date text"),
    ):
        r_bad = copy.deepcopy(base_rows)
        r_bad[0][col_idx[col_name]] = bad_val
        d_bad = tmp_path / tag
        d_bad.mkdir()
        tsv = ("\n".join(["\t".join(GSE261899_HEADER), *["\t".join(r) for r in r_bad]]) + "\n").encode("latin-1")
        (d_bad / "mle_gene_summary.txt.gz").write_bytes(_gz_bytes(tsv))
        with pytest.raises(ValueError, match=err_pat):
            parse_mod.load_dataset(str(d_bad))

    # 3. Sign-flipped beta on date-mangled z flips reconstructed z deterministically; beta==0 with 0<p<1 stays excluded
    r_flip = copy.deepcopy(base_rows)
    r_flip[0][col_idx["treatmentAct|beta"]] = "0.50"
    r_flip[0][col_idx["treatmentAct|z"]] = "Jan-71"
    r_flip[0][col_idx["treatmentAct|wald-p-value"]] = "0.01"
    r_flip[1][col_idx["treatmentAct|beta"]] = "-0.50"
    r_flip[1][col_idx["treatmentAct|z"]] = "Jan-71"
    r_flip[1][col_idx["treatmentAct|wald-p-value"]] = "0.01"
    ds_flip, raw_flip = _build_gse261899_bundle(tmp_path, "sign_flip", r_flip)
    res_flip, tbl_flip = checker.check_dataset_dir(ds_flip, input_dir=raw_flip, repo_root=REPO_ROOT, execute_untrusted=True)
    assert res_flip.passed, res_flip.hard_errors
    assert float(tbl_flip[1].loc["ENSG00000071553", "treatmentAct"]) > 0.0
    assert float(tbl_flip[1].loc["ENSG00000182220", "treatmentAct"]) < 0.0

    # 4. Layer 4-6 corruptions: wrong species (mouse ENSMUSG in human), all-NaN condition, Inf in matrix, 0-row matrix
    m_sp = matrix_99.copy()
    m_sp.index = pd.Index(["ENSMUSG00000002496", "ENSMUSG00000042406"], name="feature_id")
    _assert_tables_fail(man_99, cdocs_99, samples_99, m_sp, session_reg, ("Species mismatch",))

    m_nan_cond = matrix_99.copy()
    m_nan_cond["treatmentCAP"] = np.nan
    _assert_tables_fail(man_99, cdocs_99, samples_99, m_nan_cond, session_reg, ("samples with no finite values",))

    m_inf = matrix_99.copy()
    m_inf.iloc[0, 0] = np.inf
    _assert_tables_fail(man_99, cdocs_99, samples_99, m_inf, session_reg, ("contains infinite values",))

    _assert_tables_fail(man_99, cdocs_99, samples_99, matrix_99.iloc[0:0], session_reg, ("matrix_df has no features (0 rows)",))


# ---------------------------------------------------------------------------
# 5. Declarative dataset_spec.yaml variants (TSV/CSV wide, GEO, Excel, long_to_wide)
# ---------------------------------------------------------------------------


def test_declarative_wide_matrix_corrupted_variants(tmp_path: Path, session_reg: Registry) -> None:
    ds_ok = _build_declarative_demo(tmp_path / "ok")
    res_ok, tables_ok = checker.check_dataset_dir(ds_ok, repo_root=REPO_ROOT)
    assert res_ok.passed, res_ok.hard_errors
    assert tables_ok is not None
    samples_ok, matrix_ok = tables_ok
    man_ok, cdocs_ok, errs_ok = checker.load_dataset_docs(ds_ok, REPO_ROOT)
    assert errs_ok == []

    # 1. Layer 4-6 label/design/scale/species corruptions on declarative tables
    s_sex = samples_ok.copy()
    s_sex["sex"] = s_sex["sex"].map({"female": "male", "male": "female"})
    _assert_tables_fail(man_ok, cdocs_ok, s_sex, matrix_ok, session_reg, ("Mandatory sex-label check failed (swapped labels)",))

    s_arm = samples_ok.copy()
    s_arm["treatment"] = s_arm["treatment"].map({"vehicle": "rapamycin", "rapamycin": "vehicle"})
    res_arm, _ = checker.check_dataset_tables(man_ok, cdocs_ok, s_arm, matrix_ok, session_reg)
    assert any("target ENSMUSG00000042406 did not decrease" in f for f in res_arm.soft_flags)

    s_tech = samples_ok.copy()
    s_tech.loc[s_tech["sample_id"] == "M01_L1", "replicate_unit_id"] = "M01_A"
    s_tech.loc[s_tech["sample_id"] == "M01_L2", "replicate_unit_id"] = "M01_B"
    _assert_tables_fail(man_ok, cdocs_ok, s_tech, matrix_ok, session_reg, ("Undeclared technical replicates",))

    s_bat = samples_ok.copy()
    s_bat.loc[s_bat["sample_id"] == "M01_L1", "batch"] = ""
    _assert_tables_fail(man_ok, cdocs_ok, s_bat, matrix_ok, session_reg, ("house covariate 'batch' is partly missing",))

    _assert_tables_fail(man_ok, cdocs_ok, samples_ok, matrix_ok.astype(float) + 0.25, session_reg, ("non-integer floats",))

    man_lin = {**man_ok, "declared_scale": "log2_intensity"}
    _assert_tables_fail(man_lin, cdocs_ok, samples_ok, matrix_ok, session_reg, ("values > 64",))

    man_inorm = {**man_ok, "declared_scale": "normalized_counts"}
    _assert_tables_fail(man_inorm, cdocs_ok, samples_ok, matrix_ok, session_reg, ("every non-zero value is an integer",))

    m_sp = matrix_ok.copy()
    m_sp.index = pd.Index(
        [tid for tid, t in session_reg.terms.items() if t.get("taxon") == "NCBITaxon:9606" and tid.startswith("ENSG")][: len(matrix_ok)],
        name="feature_id",
    )
    _assert_tables_fail(man_ok, cdocs_ok, samples_ok, m_sp, session_reg, ("Species mismatch",))

    # 2. Declarative parser-level corruptions (all fail inside _execute_dataset_spec_in_process without touching full registry)
    for tag, mut_fn, err_sub in (
        ("inf_val", lambda txt: txt.replace("\t367\t", "\tinf\t", 1), "Infinite text value"),
        ("bad_comma", lambda txt: txt.replace("\t367\t", "\t367,5\t", 1), "Malformed numeric text"),
        ("date_gene", lambda txt: txt.replace("\nAtf4\t", "\n1-Mar\t", 1), "Excel-date-mangled feature cell"),
        ("blank_gene", lambda txt: txt.replace("\nAtf4\t", "\n\t", 1), "Empty feature ID"),
        ("dup_gene", lambda txt: txt + txt.splitlines()[1] + "\n", "Duplicate feature_id(s)"),
        ("ragged_row", lambda txt: txt + "X_EXTRA\t1\t2\n", "expected 21 matching header"),
        ("hdr_only", lambda txt: txt.splitlines()[0] + "\n", "empty or missing data rows"),
    ):
        ds_m = _build_declarative_demo(tmp_path / f"mut_{tag}", dataset_id=f"GSE_D_{tag.upper()}", map_to_registry=False)
        orig_txt = (ds_m / "fixtures" / "raw_counts.tsv").read_text(encoding="utf-8")
        (ds_m / "fixtures" / "raw_counts.tsv").write_text(mut_fn(orig_txt), encoding="utf-8")
        _repin_sources(ds_m)
        man_m = yaml.safe_load((ds_m / "manifest.yaml").read_text(encoding="utf-8"))
        with pytest.raises(DatasetSpecError, match=err_sub.replace("(", r"\(").replace(")", r"\)")):
            _execute_dataset_spec_in_process(ds_m, ds_m / "fixtures", man_m, repo_root=DEMO_ROOT)

    # 3. Corrupted gzip in csv.gz declarative dataset
    ds_gz = _build_declarative_demo(tmp_path / "gz_bad", dataset_id="GSE_D_GZ", map_to_registry=False)
    (ds_gz / "fixtures" / "bad.csv.gz").write_bytes(b"not-a-gzip-stream")
    man_gz = yaml.safe_load((ds_gz / "manifest.yaml").read_text(encoding="utf-8"))
    man_gz["sources"][1]["local_name"] = "bad.csv.gz"
    _write_yaml(ds_gz / "manifest.yaml", man_gz)
    spec_gz = yaml.safe_load((ds_gz / "dataset_spec.yaml").read_text(encoding="utf-8"))
    spec_gz["matrix"]["source"] = "bad.csv.gz"
    spec_gz["matrix"]["format"] = "csv"
    _write_yaml(ds_gz / "dataset_spec.yaml", spec_gz)
    _repin_sources(ds_gz)
    man_gz = yaml.safe_load((ds_gz / "manifest.yaml").read_text(encoding="utf-8"))
    with pytest.raises(DatasetSpecError, match="Corrupt or unsafe gzip payload"):
        _execute_dataset_spec_in_process(ds_gz, ds_gz / "fixtures", man_gz, repo_root=DEMO_ROOT)


def _build_geo_dataset(tmp_path: Path, dataset_id: str, geo_text: str) -> Path:
    ds = tmp_path / "datasets" / dataset_id
    (ds / "contrasts").mkdir(parents=True)
    (ds / "fixtures").mkdir(parents=True)
    (ds / "samples.tsv").write_text(
        "sample_id\tdonor\tarm\n"
        "GSM101\tD1\tcase\nGSM102\tD2\tcase\nGSM103\tD3\tcase\n"
        "GSM104\tD4\tctrl\nGSM105\tD5\tctrl\nGSM106\tD6\tctrl\n",
        encoding="utf-8",
    )
    geo_bytes = _gz_bytes(geo_text.encode("utf-8"))
    (ds / "fixtures" / "geo.txt.gz").write_bytes(geo_bytes)
    s_bytes = (ds / "samples.tsv").read_bytes()
    _write_yaml(
        ds / "manifest.yaml",
        {
            "schema_version": "0.1",
            "registry_version": "2026.12.ensembl-verified-v0.2",
            "dataset_id": dataset_id,
            "taxon": "NCBITaxon:10090",
            "modality": "OBI:0001271",
            "declared_scale": "cpm",
            "unit_of_replication": "animal",
            "replicate_unit_evidence": "repository_metadata",
            "expected_sample_count": 6,
            "sources": [
                {"kind": "contributor_sample_sheet", "url": None, "local_name": "samples.tsv", "sha256": _sha256_bytes(s_bytes), "bytes": len(s_bytes)},
                {"kind": "remote_file", "url": "https://example.org/geo.txt.gz", "local_name": "geo.txt.gz", "sha256": _sha256_bytes(geo_bytes), "bytes": len(geo_bytes)},
            ],
            "dataset_spec": "dataset_spec.yaml",
        },
    )
    _write_yaml(
        ds / "dataset_spec.yaml",
        {
            "schema_version": "0.1",
            "dataset_id": dataset_id,
            "samples": {"source": "samples.tsv", "sample_id_column": "sample_id", "replicate_unit_column": "donor"},
            "matrix": {"source": "geo.txt.gz", "format": "geo_series_matrix", "feature_id": {"map_to_registry": False}},
        },
    )
    _write_yaml(
        ds / "contrasts" / "c.yaml",
        {
            "schema_version": "0.1",
            "contrast_id": f"{dataset_id}.c",
            "dataset_id": dataset_id,
            "question_title": "GEO corrupted test",
            "variable": {"kind": "genotype"},
            "variable_type": "two_group",
            "group_column": "arm",
            "case_value": "case",
            "reference_value": "ctrl",
            "unit_of_replication": "animal",
            "context": {"taxon": "NCBITaxon:10090"},
        },
    )
    return ds


def test_declarative_geo_excel_and_long_to_wide_corrupted_variants(tmp_path: Path) -> None:
    # 1. geo_series_matrix: missing end marker & accession order swap
    ds_geo_nomark = _build_geo_dataset(
        tmp_path / "geo_nomark",
        "GSE_GEO_NOMARK",
        '!Sample_geo_accession\t"GSM101"\t"GSM102"\t"GSM103"\t"GSM104"\t"GSM105"\t"GSM106"\n'
        "!series_matrix_table_begin\n"
        '"ID_REF"\t"GSM101"\t"GSM102"\t"GSM103"\t"GSM104"\t"GSM105"\t"GSM106"\n'
        '"ENSMUSG00000042406"\t10.5\t10.2\t10.8\t5.1\t5.2\t5.3\n',
    )
    man_nm = yaml.safe_load((ds_geo_nomark / "manifest.yaml").read_text(encoding="utf-8"))
    with pytest.raises(DatasetSpecError, match="!series_matrix_table_end"):
        _execute_dataset_spec_in_process(ds_geo_nomark, ds_geo_nomark / "fixtures", man_nm, repo_root=DEMO_ROOT)

    ds_geo_swap = _build_geo_dataset(
        tmp_path / "geo_swap",
        "GSE_GEO_SWAP",
        '!Sample_geo_accession\t"GSM102"\t"GSM101"\t"GSM103"\t"GSM104"\t"GSM105"\t"GSM106"\n'
        "!series_matrix_table_begin\n"
        '"ID_REF"\t"GSM101"\t"GSM102"\t"GSM103"\t"GSM104"\t"GSM105"\t"GSM106"\n'
        '"ENSMUSG00000042406"\t10.5\t10.2\t10.8\t5.1\t5.2\t5.3\n'
        "!series_matrix_table_end\n",
    )
    man_sw = yaml.safe_load((ds_geo_swap / "manifest.yaml").read_text(encoding="utf-8"))
    with pytest.raises(DatasetSpecError, match="!Sample_geo_accession order/IDs do not match"):
        _execute_dataset_spec_in_process(ds_geo_swap, ds_geo_swap / "fixtures", man_sw, repo_root=DEMO_ROOT)

    # 2. Declarative Excel: duplicate header columns, uncached formula, missing sheet
    def _build_xlsx_decl(tag: str, setup_wb) -> Path:
        did = f"GSE_X_{tag.upper()}"
        ds = tmp_path / f"xlsx_{tag}" / "datasets" / did
        (ds / "contrasts").mkdir(parents=True)
        (ds / "fixtures").mkdir(parents=True)
        (ds / "samples.tsv").write_text(
            "sample_id\theader_col\tarm\n"
            "S1\tCol_A\tcase\nS2\tCol_B\tcase\nS3\tCol_C\tcase\n"
            "S4\tCol_D\tctrl\nS5\tCol_E\tctrl\nS6\tCol_F\tctrl\n",
            encoding="utf-8",
        )
        wb = openpyxl.Workbook()
        setup_wb(wb)
        xp = ds / "fixtures" / "counts.xlsx"
        wb.save(xp)
        sb = (ds / "samples.tsv").read_bytes()
        xb = xp.read_bytes()
        _write_yaml(
            ds / "manifest.yaml",
            {
                "schema_version": "0.1",
                "registry_version": "2026.12.ensembl-verified-v0.2",
                "dataset_id": did,
                "taxon": "NCBITaxon:10090",
                "modality": "OBI:0001271",
                "declared_scale": "normalized_counts",
                "unit_of_replication": "animal",
                "replicate_unit_evidence": "repository_metadata",
                "expected_sample_count": 6,
                "sources": [
                    {"kind": "contributor_sample_sheet", "url": None, "local_name": "samples.tsv", "sha256": _sha256_bytes(sb), "bytes": len(sb)},
                    {"kind": "remote_file", "url": "https://example.org/counts.xlsx", "local_name": "counts.xlsx", "sha256": _sha256_bytes(xb), "bytes": len(xb), "sheets": [{"sheet": "Counts"}]},
                ],
                "dataset_spec": "dataset_spec.yaml",
            },
        )
        _write_yaml(
            ds / "dataset_spec.yaml",
            {
                "schema_version": "0.1",
                "dataset_id": did,
                "samples": {"source": "samples.tsv", "sample_id_column": "sample_id", "matrix_column": "header_col", "replicate_unit_from_sample": True},
                "matrix": {"source": "counts.xlsx", "format": "excel", "sheet": "Counts", "feature_column_index": 0, "feature_id": {"map_to_registry": False}},
            },
        )
        return ds

    for tag, setup_fn, err_pat in (
        ("duphdr", lambda wb: (setattr(wb.active, "title", "Counts"), wb.active.append(["gene", "Col_A", "Col_A", "Col_C", "Col_D", "Col_E", "Col_F"]), wb.active.append(["G1", 10.5, 11.2, 10.8, 5.1, 5.2, 5.3])), "duplicate header column names"),
        ("formula", lambda wb: (setattr(wb.active, "title", "Counts"), wb.active.append(["gene", "Col_A", "Col_B", "Col_C", "Col_D", "Col_E", "Col_F"]), wb.active.append(["G1", "=SUM(1,2)", 11.2, 10.8, 5.1, 5.2, 5.3])), "formula cell"),
        ("sheet", lambda wb: (setattr(wb.active, "title", "OtherSheet"), wb.active.append(["gene", "Col_A", "Col_B", "Col_C", "Col_D", "Col_E", "Col_F"]), wb.active.append(["G1", 10.5, 11.2, 10.8, 5.1, 5.2, 5.3])), "sheet 'Counts' not found"),
    ):
        ds_x = _build_xlsx_decl(tag, setup_fn)
        man_x = yaml.safe_load((ds_x / "manifest.yaml").read_text(encoding="utf-8"))
        with pytest.raises(DatasetSpecError, match=err_pat):
            _execute_dataset_spec_in_process(ds_x, ds_x / "fixtures", man_x, repo_root=DEMO_ROOT)

    # 3. Declarative long_to_wide: duplicate (feature, sample) cell, missing sample observation, missing value_column
    def _build_long_decl(tag: str, csv_text: str, *, extra_sample: bool = False) -> Path:
        did = f"GSE_L_{tag.upper()}"
        ds = tmp_path / f"long_{tag}" / "datasets" / did
        (ds / "contrasts").mkdir(parents=True)
        (ds / "fixtures").mkdir(parents=True)
        s_txt = (
            "sample_id\trep\tarm\n"
            "S1\tU1\tcase\nS2\tU2\tcase\nS3\tU3\tcase\n"
            "C1\tU4\tctrl\nC2\tU5\tctrl\nC3\tU6\tctrl\n"
        )
        if extra_sample:
            s_txt += "C4\tU7\tctrl\n"
        (ds / "samples.tsv").write_text(s_txt, encoding="utf-8")
        (ds / "fixtures" / "long.csv").write_text(csv_text, encoding="utf-8")
        sb = (ds / "samples.tsv").read_bytes()
        lb = (ds / "fixtures" / "long.csv").read_bytes()
        _write_yaml(
            ds / "manifest.yaml",
            {
                "schema_version": "0.1",
                "registry_version": "2026.12.ensembl-verified-v0.2",
                "dataset_id": did,
                "taxon": "NCBITaxon:10090",
                "modality": "OBI:0001271",
                "declared_scale": "tpm",
                "unit_of_replication": "animal",
                "replicate_unit_evidence": "repository_metadata",
                "expected_sample_count": 7 if extra_sample else 6,
                "sources": [
                    {"kind": "contributor_sample_sheet", "url": None, "local_name": "samples.tsv", "sha256": _sha256_bytes(sb), "bytes": len(sb)},
                    {"kind": "remote_file", "url": "https://example.org/long.csv", "local_name": "long.csv", "sha256": _sha256_bytes(lb), "bytes": len(lb)},
                ],
                "dataset_spec": "dataset_spec.yaml",
            },
        )
        _write_yaml(
            ds / "dataset_spec.yaml",
            {
                "schema_version": "0.1",
                "dataset_id": did,
                "samples": {"source": "samples.tsv", "sample_id_column": "sample_id", "replicate_unit_column": "rep"},
                "matrix": {
                    "source": "long.csv",
                    "format": "csv",
                    "layout": "long_to_wide",
                    "feature_column": "gene",
                    "sample_column": "sample",
                    "value_column": "val",
                    "feature_id": {"map_to_registry": False},
                },
            },
        )
        return ds

    base_long = "\n".join(f"ENSMUSG00000042406,{s},5.5" for s in ("S1", "S2", "S3", "C1", "C2", "C3"))
    for tag, txt, extra, err_pat in (
        ("dupcell", "gene,sample,val\n" + base_long + "\nENSMUSG00000042406,S1,6.5\n", False, r"Duplicate \(feature, sample\) cell"),
        ("missamp", "gene,sample,val\n" + base_long + "\n", True, "missing observations for samples"),
        ("misscol", "gene,sample,wrong_val\n" + base_long + "\n", False, "long_to_wide missing column 'val'"),
    ):
        ds_l = _build_long_decl(tag, txt, extra_sample=extra)
        man_l = yaml.safe_load((ds_l / "manifest.yaml").read_text(encoding="utf-8"))
        with pytest.raises(DatasetSpecError, match=err_pat):
            _execute_dataset_spec_in_process(ds_l, ds_l / "fixtures", man_l, repo_root=DEMO_ROOT)


# ---------------------------------------------------------------------------
# 6. Route C connectors (recount3, archs4 HDF5, cellxgene_census HDF5)
# ---------------------------------------------------------------------------


def _write_route_c_ds(
    tmp_path: Path,
    *,
    dataset_id: str,
    route_c_cfg: dict[str, Any],
    samples_df: pd.DataFrame,
    declared_scale: str = "raw_counts",
    taxon: str = "NCBITaxon:10090",
) -> Path:
    ds_dir = tmp_path / dataset_id
    (ds_dir / "contrasts").mkdir(parents=True, exist_ok=True)
    (ds_dir / "fixtures").mkdir(parents=True, exist_ok=True)
    (ds_dir / "samples.tsv").write_bytes(samples_df.to_csv(sep="\t", index=False).encode("utf-8"))
    _write_yaml(
        ds_dir / "manifest.yaml",
        {
            "schema_version": "0.1",
            "registry_version": "2026.12.ensembl-verified-v0.2",
            "dataset_id": dataset_id,
            "taxon": taxon,
            "modality": "OBI:0001271",
            "declared_scale": declared_scale,
            "unit_of_replication": "animal",
            "replicate_unit_evidence": "repository_metadata",
            "sex_evidence": "repository_metadata",
            "expected_sample_count": len(samples_df),
            "exclusions": [],
            "positive_controls": [],
            "route_c": route_c_cfg,
        },
    )
    _write_yaml(
        ds_dir / "contrasts" / "treat_vs_ctrl.yaml",
        {
            "schema_version": "0.1",
            "contrast_id": f"{dataset_id}.treat_vs_ctrl",
            "dataset_id": dataset_id,
            "question_title": "Route C test",
            "variable": {"kind": "drug", "target": "CHEBI:9168"},
            "variable_type": "two_group",
            "group_column": "treatment",
            "case_value": "treated",
            "reference_value": "control",
            "unit_of_replication": "animal",
            "context": {"taxon": taxon},
        },
    )
    return ds_dir


def _route_c_samples(id_col: str = "srs", prefix: str = "SRS") -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "sample_id": f"M{i:02d}",
                "replicate_unit_id": f"M{i:02d}",
                id_col: f"{prefix}{100 + i}",
                "treatment": "treated" if i <= 3 else "control",
                "sex": "female" if i % 2 == 1 else "male",
            }
            for i in range(1, 7)
        ]
    )


def test_route_c_corrupted_variants_across_all_three_providers(
    tmp_path: Path, session_reg: Registry
) -> None:
    samples = _route_c_samples("srs", "SRS")
    keys = list(samples["srs"])

    def _recount3_ds(tag: str, header_meta: list[str], body_text: str, *, s_df: pd.DataFrame = samples) -> Path:
        tsv_bytes = _gz_bytes(("\n".join(header_meta) + ("\n" if header_meta else "") + body_text).encode("utf-8"))
        cfg: dict[str, Any] = {
            "provider": "recount3",
            "study_accession": "SRP000900",
            "release": "recount3@2023-05-15",
            "species": "mouse",
            "licence": "CC BY 4.0",
            "local_cache_path": "rc.tsv.gz",
            "sha256": _sha256_bytes(tsv_bytes),
            "bytes": len(tsv_bytes),
        }
        ds = _write_route_c_ds(tmp_path / tag, dataset_id="SRP000900", route_c_cfg=cfg, samples_df=s_df)
        (ds / "fixtures" / "rc.tsv.gz").write_bytes(tsv_bytes)
        return ds

    good_body = (
        "gene_id\t" + "\t".join(keys) + "\n"
        + "ENSMUSG00000042406\t400\t410\t420\t100\t110\t120\n"
        + "ENSMUSG00000086503\t500\t5\t510\t5\t520\t5\n"
        + "ENSMUSG00000069045\t5\t490\t5\t480\t5\t495\n"
    )
    # 1. recount3: embedded metadata mismatches, truncated row, duplicate lookup ID, parse.py coexistence (all fail in route_c before map_features)
    for tag, hdr, body, err_sub in (
        ("rc_lic", ["# licence: CC BY-NC 4.0", "# release: recount3@2023-05-15"], good_body, ("unapproved or non-open-core licence",)),
        ("rc_rel", ["# licence: CC BY 4.0", "# release: recount3@2020-01-01"], good_body, ("disagrees with pinned route_c.release",)),
        ("rc_sp", ["# licence: CC BY 4.0", "# release: recount3@2023-05-15", "# species: human"], good_body, ("disagrees with manifest.taxon", "disagrees with route_c.species")),
        ("rc_acc", ["# licence: CC BY 4.0", "# release: recount3@2023-05-15", "# study_accession: SRP999999"], good_body, ("study_accession", "disagrees")),
        ("rc_trunc", ["# licence: CC BY 4.0", "# release: recount3@2023-05-15"], "gene_id\t" + "\t".join(keys) + "\nENSMUSG00000042406\t400\t410\n", ("truncated row",)),
    ):
        _assert_check_fails(_recount3_ds(tag, hdr, body), expected_substrings=err_sub, repo_root=DEMO_ROOT, execute_untrusted=False)

    s_duplookup = samples.copy()
    s_duplookup.loc[1, "srs"] = s_duplookup.loc[0, "srs"]
    _assert_check_fails(
        _recount3_ds("rc_dup_lookup", ["# licence: CC BY 4.0", "# release: recount3@2023-05-15"], good_body, s_df=s_duplookup),
        expected_substrings=("duplicate lookup ID",),
        repo_root=DEMO_ROOT,
        execute_untrusted=False,
    )
    ds_py = _recount3_ds("rc_with_py", ["# licence: CC BY 4.0", "# release: recount3@2023-05-15"], good_body)
    (ds_py / "parse.py").write_text("def load_dataset(d): return None, None\n", encoding="utf-8")
    _assert_check_fails(ds_py, expected_substrings=("must not contain parse.py",), repo_root=DEMO_ROOT, execute_untrusted=False)

    # Fractional raw_counts & wrong species on recount3 via full check_dataset_dir (one pass each)
    ds_rc_ok = _recount3_ds("rc_ok", ["# licence: CC BY 4.0", "# release: recount3@2023-05-15", "# study_accession: SRP000900"], good_body)
    res_rc_ok, tbl_rc_ok = checker.check_dataset_dir(ds_rc_ok, repo_root=REPO_ROOT, execute_untrusted=False)
    assert res_rc_ok.passed, res_rc_ok.hard_errors
    assert tbl_rc_ok is not None
    man_rc, cdocs_rc, _ = checker.load_dataset_docs(ds_rc_ok, REPO_ROOT)
    s_rc, m_rc = tbl_rc_ok
    m_rc_frac = m_rc.astype(float).copy()
    m_rc_frac.iloc[0, 0] += 0.5
    _assert_tables_fail(man_rc, cdocs_rc, s_rc, m_rc_frac, session_reg, ("non-integer floats",))
    m_rc_sp = m_rc.copy()
    m_rc_sp.index = pd.Index(["ENSG00000141510", "ENSMUSG00000086503", "ENSMUSG00000069045"], name="feature_id")
    _assert_tables_fail(man_rc, cdocs_rc, s_rc, m_rc_sp, session_reg, ("Species mismatch",))

    # 2. ARCHS4 HDF5 corrupted variants: SoftLink refusal, incompatible shape, series_id mismatch
    a_samples = _route_c_samples("gsm", "GSM")
    a_keys = list(a_samples["gsm"])

    def _archs4_h5(tag: str, mut_fn) -> Path:
        h5_path = tmp_path / f"archs4_{tag}.h5"
        with h5py.File(h5_path, "w") as fh:
            fh.attrs["licence"] = "CC BY 4.0"
            fh.attrs["release"] = "2.2"
            fh.attrs["species"] = "mouse"
            g_meta = fh.create_group("meta")
            g_s = g_meta.create_group("samples")
            g_s.create_dataset("geo_accession", data=np.array([k.encode("utf-8") for k in a_keys]))
            g_s.create_dataset("series_id", data=np.array([b"GSE900001"] * len(a_keys)))
            g_g = g_meta.create_group("genes")
            g_g.create_dataset("ensembl_gene_id", data=np.array([b"ENSMUSG00000042406", b"ENSMUSG00000086503", b"ENSMUSG00000069045"]))
            g_d = fh.create_group("data")
            g_d.create_dataset("expression", data=np.array([[400, 410, 420, 100, 110, 120], [500, 5, 510, 5, 520, 5], [5, 490, 5, 480, 5, 495]], dtype=np.int64))
            mut_fn(fh)
        h5_bytes = h5_path.read_bytes()
        ds = _write_route_c_ds(
            tmp_path / f"a4_{tag}",
            dataset_id="GSE900001",
            route_c_cfg={
                "provider": "archs4",
                "study_accession": "GSE900001",
                "release": "archs4@2.2",
                "species": "mouse",
                "licence": "CC BY 4.0",
                "local_cache_path": "archs4.h5",
                "sha256": _sha256_bytes(h5_bytes),
                "bytes": len(h5_bytes),
            },
            samples_df=a_samples,
        )
        shutil.copy2(h5_path, ds / "fixtures" / "archs4.h5")
        return ds

    _assert_check_fails(
        _archs4_h5("softlink", lambda fh: fh["meta"].__setitem__("evil_link", h5py.SoftLink("/data/expression"))),
        expected_substrings=("unsafe HDF5 link",),
        repo_root=DEMO_ROOT,
        execute_untrusted=False,
    )
    _assert_check_fails(
        _archs4_h5("badshape", lambda fh: (fh["data"].__delitem__("expression"), fh["data"].create_dataset("expression", data=np.zeros((2, 2))))),
        expected_substrings=("incompatible",),
        repo_root=DEMO_ROOT,
        execute_untrusted=False,
    )
    _assert_check_fails(
        _archs4_h5("badseries", lambda fh: (fh["meta/samples"].__delitem__("series_id"), fh["meta/samples"].create_dataset("series_id", data=np.array([b"GSE_OTHER"] * len(a_keys))))),
        expected_substrings=("belongs to series",),
        repo_root=DEMO_ROOT,
        execute_untrusted=False,
    )

    # 3. CELLxGENE Census HDF5 corrupted variants: missing /X, RouteCLowReplicatesError when missing donors drop arm < 3
    c_samples = _route_c_samples("donor_id", "D")
    c_keys = list(c_samples["donor_id"])

    def _cxg_h5(tag: str, mut_fn) -> Path:
        h5_path = tmp_path / f"cxg_{tag}.h5"
        with h5py.File(h5_path, "w") as fh:
            fh.attrs["licence"] = "CC BY 4.0"
            fh.attrs["census_version"] = "2024-07-01"
            fh.attrs["species"] = "mouse"
            g_obs = fh.create_group("obs")
            g_obs.create_dataset("donor_id", data=np.array([k.encode("utf-8") for k in c_keys]))
            g_obs.create_dataset("collection_id", data=np.array([b"col-90"] * len(c_keys)))
            g_var = fh.create_group("var")
            g_var.create_dataset("feature_id", data=np.array([b"ENSMUSG00000042406", b"ENSMUSG00000086503", b"ENSMUSG00000069045"]))
            fh.create_dataset("X", data=np.ones((len(c_keys), 3), dtype=np.int64) * 100)
            mut_fn(fh)
        h5_bytes = h5_path.read_bytes()
        ds = _write_route_c_ds(
            tmp_path / f"cxg_{tag}",
            dataset_id="CXG_90",
            route_c_cfg={
                "provider": "cellxgene_census",
                "collection_id": "col-90",
                "release": "cellxgene_census@2024-07-01",
                "species": "mouse",
                "licence": "CC BY 4.0",
                "local_cache_path": "cxg.h5",
                "sha256": _sha256_bytes(h5_bytes),
                "bytes": len(h5_bytes),
            },
            samples_df=c_samples,
        )
        shutil.copy2(h5_path, ds / "fixtures" / "cxg.h5")
        return ds

    _assert_check_fails(
        _cxg_h5("missing_x", lambda fh: fh.__delitem__("X")),
        expected_substrings=("must contain '/X', '/obs', and '/var'",),
        repo_root=DEMO_ROOT,
        execute_untrusted=False,
    )
    _assert_check_fails(
        _cxg_h5("missing_filter", lambda fh: fh["obs"].__delitem__("collection_id")),
        expected_substrings=("missing declared filter column 'collection_id'",),
        repo_root=DEMO_ROOT,
        execute_untrusted=False,
    )
    _assert_check_fails(
        _cxg_h5("low_reps", lambda fh: (fh["obs"].__delitem__("donor_id"), fh["obs"].create_dataset("donor_id", data=np.array([b"D101", b"D102", b"D104", b"D105", b"D106", b"D106"])))),
        expected_substrings=("MIN_REPLICATES_PER_LEVEL",),
        repo_root=DEMO_ROOT,
        execute_untrusted=False,
    )


# ---------------------------------------------------------------------------
# 7. Survival / time_to_event corrupted variants
# ---------------------------------------------------------------------------


def test_survival_time_to_event_corrupted_variants(tmp_path: Path, session_reg: Registry) -> None:
    ds_surv = _copy_demo_dataset(tmp_path / "surv_base", name="GSE_SURV_90")
    man = yaml.safe_load((ds_surv / "manifest.yaml").read_text(encoding="utf-8"))
    man["declared_scale"] = "time_to_event"
    man["expected_sample_count"] = 6
    man["positive_controls"] = []
    _write_yaml(ds_surv / "manifest.yaml", man)
    cdoc = {
        "schema_version": "0.1",
        "contrast_id": "GSE_SURV_90.surv",
        "dataset_id": "GSE_SURV_90",
        "question_title": "Survival corruption test",
        "variable": {"kind": "drug", "target": "CHEBI:9168"},
        "variable_type": "survival",
        "group_column": "treatment",
        "case_value": "rapamycin",
        "reference_value": "vehicle",
        "time_column": "time",
        "event_column": "event",
        "time_unit": "days",
        "unit_of_replication": "animal",
        "context": {"taxon": "NCBITaxon:10090"},
    }
    for old_cf in (ds_surv / "contrasts").glob("*.yaml"):
        old_cf.unlink()
    _write_yaml(ds_surv / "contrasts" / "surv.yaml", cdoc)
    man_loaded, cdocs_loaded, errs = checker.load_dataset_docs(ds_surv, REPO_ROOT)
    assert errs == []

    base_samples = pd.DataFrame(
        {
            "sample_id": ["S1", "S2", "S3", "S4", "S5", "S6"],
            "replicate_unit_id": ["S1", "S2", "S3", "S4", "S5", "S6"],
            "treatment": ["rapamycin", "rapamycin", "rapamycin", "vehicle", "vehicle", "vehicle"],
            "time": [10.0, 20.0, 30.0, 15.0, 25.0, 35.0],
            "event": [1, 0, 1, 1, 1, 0],
        }
    )
    base_mat = pd.DataFrame(
        {
            "S1": [10.0, 1.0],
            "S2": [20.0, 0.0],
            "S3": [30.0, 1.0],
            "S4": [15.0, 1.0],
            "S5": [25.0, 1.0],
            "S6": [35.0, 0.0],
        },
        index=pd.Index(["time", "event"], name="feature_id"),
    )

    res_ok, _ = checker.check_dataset_tables(man_loaded, cdocs_loaded, base_samples, base_mat, session_reg)
    assert res_ok.passed, res_ok.hard_errors

    bad_s_time = base_samples.copy()
    bad_s_time.loc[0, "time"] = -3.0
    bad_m_time = base_mat.copy()
    bad_m_time.loc["time", "S1"] = -3.0
    _assert_tables_fail(man_loaded, cdocs_loaded, bad_s_time, bad_m_time, session_reg, ("invalid or negative time values",))

    bad_s_evt = base_samples.copy()
    bad_s_evt.loc[0, "event"] = 2
    bad_m_evt = base_mat.copy()
    bad_m_evt.loc["event", "S1"] = 2.0
    _assert_tables_fail(man_loaded, cdocs_loaded, bad_s_evt, bad_m_evt, session_reg, ("non-binary event values",))

    disagree_m = base_mat.copy()
    disagree_m.loc["time", "S1"] = 99.0
    _assert_tables_fail(man_loaded, cdocs_loaded, base_samples, disagree_m, session_reg, ("disagrees with matrix_df",))
