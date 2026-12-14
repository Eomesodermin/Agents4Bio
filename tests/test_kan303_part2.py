"""KAN-303 Part 2: placeholder ranking separation (#31) and dataset-scoped group IDs (#36b)."""

from __future__ import annotations

from pathlib import Path
import shutil
import sqlite3
import sys

import numpy as np
import pandas as pd
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_DS = REPO_ROOT / "examples" / "datasets" / "GSE_DEMO_01"
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.checker import check_dataset_dir, check_dataset_tables, load_dataset_docs  # noqa: E402
from a4b.compiler import (  # noqa: E402
    DEFAULT_PLACEHOLDER_PRIOR,
    compile_map,
    render_question_view,
    sort_observations_by_specificity,
)
from a4b.models import run_dataset_models  # noqa: E402
from a4b.registry import Registry  # noqa: E402


def _make_repo(tmp_path: Path, *, seed_priors: dict[str, float] | None = None) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    if seed_priors is None:
        (repo / "registry").symlink_to(REPO_ROOT / "registry", target_is_directory=True)
    else:
        reg_dir = repo / "registry"
        shutil.copytree(REPO_ROOT / "registry", reg_dir, ignore=shutil.ignore_patterns("build"))
        seed_path = reg_dir / "seed_terms.yaml"
        doc = yaml.safe_load(seed_path.read_text(encoding="utf-8"))
        doc["specificity_priors"] = dict(seed_priors)
        doc["specificity_priors_metadata"] = {
            "is_placeholder": True,
            "status": "placeholder",
            "note": "Synthetic seed placeholder priors for test.",
        }
        seed_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    (repo / "schema").symlink_to(REPO_ROOT / "schema", target_is_directory=True)
    return repo


def _add_contrast(
    repo: Path,
    vdir: Path,
    *,
    dataset_id: str,
    contrast_id: str,
    rows: list[dict],
    modality: str = "OBI:0001271",
    species: str = "NCBITaxon:10090",
) -> None:
    ds_dir = repo / "datasets" / dataset_id
    c_dir = ds_dir / "contrasts"
    c_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = ds_dir / "manifest.yaml"
    if not manifest_path.exists():
        manifest_doc = {
            "schema_version": "0.1",
            "registry_version": "2026.12.ensembl-verified-v0.2",
            "dataset_id": dataset_id,
            "taxon": species,
            "modality": modality,
            "declared_scale": "log2_intensity",
            "unit_of_replication": "animal",
            "replicate_unit_evidence": "repository_metadata",
            "sources": [{"local_name": "data.tsv", "sha256": "0" * 64, "bytes": 10}],
            "parser": {"entrypoint": "parse.py:load_dataset"},
        }
        manifest_path.write_text(yaml.safe_dump(manifest_doc, sort_keys=False), encoding="utf-8")
    contrast_name = contrast_id.split(".", 1)[-1]
    contrast_doc = {
        "schema_version": "0.1",
        "contrast_id": contrast_id,
        "dataset_id": dataset_id,
        "question_title": f"Question for {contrast_id}",
        "variable": {"kind": "perturbation", "target": "T1"},
        "variable_type": "two_group",
        "group_column": "group",
        "case_value": "case",
        "reference_value": "ref",
        "unit_of_replication": "animal",
        "context": {"taxon": species},
    }
    (c_dir / f"{contrast_name}.yaml").write_text(yaml.safe_dump(contrast_doc, sort_keys=False), encoding="utf-8")
    pd.DataFrame(rows).to_parquet(vdir / f"{contrast_id}.parquet")


def _obs_row(contrast_id: str, feature_id: str, *, q_value: float, z_stat: float) -> dict:
    return {
        "contrast_id": contrast_id,
        "model_id": "m1_replicate_adjusted",
        "model_status": "estimable",
        "feature_id": feature_id,
        "effect": np.float32(1.5),
        "std_error": np.float32(0.25),
        "p_value": np.float32(q_value / 2.0),
        "q_value": np.float32(q_value),
        "z_stat": np.float32(z_stat),
        "n_units_case": np.int32(4),
        "n_units_ref": np.int32(4),
        "measured": True,
        "mapped": True,
    }


def test_measured_hits_outrank_unmeasured_placeholders_and_tags_explicitly(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, seed_priors={"SEED_UNMEASURED": 0.04})
    vdir = tmp_path / "vectors"
    vdir.mkdir()

    # 6 independent datasets: contrast 0 has 5 other contrasts.
    # MEASURED_RARE: 0/5 -> prior 0.0 (measured)
    # MEASURED_MODERATE: 1/5 -> prior 0.20 > 0.05 (measured, score ~2.80 < placeholder 5.20)
    # MEASURED_GENERIC: 2/5 -> prior 0.40 > 0.05 (measured, generic, score ~1.59)
    # UNMEASURED_FALLBACK: only in c0 -> prior 0.05 (unmeasured placeholder, score ~5.20)
    # SEED_UNMEASURED: only in c0 -> prior 0.04 (seed_placeholder, score ~5.59)
    # OVERRIDE_HIT: in all 6, overridden -> override (unmeasured_placeholder)
    for i in range(6):
        cid = f"DS_{i}.c"
        rows = [
            _obs_row(cid, "MEASURED_RARE", q_value=0.001 if i == 0 else 0.50, z_stat=4.0),
            _obs_row(cid, "MEASURED_MODERATE", q_value=0.001 if i in (0, 1) else 0.50, z_stat=4.0),
            _obs_row(cid, "MEASURED_GENERIC", q_value=0.001 if i in (0, 1, 2) else 0.50, z_stat=4.0),
            _obs_row(cid, "OVERRIDE_HIT", q_value=0.001 if i == 0 else 0.50, z_stat=4.0),
        ]
        if i == 0:
            rows.append(_obs_row(cid, "UNMEASURED_FALLBACK", q_value=0.001, z_stat=4.0))
            rows.append(_obs_row(cid, "SEED_UNMEASURED", q_value=0.001, z_stat=4.0))
        _add_contrast(repo, vdir, dataset_id=f"DS_{i}", contrast_id=cid, rows=rows)

    db_path = tmp_path / "ranked.sqlite"
    summary = compile_map(vdir, db_path, repo_root=repo, prior_overrides={"OVERRIDE_HIT": 0.02})
    assert summary["specificity_ranking"] == "measured_before_placeholder"
    assert summary["specificity_placeholder_prior"] == pytest.approx(DEFAULT_PLACEHOLDER_PRIOR)

    conn = sqlite3.connect(db_path)
    try:
        obs = pd.read_sql_query("SELECT * FROM observations", conn)
        strata = pd.read_sql_query("SELECT * FROM specificity_strata", conn)
    finally:
        conn.close()

    c0 = obs[obs["contrast_id"] == "DS_0.c"].set_index("feature_id")
    assert c0.loc["MEASURED_RARE", "specificity_tier"] == "measured"
    assert c0.loc["MEASURED_MODERATE", "specificity_tier"] == "measured"
    assert c0.loc["MEASURED_GENERIC", "specificity_tier"] == "measured"
    assert c0.loc["UNMEASURED_FALLBACK", "specificity_tier"] == "unmeasured_placeholder"
    assert c0.loc["SEED_UNMEASURED", "specificity_tier"] == "unmeasured_placeholder"
    assert c0.loc["OVERRIDE_HIT", "specificity_tier"] == "unmeasured_placeholder"

    # Raw numeric formula still gives unmeasured 0.05 a higher numeric score than measured 0.20,
    # so ranking separation is required to prevent inversion.
    assert c0.loc["UNMEASURED_FALLBACK", "specificity_score"] > c0.loc["MEASURED_MODERATE", "specificity_score"]

    # Two-tier ranking places every measured hit ahead of every unmeasured placeholder hit.
    c0_hits = obs[(obs["contrast_id"] == "DS_0.c") & (obs["q_value"] < 0.05)]
    ranked_ids = sort_observations_by_specificity(c0_hits)["feature_id"].tolist()
    assert ranked_ids[:3] == ["MEASURED_RARE", "MEASURED_MODERATE", "MEASURED_GENERIC"]
    assert set(ranked_ids[3:]) == {"SEED_UNMEASURED", "OVERRIDE_HIT", "UNMEASURED_FALLBACK"}

    # Check specificity_strata counts sum cleanly (6 OVERRIDE_HIT rows + 2 DS_0 placeholder rows = 8).
    assert int(strata.loc[0, "n_measured_observations"]) + int(strata.loc[0, "n_placeholder_observations"]) == int(
        strata.loc[0, "n_observations"]
    )
    assert int(strata.loc[0, "n_placeholder_observations"]) == 8

    # question_view separates measured hits before unmeasured placeholder hits and tags them explicitly.
    view = render_question_view(db_path)
    sec3 = view.split("3. MEASURED IN DATASET & ABSENT FROM EXTRACTED CLAIMS (FDR q < 0.05):")[1]
    assert "Measured empirical-prior hits (ranked first):" in sec3
    assert "Unmeasured placeholder-prior hits (unmeasured placeholder; ranked after measured hits):" in sec3
    assert sec3.index("MEASURED_MODERATE") < sec3.index("UNMEASURED_FALLBACK")
    assert sec3.index("MEASURED_GENERIC") < sec3.index("SEED_UNMEASURED")
    assert "PLACEHOLDER_PRIOR:placeholder; unmeasured placeholder" in sec3
    assert "PLACEHOLDER_PRIOR:seed_placeholder; unmeasured placeholder" in sec3
    assert "PLACEHOLDER_PRIOR:override; unmeasured placeholder" in sec3


def test_top_10_question_view_never_displaces_measured_hits_with_placeholders(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    vdir = tmp_path / "vectors"
    vdir.mkdir()

    # 10 measured hits with prior 0.20 (score ~2.80) in DS_0..DS_5 + 2 unmeasured placeholders in DS_0 (score ~5.20).
    for i in range(6):
        cid = f"DS_TOP_{i}.c"
        rows = [
            _obs_row(cid, f"MEAS_{j:02d}", q_value=0.001 if i in (0, 1) else 0.50, z_stat=4.0)
            for j in range(10)
        ]
        if i == 0:
            rows.append(_obs_row(cid, "UNMEAS_HIGH_Z_1", q_value=0.001, z_stat=6.0))
            rows.append(_obs_row(cid, "UNMEAS_HIGH_Z_2", q_value=0.001, z_stat=6.0))
        _add_contrast(repo, vdir, dataset_id=f"DS_TOP_{i}", contrast_id=cid, rows=rows)

    db_path = tmp_path / "top10.sqlite"
    compile_map(vdir, db_path, repo_root=repo)
    view = render_question_view(db_path)
    sec3 = view.split("3. MEASURED IN DATASET & ABSENT FROM EXTRACTED CLAIMS (FDR q < 0.05):")[1]
    for j in range(10):
        assert f"MEAS_{j:02d}" in sec3
    assert "UNMEAS_HIGH_Z_1" not in sec3
    assert "UNMEAS_HIGH_Z_2" not in sec3
    assert "PLACEHOLDER_PRIOR" not in sec3
    assert "2 unmeasured-placeholder q < 0.05 hits ranked below top 10" in sec3

    # Legacy SQLite DB missing specificity_is_placeholder still ranks empirical before placeholder.
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("ALTER TABLE observations DROP COLUMN specificity_is_placeholder")
        conn.execute("ALTER TABLE observations DROP COLUMN specificity_tier")
        conn.commit()
    finally:
        conn.close()
    legacy_view = render_question_view(db_path)
    assert "MEAS_00" in legacy_view and "UNMEAS_HIGH_Z_1" not in legacy_view


def _clone_demo_dataset(tmp_path: Path, dataset_id: str, contrast_overrides: dict) -> Path:
    ds_dir = tmp_path / dataset_id
    shutil.copytree(DEMO_DS, ds_dir)
    man = yaml.safe_load((ds_dir / "manifest.yaml").read_text(encoding="utf-8"))
    man["dataset_id"] = dataset_id
    (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")

    c_dir = ds_dir / "contrasts"
    cdoc = yaml.safe_load((c_dir / "rapa_vs_veh_liver.yaml").read_text(encoding="utf-8"))
    cdoc["dataset_id"] = dataset_id
    cdoc["contrast_id"] = f"{dataset_id}.rapa_vs_veh_liver"
    cdoc["donor_pool_id"] = f"{dataset_id}_mouse_cohort_1"
    cdoc["shared_control_group_id"] = f"{dataset_id}_vehicle_liver"
    cdoc.update(contrast_overrides)
    (c_dir / "rapa_vs_veh_liver.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    return ds_dir


def test_group_ids_require_dataset_prefix_unless_cross_dataset_link_declared(tmp_path: Path) -> None:
    # Existing committed datasets pass load_dataset_docs cleanly.
    for existing_ds in (DEMO_DS, REPO_ROOT / "datasets" / "GSE229552"):
        _, _, errs = load_dataset_docs(existing_ds, REPO_ROOT)
        assert not errs, f"{existing_ds} failed: {errs}"

    # Valid separators (: _ .) and null values pass.
    for ds_id, (pool_id, ctrl_id) in (
        ("DS_OK_0", (None, None)),
        ("DS_OK_1", ("DS_OK_1:cohort1", "DS_OK_1:ctrl1")),
        ("DS_OK_2", ("DS_OK_2_cohort1", "DS_OK_2_ctrl1")),
        ("DS_OK_3", ("DS_OK_3.cohort1", "DS_OK_3.ctrl1")),
    ):
        ds = _clone_demo_dataset(tmp_path, ds_id, {"donor_pool_id": pool_id, "shared_control_group_id": ctrl_id})
        _, _, errs = load_dataset_docs(ds, REPO_ROOT)
        assert not errs, f"{ds_id} unexpected errors: {errs}"
        res, _ = check_dataset_dir(ds, repo_root=REPO_ROOT, execute_untrusted=False)
        assert res.passed, res.hard_errors

    # Unprefixed, foreign-prefixed, empty-suffix, blank, or whitespace-padded group IDs fail loudly.
    demo_res, demo_tables = check_dataset_dir(DEMO_DS, repo_root=REPO_ROOT, execute_untrusted=True)
    assert demo_res.passed and demo_tables is not None
    samples, counts = demo_tables
    reg = Registry.load(REPO_ROOT)

    bad_cases = [
        {"donor_pool_id": "cohort_1"},
        {"shared_control_group_id": "control"},
        {"donor_pool_id": "OTHER_DS_cohort_1"},
        {"shared_control_group_id": "DS_BAD_3"},
        {"donor_pool_id": "DS_BAD_4_"},
        {"shared_control_group_id": "   "},
        {"donor_pool_id": " DS_BAD_6_cohort_1"},
    ]
    for idx, overrides in enumerate(bad_cases):
        ds_id = f"DS_BAD_{idx}"
        ds = _clone_demo_dataset(tmp_path, ds_id, overrides)
        man, cdocs, errs = load_dataset_docs(ds, REPO_ROOT)
        assert errs, f"{ds_id} with {overrides} unexpectedly passed"
        res, _ = check_dataset_dir(ds, repo_root=REPO_ROOT, execute_untrusted=False)
        assert not res.passed

        # Direct check_dataset_tables also rejects unprefixed group IDs.
        tbl_res, _ = check_dataset_tables(man, cdocs, samples, counts, reg)
        assert not tbl_res.passed

    # run_dataset_models enforces the same gate.
    ds_model_fail = _clone_demo_dataset(tmp_path, "DS_MODEL_FAIL", {"shared_control_group_id": "shared_ctrl"})
    with pytest.raises(ValueError, match="shared_control_group_id"):
        run_dataset_models(ds_model_fail, tmp_path / "out_fail", repo_root=REPO_ROOT, execute_untrusted=True)

    # Explicit cross_dataset_links allows sharing another dataset's prefixed ID.
    ds_linked = _clone_demo_dataset(
        tmp_path,
        "DS_LINKED",
        {
            "donor_pool_id": "GSE_OTHER:cohort_shared",
            "cross_dataset_links": {
                "donor_pool_id": {
                    "linked_dataset_id": "GSE_OTHER",
                    "reason": "Follow-up assay on the same mouse cohort as GSE_OTHER",
                }
            },
        },
    )
    _, _, linked_errs = load_dataset_docs(ds_linked, REPO_ROOT)
    assert not linked_errs, linked_errs
    linked_res, _ = check_dataset_dir(ds_linked, repo_root=REPO_ROOT, execute_untrusted=True)
    assert linked_res.passed, linked_res.hard_errors

    # Invalid cross_dataset_links fail loudly.
    bad_link_cases = [
        # null field with cross_dataset_links
        {
            "donor_pool_id": None,
            "cross_dataset_links": {
                "donor_pool_id": {"linked_dataset_id": "GSE_OTHER", "reason": "shared"},
            },
        },
        # self-link
        {
            "donor_pool_id": "DS_BADLINK_1_cohort",
            "cross_dataset_links": {
                "donor_pool_id": {"linked_dataset_id": "DS_BADLINK_1", "reason": "self"},
            },
        },
        # ID does not start with declared linked_dataset_id prefix
        {
            "donor_pool_id": "GSE_WRONG_cohort",
            "cross_dataset_links": {
                "donor_pool_id": {"linked_dataset_id": "GSE_OTHER", "reason": "mismatch"},
            },
        },
        # missing reason (schema failure)
        {
            "donor_pool_id": "GSE_OTHER_cohort",
            "cross_dataset_links": {
                "donor_pool_id": {"linked_dataset_id": "GSE_OTHER"},
            },
        },
    ]
    for idx, overrides in enumerate(bad_link_cases):
        ds_id = f"DS_BADLINK_{idx}"
        ds = _clone_demo_dataset(tmp_path, ds_id, overrides)
        _, _, errs = load_dataset_docs(ds, REPO_ROOT)
        assert errs, f"{ds_id} with {overrides} unexpectedly passed"


def test_group_id_prefix_check_skips_only_on_datasets_folder_mismatch(tmp_path: Path) -> None:
    # Under datasets/<folder>, a dataset_id mismatch reports only the folder error without secondary prefix noise.
    ds_mismatch = _clone_demo_dataset(
        tmp_path / "datasets",
        "FOLDER_ID",
        {"donor_pool_id": "unprefixed_pool", "shared_control_group_id": "FOLDER_ID_ctrl"},
    )
    man = yaml.safe_load((ds_mismatch / "manifest.yaml").read_text(encoding="utf-8"))
    man["dataset_id"] = "OTHER_ID"
    (ds_mismatch / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")
    cf = ds_mismatch / "contrasts" / "rapa_vs_veh_liver.yaml"
    cdoc = yaml.safe_load(cf.read_text(encoding="utf-8"))
    cdoc["dataset_id"] = "OTHER_ID"
    cdoc["contrast_id"] = "OTHER_ID.rapa_vs_veh_liver"
    cf.write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")

    res_mismatch, _ = check_dataset_dir(ds_mismatch, repo_root=REPO_ROOT, execute_untrusted=False)
    assert not res_mismatch.passed
    assert res_mismatch.hard_errors == [
        "manifest.yaml dataset_id 'OTHER_ID' differs from its folder name 'FOLDER_ID'"
    ]

    # When datasets/<folder> matches dataset_id, the prefix check still fires loudly.
    ds_match = _clone_demo_dataset(
        tmp_path / "datasets_match" / "datasets",
        "MATCH_ID",
        {"donor_pool_id": "unprefixed_pool"},
    )
    res_match, _ = check_dataset_dir(ds_match, repo_root=REPO_ROOT, execute_untrusted=False)
    assert not res_match.passed
    assert any("donor_pool_id" in err and "MATCH_ID" in err for err in res_match.hard_errors)

    # Outside datasets/, a folder-vs-dataset_id difference does not suppress the prefix check.
    ds_outside = _clone_demo_dataset(
        tmp_path / "other",
        "OUTSIDE_DIR",
        {"donor_pool_id": "OUTSIDE_DIR_pool"},
    )
    man_out = yaml.safe_load((ds_outside / "manifest.yaml").read_text(encoding="utf-8"))
    man_out["dataset_id"] = "ACTUAL_ID"
    (ds_outside / "manifest.yaml").write_text(yaml.safe_dump(man_out, sort_keys=False), encoding="utf-8")
    cf_out = ds_outside / "contrasts" / "rapa_vs_veh_liver.yaml"
    cdoc_out = yaml.safe_load(cf_out.read_text(encoding="utf-8"))
    cdoc_out["dataset_id"] = "ACTUAL_ID"
    cdoc_out["contrast_id"] = "ACTUAL_ID.rapa_vs_veh_liver"
    cf_out.write_text(yaml.safe_dump(cdoc_out, sort_keys=False), encoding="utf-8")

    res_outside, _ = check_dataset_dir(ds_outside, repo_root=REPO_ROOT, execute_untrusted=False)
    assert not res_outside.passed
    assert any("donor_pool_id" in err and "ACTUAL_ID" in err for err in res_outside.hard_errors)
