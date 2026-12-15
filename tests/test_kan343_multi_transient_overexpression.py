"""KAN-343: multi-component transient overexpression in experiment.variable (public issue #1133)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.claim_identity import claim_end, explain_claim_equivalence  # noqa: E402
from a4b.compiler import dataset_ids_seen, normal_claim_rows  # noqa: E402
from a4b.map_postprocess import collect_unresolved_terms  # noqa: E402
from a4b.normaliser import read_entry, view_from_entry  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import (  # noqa: E402
    MAX_MESSAGE,
    check_registry_ids,
    validate,
    validate_entry,
    validate_entry_docs,
)
from a4b.term_proposals import extract_unresolved_from_paper  # noqa: E402

VALID_ENTRY_DIR = REPO_ROOT / "tests" / "fixtures" / "kan144" / "valid_entry"
RAT_TAXON = "NCBITaxon:10116"
MOUSE_TAXON = "NCBITaxon:10090"
HUMAN_TAXON = "NCBITaxon:9606"
RICE_TAXON = "NCBITaxon:39947"
RICE_ALIAS = "NCBITaxon:4530"

SCX_MOUSE = {"kind": "gene", "id": "ENSMUSG00000034161", "label": "Scx", "taxon": MOUSE_TAXON}
TCF3_MOUSE = {"kind": "gene", "id": "ENSMUSG00000020167", "label": "Tcf3", "taxon": MOUSE_TAXON}
COL1A1_MOUSE = {"kind": "gene", "id": "ENSMUSG00000001506", "label": "Col1a1", "taxon": MOUSE_TAXON}
TP53_HUMAN = {"kind": "gene", "id": "ENSG00000141510", "label": "TP53", "taxon": HUMAN_TAXON}
SNCA_HUMAN = {"kind": "gene", "id": "ENSG00000145335", "label": "SNCA", "taxon": HUMAN_TAXON}


@pytest.fixture(scope="module")
def reg(session_reg: Registry) -> Registry:
    return session_reg


def _base_v04_entry() -> dict:
    docs = {
        name: yaml.safe_load((VALID_ENTRY_DIR / f"{name}.yaml").read_text(encoding="utf-8"))
        for name in ("paper", "experiments", "claims", "links")
    }
    for doc in docs.values():
        doc["schema_version"] = "0.4"
    return docs


def _issue_1133_entry() -> dict:
    """Exact PMC13789250 (#1133) scenario: mouse Scx + mouse Tcf3/E47 plasmids in primary rat tenocytes."""
    entry = _base_v04_entry()
    pid = "PMC13789250"
    entry["paper"]["paper_id"] = pid
    entry["paper"]["pmcid"] = pid
    for key in ("experiments", "claims", "links"):
        entry[key]["paper_id"] = pid
    entry["experiments"]["models"] = []
    entry["experiments"]["contexts"] = [
        {
            "context_id": "ctx_rat_tenocyte",
            "taxon": RAT_TAXON,
            "anatomy": [{"kind": "anatomy", "id": "UBERON:0000043", "label": "tendon"}],
            "cell_type": [],
            "model_system": "animal_primary_ex_vivo",
            "sex": "not_reported",
            "age_or_stage": "adult",
        }
    ]
    entry["experiments"]["experiments"] = [
        {
            "experiment_id": "e_cotransfect",
            "locator": "Figure 1D",
            "assay": "UNRESOLVED:luciferase reporter assay",
            "design": "controlled_laboratory_experiment",
            "context_id": "ctx_rat_tenocyte",
            "variable": {
                "components": [
                    {
                        "action": "overexpression",
                        "entity": copy.deepcopy(SCX_MOUSE),
                        "detail": "pcDNA3.1-Scx plasmid",
                    },
                    {
                        "action": "overexpression",
                        "entity": copy.deepcopy(TCF3_MOUSE),
                        "detail": "p3xFLAG-mE47 plasmid (Addgene 34585)",
                    },
                ],
                "time": {"value": 48, "unit": "h"},
                "delivery": {"mode": "in_culture"},
            },
            "reported_n": 3,
            "reported_unit": "independent_culture",
            "data_availability": {"kind": "not_deposited", "accession_or_file": None},
        }
    ]
    entry["claims"]["claims"] = [
        {
            "claim_id": f"{pid}.c01",
            "subject": {
                "action": "overexpression",
                "entity": copy.deepcopy(SCX_MOUSE),
            },
            "predicate": "increases",
            "object": {"kind": "measured_outcome", "label": "luciferase reporter activity"},
            "direction": "increase",
            "context_id": "ctx_rat_tenocyte",
            "conditions": [
                {
                    "role": "with",
                    "entity": {
                        "action": "overexpression",
                        "entity": copy.deepcopy(TCF3_MOUSE),
                    },
                }
            ],
            "claim_type": "qualitative_result",
            "asserted_strength": "causal",
            "author_certainty": "demonstrated",
            "significance": "significant",
            "comparison": {"type": "two_group", "comparator": {"label": "empty vector"}, "time": {"value": 48, "unit": "h"}},
            "backed_by": ["e_cotransfect"],
            "rests_on": "both",
            "locator": {
                "section": "Results",
                "figure_or_table": "Figure 1D",
                "quote": "Co-expression of Scx and E47 increased reporter activity at 48 h in rat tenocytes.",
            },
        },
        {
            "claim_id": f"{pid}.c02",
            "subject": {
                "kind": "protein",
                "id": TCF3_MOUSE["id"],
                "label": "E47",
                "taxon": MOUSE_TAXON,
            },
            "predicate": "positively_associated_with",
            "object": {
                "kind": "protein",
                "id": SCX_MOUSE["id"],
                "label": "Scx",
                "taxon": MOUSE_TAXON,
            },
            "direction": "increase",
            "context_id": "ctx_rat_tenocyte",
            "claim_type": "qualitative_result",
            "asserted_strength": "associational",
            "author_certainty": "demonstrated",
            "significance": "significant",
            "comparison": {"type": "continuous"},
            "backed_by": ["e_cotransfect"],
            "rests_on": "figure",
            "locator": {"section": "Results", "figure_or_table": "Figure 1D"},
        },
    ]
    entry["links"]["links"] = []
    return entry


def _write_entry_dir(entry: dict, target_dir: Path) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    for name in ("paper", "experiments", "claims", "links"):
        (target_dir / f"{name}.yaml").write_text(yaml.safe_dump(entry[name], sort_keys=False), encoding="utf-8")
    return target_dir


def test_issue_1133_multi_transient_overexpression_passes_and_compiles(reg: Registry, tmp_path: Path) -> None:
    entry = _issue_1133_entry()
    assert validate_entry_docs(entry, reg=reg) == []

    entry_dir = _write_entry_dir(entry, tmp_path / "PMC13789250")
    assert validate_entry(entry_dir, reg=reg) == []

    # Compiler, normaliser, and claim_identity handle multi-component variables and preserve donor taxa
    norm = read_entry(entry_dir, reg, REPO_ROOT)
    assert len(norm["experiments"][0]["variable"]["components"]) == 2
    viewed = view_from_entry(norm)
    assert viewed["experiments"]["e_cotransfect"]["variable"]["method"] == "in_culture"
    rows = normal_claim_rows(norm, dataset_ids_seen([norm])[norm["paper_id"]])
    assert len(rows) == 2

    c01_row = rows[0]
    assert json.loads(c01_row["subject_json"])["entity"]["taxon"] == MOUSE_TAXON
    c01_key = json.loads(c01_row["claim_key"])
    assert MOUSE_TAXON in json.dumps(c01_key)

    # Joint-treatment claim (with Tcf3 condition) stays distinct from single-component Scx alone
    single_scx_claim = copy.deepcopy(entry["claims"]["claims"][0])
    del single_scx_claim["conditions"]
    eq = explain_claim_equivalence(
        entry["claims"]["claims"][0],
        single_scx_claim,
        reg=reg,
        repo_root=REPO_ROOT,
        context_a=entry["experiments"]["contexts"][0],
        context_b=entry["experiments"]["contexts"][0],
    )
    assert not eq["equivalent"]
    assert not eq["condition_match"]
    assert "condition_mismatch" in eq["difference_reasons"]
    assert eq["link_key_a"] != eq["link_key_b"]

    # Blind pass strips taxon while non-blind claim_end preserves it
    subj = entry["claims"]["claims"][0]["subject"]
    end_rep = json.loads(claim_end(subj, f"perturbation:overexpression gene:{SCX_MOUSE['id']}", reg=reg))
    assert end_rep["entity"]["taxon"] == MOUSE_TAXON
    end_blind = json.loads(
        claim_end(subj, f"perturbation:overexpression gene:{SCX_MOUSE['id']}", reg=reg, strip_non_form_qualifiers=True)
    )
    assert "taxon" not in end_blind["entity"]


def test_mixed_species_and_alias_donor_components_pass(reg: Registry) -> None:
    entry = _issue_1133_entry()
    entry["experiments"]["experiments"][0]["variable"]["components"] = [
        {"action": "overexpression", "entity": copy.deepcopy(SCX_MOUSE)},
        {"action": "overexpression", "entity": copy.deepcopy(TP53_HUMAN)},
        {
            "action": "overexpression",
            "entity": {"kind": "gene", "id": "Os01g0895100", "label": "VIPP1", "taxon": RICE_ALIAS},
        },
    ]
    entry["claims"]["claims"] = [copy.deepcopy(entry["claims"]["claims"][0])]
    entry["claims"]["claims"][0]["conditions"] = [
        {"role": "with", "entity": {"action": "overexpression", "entity": copy.deepcopy(TP53_HUMAN)}},
        {
            "role": "with",
            "entity": {
                "action": "overexpression",
                "entity": {"kind": "gene", "id": "Os01g0895100", "label": "VIPP1", "taxon": RICE_TAXON},
            },
        },
    ]
    assert validate_entry_docs(entry, reg=reg) == []


def test_backward_compatible_single_component_variable(reg: Registry) -> None:
    entry = _issue_1133_entry()
    entry["experiments"]["experiments"][0]["variable"] = {
        "action": "overexpression",
        "entity": copy.deepcopy(SCX_MOUSE),
        "delivery": {"mode": "in_culture"},
    }
    entry["claims"]["claims"] = [copy.deepcopy(entry["claims"]["claims"][0])]
    del entry["claims"]["claims"][0]["conditions"]
    assert validate_entry_docs(entry, reg=reg) == []


def test_undeclared_third_donor_gene_and_wrong_donor_taxon_refused(reg: Registry) -> None:
    # 1. Undeclared third mouse gene (Col1a1) in claim condition fails
    undeclared_mouse = _issue_1133_entry()
    undeclared_mouse["claims"]["claims"][0]["conditions"].append(
        {"role": "with", "entity": {"action": "overexpression", "entity": copy.deepcopy(COL1A1_MOUSE)}}
    )
    errs = validate_entry_docs(undeclared_mouse, reg=reg)
    assert len(errs) == 1 and COL1A1_MOUSE["id"] in errs[0] and RAT_TAXON in errs[0], errs

    # 2. Undeclared human gene (SNCA) in claim subject fails
    undeclared_human = _issue_1133_entry()
    undeclared_human["claims"]["claims"][1]["subject"] = {
        "kind": "protein",
        "id": SNCA_HUMAN["id"],
        "label": "alpha-synuclein",
        "taxon": HUMAN_TAXON,
    }
    errs_h = validate_entry_docs(undeclared_human, reg=reg)
    assert len(errs_h) == 1 and SNCA_HUMAN["id"] in errs_h[0] and RAT_TAXON in errs_h[0], errs_h

    # 3. Id-less donor gene declared as mouse cannot be referenced with human taxon in claim
    wrong_idless_taxon = _issue_1133_entry()
    wrong_idless_taxon["experiments"]["experiments"][0]["variable"]["components"][0]["entity"] = {
        "kind": "gene",
        "label": "NovelDonorGene",
        "taxon": MOUSE_TAXON,
    }
    wrong_idless_taxon["claims"]["claims"][0]["subject"]["entity"] = {
        "kind": "gene",
        "label": "NovelDonorGene",
        "taxon": HUMAN_TAXON,
    }
    errs_tx = validate_entry_docs(wrong_idless_taxon, reg=reg)
    assert any("NovelDonorGene" in e or HUMAN_TAXON in e for e in errs_tx), errs_tx


def test_non_overexpression_components_cannot_bypass_taxon_checks(reg: Registry) -> None:
    # 1. knockout in components cannot introduce a foreign-species gene
    ko_comp = _issue_1133_entry()
    ko_comp["experiments"]["experiments"][0]["variable"]["components"][1]["action"] = "knockout"
    errs_ko = validate_entry_docs(ko_comp, reg=reg)
    assert any(TCF3_MOUSE["id"] in e and RAT_TAXON in e for e in errs_ko), errs_ko

    # 2. treatment in components cannot introduce a foreign-species protein
    tr_comp = _issue_1133_entry()
    tr_comp["experiments"]["experiments"][0]["variable"]["components"][1] = {
        "action": "treatment",
        "entity": {"kind": "protein", "id": TP53_HUMAN["id"], "label": "TP53", "taxon": HUMAN_TAXON},
    }
    tr_comp["claims"]["claims"] = [copy.deepcopy(tr_comp["claims"]["claims"][0])]
    del tr_comp["claims"]["claims"][0]["conditions"]
    errs_tr = validate_entry_docs(tr_comp, reg=reg)
    assert any(TP53_HUMAN["id"] in e and RAT_TAXON in e for e in errs_tr), errs_tr

    # 3. overexpression on kind: protein in components is refused by perturbation_action_rules
    prot_oe = _issue_1133_entry()
    prot_oe["experiments"]["experiments"][0]["variable"]["components"][0]["entity"]["kind"] = "protein"
    errs_prot = validate_entry_docs(prot_oe, reg=reg)
    assert any("$.experiments[0].variable.components[0].entity.kind" in e for e in errs_prot), errs_prot


def test_empty_malformed_duplicate_and_conflicting_components_refused(reg: Registry) -> None:
    # 1. Empty components list refused
    empty_comp = _issue_1133_entry()
    empty_comp["experiments"]["experiments"][0]["variable"]["components"] = []
    errs_empty = validate_entry_docs(empty_comp, reg=reg)
    assert len(errs_empty) == 1 and "$.experiments[0].variable.components" in errs_empty[0], errs_empty

    # 2. Malformed components (non-list, missing action) refused
    bad_type = _issue_1133_entry()
    bad_type["experiments"]["experiments"][0]["variable"]["components"] = "Scx + Tcf3"
    assert any("$.experiments[0].variable.components" in e for e in validate_entry_docs(bad_type, reg=reg))

    missing_action = _issue_1133_entry()
    del missing_action["experiments"]["experiments"][0]["variable"]["components"][0]["action"]
    assert any("$.experiments[0].variable.components[0]" in e for e in validate_entry_docs(missing_action, reg=reg))

    # 3. Single + component conflicts refused
    both_entity = _issue_1133_entry()
    both_entity["experiments"]["experiments"][0]["variable"]["entity"] = copy.deepcopy(SCX_MOUSE)
    errs_both_ent = validate_entry_docs(both_entity, reg=reg)
    assert any("$.experiments[0].variable.entity" in e for e in errs_both_ent), errs_both_ent

    both_action = _issue_1133_entry()
    both_action["experiments"]["experiments"][0]["variable"]["action"] = "overexpression"
    errs_both_act = validate_entry_docs(both_action, reg=reg)
    assert any("$.experiments[0].variable.action" in e for e in errs_both_act), errs_both_act

    # 4. Duplicate components refused cleanly (<= MAX_MESSAGE)
    dup_id = _issue_1133_entry()
    dup_id["claims"]["claims"] = [copy.deepcopy(dup_id["claims"]["claims"][0])]
    del dup_id["claims"]["claims"][0]["conditions"]
    dup_id["experiments"]["experiments"][0]["variable"]["components"][1]["entity"] = copy.deepcopy(SCX_MOUSE)
    errs_dup = validate_entry_docs(dup_id, reg=reg)
    assert len(errs_dup) == 1 and "duplicate perturbation component" in errs_dup[0], errs_dup
    assert len(errs_dup[0]) <= MAX_MESSAGE

    # Duplicate check runs in single-file validate(..., "experiments") too
    errs_single = validate(dup_id["experiments"], "experiments", reg=reg)
    assert len(errs_single) == 1 and "duplicate perturbation component" in errs_single[0], errs_single
    assert len(errs_single[0]) <= MAX_MESSAGE

    # 5. Range quantities inside components are validated
    bad_qty = _issue_1133_entry()
    bad_qty["experiments"]["experiments"][0]["variable"]["components"][0]["time"] = {"min": 48, "max": 12, "unit": "h"}
    errs_qty = validate_entry_docs(bad_qty, reg=reg)
    assert any("$.experiments[0].variable.components[0].time" in e and "min (48)" in e for e in errs_qty), errs_qty


def test_variable_delivery_and_term_proposals_with_components(reg: Registry, tmp_path: Path) -> None:
    # 1. Missing delivery on non-model multi-component variable is refused
    no_del = _issue_1133_entry()
    del no_del["experiments"]["experiments"][0]["variable"]["delivery"]
    errs_del = validate_entry_docs(no_del, reg=reg)
    assert any("$.experiments[0].variable" in e and "delivery" in e for e in errs_del), errs_del

    # 2. Model covering ALL components inherits model delivery and refuses duplicate variable.delivery
    covered = _issue_1133_entry()
    covered["experiments"]["models"] = [
        {
            "model_id": "m_double",
            "taxon": RAT_TAXON,
            "perturbations": [
                {"action": "overexpression", "entity": copy.deepcopy(SCX_MOUSE)},
                {"action": "overexpression", "entity": copy.deepcopy(TCF3_MOUSE)},
            ],
            "delivery": {"mode": "in_culture"},
            "models_disease": [],
        }
    ]
    covered["experiments"]["contexts"][0]["model_id"] = "m_double"
    errs_cov = validate_entry_docs(covered, reg=reg)
    assert any("m_double" in e and "delivery" in e for e in errs_cov), errs_cov
    del covered["experiments"]["experiments"][0]["variable"]["delivery"]
    assert validate_entry_docs(covered, reg=reg) == []

    # 2b. Model covering ONLY 1/2 components does NOT cover variable; omitted delivery is refused
    partial_cov = _issue_1133_entry()
    partial_cov["experiments"]["models"] = [
        {
            "model_id": "m_single",
            "taxon": RAT_TAXON,
            "perturbations": [
                {"action": "overexpression", "entity": copy.deepcopy(SCX_MOUSE)},
            ],
            "delivery": {"mode": "in_culture"},
            "models_disease": [],
        }
    ]
    partial_cov["experiments"]["contexts"][0]["model_id"] = "m_single"
    del partial_cov["experiments"]["experiments"][0]["variable"]["delivery"]
    errs_partial = validate_entry_docs(partial_cov, reg=reg)
    assert any("$.experiments[0].variable" in e and "delivery" in e for e in errs_partial), errs_partial

    # 3. Term proposals extract unresolved candidates from all variable.components
    tp_entry = _issue_1133_entry()
    tp_entry["experiments"]["experiments"][0]["variable"]["components"] = [
        {"action": "overexpression", "entity": {"kind": "gene", "label": "FakePlasmidA", "taxon": MOUSE_TAXON}},
        {"action": "overexpression", "entity": {"kind": "gene", "label": "FakePlasmidB", "taxon": HUMAN_TAXON}},
    ]
    tp_entry["claims"]["claims"] = [copy.deepcopy(tp_entry["claims"]["claims"][0])]
    del tp_entry["claims"]["claims"][0]["conditions"]
    tp_entry["claims"]["claims"][0]["subject"]["entity"] = {
        "kind": "gene",
        "label": "FakePlasmidA",
        "taxon": MOUSE_TAXON,
    }
    entry_dir = _write_entry_dir(tp_entry, tmp_path / "tp_case")
    _, _, candidates = extract_unresolved_from_paper(entry_dir)
    by_label = {c["label"]: c for c in candidates}
    assert by_label["FakePlasmidA"]["taxon"] == MOUSE_TAXON
    assert by_label["FakePlasmidB"]["taxon"] == HUMAN_TAXON
    assert check_registry_ids(tp_entry, reg, "entry") == []


def test_collect_unresolved_terms_resolves_cross_species_component_under_donor_taxon(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    syn_dir = tmp_path / "reg_syn_donor"
    syn_dir.mkdir()
    (syn_dir / "curated_synonyms.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "synonyms": [
                    {
                        "id": TCF3_MOUSE["id"],
                        "type": "gene",
                        "add_synonyms": ["mE47 donor plasmid alias"],
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(reg, "_registry_dir", syn_dir)
    monkeypatch.setattr(reg, "_curated_synonyms_cache", None)

    entry = _issue_1133_entry()
    entry["paper"]["access_status"] = "open_access_reuse"
    entry["experiments"]["experiments"][0]["variable"]["components"][1]["entity"] = {
        "kind": "gene",
        "label": "mE47 donor plasmid alias",
        "taxon": MOUSE_TAXON,
    }
    entry["claims"]["claims"] = [copy.deepcopy(entry["claims"]["claims"][0])]
    entry["claims"]["claims"][0]["conditions"] = [
        {
            "role": "with",
            "entity": {
                "action": "overexpression",
                "entity": {"kind": "gene", "label": "mE47 donor plasmid alias", "taxon": MOUSE_TAXON},
            },
        }
    ]
    rows = collect_unresolved_terms([entry], reg=reg)
    keys = {(r["kind"], r["canonical_label"]) for r in rows}
    assert ("gene", "me47 donor plasmid alias") not in keys

    # Without explicit donor taxon, rat context taxon does NOT match the mouse gene synonym
    entry_rat_default = copy.deepcopy(entry)
    del entry_rat_default["experiments"]["experiments"][0]["variable"]["components"][1]["entity"]["taxon"]
    del entry_rat_default["claims"]["claims"][0]["conditions"][0]["entity"]["entity"]["taxon"]
    rows_rat = collect_unresolved_terms([entry_rat_default], reg=reg)
    keys_rat = {(r["kind"], r["canonical_label"]) for r in rows_rat}
    assert ("gene", "me47 donor plasmid alias") in keys_rat
