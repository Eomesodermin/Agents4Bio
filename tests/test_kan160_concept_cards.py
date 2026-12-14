"""Tests for KAN-160 Phase 2 Concept Cards schema, registry, compiler, CLI, CI gate, and web pages."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re
import shutil
import sqlite3
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from a4b.claim_identity import (  # noqa: E402
    _resolve_concept_label_ids,
    claim_node,
    claim_thing,
    explain_claim_equivalence,
)
from a4b.cli import main as cli_main  # noqa: E402
from a4b.concepts import (  # noqa: E402
    ConceptCardError,
    is_concept_blocklisted_or_short,
    load_concept_cards,
    normalize_concept_label,
    read_concept_card_file,
    validate_concept_card,
)
from a4b.map_sqlite import _create_schema as _create_map_schema  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import validate_entry  # noqa: E402
from a4b.server.fts import ALLOWED_SEARCH_KINDS, build_fts_index, query_fts_search  # noqa: E402
from a4b.server.node_ids import is_valid_node_id  # noqa: E402
from a4b.site import claims_map, claims_map_input  # noqa: E402
import a4b.term_proposals as tp  # noqa: E402


def _load_script_module(rel_path: str, mod_name: str):
    path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_web_module(rel_path: str, mod_name: str):
    return _load_script_module(rel_path, mod_name)


def _write_yaml(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return path


def _valid_concept_payload(
    *,
    concept_id: str = "CONCEPT:ANTAGONISTIC_PLEIOTROPY",
    name: str = "antagonistic pleiotropy",
    status: str = "accepted",
    short_definition: str = (
        "Evolutionary genetic tradeoff in which alleles enhancing early-life fitness or fecundity "
        "impose late-life survival costs after selection strength declines."
    ),
    synonyms: list[str] | None = None,
    superseded_by: str | None = None,
) -> dict:
    doc: dict = {
        "concept_id": concept_id,
        "name": name,
        "short_definition": short_definition,
        "status": status,
        "source": {
            "citation": "Williams GC (1957). Pleiotropy, natural selection, and the evolution of senescence. Evolution 11(4):398-411.",
            "identifier_type": "doi",
            "identifier": "10.1111/j.1558-5646.1957.tb02911.x",
            "year": 1957,
        },
        "applicable_modalities": ["OBI:0000070", "EFO:0004340"],
        "provenance": {
            "proposed_in_paper": "PMC1111111",
            "proposed_by": "testuser_hidden",
            "proposal_issue": 42,
            "created_at": "2026-12-11",
        },
    }
    if synonyms is not None:
        doc["synonyms"] = synonyms
    if superseded_by is not None:
        doc["superseded_by"] = superseded_by
    return doc


def _minimal_paper_entry(
    paper_dir: Path,
    *,
    paper_id: str,
    title: str = "Concept paper",
    license_id: str = "CC-BY-4.0",
    access_status: str = "open_access_reuse",
    year: int = 2023,
    claims: list[dict],
) -> Path:
    paper_dir.mkdir(parents=True, exist_ok=True)
    _write_yaml(
        paper_dir / "paper.yaml",
        {
            "schema_version": "0.4",
            "registry_version": "2026.12.ensembl-verified-v0.2",
            "paper_id": paper_id,
            "kind": "research",
            "pmcid": paper_id,
            "pmid": "12345678",
            "doi": f"10.1000/{paper_id.lower()}",
            "title": title,
            "year": year,
            "journal": "Test Journal",
            "access_status": access_status,
            "license": license_id,
            "retracted": False,
            "provenance": {
                "contributor": "testuser",
                "agent": "test",
                "model": "test",
            },
        },
    )
    _write_yaml(
        paper_dir / "experiments.yaml",
        {
            "schema_version": "0.4",
            "paper_id": paper_id,
            "models": [],
            "contexts": [
                {
                    "context_id": "ctx1",
                    "taxon": "NCBITaxon:7227",
                    "anatomy": [],
                    "cell_type": [],
                    "model_system": "animal_in_vivo",
                    "sex": "mixed",
                    "age_or_stage": "adult",
                    "disease_state": None,
                }
            ],
            "experiments": [
                {
                    "experiment_id": f"{paper_id}.e01",
                    "locator": "Results",
                    "assay": "OBI:0000070",
                    "design": "in_silico_reanalysis",
                    "context_id": "ctx1",
                    "reported_n": 40,
                    "reported_unit": "animal",
                    "data_availability": {"kind": "not_deposited", "accession_or_file": None},
                    "datasets": [
                        {
                            "use": "reused",
                            "described_as": "Wild-type fruit fly cohort",
                            "source_kind": "web_tool",
                            "locatable": False,
                        }
                    ],
                }
            ],
        },
    )
    norm_claims = []
    for idx, raw_cl in enumerate(claims, start=1):
        cl = dict(raw_cl)
        cid = str(cl.get("claim_id") or f"c{idx:02d}")
        if not cid.startswith(f"{paper_id}."):
            cid = f"{paper_id}.{cid}"
        cl["claim_id"] = cid
        if isinstance(cl.get("supported_by_claims"), list):
            cl["supported_by_claims"] = [
                sc if str(sc).startswith(f"{paper_id}.") else f"{paper_id}.{sc}"
                for sc in cl["supported_by_claims"]
            ]
        cl.setdefault("significance", "significant")
        cl.setdefault("asserted_strength", "associational")
        cl.setdefault("author_certainty", "demonstrated")
        cl.setdefault("backed_by", [f"{paper_id}.e01"])
        norm_claims.append(cl)
    _write_yaml(
        paper_dir / "claims.yaml",
        {
            "schema_version": "0.4",
            "paper_id": paper_id,
            "claims": norm_claims,
        },
    )
    return paper_dir


def _copy_concepts_sandbox(tmp_path: Path) -> Path:
    sandbox = tmp_path / "repo"
    sandbox.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "concepts", sandbox / "concepts")
    shutil.copytree(REPO_ROOT / "registry", sandbox / "registry")
    shutil.copytree(REPO_ROOT / "schema", sandbox / "schema")
    (sandbox / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / "scripts" / "check_path_leaks.py", sandbox / "scripts" / "check_path_leaks.py")
    allowlist = REPO_ROOT / "scripts" / "path_leak_allowlist.json"
    if allowlist.is_file():
        shutil.copy2(allowlist, sandbox / "scripts" / "path_leak_allowlist.json")
    return sandbox


def test_repo_concept_cards_load_and_grandfathered_seed_valid() -> None:
    cards = load_concept_cards(REPO_ROOT / "concepts", repo_root=REPO_ROOT)
    by_id = {c["concept_id"]: c for c in cards}
    assert "CONCEPT:ATF4_STRESS_AXIS" in by_id
    assert by_id["CONCEPT:ATF4_STRESS_AXIS"]["grandfathered"] is True
    assert by_id["CONCEPT:ATF4_STRESS_AXIS"]["status"] == "accepted"

    assert "CONCEPT:SYNTHETIC_LETHALITY" in by_id
    assert by_id["CONCEPT:SYNTHETIC_LETHALITY"]["grandfathered"] is False
    assert by_id["CONCEPT:SYNTHETIC_LETHALITY"]["status"] == "accepted"

    assert "CONCEPT:ANTAGONISTIC_PLEIOTROPY" in by_id
    assert by_id["CONCEPT:ANTAGONISTIC_PLEIOTROPY"]["grandfathered"] is False
    assert by_id["CONCEPT:ANTAGONISTIC_PLEIOTROPY"]["status"] == "accepted"


def test_concept_card_validation_and_hostile_inputs(tmp_path: Path) -> None:
    concepts_dir = tmp_path / "concepts"
    concepts_dir.mkdir()

    # AliasUsed rejection
    alias_file = concepts_dir / "alias_test.yaml"
    alias_file.write_text(
        "concept_id: &cid CONCEPT:ALIAS_TEST\nname: &nm alias testing\n"
        "short_definition: Test alias rejection.\nstatus: proposed\n"
        "source: {citation: X, identifier_type: doi, identifier: 10.1000/x, year: 2020}\n"
        "provenance: {proposed_in_paper: PMC1, proposed_by: u, proposal_issue: 1, created_at: '2026-12-01'}\n"
        "synonyms: [*nm]\n",
        encoding="utf-8",
    )
    with pytest.raises(ConceptCardError, match="alias"):
        read_concept_card_file(alias_file, repo_root=REPO_ROOT)

    # Symlink rejection
    real_card = _write_yaml(concepts_dir / "real_card.yaml", _valid_concept_payload(
        concept_id="CONCEPT:REAL_CARD", name="real test concept"
    ))
    sym_card = concepts_dir / "sym_card.yaml"
    sym_card.symlink_to(real_card)
    with pytest.raises(ConceptCardError, match="symlink"):
        read_concept_card_file(sym_card, repo_root=REPO_ROOT)

    # Size bound rejection (> 5 MB)
    huge_file = concepts_dir / "huge_card.yaml"
    huge_file.write_bytes(b"a" * 5_000_050)
    with pytest.raises(ConceptCardError, match="exceeds"):
        read_concept_card_file(huge_file, repo_root=REPO_ROOT)

    # Filename mismatch
    with pytest.raises(ConceptCardError, match="filename"):
        validate_concept_card(
            _valid_concept_payload(),
            filename="wrong_name.yaml",
            repo_root=REPO_ROOT,
        )

    # Forbidden bidi/control character
    with pytest.raises(ConceptCardError, match="forbidden"):
        validate_concept_card(
            _valid_concept_payload(name="antagonistic\u202epleiotropy"),
            filename="antagonistic_pleiotropy.yaml",
            repo_root=REPO_ROOT,
        )

    # Blocklisted or <= 4-char token guard
    assert is_concept_blocklisted_or_short("control")
    assert is_concept_blocklisted_or_short("mTOR")
    for bad_name in ("control", "ISR", "WT"):
        with pytest.raises(ConceptCardError, match=r"(blocklisted|too short)"):
            validate_concept_card(
                _valid_concept_payload(concept_id="CONCEPT:BAD_NAME", name=bad_name),
                filename="bad_name.yaml",
                repo_root=REPO_ROOT,
            )

    # Deprecated requires superseded_by and cannot self-reference
    with pytest.raises(ConceptCardError, match="superseded_by"):
        validate_concept_card(
            _valid_concept_payload(status="deprecated"),
            filename="antagonistic_pleiotropy.yaml",
            repo_root=REPO_ROOT,
        )
    with pytest.raises(ConceptCardError, match="itself"):
        validate_concept_card(
            _valid_concept_payload(status="deprecated", superseded_by="CONCEPT:ANTAGONISTIC_PLEIOTROPY"),
            filename="antagonistic_pleiotropy.yaml",
            repo_root=REPO_ROOT,
        )

    # Cross-card edit-distance-1 synonym collision
    col_dir = tmp_path / "collision"
    col_dir.mkdir()
    _write_yaml(
        col_dir / "synthetic_lethality.yaml",
        _valid_concept_payload(
            concept_id="CONCEPT:SYNTHETIC_LETHALITY",
            name="synthetic lethality",
        ),
    )
    _write_yaml(
        col_dir / "other_lethality.yaml",
        _valid_concept_payload(
            concept_id="CONCEPT:OTHER_LETHALITY",
            name="synthetic lethalty",  # edit distance 1
        ),
    )
    with pytest.raises(ConceptCardError, match="edit-distance 1"):
        load_concept_cards(col_dir, repo_root=REPO_ROOT)


def test_dynamic_registry_loading_and_proposed_lookup_behavior(tmp_path: Path, capsys, monkeypatch) -> None:
    sandbox = _copy_concepts_sandbox(tmp_path)
    _write_yaml(
        sandbox / "concepts" / "new_stress_axis.yaml",
        _valid_concept_payload(
            concept_id="CONCEPT:NEW_STRESS_AXIS",
            name="new stress axis",
            status="proposed",
            synonyms=["novel stress axis"],
        ),
    )
    reg = Registry.load(sandbox)
    try:
        # Accepted concepts are registered
        ap = reg.get("CONCEPT:ANTAGONISTIC_PLEIOTROPY")
        assert ap is not None
        assert ap["type"] == "concept"
        hits = reg.lookup("antagonistic pleiotropy", kind="concept")
        assert any(h["id"] == "CONCEPT:ANTAGONISTIC_PLEIOTROPY" for h in hits)

        # Proposed concept is NOT valid as an accepted registry ID yet
        assert reg.get("CONCEPT:NEW_STRESS_AXIS") is None
        prop_hits = reg.lookup("novel stress axis", kind="concept")
        assert list(prop_hits) == []
        assert any("CONCEPT:NEW_STRESS_AXIS" in msg and "proposed" in msg for msg in prop_hits.notices)
    finally:
        reg.close()

    # CLI `a4b lookup` surfaces pending proposed concepts while returning accepted ones cleanly
    monkeypatch.chdir(sandbox)
    rc = cli_main(["lookup", "--kind", "concept", "novel stress axis"])
    assert rc == 0
    out = capsys.readouterr()
    assert "CONCEPT:NEW_STRESS_AXIS" in out.out
    assert "proposed" in out.out


def test_format_04_schema_allows_concept_only_in_sanctioned_slots(tmp_path: Path) -> None:
    reg = Registry.load(REPO_ROOT)
    try:
        # Valid accepted CONCEPT: ID
        p1 = _minimal_paper_entry(
            tmp_path / "PMC9000001",
            paper_id="PMC9000001",
            claims=[
                {
                    "claim_id": "c1",
                    "claim_type": "qualitative_result",
                    "subject": {"kind": "concept", "id": "CONCEPT:ANTAGONISTIC_PLEIOTROPY", "label": "antagonistic pleiotropy"},
                    "predicate": "positively_associated_with",
                    "object": {"kind": "disease", "id": "MONDO:0004975", "label": "Alzheimer disease"},
                    "direction": "increase",
                    "comparison": {"type": "two_group", "comparator": {"label": "control lines"}},
                    "context_id": "ctx1",
                    "rests_on": "text",
                    "locator": {"section": "Results", "quote": "Antagonistic pleiotropy increased early growth."},
                }
            ],
        )
        assert validate_entry(p1, repo_root=REPO_ROOT, reg=reg, skip_registry=False) == []

        # Valid label-only unaccepted concept (Decision #2: omit id when unaccepted)
        p2 = _minimal_paper_entry(
            tmp_path / "PMC9000002",
            paper_id="PMC9000002",
            claims=[
                {
                    "claim_id": "c0",
                    "claim_type": "qualitative_result",
                    "subject": {"kind": "disease", "id": "MONDO:0004975", "label": "Alzheimer disease"},
                    "predicate": "positively_associated_with",
                    "object": {"kind": "measured_outcome", "label": "late survival"},
                    "direction": "increase",
                    "comparison": {"type": "two_group", "comparator": {"label": "control lines"}},
                    "context_id": "ctx1",
                    "rests_on": "text",
                    "locator": {"section": "Results", "quote": "Result supporting interpretation."},
                },
                {
                    "claim_id": "c1",
                    "claim_type": "interpretation",
                    "subject": {"kind": "concept", "label": "unaccepted aging axis"},
                    "predicate": "positively_associated_with",
                    "object": {"kind": "disease", "id": "MONDO:0004975", "label": "Alzheimer disease"},
                    "direction": "increase",
                    "comparison": {"type": "two_group", "comparator": {"label": "control lines"}},
                    "context_id": "ctx1",
                    "rests_on": "text",
                    "supported_by_claims": ["c0"],
                    "locator": {"section": "Discussion", "quote": "This suggests an unaccepted aging axis."},
                },
            ],
        )
        assert validate_entry(p2, repo_root=REPO_ROOT, reg=reg, skip_registry=False) == []

        # Rejected: unaccepted CONCEPT:PROPOSED_CARD ID in claims.yaml
        p3 = _minimal_paper_entry(
            tmp_path / "PMC9000003",
            paper_id="PMC9000003",
            claims=[
                {
                    "claim_id": "c1",
                    "claim_type": "qualitative_result",
                    "subject": {"kind": "concept", "id": "CONCEPT:UNACCEPTED_AXIS", "label": "unaccepted axis"},
                    "predicate": "positively_associated_with",
                    "object": {"kind": "disease", "id": "MONDO:0004975", "label": "Alzheimer disease"},
                    "direction": "increase",
                    "comparison": {"type": "two_group", "comparator": {"label": "control lines"}},
                    "context_id": "ctx1",
                    "rests_on": "text",
                    "locator": {"section": "Results", "quote": "Unaccepted ID should fail."},
                }
            ],
        )
        errs_unacc = validate_entry(p3, repo_root=REPO_ROOT, reg=reg, skip_registry=False)
        assert any("CONCEPT:UNACCEPTED_AXIS" in e for e in errs_unacc)

        # Rejected by JSON schema: kind: concept on perturbation action entity
        p4 = _minimal_paper_entry(
            tmp_path / "PMC9000004",
            paper_id="PMC9000004",
            claims=[
                {
                    "claim_id": "c1",
                    "claim_type": "qualitative_result",
                    "subject": {
                        "action": "overexpression",
                        "entity": {"kind": "concept", "id": "CONCEPT:ANTAGONISTIC_PLEIOTROPY", "label": "antagonistic pleiotropy"},
                    },
                    "predicate": "increases",
                    "object": {"kind": "disease", "id": "MONDO:0004975", "label": "Alzheimer disease"},
                    "direction": "increase",
                    "comparison": {"type": "categorical", "comparator": {"label": "control lines"}},
                    "context_id": "ctx1",
                    "rests_on": "text",
                    "locator": {"section": "Results", "quote": "Should fail perturbation schema."},
                }
            ],
        )
        errs_pert = validate_entry(p4, repo_root=REPO_ROOT, reg=reg, skip_registry=False)
        assert errs_pert

        # Rejected by JSON schema: kind: concept on conditions[].entity & measures
        p5 = _minimal_paper_entry(
            tmp_path / "PMC9000005",
            paper_id="PMC9000005",
            claims=[
                {
                    "claim_id": "c1",
                    "claim_type": "qualitative_result",
                    "subject": {"kind": "disease", "id": "MONDO:0004975", "label": "Alzheimer disease"},
                    "predicate": "positively_associated_with",
                    "object": {"kind": "measured_outcome", "label": "fitness", "measures": {"kind": "concept", "label": "antagonistic pleiotropy"}},
                    "direction": "increase",
                    "comparison": {"type": "categorical", "comparator": {"label": "control lines"}},
                    "conditions": [{"role": "background", "entity": {"kind": "concept", "label": "antagonistic pleiotropy"}}],
                    "context_id": "ctx1",
                    "rests_on": "text",
                    "locator": {"section": "Results", "quote": "Should fail condition/measures schema."},
                }
            ],
        )
        errs_cm = validate_entry(p5, repo_root=REPO_ROOT, reg=reg, skip_registry=False)
        assert errs_cm
    finally:
        reg.close()


def test_b1_resolve_concept_label_ids_and_tiering(tmp_path: Path) -> None:
    sandbox = _copy_concepts_sandbox(tmp_path)
    reg = Registry.load(sandbox)
    try:
        # B1 regression guard: _resolve_concept_label_ids resolves accepted names & aliases BEFORE per_paper
        assert _resolve_concept_label_ids(reg, "antagonistic pleiotropy") == ("CONCEPT:ANTAGONISTIC_PLEIOTROPY",)
        assert _resolve_concept_label_ids(reg, "antagonistic-pleiotropy") == ("CONCEPT:ANTAGONISTIC_PLEIOTROPY",)
        assert _resolve_concept_label_ids(reg, "synthetic lethality") == ("CONCEPT:SYNTHETIC_LETHALITY",)
        # Short / blocklisted stays empty
        assert _resolve_concept_label_ids(reg, "ISR") == ()
        assert _resolve_concept_label_ids(reg, "control") == ()

        # Label-only vs explicit ID resolve to identical canonical key & has_id=True, per_paper=False
        lbl_only = {"kind": "concept", "label": "antagonistic pleiotropy"}
        explicit = {"kind": "concept", "id": "CONCEPT:ANTAGONISTIC_PLEIOTROPY", "label": "antagonistic pleiotropy"}
        assert claim_thing(reg, lbl_only, resolve_concept_labels=True) == (
            "concept",
            "CONCEPT:ANTAGONISTIC_PLEIOTROPY",
            "Antagonistic pleiotropy",
            True,
            False,
        )
        assert claim_thing(reg, explicit, resolve_concept_labels=True) == claim_thing(
            reg, lbl_only, resolve_concept_labels=True
        )
        # Without resolve_concept_labels flag, label-only stays per-paper (per CLAIM_STRICT_ID_KINDS)
        assert claim_thing(reg, lbl_only, resolve_concept_labels=False)[3:] == (False, True)
        # Unknown concept stays paper-scoped even with resolve_concept_labels=True
        unknown = {"kind": "concept", "label": "unknown longevity construct"}
        node_unk = claim_node(reg, unknown, "PMC9000001", resolve_concept_labels=True)
        assert node_unk["has_registry_id"] is False
        assert node_unk["id"].startswith("PMC9000001:concept:")

        # Equivalence explanation: explicit + label-only result claims form edge; interpretation-only stays conceptual_backing
        ctx = {
            "context_id": "ctx1",
            "model_id": "m1",
            "taxon": "NCBITaxon:7227",
            "anatomy": [],
            "cell_type": [],
            "model_system": "animal_in_vivo",
        }
        c_res_a = {
            "claim_type": "qualitative_result",
            "subject": explicit,
            "predicate": "positively_associated_with",
            "object": {"kind": "disease", "id": "MONDO:0004975", "label": "Alzheimer disease"},
            "direction": "increase",
            "comparison": {"type": "two_group", "comparator": {"label": "control lines"}},
            "context_id": "ctx1",
        }
        c_res_b = {**c_res_a, "subject": lbl_only}
        ev_res = explain_claim_equivalence(
            c_res_a, c_res_b, reg=reg, repo_root=sandbox,
            context_a=ctx, context_b=ctx, paper_id_a="PMC9000001", paper_id_b="PMC9000002",
        )
        assert ev_res["equivalent"] is True
        assert ev_res["would_form_edge"] is True

        c_interp_a = {**c_res_a, "claim_type": "interpretation"}
        c_interp_b = {**c_res_b, "claim_type": "interpretation"}
        ev_interp = explain_claim_equivalence(
            c_interp_a, c_interp_b, reg=reg, repo_root=sandbox,
            context_a=ctx, context_b=ctx, paper_id_a="PMC9000001", paper_id_b="PMC9000002",
        )
        assert ev_interp["equivalent"] is True
        assert ev_interp["would_form_edge"] is False

        # site.claims_map end-to-end: empirical conceptual pair -> operationalized_edge; interpretation-only -> conceptual_backing
        papers_dir = tmp_path / "papers"
        _minimal_paper_entry(
            papers_dir / "PMC9000011",
            paper_id="PMC9000011",
            claims=[
                {
                    "claim_id": "c_res1",
                    "claim_type": "qualitative_result",
                    "subject": explicit,
                    "predicate": "positively_associated_with",
                    "object": {"kind": "disease", "id": "MONDO:0004975", "label": "Alzheimer disease"},
                    "direction": "increase",
                    "comparison": {"type": "two_group", "comparator": {"label": "control lines"}},
                    "context_id": "ctx1",
                    "rests_on": "text",
                    "locator": {"section": "Results", "quote": "Result 1."},
                },
                {
                    "claim_id": "c_int1",
                    "claim_type": "interpretation",
                    "subject": {"kind": "concept", "id": "CONCEPT:SYNTHETIC_LETHALITY", "label": "synthetic lethality"},
                    "predicate": "positively_associated_with",
                    "object": {"kind": "disease", "id": "MONDO:0004975", "label": "Alzheimer disease"},
                    "direction": "increase",
                    "comparison": {"type": "two_group", "comparator": {"label": "control lines"}},
                    "context_id": "ctx1",
                    "rests_on": "text",
                    "supported_by_claims": ["c_res1"],
                    "locator": {"section": "Discussion", "quote": "Interpretation 1."},
                },
            ],
        )
        _minimal_paper_entry(
            papers_dir / "PMC9000012",
            paper_id="PMC9000012",
            claims=[
                {
                    "claim_id": "c_res2",
                    "claim_type": "qualitative_result",
                    "subject": lbl_only,  # resolved dynamically without editing papers/!
                    "predicate": "positively_associated_with",
                    "object": {"kind": "disease", "id": "MONDO:0004975", "label": "Alzheimer disease"},
                    "direction": "increase",
                    "comparison": {"type": "two_group", "comparator": {"label": "control lines"}},
                    "context_id": "ctx1",
                    "rests_on": "text",
                    "locator": {"section": "Results", "quote": "Result 2."},
                },
                {
                    "claim_id": "c_int2",
                    "claim_type": "interpretation",
                    "subject": {"kind": "concept", "label": "synthetic lethality"},  # resolved dynamically
                    "predicate": "positively_associated_with",
                    "object": {"kind": "disease", "id": "MONDO:0004975", "label": "Alzheimer disease"},
                    "direction": "increase",
                    "comparison": {"type": "two_group", "comparator": {"label": "control lines"}},
                    "context_id": "ctx1",
                    "rests_on": "text",
                    "supported_by_claims": ["c_res2"],
                    "locator": {"section": "Discussion", "quote": "Interpretation 2."},
                },
            ],
        )
        rows, years, left_out = claims_map_input(papers_dir, reg)
        cm = claims_map(rows, years, left_out, reg)
        by_src = {lk["source"]: lk for lk in cm["links"]}
        ap_link = by_src["concept:CONCEPT:ANTAGONISTIC_PLEIOTROPY"]
        assert ap_link["status"] == "edge"
        assert ap_link["is_conceptual"] is True
        assert ap_link["conceptual_tier"] == "operationalized_edge"
        assert ap_link["n_papers"] == 2

        sl_link = by_src["concept:CONCEPT:SYNTHETIC_LETHALITY"]
        assert sl_link["status"] == "claim"
        assert sl_link["is_conceptual"] is True
        assert sl_link["conceptual_tier"] == "conceptual_backing"
        assert sl_link["n_papers"] == 2
    finally:
        reg.close()


def test_concept_proposal_source_check_triage_and_ci_gate(tmp_path: Path, monkeypatch) -> None:
    sandbox = _copy_concepts_sandbox(tmp_path)
    reg = Registry.load(sandbox)
    try:
        # Mock CrossRef + EuropePMC HTTP helper so tests make zero live network requests
        def _fake_http_json(url: str):
            if "api.crossref.org" in url:
                if "preprint" in url:
                    return {"message": {"type": "posted-content", "subtype": "preprint"}}
                pub_yr = 1957 if "1957" in url or "tb02911" in url else 2021
                return {
                    "message": {
                        "type": "journal-article",
                        "published-print": {"date-parts": [[pub_yr, 5, 1]]},
                        "abstract": "Mitochondrial unfolded protein response coordinates organelle homeostasis.",
                    }
                }
            return {
                "resultList": {
                    "result": [
                        {
                            "pmcid": "PMC7654321",
                            "isOpenAccess": "Y",
                            "pubYear": "2021",
                            "abstractText": "Mitochondrial unfolded protein response coordinates organelle homeostasis.",
                        }
                    ]
                }
            }

        monkeypatch.setattr(tp, "_http_get_public_json", _fake_http_json)
        monkeypatch.setattr(
            tp,
            "fetch_open_access_text",
            lambda pmcid, _cache: ("Mitochondrial unfolded protein response coordinates organelle homeostasis and survival across tissues.", "oa"),
        )

        # Preprint DOI rejected
        with pytest.raises(tp.TermProposalError, match="preprint"):
            tp.verify_concept_source(
                {"citation": "Preprint X", "identifier_type": "doi", "identifier": "10.1000/preprint", "year": 2021},
                texts_to_scan=["Fresh paraphrased cellular protection mechanism definition."],
            )

        # >= 9 consecutive shared words rejected
        with pytest.raises(tp.TermProposalError, match="9 consecutive words"):
            tp.verify_concept_source(
                {"citation": "Article Y", "identifier_type": "doi", "identifier": "10.1000/ok", "year": 2021},
                texts_to_scan=["Mitochondrial unfolded protein response coordinates organelle homeostasis and survival across tissues."],
            )

        # Clean paraphrase passes
        ver = tp.verify_concept_source(
            {"citation": "Article Y", "identifier_type": "doi", "identifier": "10.1000/ok", "year": 2021},
            texts_to_scan=["Stress-responsive transcriptional remodeling restoring folding capacity within mitochondria."],
        )
        assert ver["full_text_checked"] is True
        assert ver["verified"] is True
        assert ver["published_year"] == 2021

        # suggest_term rejects <= 4-char or blocklisted concepts and already accepted concepts
        with pytest.raises(tp.TermProposalError, match="4 chars|blocklisted"):
            tp.suggest_term(
                pmcid="PMC9000001",
                kind="concept",
                label="UPR",
                proposal_type="new_concept_card",
                short_definition="Short acronym should fail.",
                source={"citation": "Y", "identifier_type": "doi", "identifier": "10.1000/ok", "year": 2021},
                reason="Needed across two stress papers.",
                sentence_sha256="a" * 64,
                short_anchor="The stress response was observed",
                access_status="open_access_reuse",
                dry_run=True,
                offline_force=True,
                reg=reg,
                repo_root=sandbox,
            )

        with pytest.raises(tp.TermProposalError, match="already resolves in local Registry"):
            tp.suggest_term(
                pmcid="PMC9000001",
                kind="concept",
                label="antagonistic pleiotropy",
                proposal_type="new_concept_card",
                short_definition="Tradeoff across early and late fitness.",
                source={"citation": "Williams 1957", "identifier_type": "doi", "identifier": "10.1111/j.1558-5646.1957.tb02911.x", "year": 1957},
                reason="Already exists.",
                sentence_sha256="b" * 64,
                short_anchor="Antagonistic pleiotropy observed",
                access_status="open_access_reuse",
                dry_run=True,
                offline_force=True,
                reg=reg,
                repo_root=sandbox,
            )

        dry = tp.suggest_term(
            pmcid="PMC9000001",
            kind="concept",
            label="mitohormetic signaling",
            proposal_type="new_concept_card",
            short_definition="Adaptive cellular resilience elicited by mild sub-lethal mitochondrial stress.",
            source={"citation": "Article Y", "identifier_type": "doi", "identifier": "10.1000/ok", "year": 2021},
            reason="Named across stress resistance studies.",
            sentence_sha256="c" * 64,
            short_anchor="Mild mitochondrial stress promotes resilience",
            access_status="open_access_reuse",
            dry_run=True,
            offline_force=True,
            reg=reg,
            repo_root=sandbox,
            verify_source=True,
        )
        assert dry["status"] == "dry_run"
        assert "new_concept_card" in dry["body"]
        assert "mitohormetic signaling" in dry["body"]
    finally:
        reg.close()

    # Triage classifies >=2 independent papers concept candidate as concept_card_ready
    triage_mod = _load_script_module("scripts/triage_term_proposals.py", "_test_triage_kan160")
    triage_res = triage_mod.triage_proposals(
        issues=[
            {
                "number": 101,
                "url": "https://github.com/org/repo/issues/101",
                "state": "open",
                "author": "alice",
                "labels": ["term-proposal"],
                "title": "Term proposal: mitohormetic signaling",
                "body": "### Paper\nPMC9000101\n### Kind\nconcept\n### Label\nmitohormetic signaling\n### Proposal type\nnew_concept_card\n",
                "items": [{"kind": "concept", "label": "mitohormetic signaling", "proposal_type": "new_concept_card", "pmcid": "PMC9000101"}],
                "pmcids": ["PMC9000101"],
            },
            {
                "number": 102,
                "url": "https://github.com/org/repo/issues/102",
                "state": "open",
                "author": "bob",
                "labels": ["term-proposal"],
                "title": "Term proposal: mitohormetic signaling",
                "body": "### Paper\nPMC9000102\n### Kind\nconcept\n### Label\nmitohormetic signaling\n### Proposal type\nnew_concept_card\n",
                "items": [{"kind": "concept", "label": "mitohormetic signaling", "proposal_type": "new_concept_card", "pmcid": "PMC9000102"}],
                "pmcids": ["PMC9000102"],
            },
        ],
        reg=Registry.load(sandbox),
        repo_root=sandbox,
    )
    assert triage_res["candidates"][0]["disposition"] == "concept_card_ready"

    # CI Concept Gate dispositions: auto_merge vs owner_review vs reject
    gate_mod = _load_script_module("scripts/ci_concept_gate.py", "_test_gate_kan160")
    pr_dir = tmp_path / "gate_concepts"
    shutil.copytree(REPO_ROOT / "concepts", pr_dir)
    _write_yaml(
        pr_dir / "mitohormetic_signaling.yaml",
        _valid_concept_payload(
            concept_id="CONCEPT:MITOHORMETIC_SIGNALING",
            name="mitohormetic signaling",
            short_definition="Adaptive cellular resilience elicited by mild sub-lethal mitochondrial stress.",
        ),
    )

    # 2 independent papers + open-access verified source -> auto_merge
    res_auto = gate_mod.evaluate_concept_pr(
        ["concepts/mitohormetic_signaling.yaml"],
        concepts_dir=pr_dir,
        base_concepts_dir=REPO_ROOT / "concepts",
        repo_root=REPO_ROOT,
        independent_papers_by_slug={"mitohormetic_signaling": {"PMC9000101", "PMC9000102"}},
        verify_sources=True,
        source_texts={"10.1111/j.1558-5646.1957.tb02911.x": "Completely distinct published text without matching nine word phrases."},
    )
    assert res_auto["disposition"] == "auto_merge"

    # Only 1 paper -> owner_review
    res_single = gate_mod.evaluate_concept_pr(
        ["concepts/mitohormetic_signaling.yaml"],
        concepts_dir=pr_dir,
        base_concepts_dir=REPO_ROOT / "concepts",
        repo_root=REPO_ROOT,
        independent_papers_by_slug={},
        verify_sources=False,
    )
    assert res_single["disposition"] == "owner_review"

    # Touches non-concept path -> owner_review
    res_outside = gate_mod.evaluate_concept_pr(
        ["concepts/mitohormetic_signaling.yaml", "src/a4b/site.py"],
        concepts_dir=pr_dir,
        repo_root=REPO_ROOT,
        verify_sources=False,
    )
    assert res_outside["disposition"] == "owner_review"

    # Verbatim 9-word overlap with proposing paper -> reject
    res_plag = gate_mod.evaluate_concept_pr(
        ["concepts/mitohormetic_signaling.yaml"],
        concepts_dir=pr_dir,
        repo_root=REPO_ROOT,
        proposing_paper_texts={
            "PMC1111111": "Adaptive cellular resilience elicited by mild sub-lethal mitochondrial stress was measured."
        },
        verify_sources=False,
    )
    assert res_plag["disposition"] == "reject"


def test_node_ids_fts_and_web_concept_pages_and_quote_protection(tmp_path: Path) -> None:
    assert "concept" in ALLOWED_SEARCH_KINDS
    assert is_valid_node_id("concept:CONCEPT:ANTAGONISTIC_PLEIOTROPY") is True
    assert is_valid_node_id("concept:CONCEPT:invalid_lower") is False

    # Build minimal map SQLite + FTS index to verify concept search indexing
    map_db = tmp_path / "map.sqlite"
    fts_db = tmp_path / "fts.sqlite"
    conn = sqlite3.connect(map_db)
    _create_map_schema(conn)
    conn.execute(
        "INSERT INTO meta (schema_version, built_at, build_commit, paper_count, claim_count, node_count, link_count, edge_count, single_claim_link_count, method_performance_claim_count, open_targets_row_count, license) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("1", "2026-12-11T00:00:00Z", "abc1234", 2, 2, 1, 0, 0, 0, 0, 0, "CC-BY-4.0"),
    )
    conn.execute(
        "INSERT INTO nodes (node_id, registry_id, label, kind, kind_label, namespace, taxon, has_registry_id, claim_count, paper_count, registry_source, registry_type) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "concept:CONCEPT:ANTAGONISTIC_PLEIOTROPY",
            "CONCEPT:ANTAGONISTIC_PLEIOTROPY",
            "antagonistic pleiotropy",
            "concept",
            "concept",
            "CONCEPT",
            None,
            1,
            2,
            2,
            "concepts/antagonistic_pleiotropy.yaml",
            "concept",
        ),
    )
    conn.commit()
    conn.close()

    build_fts_index(map_db, fts_db, concepts_dir=REPO_ROOT / "concepts")
    res = query_fts_search(fts_db, q="fitness", kind="concept", page=1)
    assert res["nodes"]
    assert res["nodes"][0]["node_id"] == "concept:CONCEPT:ANTAGONISTIC_PLEIOTROPY"

    # Concept pages bundle + HTML rendering checks:
    # - 3 panels
    # - supported_by_claims respects quote_permitted (non-reuse quote NEVER leaked!)
    # - provenance.proposed_by NEVER rendered
    # - clean copy rules (\bseed\b, \bv0\.[12]\b)
    papers_dir = tmp_path / "papers"
    _minimal_paper_entry(
        papers_dir / "PMC9000201",
        paper_id="PMC9000201",
        license_id="CC-BY-4.0",
        access_status="open_access_reuse",
        claims=[
            {
                "claim_id": "c_res_oa",
                "claim_type": "quantitative_result",
                "subject": {"kind": "concept", "id": "CONCEPT:ANTAGONISTIC_PLEIOTROPY", "label": "antagonistic pleiotropy"},
                "predicate": "positively_associated_with",
                "object": {"kind": "disease", "id": "MONDO:0004975", "label": "Alzheimer disease"},
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": "control lines"}},
                "context_id": "ctx1",
                "rests_on": "text",
                "locator": {"section": "Results", "quote": "OPEN_ACCESS_RESULT_QUOTE"},
            },
            {
                "claim_id": "c_int_oa",
                "claim_type": "interpretation",
                "subject": {"kind": "concept", "id": "CONCEPT:ANTAGONISTIC_PLEIOTROPY", "label": "antagonistic pleiotropy"},
                "predicate": "positively_associated_with",
                "object": {"kind": "disease", "id": "MONDO:0004975", "label": "Alzheimer disease"},
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": "control lines"}},
                "context_id": "ctx1",
                "rests_on": "text",
                "supported_by_claims": ["c_res_oa"],
                "locator": {"section": "Discussion", "quote": "OPEN_ACCESS_INTERP_QUOTE"},
            },
        ],
    )
    _minimal_paper_entry(
        papers_dir / "PMC9000202",
        paper_id="PMC9000202",
        license_id="All-rights-reserved",
        access_status="open_access_reuse",
        claims=[
            {
                "claim_id": "c_res_nonreuse",
                "claim_type": "qualitative_result",
                "subject": {"kind": "concept", "id": "CONCEPT:ANTAGONISTIC_PLEIOTROPY", "label": "antagonistic pleiotropy"},
                "predicate": "positively_associated_with",
                "object": {"kind": "disease", "id": "MONDO:0004975", "label": "Alzheimer disease"},
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": "control lines"}},
                "context_id": "ctx1",
                "rests_on": "text",
                "locator": {"section": "Results", "quote": "SECRET_NONREUSE_RESULT_QUOTE"},
            },
            {
                "claim_id": "c_int_nonreuse",
                "claim_type": "interpretation",
                "subject": {"kind": "concept", "id": "CONCEPT:ANTAGONISTIC_PLEIOTROPY", "label": "antagonistic pleiotropy"},
                "predicate": "positively_associated_with",
                "object": {"kind": "disease", "id": "MONDO:0004975", "label": "Alzheimer disease"},
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": "control lines"}},
                "context_id": "ctx1",
                "rests_on": "text",
                "supported_by_claims": ["c_res_nonreuse"],
                "locator": {"section": "Discussion", "quote": "SECRET_NONREUSE_INTERP_QUOTE"},
            },
            {
                "claim_id": "c_hyp",
                "claim_type": "hypothesis",
                "subject": {"kind": "concept", "id": "CONCEPT:ANTAGONISTIC_PLEIOTROPY", "label": "antagonistic pleiotropy"},
                "predicate": "positively_associated_with",
                "object": {"kind": "disease", "id": "MONDO:0004975", "label": "Alzheimer disease"},
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": "control lines"}},
                "context_id": "ctx1",
                "rests_on": "text",
                "locator": {"section": "Discussion", "quote": "SECRET_NONREUSE_HYP_QUOTE"},
            },
        ],
    )

    sandbox = _copy_concepts_sandbox(tmp_path / "web_sandbox")
    _write_yaml(
        sandbox / "concepts" / "antagonistic_pleiotropy.yaml",
        _valid_concept_payload(synonyms=["fitness tradeoff"]),
    )
    reg = Registry.load(sandbox)
    try:
        rows, years, left_out = claims_map_input(papers_dir, reg)
        cm = claims_map(rows, years, left_out, reg)
    finally:
        reg.close()

    map_mod = _load_web_module("web/map_network.py", "_test_map_net_kan160")
    wb = _load_web_module("web/build.py", "_test_web_build_kan160")
    cp = _load_web_module("web/concept_pages.py", "_test_concept_pages_kan160")

    links_payload = map_mod.build_map_links_payload(
        cm,
        format_context=wb._format_context_summary,
        format_variant=wb._link_variant_note,
        ind_rules=cm.get("independence_rules") or {},
        sort_key_fn=wb._map_link_sort_key,
    )
    map_mod.validate_map_links_payload(links_payload)
    assert any(rec.get("ic") is True and rec.get("ct") == "operationalized_edge" for rec in links_payload["links"])

    bundle = cp.build_concepts_bundle(
        sandbox,
        claims_map=cm,
        papers_root=papers_dir,
        format_context_fn=wb._format_context_summary,
    )
    ap_item = next(it for it in bundle["entries"] if it["card"]["concept_id"] == "CONCEPT:ANTAGONISTIC_PLEIOTROPY")
    detail_html = cp.render_concept_detail_hero(ap_item["card"], ap_item["grouped"]) + cp.render_concept_detail_body(
        ap_item["card"], ap_item["grouped"], viewer_paper_ids={"PMC9000201"}
    )
    index_html = cp.render_concepts_index_hero(bundle) + cp.render_concepts_index_body(bundle)

    # All 3 panels present + supported_by_claims open-access quote present
    assert "1. Empirical / operationalized results" in detail_html
    assert "2. Author interpretations" in detail_html
    assert "3. Hypotheses" in detail_html
    assert "OPEN_ACCESS_RESULT_QUOTE" in detail_html
    assert "OPEN_ACCESS_INTERP_QUOTE" in detail_html

    # Non-reuse quotes withheld, never leaked
    assert "SECRET_NONREUSE_RESULT_QUOTE" not in detail_html
    assert "SECRET_NONREUSE_INTERP_QUOTE" not in detail_html
    assert "SECRET_NONREUSE_HYP_QUOTE" not in detail_html
    assert "Quote withheld" in detail_html

    # provenance.proposed_by NEVER rendered
    assert "testuser_hidden" not in detail_html
    assert "testuser_hidden" not in index_html

    # Clean copy checks
    for html_doc in (detail_html, index_html):
        assert not re.search(r"\bseed\b", html_doc, flags=re.IGNORECASE)
        assert not re.search(r"\bv0\.[12]\b", html_doc, flags=re.IGNORECASE)


def test_concept_pages_centralized_quote_gate_blocks_withheld_nonreuse_paywalled_retracted_and_disputed(
    tmp_path: Path,
) -> None:
    from a4b.site import index_concept_paper_supporting_claims, resolve_claim_quote

    papers_dir = tmp_path / "papers"
    concept_subj = {
        "kind": "concept",
        "id": "CONCEPT:ANTAGONISTIC_PLEIOTROPY",
        "label": "antagonistic pleiotropy",
    }
    disease_obj = {"kind": "disease", "id": "MONDO:0004975", "label": "Alzheimer disease"}

    def _mk_claim(cid: str, ctype: str, quote: str, **extra) -> dict:
        out = {
            "claim_id": cid,
            "claim_type": ctype,
            "subject": concept_subj,
            "predicate": "positively_associated_with",
            "object": disease_obj,
            "direction": "increase",
            "comparison": {"type": "two_group", "comparator": {"label": "control lines"}},
            "context_id": "ctx1",
            "rests_on": "text",
            "locator": {"section": "Results", "quote": quote},
        }
        out.update(extra)
        return out

    # 1. Open access reuse (sharded layout): verbatim quotes permitted on /concepts/<slug>/ (Item 65(b))
    _minimal_paper_entry(
        papers_dir / "PMC9000" / "PMC9000501",
        paper_id="PMC9000501",
        license_id="CC-BY-4.0",
        access_status="open_access_reuse",
        claims=[
            _mk_claim("c_res_oa", "quantitative_result", "OA_SHARDED_RESULT_QUOTE_65B"),
            _mk_claim(
                "c_int_oa",
                "interpretation",
                "OA_SHARDED_INTERP_QUOTE_65B",
                supported_by_claims=["c_res_oa"],
            ),
        ],
    )
    # 2. free_to_read_no_reuse (even with CC-BY-4.0 string): never leaked via claims_map or claims.yaml
    _minimal_paper_entry(
        papers_dir / "PMC9000" / "PMC9000502",
        paper_id="PMC9000502",
        license_id="CC-BY-4.0",
        access_status="free_to_read_no_reuse",
        claims=[
            _mk_claim("c_res_nr", "quantitative_result", "NONREUSE_SHARDED_RESULT_QUOTE"),
            _mk_claim(
                "c_int_nr",
                "interpretation",
                "NONREUSE_SHARDED_INTERP_QUOTE",
                supported_by_claims=["c_res_nr"],
            ),
        ],
    )
    # 3. closed_access (paywalled): never leaked via claims_map or claims.yaml
    _minimal_paper_entry(
        papers_dir / "PMC9000" / "PMC9000503",
        paper_id="PMC9000503",
        license_id="All-rights-reserved",
        access_status="closed_access",
        claims=[
            _mk_claim("c_res_ca", "qualitative_result", "CLOSED_ACCESS_RESULT_QUOTE"),
            _mk_claim(
                "c_int_ca",
                "interpretation",
                "CLOSED_ACCESS_INTERP_QUOTE",
                supported_by_claims=["c_res_ca"],
            ),
        ],
    )
    # 4. retracted open_access_reuse paper: never leaked via claims_map or claims.yaml
    ret_dir = _minimal_paper_entry(
        papers_dir / "PMC9000" / "PMC9000504",
        paper_id="PMC9000504",
        license_id="CC-BY-4.0",
        access_status="open_access_reuse",
        claims=[
            _mk_claim("c_res_ret", "quantitative_result", "RETRACTED_OA_RESULT_QUOTE"),
            _mk_claim(
                "c_int_ret",
                "interpretation",
                "RETRACTED_OA_INTERP_QUOTE",
                supported_by_claims=["c_res_ret"],
            ),
        ],
    )
    ret_paper = yaml.safe_load((ret_dir / "paper.yaml").read_text(encoding="utf-8"))
    ret_paper["retracted"] = True
    _write_yaml(ret_dir / "paper.yaml", ret_paper)

    # 5. open_access_reuse paper with per-claim quote_withheld / non-reuse override in claims.yaml
    wh_dir = _minimal_paper_entry(
        papers_dir / "PMC9000" / "PMC9000505",
        paper_id="PMC9000505",
        license_id="CC-BY-4.0",
        access_status="open_access_reuse",
        claims=[
            _mk_claim("c_res_wh", "quantitative_result", "PER_CLAIM_WITHHELD_RESULT_QUOTE"),
            _mk_claim("c_res_cl_nr", "quantitative_result", "PER_CLAIM_ACCESS_NONREUSE_QUOTE"),
            _mk_claim(
                "c_int_wh",
                "interpretation",
                "PER_CLAIM_DISPUTED_INTERP_QUOTE",
                supported_by_claims=["c_res_wh", "c_res_cl_nr"],
            ),
        ],
    )

    sandbox = _copy_concepts_sandbox(tmp_path / "sandbox")
    _write_yaml(
        sandbox / "concepts" / "antagonistic_pleiotropy.yaml",
        _valid_concept_payload(synonyms=["fitness tradeoff"]),
    )
    reg = Registry.load(sandbox)
    try:
        rows, years, left_out = claims_map_input(papers_dir, reg)
        # Simulate upstream disputed status on c_int_wh
        for r in rows:
            if r["claim_id"] == "PMC9000505.c_int_wh":
                r["verification_status"] = "disputed"
        cm = claims_map(rows, years, left_out, reg)
    finally:
        reg.close()

    # Inject claim-level withholding/non-reuse/disputed overrides directly into claims.yaml after schema load
    # to pin the previously unguarded claims.yaml route.
    wh_claims = yaml.safe_load((wh_dir / "claims.yaml").read_text(encoding="utf-8"))
    wh_claims["claims"][0]["quote_withheld"] = "withheld by claim-level rule"
    wh_claims["claims"][1]["access_status"] = "free_to_read_no_reuse"
    wh_claims["claims"][2]["verification_status"] = "disputed"
    _write_yaml(wh_dir / "claims.yaml", wh_claims)

    cm_text = json.dumps(cm)
    assert "OA_SHARDED_RESULT_QUOTE_65B" in cm_text
    assert "OA_SHARDED_INTERP_QUOTE_65B" in cm_text
    for forbidden in (
        "NONREUSE_SHARDED_RESULT_QUOTE",
        "NONREUSE_SHARDED_INTERP_QUOTE",
        "CLOSED_ACCESS_RESULT_QUOTE",
        "CLOSED_ACCESS_INTERP_QUOTE",
        "RETRACTED_OA_RESULT_QUOTE",
        "RETRACTED_OA_INTERP_QUOTE",
        "PER_CLAIM_DISPUTED_INTERP_QUOTE",
    ):
        assert forbidden not in cm_text

    # Direct centralized claims.yaml indexer must also withhold per-claim withheld/non-reuse/retracted/disputed
    idx = index_concept_paper_supporting_claims(
        papers_dir,
        {"PMC9000501", "PMC9000502", "PMC9000503", "PMC9000504", "PMC9000505"},
        claims_map=cm,
    )
    assert idx["PMC9000501"]["PMC9000501.c_res_oa"]["quote"] == "OA_SHARDED_RESULT_QUOTE_65B"
    assert idx["PMC9000502"]["PMC9000502.c_res_nr"]["can_quote"] is False
    assert "quote" not in idx["PMC9000502"]["PMC9000502.c_res_nr"]
    assert idx["PMC9000503"]["PMC9000503.c_res_ca"]["can_quote"] is False
    assert "quote" not in idx["PMC9000503"]["PMC9000503.c_res_ca"]
    assert idx["PMC9000504"]["PMC9000504.c_res_ret"]["can_quote"] is False
    assert "quote" not in idx["PMC9000504"]["PMC9000504.c_res_ret"]
    assert idx["PMC9000505"]["PMC9000505.c_res_wh"]["can_quote"] is False
    assert "quote" not in idx["PMC9000505"]["PMC9000505.c_res_wh"]
    assert idx["PMC9000505"]["PMC9000505.c_res_cl_nr"]["can_quote"] is False
    assert "quote" not in idx["PMC9000505"]["PMC9000505.c_res_cl_nr"]
    assert idx["PMC9000505"]["PMC9000505.c_int_wh"]["can_quote"] is False
    assert "quote" not in idx["PMC9000505"]["PMC9000505.c_int_wh"]

    # Tamper claims_map with forbidden quotes on non-reuse / withheld / missing-status / disputed entries:
    # concept page builder must fail closed and refuse to render any of them.
    tampered_cm = json.loads(json.dumps(cm))
    for lk in tampered_cm["links"]:
        for pap in lk["papers"]:
            for cl in pap["claims"]:
                if pap["paper_id"] == "PMC9000502":
                    cl["quote"] = "TAMPERED_CM_NONREUSE_QUOTE"
                elif pap["paper_id"] == "PMC9000503":
                    pap.pop("access_status", None)
                    cl["access_status"] = "open_access_reuse"
                    cl["quote"] = "TAMPERED_CM_MISSING_PAPER_STATUS_QUOTE"
                elif pap["paper_id"] == "PMC9000505" and cl["claim_id"] == "PMC9000505.c_int_wh":
                    cl["quote"] = "TAMPERED_CM_DISPUTED_WITHHELD_QUOTE"
                    cl["quote_withheld"] = "withheld by gate"

    wb = _load_web_module("web/build.py", "_test_web_build_kan160_65b")
    cp = _load_web_module("web/concept_pages.py", "_test_concept_pages_kan160_65b")
    bundle = cp.build_concepts_bundle(
        sandbox,
        claims_map=tampered_cm,
        papers_root=papers_dir,
        format_context_fn=wb._format_context_summary,
    )
    ap_item = next(it for it in bundle["entries"] if it["card"]["concept_id"] == "CONCEPT:ANTAGONISTIC_PLEIOTROPY")
    detail_html = cp.render_concept_detail_hero(ap_item["card"], ap_item["grouped"]) + cp.render_concept_detail_body(
        ap_item["card"], ap_item["grouped"], viewer_paper_ids={"PMC9000501"}
    )

    assert "OA_SHARDED_RESULT_QUOTE_65B" in detail_html
    assert "OA_SHARDED_INTERP_QUOTE_65B" in detail_html
    assert "</code>: antagonistic pleiotropy positively associated with Alzheimer disease" in detail_html
    for forbidden in (
        "NONREUSE_SHARDED_RESULT_QUOTE",
        "NONREUSE_SHARDED_INTERP_QUOTE",
        "CLOSED_ACCESS_RESULT_QUOTE",
        "CLOSED_ACCESS_INTERP_QUOTE",
        "RETRACTED_OA_RESULT_QUOTE",
        "RETRACTED_OA_INTERP_QUOTE",
        "PER_CLAIM_WITHHELD_RESULT_QUOTE",
        "PER_CLAIM_ACCESS_NONREUSE_QUOTE",
        "PER_CLAIM_DISPUTED_INTERP_QUOTE",
        "TAMPERED_CM_NONREUSE_QUOTE",
        "TAMPERED_CM_MISSING_PAPER_STATUS_QUOTE",
        "TAMPERED_CM_DISPUTED_WITHHELD_QUOTE",
    ):
        assert forbidden not in detail_html

    # Direct centralized gate helper checks
    assert resolve_claim_quote({"access_status": "open_access_reuse"}, {"quote": "ok"}) == ("ok", None)
    assert resolve_claim_quote({"access_status": "open_access_reuse"}, {"quote": "bad", "quote_withheld": "reason"})[0] is None
    assert resolve_claim_quote({"access_status": "open_access_reuse", "retracted": True}, {"quote": "bad"})[0] is None
    assert resolve_claim_quote({"access_status": "open_access_reuse"}, {"quote": "bad", "verification_status": "disputed"})[0] is None
    assert resolve_claim_quote({"access_status": "closed_access"}, {"quote": "bad"})[0] is None


def test_concept_pages_panel_badges_routing_unreadable_escaping_statuses_and_truncation(
    tmp_path: Path,
) -> None:
    wb = _load_web_module("web/build.py", "_test_web_build_kan160_fixes")
    cp = _load_web_module("web/concept_pages.py", "_test_concept_pages_kan160_fixes")

    sandbox = _copy_concepts_sandbox(tmp_path / "sandbox")
    # Write accepted card with hostile HTML, >5 synonyms, and definitions[] + proposed/deprecated cards
    accepted_card = _valid_concept_payload(
        synonyms=[f"synonym {i}" for i in range(7)] + ['<script>alert("syn")</script>'],
    )
    accepted_card["name"] = 'antagonistic pleiotropy <script>alert("xss")</script>'
    accepted_card["short_definition"] = (
        'Evolutionary genetic tradeoff <img src=x onerror=alert(1)> in early vs late life.'
    )
    accepted_card["definitions"] = [
        {
            "definition_id": "DEF:AP_1",
            "version": "1.0",
            "method": "survival_ratio",
            "signature_ref": "SIG:AP_SCORE",
            "required_controls": ["age_matched_wt"],
        }
    ]
    _write_yaml(sandbox / "concepts" / "antagonistic_pleiotropy.yaml", accepted_card)
    _write_yaml(
        sandbox / "concepts" / "proposed_only.yaml",
        _valid_concept_payload(
            concept_id="CONCEPT:PROPOSED_ONLY",
            name="proposed only construct",
            status="proposed",
        ),
    )
    _write_yaml(
        sandbox / "concepts" / "deprecated_only.yaml",
        _valid_concept_payload(
            concept_id="CONCEPT:DEPRECATED_ONLY",
            name="deprecated only construct",
            status="deprecated",
            superseded_by="CONCEPT:ANTAGONISTIC_PLEIOTROPY",
        ),
    )

    papers_dir = tmp_path / "papers"
    subj = {"kind": "concept", "id": "CONCEPT:ANTAGONISTIC_PLEIOTROPY", "label": "antagonistic pleiotropy"}
    dis_a = {"kind": "disease", "id": "MONDO:0004975", "label": "Alzheimer disease"}
    dis_b = {"kind": "disease", "id": "MONDO:0005180", "label": "Parkinson disease"}
    _minimal_paper_entry(
        papers_dir / "PMC9000" / "PMC9000601",
        paper_id="PMC9000601",
        claims=[
            {
                "claim_id": "c_res1",
                "claim_type": "quantitative_result",
                "subject": subj,
                "predicate": "positively_associated_with",
                "object": dis_a,
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": "WT"}},
                "context_id": "ctx1",
                "rests_on": "text",
                "locator": {"section": "Results"},
            },
            {
                "claim_id": "c_int1",
                "claim_type": "interpretation",
                "subject": subj,
                "predicate": "positively_associated_with",
                "object": dis_a,
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": "WT"}},
                "context_id": "ctx1",
                "rests_on": "text",
                "supported_by_claims": ["c_res1"],
                "locator": {"section": "Discussion"},
            },
            {
                "claim_id": "c_hyp1",
                "claim_type": "hypothesis",
                "subject": subj,
                "predicate": "positively_associated_with",
                "object": dis_a,
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": "WT"}},
                "context_id": "ctx1",
                "rests_on": "text",
                "locator": {"section": "Discussion"},
            },
            {
                "claim_id": "c_meth1",
                "claim_type": "method",
                "subject": subj,
                "predicate": "positively_associated_with",
                "object": dis_b,
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": "WT"}},
                "context_id": "ctx1",
                "rests_on": "text",
                "locator": {"section": "Methods"},
            },
        ],
    )
    _minimal_paper_entry(
        papers_dir / "PMC9000" / "PMC9000602",
        paper_id="PMC9000602",
        claims=[
            {
                "claim_id": "c_res2",
                "claim_type": "qualitative_result",
                "subject": subj,
                "predicate": "positively_associated_with",
                "object": dis_a,
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": "WT"}},
                "context_id": "ctx1",
                "rests_on": "text",
                "locator": {"section": "Results"},
            },
            {
                "claim_id": "c_single_res",
                "claim_type": "quantitative_result",
                "subject": subj,
                "predicate": "negatively_associated_with",
                "object": dis_b,
                "direction": "decrease",
                "comparison": {"type": "two_group", "comparator": {"label": "WT"}},
                "context_id": "ctx1",
                "rests_on": "text",
                "locator": {"section": "Results"},
            },
        ],
    )
    # Add corrupt claims.yaml paper that is named in claims_map to test fail-loudly unreadable tracking
    bad_dir = papers_dir / "PMC9000" / "PMC9000603"
    _minimal_paper_entry(
        bad_dir,
        paper_id="PMC9000603",
        claims=[
            {
                "claim_id": "c_bad",
                "claim_type": "quantitative_result",
                "subject": subj,
                "predicate": "positively_associated_with",
                "object": dis_a,
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": "WT"}},
                "context_id": "ctx1",
                "rests_on": "text",
                "locator": {"section": "Results"},
            }
        ],
    )

    reg = Registry.load(sandbox)
    try:
        rows, years, left_out = claims_map_input(papers_dir, reg)
        cm = claims_map(rows, years, left_out, reg)
    finally:
        reg.close()

    # Corrupt PMC9000603/claims.yaml after claims_map build to verify unreadable reporting
    (bad_dir / "claims.yaml").write_text(":::\n  [unclosed", encoding="utf-8")
    unreadable_out: list[dict[str, str]] = []
    bundle = cp.build_concepts_bundle(
        sandbox,
        claims_map=cm,
        papers_root=papers_dir,
        format_context_fn=wb._format_context_summary,
        unreadable_out=unreadable_out,
    )
    assert any(it["paper_id"] == "PMC9000603" and it["file"] == "claims.yaml" for it in unreadable_out)

    # Proposed / deprecated cards must never appear in /concepts/ bundle (kills pages_all_statuses)
    entry_ids = {it["card"]["concept_id"] for it in bundle["entries"]}
    assert "CONCEPT:ANTAGONISTIC_PLEIOTROPY" in entry_ids
    assert "CONCEPT:PROPOSED_ONLY" not in entry_ids
    assert "CONCEPT:DEPRECATED_ONLY" not in entry_ids

    ap_item = next(it for it in bundle["entries"] if it["card"]["concept_id"] == "CONCEPT:ANTAGONISTIC_PLEIOTROPY")
    # Simulate >24 co-occurring entities to verify truncation note (F8)
    ap_item["grouped"]["co_entities"] = [
        {"id": f"gene:G{i}", "label": f"GENE_{i}", "kind": "gene", "n_papers": 1, "n_claims": 1}
        for i in range(27)
    ]

    index_html = cp.render_concepts_index_hero(bundle) + cp.render_concepts_index_body(bundle)
    detail_html = cp.render_concept_detail_hero(ap_item["card"], ap_item["grouped"]) + cp.render_concept_detail_body(
        ap_item["card"], ap_item["grouped"], viewer_paper_ids={"PMC9000601"}
    )

    # Escaping checks (kills pages_no_escape)
    assert "<script>" not in index_html and "<script>" not in detail_html
    assert "<img src=x" not in index_html and "<img src=x" not in detail_html
    assert "&lt;script&gt;" in detail_html

    # F9: definition header separator not double-escaped
    assert "&amp;middot;" not in detail_html
    assert "<strong>DEF:AP_1 &middot; 1.0 &middot; survival_ratio</strong>" in detail_html

    # F8: truncation notes on index synonyms and detail co-occurring entities
    assert "(+3 more)" in index_html
    assert "(+3 more)" in detail_html

    # F2: interpretation & hypothesis panels on promoted link are NOT badged Operationalized edge;
    # single-paper empirical link gets Single-paper claim; method claim is NOT in Empirical panel
    emp_sec = detail_html.split("1. Empirical / operationalized results")[1].split("2. Author interpretations")[0]
    int_sec = detail_html.split("2. Author interpretations")[1].split("3. Hypotheses")[0]
    hyp_sec = detail_html.split("3. Hypotheses")[1].split("Co-occurring entities")[0]
    assert "Operationalized edge" in emp_sec
    assert "Single-paper claim" in emp_sec
    assert "PMC9000601.c_meth1" not in emp_sec
    assert "Operationalized edge" not in int_sec
    assert "Theory / Interpretation" in int_sec
    assert "Operationalized edge" not in hyp_sec

    # Unsafe paper_id in papers_root indexer fails loudly
    with pytest.raises(ValueError, match="unsafe paper_id"):
        cp._index_paper_supporting_claims(papers_dir, {"../escape"})


def test_gate_index_resolves_label_only_concept_keys(tmp_path: Path) -> None:
    from a4b.gate_index import _row_link_and_edge_keys
    from a4b.schema_v02 import fixed_list

    papers_dir = tmp_path / "papers"
    _minimal_paper_entry(
        papers_dir / "PMC9000" / "PMC9000701",
        paper_id="PMC9000701",
        claims=[
            {
                "claim_id": "c_lbl",
                "claim_type": "quantitative_result",
                "subject": {"kind": "concept", "label": "Antagonistic pleiotropy"},
                "predicate": "positively_associated_with",
                "object": {"kind": "disease", "id": "MONDO:0004975", "label": "Alzheimer disease"},
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": "WT"}},
                "context_id": "ctx1",
                "rests_on": "text",
                "locator": {"section": "Results"},
            }
        ],
    )
    sandbox = _copy_concepts_sandbox(tmp_path / "sandbox")
    _write_yaml(
        sandbox / "concepts" / "antagonistic_pleiotropy.yaml",
        _valid_concept_payload(synonyms=["fitness tradeoff"]),
    )
    reg = Registry.load(sandbox)
    try:
        rows, years, left_out = claims_map_input(papers_dir, reg)
        cm = claims_map(rows, years, left_out, reg)
        site_nodes = {lk["source"] for lk in cm["links"]} | {lk["target"] for lk in cm["links"]}
        assert "concept:CONCEPT:ANTAGONISTIC_PLEIOTROPY" in site_nodes
        lkey, edge_id, is_oq = _row_link_and_edge_keys(rows[0], reg, set(fixed_list("association_predicates")))
    finally:
        reg.close()

    assert "concept:CONCEPT:ANTAGONISTIC_PLEIOTROPY" in lkey
    assert "concept:CONCEPT:ANTAGONISTIC_PLEIOTROPY" in edge_id
    assert is_oq == 0
