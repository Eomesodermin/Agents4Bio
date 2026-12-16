"""KAN-302: verify seeded declarative/Route-C strata static validity and empirical specificity activation."""

from __future__ import annotations

import csv
import hashlib
import shutil
import sqlite3
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import _common, checker, data_fetch, route_c  # noqa: E402
from a4b.compiler import DEFAULT_PLACEHOLDER_PRIOR, MIN_EMPIRICAL_PRIOR_CONTRASTS, compile_map  # noqa: E402
from a4b.data_fetch import InsecureSourceError  # noqa: E402
from a4b.registry import Registry  # noqa: E402

EXPECTED_STRATA: dict[tuple[str, str], tuple[str, ...]] = {
    ("OBI:0001271", "NCBITaxon:9606"): (
        "GSE254069",
        "GSE260619",
        "GSE302908",
        "GSE305720",
        "GSE325186",
        "GSE329964",
        "GSE334401",
        "GSE343164",
        "GSE347639",
    ),
    ("OBI:0001271", "NCBITaxon:10090"): (
        "GSE147607",
        "GSE229552",
        "GSE242817",
        "GSE253045",
        "GSE286554",
        "GSE310564",
        "GSE324754",
        "GSE331101",
    ),
    ("EFO:0002768", "NCBITaxon:9606"): (
        "GSE10961",
        "GSE12685",
        "GSE12972",
        "GSE13205",
        "GSE20571",
        "GSE7669",
        "GSE781",
    ),
}

ROUTE_C_DATASETS = frozenset({
    "GSE147607",
    "GSE253045",
    "GSE254069",
    "GSE260619",
    "GSE286554",
})

LEGACY_PARSER_DATASETS = frozenset({"GSE229549", "GSE229552", "GSE261899"})


def _all_dataset_dirs() -> list[Path]:
    return sorted(p for p in (REPO_ROOT / "datasets").iterdir() if p.is_dir())


@pytest.mark.parametrize("dataset_dir", _all_dataset_dirs(), ids=lambda p: p.name)
def test_all_committed_datasets_pass_static_check(dataset_dir: Path) -> None:
    """Every committed dataset under datasets/ must pass static schema and metadata checks."""
    res, _ = checker.check_dataset_dir(dataset_dir, repo_root=REPO_ROOT, static_only=True)
    assert res.passed, f"{dataset_dir.name} failed static check: {res.hard_errors}"
    assert not res.hard_errors, f"{dataset_dir.name} hard errors: {res.hard_errors}"


def test_seeded_strata_declarative_hygiene_and_independence() -> None:
    """All newly seeded datasets are declarative Route B or Route C with exact sample pins and >=6 per stratum."""
    observed_strata: dict[tuple[str, str], list[str]] = {}
    for ds_dir in _all_dataset_dirs():
        name = ds_dir.name
        manifest = yaml.safe_load((ds_dir / "manifest.yaml").read_text(encoding="utf-8"))
        modality = manifest.get("modality")
        taxon = manifest.get("taxon")
        contrasts = sorted((ds_dir / "contrasts").glob("*.yaml"))
        assert contrasts, f"{name} has no contrast files"

        if name not in LEGACY_PARSER_DATASETS:
            assert not (ds_dir / "parse.py").exists(), f"{name} must not ship legacy parse.py"
            for src in manifest.get("sources", []):
                assert "gemma.msl.ubc.ca" not in str(src.get("url") or ""), (
                    f"{name} must not depend on Gemma REST exports"
                )
            samples_path = ds_dir / "samples.tsv"
            assert samples_path.is_file(), f"{name} missing samples.tsv"
            raw_bytes = samples_path.read_bytes()
            sha = hashlib.sha256(raw_bytes).hexdigest()
            sample_sources = [
                s for s in manifest.get("sources", [])
                if s.get("local_name") == "samples.tsv"
            ]
            assert len(sample_sources) == 1, f"{name} missing samples.tsv source pin"
            assert sample_sources[0]["sha256"] == sha
            assert sample_sources[0]["bytes"] == len(raw_bytes)

            with samples_path.open("r", encoding="utf-8", newline="") as fh:
                sample_rows = list(csv.DictReader(fh, delimiter="\t"))
            for cfile in contrasts:
                cdoc = yaml.safe_load(cfile.read_text(encoding="utf-8"))
                assert cdoc.get("unit_of_replication") == manifest.get("unit_of_replication"), (
                    f"{cfile.name}: unit_of_replication mismatch with manifest"
                )
                gcol = cdoc["group_column"]
                col_vals = {str(r.get(gcol, "")) for r in sample_rows}
                assert str(cdoc["case_value"]) in col_vals, (
                    f"{cfile.name}: case_value {cdoc['case_value']!r} absent from samples.tsv[{gcol!r}]"
                )
                assert str(cdoc["reference_value"]) in col_vals, (
                    f"{cfile.name}: reference_value {cdoc['reference_value']!r} absent from samples.tsv[{gcol!r}]"
                )

            if name in ROUTE_C_DATASETS:
                assert "route_c" in manifest
                assert not (ds_dir / "dataset_spec.yaml").exists()
                route_c.validate_route_c_spec(
                    manifest["route_c"],
                    taxon=taxon,
                    dataset_sources=manifest.get("sources"),
                )
            else:
                assert manifest.get("dataset_spec") == "dataset_spec.yaml"
                assert (ds_dir / "dataset_spec.yaml").is_file()

        if modality and taxon:
            observed_strata.setdefault((str(modality), str(taxon)), []).append(name)

    for stratum, expected_ids in EXPECTED_STRATA.items():
        actual = sorted(observed_strata.get(stratum, []))
        for ds_id in expected_ids:
            assert ds_id in actual, f"Expected {ds_id} in stratum {stratum}, got {actual}"
        assert len(actual) >= max(MIN_EMPIRICAL_PRIOR_CONTRASTS + 1, len(expected_ids)), (
            f"Stratum {stratum} needs >= {len(expected_ids)} independent datasets, got {len(actual)}"
        )

        for ds_id in expected_ids:
            for cfile in sorted((REPO_ROOT / "datasets" / ds_id / "contrasts").glob("*.yaml")):
                cdoc = yaml.safe_load(cfile.read_text(encoding="utf-8"))
                assert cdoc.get("donor_pool_id") is None
                assert cdoc.get("shared_control_group_id") is None

    # Targeted regression checks for B1 (Gpr183 target), B2 (GSE253045 single region), and N2 (GSE286554 single condition)
    reg = Registry.load(REPO_ROOT)
    c_gpr = yaml.safe_load((REPO_ROOT / "datasets" / "GSE324754" / "contrasts" / "gpr183_ko_vs_wt_itreg.yaml").read_text(encoding="utf-8"))
    t_gpr = reg.get(str(c_gpr["variable"]["target"]))
    assert t_gpr is not None and t_gpr.get("name") == "Gpr183" and str(t_gpr.get("taxon")) == "NCBITaxon:10090"

    for ds_id, expected_units in (("GSE253045", 3), ("GSE286554", 3)):
        ds_dir = REPO_ROOT / "datasets" / ds_id
        cdoc = yaml.safe_load(next((ds_dir / "contrasts").glob("*.yaml")).read_text(encoding="utf-8"))
        with (ds_dir / "samples.tsv").open("r", encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh, delimiter="\t"))
        used = [r for r in rows if r.get(cdoc["group_column"]) in (cdoc["case_value"], cdoc["reference_value"])]
        assert len({r.get("batch") for r in used}) == 1
        assert all(
            len({r["replicate_unit_id"] for r in used if r[cdoc["group_column"]] == arm}) <= expected_units
            for arm in (cdoc["case_value"], cdoc["reference_value"])
        )


def test_seeded_strata_activate_empirical_specificity_in_compile_map(tmp_path: Path) -> None:
    """Compiling real committed datasets/ manifests+contrasts activates empirical_contrasts (other_groups >= 5)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "registry").symlink_to(REPO_ROOT / "registry", target_is_directory=True)
    (repo / "schema").symlink_to(REPO_ROOT / "schema", target_is_directory=True)
    (repo / "datasets").symlink_to(REPO_ROOT / "datasets", target_is_directory=True)

    vdir = tmp_path / "vectors"
    vdir.mkdir()

    for stratum_idx, (stratum, ds_ids) in enumerate(sorted(EXPECTED_STRATA.items())):
        shared_gene = f"SHARED_S{stratum_idx}"
        specific_gene = f"SPECIFIC_S{stratum_idx}"
        for idx, ds_id in enumerate(ds_ids):
            cfiles = sorted((REPO_ROOT / "datasets" / ds_id / "contrasts").glob("*.yaml"))
            cdoc = yaml.safe_load(cfiles[0].read_text(encoding="utf-8"))
            cid = str(cdoc["contrast_id"])
            rows = [
                {
                    "contrast_id": cid,
                    "model_id": "m1_replicate_adjusted",
                    "model_status": "estimable",
                    "feature_id": shared_gene,
                    "effect": np.float32(1.5),
                    "std_error": np.float32(0.25),
                    "p_value": np.float32(0.0005),
                    "q_value": np.float32(0.001),
                    "z_stat": np.float32(4.0),
                    "n_units_case": np.int32(4),
                    "n_units_ref": np.int32(4),
                    "measured": True,
                    "mapped": True,
                },
                {
                    "contrast_id": cid,
                    "model_id": "m1_replicate_adjusted",
                    "model_status": "estimable",
                    "feature_id": specific_gene,
                    "effect": np.float32(1.8 if idx == 0 else 0.05),
                    "std_error": np.float32(0.25),
                    "p_value": np.float32(0.0002 if idx == 0 else 0.8),
                    "q_value": np.float32(0.001 if idx == 0 else 0.85),
                    "z_stat": np.float32(4.5 if idx == 0 else 0.2),
                    "n_units_case": np.int32(4),
                    "n_units_ref": np.int32(4),
                    "measured": True,
                    "mapped": True,
                },
            ]
            pd.DataFrame(rows).to_parquet(vdir / f"{cid}.parquet")

    db_path = tmp_path / "map.sqlite"
    summary = compile_map(vdir, db_path, repo_root=repo)
    by_stratum = {
        (row["modality"], row["species"]): row
        for row in summary["specificity_strata"]
    }

    con = sqlite3.connect(db_path)
    try:
        for stratum_idx, (stratum, ds_ids) in enumerate(sorted(EXPECTED_STRATA.items())):
            st = by_stratum[stratum]
            assert st["n_independent_groups"] == len(ds_ids)
            assert st["n_valid_m1_contrasts"] == len(ds_ids)
            assert st["prior_source"] == "empirical_contrasts"
            assert st["is_placeholder"] is False

            mod, sp = stratum
            obs = pd.read_sql_query(
                """
                SELECT o.contrast_id, o.feature_id, o.q_value, o.prior_source, o.specificity_is_placeholder,
                       o.specificity_prior, o.specificity_score
                FROM observations o
                JOIN contrasts c ON c.contrast_id = o.contrast_id
                WHERE c.modality = ? AND c.species = ? AND o.model_id = 'm1_replicate_adjusted'
                """,
                con,
                params=(mod, sp),
            )
            assert not obs.empty
            assert set(obs["prior_source"]) == {"empirical_contrasts"}
            assert set(obs["specificity_is_placeholder"].astype(int)) == {0}

            shared_rows = obs[obs["feature_id"] == f"SHARED_S{stratum_idx}"]
            spec_rows = obs[(obs["feature_id"] == f"SPECIFIC_S{stratum_idx}") & (obs["q_value"] < 0.05) & (obs["specificity_score"].notna())]
            assert (shared_rows["specificity_prior"] > 0.9).all()
            assert (shared_rows["specificity_prior"] != DEFAULT_PLACEHOLDER_PRIOR).all()
            assert float(spec_rows.iloc[0]["specificity_score"]) > float(shared_rows.iloc[0]["specificity_score"])
    finally:
        con.close()


def test_static_checker_rejects_missing_arm_and_unit_mismatch(tmp_path: Path) -> None:
    """Exercise checker static arm and unit_of_replication validations directly (kills mp12/mp13)."""
    src_ds = REPO_ROOT / "datasets" / "GSE781"

    ds_arm = tmp_path / "GSE781_bad_arm"
    shutil.copytree(src_ds, ds_arm)
    cpath_arm = ds_arm / "contrasts" / "rcc_vs_normal_kidney.yaml"
    cdoc_arm = yaml.safe_load(cpath_arm.read_text(encoding="utf-8"))
    cdoc_arm["case_value"] = "rcc_tumour_absent"
    cpath_arm.write_text(yaml.safe_dump(cdoc_arm, sort_keys=False), encoding="utf-8")
    res_arm, _ = checker.check_dataset_dir(ds_arm, repo_root=REPO_ROOT, static_only=True)
    assert not res_arm.passed
    assert any("matches no sample in column" in err for err in res_arm.hard_errors), res_arm.hard_errors

    ds_unit = tmp_path / "GSE781_bad_unit"
    shutil.copytree(src_ds, ds_unit)
    cpath_unit = ds_unit / "contrasts" / "rcc_vs_normal_kidney.yaml"
    cdoc_unit = yaml.safe_load(cpath_unit.read_text(encoding="utf-8"))
    cdoc_unit["unit_of_replication"] = "animal"
    cpath_unit.write_text(yaml.safe_dump(cdoc_unit, sort_keys=False), encoding="utf-8")
    res_unit, _ = checker.check_dataset_dir(ds_unit, repo_root=REPO_ROOT, static_only=True)
    assert not res_unit.passed
    assert any("unit_of_replication" in err and "differs from manifest.yaml" in err for err in res_unit.hard_errors), (
        res_unit.hard_errors
    )


def test_route_b_remote_file_host_allowlist_and_license_data(tmp_path: Path) -> None:
    """Enforce Route B remote_file host allowlist (including NCBI-GEO licence pinning) and LICENSE-DATA.md coverage."""
    assert checker.ROUTE_B_ALLOWED_HOSTS_BY_LICENCE["ncbi-geo"] == frozenset(
        {"ftp.ncbi.nlm.nih.gov", "www.ncbi.nlm.nih.gov"}
    )
    for ok_url in (
        "https://ftp.ncbi.nlm.nih.gov/geo/series/GSEnnn/GSE781/matrix/GSE781-GPL96_series_matrix.txt.gz",
        "https://www.ncbi.nlm.nih.gov/geo/download/?type=rnaseq_counts&acc=GSE164073",
    ):
        assert checker.validate_route_b_remote_url(ok_url, licence="NCBI-GEO") == ok_url

    for bad_url in (
        "https://gemma.msl.ubc.ca/rest/v2/datasets/GSE781/data?filter=false",
        "https://evil.example/data.tsv.gz",
        "https://example.org/data.tsv.gz",
        "https://ncbi.nlm.nih.gov/geo/series/GSE781/matrix.txt.gz",
        "https://ftp.ncbi.nlm.nih.gov.evil.example/geo/matrix.txt.gz",
        "https://ftp.ncbi.nlm.nih.gov:8443/geo/matrix.txt.gz",
        "http://ftp.ncbi.nlm.nih.gov/geo/matrix.txt.gz",
    ):
        with pytest.raises(InsecureSourceError):
            checker.validate_route_b_remote_url(bad_url)

    with pytest.raises(InsecureSourceError, match="NCBI-GEO"):
        checker.validate_route_b_remote_url("https://zenodo.org/records/12345/files/data.tsv", licence="NCBI-GEO")

    ds_bad = tmp_path / "GSE781_bad_host"
    shutil.copytree(REPO_ROOT / "datasets" / "GSE781", ds_bad)
    man = yaml.safe_load((ds_bad / "manifest.yaml").read_text(encoding="utf-8"))
    man["sources"][1]["url"] = "https://gemma.msl.ubc.ca/rest/v2/datasets/GSE781/data?filter=false"
    (ds_bad / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")
    res_bad, _ = checker.check_dataset_dir(ds_bad, repo_root=REPO_ROOT, static_only=True)
    assert not res_bad.passed
    assert any("not allowlisted" in err for err in res_bad.hard_errors), res_bad.hard_errors

    lic_text = (REPO_ROOT / "LICENSE-DATA.md").read_text(encoding="utf-8")
    assert "NCBI Gene Expression Omnibus" in lic_text and "NCBI-GEO" in lic_text


def test_gse781_sex_metadata_and_generic_user_agent() -> None:
    """Verify GSE781 GEO Gender metadata is recorded cleanly and outbound User-Agent remains generic."""
    with (REPO_ROOT / "datasets" / "GSE781" / "samples.tsv").open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh, delimiter="\t"))
    assert len(rows) == 17
    assert {r["reported_sex"] for r in rows} == {"male", "female"}
    females = {r["sample_id"] for r in rows if r["reported_sex"] == "female"}
    assert females == {"GSM11805", "GSM11814", "GSM11823", "GSM11830", "GSM12105"}
    by_batch: dict[str, set[str]] = {}
    for r in rows:
        by_batch.setdefault(r["batch"], set()).add(r["reported_sex"])
    assert all(len(sexes) == 1 for sexes in by_batch.values())

    assert _common.USER_AGENT == "Python-urllib/3"
    assert data_fetch.USER_AGENT == "Python-urllib/3"
