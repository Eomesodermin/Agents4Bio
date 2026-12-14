"""KAN-150: Format 0.4 triage, deterministic work-unit cutting, verifiable per-unit checks, and adversarial guards."""

from __future__ import annotations

import copy
import json
import math
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tomllib
from typing import Any

from jsonschema import Draft202012Validator
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from a4b import check_paper, cli, paper_text  # noqa: E402
from a4b.completeness import parse_claim_supp_figure_refs  # noqa: E402
from a4b.data_tables import check_data_entry, ingest_table  # noqa: E402
from a4b.grounding import canonical_sentence_sha256, canonical_short_anchor  # noqa: E402
from a4b.relay import (  # noqa: E402
    BLOCKER_HEADINGS,
    BLOCKER_HEADING_TEXT,
    BLOCKER_TO_DESK_REASON,
    BLOCKER_TO_RELAY_OUTCOME,
    UNIT_KIND_TO_RELAY_STAGE,
    check_relay_note,
)
from a4b.triage import (  # noqa: E402
    CUTTING_RULE_VERSION,
    MAX_FIGURES_PER_SLICE,
    MAX_SUPP_FIGURES_PER_SLICE,
    SCHEMA_VERSION,
    TriageError,
    TriageValidationError,
    WorkUnitsValidationError,
    _compute_unit_artifact_digest,
    check_unit,
    check_units_dir,
    cut_paper_file,
    cut_paper_units,
    load_yaml_strict,
    merge_work_units,
    summarize_work_units,
    validate_triage,
    validate_work_units,
    verify_units_against_triage,
)

VALID_TEMPLATE = REPO_ROOT / "tests" / "fixtures" / "kan152" / "valid_entry"
SYNTH_PMCID = "PMC0000150"
SYNTH_PMCID_ALT = "PMC0000151"
SYNTH_QUOTE = "FAKE_GENE_1 RNA was higher in fixture disease A donors than in fixture healthy donors."

pytestmark = pytest.mark.usefixtures("no_paper_text_network")


def _sample_triage(
    *,
    paper_id: str = SYNTH_PMCID,
    paper_kind: str = "research",
    access_status: str = "open_access_reuse",
    licence_label: str | None = "CC-BY-4.0",
) -> dict[str, Any]:
    return {
        "schema_version": "0.4",
        "paper_id": paper_id,
        "paper_kind": paper_kind,
        "access_status": access_status,
        "licence_label": licence_label,
        "figures": [
            {"figure_id": "Fig1", "panels": [], "description": "study design schematic"},
            {"figure_id": "Fig2", "panels": ["A", "B", "C"], "description": "primary assay"},
            {"figure_id": "Fig3", "panels": ["A", "B"], "description": "protein validation"},
            {"figure_id": "Fig4", "panels": ["A", "B", "C", "D"], "description": "proteomics volcano"},
            {"figure_id": "Fig5", "panels": ["A", "B"], "description": "small RNA PCA"},
            {"figure_id": "Fig6", "panels": ["A", "B", "C", "D", "E"], "description": "miRNA overlaps"},
            {"figure_id": "Fig7", "panels": ["A", "B"], "description": "pathway enrichment"},
            {"figure_id": "Fig8", "panels": [], "description": "qPCR validation"},
        ],
        "main_tables": [
            {"table_id": "Table 1", "contents_kind": "summary_statistics", "description": "cohort summary", "size_mb": 0.2},
        ],
        "supplementary_tables": [
            {"table_id": "Table S1", "description": "MS run 1 matrix", "contents_kind": "processed_matrix", "size_mb": 12.0, "accession_id": "GSE000150"},
            {"table_id": "Table S2", "description": "sample metadata sheet", "contents_kind": "sample_metadata", "size_mb": 0.5, "accession_id": "GSE000150"},
            {"table_id": "Table_S3", "description": "DE proteins FC and FDR", "contents_kind": "author_results", "size_mb": 1.5},
            {"table_id": "Table S4", "description": "Fig2 plot values", "contents_kind": "figure_source_data", "size_mb": 0.1, "target_figure": "Fig2"},
            {"table_id": "Table S5", "description": "antibody catalog", "contents_kind": "other", "size_mb": 0.1},
        ],
        "accessions": [
            {"accession_id": "GSE000150", "deposit_kind": "processed_matrix", "size_mb": 25.0, "reanalysis_candidate": True, "repository": "GEO"},
            {"accession_id": "PXD000150", "deposit_kind": "raw_only", "size_mb": 4000.0, "reanalysis_candidate": False, "repository": "PRIDE"},
        ],
        "shared_contexts_and_models": {
            "contexts": [{"id": "ctx_fixture_tissue", "description": "synthetic fixture tissue"}],
            "models": [{"id": "mod_fixture_ko", "description": "synthetic fixture knockout"}],
        },
        "main_findings": [
            {"finding": "FAKE_GENE_1 RNA increased in fixture disease A.", "targets": ["Fig2", "Table_S3"]},
            "FAKE_GENE_2 correlated with FAKE_GENE_1 across fixture donors.",
        ],
    }


def _build_synth_entry(
    base_dir: Path,
    *,
    pmcid: str = SYNTH_PMCID,
    access_status: str = "open_access_reuse",
    paper_kind: str = "research",
    claim_specs: list[dict[str, Any]] | None = None,
    citations: list[dict[str, Any]] | None = None,
) -> tuple[Path, Path]:
    entry_dir = base_dir
    shutil.copytree(VALID_TEMPLATE, entry_dir)
    docs = {
        stem: yaml.safe_load((entry_dir / f"{stem}.yaml").read_text(encoding="utf-8"))
        for stem in ("paper", "experiments", "claims")
    }
    for doc in docs.values():
        doc["schema_version"] = "0.4"
    docs["paper"].update(
        paper_id=pmcid,
        pmcid=pmcid,
        kind=paper_kind,
        access_status=access_status,
        provenance={"contributor": "alice-bio", "agent": "test-agent", "model": "test-model"},
    )
    if access_status == "open_access_reuse":
        docs["paper"]["license"] = "CC-BY-4.0"
    else:
        docs["paper"].pop("license", None)
    docs["experiments"]["paper_id"] = pmcid
    docs["experiments"]["models"] = []
    docs["claims"]["paper_id"] = pmcid

    base_claim = docs["claims"]["claims"][0]
    if claim_specs is None:
        claim_specs = [{"figure_or_table": "Figure 1A", "rests_on": "both"}]
    new_claims: list[dict[str, Any]] = []
    for idx, spec in enumerate(claim_specs, start=1):
        c = copy.deepcopy(base_claim)
        c["claim_id"] = f"{pmcid}.c{idx:02d}"
        c["rests_on"] = spec.get("rests_on", "both")
        loc: dict[str, Any] = {"section": spec.get("section", "Results")}
        if access_status == "open_access_reuse":
            loc["quote"] = spec.get("quote", SYNTH_QUOTE)
        else:
            if "sentence_sha256" in spec:
                loc["sentence_sha256"] = spec["sentence_sha256"]
                loc["short_anchor"] = spec["short_anchor"]
        if spec.get("figure_or_table"):
            loc["figure_or_table"] = spec["figure_or_table"]
        c["locator"] = loc
        new_claims.append(c)
    docs["claims"]["claims"] = new_claims
    if citations is not None:
        docs["claims"]["citations"] = citations
    for stem, doc in docs.items():
        (entry_dir / f"{stem}.yaml").write_text(
            yaml.dump(doc, Dumper=_NoAliasSafeDumper, sort_keys=False), encoding="utf-8"
        )

    paper_txt = (
        "# Synthetic Fixture Study\n\n"
        "## Abstract\n"
        f"{SYNTH_QUOTE}\n\n"
        "## Results\n"
        "[Figure 1]\n"
        "[Figure 2]\n"
        "[Figure 3]\n"
        "[Table 1]\n"
        f"{SYNTH_QUOTE}\n"
        "Figure 1A, Figure 2A, Figure 3A, Table 1, and Supplementary Fig. S1 measured fixture genes.\n"
    )
    txt_path = entry_dir.parent / f"{pmcid}.txt"
    txt_path.write_text(paper_txt, encoding="utf-8")
    return entry_dir, txt_path


class _NoAliasSafeDumper(yaml.SafeDumper):
    def ignore_aliases(self, data: Any) -> bool:
        return True


def _write_yaml(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.dump(data, Dumper=_NoAliasSafeDumper, sort_keys=False), encoding="utf-8")
    return path


# ------------------------------------------------------------------ 1. Schemas, packaging & light-install safety


def test_v04_triage_and_work_units_schemas_valid_and_packaged() -> None:
    for fname in ("triage.schema.json", "work_units.schema.json"):
        repo_schema = REPO_ROOT / "schema" / "v0.4" / fname
        pkg_schema = REPO_ROOT / "src" / "a4b" / fname
        assert repo_schema.is_file(), f"missing {repo_schema}"
        assert pkg_schema.is_file(), f"missing packaged copy {pkg_schema}"
        assert repo_schema.read_bytes() == pkg_schema.read_bytes()
        parsed = json.loads(repo_schema.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(parsed)
        assert parsed["properties"]["schema_version"]["const"] == "0.4"

    pyproj = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pkg_data = set(pyproj["tool"]["setuptools"]["package-data"]["a4b"])
    assert {"triage.schema.json", "work_units.schema.json"} <= pkg_data

    # Lightweight import check without numpy/pandas/scipy/pydeseq2.
    code = (
        "import importlib, sys\n"
        f"sys.path.insert(0, {str(SRC_DIR)!r})\n"
        "for mod in ('numpy', 'pandas', 'scipy', 'pydeseq2', 'pyarrow', 'openpyxl', 'statsmodels'):\n"
        "    sys.modules[mod] = None\n"
        "import a4b.triage\n"
        "print('OK')\n"
    )
    res = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "OK"


# ------------------------------------------------------------------ 2. MF-5: Unified vocabulary across docs, schemas, relay, desk


def test_unified_vocabulary_matches_procedure_relay_and_schema() -> None:
    proc_text = (REPO_ROOT / "docs" / "PROCEDURE.md").read_text(encoding="utf-8")
    assert "**[not built]**" not in proc_text.split("## Slices and handoffs", 1)[1].split("## What every run logs", 1)[0]
    assert "triage.yaml" in proc_text and "units.yaml" in proc_text
    assert "a4b cut-paper" in proc_text and "a4b check-unit" in proc_text and "a4b check-units" in proc_text

    relay_schema = json.loads((REPO_ROOT / "schema" / "v0.1" / "relay_note.schema.json").read_text(encoding="utf-8"))
    valid_stages = set(relay_schema["properties"]["stage"]["enum"])
    valid_outcomes = set(relay_schema["properties"]["outcome"]["enum"])
    wu_schema = json.loads((REPO_ROOT / "schema" / "v0.4" / "work_units.schema.json").read_text(encoding="utf-8"))
    schema_unit_kinds = set(wu_schema["$defs"]["work_unit"]["properties"]["kind"]["enum"])
    schema_blockers = set(wu_schema["$defs"]["blocker_heading"]["enum"])

    assert schema_unit_kinds <= set(UNIT_KIND_TO_RELAY_STAGE)
    assert set(UNIT_KIND_TO_RELAY_STAGE.values()) <= valid_stages
    assert set(BLOCKER_HEADINGS) == schema_blockers
    assert set(BLOCKER_HEADING_TEXT) == schema_blockers
    for key, heading in BLOCKER_HEADING_TEXT.items():
        assert key in proc_text
        assert heading in proc_text
    for outcome in BLOCKER_TO_RELAY_OUTCOME.values():
        if outcome is not None:
            assert outcome in valid_outcomes
    assert BLOCKER_TO_DESK_REASON["model_declined_paper"] == "declined"

    # Relay schema remains intact for KAN-96.
    assert check_relay_note(
        {"timestamp": "2026-12-10T00:00:00Z", "contributor": "alice-bio", "stage": "SCOUT", "outcome": "COMPLETED"},
        repo_root=REPO_ROOT,
    ) == []


# ------------------------------------------------------------------ 3. MF-3 & MF-4: Determinism, stable IDs, zero silent drops, clobber safety


def test_deterministic_cutting_order_independence_and_fixed_chunking() -> None:
    assert MAX_FIGURES_PER_SLICE == 3
    assert MAX_SUPP_FIGURES_PER_SLICE == 4

    base = _sample_triage()
    cut_base = cut_paper_units(base, repo_root=REPO_ROOT)
    assert cut_base["schema_version"] == SCHEMA_VERSION
    assert cut_base["cutting_rule_version"] == CUTTING_RULE_VERSION

    def _shuffle_obj(obj: Any, rng: random.Random) -> Any:
        if isinstance(obj, dict):
            keys = list(obj)
            rng.shuffle(keys)
            return {k: _shuffle_obj(obj[k], rng) for k in keys}
        if isinstance(obj, list):
            return [_shuffle_obj(x, rng) for x in obj]
        return obj

    for seed in range(20):
        shuffled = _shuffle_obj(copy.deepcopy(base), random.Random(seed))
        assert cut_paper_units(shuffled, repo_root=REPO_ROOT) == cut_base

    # Reordering figures, supplementary_tables, accessions, contexts, models leaves units identical.
    reordered = copy.deepcopy(base)
    reordered["figures"].reverse()
    reordered["supplementary_tables"].reverse()
    reordered["accessions"].reverse()
    reordered["shared_contexts_and_models"]["contexts"].reverse()
    reordered["shared_contexts_and_models"]["models"].reverse()
    assert cut_paper_units(reordered, repo_root=REPO_ROOT) == cut_base

    # Fixed greedy chunking: 6 -> 7 figures never reshuffles earlier slices (no divmod bug).
    six = copy.deepcopy(base)
    six["figures"] = [f for f in base["figures"] if f["figure_id"] in {"Fig1", "Fig2", "Fig3", "Fig4", "Fig5", "Fig6"}]
    seven = copy.deepcopy(base)
    seven["figures"] = [f for f in base["figures"] if f["figure_id"] in {"Fig1", "Fig2", "Fig3", "Fig4", "Fig5", "Fig6", "Fig7"}]
    u6 = [u for u in cut_paper_units(six, repo_root=REPO_ROOT)["units"] if u["kind"] == "claims_slice"]
    u7 = [u for u in cut_paper_units(seven, repo_root=REPO_ROOT)["units"] if u["kind"] == "claims_slice"]
    assert len(u6) == 2 and len(u7) == 3
    assert u6[0] == u7[0]
    assert u6[1] == u7[1]
    assert u7[2]["inputs"]["figures"] == ["Fig7"]

    # Inserting a supplementary figure mid-list does NOT alter any main claims_slice.
    with_supp = copy.deepcopy(seven)
    with_supp["figures"].insert(1, {"figure_id": "FigS1", "panels": ["A"]})
    with_supp["figures"].insert(3, {"figure_id": "Extended Data Fig 2", "panels": []})
    cut_supp = cut_paper_units(with_supp, repo_root=REPO_ROOT)
    u_supp_main = [u for u in cut_supp["units"] if u["kind"] == "claims_slice"]
    u_supp_slices = [u for u in cut_supp["units"] if u["kind"] == "supp_claims_slice"]
    assert u_supp_main == u7
    assert len(u_supp_slices) == 1
    assert u_supp_slices[0]["inputs"]["supp_figures"] == ["FigS1", "Extended Data Fig 2"]

    # Slug collision & non-ASCII table ID determinism (Table-S3 vs Table_S3 for author_results; 表S3 for other).
    coll = copy.deepcopy(base)
    coll["supplementary_tables"] = [
        {"table_id": "Table-S3", "description": "first", "contents_kind": "author_results"},
        {"table_id": "Table_S3", "description": "second", "contents_kind": "author_results"},
        {"table_id": "表S3", "description": "non-ascii", "contents_kind": "other"},
    ]
    c1 = cut_paper_units(coll, repo_root=REPO_ROOT)
    coll["supplementary_tables"].reverse()
    c2 = cut_paper_units(coll, repo_root=REPO_ROOT)
    assert c1 == c2
    table_units = {u["inputs"]["table_id"]: u["unit_id"] for u in c1["units"] if u["kind"] in ("author_table", "auxiliary_data") and "table_id" in u["inputs"]}
    assert len(table_units) == 3
    assert len(set(table_units.values())) == 3

    # Zero silent drops: every supplementary table and accession is represented.
    by_kind = {}
    for u in cut_base["units"]:
        by_kind.setdefault(u["kind"], []).append(u)
    assert any(
        u["kind"] == "auxiliary_data" and u["status"] == "not_applicable" and u["disposition"] == "non_quantitative_supplement"
        for u in cut_base["units"]
    )
    assert any(
        u["kind"] == "auxiliary_data" and u["status"] == "not_applicable" and u["disposition"] == "raw_only"
        for u in cut_base["units"]
    )
    # Table S4 (figure_source_data -> Fig2) is attached to Fig1..Fig3 claims slice.
    assert "Table S4" in by_kind["claims_slice"][0]["inputs"]["auxiliary_tables"]
    # Table S1 (processed_matrix -> GSE000150) & Table S2 (sample_metadata -> GSE000150) attach to GSE000150 reanalysis.
    reanalysis_u = by_kind["dataset_reanalysis"][0]
    assert reanalysis_u["inputs"]["auxiliary_tables"] == ["Table S1", "Table S2"]

    # Changing Table_S3 from author_results to processed_matrix emits dataset_reanalysis instead of dropping it.
    switched = copy.deepcopy(base)
    for t in switched["supplementary_tables"]:
        if t["table_id"] == "Table_S3":
            t["contents_kind"] = "processed_matrix"
    cut_switched = cut_paper_units(switched, repo_root=REPO_ROOT)
    assert any(
        u["kind"] == "dataset_reanalysis" and u["inputs"].get("table_id") == "Table_S3"
        for u in cut_switched["units"]
    )

    # raw_only with reanalysis_candidate=true emits blocked auxiliary_data unit with no_route_for_data.
    raw_cand = copy.deepcopy(base)
    raw_cand["accessions"][1]["reanalysis_candidate"] = True
    cut_raw = cut_paper_units(raw_cand, repo_root=REPO_ROOT)
    blocked_raw = [u for u in cut_raw["units"] if u["inputs"].get("accession_id") == "PXD000150"]
    assert len(blocked_raw) == 1
    assert blocked_raw[0]["status"] == "blocked"
    assert blocked_raw[0]["blocker"] == "no_route_for_data"


def test_cut_paper_clobber_protection_and_merge_preserving_progress(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    staging = tmp_path / "staging"
    staging.mkdir()
    triage = _sample_triage()
    triage["figures"] = triage["figures"][:6]  # 6 figures -> 2 claims_slice units
    triage_bytes = yaml.safe_dump(triage, sort_keys=False).encode("utf-8")
    (staging / "triage.yaml").write_bytes(triage_bytes)

    assert cli.main(["cut-paper", str(staging), "--json"]) == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["status"] == "written"
    assert (staging / "triage.yaml").read_bytes() == triage_bytes

    # Refuses to overwrite existing units.yaml without --merge-existing.
    assert cli.main(["cut-paper", str(staging)]) == 1
    assert "refusing to overwrite existing units.yaml" in capsys.readouterr().err

    # Mark first slice done (with simulated digest) and second blocked.
    u_doc = yaml.safe_load((staging / "units.yaml").read_text(encoding="utf-8"))
    claims_units = [u for u in u_doc["units"] if u["kind"] == "claims_slice"]
    first_id, second_id = claims_units[0]["unit_id"], claims_units[1]["unit_id"]
    claims_units[0]["status"] = "done"
    claims_units[0]["last_checked_at"] = "2026-12-13T00:00:00Z"
    claims_units[0]["last_check_digest"] = "0123456789abcdef"
    claims_units[1]["status"] = "blocked"
    claims_units[1]["blocker"] = "uncovered_rule"
    claims_units[1]["blocker_detail"] = "synthetic test blocker"
    u_doc["units"][-1]["status"] = "done"
    u_doc["units"][-1]["last_check_digest"] = "fedcba9876543210"
    # Fix paper_check dependency check for prior doc validity: mark other units done too.
    for u in u_doc["units"]:
        if u["unit_id"] not in (first_id, second_id) and u["kind"] != "auxiliary_data":
            u["status"] = "done"
            u["last_checked_at"] = "2026-12-13T00:00:00Z"
            u["last_check_digest"] = "abcdef0123456789"
    # Second slice is blocked, so paper_check can't be done; leave paper_check open for valid prior doc.
    u_doc["units"][-1]["status"] = "open"
    u_doc["units"][-1]["last_checked_at"] = None
    u_doc["units"][-1]["last_check_digest"] = None
    _write_yaml(staging / "units.yaml", u_doc)

    # Re-cut with Fig7 added + panel added to Fig5 -> first slice preserved, second slice invalidated, Fig7 added!
    triage_v2 = copy.deepcopy(triage)
    triage_v2["figures"].append({"figure_id": "Fig7", "panels": ["A"]})
    triage_v2["figures"][4]["panels"].append("Z")  # Fig5 edited -> invalidates slice 2
    _write_yaml(staging / "triage.yaml", triage_v2)

    assert cli.main(["cut-paper", str(staging), "--merge-existing", "--json"]) == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["status"] == "merged"
    assert first_id in out2["merge_report"]["preserved_units"]
    assert second_id in out2["merge_report"]["invalidated_units"]
    merged_by_id = {u["unit_id"]: u for u in out2["units_doc"]["units"]}
    assert merged_by_id[first_id]["status"] == "done"
    assert merged_by_id[first_id]["last_check_digest"] == "0123456789abcdef"
    assert merged_by_id[second_id]["status"] == "open"
    assert merged_by_id[second_id]["blocker"] is None

    # Test dependency downgrade when a prerequisite unit is invalidated (without changing claims_units list) while paper_check was done.
    u_prior = cut_paper_units(triage, paper_rel_path="staging", repo_root=REPO_ROOT)
    for u in u_prior["units"]:
        if u["kind"] != "auxiliary_data":
            u["status"] = "done"
            u["last_checked_at"] = "2026-12-13T00:00:00Z"
            u["last_check_digest"] = "0123456789abcdef"
    triage_panel_edit = copy.deepcopy(triage)
    triage_panel_edit["figures"][4]["panels"].append("Z")
    u_new = cut_paper_units(triage_panel_edit, paper_rel_path="staging", repo_root=REPO_ROOT)
    merged_dg, dg_rep = merge_work_units(u_prior, u_new, repo_root=REPO_ROOT)
    check_uid = f"paper_check_{SYNTH_PMCID.lower()}"
    assert check_uid in dg_rep["downgraded_units"]
    assert next(u for u in merged_dg["units"] if u["unit_id"] == check_uid)["status"] == "open"


# ------------------------------------------------------------------ 4. MF-1, MF-2, MF-10: Real verifiable done_check & Format 0.4


def test_real_verifiable_check_unit_and_no_fake_done(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    staging = tmp_path / "staging" / SYNTH_PMCID
    entry_dir, txt_path = _build_synth_entry(
        staging,
        claim_specs=[
            {"figure_or_table": "Figure 2A; Table 1", "rests_on": "both"},
            {"figure_or_table": "Figure 3A", "rests_on": "both"},
            {"figure_or_table": "Supplementary Fig. S1", "rests_on": "both"},
        ],
    )
    triage = {
        "schema_version": "0.4",
        "paper_id": SYNTH_PMCID,
        "paper_kind": "research",
        "access_status": "open_access_reuse",
        "licence_label": "CC-BY-4.0",
        "figures": [
            {"figure_id": "Fig1", "panels": []},
            {"figure_id": "Fig2", "panels": ["A", "B"]},
            {"figure_id": "Fig3", "panels": ["A"]},
            {"figure_id": "FigS1", "panels": []},
        ],
        "main_tables": [{"table_id": "Table 1", "contents_kind": "summary_statistics"}],
        "supplementary_tables": [
            {"table_id": "TableS1", "description": "DE genes", "contents_kind": "author_results", "size_mb": 1.0},
        ],
        "accessions": [
            {"accession_id": "GSE000150", "deposit_kind": "processed_matrix", "size_mb": 2.0, "reanalysis_candidate": True, "repository": "GEO"},
            {"accession_id": "GSE000151", "deposit_kind": "single_cell_matrix", "size_mb": 10.0, "reanalysis_candidate": True, "repository": "cellxgene_census", "route_hint": "route_c", "provider": "cellxgene_census"},
        ],
        "shared_contexts_and_models": {"contexts": ["CTX_DEMO"], "models": []},
        "main_findings": ["FAKE_GENE_1 RNA increased in fixture disease A."],
    }
    _write_yaml(entry_dir / "triage.yaml", triage)
    cut_res = cut_paper_file(entry_dir, repo_root=REPO_ROOT)
    units_doc = cut_res["units_doc"]
    by_kind = {u["kind"]: [] for u in units_doc["units"]}
    for u in units_doc["units"]:
        by_kind[u["kind"]].append(u)

    main_uid = by_kind["claims_slice"][0]["unit_id"]
    supp_uid = by_kind["supp_claims_slice"][0]["unit_id"]
    table_uid = by_kind["author_table"][0]["unit_id"]
    re_b_uid = next(u["unit_id"] for u in by_kind["dataset_reanalysis"] if u["inputs"]["accession_id"] == "GSE000150")
    re_c_uid = next(u["unit_id"] for u in by_kind["dataset_reanalysis"] if u["inputs"]["accession_id"] == "GSE000151")
    assert next(u for u in by_kind["dataset_reanalysis"] if u["unit_id"] == re_c_uid)["weight"] == "batch_job"

    # Fig1 has no claims yet -> check-unit refuses until unextractable_targets explains Fig1 schematic.
    res_fail = check_unit(entry_dir, main_uid, text_file=txt_path, fetch=False, update_status=True, repo_root=REPO_ROOT)
    assert res_fail["result"] == "refused"
    assert any("Fig1" in e for e in res_fail["errors"])

    # Document Fig1 as schematic in unextractable_targets -> now check-unit passes & updates status/digest!
    units_mod = load_yaml_strict(entry_dir / "units.yaml", max_bytes=262_144)
    for u in units_mod["units"]:
        if u["unit_id"] == main_uid:
            u["unextractable_targets"] = {"Fig1": "study design schematic"}
    _write_yaml(entry_dir / "units.yaml", units_mod)

    assert cli.main(["check-unit", str(entry_dir), "--unit", main_uid, "--text", str(txt_path), "--update-status", "--json"]) == 0
    res_main = json.loads(capsys.readouterr().out)
    assert res_main["result"] == "passed"
    assert res_main["updated"] is True
    assert res_main["last_check_digest"]

    # Supplementary claims slice passes via parse_claim_supp_figure_refs.
    assert parse_claim_supp_figure_refs("Supplementary Fig. S1; Extended Data Fig. 2") == {"S1", "supp-2"}
    assert cli.main(["check-unit", str(entry_dir), "--unit", supp_uid, "--text", str(txt_path), "--update-status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["result"] == "passed"

    # MF-1: Hand-declaring status: done without last_check_digest on table_uid is rejected.
    tampered = load_yaml_strict(entry_dir / "units.yaml", max_bytes=262_144)
    for u in tampered["units"]:
        if u["unit_id"] == table_uid:
            u["status"] = "done"
    assert any("last_check_digest" in e for e in verify_units_against_triage(tampered, triage, repo_root=REPO_ROOT))
    _write_yaml(entry_dir / "units.yaml", tampered)
    assert cli.main(["check-units", str(entry_dir), "--allow-open-units"]) == 1
    assert "last_check_digest" in capsys.readouterr().out

    # Restore table_uid to open, verify real Stage-1 data.yaml with --table-id.
    tampered = load_yaml_strict(entry_dir / "units.yaml", max_bytes=262_144)
    for u in tampered["units"]:
        if u["unit_id"] == table_uid:
            u["status"] = "open"
    _write_yaml(entry_dir / "units.yaml", tampered)

    from conftest import build_data_doc

    tsv_path = tmp_path / "TableS1.tsv"
    tsv_path.write_text("gene\tlog2FC\tlfcSE\tpvalue\tpadj\nFAKE_GENE_1\t1.5\t0.2\t0.001\t0.01\n", encoding="utf-8")
    spec = {
        "table_id": "TableS1",
        "context_id": "CTX_DEMO",
        "experiment_id": "EXP_DEMO_01",
        "taxon": "NCBITaxon:9606",
        "feature_namespace": "gene_symbol",
        "source": {
            "kind": "pmc_supplement",
            "source_uri": "https://pmc.ncbi.nlm.nih.gov/articles/instance/0000150/bin/TableS1.tsv",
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
            "effect_value": "log2FC",
            "se": "lfcSE",
            "p_value": "pvalue",
            "p_adjust": "padj",
            "author_hit_flag": None,
        },
        "row_filters": {"drop_blank_feature": True, "duplicate_feature_policy": "error"},
        "low_mapping_reason": None,
    }
    rec = ingest_table(spec, tsv_path, feature_map={"FAKE_GENE_1": "ENSG00000141510"})
    data_doc = build_data_doc([rec], paper_id=SYNTH_PMCID)
    _write_yaml(entry_dir / "data.yaml", data_doc)
    assert check_data_entry(entry_dir, repo_root=REPO_ROOT, table_id="TableS1")["passed"]
    assert not check_data_entry(entry_dir, repo_root=REPO_ROOT, table_id="TableS99")["passed"]
    assert cli.main(["check-data", str(entry_dir), "--table-id", "TableS1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["passed"] is True
    assert cli.main(["check-unit", str(entry_dir), "--unit", table_uid, "--update-status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["result"] == "passed"

    # Build synthetic repo_root with datasets/GSE000150 (dataset_spec.yaml) and GSE000151 (route_c).
    fake_repo = tmp_path / "repo"
    (fake_repo / "schema").mkdir(parents=True)
    shutil.copytree(REPO_ROOT / "schema" / "v0.4", fake_repo / "schema" / "v0.4")
    shutil.copytree(REPO_ROOT / "schema" / "data_v0.1", fake_repo / "schema" / "data_v0.1")
    _write_yaml(
        fake_repo / "datasets" / "GSE000150" / "manifest.yaml",
        {"schema_version": "0.1", "dataset_id": "GSE000150"},
    )
    _write_yaml(
        fake_repo / "datasets" / "GSE000150" / "dataset_spec.yaml",
        {"schema_version": "0.1", "dataset_id": "GSE000150", "scale": "normalized_counts"},
    )
    _write_yaml(
        fake_repo / "datasets" / "GSE000150" / "contrasts" / "case_vs_ctrl.yaml",
        {"contrast_id": "GSE000150.case_vs_ctrl"},
    )
    _write_yaml(
        fake_repo / "datasets" / "GSE000151" / "manifest.yaml",
        {"schema_version": "0.1", "dataset_id": "GSE000151", "route_c": {"provider": "cellxgene_census"}},
    )
    _write_yaml(
        fake_repo / "datasets" / "GSE000151" / "contrasts" / "case_vs_ctrl.yaml",
        {"contrast_id": "GSE000151.case_vs_ctrl"},
    )

    assert check_unit(entry_dir, re_b_uid, update_status=True, repo_root=fake_repo)["result"] == "passed"
    assert check_unit(entry_dir, re_c_uid, update_status=True, repo_root=fake_repo)["result"] == "passed"

    # paper_check unit succeeds once all prerequisite units are done.
    paper_check_uid = by_kind["paper_check"][0]["unit_id"]
    res_pc = check_unit(
        entry_dir,
        paper_check_uid,
        text_file=txt_path,
        fetch=False,
        update_status=True,
        repo_root=fake_repo,
    )
    assert res_pc["result"] == "passed", res_pc["errors"]
    assert check_units_dir(entry_dir, text_file=txt_path, repo_root=fake_repo)["result"] == "passed"

    # Modifying claims.yaml after completion invalidates last_check_digest and check-units catches it!
    claims_doc = yaml.safe_load((entry_dir / "claims.yaml").read_text(encoding="utf-8"))
    claims_doc["claims"][0]["notes"] = "edited after verification"
    _write_yaml(entry_dir / "claims.yaml", claims_doc)
    post_edit = check_units_dir(entry_dir, text_file=txt_path, repo_root=fake_repo)
    assert post_edit["result"] == "refused"
    assert any("last_check_digest" in e for e in post_edit["errors"])


def test_review_paper_and_staging_partial_claims_format_04_compatibility(tmp_path: Path) -> None:
    # 1. Review paper: emits only citations_<id>, validates with empty claims + non-empty citations.
    rev_dir = tmp_path / "PMC0000152"
    entry_dir, _ = _build_synth_entry(
        rev_dir,
        pmcid="PMC0000152",
        paper_kind="review",
        claim_specs=[],
        citations=[{"title": "Synthetic cited paper", "year": 2024}],
    )
    rev_triage = {
        "schema_version": "0.4",
        "paper_id": "PMC0000152",
        "paper_kind": "review",
        "access_status": "open_access_reuse",
        "licence_label": "CC-BY-4.0",
        "figures": [],
        "supplementary_tables": [],
        "accessions": [],
        "shared_contexts_and_models": {"contexts": [], "models": []},
        "main_findings": [],
    }
    _write_yaml(entry_dir / "triage.yaml", rev_triage)
    cut_rev = cut_paper_file(entry_dir, repo_root=REPO_ROOT)["units_doc"]
    assert [u["kind"] for u in cut_rev["units"]] == ["citations"]
    res_cit = check_unit(entry_dir, cut_rev["units"][0]["unit_id"], update_status=True, repo_root=REPO_ROOT)
    assert res_cit["result"] == "passed", res_cit["errors"]

    # 2. MF-10: Staging slice checks vs strict Format 0.4 whole-entry gate.
    # Empty claims in staging is refused by check-paper (Format 0.4 minItems: 1 remains strict).
    zero_dir = tmp_path / "zero_claims"
    z_entry, z_txt = _build_synth_entry(zero_dir, pmcid=SYNTH_PMCID_ALT, claim_specs=[])
    assert check_paper.main([str(z_entry), "--text", str(z_txt)]) == 1

    # Slice 1 alone with unexpanded sentence_ids (KAN-321) is refused by check-unit.
    s_dir = tmp_path / "staging_nonreuse"
    s_entry, s_txt = _build_synth_entry(
        s_dir,
        pmcid=SYNTH_PMCID_ALT,
        access_status="closed_access",
        claim_specs=[
            {"figure_or_table": "Figure 1A", "rests_on": "figure"},
            {"figure_or_table": "Figure 2A", "rests_on": "figure"},
            {"figure_or_table": "Figure 3A", "rests_on": "figure"},
        ],
    )
    s_claims = yaml.safe_load((s_entry / "claims.yaml").read_text(encoding="utf-8"))
    s_claims["claims"][0]["sentence_ids"] = ["S1"]
    _write_yaml(s_entry / "claims.yaml", s_claims)
    _write_yaml(
        s_entry / "triage.yaml",
        {
            "schema_version": "0.4",
            "paper_id": SYNTH_PMCID_ALT,
            "paper_kind": "research",
            "access_status": "closed_access",
            "figures": [
                {"figure_id": "Fig1", "panels": ["A"]},
                {"figure_id": "Fig2", "panels": ["A"]},
                {"figure_id": "Fig3", "panels": ["A"]},
                {"figure_id": "Fig4", "panels": ["A"]},
            ],
            "supplementary_tables": [],
            "accessions": [],
            "shared_contexts_and_models": {"contexts": [], "models": []},
            "main_findings": ["Synthetic finding."],
        },
    )
    s_units = cut_paper_file(s_entry, repo_root=REPO_ROOT)["units_doc"]
    s1_uid = s_units["units"][0]["unit_id"]
    bad_slice = check_unit(s_entry, s1_uid, text_file=s_txt, fetch=False, repo_root=REPO_ROOT)
    assert bad_slice["result"] == "refused"
    assert any("sentence_ids" in e and "ground-claims" in e for e in bad_slice["errors"])

    # Remove sentence_ids -> slice 1 passes even while Fig4 (slice 2) has no claims yet!
    del s_claims["claims"][0]["sentence_ids"]
    _write_yaml(s_entry / "claims.yaml", s_claims)
    ok_slice = check_unit(s_entry, s1_uid, text_file=s_txt, fetch=False, update_status=True, repo_root=REPO_ROOT)
    assert ok_slice["result"] == "passed", ok_slice["errors"]


# ------------------------------------------------------------------ 5. MF-1, MF-6, MF-7, MF-8, MF-9: Adversarial guards


def test_adversarial_triage_mutations_refused_cleanly() -> None:
    base = _sample_triage()
    assert validate_triage(base, repo_root=REPO_ROOT) == []

    def _mutate(fn: Any) -> list[str]:
        doc = copy.deepcopy(base)
        fn(doc)
        return validate_triage(doc, repo_root=REPO_ROOT)

    # MF-8: Path traversal & unsafe IDs
    assert _mutate(lambda d: d["accessions"][0].update(accession_id="../../etc"))
    assert _mutate(lambda d: d["accessions"][0].update(accession_id="GSE189972 (GEO)"))
    assert _mutate(lambda d: d["accessions"][0].update(accession_id="   "))
    assert _mutate(lambda d: d.update(paper_id="PMC_/../x"))
    assert _mutate(lambda d: d.update(paper_id="PMID123\n"))
    assert _mutate(lambda d: d.update(paper_id="pmc0000150"))
    assert _mutate(lambda d: d.update(paper_id="PMC0000150_XYZ"))

    # MF-9: Case/whitespace duplicate IDs
    assert _mutate(lambda d: d["figures"].append({"figure_id": "fig1 ", "panels": []}))
    assert _mutate(lambda d: d["figures"][1].update(panels=["A", "A"]))
    assert _mutate(lambda d: d["figures"][1].update(panels=["A", " a "]))
    assert _mutate(lambda d: d["accessions"].append(dict(d["accessions"][0], accession_id="gse000150")))
    assert _mutate(lambda d: d["supplementary_tables"].append(dict(d["supplementary_tables"][2], table_id="table_s3")))
    assert _mutate(lambda d: d["supplementary_tables"].append(dict(d["supplementary_tables"][2], table_id="Table S1")))
    assert _mutate(lambda d: d["supplementary_tables"].append(dict(d["supplementary_tables"][2], table_id="表S3")))
    assert _mutate(lambda d: d["supplementary_tables"].append({"table_id": "Table S9", "description": "sum stats", "contents_kind": "summary_statistics"}))
    assert _mutate(lambda d: d["shared_contexts_and_models"].update(contexts=["ctx_a", {"id": "CTX_A"}]))
    assert _mutate(lambda d: d.update(main_findings=["Finding x", "finding  x"]))

    # MF-9: NaN / Inf / bool / type confusion / bounds
    assert _mutate(lambda d: d["accessions"][0].update(size_mb=float("nan")))
    assert _mutate(lambda d: d["accessions"][0].update(size_mb=float("inf")))
    assert _mutate(lambda d: d["supplementary_tables"][0].update(size_mb=float("nan")))
    assert _mutate(lambda d: d["accessions"][0].update(size_mb=True))
    assert _mutate(lambda d: d["accessions"][0].update(size_mb=-1))
    assert _mutate(lambda d: d["accessions"][0].update(size_mb="2 GB"))
    assert _mutate(lambda d: d["accessions"][0].update(size_mb=10_000_001))
    assert _mutate(lambda d: d.update(schema_version=0.4))
    assert _mutate(lambda d: d.update(schema_version="0.1"))
    assert _mutate(lambda d: d.update(paper_kind="research_article"))
    assert _mutate(lambda d: d["figures"][1].update(panels="A-C"))
    assert _mutate(lambda d: d.update(figures=[{"figure_id": f"Fig{i}", "panels": []} for i in range(101)]))
    assert _mutate(lambda d: d.update(main_findings=[f"f{i}" for i in range(31)]))
    assert _mutate(lambda d: d.update(main_findings=[]))
    assert _mutate(lambda d: d["accessions"][1].update(deposit_kind="none", reanalysis_candidate=True))
    assert _mutate(lambda d: d.update(paper_kind="review"))  # review with figures/tables/accessions
    assert validate_triage(["not", "a", "dict"], repo_root=REPO_ROOT)
    assert validate_triage(None, repo_root=REPO_ROOT)
    assert validate_triage({1: "int-key"}, repo_root=REPO_ROOT)


def test_adversarial_work_units_and_yaml_loader_guards(tmp_path: Path) -> None:
    triage = _sample_triage()
    units = cut_paper_units(triage, repo_root=REPO_ROOT)
    assert verify_units_against_triage(units, triage, repo_root=REPO_ROOT, require_done_digests=False) == []

    # MF-1: Tampered done_check, dropped units, mismatched paper_id/kind
    u_bad_dc = copy.deepcopy(units)
    u_bad_dc["units"][0]["done_check"] = "false"
    assert any("done_check" in e for e in verify_units_against_triage(u_bad_dc, triage, repo_root=REPO_ROOT))

    u_drop = copy.deepcopy(units)
    u_drop["units"] = [u for u in u_drop["units"] if u["kind"] != "claims_slice"]
    u_drop["units"][-1]["depends_on_units"] = [d for d in u_drop["units"][-1]["depends_on_units"] if not d.startswith("claims_")]
    assert verify_units_against_triage(u_drop, triage, repo_root=REPO_ROOT)

    u_pid = copy.deepcopy(units)
    u_pid["paper_id"] = "PMC9999999"
    assert verify_units_against_triage(u_pid, triage, repo_root=REPO_ROOT)

    # MF-6: Dependency cycles & done-over-open-dependency
    u_self = copy.deepcopy(units)
    u_self["units"][0]["depends_on_units"] = [u_self["units"][0]["unit_id"]]
    assert any("itself" in e for e in validate_work_units(u_self, repo_root=REPO_ROOT))

    u_unk = copy.deepcopy(units)
    u_unk["units"][0]["depends_on_units"] = ["no_such_unit"]
    assert any("unknown dependency" in e for e in validate_work_units(u_unk, repo_root=REPO_ROOT))

    u_cycle = copy.deepcopy(units)
    u_cycle["units"][0]["depends_on_units"] = [u_cycle["units"][1]["unit_id"]]
    u_cycle["units"][1]["depends_on_units"] = [u_cycle["units"][0]["unit_id"]]
    assert any("cycle" in e for e in validate_work_units(u_cycle, repo_root=REPO_ROOT))

    u_open_dep = copy.deepcopy(units)
    u_open_dep["units"][-1]["status"] = "done"
    u_open_dep["units"][-1]["last_check_digest"] = "0123456789abcdef"
    assert any("dependency" in e for e in validate_work_units(u_open_dep, repo_root=REPO_ROOT))

    # MF-7: Blocker <-> status state invariants
    u_blk_null = copy.deepcopy(units)
    u_blk_null["units"][0]["status"] = "blocked"
    assert validate_work_units(u_blk_null, repo_root=REPO_ROOT)

    u_done_blk = copy.deepcopy(units)
    u_done_blk["units"][0]["status"] = "done"
    u_done_blk["units"][0]["blocker"] = "no_scale_fits"
    u_done_blk["units"][0]["blocker_detail"] = "should be null"
    assert validate_work_units(u_done_blk, repo_root=REPO_ROOT)

    u_open_blk = copy.deepcopy(units)
    u_open_blk["units"][0]["blocker"] = "no_scale_fits"
    assert validate_work_units(u_open_blk, repo_root=REPO_ROOT)

    # MF-9: StrictBoundedSafeLoader & safe IO (duplicate keys, non-string keys, aliases, symlinks, forbidden chars)
    dup_yaml = tmp_path / "dup.yaml"
    dup_yaml.write_text("schema_version: '0.4'\nschema_version: '0.4'\n", encoding="utf-8")
    with pytest.raises(TriageError, match="duplicate YAML key"):
        load_yaml_strict(dup_yaml, max_bytes=65536)

    int_key_yaml = tmp_path / "int_key.yaml"
    int_key_yaml.write_text("1: value\n", encoding="utf-8")
    with pytest.raises(TriageError, match="must be strings"):
        load_yaml_strict(int_key_yaml, max_bytes=65536)

    alias_yaml = tmp_path / "alias.yaml"
    alias_yaml.write_text("a: &x 'hello'\nb: *x\n", encoding="utf-8")
    with pytest.raises(TriageError, match="aliases"):
        load_yaml_strict(alias_yaml, max_bytes=65536)

    bidir_yaml = tmp_path / "zw.yaml"
    bidir_yaml.write_text("paper_id: PMC0000150\u200b\n", encoding="utf-8")
    with pytest.raises(TriageError, match="disallowed character"):
        load_yaml_strict(bidir_yaml, max_bytes=65536)

    sym_yaml = tmp_path / "sym.yaml"
    sym_yaml.symlink_to(dup_yaml)
    with pytest.raises(ValueError, match="symlink"):
        load_yaml_strict(sym_yaml, max_bytes=65536)

    # Summarize report includes blocker heading and relay mapping.
    u_blocked = copy.deepcopy(units)
    u_blocked["units"][0]["status"] = "blocked"
    u_blocked["units"][0]["blocker"] = "model_declined_paper"
    u_blocked["units"][0]["blocker_detail"] = "model declined content"
    summary = summarize_work_units(u_blocked)
    assert summary["blocked_units"][0]["procedure_heading"] == "the model declined the paper"
    assert summary["blocked_units"][0]["desk_reason"] == "declined"


# ------------------------------------------------------------------ 6. R1 review regressions (Findings 1-5 & minor notes)


def test_non_numeric_targets_and_numeric_collisions_in_slices(tmp_path: Path) -> None:
    from a4b.triage import _validate_slice_entry_format

    # 1. Non-numeric main figure ("Graphical Abstract") and main table ("Baseline Table") must NOT pass with 0 claims.
    dir_ga, txt_ga = _build_synth_entry(tmp_path / "ga" / SYNTH_PMCID, claim_specs=[])
    t_ga = {
        "schema_version": "0.4",
        "paper_id": SYNTH_PMCID,
        "paper_kind": "research",
        "access_status": "open_access_reuse",
        "figures": [{"figure_id": "Graphical Abstract", "panels": []}],
        "main_tables": [{"table_id": "Baseline Table", "contents_kind": "author_results"}],
        "supplementary_tables": [],
        "accessions": [],
        "shared_contexts_and_models": {"contexts": [], "models": []},
        "main_findings": ["Graphical abstract and baseline table summarize cohort."],
    }
    _write_yaml(dir_ga / "triage.yaml", t_ga)
    cut_ga = cut_paper_file(dir_ga, repo_root=REPO_ROOT)["units_doc"]
    ga_uid = cut_ga["units"][0]["unit_id"]
    res_zero = check_unit(dir_ga, ga_uid, text_file=txt_ga, fetch=False, repo_root=REPO_ROOT)
    assert res_zero["result"] == "refused"
    assert any("Graphical Abstract" in e for e in res_zero["errors"])
    assert any("Baseline Table" in e for e in res_zero["errors"])

    # Direct _validate_slice_entry_format call with empty slice_claims and unit also refuses uncovered targets.
    entry_ga = {
        stem: yaml.safe_load((dir_ga / f"{stem}.yaml").read_text(encoding="utf-8"))
        for stem in ("paper", "experiments", "claims")
    }
    direct_errs, _ = _validate_slice_entry_format(entry_ga, [], txt_ga.read_text(encoding="utf-8"), repo_root=REPO_ROOT, unit=cut_ga["units"][0])
    assert direct_errs

    # Covering both non-numeric targets via claims passes.
    dir_ga2, txt_ga2 = _build_synth_entry(
        tmp_path / "ga2" / SYNTH_PMCID,
        claim_specs=[
            {"figure_or_table": "Graphical Abstract", "rests_on": "figure"},
            {"figure_or_table": "Baseline Table", "rests_on": "figure"},
        ],
    )
    _write_yaml(dir_ga2 / "triage.yaml", t_ga)
    cut_ga2 = cut_paper_file(dir_ga2, repo_root=REPO_ROOT)["units_doc"]
    res_ok = check_unit(dir_ga2, cut_ga2["units"][0]["unit_id"], text_file=txt_ga2, fetch=False, repo_root=REPO_ROOT)
    assert res_ok["result"] == "passed", res_ok["errors"]

    # 2. Numeric collisions: Fig1 vs Figure 1 (even with identical panels ["A"]), and Fig1a vs Fig1b.
    dir_col, txt_col = _build_synth_entry(
        tmp_path / "col" / SYNTH_PMCID,
        claim_specs=[{"figure_or_table": "Figure 1A", "rests_on": "both"}],
    )
    t_col = {
        "schema_version": "0.4",
        "paper_id": SYNTH_PMCID,
        "paper_kind": "research",
        "access_status": "open_access_reuse",
        "figures": [
            {"figure_id": "Fig1", "panels": ["A"]},
            {"figure_id": "Figure 1", "panels": ["A"]},
        ],
        "supplementary_tables": [],
        "accessions": [],
        "shared_contexts_and_models": {"contexts": [], "models": []},
        "main_findings": ["Finding 1."],
    }
    _write_yaml(dir_col / "triage.yaml", t_col)
    uid_col = cut_paper_file(dir_col, repo_root=REPO_ROOT)["units_doc"]["units"][0]["unit_id"]
    res_col = check_unit(dir_col, uid_col, text_file=txt_col, fetch=False, repo_root=REPO_ROOT)
    assert res_col["result"] == "refused"
    assert any("Fig1" in e for e in res_col["errors"])

    # Fig1a vs Fig1b: claim covering only Figure 1a must refuse uncovered Fig1b.
    dir_sub, txt_sub = _build_synth_entry(
        tmp_path / "sub" / SYNTH_PMCID,
        claim_specs=[{"figure_or_table": "Figure 1a", "rests_on": "both"}],
    )
    t_sub = copy.deepcopy(t_col)
    t_sub["figures"] = [
        {"figure_id": "Fig1a", "panels": []},
        {"figure_id": "Fig1b", "panels": []},
    ]
    _write_yaml(dir_sub / "triage.yaml", t_sub)
    uid_sub = cut_paper_file(dir_sub, repo_root=REPO_ROOT)["units_doc"]["units"][0]["unit_id"]
    res_sub = check_unit(dir_sub, uid_sub, text_file=txt_sub, fetch=False, repo_root=REPO_ROOT)
    assert res_sub["result"] == "refused"
    assert any("Fig1b" in e for e in res_sub["errors"])

    # Non-numeric supplementary figure must not silently pass with 0 claims, and passes once covered.
    dir_supp, txt_supp = _build_synth_entry(tmp_path / "supp_nn" / SYNTH_PMCID, claim_specs=[])
    t_supp = copy.deepcopy(t_col)
    t_supp["figures"] = [{"figure_id": "Supplementary Overview", "figure_kind": "supplementary", "panels": []}]
    _write_yaml(dir_supp / "triage.yaml", t_supp)
    uid_supp = cut_paper_file(dir_supp, repo_root=REPO_ROOT)["units_doc"]["units"][0]["unit_id"]
    res_supp_fail = check_unit(dir_supp, uid_supp, text_file=txt_supp, fetch=False, repo_root=REPO_ROOT)
    assert res_supp_fail["result"] == "refused"


def test_check_unit_update_status_cascade_downgrades_downstream_done(tmp_path: Path) -> None:
    ddir, txt_path = _build_synth_entry(
        tmp_path / "cascade" / SYNTH_PMCID,
        claim_specs=[{"figure_or_table": "Figure 1A", "rests_on": "both"}],
    )
    t = {
        "schema_version": "0.4",
        "paper_id": SYNTH_PMCID,
        "paper_kind": "research",
        "access_status": "open_access_reuse",
        "figures": [{"figure_id": "Fig1", "panels": ["A"]}],
        "supplementary_tables": [],
        "accessions": [],
        "shared_contexts_and_models": {"contexts": [], "models": []},
        "main_findings": ["Finding 1."],
    }
    _write_yaml(ddir / "triage.yaml", t)
    cut = cut_paper_file(ddir, repo_root=REPO_ROOT)["units_doc"]
    c_uid = cut["units"][0]["unit_id"]
    pc_uid = cut["units"][1]["unit_id"]

    assert check_unit(ddir, c_uid, text_file=txt_path, fetch=False, update_status=True, repo_root=REPO_ROOT)["result"] == "passed"
    assert check_unit(ddir, pc_uid, text_file=txt_path, fetch=False, update_status=True, repo_root=REPO_ROOT)["result"] == "passed"

    # Break claims.yaml and re-check c_uid with update_status=True -> must cascade-downgrade paper_check!
    claims_doc = yaml.safe_load((ddir / "claims.yaml").read_text(encoding="utf-8"))
    saved_claims = copy.deepcopy(claims_doc["claims"])
    claims_doc["claims"] = []
    _write_yaml(ddir / "claims.yaml", claims_doc)
    res_fail = check_unit(ddir, c_uid, text_file=txt_path, fetch=False, update_status=True, repo_root=REPO_ROOT)
    assert res_fail["result"] == "refused"
    assert res_fail["updated"] is True

    u_after_fail = load_yaml_strict(ddir / "units.yaml", max_bytes=262_144)
    assert validate_work_units(u_after_fail, repo_root=REPO_ROOT) == []
    by_id = {u["unit_id"]: u for u in u_after_fail["units"]}
    assert by_id[c_uid]["status"] == "in_progress"
    assert by_id[c_uid]["last_check_digest"] is None
    assert by_id[pc_uid]["status"] == "open"
    assert by_id[pc_uid]["last_check_digest"] is None
    assert by_id[pc_uid]["last_checked_at"] is None

    # Restore claims.yaml -> recovery works without deadlock!
    claims_doc["claims"] = saved_claims
    _write_yaml(ddir / "claims.yaml", claims_doc)
    res_rec = check_unit(ddir, c_uid, text_file=txt_path, fetch=False, update_status=True, repo_root=REPO_ROOT)
    assert res_rec["result"] == "passed", res_rec["errors"]
    assert check_unit(ddir, pc_uid, text_file=txt_path, fetch=False, update_status=True, repo_root=REPO_ROOT)["result"] == "passed"


def test_done_timestamp_merge_reject_and_unextractable_digest(tmp_path: Path) -> None:
    udir, txt_path = _build_synth_entry(tmp_path / "unext" / SYNTH_PMCID, claim_specs=[])
    t = {
        "schema_version": "0.4",
        "paper_id": SYNTH_PMCID,
        "paper_kind": "research",
        "access_status": "open_access_reuse",
        "figures": [{"figure_id": "Fig1", "panels": []}],
        "supplementary_tables": [],
        "accessions": [],
        "shared_contexts_and_models": {"contexts": [], "models": []},
        "main_findings": ["Schematic only."],
    }
    _write_yaml(udir / "triage.yaml", t)
    cut = cut_paper_file(udir, repo_root=REPO_ROOT)["units_doc"]
    uid = cut["units"][0]["unit_id"]
    u_doc = load_yaml_strict(udir / "units.yaml", max_bytes=262_144)
    u_doc["units"][0]["unextractable_targets"] = {"Fig1": "study schematic"}
    _write_yaml(udir / "units.yaml", u_doc)
    assert check_unit(udir, uid, text_file=txt_path, fetch=False, update_status=True, repo_root=REPO_ROOT)["result"] == "passed"

    # Finding 5: removing unextractable_targets must fail check_units_dir even with verify_done=False (--no-verify-done)!
    u_tamper_unext = load_yaml_strict(udir / "units.yaml", max_bytes=262_144)
    u_tamper_unext["units"][0].pop("unextractable_targets", None)
    _write_yaml(udir / "units.yaml", u_tamper_unext)
    nv_res = check_units_dir(udir, text_file=txt_path, verify_done=False, allow_open_units=True, repo_root=REPO_ROOT)
    assert nv_res["result"] == "refused"
    assert any("last_check_digest" in e for e in nv_res["errors"])

    # Restore unextractable_targets and verify missing/bad last_checked_at is refused everywhere.
    _write_yaml(udir / "units.yaml", u_doc)
    assert check_unit(udir, uid, text_file=txt_path, fetch=False, update_status=True, repo_root=REPO_ROOT)["result"] == "passed"
    u_no_ts = load_yaml_strict(udir / "units.yaml", max_bytes=262_144)
    u_no_ts["units"][0]["last_checked_at"] = None
    assert any("last_checked_at" in e for e in verify_units_against_triage(u_no_ts, t, repo_root=REPO_ROOT))
    _write_yaml(udir / "units.yaml", u_no_ts)
    cu_no_ts = check_units_dir(udir, text_file=txt_path, allow_open_units=True, repo_root=REPO_ROOT)
    assert cu_no_ts["result"] == "refused"
    assert any("last_checked_at" in e for e in cu_no_ts["errors"])

    # Finding 4: merge_work_units rejects forged done without digest or timestamp.
    u_forged = cut_paper_units(t, repo_root=REPO_ROOT)
    u_forged["units"][0]["status"] = "done"
    u_forged["units"][0]["last_check_digest"] = None
    with pytest.raises(WorkUnitsValidationError, match="last_check_digest"):
        merge_work_units(u_forged, cut_paper_units(t, repo_root=REPO_ROOT), repo_root=REPO_ROOT)

    u_forged_ts = cut_paper_units(t, repo_root=REPO_ROOT)
    u_forged_ts["units"][0]["status"] = "done"
    u_forged_ts["units"][0]["last_check_digest"] = "0123456789abcdef"
    u_forged_ts["units"][0]["last_checked_at"] = "2026-12-13"
    with pytest.raises(WorkUnitsValidationError, match="last_checked_at"):
        merge_work_units(u_forged_ts, cut_paper_units(t, repo_root=REPO_ROOT), repo_root=REPO_ROOT)


def test_dataset_reanalysis_outside_git_repo_without_repo_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Minor note 1: check_unit(..., update_status=True, repo_root=None) outside a git repo must not raise FileNotFoundError.
    def _no_repo(_start: Path | None = None) -> Path:
        raise FileNotFoundError("no repo root in wheel-installed environment")

    monkeypatch.setattr("a4b.triage.find_repo_root", _no_repo)
    pdir = tmp_path / "staging" / SYNTH_PMCID
    pdir.mkdir(parents=True)
    t = {
        "schema_version": "0.4",
        "paper_id": SYNTH_PMCID,
        "paper_kind": "research",
        "access_status": "open_access_reuse",
        "figures": [],
        "supplementary_tables": [],
        "accessions": [
            {"accession_id": "GSE000150", "deposit_kind": "processed_matrix", "size_mb": 2.0, "reanalysis_candidate": True},
        ],
        "shared_contexts_and_models": {"contexts": [], "models": []},
        "main_findings": ["Dataset GSE000150 finding."],
    }
    _write_yaml(pdir / "triage.yaml", t)
    cut = cut_paper_file(pdir, repo_root=REPO_ROOT)["units_doc"]
    re_uid = next(u["unit_id"] for u in cut["units"] if u["kind"] == "dataset_reanalysis")
    ds_dir = tmp_path / "staging" / "datasets" / "GSE000150"
    _write_yaml(ds_dir / "manifest.yaml", {"schema_version": "0.1", "dataset_id": "GSE000150"})
    _write_yaml(ds_dir / "dataset_spec.yaml", {"schema_version": "0.1", "dataset_id": "GSE000150"})
    _write_yaml(ds_dir / "contrasts" / "c1.yaml", {"contrast_id": "GSE000150.c1"})

    res = check_unit(pdir, re_uid, update_status=True, repo_root=None)
    assert res["result"] == "passed", res["errors"]
    assert res["last_check_digest"]


def test_supp_suffix_collision_and_canonical_suffixed_panel_validation(tmp_path: Path) -> None:
    def _triage_with_figs(figs: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "schema_version": "0.4",
            "paper_id": SYNTH_PMCID,
            "paper_kind": "research",
            "access_status": "open_access_reuse",
            "figures": figs,
            "supplementary_tables": [],
            "accessions": [],
            "shared_contexts_and_models": {"contexts": [], "models": []},
            "main_findings": ["Finding 1."],
        }

    # R2-F1d: ["FigS1", "FigS1a"] and ["FigS1", "FigS1b"] must not both match single suffixed claim.
    for suffix_fig, forged_fot in [("FigS1a", "FigS1a"), ("FigS1b", "FigS1b")]:
        d_bad, txt_bad = _build_synth_entry(
            tmp_path / f"r2_f1d_bad_{suffix_fig}" / SYNTH_PMCID,
            claim_specs=[{"figure_or_table": forged_fot, "rests_on": "both"}],
        )
        _write_yaml(d_bad / "triage.yaml", _triage_with_figs([
            {"figure_id": "FigS1", "panels": []},
            {"figure_id": suffix_fig, "panels": []},
        ]))
        uid_bad = cut_paper_file(d_bad, repo_root=REPO_ROOT)["units_doc"]["units"][0]["unit_id"]
        res_bad = check_unit(d_bad, uid_bad, text_file=txt_bad, fetch=False, repo_root=REPO_ROOT)
        assert res_bad["result"] == "refused"
        assert any("FigS1" in e for e in res_bad["errors"])

    # Distinct coverage for FigS1 + FigS1a (including FigS1(A) / Figure S1(A)) passes.
    for s1_fot in ("FigS1(A)", "Figure S1(A)"):
        d_ok, txt_ok = _build_synth_entry(
            tmp_path / f"r2_f1d_ok_{s1_fot.replace(' ', '_')}" / SYNTH_PMCID,
            claim_specs=[
                {"figure_or_table": s1_fot, "rests_on": "both"},
                {"figure_or_table": "FigS1a", "rests_on": "both"},
            ],
        )
        _write_yaml(d_ok / "triage.yaml", _triage_with_figs([
            {"figure_id": "FigS1", "panels": []},
            {"figure_id": "FigS1a", "panels": []},
        ]))
        uid_ok = cut_paper_file(d_ok, repo_root=REPO_ROOT)["units_doc"]["units"][0]["unit_id"]
        res_ok = check_unit(d_ok, uid_ok, text_file=txt_ok, fetch=False, repo_root=REPO_ROOT)
        assert res_ok["result"] == "passed", res_ok["errors"]

        # Standalone FigS1 with FigS1(A) / Figure S1(A) passes as well.
        d_solo, txt_solo = _build_synth_entry(
            tmp_path / f"r2_f1d_solo_{s1_fot.replace(' ', '_')}" / SYNTH_PMCID,
            claim_specs=[{"figure_or_table": s1_fot, "rests_on": "both"}],
        )
        _write_yaml(d_solo / "triage.yaml", _triage_with_figs([{"figure_id": "FigS1", "panels": ["A"]}]))
        uid_solo = cut_paper_file(d_solo, repo_root=REPO_ROOT)["units_doc"]["units"][0]["unit_id"]
        res_solo = check_unit(d_solo, uid_solo, text_file=txt_solo, fetch=False, repo_root=REPO_ROOT)
        assert res_solo["result"] == "passed", res_solo["errors"]

    # R2-F1e: Suffixed figure panel validation on canonical spellings like "Figure 1a(Z)" / "Fig 1a(Z)".
    for bad_fot in ("Figure 1a(Z)", "Fig 1a(Z)"):
        dp, txtp = _build_synth_entry(
            tmp_path / f"r2_f1e_bad_{bad_fot.replace(' ', '_')}" / SYNTH_PMCID,
            claim_specs=[{"figure_or_table": bad_fot, "rests_on": "both"}],
        )
        _write_yaml(dp / "triage.yaml", _triage_with_figs([{"figure_id": "Fig1a", "panels": ["A"]}]))
        uidp = cut_paper_file(dp, repo_root=REPO_ROOT)["units_doc"]["units"][0]["unit_id"]
        rp = check_unit(dp, uidp, text_file=txtp, fetch=False, repo_root=REPO_ROOT)
        assert rp["result"] == "refused"
        assert any("['Z']" in e for e in rp["errors"])

    dp_ok, txtp_ok = _build_synth_entry(
        tmp_path / "r2_f1e_ok" / SYNTH_PMCID,
        claim_specs=[{"figure_or_table": "Figure 1a(A)", "rests_on": "both"}],
    )
    _write_yaml(dp_ok / "triage.yaml", _triage_with_figs([{"figure_id": "Fig1a", "panels": ["A"]}]))
    uidp_ok = cut_paper_file(dp_ok, repo_root=REPO_ROOT)["units_doc"]["units"][0]["unit_id"]
    rp_ok = check_unit(dp_ok, uidp_ok, text_file=txtp_ok, fetch=False, repo_root=REPO_ROOT)
    assert rp_ok["result"] == "passed", rp_ok["errors"]

    # Suffixed supplementary figure panel validation on canonical spellings.
    ds_bad, txts_bad = _build_synth_entry(
        tmp_path / "r2_f1e_supp_bad" / SYNTH_PMCID,
        claim_specs=[{"figure_or_table": "Supplementary Fig. S1a(Z)", "rests_on": "both"}],
    )
    _write_yaml(ds_bad / "triage.yaml", _triage_with_figs([{"figure_id": "FigS1a", "panels": ["A"]}]))
    uids_bad = cut_paper_file(ds_bad, repo_root=REPO_ROOT)["units_doc"]["units"][0]["unit_id"]
    rs_bad = check_unit(ds_bad, uids_bad, text_file=txts_bad, fetch=False, repo_root=REPO_ROOT)
    assert rs_bad["result"] == "refused"
    assert any("['Z']" in e for e in rs_bad["errors"])

    ds_ok, txts_ok = _build_synth_entry(
        tmp_path / "r2_f1e_supp_ok" / SYNTH_PMCID,
        claim_specs=[{"figure_or_table": "Supplementary Fig. S1a(A)", "rests_on": "both"}],
    )
    _write_yaml(ds_ok / "triage.yaml", _triage_with_figs([{"figure_id": "FigS1a", "panels": ["A"]}]))
    uids_ok = cut_paper_file(ds_ok, repo_root=REPO_ROOT)["units_doc"]["units"][0]["unit_id"]
    rs_ok = check_unit(ds_ok, uids_ok, text_file=txts_ok, fetch=False, repo_root=REPO_ROOT)
    assert rs_ok["result"] == "passed", rs_ok["errors"]


def test_b1_check_units_refuses_not_checked_done_and_forwards_fetch_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _refuse_fetch(*_args: object, **_kwargs: object) -> bytes:
        raise paper_text.PaperTextError("network disabled in test")

    monkeypatch.setattr(paper_text, "_http_get", _refuse_fetch)

    entry_dir, txt_path = _build_synth_entry(
        tmp_path / "b1_forged" / SYNTH_PMCID,
        claim_specs=[{"figure_or_table": "Figure 1A", "quote": "This sentence is not in the paper at all."}],
    )
    _write_yaml(
        entry_dir / "triage.yaml",
        {
            "schema_version": "0.4",
            "paper_id": SYNTH_PMCID,
            "paper_kind": "research",
            "access_status": "open_access_reuse",
            "licence_label": "CC-BY-4.0",
            "figures": [{"figure_id": "Fig1", "panels": ["A"]}],
            "supplementary_tables": [],
            "accessions": [],
            "shared_contexts_and_models": {"contexts": [], "models": []},
            "main_findings": ["Finding 1."],
        },
    )
    cut_paper_file(entry_dir, repo_root=REPO_ROOT)
    units_doc = load_yaml_strict(entry_dir / "units.yaml", max_bytes=262_144)
    for u in units_doc["units"]:
        u["status"] = "done"
        u["last_checked_at"] = "2026-12-13T00:00:00Z"
        u["last_check_digest"] = _compute_unit_artifact_digest(entry_dir, u, repo_root=REPO_ROOT)
    _write_yaml(entry_dir / "units.yaml", units_doc)

    # Control: with text supplied, bad quote is refused.
    with_text = check_units_dir(entry_dir, text_file=txt_path, repo_root=REPO_ROOT)
    assert with_text["result"] == "refused"

    # B1: without text (fetch fails with PaperTextError or fetch=False), done units return not_checked -> refused!
    no_text = check_units_dir(entry_dir, repo_root=REPO_ROOT)
    assert no_text["result"] == "refused"
    assert set(no_text["unverified_units"]) == {u["unit_id"] for u in units_doc["units"]}
    assert any("unverified" in e for e in no_text["errors"])

    no_fetch = check_units_dir(entry_dir, fetch=False, repo_root=REPO_ROOT)
    assert no_fetch["result"] == "refused"
    assert set(no_fetch["unverified_units"]) == {u["unit_id"] for u in units_doc["units"]}

    assert cli.main(["check-units", str(entry_dir)]) == 1
    assert "unverified" in capsys.readouterr().out
    assert cli.main(["check-units", str(entry_dir), "--no-fetch"]) == 1
    capsys.readouterr()

    # Verify --fetch and --verify-licence are exposed and forwarded by `a4b check-units`.
    seen_calls: list[dict[str, Any]] = []

    def _fake_check_units_dir(paper_dir: str | Path, **kwargs: Any) -> dict[str, Any]:
        seen_calls.append({"paper_dir": str(paper_dir), **kwargs})
        return {"result": "passed", "errors": [], "unverified_units": [], "summary": {"total_units": 0}}

    monkeypatch.setattr("a4b.triage.check_units_dir", _fake_check_units_dir)
    assert cli.main(["check-units", str(entry_dir), "--fetch", "--verify-licence"]) == 0
    capsys.readouterr()
    assert seen_calls[-1]["fetch"] is True
    assert seen_calls[-1]["verify_licence"] is True
    assert cli.main(["check-units", str(entry_dir), "--no-fetch"]) == 0
    capsys.readouterr()
    assert seen_calls[-1]["fetch"] is False
    assert seen_calls[-1]["verify_licence"] is False


def test_f8_blocked_raw_only_auxiliary_does_not_deadlock_paper_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entry_dir, txt_path = _build_synth_entry(
        tmp_path / "f8_raw_only" / SYNTH_PMCID,
        claim_specs=[{"figure_or_table": "Figure 1A", "rests_on": "both"}],
    )
    triage_doc = {
        "schema_version": "0.4",
        "paper_id": SYNTH_PMCID,
        "paper_kind": "research",
        "access_status": "open_access_reuse",
        "licence_label": "CC-BY-4.0",
        "figures": [{"figure_id": "Fig1", "panels": ["A"]}],
        "supplementary_tables": [],
        "accessions": [
            {
                "accession_id": "SRP000150",
                "deposit_kind": "raw_only",
                "size_mb": 10.0,
                "reanalysis_candidate": True,
                "repository": "SRA",
            }
        ],
        "shared_contexts_and_models": {"contexts": [], "models": []},
        "main_findings": ["Finding 1."],
    }
    _write_yaml(entry_dir / "triage.yaml", triage_doc)
    units_doc = cut_paper_file(entry_dir, repo_root=REPO_ROOT)["units_doc"]
    slice_uid = next(u["unit_id"] for u in units_doc["units"] if u["kind"] == "claims_slice")
    aux_uid = next(u["unit_id"] for u in units_doc["units"] if u["kind"] == "auxiliary_data")
    pc_uid = next(u["unit_id"] for u in units_doc["units"] if u["kind"] == "paper_check")

    assert check_unit(entry_dir, slice_uid, text_file=txt_path, fetch=False, update_status=True, repo_root=REPO_ROOT)["result"] == "passed"

    # Canonical blocked raw_only auxiliary unit must NOT deadlock paper_check.
    pc_res = check_unit(entry_dir, pc_uid, text_file=txt_path, fetch=False, update_status=True, repo_root=REPO_ROOT)
    assert pc_res["result"] == "passed", pc_res["errors"]
    assert pc_res["updated"] is True
    assert len(pc_res["blocked_auxiliary_units"]) == 1
    assert pc_res["blocked_auxiliary_units"][0]["unit_id"] == aux_uid
    assert pc_res["blocked_auxiliary_units"][0]["disposition"] == "raw_only_unreanalyzable"

    # Owner Ruling 64(b): `check-units --allow-open-units` passes and accounts for blocked aux unit,
    # while strict `check-units` without `--allow-open-units` reports the incomplete blocked unit.
    partial_res = check_units_dir(entry_dir, text_file=txt_path, allow_open_units=True, repo_root=REPO_ROOT)
    assert partial_res["result"] == "passed", partial_res["errors"]
    assert partial_res["summary"]["by_status"]["done"] == 2
    assert partial_res["summary"]["by_status"]["blocked"] == 1
    assert partial_res["summary"]["blocked_units"][0]["unit_id"] == aux_uid
    assert partial_res["summary"]["blocked_units"][0]["kind"] == "auxiliary_data"
    assert partial_res["summary"]["blocked_units"][0]["disposition"] == "raw_only_unreanalyzable"

    strict_res = check_units_dir(entry_dir, text_file=txt_path, allow_open_units=False, repo_root=REPO_ROOT)
    assert strict_res["result"] == "refused"
    assert any("remain incomplete" in e for e in strict_res["errors"])

    assert cli.main(["check-units", str(entry_dir), "--text", str(txt_path), "--allow-open-units"]) == 0
    cli_out = capsys.readouterr().out
    assert "BLOCKED" in cli_out and aux_uid in cli_out

    # merge_work_units preserves done paper_check over unchanged blocked auxiliary_data unit.
    current_units = load_yaml_strict(entry_dir / "units.yaml", max_bytes=262_144)
    merged, dg_rep = merge_work_units(current_units, cut_paper_units(triage_doc, repo_root=REPO_ROOT), repo_root=REPO_ROOT)
    assert pc_uid not in dg_rep["downgraded_units"]
    assert next(u for u in merged["units"] if u["unit_id"] == pc_uid)["status"] == "done"

    # Non-auxiliary blocked units (e.g. a blocked claims_slice) still block paper_check!
    current_units["units"][0]["status"] = "blocked"
    current_units["units"][0]["blocker"] = "uncovered_rule"
    current_units["units"][0]["blocker_detail"] = "rule gap"
    current_units["units"][0]["last_checked_at"] = None
    current_units["units"][0]["last_check_digest"] = None
    assert any("status 'done' while dependency" in e for e in validate_work_units(current_units, repo_root=REPO_ROOT))


def test_f1_slice_content_checks_digest_and_triage_target_guards(tmp_path: Path) -> None:
    # 1. Quote check on open_access_reuse slice.
    q_dir, q_txt = _build_synth_entry(
        tmp_path / "f1_quote" / SYNTH_PMCID,
        claim_specs=[{"figure_or_table": "Figure 1A", "quote": "This fabricated quote is absent from paper text."}],
    )
    _write_yaml(
        q_dir / "triage.yaml",
        {
            "schema_version": "0.4",
            "paper_id": SYNTH_PMCID,
            "paper_kind": "research",
            "access_status": "open_access_reuse",
            "licence_label": "CC-BY-4.0",
            "figures": [{"figure_id": "Fig1", "panels": ["A"]}],
            "supplementary_tables": [],
            "accessions": [],
            "shared_contexts_and_models": {"contexts": [], "models": []},
            "main_findings": ["Finding 1."],
        },
    )
    q_uid = cut_paper_file(q_dir, repo_root=REPO_ROOT)["units_doc"]["units"][0]["unit_id"]
    q_res = check_unit(q_dir, q_uid, text_file=q_txt, fetch=False, repo_root=REPO_ROOT)
    assert q_res["result"] == "refused"

    # 2. Copied-text check and 8-word short_anchor cap on non-reuse (closed_access) slice.
    sha = canonical_sentence_sha256(SYNTH_QUOTE)
    good_anchor = canonical_short_anchor(SYNTH_QUOTE)
    nr_dir, nr_txt = _build_synth_entry(
        tmp_path / "f1_nonreuse" / SYNTH_PMCID_ALT,
        pmcid=SYNTH_PMCID_ALT,
        access_status="closed_access",
        claim_specs=[
            {
                "figure_or_table": "Figure 1A",
                "rests_on": "text",
                "sentence_sha256": sha,
                "short_anchor": " ".join(SYNTH_QUOTE.split()[:9]),
            }
        ],
    )
    _write_yaml(
        nr_dir / "triage.yaml",
        {
            "schema_version": "0.4",
            "paper_id": SYNTH_PMCID_ALT,
            "paper_kind": "research",
            "access_status": "closed_access",
            "figures": [{"figure_id": "Fig1", "panels": ["A"]}],
            "supplementary_tables": [],
            "accessions": [],
            "shared_contexts_and_models": {"contexts": [], "models": []},
            "main_findings": ["Finding 1."],
        },
    )
    nr_uid = cut_paper_file(nr_dir, repo_root=REPO_ROOT)["units_doc"]["units"][0]["unit_id"]
    anchor_res = check_unit(nr_dir, nr_uid, text_file=nr_txt, fetch=False, repo_root=REPO_ROOT)
    assert anchor_res["result"] == "refused"
    assert any("short_anchor" in e or "8" in e for e in anchor_res["errors"])

    claims_doc = load_yaml_strict(nr_dir / "claims.yaml", max_bytes=262_144)
    claims_doc["claims"][0]["locator"]["short_anchor"] = good_anchor
    claims_doc["claims"][0]["notes"] = SYNTH_QUOTE
    _write_yaml(nr_dir / "claims.yaml", claims_doc)
    copied_res = check_unit(nr_dir, nr_uid, text_file=nr_txt, fetch=False, repo_root=REPO_ROOT)
    assert copied_res["result"] == "refused"
    assert any("consecutive words" in e for e in copied_res["errors"])

    # Clean notes -> slice passes & becomes done; modifying claims.yaml alone invalidates slice digest (even with verify_done=False).
    claims_doc["claims"][0]["notes"] = "Paraphrased fixture summary."
    _write_yaml(nr_dir / "claims.yaml", claims_doc)
    assert check_unit(nr_dir, nr_uid, text_file=nr_txt, fetch=False, update_status=True, repo_root=REPO_ROOT)["result"] == "passed"
    claims_doc["claims"][0]["notes"] = "Modified after slice check."
    _write_yaml(nr_dir / "claims.yaml", claims_doc)
    post_edit = check_units_dir(nr_dir, text_file=nr_txt, verify_done=False, allow_open_units=True, repo_root=REPO_ROOT)
    assert post_edit["result"] == "refused"
    assert any("last_check_digest" in e for e in post_edit["errors"])

    # 3. validate_triage target_figure and author_results/summary_statistics table_id checks.
    bad_tf = _sample_triage()
    bad_tf["supplementary_tables"].append(
        {"table_id": "Table S99", "description": "orphan source", "contents_kind": "figure_source_data", "target_figure": "Fig99"}
    )
    assert any("target_figure" in e for e in validate_triage(bad_tf, repo_root=REPO_ROOT))

    bad_tid = _sample_triage()
    bad_tid["supplementary_tables"].append(
        {"table_id": "Table S99", "description": "bad id with space", "contents_kind": "author_results"}
    )
    assert any("table_id" in e for e in validate_triage(bad_tid, repo_root=REPO_ROOT))
