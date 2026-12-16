"""Tests for KAN-300: reject single-gene stand-in IDs for named multi-subunit complexes."""

from __future__ import annotations

import copy
import gzip
import hashlib
import json
import socket
import sqlite3
from pathlib import Path
from typing import Any

import pytest
import yaml

from a4b import paper_text
from a4b.kan116_exclusions import is_kan116_unresolved_error
from a4b.paper_check_v02 import check_entry
from a4b.registry import MONDO_EXACT_SYNONYMS_SHA256, Registry
from a4b.schema_v02 import validate_entry_docs


REPO_ROOT = Path(__file__).resolve().parents[1]
VALID_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan152" / "valid_entry"

BASE_QUOTES = {
    "K152.c01": "FAKE_GENE_1 expression was higher in fixture disease A than in healthy donors.",
    "K152.c02": "Higher FAKE_GENE_1 levels marked fixture disease A.",
    "K152.c03": "Higher FAKE_GENE_2 was associated with shorter overall survival in fixture disease A.",
    "K152.c04": "Fixture sign A marked fixture disease A in every cohort.",
    "K152.c05": "Higher FAKE_GENE_3 predicted fixture outcome B.",
}
DISEASE_QUOTE = "Fixture cells serve as a model of fixture disease A."
PAPER_TEXT = " ".join([*BASE_QUOTES.values(), DISEASE_QUOTE])


@pytest.fixture(autouse=True)
def _block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> Any:
        raise AssertionError("network access is disallowed in unit tests")

    monkeypatch.setattr(paper_text, "_http_get", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture(scope="module")
def reg() -> Registry:
    r = Registry.load(REPO_ROOT)
    try:
        yield r
    finally:
        r.close()


def _load_valid_docs(taxon: str = "NCBITaxon:9606") -> dict[str, Any]:
    docs = {
        name: yaml.safe_load((VALID_FIXTURE / f"{name}.yaml").read_text(encoding="utf-8"))
        for name in ("paper", "experiments", "claims")
    }
    for doc in docs.values():
        doc["schema_version"] = "0.4"
    docs["paper"].update(access_status="open_access_reuse", license="CC-BY-4.0", pmcid="PMC0000300")
    for claim in docs["claims"]["claims"]:
        claim["locator"]["quote"] = BASE_QUOTES[claim["claim_id"]]
    model_system = "human_in_vivo" if taxon == "NCBITaxon:9606" else "animal_in_vivo"
    docs["experiments"]["contexts"][0].update(taxon=taxon, model_system=model_system)
    docs["experiments"]["models"] = [
        {
            "model_id": "m_fixture",
            "taxon": taxon,
            "perturbations": [],
            "delivery": {"mode": "in_culture"},
            "models_disease": [{"disease": {"kind": "disease", "label": "fixture disease A"}, "quote": DISEASE_QUOTE}],
        }
    ]
    return docs


def _write_entry(tmp_path: Path, docs: dict[str, Any], name: str = "entry") -> tuple[Path, Path]:
    entry_dir = tmp_path / name
    entry_dir.mkdir(parents=True, exist_ok=True)
    for key, doc in docs.items():
        (entry_dir / f"{key}.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    txt_file = tmp_path / f"{name}.txt"
    txt_file.write_text(PAPER_TEXT, encoding="utf-8")
    return entry_dir, txt_file


@pytest.mark.parametrize(
    "taxon,kind,gene_id,label,expected_cpx",
    [
        # Probe 01 (KAN-116 F1) & gene/rna/protein variants
        ("NCBITaxon:9606", "gene", "ENSG00000198793", "mTORC1", "FPLX:mTORC1"),
        ("NCBITaxon:9606", "gene", "ENSG00000198793", "mTORC1 complex", "CPX-503"),
        ("NCBITaxon:9606", "rna", "ENSG00000198793", "mTORC1", "FPLX:mTORC1"),
        ("NCBITaxon:9606", "protein", "ENSG00000198793", "mTORC1", "FPLX:mTORC1"),
        ("NCBITaxon:9606", "protein", "ENSG00000141564", "TORC1", "FPLX:mTORC1"),
        # Lookalike and spacing evasion
        ("NCBITaxon:9606", "protein", "ENSG00000198793", "mTOR\u04211", "FPLX:mTORC1"),
        ("NCBITaxon:9606", "protein", "ENSG00000198793", "mTORC1  complex", "CPX-503"),
        # Cross-species ortholog stand-ins (mouse)
        ("NCBITaxon:10090", "gene", "ENSMUSG00000028991", "mTORC1", "FPLX:mTORC1"),
        ("NCBITaxon:10090", "protein", "ENSMUSG00000025583", "mTORC1", "FPLX:mTORC1"),
        ("NCBITaxon:10090", "protein", "ENSMUSG00000024927", "NF-\u03baB", "FPLX:NFkappaB"),
        ("NCBITaxon:10090", "gene", "ENSMUSG00000028163", "NF\u03baB", "FPLX:NFkappaB"),
        ("NCBITaxon:10090", "protein", "ENSMUSG00000041417", "PI3K", "FPLX:PI3K"),
        ("NCBITaxon:10090", "protein", "ENSMUSG00000005469", "PKA", "FPLX:PKA"),
        ("NCBITaxon:10090", "protein", "ENSMUSG00000025383", "IL-23", "FPLX:IL23"),
        # PTM prefixes, phospho-site parens/bare sites, ratio, and relative_to_total wrappers
        ("NCBITaxon:9606", "protein", "ENSG00000132356", "p-AMPK (Thr172)", "FPLX:AMPK"),
        ("NCBITaxon:9606", "protein", "ENSG00000132356", "pAMPK", "FPLX:AMPK"),
        ("NCBITaxon:9606", "protein", "ENSG00000132356", "p-AMPK Thr172", "FPLX:AMPK"),
        ("NCBITaxon:9606", "protein", "ENSG00000132356", "pPhospho-AMPK", "FPLX:AMPK"),
        ("NCBITaxon:9606", "protein", "ENSG00000132356", "pAMPK/AMPK", "FPLX:AMPK"),
        ("NCBITaxon:9606", "protein", "ENSG00000132356", "p-AMPK/AMPK ratio", "FPLX:AMPK"),
        ("NCBITaxon:9606", "protein", "ENSG00000198793", "pmTORC1", "FPLX:mTORC1"),
        ("NCBITaxon:10090", "protein", "ENSMUSG00000024927", "p-NF-\u03baB", "FPLX:NFkappaB"),
        ("NCBITaxon:10090", "protein", "ENSMUSG00000024927", "p-NF-\u03baB/NF-\u03baB", "FPLX:NFkappaB"),
        ("NCBITaxon:9606", "protein", "ENSG00000198793", "phospho-mTORC1 relative to total mTORC1", "FPLX:mTORC1"),
        # Bare names of "<name> complex", spelling variants, and wrappers
        ("NCBITaxon:9606", "protein", "ENSG00000149357", "Ragulator", "CPX-4741"),
        ("NCBITaxon:9606", "protein", "ENSG00000125686", "mediator", "GO:0016592"),
        ("NCBITaxon:9606", "protein", "ENSG00000136824", "condensin", "GO:0000796"),
        ("NCBITaxon:9606", "protein", "ENSG00000164654", "GATOR2", "CPX-6227"),
        ("NCBITaxon:9606", "protein", "ENSG00000100804", "26S proteasome", "CPX-5993"),
        ("NCBITaxon:9606", "protein", "ENSG00000198793", "the mTORC1 complex", "CPX-503"),
        ("NCBITaxon:9606", "protein", "ENSG00000198793", "mTOR-C1", "FPLX:mTORC1"),
        ("NCBITaxon:9606", "protein", "ENSG00000132356", "AMPK heterotrimer", "FPLX:AMPK"),
        ("NCBITaxon:9606", "protein", "ENSG00000173039", "NFkB", "FPLX:NFkappaB"),
        ("NCBITaxon:9606", "protein", "ENSG00000173039", "NF-kappa B", "FPLX:NFkappaB"),
        ("NCBITaxon:9606", "protein", "ENSG00000259207", "integrin \u03b1v\u03b23", "FPLX:VTNR"),
        ("NCBITaxon:9606", "protein", "ENSG00000164171", "integrin \u03b12\u03b21", "FPLX:ITGA2B1"),
        # FamPlex families typed as complex (N6)
        ("NCBITaxon:9606", "protein", "ENSG00000278540", "ACC", "FPLX:ACC"),
        ("NCBITaxon:9606", "protein", "ENSG00000075624", "Actin", "FPLX:Actin"),
        ("NCBITaxon:9606", "protein", "ENSG00000187555", "Deubiquitinase", "FPLX:Deubiquitinase"),
        # Multi-subunit heteromer complexes sharing labels with homomers / symbol-in-name complexes (B2)
        ("NCBITaxon:9606", "protein", "ENSG00000152556", "PFK-1", "CPX-2002"),
        ("NCBITaxon:9606", "protein", "ENSG00000167996", "ferritin", "GO:0070288"),
        ("NCBITaxon:9606", "protein", "ENSG00000137752", "NLRP3 inflammasome", "CPX-4141"),
        ("NCBITaxon:9606", "protein", "ENSG00000162711", "NLRP3 inflammasome", "CPX-4141"),
        ("NCBITaxon:10090", "protein", "ENSMUSG00000032691", "NLRP3 inflammasome", "CPX-4141"),
        ("NCBITaxon:9606", "protein", "ENSG00000162711", "NALP3 inflammasome", "CPX-4141"),
        ("NCBITaxon:9606", "protein", "ENSG00000146648", "Grb2-EGFR complex", "GO:0070436"),
        ("NCBITaxon:9606", "protein", "ENSG00000146648", "Grb2-EGFR", "GO:0070436"),
        ("NCBITaxon:9606", "protein", "ENSG00000120868", "apoptosome", "CPX-3762"),
        # N4: unrelated single-subunit CPX must not shield distinct multi-subunit GO complexes
        ("NCBITaxon:9606", "protein", "ENSG00000089685", "chromosome passenger", "GO:0032133"),
        ("NCBITaxon:9606", "protein", "ENSG00000064012", "death-inducing signaling", "GO:0031264"),
        ("NCBITaxon:9606", "protein", "ENSG00000109320", "I-kappaB/NF-kappaB", "GO:0033256"),
        ("NCBITaxon:9606", "protein", "ENSG00000211899", "B cell receptor", "GO:0019815"),
        # GO:0032991 complex & stripping trailing " complex"
        ("NCBITaxon:9606", "protein", "ENSG00000100150", "GATOR1 complex", "CPX-6226"),
        ("NCBITaxon:9606", "protein", "ENSG00000100150", "SEACIT complex", "GO:1990130"),
        ("NCBITaxon:10090", "protein", "ENSMUSG00000024927", "NF-\u03baB complex", "FPLX:NFkappaB"),
    ],
)
def test_rejects_single_gene_standins_for_complexes(
    reg: Registry,
    taxon: str,
    kind: str,
    gene_id: str,
    label: str,
    expected_cpx: str,
) -> None:
    docs = _load_valid_docs(taxon=taxon)
    docs["claims"]["claims"][0]["object"] = {"kind": kind, "id": gene_id, "label": label}
    errs = validate_entry_docs(docs, REPO_ROOT, reg=reg, strict_unresolved=True)
    assert len(errs) == 1, errs
    assert "single-gene stand-in" in errs[0], errs
    assert expected_cpx in errs[0], errs
    if expected_cpx.startswith("FPLX:"):
        assert "multi-subunit complex or family" in errs[0], errs
    else:
        assert "multi-subunit complex " in errs[0], errs
    assert not is_kan116_unresolved_error(errs[0])


@pytest.mark.parametrize(
    "taxon,kind,gene_id,label,expected_cpx,gene_sym",
    [
        # D1(b): non-member gene whose alias equals a complex's primary name
        ("NCBITaxon:9606", "protein", "ENSG00000137507", "GARP", "FPLX:GARP", "LRRC32"),
        ("NCBITaxon:10090", "protein", "ENSMUSG00000090958", "GARP", "FPLX:GARP", "Lrrc32"),
        ("NCBITaxon:9606", "gene", "ENSG00000152804", "HEX", "FPLX:HEX", "HHEX"),
        ("NCBITaxon:10090", "gene", "ENSMUSG00000024986", "Hex", "FPLX:HEX", "Hhex"),
        ("NCBITaxon:9606", "protein", "ENSG00000173638", "RFC", "FPLX:RFC", "SLC19A1"),
        ("NCBITaxon:10090", "protein", "ENSMUSG00000001436", "RFC", "FPLX:RFC", "Slc19a1"),
        # Wrong-gene acronym collisions matching a complex's primary name
        ("NCBITaxon:9606", "protein", "ENSG00000164951", "PDH", "FPLX:PDH", "PDP1"),
        ("NCBITaxon:9606", "protein", "ENSG00000204256", "FSH", "FPLX:FSH", "BRD2"),
        ("NCBITaxon:9606", "protein", "ENSG00000083444", "LH", "FPLX:LH", "PLOD1"),
    ],
)
def test_nonmember_primary_name_collision_gets_distinct_symbol_guidance(
    reg: Registry,
    taxon: str,
    kind: str,
    gene_id: str,
    label: str,
    expected_cpx: str,
    gene_sym: str,
) -> None:
    docs = _load_valid_docs(taxon=taxon)
    docs["claims"]["claims"][0]["object"] = {"kind": kind, "id": gene_id, "label": label}
    errs = validate_entry_docs(docs, REPO_ROOT, reg=reg, strict_unresolved=True)
    assert len(errs) == 1, errs
    msg = errs[0]
    assert "the registry does not list" in msg, msg
    assert "as a subunit/member" in msg, msg
    assert "is not a subunit" not in msg, msg
    assert expected_cpx in msg, msg
    assert f"{label} ({gene_sym})" in msg, msg
    assert "include " in msg and "in the label" in msg, msg
    assert "single-gene stand-in" not in msg, msg
    assert "kind 'complex'" in msg, msg
    assert not is_kan116_unresolved_error(msg)

    # Putting the gene symbol in the label (or using the bare symbol) passes strict validation
    for fixed_label in (f"{label} ({gene_sym})", gene_sym):
        docs_fixed = _load_valid_docs(taxon=taxon)
        docs_fixed["claims"]["claims"][0]["object"] = {"kind": kind, "id": gene_id, "label": fixed_label}
        assert validate_entry_docs(docs_fixed, REPO_ROOT, reg=reg, strict_unresolved=True) == []


def test_nonmember_genetic_perturbation_omits_complex_and_protein_kinds(reg: Registry) -> None:
    docs = _load_valid_docs(taxon="NCBITaxon:9606")
    docs["experiments"]["models"][0]["perturbations"] = [
        {"action": "knockout", "entity": {"kind": "gene", "id": "ENSG00000137507", "label": "GARP"}}
    ]
    errs = validate_entry_docs(docs, REPO_ROOT, reg=reg, strict_unresolved=True)
    assert len(errs) == 1, errs
    msg = errs[0]
    assert "the registry does not list LRRC32" in msg, msg
    assert "GARP (LRRC32)" in msg, msg
    assert "omit id" in msg, msg
    assert "kind 'complex'" not in msg and "kind 'protein'" not in msg, msg


def test_complex_standin_deterministic_order_and_non_gene_guard(reg: Registry) -> None:
    # Kills r_sort_off: primary FPLX match sorts ahead of synonym CPX match (opposite of ID order)
    mtor = reg.get("ENSG00000198793")
    assert mtor is not None
    hits = [h["id"] for h in reg.complex_standin_matches("mTORC1", mtor)]
    assert hits.index("FPLX:mTORC1") < hits.index("CPX-503"), hits
    # And complex sorts ahead of cellular_component (GO:)
    depdc5 = reg.get("ENSG00000100150")
    assert depdc5 is not None
    gator_hits = [h["id"] for h in reg.complex_standin_matches("GATOR1 complex", depdc5)]
    assert gator_hits.index("CPX-6226") < gator_hits.index("GO:1990130"), gator_hits
    # Kills r_gene_type_any: non-gene term passed directly to helper returns empty
    assert reg.complex_standin_matches("mTORC1", {"id": "FPLX:mTORC1", "type": "complex", "name": "non_matching_name"}) == []


def test_standin_refused_in_perturbations_conditions_measures_and_check_entry(
    tmp_path: Path,
    reg: Registry,
) -> None:
    docs = _load_valid_docs(taxon="NCBITaxon:10090")
    docs["experiments"]["models"][0]["perturbations"] = [
        {"action": "knockout", "entity": {"kind": "gene", "id": "ENSMUSG00000028163", "label": "NF\u03baB"}}
    ]
    docs["claims"]["claims"][0]["conditions"] = [
        {"role": "with", "entity": {"kind": "protein", "id": "ENSMUSG00000041417", "label": "PI3K"}}
    ]
    docs["claims"]["claims"][1]["object"] = {
        "kind": "measured_outcome",
        "label": "mTORC1 activity",
        "measures": {"kind": "protein", "id": "ENSMUSG00000028991", "label": "mTORC1"},
    }
    errs = validate_entry_docs(docs, REPO_ROOT, reg=reg, strict_unresolved=True)
    assert len(errs) == 3, errs
    pert_err = next(e for e in errs if "models[0].perturbations[0].entity.id" in e)
    # N1: genetic perturbations accept only gene/rna, so refusal never suggests kind 'complex' or 'protein'
    assert "kind 'complex'" not in pert_err and "kind 'protein'" not in pert_err, pert_err
    assert "subunit" in pert_err and "omit id" in pert_err, pert_err
    assert any("claims[0].conditions[0].entity.id" in e for e in errs), errs
    assert any("claims[1].object.measures.id" in e for e in errs), errs

    # Both genetic perturbation fixes suggested by N1 (named subunit or omitted id) pass
    docs_pert_sub = _load_valid_docs(taxon="NCBITaxon:10090")
    docs_pert_sub["experiments"]["models"][0]["perturbations"] = [
        {"action": "knockout", "entity": {"kind": "gene", "id": "ENSMUSG00000050697", "label": "AMPK\u03b11"}}
    ]
    assert validate_entry_docs(docs_pert_sub, REPO_ROOT, reg=reg, strict_unresolved=True) == []
    docs_pert_noid = _load_valid_docs(taxon="NCBITaxon:10090")
    docs_pert_noid["experiments"]["models"][0]["perturbations"] = [
        {"action": "knockdown", "entity": {"kind": "gene", "label": "NF-\u03baB"}, "detail": "siRNA"}
    ]
    assert validate_entry_docs(docs_pert_noid, REPO_ROOT, reg=reg, strict_unresolved=True) == []

    # Claim-level genetic perturbation (subject) and experiment variable/component also receive N1 guidance
    docs_claim_pert = _load_valid_docs(taxon="NCBITaxon:10090")
    docs_claim_pert["experiments"]["experiments"][0]["variable"] = {
        "action": "knockdown",
        "entity": {"kind": "gene", "id": "ENSMUSG00000050697", "label": "AMPK"},
        "delivery": {"mode": "in_culture"},
    }
    docs_claim_pert["claims"]["claims"][0]["subject"] = {
        "action": "knockout",
        "entity": {"kind": "gene", "id": "ENSMUSG00000028163", "label": "NF-\u03baB"},
    }
    docs_claim_pert["claims"]["claims"][0]["predicate"] = "decreases"
    docs_claim_pert["claims"]["claims"][0]["direction"] = "decrease"
    docs_claim_pert["claims"]["claims"][0]["asserted_strength"] = "causal"
    claim_pert_errs = validate_entry_docs(docs_claim_pert, REPO_ROOT, reg=reg, strict_unresolved=True)
    assert len(claim_pert_errs) == 2, claim_pert_errs
    for e in claim_pert_errs:
        assert "kind 'complex'" not in e and "kind 'protein'" not in e, e
        assert "omit id" in e, e

    # Additional genetic-perturbation slots/actions (components, claim conditions/comparator, overexpression, mutation)
    # and treatment action on protein (must keep kind 'complex' guidance, killing n1_add_treatment)
    docs_var_comp = _load_valid_docs(taxon="NCBITaxon:10090")
    docs_var_comp["experiments"]["experiments"][0]["variable"] = {
        "components": [
            {"action": "overexpression", "entity": {"kind": "gene", "id": "ENSMUSG00000050697", "label": "AMPK"}}
        ],
        "delivery": {"mode": "in_culture"},
    }
    docs_var_comp["claims"]["claims"][0]["conditions"] = [
        {
            "role": "via",
            "entity": {
                "action": "mutation",
                "detail": "kinase dead",
                "entity": {"kind": "gene", "id": "ENSMUSG00000028991", "label": "mTORC1"},
            },
        }
    ]
    docs_var_comp["claims"]["claims"][0]["comparison"] = {
        "type": "two_group",
        "comparator": {"action": "knockout", "entity": {"kind": "gene", "id": "ENSMUSG00000028163", "label": "NF-\u03baB"}},
    }
    slot_errs = validate_entry_docs(docs_var_comp, REPO_ROOT, reg=reg, strict_unresolved=True)
    assert len(slot_errs) == 3, slot_errs
    for expected_path in (
        "experiments[0].variable.components[0].entity.id",
        "claims[0].conditions[0].entity.entity.id",
        "claims[0].comparison.comparator.entity.id",
    ):
        matched = [e for e in slot_errs if expected_path in e]
        assert len(matched) == 1, (expected_path, slot_errs)
        assert "kind 'complex'" not in matched[0] and "kind 'protein'" not in matched[0], matched[0]
        assert "omit id" in matched[0], matched[0]

    docs_treat = _load_valid_docs(taxon="NCBITaxon:9606")
    docs_treat["experiments"]["experiments"][0]["variable"] = {
        "action": "treatment",
        "entity": {"kind": "protein", "id": "ENSG00000198793", "label": "mTORC1"},
        "delivery": {"mode": "in_culture"},
    }
    treat_errs = validate_entry_docs(docs_treat, REPO_ROOT, reg=reg, strict_unresolved=True)
    assert len(treat_errs) == 1 and "kind 'complex'" in treat_errs[0], treat_errs

    # Non-strict mode keeps legacy reads working without refusing stored stand-in entries
    assert validate_entry_docs(docs, REPO_ROOT, reg=reg, strict_unresolved=False) == []

    # check_entry end-to-end refuses stand-in with FORMAT error
    docs_one = _load_valid_docs(taxon="NCBITaxon:9606")
    docs_one["claims"]["claims"][0]["object"] = {"kind": "gene", "id": "ENSG00000198793", "label": "mTORC1"}
    entry_dir, txt_file = _write_entry(tmp_path, docs_one, "standin_entry")
    out = check_entry(entry_dir, txt_file)
    assert out["result"] == "refused"
    assert any(
        e["kind"] == "FORMAT" and "single-gene stand-in" in e["message"] and "FPLX:mTORC1" in e["message"]
        for e in out["errors"]
    ), out["errors"]


@pytest.mark.parametrize(
    "taxon,entity",
    [
        # Valid ComplexPortal / FamPlex / GO complex IDs and documented ID-less complexes
        ("NCBITaxon:9606", {"kind": "protein", "id": "FPLX:mTORC1", "label": "mTORC1"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "CPX-503", "label": "mTORC1 complex"}),
        (
            "NCBITaxon:9606",
            {
                "kind": "protein",
                "id": "FPLX:AMPK",
                "label": "p-AMPK (Thr172)",
                "form": {"modifications": [{"type": "phosphorylation", "residue": "T", "position": 172}]},
            },
        ),
        ("NCBITaxon:10090", {"kind": "protein", "id": "FPLX:NFkappaB", "label": "NF-\u03baB"}),
        ("NCBITaxon:9606", {"kind": "complex", "id": "FPLX:mTORC1", "label": "mTORC1"}),
        ("NCBITaxon:9606", {"kind": "complex", "id": "CPX-503", "label": "mTORC1 complex"}),
        ("NCBITaxon:9606", {"kind": "complex", "id": "GO:1990130", "label": "GATOR1 complex"}),
        ("NCBITaxon:9606", {"kind": "complex", "label": "Gtr1-Gtr2"}),
        ("NCBITaxon:10090", {"kind": "complex", "label": "v-ATPase"}),
        ("NCBITaxon:10090", {"kind": "complex", "label": "mTORC1 (Mtor)"}),
        # Valid protein_family IDs on protein
        ("NCBITaxon:9606", {"kind": "protein", "id": "FPLX:ERK", "label": "ERK1/2"}),
        # Canonical gene primary names that collide with a complex name/synonym
        ("NCBITaxon:9606", {"kind": "gene", "id": "ENSG00000134982", "label": "APC"}),
        ("NCBITaxon:9606", {"kind": "gene", "id": "ENSG00000198793", "label": "MTOR"}),
        ("NCBITaxon:6239", {"kind": "gene", "id": "WBGene00001851", "label": "hif-1"}),
        ("NCBITaxon:3702", {"kind": "gene", "id": "AT3G54340", "label": "AP3"}),
        # Non-member gene whose alias is a complex synonym (kills r_membership_ignored)
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000105662", "label": "TORC1"}),
        # Homomeric single-gene complexes (< 2 distinct subunit genes) and N3 homomer labels
        ("NCBITaxon:10090", {"kind": "protein", "id": "ENSMUSG00000028645", "label": "GLUT1"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000117394", "label": "GLUT1 (SLC2A1)"}),
        ("NCBITaxon:10090", {"kind": "protein", "id": "ENSMUSG00000063727", "label": "OPG"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000089685", "label": "survivin"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000089685", "label": "Baculoviral IAP repeat-containing protein 5 complex"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000138622", "label": "HCN channel"}),
        ("NCBITaxon:10090", {"kind": "protein", "id": "ENSMUSG00000032338", "label": "HCN channel"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000138622", "label": "Potassium/sodium hyperpolarization-activated cyclic nucleotide-gated channel 4 tetramer"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000138722", "label": "Multimerin complex"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000166736", "label": "5-HT3 receptor"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000166736", "label": "5-HT3A receptor"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000152661", "label": "Connexin 43"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000211896", "label": "IgG"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000211899", "label": "IgM"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000167996", "label": "FTH1"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000089041", "label": "P2X7 receptor"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000184584", "label": "STING"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000141510", "label": "p53"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000232810", "label": "TNF"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000121858", "label": "TRAIL"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000102245", "label": "CD40L"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000171105", "label": "insulin receptor"}),
        # Gene-synonym guard on via_plus_cpx_only GO complex matches (kills n3_gene_syn_guard_off)
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000106546", "label": "aryl hydrocarbon receptor"}),
        # Legitimate PTM / subunit / non-complex protein labels (KAN-116 F1 guard)
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000138814", "label": "PPP2B"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000138814", "label": "ppp2b"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000137154", "label": "phospho-S6"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000137154", "label": "ribosomal protein S6"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000161011", "label": "p62"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000162409", "label": "AMPK\u03b12"}),
        ("NCBITaxon:10090", {"kind": "protein", "id": "ENSMUSG00000028163", "label": "NF-kappaB p50"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000121879", "label": "PI3K p110alpha"}),
        ("NCBITaxon:9606", {"kind": "gene", "id": "ENSG00000169896", "label": "CR3 (ITGAM/CD11b)"}),
        ("NCBITaxon:10090", {"kind": "rna", "id": "ENSMUSG00000017716", "label": "survivin"}),
        ("NCBITaxon:10090", {"kind": "protein", "id": "ENSMUSG00000028284", "label": "TAK1"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000172977", "label": "Tip60"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000014216", "label": "calpain-1"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000105329", "label": "TGF-beta"}),
    ],
)
def test_preserves_valid_complexes_and_legitimate_gene_protein_labels(
    reg: Registry,
    taxon: str,
    entity: dict[str, Any],
) -> None:
    docs = _load_valid_docs(taxon=taxon)
    docs["claims"]["claims"][0]["object"] = entity
    assert validate_entry_docs(docs, REPO_ROOT, reg=reg, strict_unresolved=True) == []


def test_non_complex_cellular_component_ignored_and_caches_clear_on_close(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)
    reg_dir = tmp_path / "reg_go_cc"
    reg_dir.mkdir()
    seed = yaml.safe_load((REPO_ROOT / "registry" / "seed_terms.yaml").read_text(encoding="utf-8"))
    seed["terms"].append(
        {
            "id": "CPX-9902",
            "type": "complex",
            "name": "SeedOverrideName",
            "synonyms": ["SeedOverrideSyn"],
        }
    )
    (reg_dir / "seed_terms.yaml").write_text(yaml.safe_dump(seed, sort_keys=False), encoding="utf-8")

    def _write_gz(name: str, lines: list[str]) -> tuple[str, str]:
        p = reg_dir / name
        with gzip.open(p, "wt", encoding="utf-8") as f:
            for ln in lines:
                f.write(ln + "\n")
        return hashlib.sha256(p.read_bytes()).hexdigest(), name

    terms_lines = [
        json.dumps({"id": "ENSG00000198793", "type": "gene", "taxon": "NCBITaxon:9606", "name": "MTOR", "synonyms": []}),
        json.dumps({"id": "ENSG00000141564", "type": "gene", "taxon": "NCBITaxon:9606", "name": "RPTOR", "synonyms": []}),
        json.dumps({"id": "ENSG00000167965", "type": "gene", "taxon": "NCBITaxon:9606", "name": "MLST8", "synonyms": []}),
        json.dumps({"id": "ENSMUSG00000028991", "type": "gene", "taxon": "NCBITaxon:10090", "name": "Mtor", "synonyms": []}),
        json.dumps({"id": "GO:0032991", "type": "cellular_component", "name": "protein-containing complex", "synonyms": []}),
        json.dumps({"id": "GO:0099901", "type": "cellular_component", "name": "TORC1-like assembly", "synonyms": ["TORC1A"]}),
        json.dumps({"id": "GO:0099902", "type": "cellular_component", "name": "TORC1-like subassembly", "synonyms": []}),
        json.dumps({"id": "GO:0099903", "type": "cellular_component", "name": "SynthBar complex", "synonyms": []}),
        json.dumps({"id": "GO:0099904", "type": "cellular_component", "name": "SoloOrHetero complex", "synonyms": []}),
        json.dumps({"id": "GO:0099905", "type": "cellular_component", "name": "SoloOrHetero complex", "synonyms": []}),
        json.dumps({"id": "GO:0099906", "type": "cellular_component", "name": "TwoSubGo complex", "synonyms": []}),
        json.dumps({"id": "GO:0099907", "type": "cellular_component", "name": "NonCpxOne complex", "synonyms": []}),
        json.dumps({"id": "GO:0099908", "type": "cellular_component", "name": "DualMemberColl", "synonyms": []}),
        json.dumps({"id": "GO:0099909", "type": "cellular_component", "name": "DualColl", "synonyms": []}),
        json.dumps({"id": "GO:0005634", "type": "cellular_component", "name": "nucleus", "synonyms": ["nuclear compartment"]}),
        json.dumps({"id": "CPX-9901", "type": "complex", "name": "OtherCpx", "synonyms": ["DualMemberColl"]}),
        json.dumps({"id": "CPX-9902", "type": "complex", "name": "Stale-V1-Name", "synonyms": []}),
        json.dumps({"id": "CPX-9903", "type": "complex", "name": "ObsoleteComplex", "synonyms": [], "obsolete": True}),
        json.dumps({"id": "CPX-9904", "type": "complex", "name": "SynthBar complex", "synonyms": []}),
        json.dumps({"id": "CPX-9905", "type": "complex", "name": "TwoSubGo complex", "synonyms": []}),
        json.dumps({"id": "ZZZ:DualColl", "type": "complex", "name": "DualColl", "synonyms": []}),
        json.dumps({"id": "FPLX:DualMemberNon", "type": "complex", "name": "DualMemberColl", "synonyms": []}),
        json.dumps({"id": "FPLX:OneMem", "type": "complex", "name": "NonCpxOne complex", "synonyms": []}),
    ]
    terms_sha, _ = _write_gz("registry_v1_terms.jsonl.gz", terms_lines)
    orth_sha, _ = _write_gz(
        "registry_v1_orthologs.tsv.gz",
        [
            "mouse_gene\thuman_gene\trelation_type\tensembl_homology_type\tmember_type\tis_high_confidence\tgoc_score\twga_coverage",
            "ENSMUSG00000028991\tENSG00000198793\tortholog_one2one\tortholog_one2one\tprotein_coding\t1\t100\t100",
        ],
    )
    par_sha, _ = _write_gz(
        "registry_v1_parents.tsv.gz",
        [
            "child_id\tparent_id\trelation",
            "GO:0099901\tGO:0032991\tis_a",
            "GO:0099902\tGO:0099901\tpart_of",
            "GO:0099908\tGO:0032991\tis_a",
            "GO:0099909\tGO:0032991\tis_a",
        ],
    )
    mems_sha, _ = _write_gz(
        "registry_v1_set_members.tsv.gz",
        [
            "set_id\tgene_id\tmember_role\tstoichiometry\tsource\trelease\tlicence\tlicence_layer",
            # Members attached only on descendant GO:0099902 (kills r_go_desc_members_off)
            "GO:0099902\tENSG00000198793\tannotated_gene\t\tgoa\t1\tCC0\topen_core",
            "GO:0099902\tENSG00000141564\tannotated_gene\t\tgoa\t1\tCC0\topen_core",
            "GO:0099903\tENSG00000198793\tannotated_gene\t\tgoa\t1\tCC0\topen_core",
            "GO:0099903\tENSG00000141564\tannotated_gene\t\tgoa\t1\tCC0\topen_core",
            "GO:0099904\tENSG00000198793\tannotated_gene\t\tgoa\t1\tCC0\topen_core",
            "GO:0099905\tENSG00000198793\tannotated_gene\t\tgoa\t1\tCC0\topen_core",
            "GO:0099905\tENSG00000141564\tannotated_gene\t\tgoa\t1\tCC0\topen_core",
            "GO:0099906\tENSG00000198793\tannotated_gene\t\tgoa\t1\tCC0\topen_core",
            "GO:0099906\tENSG00000141564\tannotated_gene\t\tgoa\t1\tCC0\topen_core",
            "GO:0099906\tENSG00000167965\tannotated_gene\t\tgoa\t1\tCC0\topen_core",
            "GO:0099907\tENSG00000198793\tannotated_gene\t\tgoa\t1\tCC0\topen_core",
            "GO:0099907\tENSG00000141564\tannotated_gene\t\tgoa\t1\tCC0\topen_core",
            "GO:0099908\tENSG00000198793\tannotated_gene\t\tgoa\t1\tCC0\topen_core",
            "GO:0099908\tENSG00000141564\tannotated_gene\t\tgoa\t1\tCC0\topen_core",
            "GO:0099909\tENSG00000141564\tannotated_gene\t\tgoa\t1\tCC0\topen_core",
            "GO:0099909\tENSG00000167965\tannotated_gene\t\tgoa\t1\tCC0\topen_core",
            "GO:0005634\tENSG00000198793\tannotated_gene\t\tgoa\t1\tCC0\topen_core",
            "GO:0005634\tENSG00000141564\tannotated_gene\t\tgoa\t1\tCC0\topen_core",
            "CPX-9901\tENSG00000141564\tsubunit\t1\tcp\t1\tCC0\topen_core",
            "CPX-9901\tENSG00000167965\tsubunit\t1\tcp\t1\tCC0\topen_core",
            "CPX-9902\tENSG00000198793\tsubunit\t1\tcp\t1\tCC0\topen_core",
            "CPX-9902\tENSG00000141564\tsubunit\t1\tcp\t1\tCC0\topen_core",
            "CPX-9903\tENSG00000198793\tsubunit\t1\tcp\t1\tCC0\topen_core",
            "CPX-9903\tENSG00000141564\tsubunit\t1\tcp\t1\tCC0\topen_core",
            "CPX-9904\tENSG00000141564\tsubunit\t1\tcp\t1\tCC0\topen_core",
            "CPX-9905\tENSG00000198793\tsubunit\t1\tcp\t1\tCC0\topen_core",
            "CPX-9905\tENSG00000141564\tsubunit\t1\tcp\t1\tCC0\topen_core",
            "ZZZ:DualColl\tENSG00000141564\tmember\t\tfp\t1\tCC0\topen_core",
            "ZZZ:DualColl\tENSG00000167965\tmember\t\tfp\t1\tCC0\topen_core",
            "FPLX:DualMemberNon\tENSG00000141564\tmember\t\tfp\t1\tCC0\topen_core",
            "FPLX:DualMemberNon\tENSG00000167965\tmember\t\tfp\t1\tCC0\topen_core",
            "FPLX:OneMem\tENSG00000198793\tmember\t\tfp\t1\tCC0\topen_core",
        ],
    )
    tax_lines = [
        json.dumps({"id": "NCBITaxon:9606", "name": "Homo sapiens", "rank": "species", "synonyms": ["human"]}),
        json.dumps({"id": "NCBITaxon:10090", "name": "Mus musculus", "rank": "species", "synonyms": ["mouse"]}),
    ]
    stax_sha, _ = _write_gz("registry_v1_species_taxa.jsonl.gz", tax_lines)
    (reg_dir / "mondo_exact_synonyms.tsv.gz").write_bytes(
        (REPO_ROOT / "registry" / "mondo_exact_synonyms.tsv.gz").read_bytes()
    )
    manifest = {
        "schema_version": "0.1",
        "snapshot": {"file": "registry_v1_terms.jsonl.gz", "sha256": terms_sha},
        "orthologs": {
            "file": "registry_v1_orthologs.tsv.gz",
            "sha256": orth_sha,
            "taxon": "NCBITaxon:10090",
            "source": "synth",
            "release": "1",
            "relations": 1,
        },
        "parents": {"file": "registry_v1_parents.tsv.gz", "sha256": par_sha, "relations": 4},
        "set_members": {"file": "registry_v1_set_members.tsv.gz", "sha256": mems_sha, "relations": 32},
        "species_taxa": {"file": "registry_v1_species_taxa.jsonl.gz", "sha256": stax_sha},
        "mondo_exact_synonyms": {"file": "mondo_exact_synonyms.tsv.gz", "sha256": MONDO_EXACT_SYNONYMS_SHA256},
    }
    (reg_dir / "registry_v1_sources.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

    synth = Registry.load(None, data_dir=reg_dir)
    try:
        mtor = synth.get("ENSMUSG00000028991")
        rptor = synth.get("ENSG00000141564")
        assert mtor is not None and rptor is not None
        # GO:0099901 is under GO:0032991 and gathers 2 human members from descendant GO:0099902
        hits = synth.complex_standin_matches("TORC1A", mtor)
        assert [h["id"] for h in hits] == ["GO:0099901"]
        # GO:0099903 has no is_a GO:0032991 edge, recognized via LIKE '% complex' (kills r_go_like_off,
        # and CPX-9904 non-member 1-subunit CPX must not shield MTOR, killing n3_homomer_cpx_nonmember)
        assert [h["id"] for h in synth.complex_standin_matches("SynthBar complex", mtor)] == ["GO:0099903"]
        # 1-subunit GO CC / FPLX or 2-subunit CPX must not shield multi-subunit GO CC
        # (kills n3_homomer_cpx_any_prefix, n3_single_subunit_le2, n3_single_subunit_any_set)
        assert [h["id"] for h in synth.complex_standin_matches("SoloOrHetero complex", mtor)] == ["GO:0099905"]
        assert [h["id"] for h in synth.complex_standin_matches("TwoSubGo", rptor)] == ["CPX-9905", "GO:0099906"]
        assert [h["id"] for h in synth.complex_standin_matches("NonCpxOne", mtor)] == ["GO:0099907"]
        # Seed-overridden complex name absent from SQLite keys and compact index (kills k300_label_conflict_compact)
        assert synth.complex_standin_matches("Stale-V1-Name", mtor) == []
        assert synth.complex_standin_matches("Stale V1 Name", mtor) == []
        assert "stalev1name" not in synth._complex_compact_index()
        assert [h["id"] for h in synth.complex_standin_matches("SeedOverrideSyn", mtor)] == ["CPX-9902"]
        # Bare 'p' stripping must not strip uppercase P or lowercase p before unrelated lowercase letters
        # (kills n2_bare_p_icase, n2_bare_p_any_lower)
        assert synth.complex_standin_matches("PTORC1A", mtor) == []
        assert synth.complex_standin_matches("ptorc1a", mtor) == []
        # Compact seed lookup (kills n2_compact_seed_off)
        assert [h["id"] for h in synth.complex_standin_matches("Seed-Override-Syn", mtor)] == ["CPX-9902"]
        # Member match wins over non-member match, and non-member sorting puts primary ahead of synonym
        # (kills d1_nonmember_wins, d1_nonmember_sort_off)
        dual_hits, dual_is_mem = synth.complex_standin_assessment("DualMemberColl", mtor)
        assert dual_is_mem is True and [h["id"] for h in dual_hits] == ["GO:0099908"]
        nonmem_hits, nonmem_is_mem = synth.complex_standin_assessment("DualColl", mtor)
        assert nonmem_is_mem is False and [h["id"] for h in nonmem_hits] == ["ZZZ:DualColl", "GO:0099909"]
        # Obsolete complex ignored (kills r_obsolete_kept)
        assert synth.complex_standin_matches("ObsoleteComplex", mtor) == []
        # GO:0005634 (nucleus) is not under GO:0032991 -> never treated as a complex
        assert synth.complex_standin_matches("nucleus", mtor) == []
        assert synth._go_complex_ids_cache is not None
        assert len(synth._complex_human_members_cache) >= 1
        assert len(synth._gene_human_orthologs_cache) >= 1
    finally:
        synth.close()

    assert synth._go_complex_ids_cache is None
    assert synth._complex_compact_index_cache is None
    assert synth._single_subunit_cpx_by_gene_cache is None
    assert len(synth._complex_human_members_cache) == 0
    assert len(synth._gene_human_orthologs_cache) == 0


def test_registry_fails_loudly_when_complex_terms_present_and_set_members_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)
    reg_dir = tmp_path / "reg_no_members"
    reg_dir.mkdir()
    (reg_dir / "seed_terms.yaml").write_text(
        (REPO_ROOT / "registry" / "seed_terms.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    def _gz(name: str, lines: list[str]) -> str:
        p = reg_dir / name
        with gzip.open(p, "wt", encoding="utf-8") as f:
            for ln in lines:
                f.write(ln + "\n")
        return hashlib.sha256(p.read_bytes()).hexdigest()

    terms_sha = _gz(
        "registry_v1_terms.jsonl.gz",
        [
            json.dumps({"id": "ENSG00000198793", "type": "gene", "taxon": "NCBITaxon:9606", "name": "MTOR", "synonyms": []}),
            json.dumps({"id": "FPLX:mTORC1", "type": "complex", "name": "mTORC1", "synonyms": ["TORC1"]}),
        ],
    )
    orth_sha = _gz(
        "registry_v1_orthologs.tsv.gz",
        ["mouse_gene\thuman_gene\trelation_type\tensembl_homology_type\tmember_type\tis_high_confidence\tgoc_score\twga_coverage"],
    )
    par_sha = _gz("registry_v1_parents.tsv.gz", ["child_id\tparent_id\trelation"])
    stax_sha = _gz(
        "registry_v1_species_taxa.jsonl.gz",
        [json.dumps({"id": "NCBITaxon:9606", "name": "Homo sapiens", "rank": "species", "synonyms": ["human"]})],
    )
    (reg_dir / "mondo_exact_synonyms.tsv.gz").write_bytes(
        (REPO_ROOT / "registry" / "mondo_exact_synonyms.tsv.gz").read_bytes()
    )
    manifest = {
        "schema_version": "0.1",
        "snapshot": {"file": "registry_v1_terms.jsonl.gz", "sha256": terms_sha},
        "orthologs": {
            "file": "registry_v1_orthologs.tsv.gz",
            "sha256": orth_sha,
            "taxon": "NCBITaxon:10090",
            "source": "synth",
            "release": "1",
            "relations": 0,
        },
        "parents": {"file": "registry_v1_parents.tsv.gz", "sha256": par_sha, "relations": 0},
        "species_taxa": {"file": "registry_v1_species_taxa.jsonl.gz", "sha256": stax_sha},
        "mondo_exact_synonyms": {"file": "mondo_exact_synonyms.tsv.gz", "sha256": MONDO_EXACT_SYNONYMS_SHA256},
    }
    (reg_dir / "registry_v1_sources.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    with pytest.raises(RuntimeError, match="set_members is empty"):
        Registry.load(None, data_dir=reg_dir)
    # _build_index must fail before committing an index file to disk (kills r_build_empty_set_members_guard_off)
    assert not (reg_dir / "build" / "registry_v1.sqlite").exists()

    # Pre-built index whose set_members table was emptied still fails loudly on load (kills n4_load_check_off)
    mems_sha = _gz(
        "registry_v1_set_members.tsv.gz",
        [
            "set_id\tgene_id\tmember_role\tstoichiometry\tsource\trelease\tlicence\tlicence_layer",
            "FPLX:mTORC1\tENSG00000198793\tpartof\t\tfamplex\t1\tCC0\topen_core",
        ],
    )
    manifest["set_members"] = {"file": "registry_v1_set_members.tsv.gz", "sha256": mems_sha, "relations": 1}
    (reg_dir / "registry_v1_sources.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    ok_reg = Registry.load(None, data_dir=reg_dir)
    ok_reg.close()
    idx_path = reg_dir / "build" / "registry_v1.sqlite"
    with sqlite3.connect(idx_path) as conn:
        conn.execute("DELETE FROM set_members")
        conn.commit()
    with pytest.raises(RuntimeError, match="set_members is empty"):
        Registry.load(None, data_dir=reg_dir)

    # Seed-only complex terms (no complex rows in DB terms table) also fail loudly if set_members is empty
    # (kills n4_load_check_seed_off)
    seed_only_conn = sqlite3.connect(":memory:")
    seed_only_conn.execute("CREATE TABLE terms (id TEXT PRIMARY KEY, type TEXT, record TEXT NOT NULL)")
    seed_only_conn.execute("CREATE TABLE set_members (set_id TEXT, gene_id TEXT)")
    with pytest.raises(RuntimeError, match="set_members is empty"):
        Registry(
            {"registry_version": "x", "terms": [{"id": "CPX-9999", "type": "complex", "name": "SeedCpx"}]},
            seed_only_conn,
            "0",
        )
    seed_only_conn.close()


def test_hand_built_registry_without_full_terms_schema_succeeds() -> None:
    # B1: minimal test databases without terms table or terms.type column must not crash on init
    empty_reg = Registry({"registry_version": "x", "terms": []}, sqlite3.connect(":memory:"), "0")
    empty_reg.close()
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE terms (id TEXT PRIMARY KEY, record TEXT NOT NULL)")
    no_type_reg = Registry({"registry_version": "x", "terms": []}, conn, "0")
    no_type_reg.close()


def test_fake_registry_without_complex_helper_fails_loudly() -> None:
    class _MinimalReg:
        def get(self, tid: str) -> dict[str, Any] | None:
            if tid == "ENSG00000198793":
                return {"id": tid, "type": "gene", "taxon": "NCBITaxon:9606", "name": "MTOR"}
            return None

        def exists(self, tid: str, expected_types: set[str] | None = None) -> bool:
            return tid in ("ENSG00000198793", "OBI:0002119")

        def has_gene_table(self, taxon: str) -> bool:
            return taxon == "NCBITaxon:9606"

        def primary_name_matches(self, label: str, expected_types: set[str] | None = None, taxon: str | None = None) -> list[dict[str, Any]]:
            return []

    docs = copy.deepcopy(_load_valid_docs(taxon="NCBITaxon:9606"))
    docs["experiments"]["experiments"][0]["assay"] = "OBI:0002119"
    docs["claims"]["claims"] = [
        {
            "claim_id": "K152.c01",
            "subject": {"kind": "gene", "id": "ENSG00000198793", "label": "mTORC1"},
            "predicate": "positively_associated_with",
            "object": {"kind": "complex", "label": "custom complex"},
            "direction": "increase",
            "context_id": docs["experiments"]["contexts"][0]["context_id"],
            "claim_type": "qualitative_result",
            "asserted_strength": "associational",
            "author_certainty": "demonstrated",
            "significance": "significant",
            "comparison": {"type": "continuous"},
            "backed_by": [docs["experiments"]["experiments"][0]["experiment_id"]],
            "rests_on": "text",
            "locator": {"section": "Results", "quote": BASE_QUOTES["K152.c01"]},
        }
    ]
    with pytest.raises(AttributeError, match="complex_standin_assessment"):
        validate_entry_docs(docs, REPO_ROOT, reg=_MinimalReg(), strict_unresolved=True)
