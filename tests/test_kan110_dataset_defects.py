"""KAN-110: manifest defects schema/checker, DATASET_DEFECT relay outcome, and GSE261899 z-reconstruction."""

from __future__ import annotations

import copy
import gzip
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any

from jsonschema import Draft202012Validator
import numpy as np
import pandas as pd
import pytest
from scipy import stats
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from a4b.checker import check_dataset_dir, check_dataset_tables  # noqa: E402
from a4b.models import run_dataset_models  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.relay import (  # noqa: E402
    CREDITED_HANDBACK_OUTCOMES,
    DATASET_DEFECT_OUTCOME,
    check_relay_note,
    format_handback_summary,
    is_credited_handback_outcome,
    summarize_relay_handbacks,
)
from a4b.schema_validator import load_and_validate  # noqa: E402

MANIFEST_SCHEMA_PATH = REPO_ROOT / "schema" / "v0.1" / "dataset_manifest.schema.json"
RELAY_SCHEMA_PATH = REPO_ROOT / "schema" / "v0.1" / "relay_note.schema.json"
DEMO_DS = REPO_ROOT / "examples" / "datasets" / "GSE_DEMO_01"
GSE261899_DIR = REPO_ROOT / "datasets" / "GSE261899"
GSE261899_SHA256 = "5638b61283b69d23ccb751e9f566e98f2f3715196f5a966c84ab09d0040bed99"
GSE261899_BYTES = 1529974


def _base_manifest() -> dict[str, Any]:
    return yaml.safe_load((DEMO_DS / "manifest.yaml").read_text(encoding="utf-8"))


def _copy_demo_with_defects(tmp_path: Path, defects: list[dict[str, Any]]) -> Path:
    ds = tmp_path / "GSE_DEF_01"
    shutil.copytree(DEMO_DS, ds)
    man = yaml.safe_load((ds / "manifest.yaml").read_text(encoding="utf-8"))
    man["dataset_id"] = "GSE_DEF_01"
    man["defects"] = defects
    (ds / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")

    cfile = ds / "contrasts" / "rapa_vs_veh_liver.yaml"
    cdoc = yaml.safe_load(cfile.read_text(encoding="utf-8"))
    cdoc["dataset_id"] = "GSE_DEF_01"
    cdoc["contrast_id"] = "GSE_DEF_01.rapa_vs_veh_liver"
    cdoc["donor_pool_id"] = "GSE_DEF_01_mouse_cohort_1"
    cdoc["shared_control_group_id"] = "GSE_DEF_01_vehicle_liver"
    cfile.write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    return ds


def test_manifest_defects_schema_and_checker_validation(tmp_path: Path) -> None:
    schema = json.loads(MANIFEST_SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)

    # Backward compatibility: manifests without defects remain valid.
    base = _base_manifest()
    assert "defects" not in base
    assert list(validator.iter_errors(base)) == []
    assert load_and_validate(base, "dataset_manifest.schema.json", REPO_ROOT) == []

    # Valid defects across all three handling modes.
    valid_defects = [
        {
            "kind": "spreadsheet_date_mangling",
            "columns": ["EtOH|z", "treatmentAct|z"],
            "affected_cells": 10,
            "affected_features": 8,
            "evidence": "Verified via check_gse261899_date_cells.py against norm.isf(wald_p / 2).",
            "handling": "reconstructed",
            "reconstruction": {
                "target_columns": ["EtOH|z", "treatmentAct|z"],
                "method": "wald_p_two_sided_normal_isf_signed_by_beta",
                "value_status_label": "reconstructed",
                "cells_reconstructed": 9,
                "unrecoverable_action": "excluded",
                "note": "1 cell unrecoverable because beta is damaged.",
            },
        },
        {
            "kind": "comma_decimal",
            "columns": ["treatmentCAP|wald-p-value"],
            "affected_cells": 1,
            "evidence": "Decimal comma '3,00E-07' matches intact z=-5.1234.",
            "handling": "reconstructed",
            "reconstruction": {
                "target_column": "treatmentCAP|wald-p-value",
                "method": "european_comma_decimal_to_dot_float",
                "value_status_label": "reconstructed",
                "cells_reconstructed": 1,
            },
        },
        {
            "kind": "spreadsheet_date_mangling",
            "columns": ["treatmentAct|beta"],
            "affected_cells": 1,
            "evidence": "Cell holds '17-Jan' with no intact beta source.",
            "handling": "excluded",
        },
        {
            "kind": "mixed_encoding",
            "columns": ["EtOH|z"],
            "affected_cells": 2,
            "evidence": "Latin-1 byte 0xe8 in German month name.",
            "handling": "kept_present_only",
        },
    ]
    valid_doc = {**base, "defects": valid_defects}
    assert list(validator.iter_errors(valid_doc)) == []
    assert load_and_validate(valid_doc, "dataset_manifest.schema.json", REPO_ROOT) == []

    # Invalid schema cases fail loudly.
    bad_schema_cases: list[list[dict[str, Any]]] = [
        # handling=reconstructed missing reconstruction
        [
            {
                "kind": "spreadsheet_date_mangling",
                "columns": ["EtOH|z"],
                "affected_cells": 1,
                "evidence": "Date text.",
                "handling": "reconstructed",
            }
        ],
        # value_status_label != "reconstructed"
        [
            {
                "kind": "spreadsheet_date_mangling",
                "columns": ["EtOH|z"],
                "affected_cells": 1,
                "evidence": "Date text.",
                "handling": "reconstructed",
                "reconstruction": {
                    "target_column": "EtOH|z",
                    "method": "wald_p_isf",
                    "value_status_label": "repaired",
                    "cells_reconstructed": 1,
                },
            }
        ],
        # affected_cells <= 0
        [
            {
                "kind": "corrupted_values",
                "columns": ["EtOH|z"],
                "affected_cells": 0,
                "evidence": "Bad.",
                "handling": "excluded",
            }
        ],
        # empty columns
        [
            {
                "kind": "corrupted_values",
                "columns": [],
                "affected_cells": 1,
                "evidence": "Bad.",
                "handling": "excluded",
            }
        ],
        # empty evidence
        [
            {
                "kind": "corrupted_values",
                "columns": ["EtOH|z"],
                "affected_cells": 1,
                "evidence": "",
                "handling": "excluded",
            }
        ],
        # unknown extra property on defect
        [
            {
                "kind": "other",
                "columns": ["EtOH|z"],
                "affected_cells": 1,
                "evidence": "Bad.",
                "handling": "excluded",
                "unexpected": True,
            }
        ],
    ]
    for bad_defects in bad_schema_cases:
        bad_doc = {**base, "defects": bad_defects}
        assert list(validator.iter_errors(bad_doc)) != [], bad_defects
        assert load_and_validate(bad_doc, "dataset_manifest.schema.json", REPO_ROOT) != [], bad_defects

    # Checker semantic invariants fail loudly (cells_reconstructed > affected_cells, blank evidence, etc.).
    over_reconstructed = copy.deepcopy(valid_defects[:1])
    over_reconstructed[0]["reconstruction"]["cells_reconstructed"] = 11
    ds_over = _copy_demo_with_defects(tmp_path / "over", over_reconstructed)
    res_over, _ = check_dataset_dir(ds_over, repo_root=REPO_ROOT, static_only=True)
    assert not res_over.passed
    assert any("exceeds affected_cells" in e for e in res_over.hard_errors), res_over.hard_errors

    bad_target = copy.deepcopy(valid_defects[:1])
    bad_target[0]["reconstruction"]["target_columns"] = ["UNLISTED_COL"]
    ds_target = _copy_demo_with_defects(tmp_path / "bad_target", bad_target)
    res_target, _ = check_dataset_dir(ds_target, repo_root=REPO_ROOT, static_only=True)
    assert not res_target.passed
    assert any("not listed in defect.columns" in e for e in res_target.hard_errors), res_target.hard_errors

    extra_rec = [
        {
            "kind": "other",
            "columns": ["EtOH|z"],
            "affected_cells": 1,
            "evidence": "Excluded.",
            "handling": "excluded",
            "reconstruction": {
                "target_column": "EtOH|z",
                "method": "none",
                "value_status_label": "reconstructed",
                "cells_reconstructed": 1,
            },
        }
    ]
    ds_extra_rec = _copy_demo_with_defects(tmp_path / "extra_rec", extra_rec)
    res_extra_rec, _ = check_dataset_dir(ds_extra_rec, repo_root=REPO_ROOT, static_only=True)
    assert not res_extra_rec.passed
    assert any("only allowed when handling='reconstructed'" in e for e in res_extra_rec.hard_errors), res_extra_rec.hard_errors

    dup_col = copy.deepcopy(valid_defects[:1])
    dup_col[0]["columns"] = ["EtOH|z", "EtOH|z"]
    ds_dup_col = _copy_demo_with_defects(tmp_path / "dup_col", dup_col)
    res_dup_col, _ = check_dataset_dir(ds_dup_col, repo_root=REPO_ROOT, static_only=True)
    assert not res_dup_col.passed
    assert any("duplicate column" in e for e in res_dup_col.hard_errors), res_dup_col.hard_errors

    blank_ev = copy.deepcopy(valid_defects[:1])
    blank_ev[0]["evidence"] = "   "
    ds_blank_ev = _copy_demo_with_defects(tmp_path / "blank_ev", blank_ev)
    res_blank_ev, _ = check_dataset_dir(ds_blank_ev, repo_root=REPO_ROOT, static_only=True)
    assert not res_blank_ev.passed
    assert any("evidence: must be a non-empty string" in e for e in res_blank_ev.hard_errors), res_blank_ev.hard_errors

    # Duplicate YAML keys inside defects are refused by StrictBoundedSafeLoader.
    ds_dup = _copy_demo_with_defects(tmp_path / "dup", valid_defects[:1])
    man_text = (ds_dup / "manifest.yaml").read_text(encoding="utf-8")
    (ds_dup / "manifest.yaml").write_text(
        man_text.replace("  handling: reconstructed\n", "  handling: reconstructed\n  handling: excluded\n", 1),
        encoding="utf-8",
    )
    res_dup, _ = check_dataset_dir(ds_dup, repo_root=REPO_ROOT, static_only=True)
    assert not res_dup.passed
    assert any("duplicate key" in e and "handling" in e for e in res_dup.hard_errors), res_dup.hard_errors

    # Valid defects surface cleanly in CheckResult (static + executed) AND receipt.json without breaking receipt.schema.json.
    ds_ok = _copy_demo_with_defects(tmp_path / "ok", valid_defects)
    res_static, _ = check_dataset_dir(ds_ok, repo_root=REPO_ROOT, static_only=True)
    assert res_static.passed, res_static.hard_errors
    assert res_static.info["n_defects"] == 4
    assert len(res_static.info["defects"]) == 4
    assert res_static.info["defects"][0]["reconstruction"]["cells_reconstructed"] == 9
    assert any("dataset_defect[0]: spreadsheet_date_mangling" in f for f in res_static.soft_flags)

    res_exec, _ = check_dataset_dir(ds_ok, repo_root=REPO_ROOT, execute_untrusted=True)
    assert res_exec.passed, res_exec.hard_errors
    assert res_exec.info["n_defects"] == 4
    assert len(res_exec.info["defects"]) == 4
    assert res_exec.info["defects"][0]["reconstruction"]["value_status_label"] == "reconstructed"
    assert any("value_status_label=reconstructed" in f for f in res_exec.soft_flags)

    out_dir = tmp_path / "vectors"
    receipt = run_dataset_models(ds_ok, out_dir=out_dir, repo_root=REPO_ROOT, execute_untrusted=True)
    assert load_and_validate(receipt, "receipt.schema.json", REPO_ROOT) == []
    assert receipt["info"]["n_defects"] == 4
    assert len(receipt["info"]["defects"]) == 4
    assert receipt["info"]["defects"][0]["reconstruction"]["method"] == "wald_p_two_sided_normal_isf_signed_by_beta"
    assert any("dataset_defect[0]:" in f for f in receipt["soft_flags"])


def test_relay_dataset_defect_outcome_and_handback_summary(tmp_path: Path) -> None:
    schema = json.loads(RELAY_SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    assert DATASET_DEFECT_OUTCOME in schema["properties"]["outcome"]["enum"]
    assert DATASET_DEFECT_OUTCOME in CREDITED_HANDBACK_OUTCOMES
    assert is_credited_handback_outcome(DATASET_DEFECT_OUTCOME) is True
    assert is_credited_handback_outcome("DATA_NOT_DEPOSITED") is True
    assert is_credited_handback_outcome("COLLINEAR_BATCH") is True
    assert is_credited_handback_outcome("COMPLETED") is False

    valid_note = {
        "timestamp": "2026-12-13T00:00:00Z",
        "contributor": "harlan",
        "stage": "ADAPTER_RUN",
        "outcome": DATASET_DEFECT_OUTCOME,
        "verified_facts": {
            "dataset_id": "GSE261899",
            "defect_kind": "spreadsheet_date_mangling",
            "affected_cells": 1146,
        },
        "short_diagnostic": "1,146 Excel date-mangled z cells and 1 damaged beta cell in GSE261899 MAGeCK-MLE table.",
    }
    validator = Draft202012Validator(schema)
    assert list(validator.iter_errors(valid_note)) == []
    assert check_relay_note(valid_note, repo_root=REPO_ROOT) == []

    # Missing or blank short_diagnostic fails loudly.
    no_diag = dict(valid_note)
    del no_diag["short_diagnostic"]
    assert list(validator.iter_errors(no_diag)) != []
    assert check_relay_note(no_diag, repo_root=REPO_ROOT)

    blank_diag = {**valid_note, "short_diagnostic": "   "}
    assert check_relay_note(blank_diag, repo_root=REPO_ROOT)

    empty_vf = {**valid_note, "verified_facts": {}}
    assert check_relay_note(empty_vf, repo_root=REPO_ROOT)

    papers_root = tmp_path / "papers"
    rpath = papers_root / "PMC1276" / "PMC12769673" / "relay.jsonl"
    rpath.parent.mkdir(parents=True, exist_ok=True)
    rpath.write_text(json.dumps(valid_note) + "\n", encoding="utf-8")

    summary = summarize_relay_handbacks(papers_root, repo_root=REPO_ROOT)
    assert summary["n_relay_files"] == 1
    assert summary["n_notes"] == 1
    assert summary["n_defect_notes"] == 1
    assert summary["n_defect_papers"] == 1
    assert summary["n_blocked_papers"] == 0
    rendered = format_handback_summary(summary)
    assert "DATASET_DEFECT" in rendered
    assert "1 notes across 1 papers" in rendered


def test_gse261899_static_and_synthetic_defect_repair_end_to_end(tmp_path: Path) -> None:
    # 1. Shipped datasets/GSE261899 passes static checks cleanly (manifest, defects, tools_used, AST, contrasts).
    res_static, loaded = check_dataset_dir(GSE261899_DIR, repo_root=REPO_ROOT, static_only=True)
    assert res_static.passed, res_static.hard_errors
    assert loaded is None
    assert res_static.info["n_defects"] == 3
    assert not any("tools_used_version_mismatch" in f for f in res_static.soft_flags), res_static.soft_flags
    assert not any("AST_HYGIENE" in e or "ADAPTER_INPUT" in e for e in res_static.hard_errors)

    man = yaml.safe_load((GSE261899_DIR / "manifest.yaml").read_text(encoding="utf-8"))
    assert man["sources"][0]["sha256"] == GSE261899_SHA256
    assert man["sources"][0]["bytes"] == GSE261899_BYTES
    assert man["defects"][0]["affected_cells"] == 1146
    assert man["defects"][0]["reconstruction"]["cells_reconstructed"] == 1145
    assert man["defects"][0]["reconstruction"]["value_status_label"] == "reconstructed"

    # 2. Deterministic synthetic mini-table mimicking all GSE261899 defects:
    #    - ATP6AP1: all intact
    #    - ATP6AP2: treatmentAct|z date-mangled 'Jan-71' -> reconstructed from wald_p and positive beta
    #    - ATP6V1C1: treatmentAct|z latin-1 'Mèrz 17' (0xe8) -> reconstructed from wald_p and positive beta
    #    - FBXL12: treatmentCAP|wald-p-value '"3,00E-07"' comma decimal -> parsed to 3e-7
    #    - TSC2: treatmentAct|beta '17-Jan' and treatmentAct|z 'Mèrz 17' -> both excluded cleanly as NaN
    #    - MIA2 & CTAGE5: shared Ensembl ID disambiguated as UNRESOLVED:<symbol> without dropping rows
    header = [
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
    rows = [
        ["ATP6AP1", "4", "-0.87092", "-6.8461", "0", "0", "7.59E-12", "1e-10", "0.25264", "2.0318", "0.01", "0.02", "0.042176", "0.08", "-0.30187", "-2.4", "0.01", "0.02", "0.016396", "0.05", "-0.28161", "-2.2375", "0.01", "0.02", "0.025254", "0.06"],
        ["ATP6AP2", "4", "-0.58015", "-5.3522", "0", "0", "8.69E-08", "1e-06", "0.17463", "Jan-71", "0.05", "0.1", "0.10371", "0.2", "-0.16129", "-1.4959", "0.1", "0.2", "0.13468", "0.3", "-0.10011", "-0.92871", "0.2", "0.3", "0.35304", "0.5"],
        ["ATP6V1C1", "4", "-0.69825", "-6.9389", "0", "0", "3.95E-12", "1e-10", "0.13145", "Mèrz 17", "0.05", "0.1", "0.18845", "0.3", "-0.3083", "-3.0726", "0.001", "0.01", "0.0021219", "0.02", "-0.28008", "-2.7892", "0.002", "0.01", "0.0052842", "0.03"],
        ["FBXL12", "4", "-0.74577", "-6.7087", "0", "0", "1.96E-11", "1e-09", "-0.4554", "-4.0936", "0", "0", "4.25E-05", "0.0005", "-0.56965", "-5.1234", "0", "0", '"3,00E-07"', "1.25E-05", "-0.47262", "-4.2473", "0", "0", "2.16E-05", "0.0003"],
        ["TSC2", "4", "0.89572", "Feb-64", "0", "0", "0.014429", "0.03", "17-Jan", "Mèrz 17", "0", "0", "0.00017564", "0.001", "0.80694", "11-Feb", "0", "0", "0.027731", "0.07", "0.63921", "9-Jan", "0", "0", "0.081699", "0.16"],
        ["MIA2", "4", "-0.20", "-1.10", "0.1", "0.2", "0.27133", "0.4", "0.15", "Jan-22", "0.2", "0.3", "0.35757", "0.5", "-0.10", "-0.55", "0.3", "0.4", "0.58232", "0.7", "0.05", "0.28", "0.4", "0.5", "0.77948", "0.8"],
        ["CTAGE5", "4", "-0.10", "-0.50", "0.3", "0.4", "0.61708", "0.7", "0.12", "0.60", "0.3", "0.4", "0.54851", "0.6", "-0.08", "-0.40", "0.4", "0.5", "0.68916", "0.8", "0.04", "0.20", "0.5", "0.6", "0.84148", "0.9"],
    ]
    tsv_bytes = ("\n".join(["\t".join(header), *["\t".join(r) for r in rows]]) + "\n").encode("latin-1")

    ds_copy = tmp_path / "datasets" / "GSE261899"
    shutil.copytree(GSE261899_DIR, ds_copy)
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    gz_path = raw_dir / "mle_gene_summary.txt.gz"
    gz_path.write_bytes(gzip.compress(tsv_bytes))
    gz_bytes = gz_path.read_bytes()

    man_copy = yaml.safe_load((ds_copy / "manifest.yaml").read_text(encoding="utf-8"))
    man_copy["sources"][0]["sha256"] = hashlib.sha256(gz_bytes).hexdigest()
    man_copy["sources"][0]["bytes"] = len(gz_bytes)
    (ds_copy / "manifest.yaml").write_text(yaml.safe_dump(man_copy, sort_keys=False), encoding="utf-8")

    res_exec, tables = check_dataset_dir(ds_copy, input_dir=raw_dir, repo_root=REPO_ROOT, execute_untrusted=True)
    assert res_exec.passed, res_exec.hard_errors
    assert tables is not None
    samples_df, matrix_df = tables
    assert list(samples_df["sample_id"]) == ["EtOH", "treatmentAct", "treatmentCAP", "treatmentACTCa"]
    assert res_exec.info["n_features"] == 7
    assert res_exec.info["n_contrasts"] == 4
    assert res_exec.info["n_defects"] == 3

    # Verify reconstructed z values, status labels, comma-decimal p-value, and TSC2 exclusion.
    assert matrix_df.loc["ENSG00000071553", "value_status"] == "intact"  # ATP6AP1
    assert matrix_df.loc["ENSG00000182220", "treatmentAct|z_status"] == "reconstructed"  # ATP6AP2
    assert matrix_df.loc["ENSG00000182220", "value_status"] == "reconstructed"
    assert float(matrix_df.loc["ENSG00000182220", "treatmentAct"]) == pytest.approx(float(stats.norm.isf(0.10371 / 2.0)))

    assert matrix_df.loc["ENSG00000155097", "treatmentAct|z_status"] == "reconstructed"  # ATP6V1C1
    assert float(matrix_df.loc["ENSG00000155097", "treatmentAct"]) == pytest.approx(float(stats.norm.isf(0.18845 / 2.0)))

    assert matrix_df.loc["ENSG00000127452", "treatmentCAP|wald_p_status"] == "reconstructed"  # FBXL12
    assert float(matrix_df.loc["ENSG00000127452", "treatmentCAP|wald_p"]) == pytest.approx(3.0e-7)
    assert matrix_df.loc["ENSG00000127452", "value_status"] == "reconstructed"

    assert matrix_df.loc["ENSG00000103197", "treatmentAct|beta_status"] == "excluded"  # TSC2
    assert matrix_df.loc["ENSG00000103197", "treatmentAct|z_status"] == "excluded"
    assert matrix_df.loc["ENSG00000103197", "value_status"] == "excluded"
    assert np.isnan(matrix_df.loc["ENSG00000103197", "treatmentAct|beta"])
    assert np.isnan(matrix_df.loc["ENSG00000103197", "treatmentAct"])
    assert matrix_df.loc["ENSG00000103197", "EtOH|z_status"] == "reconstructed"
    assert float(matrix_df.loc["ENSG00000103197", "EtOH"]) == pytest.approx(float(stats.norm.isf(0.014429 / 2.0)))

    assert "UNRESOLVED:MIA2" in matrix_df.index and "UNRESOLVED:CTAGE5" in matrix_df.index

    # Run Stage-2 models cleanly across all 4 contrasts.
    out_dir = tmp_path / "vectors"
    receipt = run_dataset_models(ds_copy, out_dir=out_dir, input_dir=raw_dir, repo_root=REPO_ROOT, execute_untrusted=True)
    assert load_and_validate(receipt, "receipt.schema.json", REPO_ROOT) == []
    assert len(receipt["vector_files"]) == 4


def test_gse261899_real_cached_file_when_staged(tmp_path: Path) -> None:
    raw_env = os.environ.get("A4B_GSE261899_RAW_DIR", "").strip()
    if not raw_env:
        pytest.skip("A4B_GSE261899_RAW_DIR is not set")
    raw_dir = Path(raw_env)
    gz_file = raw_dir / "mle_gene_summary.txt.gz"
    if not gz_file.is_file():
        pytest.skip(f"Staged raw file not found: {gz_file}")

    res, tables = check_dataset_dir(GSE261899_DIR, input_dir=raw_dir, repo_root=REPO_ROOT, execute_untrusted=True)
    assert res.passed, res.hard_errors
    assert tables is not None
    samples_df, matrix_df = tables

    assert len(samples_df) == 4
    assert list(samples_df["sample_id"]) == ["EtOH", "treatmentAct", "treatmentCAP", "treatmentACTCa"]
    assert len(matrix_df) == 19112
    assert res.info["n_contrasts"] == 4
    assert res.info["n_defects"] == 3

    conds = ["EtOH", "treatmentAct", "treatmentCAP", "treatmentACTCa"]
    z_status_counts: dict[str, int] = {}
    for c in conds:
        for st, cnt in matrix_df[f"{c}|z_status"].value_counts().items():
            z_status_counts[str(st)] = z_status_counts.get(str(st), 0) + int(cnt)

    # Exact counts across the 4 z columns (19,112 x 4 = 76,448):
    # 75,302 intact + 1,146 date-corrupted (1,145 reconstructed + 1 TSC2 excluded due to damaged beta).
    assert z_status_counts == {"intact": 75302, "reconstructed": 1145, "excluded": 1}, z_status_counts

    # Check ATP6AP2 and ATP6V1C1 recovery (no NaN/Inf, matches norm.isf(wald_p / 2) signed by beta).
    for fid, expected_act_p in [("ENSG00000182220", 0.10371), ("ENSG00000155097", 0.18845)]:
        val = float(matrix_df.loc[fid, "treatmentAct"])
        assert np.isfinite(val)
        assert val == pytest.approx(float(stats.norm.isf(expected_act_p / 2.0)), rel=1e-6)
        assert matrix_df.loc[fid, "treatmentAct|z_status"] == "reconstructed"
        assert matrix_df.loc[fid, "value_status"] == "reconstructed"

    # TSC2 damaged treatmentAct|beta excluded cleanly without silent sign corruption.
    assert matrix_df.loc["ENSG00000103197", "treatmentAct|beta_status"] == "excluded"
    assert matrix_df.loc["ENSG00000103197", "treatmentAct|z_status"] == "excluded"
    assert np.isnan(matrix_df.loc["ENSG00000103197", "treatmentAct|beta"])
    assert np.isnan(matrix_df.loc["ENSG00000103197", "treatmentAct"])

    # FBXL12 comma-decimal p-value parsed cleanly.
    assert matrix_df.loc["ENSG00000127452", "treatmentCAP|wald_p_status"] == "reconstructed"
    assert float(matrix_df.loc["ENSG00000127452", "treatmentCAP|wald_p"]) == pytest.approx(3.0e-7)

    # Stage-2 models produce valid receipt and 4 contrast parquet files.
    out_dir = tmp_path / "vectors_real"
    receipt = run_dataset_models(GSE261899_DIR, out_dir=out_dir, input_dir=raw_dir, repo_root=REPO_ROOT, execute_untrusted=True)
    assert load_and_validate(receipt, "receipt.schema.json", REPO_ROOT) == []
    assert len(receipt["vector_files"]) == 4
    assert receipt["info"]["n_defects"] == 3


def test_gse261899_strict_date_whitelist_and_zero_beta_guard(tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location("gse261899_parse_test", GSE261899_DIR / "parse.py")
    assert spec is not None and spec.loader is not None
    parse_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(parse_mod)

    header = [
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
    col_idx = {col: idx for idx, col in enumerate(header)}
    base_row = ["TP53", "4"] + ["0.25", "1.50", "0.05", "0.10", "0.13361", "0.20"] * 4

    def _run(tag: str, rows_list: list[list[str]]) -> tuple[pd.DataFrame, pd.DataFrame]:
        d = tmp_path / tag
        d.mkdir()
        tsv = ("\n".join(["\t".join(header), *["\t".join(r) for r in rows_list]]) + "\n").encode("latin-1")
        (d / "mle_gene_summary.txt.gz").write_bytes(gzip.compress(tsv))
        return parse_mod.load_dataset(str(d))

    # 1. Non-date garbage text (including non-month Mon-NN) in *|z must fail loudly.
    for bad_idx, bad_val in enumerate(["GARBAGE_TEXT", "Foo-71", "NaN", "err", ""]):
        r_bad_z = list(base_row)
        r_bad_z[col_idx["EtOH|z"]] = bad_val
        with pytest.raises(ValueError):
            _run(f"bad_z_{bad_idx}", [r_bad_z])

    # 2. Non-date garbage text in *|beta must fail loudly (never silently excluded as NaN).
    for bad_idx, bad_val in enumerate(["GARBAGE_TEXT", "NaN", "err", ""]):
        r_bad_b = list(base_row)
        r_bad_b[col_idx["EtOH|beta"]] = bad_val
        with pytest.raises(ValueError):
            _run(f"bad_beta_{bad_idx}", [r_bad_b])

    # 3. beta == 0.0 with 0 < wald_p < 1 and date-corrupted z must stay NaN / excluded (ambiguous sign).
    r_zero_beta = list(base_row)
    r_zero_beta[col_idx["EtOH|beta"]] = "0"
    r_zero_beta[col_idx["EtOH|z"]] = "Jan-71"
    r_zero_beta[col_idx["EtOH|wald-p-value"]] = "0.13361"
    _, mat_zero = _run("zero_beta_date_z", [r_zero_beta])
    assert mat_zero.iloc[0]["EtOH|z_status"] == "excluded"
    assert np.isnan(mat_zero.iloc[0]["EtOH"])
    assert mat_zero.iloc[0]["value_status"] == "excluded"

    # 4. beta == 0.0 with wald_p == 1.0 and date-corrupted z resolves unambiguously to 0.0.
    r_zero_beta_p1 = list(base_row)
    r_zero_beta_p1[col_idx["EtOH|beta"]] = "0"
    r_zero_beta_p1[col_idx["EtOH|z"]] = "Jan-71"
    r_zero_beta_p1[col_idx["EtOH|wald-p-value"]] = "1"
    _, mat_zero_p1 = _run("zero_beta_p1_date_z", [r_zero_beta_p1])
    assert mat_zero_p1.iloc[0]["EtOH|z_status"] == "reconstructed"
    assert float(mat_zero_p1.iloc[0]["EtOH"]) == 0.0

    # 5. Documented German/dot-day Excel date cells are accepted cleanly.
    r_doc_dates = list(base_row)
    r_doc_dates[col_idx["EtOH|z"]] = "01. Mèrz"
    r_doc_dates[col_idx["treatmentAct|z"]] = "01. Juni"
    r_doc_dates[col_idx["treatmentCAP|z"]] = "02. Dez"
    r_doc_dates[col_idx["treatmentACTCa|z"]] = "17-Okt"
    _, mat_doc = _run("doc_dates", [r_doc_dates])
    for cond in ("EtOH", "treatmentAct", "treatmentCAP", "treatmentACTCa"):
        assert mat_doc.iloc[0][f"{cond}|z_status"] == "reconstructed"

    # 6. Negative beta signs reconstructed z negatively.
    r_neg_beta = list(base_row)
    r_neg_beta[col_idx["EtOH|beta"]] = "-0.25"
    r_neg_beta[col_idx["EtOH|z"]] = "Jan-71"
    r_neg_beta[col_idx["EtOH|wald-p-value"]] = "0.13361"
    _, mat_neg = _run("neg_beta_date_z", [r_neg_beta])
    assert mat_neg.iloc[0]["EtOH|z_status"] == "reconstructed"
    assert float(mat_neg.iloc[0]["EtOH"]) == pytest.approx(-float(stats.norm.isf(0.13361 / 2.0)))

    # 7. Non-comma garbage text and out-of-range wald-p-values fail loudly.
    for bad_idx, bad_p in enumerate(["GARBAGE_TEXT", "-0.1", "1.2"]):
        r_bad_p = list(base_row)
        r_bad_p[col_idx["EtOH|wald-p-value"]] = bad_p
        with pytest.raises(ValueError):
            _run(f"bad_p_{bad_idx}", [r_bad_p])
