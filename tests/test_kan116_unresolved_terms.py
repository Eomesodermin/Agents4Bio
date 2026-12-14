"""Tests for KAN-116: reconciling unresolved terms and preventing map duplicates."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import socket
from typing import Any

import pytest
import yaml

from a4b import paper_text
from a4b.check_paper import main as check_paper_main
from a4b.claims_hash import claims_content_sha256
from a4b.kan116_exclusions import (
    LEGACY_EXCLUSIONS_REL_PATH,
    check_stored_paper_exclusions,
    check_stored_papers,
    load_kan116_legacy_exclusions,
    main as kan116_exclusions_main,
)
from a4b.map_postprocess import (
    _build_curated_synonym_lookup,
    _resolve_curated_synonym_term,
    collect_unresolved_terms,
    postprocess_claims_map,
    validate_map_aliases_doc,
)
from a4b.normaliser import read_entry
from a4b.paper_check_v02 import EXIT, check_entry
from a4b.registry import Registry, validate_curated_synonyms_doc
from a4b.schema_v02 import check_registry_ids, unresolved_term_summary, validate_entry_docs
from a4b.site import _claims_map_rows_and_years, claims_map
from a4b.trusted_verifications import run_trusted_verifications
from a4b.verification import VERIFICATION_SCHEMA_VERSION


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
EXTRA_TEXT = (
    "Akt1 and Akt2 and Tsc1 knockout in mouse intestine cells was studied alongside mTORC1 complex activity "
    "and p53 or AKT signaling in villin-Cre epithelium."
)
PAPER_TEXT = " ".join([*BASE_QUOTES.values(), DISEASE_QUOTE, EXTRA_TEXT])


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


def _load_valid_docs() -> dict[str, Any]:
    docs = {
        name: yaml.safe_load((VALID_FIXTURE / f"{name}.yaml").read_text(encoding="utf-8"))
        for name in ("paper", "experiments", "claims")
    }
    for doc in docs.values():
        doc["schema_version"] = "0.4"
    docs["paper"].update(access_status="open_access_reuse", license="CC-BY-4.0", pmcid="PMC0000116")
    for claim in docs["claims"]["claims"]:
        claim["locator"]["quote"] = BASE_QUOTES[claim["claim_id"]]
    docs["experiments"]["models"] = [
        {
            "model_id": "m_fixture",
            "taxon": "NCBITaxon:9606",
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


# ---------------------------------------------------------------- 1. Primary-name refusal vs synonyms & taxa


def test_refuses_omitted_id_on_primary_name_only_within_kind_and_taxon(reg: Registry) -> None:
    # Exact primary gene name TP53 in human (NCBITaxon:9606) refuses omitted id
    docs = _load_valid_docs()
    docs["claims"]["claims"][0]["object"] = {"kind": "gene", "label": "TP53"}
    errs = validate_entry_docs(docs, REPO_ROOT, reg=reg, strict_unresolved=True)
    assert len(errs) == 1 and "ENSG00000141510" in errs[0], errs

    # Exact primary chemical name potassium chloride refuses omitted id
    docs_chem = _load_valid_docs()
    docs_chem["claims"]["claims"][0]["object"] = {"kind": "chemical", "label": "potassium chloride"}
    errs_chem = validate_entry_docs(docs_chem, REPO_ROOT, reg=reg, strict_unresolved=True)
    assert len(errs_chem) == 1 and "CHEBI:32588" in errs_chem[0], errs_chem

    # Exact primary assay name in UNRESOLVED: refuses UNRESOLVED:
    docs_assay = _load_valid_docs()
    docs_assay["experiments"]["experiments"][0]["assay"] = "UNRESOLVED:microscopy assay"
    errs_assay = validate_entry_docs(docs_assay, REPO_ROOT, reg=reg, strict_unresolved=True)
    assert len(errs_assay) == 1 and "OBI:0002119" in errs_assay[0], errs_assay

    # Synonym-only match 'p53' (synonym of TP53) MUST remain allowed without id
    docs_syn = _load_valid_docs()
    docs_syn["claims"]["claims"][0]["object"] = {"kind": "protein", "label": "p53"}
    assert validate_entry_docs(docs_syn, REPO_ROOT, reg=reg, strict_unresolved=True) == []

    # Complex label 'v-ATPase' (synonym-only hit for genes like Atp6v0d2) MUST NOT be forced to a gene
    docs_complex = _load_valid_docs()
    docs_complex["claims"]["claims"][0]["object"] = {"kind": "complex", "label": "v-ATPase"}
    assert validate_entry_docs(docs_complex, REPO_ROOT, reg=reg, strict_unresolved=True) == []

    # Cross-taxon non-match: human TP53 symbol in mouse (where primary is Trp53) is not forced
    docs_mouse = _load_valid_docs()
    docs_mouse["experiments"]["contexts"][0]["taxon"] = "NCBITaxon:10090"
    docs_mouse["experiments"]["contexts"][0]["model_system"] = "animal_in_vivo"
    docs_mouse["claims"]["claims"][0]["object"] = {"kind": "gene", "label": "TP53"}
    assert validate_entry_docs(docs_mouse, REPO_ROOT, reg=reg, strict_unresolved=True) == []

    # Species with no gene table (Solanum lycopersicum, NCBITaxon:4081) keeps omitted id allowed
    docs_tomato = _load_valid_docs()
    docs_tomato["experiments"]["contexts"][0].update(taxon="NCBITaxon:4081", model_system="plant_whole_organism")
    docs_tomato["claims"]["claims"][0]["object"] = {"kind": "gene", "label": "TP53"}
    assert validate_entry_docs(docs_tomato, REPO_ROOT, reg=reg, strict_unresolved=True) == []


@pytest.mark.parametrize(
    "kind,label",
    [
        ("gene", "Raptor (Rptor) intestinal deletion"),
        ("gene", "Raptor (Rptor) deletion in intestine"),
        ("gene", "Raptor (Rptor)"),
        ("gene", "Rptor (Raptor)"),
        ("gene", "Rptor knockout"),
        ("gene", "Raptor deletion"),
        ("gene", "Rptor cKO"),
        ("gene", "Rptor-/-"),
        ("gene", "Rptor fl/fl"),
        ("gene", "Rptor deficiency"),
        ("gene", "Raptor (Rptor) intestine-specific KO"),
        ("gene", "Raptor (Rptor) intestine-specific deleti\u043en"),
        ("gene", "R\u0440tor"),  # Cyrillic er confusable
        ("gene", "\uff32\uff50\uff54\uff4f\uff52"),  # fullwidth Rptor
        ("gene", "Rptor,"),
        ("other", "Raptor (Rptor) deletion"),
        ("other", "Raptor (Rptor) IEC deletion"),
        ("other", "Raptor deletion"),
        ("other", "Rptor (Raptor)"),
        ("other", "Raptor (Rptor)"),
        ("other", "Rptor deficiency"),
        ("other", "Raptor (Rptor) intestine-specific deleti\u043en"),
    ],
)
def test_refuses_raptor_near_variants_and_confusable_primary_names(reg: Registry, kind: str, label: str) -> None:
    docs = _load_valid_docs()
    docs["experiments"]["contexts"][0].update(taxon="NCBITaxon:10090", model_system="animal_in_vivo")
    obj: dict[str, Any] = {"kind": kind, "label": label}
    if kind == "other":
        obj["description"] = "x"
    docs["claims"]["claims"][0]["object"] = obj
    errs = validate_entry_docs(docs, REPO_ROOT, reg=reg, strict_unresolved=True)
    assert errs, f"expected refusal for mouse {kind} {label!r}"


def test_allows_non_gene_parenthetical_abbreviations_and_cross_taxon_other_in_mouse(reg: Registry) -> None:
    for kind, label in (
        ("gene", "cathepsin (Cat)"),
        ("other", "cathepsin (Cat)"),
        ("other", "transgenic (Tg)"),
        ("other", "maximum (Max)"),
        ("other", "TP53"),
    ):
        docs = _load_valid_docs()
        docs["experiments"]["contexts"][0].update(taxon="NCBITaxon:10090", model_system="animal_in_vivo")
        obj: dict[str, Any] = {"kind": kind, "label": label}
        if kind == "other":
            obj["description"] = "honest label"
        docs["claims"]["claims"][0]["object"] = obj
        assert validate_entry_docs(docs, REPO_ROOT, reg=reg, strict_unresolved=True) == [], f"{kind}:{label}"


def test_refuses_spaced_chemical_and_kind_other_evasions(reg: Registry) -> None:
    docs_chem = _load_valid_docs()
    docs_chem["claims"]["claims"][0]["object"] = {"kind": "chemical", "label": "potassium  chloride"}
    errs_chem = validate_entry_docs(docs_chem, REPO_ROOT, reg=reg, strict_unresolved=True)
    assert any("CHEBI:32588" in e for e in errs_chem), errs_chem

    # B1 + F16: kind 'other' labels get unresolved label guard and ALL entity primary-name checks
    for bad_other in (
        {"kind": "other", "label": "Raptor (Rptor) intestine-specific deletion", "description": "intestinal Rptor deletion"},
        {"kind": "other", "label": "Akt1+Akt2+Tsc1 intestine-specific deletion (T-TKO)", "description": "triple knockout"},
        {"kind": "other", "label": "Rptor", "description": "a gene"},
        {"kind": "other", "label": "lipopolysaccharide", "description": "endotoxin"},
        {"kind": "other", "label": "liver", "description": "organ"},
    ):
        docs_other = _load_valid_docs()
        docs_other["experiments"]["contexts"][0].update(taxon="NCBITaxon:10090", model_system="animal_in_vivo")
        docs_other["claims"]["claims"][0]["object"] = bad_other
        errs = validate_entry_docs(docs_other, REPO_ROOT, reg=reg, strict_unresolved=True)
        assert errs, f"expected refusal for kind=other: {bad_other!r}"

    # kind 'other' in a species without a gene table keeps bare gene-like label allowed,
    # while non-gene registry names (chemical, anatomy) are still refused
    docs_tomato_other = _load_valid_docs()
    docs_tomato_other["experiments"]["contexts"][0].update(taxon="NCBITaxon:4081", model_system="plant_whole_organism")
    docs_tomato_other["claims"]["claims"][0]["object"] = {"kind": "other", "label": "Rptor", "description": "tomato ortholog"}
    assert validate_entry_docs(docs_tomato_other, REPO_ROOT, reg=reg, strict_unresolved=True) == []

    docs_tomato_chem = _load_valid_docs()
    docs_tomato_chem["experiments"]["contexts"][0].update(taxon="NCBITaxon:4081", model_system="plant_whole_organism")
    docs_tomato_chem["claims"]["claims"][0]["object"] = {"kind": "other", "label": "lipopolysaccharide", "description": "endotoxin"}
    errs_tomato_chem = validate_entry_docs(docs_tomato_chem, REPO_ROOT, reg=reg, strict_unresolved=True)
    assert any("CHEBI:16412" in e for e in errs_tomato_chem), errs_tomato_chem


def test_primary_name_matches_memoizes_and_clears_on_close(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg_local = Registry.load(REPO_ROOT)
    try:
        res1 = reg_local.primary_name_matches("TP53", {"gene"}, taxon="NCBITaxon:9606")
        assert len(res1) == 1 and res1[0]["id"] == "ENSG00000141510"
        assert len(reg_local._primary_name_cache) == 1
        res1[0]["name"] = "MUTATED"
        res2 = reg_local.primary_name_matches("TP53", {"gene"}, taxon="NCBITaxon:9606")
        assert res2[0]["name"] == "TP53"
    finally:
        reg_local.close()
    assert len(reg_local._primary_name_cache) == 0


def test_model_taxon_fallback_used_when_context_lacks_taxon(reg: Registry) -> None:
    docs = _load_valid_docs()
    docs["experiments"]["models"] = [
        {"model_id": "m_mouse", "taxon": "NCBITaxon:10090", "perturbations": [], "delivery": {"mode": "in_culture"}, "models_disease": []}
    ]
    docs["experiments"]["contexts"][0].pop("taxon", None)
    docs["experiments"]["contexts"][0]["model_id"] = "m_mouse"
    docs["claims"]["claims"][0]["object"] = {"kind": "gene", "label": "Rptor"}
    errs = check_registry_ids(docs, reg, "entry", strict_unresolved=True, repo_root=REPO_ROOT)
    assert any("ENSMUSG00000025583" in e for e in errs), errs


# ---------------------------------------------------------------- 2. Concise label guard vs sentence prose


@pytest.mark.parametrize(
    "kind,bad_label",
    [
        ("complex", "Akt1+Akt2+Tsc1 intestine-specific deletion (T-TKO)"),
        ("complex", "Akt1+Akt2+Tsc1"),
        ("complex", "Akt1+Akt2 knockout"),
        ("complex", "Tsc1+Tsc2 knockout"),
        ("complex", "Akt1/Akt2/Tsc1 TKO"),
        ("complex", "Akt1, Akt2, Tsc1 deletion"),
        ("complex", "Akt1 and Akt2 and Tsc1 knockout"),
        ("complex", "Akt1 Akt2 Tsc1 TKO"),
        ("complex", "Akt1;Akt2;Tsc1 TKO"),
        ("complex", "TKO of Akt1, Akt2, Tsc1"),
        ("other", "T-TKO (Akt1, Akt2, Tsc1)"),
        ("complex", "T-TKO (Akt1, Akt2, Tsc1)"),
        ("complex", "knockout (akt1, akt2)"),
        ("complex", "TKO (Akt1 Akt2 Tsc1)"),
        ("other", "T-TKO (Akt1 Akt2 Tsc1)"),
        ("complex", "akt1, akt2 deletion"),
        ("complex", "deletion of raptor and mtor"),
        ("complex", "Akt1/Akt2 loss"),
        ("other", "Akt1/Akt2 inhibition"),
        ("measured_outcome", "Akt1+Tsc1 inhibition"),
        ("phenotype", "Akt1+Tsc1 mutant"),
        ("other", "Akt1+Tsc1 loss"),
        ("phenotype", "deletion of Akt1+Tsc1"),
        ("phenotype", "Tsc1 fl/fl; Villin-Cre"),
        ("other", "Tsc1 knockout; reduced growth"),
        ("other", "Tsc1 knockout; Villin-Cre"),
        ("other", "Tsc1 KO; Villin-Cre"),
        ("other", "Akt1 fl/fl; Akt2 fl/fl; Tsc1 fl/fl; Villin-Cre"),
        ("other", "Akt1-/-; Tsc1-/-"),
        ("other", "Akt1/Akt2 fl/fl; Villin-Cre"),
        ("other", "Tsc1 fl/fl; mice develop intestinal tumours"),
        ("other", "Tsc1 fl/fl; mice carry Villin-Cre"),
        ("phenotype", "   "),
        ("complex", "Akt1\uff0bAkt2\uff0bTsc1"),
        ("complex", "Raptor (Rptor) intestine-specific deletion"),
        ("phenotype", "double knockout"),
        ("measured_outcome", "mTORC1 causes liver steatosis in fasted mice."),
        ("measured_outcome", "mTORC1 promoted liver steatosis"),
        ("measured_outcome", "mTORC1 rapidly promoted liver steatosis"),
        ("measured_outcome", "MTORC1 CAUSES LIVER STEATOSIS"),
        ("measured_outcome", "MTORC1 IS ACTIVE IN LIVER"),
        ("measured_outcome", "Rapamycin reduced tumour growth"),
        ("phenotype", "mTORC1 enhanced liver steatosis"),
        ("phenotype", "mTORC1 regulates liver steatosis"),
        ("phenotype", "mTORC1 IS REQUIRED for steatosis"),
        ("phenotype", "Rapamycin extended lifespan"),
        ("measured_outcome", "liver steatosis level."),
        ("measured_outcome", "liver steatosis?"),
        ("phenotype", "hyperplasia!"),
        ("measured_outcome", "Is mTORC1 active in liver"),
        ("pathway_or_process", "Does p53 regulate autophagy"),
        ("pathway_or_process", "How does nutrient signaling regulate proliferation?"),
        ("measured_outcome", "First clause; however second clause explains effect"),
        ("measured_outcome", "x" * 81),
        (
            "measured_outcome",
            "Very long narrative sentence describing a complex experimental phenotype measured over many cohorts and replicates in the appendix",
        ),
        (
            "pathway_or_process",
            "one two three four five six seven eight nine ten eleven twelve thirteen",
        ),
    ],
)
def test_refuses_sentence_like_or_prose_unresolved_labels(reg: Registry, kind: str, bad_label: str) -> None:
    docs = _load_valid_docs()
    obj: dict[str, Any] = {"kind": kind, "label": bad_label}
    if kind == "other":
        obj["description"] = "honest description"
    docs["claims"]["claims"][0]["object"] = obj
    errs = validate_entry_docs(docs, REPO_ROOT, reg=reg, strict_unresolved=True)
    assert errs, f"expected refusal for {kind}: {bad_label!r}"
    assert any("unresolved" in e for e in errs), errs


def test_other_entity_prose_description_remains_allowed(reg: Registry) -> None:
    docs = _load_valid_docs()
    docs["claims"]["claims"][0]["object"] = {
        "kind": "other",
        "label": "custom dietary regimen",
        "description": "Complex dietary regimen described across multiple experimental arms in detail.",
    }
    assert validate_entry_docs(docs, REPO_ROOT, reg=reg, strict_unresolved=True) == []


@pytest.mark.parametrize(
    "kind,good_label",
    [
        ("complex", "custom signaling complex"),
        ("complex", "v-ATPase"),
        ("complex", "ARE binding complex"),
        ("complex", "WAS protein complex"),
        ("cell_type", "CD4+ T cell"),
        ("cell_type", "CD4+CD8+ T cell"),
        ("cell_type", "CD4+CD8+CD25+ T cell"),
        ("cell_type", "CD4+CD25+Foxp3+ Treg"),
        ("cell_type", "CD3+CD4+CD8+ T cell"),
        ("cell_type", "CD45+CD31+CD144+ endothelial cell"),
        ("cell_type", "CD4+CD8+CD25- T cell"),
        ("cell_line", "IEC4.1"),
        ("cell_line", "3H9-1B1 (TSC2/TSC1 double knockout HEK 293 T)"),
        ("phenotype", "conditional knockout lethality"),
        ("phenotype", "iron and folate deficiency"),
        ("phenotype", "oncogene induced senescence"),
        ("phenotype", "diet induced obesity"),
        ("phenotype", "cisplatin induced nephrotoxicity"),
        ("phenotype", "TNF induced apoptosis"),
        ("phenotype", "neuronal ablation"),
        ("phenotype", "hepatic deletion"),
        ("cell_type", "LPS activated macrophages"),
        ("disease", "IDH1/IDH2 mutant glioma"),
        ("disease", "KRAS/TP53 mutant lung adenocarcinoma"),
        ("pathway_or_process", "PI3K/AKT inhibition"),
        ("measured_outcome", "tumor volume after knockdown in vivo"),
        ("other", "Tsc1 fl/fl; Villin-CreERT2"),
        ("other", "Tsc1 +/+; Villin-Cre"),
        ("other", "Creless AAV-> LSL-Cas9/+; Pax8 Cre"),
        ("measured_outcome", "reduced glutathione level"),
        ("measured_outcome", "coculture with activated NK cells"),
        ("measured_outcome", "cytopathic effect caused by HCMV"),
        ("measured_outcome", "x" * 80),
        ("pathway_or_process", "gene drives"),
        ("organism", "M. bovis BCG"),
        ("disease", "S. japonicum-induced hepatic fibrosis"),
        ("variant", "CTNNB1 c.121A > G (p.T41A)"),
        ("gene", "C13orf38;CCDC169-SOHLH2;CCDC169"),
        ("gene_set", "genes ranked in fixture disease A compared with fixture healthy donors"),
        ("gene_set", "genes ranked in Cre-less AAV mouse kidney tumors compared with normal mouse kidney"),
        ("gene_set", "genes whose expression increases in tumor"),
    ],
)
def test_allows_concise_biological_unresolved_labels(reg: Registry, kind: str, good_label: str) -> None:
    docs = _load_valid_docs()
    if kind == "gene_set":
        docs["claims"]["claims"][0]["object"] = {
            "kind": "gene_set",
            "label": good_label,
            "defined_as": "all measured genes ranked by expression",
        }
    elif kind == "other":
        docs["claims"]["claims"][0]["object"] = {"kind": "other", "label": good_label, "description": "honest label"}
    else:
        docs["claims"]["claims"][0]["object"] = {"kind": kind, "label": good_label}
    assert validate_entry_docs(docs, REPO_ROOT, reg=reg, strict_unresolved=True) == []


# ---------------------------------------------------------------- 3. Composite perturbations vs raw prose string


def test_structured_composite_perturbation_passes_while_raw_string_fails(tmp_path: Path, reg: Registry) -> None:
    docs = _load_valid_docs()
    docs["experiments"]["models"] = [
        {
            "model_id": "m_ttko",
            "taxon": "NCBITaxon:10090",
            "perturbations": [
                {"action": "knockout", "entity": {"kind": "gene", "id": "ENSMUSG00000001729", "label": "Akt1"}},
                {"action": "knockout", "entity": {"kind": "gene", "id": "ENSMUSG00000004056", "label": "Akt2"}},
                {"action": "knockout", "entity": {"kind": "gene", "id": "ENSMUSG00000026812", "label": "Tsc1"}},
            ],
            "delivery": {
                "mode": "conditional",
                "driver": {"label": "Villin-Cre"},
            },
            "models_disease": [],
        }
    ]
    docs["experiments"]["contexts"][0].update(
        taxon="NCBITaxon:10090",
        model_id="m_ttko",
        anatomy=[{"kind": "anatomy", "id": "UBERON:0000160", "label": "intestine"}],
        model_system="animal_in_vivo",
    )
    docs["claims"]["claims"][0]["conditions"] = [
        {
            "role": "with",
            "entity": {"action": "knockout", "entity": {"kind": "gene", "id": "ENSMUSG00000001729", "label": "Akt1"}},
        }
    ]
    assert validate_entry_docs(docs, REPO_ROOT, reg=reg, strict_unresolved=True) == []

    # Same composite experimental model collapsed into one raw string in a participant MUST fail
    bad_docs = copy.deepcopy(docs)
    bad_docs["claims"]["claims"][0]["object"] = {
        "kind": "complex",
        "label": "Akt1+Akt2+Tsc1 intestine-specific deletion (T-TKO)",
    }
    entry_dir, txt_file = _write_entry(tmp_path, bad_docs, "bad_composite")
    out = check_entry(entry_dir, txt_file)
    assert out["result"] == "refused"
    assert any("combined perturbation" in e["message"] for e in out["errors"]), out["errors"]


# ---------------------------------------------------------------- 4. Unresolved term counts & shares in check_entry


def test_check_entry_and_cli_report_unresolved_term_counts_and_keep_v01_frozen(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    docs = _load_valid_docs()
    docs["claims"]["claims"][0]["object"] = {"kind": "complex", "label": "custom complex"}
    entry_dir, txt_file = _write_entry(tmp_path, docs, "counted")

    out = check_entry(entry_dir, txt_file)
    assert out["result"] == "passed", out["errors"]
    assert out["unresolved_term_count"] >= 1
    assert out["total_term_count"] == out["unresolved_term_count"] + out["resolved_term_count"]
    expected_share = round(out["unresolved_term_count"] / out["total_term_count"], 4)
    assert out["unresolved_term_share"] == expected_share
    assert "complex:custom complex" in out["unresolved_terms"]
    assert "assay:fixture assay" in out["unresolved_terms"]

    # Switching the assay from UNRESOLVED: to a resolved OBI id shifts 1 count from unresolved to resolved
    docs_res_assay = _load_valid_docs()
    docs_res_assay["claims"]["claims"][0]["object"] = {"kind": "complex", "label": "custom complex"}
    docs_res_assay["experiments"]["experiments"][0]["assay"] = "OBI:0002119"
    res_dir, res_txt = _write_entry(tmp_path, docs_res_assay, "counted_res_assay")
    out_res = check_entry(res_dir, res_txt)
    assert out_res["result"] == "passed", out_res["errors"]
    assert out_res["total_term_count"] == out["total_term_count"]
    assert out_res["unresolved_term_count"] == out["unresolved_term_count"] - 1
    assert out_res["resolved_term_count"] == out["resolved_term_count"] + 1

    # F13 + s_share_pending_resolved: kind=other and no-gene-table genes are excluded, PENDING:/UNRESOLVED: ids count as unresolved
    docs_pending = _load_valid_docs()
    base_p = unresolved_term_summary(docs_pending)
    docs_pending["claims"]["claims"][1]["conditions"] = [
        {"role": "with", "entity": {"kind": "gene", "id": "PENDING:foo", "label": "pending gene"}},
        {"role": "with", "entity": {"kind": "gene", "id": "UNRESOLVED:bar", "label": "unresolved gene"}},
    ]
    pending_s = unresolved_term_summary(docs_pending)
    assert pending_s["unresolved_term_count"] == base_p["unresolved_term_count"] + 2
    assert pending_s["resolved_term_count"] == base_p["resolved_term_count"]

    docs_other_sum = _load_valid_docs()
    docs_other_sum["claims"]["claims"][0]["object"] = {"kind": "other", "label": "custom regimen", "description": "prose"}
    other_s = unresolved_term_summary(docs_other_sum)
    assert "other:custom regimen" not in other_s["unresolved_terms"]
    assert other_s["unresolved_term_count"] == base_p["unresolved_term_count"] - 1

    docs_tomato_sum = _load_valid_docs()
    docs_tomato_sum["experiments"]["contexts"][0].update(taxon="NCBITaxon:4081", model_system="plant_whole_organism")
    docs_tomato_sum["claims"]["claims"][0]["object"] = {"kind": "gene", "label": "SlGene1"}
    tomato_s = unresolved_term_summary(docs_tomato_sum)
    assert "gene:SlGene1" not in tomato_s["unresolved_terms"]

    # CLI check-paper --json exposes the exact same fields
    capsys.readouterr()
    rc = check_paper_main([str(entry_dir), "--text", str(txt_file), "--json"])
    assert rc == EXIT["passed"]
    payload = json.loads(capsys.readouterr().out)
    assert payload["unresolved_term_count"] == out["unresolved_term_count"]
    assert payload["unresolved_term_share"] == out["unresolved_term_share"]
    assert payload["unresolved_terms"] == out["unresolved_terms"]

    # F13: FORMAT-refused entry still reports accurate term counts instead of 0 of 0
    docs_bad_fmt = _load_valid_docs()
    docs_bad_fmt["claims"]["claims"][0]["object"] = {"kind": "gene", "label": "TP53"}
    bad_dir, bad_txt = _write_entry(tmp_path, docs_bad_fmt, "format_refused_counts")
    out_bad = check_entry(bad_dir, bad_txt)
    assert out_bad["result"] == "refused"
    assert out_bad["total_term_count"] == out["total_term_count"]
    assert out_bad["unresolved_term_count"] == out["unresolved_term_count"]
    assert out_bad["resolved_term_count"] == out["resolved_term_count"]
    assert out_bad["unresolved_term_share"] == round(out_bad["unresolved_term_count"] / out_bad["total_term_count"], 4)


def test_curated_synonyms_allows_cross_type_and_cross_species_shared_strings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import gzip
    import hashlib
    from a4b.registry import MONDO_EXACT_SYNONYMS_SHA256

    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)
    reg_dir = tmp_path / "reg_shared_syn"
    reg_dir.mkdir()
    seed = yaml.safe_load((REPO_ROOT / "registry" / "seed_terms.yaml").read_text(encoding="utf-8"))
    (reg_dir / "seed_terms.yaml").write_text(yaml.safe_dump(seed, sort_keys=False), encoding="utf-8")

    def _write_gz(name: str, lines: list[str]) -> tuple[str, str]:
        p = reg_dir / name
        with gzip.open(p, "wt", encoding="utf-8") as f:
            for ln in lines:
                f.write(ln + "\n")
        return hashlib.sha256(p.read_bytes()).hexdigest(), name

    terms_lines = [
        json.dumps({"id": "ENSMUSG00000025583", "type": "gene", "taxon": "NCBITaxon:10090", "name": "Rptor", "synonyms": ["Raptor"]}),
        json.dumps({"id": "ENSMUSG00000000001", "type": "gene", "taxon": "NCBITaxon:10090", "name": "Gnai3", "synonyms": []}),
        json.dumps({"id": "ENSG00000141564", "type": "gene", "taxon": "NCBITaxon:9606", "name": "RPTOR", "synonyms": ["Raptor"]}),
        json.dumps({"id": "CHEBI:133232", "type": "chemical", "name": "imazamox-ammonium", "synonyms": ["Raptor"]}),
    ]
    terms_sha, _ = _write_gz("registry_v1_terms.jsonl.gz", terms_lines)
    orth_sha, _ = _write_gz("registry_v1_orthologs.tsv.gz", ["mouse_gene\thuman_gene\trelation_type\tensembl_homology_type\tmember_type\tis_high_confidence\tgoc_score\twga_coverage"])
    par_sha, _ = _write_gz("registry_v1_parents.tsv.gz", ["child_id\tparent_id\trelation"])
    tax_lines = [
        json.dumps({"id": "NCBITaxon:9606", "name": "Homo sapiens", "rank": "species", "synonyms": ["human"]}),
        json.dumps({"id": "NCBITaxon:10090", "name": "Mus musculus", "rank": "species", "synonyms": ["mouse"]}),
    ]
    stax_sha, _ = _write_gz("registry_v1_species_taxa.jsonl.gz", tax_lines)
    (reg_dir / "mondo_exact_synonyms.tsv.gz").write_bytes((REPO_ROOT / "registry" / "mondo_exact_synonyms.tsv.gz").read_bytes())
    manifest = {
        "schema_version": "0.1",
        "snapshot": {"file": "registry_v1_terms.jsonl.gz", "sha256": terms_sha},
        "orthologs": {"file": "registry_v1_orthologs.tsv.gz", "sha256": orth_sha, "taxon": "NCBITaxon:10090", "source": "synth", "release": "1", "relations": 0},
        "parents": {"file": "registry_v1_parents.tsv.gz", "sha256": par_sha, "relations": 0},
        "species_taxa": {"file": "registry_v1_species_taxa.jsonl.gz", "sha256": stax_sha},
        "mondo_exact_synonyms": {"file": "mondo_exact_synonyms.tsv.gz", "sha256": MONDO_EXACT_SYNONYMS_SHA256},
    }
    (reg_dir / "registry_v1_sources.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    (reg_dir / "curated_synonyms.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "synonyms": [
                    {"id": "ENSMUSG00000025583", "type": "gene", "add_synonyms": ["Raptor"]},
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    loaded = Registry.load(REPO_ROOT, data_dir=reg_dir)
    try:
        hits = loaded.lookup("Raptor", taxon="NCBITaxon:10090", kind="gene")
        assert [h["id"] for h in hits] == ["ENSMUSG00000025583"]
    finally:
        loaded.close()

    # F24: non-gene type scoping (chemical 'Raptor' coexists with gene 'Raptor') and typed doc keys
    (reg_dir / "curated_synonyms.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "synonyms": [
                    {"id": "CHEBI:133232", "type": "chemical", "add_synonyms": ["Raptor"]},
                    {"id": "ENSMUSG00000025583", "type": "gene", "add_synonyms": ["Raptor"]},
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    parsed_cross = validate_curated_synonyms_doc(
        {
            "schema_version": "0.1",
            "synonyms": [
                {"id": "CHEBI:133232", "type": "chemical", "add_synonyms": ["Raptor"]},
                {"id": "ENSMUSG00000025583", "type": "gene", "add_synonyms": ["Raptor"]},
            ],
        }
    )
    assert set(parsed_cross) == {"CHEBI:133232", "ENSMUSG00000025583"}
    loaded_cross = Registry.load(REPO_ROOT, data_dir=reg_dir)
    try:
        assert [h["id"] for h in loaded_cross.lookup("Raptor", kind="chemical")] == ["CHEBI:133232"]
        assert [h["id"] for h in loaded_cross.lookup("Raptor", taxon="NCBITaxon:10090", kind="gene")] == [
            "ENSMUSG00000025583"
        ]
    finally:
        loaded_cross.close()

    # Same-species collision on a different gene still fails loudly
    (reg_dir / "curated_synonyms.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "synonyms": [
                    {"id": "ENSMUSG00000025583", "type": "gene", "add_synonyms": ["Raptor"]},
                    {"id": "ENSMUSG00000000001", "type": "gene", "add_synonyms": ["Raptor"]},
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="colliding synonym"):
        Registry.load(REPO_ROOT, data_dir=reg_dir)


# ---------------------------------------------------------------- 5 & 6. Alias & curated synonym resolution + grouping


def _make_synthetic_claims_map() -> dict[str, Any]:
    ctx = {
        "taxon": "NCBITaxon:9606",
        "disease": [],
        "anatomy": [],
        "cell_type": [],
        "cell_line": None,
        "model": [],
        "delivery": None,
    }
    return {
        "nodes": [
            {
                "id": "complex:mtor complex 1",
                "kind": "complex",
                "kind_label": "complex",
                "key": "mtor complex 1",
                "label": "mTOR complex 1",
                "has_registry_id": False,
                "n_papers": 1,
                "n_claims": 1,
            },
            {
                "id": "complex:mtorc1",
                "kind": "complex",
                "kind_label": "complex",
                "key": "mtorc1",
                "label": "mTORC1",
                "has_registry_id": False,
                "n_papers": 1,
                "n_claims": 1,
            },
            {
                "id": "perturbation:inhibition complex:mtor complex 1",
                "kind": "drug_or_perturbation",
                "kind_label": "drug or perturbation",
                "key": "inhibition complex:mtor complex 1",
                "label": "inhibition of mTOR complex 1",
                "has_registry_id": False,
                "n_papers": 1,
                "n_claims": 1,
            },
            {
                "id": "perturbation:inhibition complex:mtorc1",
                "kind": "drug_or_perturbation",
                "kind_label": "drug or perturbation",
                "key": "inhibition complex:mtorc1",
                "label": "inhibition of mTORC1",
                "has_registry_id": False,
                "n_papers": 1,
                "n_claims": 1,
            },
            {
                "id": "pathway_or_process:autophagic flux",
                "kind": "pathway_or_process",
                "kind_label": "pathway or process",
                "key": "autophagic flux",
                "label": "autophagic flux",
                "has_registry_id": False,
                "n_papers": 1,
                "n_claims": 1,
            },
            {
                "id": "pathway_or_process:macroautophagic flux",
                "kind": "pathway_or_process",
                "kind_label": "pathway or process",
                "key": "macroautophagic flux",
                "label": "macroautophagic flux",
                "has_registry_id": False,
                "n_papers": 1,
                "n_claims": 1,
            },
            {
                "id": "gene:p53 tumor suppressor alias",
                "kind": "gene",
                "kind_label": "gene",
                "key": "p53 tumor suppressor alias",
                "label": "p53 tumor suppressor alias",
                "has_registry_id": False,
                "n_papers": 1,
                "n_claims": 1,
            },
        ],
        "links": [
            {
                "key": json.dumps(["associated_with", [{"node": "complex:mtor complex 1"}, {"node": "pathway_or_process:autophagic flux"}], {"significance": "significant"}, None, []]),
                "source": "complex:mtor complex 1",
                "target": "pathway_or_process:autophagic flux",
                "predicate": "positively_associated_with",
                "predicate_label": "positively associated with",
                "predicate_family": "associated_with",
                "predicate_family_label": "associated with",
                "directed": False,
                "directions": ["positive"],
                "status": "edge",
                "context": ctx,
                "papers": [{"paper_id": "PMC1110001", "claims": [{"claim_id": "PMC1110001.c01", "direction": "positive", "significance": "significant"}]}],
            },
            {
                "key": json.dumps(["associated_with", [{"node": "complex:mtorc1"}, {"node": "pathway_or_process:macroautophagic flux"}], {"significance": "significant"}, None, []]),
                "source": "complex:mtorc1",
                "target": "pathway_or_process:macroautophagic flux",
                "predicate": "positively_associated_with",
                "predicate_label": "positively associated with",
                "predicate_family": "associated_with",
                "predicate_family_label": "associated with",
                "directed": False,
                "directions": ["positive"],
                "status": "edge",
                "context": ctx,
                "papers": [{"paper_id": "PMC1110002", "claims": [{"claim_id": "PMC1110002.c01", "direction": "positive", "significance": "significant"}]}],
            },
            {
                "key": json.dumps(["causes_increase_in", [{"node": "perturbation:inhibition complex:mtor complex 1"}, {"node": "pathway_or_process:autophagic flux"}], {"significance": "significant"}, None, []]),
                "source": "perturbation:inhibition complex:mtor complex 1",
                "target": "pathway_or_process:autophagic flux",
                "predicate": "increases",
                "predicate_label": "increases",
                "predicate_family": "causes_increase_in",
                "predicate_family_label": "increases",
                "directed": True,
                "directions": ["increases"],
                "status": "claim",
                "context": ctx,
                "papers": [{"paper_id": "PMC1110001", "claims": [{"claim_id": "PMC1110001.c02", "direction": "increases", "significance": "significant"}]}],
            },
            {
                "key": json.dumps(["causes_increase_in", [{"node": "perturbation:inhibition complex:mtorc1"}, {"node": "pathway_or_process:macroautophagic flux"}], {"significance": "significant"}, None, []]),
                "source": "perturbation:inhibition complex:mtorc1",
                "target": "pathway_or_process:macroautophagic flux",
                "predicate": "increases",
                "predicate_label": "increases",
                "predicate_family": "causes_increase_in",
                "predicate_family_label": "increases",
                "directed": True,
                "directions": ["increases"],
                "status": "claim",
                "context": ctx,
                "papers": [{"paper_id": "PMC1110002", "claims": [{"claim_id": "PMC1110002.c02", "direction": "increases", "significance": "significant"}]}],
            },
            {
                "key": json.dumps(["associated_with", [{"node": "gene:p53 tumor suppressor alias"}, {"node": "complex:mtorc1"}], {"significance": "significant"}, None, []]),
                "source": "gene:p53 tumor suppressor alias",
                "target": "complex:mtorc1",
                "predicate": "positively_associated_with",
                "predicate_label": "positively associated with",
                "predicate_family": "associated_with",
                "predicate_family_label": "associated with",
                "directed": False,
                "directions": ["positive"],
                "status": "claim",
                "context": ctx,
                "papers": [{"paper_id": "PMC1110002", "claims": [{"claim_id": "PMC1110002.c03", "direction": "positive", "significance": "significant"}]}],
            },
        ],
    }


def test_alias_and_curated_synonym_resolution_without_rewriting_records(
    tmp_path: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    aliases = validate_map_aliases_doc(
        {
            "schema_version": "0.1",
            "aliases": [
                {"kind": "complex", "canonical": "mtorc1", "synonyms": ["mTOR complex 1"]},
                {"kind": "pathway_or_process", "canonical": "autophagic flux", "synonyms": ["macroautophagic flux"]},
            ],
        }
    )

    # Strict ID kinds (gene/chemical) stay rejected in map_aliases.yaml (belong in curated_synonyms.yaml)
    with pytest.raises(ValueError, match="identifierless"):
        validate_map_aliases_doc(
            {
                "schema_version": "0.1",
                "aliases": [{"kind": "gene", "canonical": "tp53 protein", "synonyms": ["p53 tumor suppressor alias"]}],
            }
        )

    # Curated synonyms file resolves gene alias at compile/export time ONLY within kind & taxon;
    # complex:mTORC1 NEVER resolves to a stand-in gene even if mTORC1 appears in curated_synonyms!
    syn_dir = tmp_path / "reg_syn"
    syn_dir.mkdir()
    (syn_dir / "curated_synonyms.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "synonyms": [
                    {
                        "id": "ENSG00000141510",
                        "type": "gene",
                        "add_synonyms": ["p53 tumor suppressor alias"],
                    },
                    {
                        "id": "ENSG00000106615",
                        "type": "gene",
                        "add_synonyms": ["mTORC1"],
                    },
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(reg, "_registry_dir", syn_dir)
    monkeypatch.setattr(reg, "_curated_synonyms_cache", None)

    cm = _make_synthetic_claims_map()
    pp = postprocess_claims_map(cm, reg=reg, repo_root=REPO_ROOT, aliases=aliases)

    l2_clusters = {c["cluster_id"]: c for c in pp["layers"]["L2"]["node_clusters"]}
    assert "L2:complex:mtorc1" in l2_clusters
    assert l2_clusters["L2:complex:mtorc1"]["paper_count"] == 2
    assert l2_clusters["L2:complex:mtorc1"]["registry_id"] is None
    assert "L2:perturbation:inhibition complex:mtorc1" in l2_clusters
    assert l2_clusters["L2:perturbation:inhibition complex:mtorc1"]["paper_count"] == 2
    assert "L2:pathway_or_process:autophagic flux" in l2_clusters
    assert l2_clusters["L2:pathway_or_process:autophagic flux"]["paper_count"] == 2

    # Unresolved gene resolved via curated_synonyms in L2 cleanly without modifying input
    assert "L2:gene:ENSG00000141510" in l2_clusters
    assert l2_clusters["L2:gene:ENSG00000141510"]["registry_id"] == "ENSG00000141510"

    # Candidate table groups aliased variants with accurate paper_count
    cand = {(r["kind"], r["canonical_label"]): r for r in pp["unresolved_candidates"]}
    assert cand[("complex", "mtorc1")]["paper_count"] == 2
    assert cand[("pathway_or_process", "autophagic flux")]["paper_count"] == 2


def test_collect_unresolved_terms_groups_near_duplicates_across_entries() -> None:
    aliases = validate_map_aliases_doc(
        {
            "schema_version": "0.1",
            "aliases": [
                {"kind": "complex", "canonical": "mtorc1", "synonyms": ["mTOR complex 1"]},
                {"kind": "assay", "canonical": "immunoblotting assay", "synonyms": ["western blot assay"]},
            ],
        }
    )

    docs_a = _load_valid_docs()
    docs_a["paper"]["paper_id"] = "PMC2000001"
    docs_a["experiments"]["experiments"][0]["assay"] = "UNRESOLVED:western blot assay"
    docs_a["claims"]["claims"][0]["object"] = {"kind": "complex", "label": "mTOR complex 1"}
    for idx in range(5):
        docs_a["claims"]["claims"][idx]["subject"] = {"kind": "phenotype", "label": "single paper frequent phenotype"}

    docs_b = _load_valid_docs()
    docs_b["paper"]["paper_id"] = "PMC2000002"
    docs_b["experiments"]["experiments"][0]["assay"] = "UNRESOLVED:immunoblotting assay"
    docs_b["claims"]["claims"][0]["object"] = {"kind": "complex", "label": "mTORC1"}

    docs_c = _load_valid_docs()
    docs_c["paper"]["paper_id"] = "PMC2000003"
    docs_c["paper"]["access_status"] = "free_to_read_no_reuse"
    docs_c["claims"]["claims"][0]["object"] = {"kind": "phenotype", "label": "non reuse only phenotype"}

    grouped = collect_unresolved_terms([docs_a, docs_b, docs_c], aliases=aliases)
    by_key = {(r["kind"], r["canonical_label"]): r for r in grouped}

    mtor = by_key[("complex", "mtorc1")]
    assert mtor["paper_count"] == 2
    assert mtor["paper_ids"] == ["PMC2000001", "PMC2000002"]
    assert mtor["surface_variants"] == ["mTOR complex 1", "mTORC1"]
    assert mtor["resolved_by_alias"] is True

    assay = by_key[("assay", "immunoblotting assay")]
    assert assay["paper_count"] == 2
    assert assay["surface_variants"] == ["immunoblotting assay", "western blot assay"]

    # Non-reuse papers are excluded by default and included only when include_non_reuse=True
    assert ("phenotype", "non reuse only phenotype") not in by_key
    grouped_all = collect_unresolved_terms([docs_a, docs_b, docs_c], aliases=aliases, include_non_reuse=True)
    assert ("phenotype", "non reuse only phenotype") in {(r["kind"], r["canonical_label"]) for r in grouped_all}

    # Sort order puts higher paper_count before higher occurrence_count
    keys_order = [(r["kind"], r["canonical_label"]) for r in grouped]
    assert keys_order.index(("complex", "mtorc1")) < keys_order.index(("phenotype", "single paper frequent phenotype"))


@pytest.mark.parametrize("empty_assay", ["UNRESOLVED:", "UNRESOLVED:   "])
def test_refuses_empty_unresolved_assay_values(tmp_path: Path, reg: Registry, empty_assay: str) -> None:
    docs = _load_valid_docs()
    docs["experiments"]["experiments"][0]["assay"] = empty_assay
    errs = validate_entry_docs(docs, REPO_ROOT, reg=reg, strict_unresolved=True)
    assert errs and any("empty UNRESOLVED: assay label" in e for e in errs), errs

    entry_dir, txt_file = _write_entry(tmp_path, docs, f"empty_assay_{len(empty_assay)}")
    out = check_entry(entry_dir, txt_file)
    assert out["result"] == "refused"
    assert out["errors"]


def test_refuses_bad_unresolved_assay_labels_and_unknown_resolved_assay(reg: Registry) -> None:
    docs_bad_lbl = _load_valid_docs()
    docs_bad_lbl["experiments"]["experiments"][0]["assay"] = "UNRESOLVED:liver steatosis."
    errs_lbl = validate_entry_docs(docs_bad_lbl, REPO_ROOT, reg=reg, strict_unresolved=True)
    assert any("looks like a sentence" in e for e in errs_lbl), errs_lbl

    docs_bad_id = _load_valid_docs()
    docs_bad_id["experiments"]["experiments"][0]["assay"] = "OBI:9999999"
    errs_id = validate_entry_docs(docs_bad_id, REPO_ROOT, reg=reg, strict_unresolved=True)
    assert any("is not an assay in the registry" in e for e in errs_id), errs_id


def test_e2e_claims_map_curated_synonyms_taxon_guard_and_l3_labels(
    tmp_path: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    syn_dir = tmp_path / "reg_syn_e2e"
    syn_dir.mkdir()
    (syn_dir / "curated_synonyms.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "synonyms": [
                    {
                        "id": "ENSG00000141510",
                        "type": "gene",
                        "add_synonyms": ["p53 tumor suppressor alias"],
                    },
                    {
                        "id": "CHEBI:32588",
                        "type": "chemical",
                        "add_synonyms": ["potassium chloride alias"],
                    },
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(reg, "_registry_dir", syn_dir)
    monkeypatch.setattr(reg, "_curated_synonyms_cache", None)

    def _mk_entry(
        pid: str,
        *,
        taxon: str = "NCBITaxon:9606",
        host_taxon: str | None = None,
        subject: dict[str, Any],
        predicate: str,
        obj: dict[str, Any],
        direction: str,
        asserted_strength: str,
    ) -> dict[str, Any]:
        docs = _load_valid_docs()
        for doc in docs.values():
            doc["paper_id"] = pid
        docs["paper"]["pmcid"] = pid
        ctx = docs["experiments"]["contexts"][0]
        ctx["taxon"] = taxon
        if host_taxon is not None:
            ctx["host_taxon"] = host_taxon
            ctx["model_system"] = "animal_in_vivo"
        elif taxon != "NCBITaxon:9606":
            ctx["model_system"] = "animal_in_vivo"
        elif asserted_strength == "causal":
            ctx["model_system"] = "human_cell_line"
        exp = docs["experiments"]["experiments"][0]
        exp["design"] = "controlled_laboratory_experiment" if asserted_strength == "causal" else "cross_sectional"
        docs["experiments"]["experiments"] = [exp]
        claim = copy.deepcopy(docs["claims"]["claims"][0])
        claim.update(
            {
                "claim_id": f"{pid}.c01",
                "subject": subject,
                "predicate": predicate,
                "object": obj,
                "direction": direction,
                "comparison": {"type": "two_group", "comparator": {"label": "control"}}
                if asserted_strength == "causal"
                else {"type": "continuous"},
                "asserted_strength": asserted_strength,
                "backed_by": [exp["experiment_id"]],
            }
        )
        if predicate in ("increases", "decreases"):
            claim["asserted_strength"] = "causal"
        docs["claims"]["claims"] = [claim]
        entry_dir, _ = _write_entry(tmp_path, docs, pid)
        return read_entry(entry_dir, reg, REPO_ROOT)

    entries = [
        _mk_entry(
            "PMC9000001",
            subject={"action": "knockout", "entity": {"kind": "gene", "label": "p53 tumor suppressor alias"}},
            predicate="increases",
            obj={"kind": "pathway_or_process", "label": "autophagic flux"},
            direction="increase",
            asserted_strength="causal",
        ),
        _mk_entry(
            "PMC9000002",
            subject={"action": "knockout", "entity": {"kind": "gene", "id": "ENSG00000141510", "label": "TP53"}},
            predicate="increases",
            obj={"kind": "pathway_or_process", "label": "autophagic flux"},
            direction="increase",
            asserted_strength="causal",
        ),
        _mk_entry(
            "PMC9000003",
            subject={"kind": "gene", "label": "p53 tumor suppressor alias"},
            predicate="positively_associated_with",
            obj={"kind": "chemical", "label": "potassium chloride alias"},
            direction="increase",
            asserted_strength="associational",
        ),
        # Hosted context strips node_taxa: even human graft in mouse host must NOT resolve to human ENSG00000141510
        _mk_entry(
            "PMC9000004",
            taxon="NCBITaxon:9606",
            host_taxon="NCBITaxon:10090",
            subject={"kind": "gene", "label": "p53 tumor suppressor alias", "taxon": "NCBITaxon:9606"},
            predicate="positively_associated_with",
            obj={"kind": "pathway_or_process", "label": "autophagic flux"},
            direction="increase",
            asserted_strength="associational",
        ),
    ]

    rows, years, left_out = _claims_map_rows_and_years(entries, [])
    cm = claims_map(rows, years, left_out, reg)
    raw_node_ids = {n["id"] for n in cm["nodes"]}
    assert "PMC9000001:perturbation:knockout gene:p53 tumor suppressor alias" in raw_node_ids
    assert "PMC9000003:gene:p53 tumor suppressor alias" in raw_node_ids
    assert "PMC9000003:chemical:potassium chloride alias" in raw_node_ids
    assert "PMC9000004:gene:p53 tumor suppressor alias" in raw_node_ids

    pp = postprocess_claims_map(cm, reg=reg, repo_root=REPO_ROOT)
    l2_clusters = {c["cluster_id"]: c for c in pp["layers"]["L2"]["node_clusters"]}

    # B1: paper-prefixed unresolved strict-kind nodes & perturbations resolve and merge in L2
    assert l2_clusters["L2:perturbation:knockout gene:ENSG00000141510"]["paper_count"] == 2
    assert l2_clusters["L2:perturbation:knockout gene:ENSG00000141510"]["registry_id"] == "ENSG00000141510"
    assert l2_clusters["L2:gene:ENSG00000141510"]["canonical_label"] == "TP53"
    assert l2_clusters["L2:gene:ENSG00000141510"]["registry_id"] == "ENSG00000141510"
    assert l2_clusters["L2:chemical:CHEBI:32588"]["canonical_label"] == "potassium chloride"
    assert l2_clusters["L2:chemical:CHEBI:32588"]["registry_id"] == "CHEBI:32588"

    # N1: host_taxon / empty node_taxa stays unresolved instead of cross-resolving to human TP53
    assert "L2:PMC9000004:gene:p53 tumor suppressor alias" in l2_clusters
    assert l2_clusters["L2:PMC9000004:gene:p53 tumor suppressor alias"]["registry_id"] is None

    # N1: L3 source_label & target_label carry canonical labels instead of raw kind:ID
    l3_diffs = [json.loads(b["context_diff_json"]) for b in pp["layers"]["L3"]["link_bundles"]]
    pair_labels = {(d["source_label"], d["target_label"]) for d in l3_diffs}
    assert ("potassium chloride", "TP53") in pair_labels or ("TP53", "potassium chloride") in pair_labels

    # N1: resolved aliases excluded from unresolved_candidates, while unresolved hosted node stays
    cand_keys = {(r["kind"], r["canonical_label"]) for r in pp["unresolved_candidates"]}
    assert ("chemical", "potassium chloride alias") not in cand_keys
    assert ("gene", "p53 tumor suppressor alias") in cand_keys
    gene_cand = next(r for r in pp["unresolved_candidates"] if (r["kind"], r["canonical_label"]) == ("gene", "p53 tumor suppressor alias"))
    assert gene_cand["paper_count"] == 1


def test_curated_synonyms_skips_obsolete_terms_and_l3_uses_l2_canonical_labels(
    tmp_path: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    syn_dir = tmp_path / "reg_syn_obs"
    syn_dir.mkdir()
    (syn_dir / "curated_synonyms.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "synonyms": [
                    {"id": "CHEBI:9999998", "type": "chemical", "add_synonyms": ["obsolete chem alias"]},
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    orig_get = reg.get

    def _fake_get(term_id: str) -> dict[str, Any] | None:
        if term_id == "CHEBI:9999998":
            return {"id": "CHEBI:9999998", "type": "chemical", "name": "obsolete test chem", "obsolete": True}
        return orig_get(term_id)

    monkeypatch.setattr(reg, "_registry_dir", syn_dir)
    monkeypatch.setattr(reg, "_curated_synonyms_cache", None)
    monkeypatch.setattr(reg, "get", _fake_get)

    aliases = validate_map_aliases_doc(
        {
            "schema_version": "0.1",
            "aliases": [
                {"kind": "pathway_or_process", "canonical": "autophagic flux", "synonyms": ["macroautophagic flux"]},
            ],
        }
    )
    ctx = {
        "taxon": "NCBITaxon:9606",
        "disease": [],
        "anatomy": [],
        "cell_type": [],
        "cell_line": None,
        "model": [],
        "delivery": None,
    }
    cm = {
        "nodes": [
            {
                "id": "pathway_or_process:macroautophagic flux",
                "kind": "pathway_or_process",
                "kind_label": "pathway or process",
                "key": "macroautophagic flux",
                "label": "macroautophagic flux",
                "has_registry_id": False,
                "n_papers": 1,
                "n_claims": 1,
            },
            {
                "id": "chemical:obsolete chem alias",
                "kind": "chemical",
                "kind_label": "chemical",
                "key": "obsolete chem alias",
                "label": "obsolete chem alias",
                "has_registry_id": False,
                "n_papers": 1,
                "n_claims": 1,
            },
        ],
        "links": [
            {
                "key": json.dumps(
                    [
                        "associated_with",
                        [
                            {"node": "pathway_or_process:macroautophagic flux"},
                            {"node": "chemical:obsolete chem alias"},
                        ],
                        {"significance": "significant"},
                        None,
                        [],
                    ]
                ),
                "source": "pathway_or_process:macroautophagic flux",
                "target": "chemical:obsolete chem alias",
                "predicate": "positively_associated_with",
                "predicate_label": "positively associated with",
                "predicate_family": "associated_with",
                "predicate_family_label": "associated with",
                "directed": False,
                "directions": ["positive"],
                "status": "edge",
                "context": ctx,
                "papers": [
                    {
                        "paper_id": "PMC8880001",
                        "claims": [{"claim_id": "PMC8880001.c01", "direction": "positive", "significance": "significant"}],
                    }
                ],
            }
        ],
    }
    pp = postprocess_claims_map(cm, reg=reg, repo_root=REPO_ROOT, aliases=aliases)
    l2_clusters = {c["cluster_id"]: c for c in pp["layers"]["L2"]["node_clusters"]}
    assert "L2:chemical:CHEBI:9999998" not in l2_clusters
    assert "L2:chemical:obsolete chem alias" in l2_clusters

    # L3 uses L2's canonical label ("autophagic flux") rather than falling back to raw cluster id
    l3_diffs = [json.loads(b["context_diff_json"]) for b in pp["layers"]["L3"]["link_bundles"]]
    pair_labels = {(d["source_label"], d["target_label"]) for d in l3_diffs}
    assert ("autophagic flux", "obsolete chem alias") in pair_labels or ("obsolete chem alias", "autophagic flux") in pair_labels


def test_collect_unresolved_terms_handles_prefixes_measured_outcome_suffix_and_curated_synonyms(
    tmp_path: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    aliases = validate_map_aliases_doc(
        {
            "schema_version": "0.1",
            "aliases": [
                {"kind": "measured_outcome", "canonical": "malondialdehyde level", "synonyms": ["MDA content"]},
            ],
        }
    )
    syn_dir = tmp_path / "reg_syn_collect"
    syn_dir.mkdir()
    (syn_dir / "curated_synonyms.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "synonyms": [
                    {
                        "id": "ENSG00000141510",
                        "type": "gene",
                        "add_synonyms": ["p53 tumor suppressor alias"],
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(reg, "_registry_dir", syn_dir)
    monkeypatch.setattr(reg, "_curated_synonyms_cache", None)

    docs = _load_valid_docs()
    docs["paper"]["paper_id"] = "PMC3000001"
    docs["claims"]["claims"][0]["object"] = {"kind": "measured_outcome", "label": "MDA content of ENSG00000141510"}
    docs["claims"]["claims"][1]["subject"] = {"kind": "gene", "id": "UNRESOLVED:custom_gene", "label": "custom_gene_X"}
    docs["claims"]["claims"][1]["object"] = {"kind": "gene", "id": "PENDING:other_gene", "label": "other_gene_Y"}
    docs["claims"]["claims"][2]["subject"] = {"kind": "gene", "id": "   ", "label": "blank_id_gene_Z"}
    docs["claims"]["claims"][3]["subject"] = {"kind": "gene", "label": "p53 tumor suppressor alias"}

    grouped_no_reg = collect_unresolved_terms([docs], aliases=aliases)
    by_key_no_reg = {(r["kind"], r["canonical_label"]): r for r in grouped_no_reg}
    assert ("measured_outcome", "malondialdehyde level of ENSG00000141510") in by_key_no_reg
    assert by_key_no_reg[("measured_outcome", "malondialdehyde level of ENSG00000141510")]["resolved_by_alias"] is True
    assert ("gene", "custom_gene_x") in by_key_no_reg
    assert ("gene", "other_gene_y") in by_key_no_reg
    assert ("gene", "blank_id_gene_z") in by_key_no_reg
    assert ("gene", "p53 tumor suppressor alias") in by_key_no_reg

    grouped_with_reg = collect_unresolved_terms([docs], aliases=aliases, reg=reg)
    by_key_with_reg = {(r["kind"], r["canonical_label"]): r for r in grouped_with_reg}
    assert ("gene", "p53 tumor suppressor alias") not in by_key_with_reg
    assert ("gene", "custom_gene_x") in by_key_with_reg


def test_seed_taxon_filter_malformed_ids_and_curated_pathway_ambiguity(
    tmp_path: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # r_taxon_filter_off: human primary_name_matches for 'Atf4' returns only human ENSG00000128272, not seed mouse Atf4
    atf4_hits = reg.primary_name_matches("Atf4", {"gene"}, taxon="NCBITaxon:9606")
    assert [h["id"] for h in atf4_hits] == ["ENSG00000128272"]
    docs_atf4 = _load_valid_docs()
    docs_atf4["claims"]["claims"][0]["object"] = {"kind": "gene", "label": "Atf4"}
    atf4_errs = validate_entry_docs(docs_atf4, REPO_ROOT, reg=reg, strict_unresolved=True)
    assert len(atf4_errs) == 1 and "ENSG00000128272" in atf4_errs[0] and "ENSMUSG00000042406" not in atf4_errs[0]

    # F19: malformed non-string model_id / context_id / taxon produces a clean FORMAT refusal (exit 1), never TypeError
    for mut_name, mut_fn in (
        ("bad_model_id", lambda d: d["experiments"]["models"][0].__setitem__("model_id", ["bad"])),
        ("bad_ctx_model_id", lambda d: d["experiments"]["contexts"][0].__setitem__("model_id", ["bad"])),
        ("bad_ctx_id", lambda d: d["experiments"]["contexts"][0].__setitem__("context_id", ["bad"])),
        ("bad_exp_ctx_id", lambda d: d["experiments"]["experiments"][0].__setitem__("context_id", ["bad"])),
        ("bad_taxon", lambda d: d["experiments"]["contexts"][0].__setitem__("taxon", ["bad"])),
    ):
        bad_docs = _load_valid_docs()
        mut_fn(bad_docs)
        summary = unresolved_term_summary(bad_docs, reg=reg)
        assert isinstance(summary["total_term_count"], int)
        bad_dir, bad_txt = _write_entry(tmp_path, bad_docs, mut_name)
        out_bad = check_entry(bad_dir, bad_txt, fetch=False)
        assert out_bad["result"] == "refused"
        assert any(e["kind"] == "FORMAT" for e in out_bad["errors"]), out_bad["errors"]
        capsys.readouterr()
        rc = check_paper_main([str(bad_dir), "--no-fetch", "--json"])
        assert rc == EXIT["refused"]
        payload = json.loads(capsys.readouterr().out)
        assert payload["result"] == "refused" and any(e["kind"] == "FORMAT" for e in payload["errors"])

    # F24 + m_curated_ambiguous_ok: shared curated synonym across pathway_or_process and biological_process is refused
    syn_dir = tmp_path / "reg_syn_ambig_pathway"
    syn_dir.mkdir()
    (syn_dir / "curated_synonyms.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "synonyms": [
                    {"id": "GO:0006914", "type": "biological_process", "add_synonyms": ["shared pathway alias"]},
                    {"id": "R-HSA-162582", "type": "pathway_or_process", "add_synonyms": ["shared pathway alias"]},
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    orig_get = reg.get

    def _fake_get(term_id: str) -> dict[str, Any] | None:
        if term_id == "GO:0006914":
            return {"id": "GO:0006914", "type": "biological_process", "name": "autophagy"}
        if term_id == "R-HSA-162582":
            return {"id": "R-HSA-162582", "type": "pathway_or_process", "name": "Signal Transduction"}
        return orig_get(term_id)

    monkeypatch.setattr(reg, "_registry_dir", syn_dir)
    monkeypatch.setattr(reg, "_curated_synonyms_cache", None)
    monkeypatch.setattr(reg, "get", _fake_get)
    ambig_lookup = _build_curated_synonym_lookup(reg)
    assert _resolve_curated_synonym_term("pathway_or_process", "shared pathway alias", set(), ambig_lookup) is None

    (syn_dir / "curated_synonyms.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "synonyms": [
                    {"id": "GO:0006914", "type": "biological_process", "add_synonyms": ["shared pathway alias"]},
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(reg, "_curated_synonyms_cache", None)
    single_lookup = _build_curated_synonym_lookup(reg)
    resolved = _resolve_curated_synonym_term("pathway_or_process", "shared pathway alias", set(), single_lookup)
    assert resolved is not None and resolved["id"] == "GO:0006914"


def _write_legacy_exclusions_file(
    path: Path,
    papers: dict[str, dict[str, Any]],
    *,
    paper_count: int | None = None,
    total_max_errors: int | None = None,
    schema_version: str = "0.1",
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema_version": schema_version,
        "paper_count": len(papers) if paper_count is None else paper_count,
        "total_max_errors": sum(v["max_errors"] for v in papers.values()) if total_max_errors is None else total_max_errors,
        "papers": papers,
    }
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def test_kan116_legacy_exclusions_file_valid_and_disjoint_from_private_papers() -> None:
    exclusions = load_kan116_legacy_exclusions(REPO_ROOT)
    assert len(exclusions) >= 1
    assert all(isinstance(v, int) and v >= 1 for v in exclusions.values())
    private_migrated = {
        "PMC11474080",
        "PMC13255847",
        "PMC13562413",
        "PMC13701923",
        "PMC13719796",
        "PMC13799533",
        "PMC13831616",
        "PMC4041451",
        "PMC5522034",
        "PMC5730846",
        "PMC5752196",
        "PMC6523994",
        "PMC9396789",
    }
    assert private_migrated.isdisjoint(exclusions)

    ci_raw = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "a4b.kan116_exclusions" in ci_raw
    tv_raw = (REPO_ROOT / ".github" / "workflows" / "trusted_verifications.yml").read_text(encoding="utf-8")
    assert str(LEGACY_EXCLUSIONS_REL_PATH) in tv_raw


def test_kan116_legacy_exclusions_at_most_semantics_and_loader_validation(tmp_path: Path) -> None:
    # Loader rejects missing files, symlinks, schema mismatches, count mismatches, and invalid entries
    with pytest.raises(FileNotFoundError):
        load_kan116_legacy_exclusions(path=tmp_path / "missing.yaml")

    bad_counts = tmp_path / "bad_counts.yaml"
    _write_legacy_exclusions_file(
        bad_counts,
        {"PMC9000116": {"max_errors": 2, "reasons": ["primary_name"]}},
        paper_count=2,
    )
    with pytest.raises(ValueError, match="paper_count"):
        load_kan116_legacy_exclusions(path=bad_counts)

    bad_total = tmp_path / "bad_total.yaml"
    _write_legacy_exclusions_file(
        bad_total,
        {"PMC9000116": {"max_errors": 2, "reasons": ["primary_name"]}},
        total_max_errors=99,
    )
    with pytest.raises(ValueError, match="total_max_errors"):
        load_kan116_legacy_exclusions(path=bad_total)

    bad_reason = tmp_path / "bad_reason.yaml"
    _write_legacy_exclusions_file(
        bad_reason,
        {"PMC9000116": {"max_errors": 1, "reasons": ["not_a_real_reason"]}},
    )
    with pytest.raises(ValueError, match="reasons"):
        load_kan116_legacy_exclusions(path=bad_reason)

    symlink_excl = tmp_path / "link.yaml"
    real_excl = tmp_path / "real.yaml"
    _write_legacy_exclusions_file(real_excl, {"PMC9000116": {"max_errors": 1, "reasons": ["primary_name"]}})
    symlink_excl.symlink_to(real_excl)
    with pytest.raises(ValueError, match="symbolic link"):
        load_kan116_legacy_exclusions(path=symlink_excl)

    # Synthetic papers/ tree under tmp_path testing at-most, fixed-to-0, over-cap, non-KAN-116, and unlisted failures
    def _make_paper(papers_root: Path, pid: str, edit_fn: Any = None) -> Path:
        docs = _load_valid_docs()
        for doc in docs.values():
            doc["paper_id"] = pid
        docs["paper"]["pmcid"] = pid
        if edit_fn is not None:
            edit_fn(docs)
        dest = papers_root / pid[:7] / pid
        dest.mkdir(parents=True, exist_ok=True)
        for name, doc in docs.items():
            (dest / f"{name}.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        return dest

    papers_root = tmp_path / "repo" / "papers"
    excl_path = tmp_path / "repo" / LEGACY_EXCLUSIONS_REL_PATH
    _write_legacy_exclusions_file(
        excl_path,
        {"PMC9000116": {"max_errors": 2, "reasons": ["primary_name"]}},
    )

    # 1. Listed paper with 1 KAN-116 error <= max_errors=2 passes
    _make_paper(
        papers_root,
        "PMC9000116",
        lambda d: d["claims"]["claims"][0].__setitem__("object", {"kind": "gene", "label": "TP53"}),
    )
    res_within = check_stored_papers(papers_root, exclusions_path=excl_path)
    assert res_within["failed_count"] == 0
    assert res_within["legacy_covered_count"] == 1
    assert res_within["legacy_migrated_count"] == 0

    # 2. Migrating/fixing listed paper to 0 errors (0 <= max_errors) still passes
    _make_paper(papers_root, "PMC9000116")
    res_fixed = check_stored_papers(papers_root, exclusions_path=excl_path)
    assert res_fixed["failed_count"] == 0
    assert res_fixed["clean_count"] == 1
    assert res_fixed["legacy_migrated_count"] == 1

    # 3. Exceeding max_errors fails loudly
    _make_paper(
        papers_root,
        "PMC9000116",
        lambda d: (
            d["claims"]["claims"][0].__setitem__("object", {"kind": "gene", "label": "TP53"}),
            d["claims"]["claims"][1].__setitem__("object", {"kind": "gene", "label": "AKT1"}),
            d["claims"]["claims"][2].__setitem__("object", {"kind": "gene", "label": "TSC1"}),
        ),
    )
    res_over = check_stored_papers(papers_root, exclusions_path=excl_path)
    assert res_over["failed_count"] == 1
    assert "exceeding legacy max_errors=2" in res_over["failures"][0]

    # 4. Non-KAN-116 errors are never waived even on a listed paper
    _make_paper(
        papers_root,
        "PMC9000116",
        lambda d: d["claims"]["claims"][0].__setitem__("notes", "bad \u2061 char"),
    )
    res_non_k116 = check_stored_papers(papers_root, exclusions_path=excl_path)
    assert res_non_k116["failed_count"] == 1
    assert "non-KAN-116" in res_non_k116["failures"][0]

    # Direct helper refuses non-FORMAT errors too
    assert check_stored_paper_exclusions(
        "PMC9000116",
        {"result": "refused", "errors": [{"kind": "QUOTE", "message": "quote mismatch"}]},
        {"PMC9000116": 2},
    )

    # 5. Unlisted paper failing strict check fails loudly
    _make_paper(papers_root, "PMC9000116")
    _make_paper(
        papers_root,
        "PMC9000117",
        lambda d: d["claims"]["claims"][0].__setitem__("object", {"kind": "gene", "label": "TP53"}),
    )
    res_unlisted = check_stored_papers(papers_root, exclusions_path=excl_path)
    assert res_unlisted["failed_count"] == 1
    assert "not in legacy exclusions" in res_unlisted["failures"][0]

    # 6. CLI --validate-only and --paper-dir modes match CI workflow contract
    assert kan116_exclusions_main(["--repo-root", str(tmp_path / "repo"), "--validate-only"]) == 0
    assert (
        kan116_exclusions_main(
            ["--repo-root", str(tmp_path / "repo"), "--paper-dir", str(papers_root / "PMC9000" / "PMC9000116")]
        )
        == 0
    )
    assert (
        kan116_exclusions_main(
            ["--repo-root", str(tmp_path / "repo"), "--paper-dir", str(papers_root / "PMC9000" / "PMC9000117")]
        )
        == 1
    )


def test_trusted_verifications_preserves_untouched_legacy_excluded_paper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "tv_repo"
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"
    excl_path = repo / LEGACY_EXCLUSIONS_REL_PATH

    def _write_tv_paper(pid: str, *, extra_gene_errors: int = 0) -> tuple[Path, str]:
        docs = _load_valid_docs()
        for doc in docs.values():
            doc["paper_id"] = pid
        docs["paper"]["pmcid"] = pid
        for idx, sym in enumerate(("TP53", "AKT1")[:extra_gene_errors]):
            docs["claims"]["claims"][idx]["object"] = {"kind": "gene", "label": sym}
        dest = papers / pid[:7] / pid
        dest.mkdir(parents=True, exist_ok=True)
        for name, doc in docs.items():
            (dest / f"{name}.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        csha = claims_content_sha256((dest / "claims.yaml").read_bytes())
        return dest, csha

    def _seed_artifact(pid: str, claims_sha: str) -> Path:
        vdir.mkdir(parents=True, exist_ok=True)
        art = vdir / f"{pid}.claims.json"
        art.write_text(
            json.dumps(
                {
                    "schema_version": VERIFICATION_SCHEMA_VERSION,
                    "paper_id": pid,
                    "claims_content_sha256": claims_sha,
                    "access_status": "open_access_reuse",
                    "text_source": "fetched",
                    "paper_source": "europepmc",
                    "identity": "checked against the article's own identifiers",
                    "claims": {},
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        return art

    _write_legacy_exclusions_file(
        excl_path,
        {"PMC9000116": {"max_errors": 1, "reasons": ["primary_name"]}},
    )

    # 1. Untouched listed legacy paper within max_errors preserves artifact byte-for-byte and exits 0
    _, sha_legacy = _write_tv_paper("PMC9000116", extra_gene_errors=1)
    art_legacy = _seed_artifact("PMC9000116", sha_legacy)
    before_bytes = art_legacy.read_bytes()

    rep_ok = run_trusted_verifications(repo_root=repo, paper_ids=["PMC9000116"], verify_licence=False)
    assert rep_ok["exit_code"] == 0
    assert rep_ok["refused_count"] == 0
    assert rep_ok["legacy_excluded_count"] == 1
    assert rep_ok["papers"][0]["outcome"] == "legacy_excluded"
    assert rep_ok["papers"][0]["preserved_existing"] is True
    assert art_legacy.read_bytes() == before_bytes

    # 2. Exceeding max_errors on listed paper refuses loudly (exit 1) and removes artifact
    _, sha_over = _write_tv_paper("PMC9000116", extra_gene_errors=2)
    _seed_artifact("PMC9000116", sha_over)
    rep_over = run_trusted_verifications(repo_root=repo, paper_ids=["PMC9000116"], verify_licence=False)
    assert rep_over["exit_code"] == 1
    assert rep_over["refused_count"] == 1
    assert rep_over["papers"][0]["outcome"] == "removed_on_failure"
    assert not art_legacy.exists()

    # 3. Unlisted failing paper is refused and strips its artifact
    _, sha_unlisted = _write_tv_paper("PMC9000117", extra_gene_errors=1)
    art_unlisted = _seed_artifact("PMC9000117", sha_unlisted)
    rep_unlisted = run_trusted_verifications(repo_root=repo, paper_ids=["PMC9000117"], verify_licence=False)
    assert rep_unlisted["exit_code"] == 1
    assert rep_unlisted["refused_count"] == 1
    assert not art_unlisted.exists()

    # 4. Fixing listed paper to 0 errors allows trusted verification to write a fresh artifact
    _write_tv_paper("PMC9000116", extra_gene_errors=0)
    fixed_record = paper_text.ArticleRecord(
        f"## Results\n{PAPER_TEXT}\n",
        "fetched",
        {"pmcid": "PMC9000116"},
        "europepmc",
        [],
        None,
    )
    monkeypatch.setattr("a4b.paper_check_v02.fetch_open_access_record", lambda *_a, **_kw: fixed_record)
    monkeypatch.setattr("a4b.paper_check_v02.fetch_open_access_bundle", lambda *_a, **_kw: fixed_record)
    rep_fixed = run_trusted_verifications(repo_root=repo, paper_ids=["PMC9000116"], verify_licence=False)
    assert rep_fixed["exit_code"] == 0
    assert rep_fixed["written_count"] == 1
    assert rep_fixed["papers"][0]["outcome"] == "written"
    assert art_legacy.is_file()


@pytest.mark.parametrize(
    "kind,label,expected_id",
    [
        ("cell_line", "HeLa", "CVCL_0030"),
        ("cellular_component", "nucleus", "GO:0005634"),
        ("measured_outcome", "body weight", "EFO:0004338"),
        ("complex", "mTORC1", "FPLX:mTORC1"),
        ("protein", "AKT", "FPLX:AKT"),
    ],
)
def test_strict_unresolved_refuses_primary_names_across_unlocked_types(
    reg: Registry, kind: str, label: str, expected_id: str
) -> None:
    docs = _load_valid_docs()
    docs["claims"]["claims"][0]["object"] = {"kind": kind, "label": label}
    errs = validate_entry_docs(docs, REPO_ROOT, reg=reg, strict_unresolved=True)
    assert len(errs) == 1 and expected_id in errs[0], errs

    docs_other = _load_valid_docs()
    docs_other["claims"]["claims"][0]["object"] = {
        "kind": "other",
        "label": label,
        "description": f"entity matching {label}",
    }
    errs_other = validate_entry_docs(docs_other, REPO_ROOT, reg=reg, strict_unresolved=True)
    assert len(errs_other) == 1 and expected_id in errs_other[0], errs_other
