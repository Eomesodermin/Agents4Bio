"""KAN-344: Registry Intake Batch 4 (#1137 E. coli / phage P2, #966 Smurf assay, #971 Tris-EDTA / Stentor coeruleus, #1000 bavachin)."""

from __future__ import annotations

import copy
from pathlib import Path
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import validate_entry_docs  # noqa: E402
from a4b.server.node_ids import is_valid_node_id  # noqa: E402
from a4b.term_proposals import TermProposalError, validate_candidate_curie  # noqa: E402

ECOLI_TAXON = "NCBITaxon:562"
ECOLI_K12_TAXON = "NCBITaxon:83333"
ECOLI_MG1655_TAXON = "NCBITaxon:511145"
PHAGE_P2_TAXON = "NCBITaxon:2681594"
STENTOR_TAXON = "NCBITaxon:5963"


@pytest.fixture(scope="module")
def reg(session_reg: Registry) -> Registry:
    return session_reg


def _v04_entry(
    *,
    assay: str = "UNRESOLVED:fixture assay",
    taxon: str = "NCBITaxon:9606",
    model_system: str = "human_cell_line",
    chem_entity: dict | None = None,
    claim_obj: dict | None = None,
) -> dict:
    chem = chem_entity or {"kind": "chemical", "id": "CHEBI:9168", "label": "rapamycin"}
    obj = claim_obj or {"kind": "measured_outcome", "id": "EFO:0004338", "label": "body weight"}
    return {
        "paper": {
            "schema_version": "0.4",
            "registry_version": "2026.12.ensembl-verified-v0.2",
            "paper_id": "PMC_FIXTURE_KAN344",
            "kind": "research",
            "pmcid": "PMC_FIXTURE_KAN344",
            "title": "Fixture entry for KAN-344 registry intake batch 4",
            "year": 2026,
            "journal": None,
            "access_status": "open_access_reuse",
            "license": "CC-BY-4.0",
            "retracted": False,
            "provenance": {"contributor": "kan344_fixture", "agent": "a4b", "model": "none"},
        },
        "experiments": {
            "schema_version": "0.4",
            "paper_id": "PMC_FIXTURE_KAN344",
            "models": [],
            "contexts": [
                {
                    "context_id": "ctx1",
                    "taxon": taxon,
                    "anatomy": [],
                    "cell_type": [],
                    "model_system": model_system,
                    "sex": "not_reported",
                    "age_or_stage": "not_reported",
                }
            ],
            "experiments": [
                {
                    "experiment_id": "K344.e01",
                    "locator": "Figure 1A",
                    "assay": assay,
                    "design": "controlled_laboratory_experiment",
                    "context_id": "ctx1",
                    "variable": {
                        "action": "treatment",
                        "entity": copy.deepcopy(chem),
                        "delivery": {"mode": "in_culture"},
                    },
                    "reported_n": 3,
                    "reported_unit": "independent_culture",
                    "data_availability": {"kind": "not_deposited", "accession_or_file": None},
                }
            ],
        },
        "claims": {
            "schema_version": "0.4",
            "paper_id": "PMC_FIXTURE_KAN344",
            "claims": [
                {
                    "claim_id": "PMC_FIXTURE_KAN344.c01",
                    "subject": {"action": "treatment", "entity": copy.deepcopy(chem)},
                    "predicate": "decreases",
                    "object": copy.deepcopy(obj),
                    "direction": "decrease",
                    "context_id": "ctx1",
                    "comparison": {"type": "two_group", "comparator": {"label": "vehicle control"}},
                    "significance": "significant",
                    "claim_type": "quantitative_result",
                    "asserted_strength": "causal",
                    "author_certainty": "demonstrated",
                    "backed_by": ["K344.e01"],
                    "rests_on": "text",
                    "locator": {
                        "section": "Results",
                        "figure_or_table": "Figure 1A",
                        "quote": "Treatment altered the measured readout relative to vehicle control.",
                    },
                }
            ],
        },
    }


def test_ecoli_genes_strain_aliases_orthologs_and_source_pins(reg: Registry) -> None:
    assert reg.has_gene_table(ECOLI_TAXON)
    for alias_tx in (ECOLI_K12_TAXON, ECOLI_MG1655_TAXON):
        assert not reg.has_gene_table(alias_tx)
        alias_rec = reg.get(alias_tx)
        assert alias_rec is not None and alias_rec.get("alias_of") == ECOLI_TAXON

    expected_genes = {
        "ybjD": ("b0876", "ybjD"),
        "oldB": ("b3846", "fadB"),
        "fadB": ("b3846", "fadB"),
        "recB": ("b2820", "recB"),
        "recC": ("b2822", "recC"),
        "hcaT": ("b2536", "hcaT"),
    }
    for symbol, (gid, primary_name) in expected_genes.items():
        hits = reg.lookup(symbol, kind="gene", taxon=ECOLI_TAXON)
        assert hits and hits[0]["id"] == gid, (symbol, hits[:3])
        assert hits[0]["name"] == primary_name
        assert hits[0]["taxon"] == ECOLI_TAXON
        rec = reg.get(gid)
        assert rec is not None and rec["type"] == "gene" and rec["taxon"] == ECOLI_TAXON
        assert validate_candidate_curie(gid, "gene", reg=reg) == gid
        assert validate_candidate_curie(gid, "gene") == gid
        assert is_valid_node_id(f"gene:{gid}")

    # K-12 and MG1655 strain aliases resolve to NCBITaxon:562 genes with notice
    for alias_tx in (ECOLI_K12_TAXON, ECOLI_MG1655_TAXON):
        strain_hits = reg.lookup("ybjD", kind="gene", taxon=alias_tx)
        assert strain_hits and strain_hits[0]["id"] == "b0876"
        assert strain_hits.notices and alias_tx in strain_hits.notices[0]

    # Pan Compara orthologs link E. coli genes to human reference genes
    orths = reg.orthologs_of("b0014")
    assert any(
        r["target"] == "ENSG00000113013"
        and r["source"] == "Ensembl Genomes Pan Compara"
        and r["is_high_confidence"] is True
        for r in orths
    )

    # Species taxon and strain aliases validate v0.4 entries strictly
    for tx in (ECOLI_TAXON, ECOLI_K12_TAXON, ECOLI_MG1655_TAXON):
        entry = _v04_entry(
            taxon=tx,
            model_system="microbial_culture",
            claim_obj={"kind": "gene", "id": "b0876", "label": "ybjD"},
        )
        assert validate_entry_docs(entry, reg=reg, strict_unresolved=True) == []

    # Manifest source & licence pins and LICENSE-DATA attribution
    manifest = yaml.safe_load((REPO_ROOT / "registry" / "registry_v1_sources.yaml").read_text(encoding="utf-8"))
    by_key = {s["key"]: s for s in manifest["sources"]}
    for key in (
        "ensembl_gtf_e_coli",
        "ensembl_uniprot_e_coli",
        "ncbi_gene_info_e_coli",
        "compara_protein_e_coli",
    ):
        assert by_key[key]["licence_layer"] == "open_core"
        assert "INSDC/ENA" in by_key[key]["licence_note"]
        assert len(by_key[key]["sha256"]) == 64
    assert by_key["ensembl_gtf_e_coli"]["licence_source"] == "https://bacteria.ensembl.org/info/about/legal/disclaimer.html"
    assert manifest["species_files"]["e_coli"]["terms"]["genes"] == 4534
    assert manifest["species_files"]["e_coli"]["orthologs"]["relations"] == 3889

    lic_doc = (REPO_ROOT / "LICENSE-DATA.md").read_text(encoding="utf-8")
    assert "Escherichia coli" in lic_doc and "Ensembl Bacteria" in lic_doc and "INSDC/ENA" in lic_doc


def test_phage_p2_and_stentor_stay_without_gene_tables(reg: Registry) -> None:
    # #1137: Escherichia phage P2 has no gene table per owner ruling
    assert not reg.has_gene_table(PHAGE_P2_TAXON)
    p2_entry = _v04_entry(
        taxon=PHAGE_P2_TAXON,
        model_system="microbial_culture",
        claim_obj={"kind": "gene", "label": "old"},
    )
    assert validate_entry_docs(p2_entry, reg=reg, strict_unresolved=True) == []

    bad_p2 = _v04_entry(
        taxon=PHAGE_P2_TAXON,
        model_system="microbial_culture",
        claim_obj={"kind": "gene", "id": "PHAGEP2_FAKE_1", "label": "old"},
    )
    errs_p2 = validate_entry_docs(bad_p2, reg=reg, strict_unresolved=True)
    assert errs_p2 and f"no gene table for {PHAGE_P2_TAXON}" in errs_p2[0], errs_p2

    # #971: Stentor coeruleus (NCBITaxon:5963) has no gene table; lf4/mob1 stay ID-less
    assert not reg.has_gene_table(STENTOR_TAXON)
    for sym in ("lf4", "mob1"):
        stentor_entry = _v04_entry(
            taxon=STENTOR_TAXON,
            model_system="microbial_culture",
            claim_obj={"kind": "gene", "label": sym},
        )
        assert validate_entry_docs(stentor_entry, reg=reg, strict_unresolved=True) == []


def test_open_term_checks_and_non_conflation_controls(reg: Registry) -> None:
    # #966: Smurf intestinal permeability assay stays UNRESOLVED; EFO:0011031 is a trait, not an assay
    assert reg.lookup("Smurf intestinal permeability assay", kind="assay") == []
    assert validate_entry_docs(
        _v04_entry(assay="UNRESOLVED:Smurf intestinal permeability assay"),
        reg=reg,
        strict_unresolved=True,
    ) == []
    efo_perm = reg.get("EFO:0011031")
    assert efo_perm is not None and efo_perm["type"] == "trait"
    errs_efo_assay = validate_entry_docs(_v04_entry(assay="EFO:0011031"), reg=reg)
    assert errs_efo_assay and "is not an assay in the registry" in errs_efo_assay[0]

    # #971: Tris-EDTA buffer stays ID-less and is not conflated with EDTA alone or CHMO buffer solutions
    assert reg.lookup("Tris-EDTA buffer", kind="chemical") == []
    assert reg.lookup("TE buffer", kind="chemical") == []
    assert reg.get("CHMO:0002069") is None
    assert reg.get("CHEBI:4735")["name"] == "ethylenediaminetetraacetic acid"
    assert reg.get("CHEBI:42191")["name"] == "EDTA(4-)"
    assert reg.get("CHEBI:63125")["name"] == "EDTA trisodium salt"
    assert reg.get("CHEBI:9754")["name"] == "tris"
    assert validate_entry_docs(
        _v04_entry(chem_entity={"kind": "chemical", "label": "Tris-EDTA buffer"}),
        reg=reg,
        strict_unresolved=True,
    ) == []
    with pytest.raises(TermProposalError):
        validate_candidate_curie("CHMO:0002069", "chemical", reg=reg)
    for edta_id in ("CHEBI:4735", "CHEBI:42191", "CHEBI:63125", "CHEBI:9754"):
        rec = reg.get(edta_id)
        all_names = " | ".join([rec["name"], *rec.get("synonyms", [])]).lower()
        assert "tris-edta" not in all_names and "te buffer" not in all_names, edta_id

    # #1000: bavachin (corylifolin) stays ID-less and is not conflated with bavachinin / isobavachin
    for q in ("bavachin", "corylifolin"):
        assert reg.lookup(q, kind="chemical") == []
    for excluded_id in ("CHEBI:184255", "CHEBI:186172"):
        assert reg.get(excluded_id) is None
    assert validate_entry_docs(
        _v04_entry(chem_entity={"kind": "chemical", "label": "bavachin"}),
        reg=reg,
        strict_unresolved=True,
    ) == []
    for bad_curie in ("MeSH:C459212", "LIPIDMAPS:LMPK12140039"):
        assert not is_valid_node_id(bad_curie)
        with pytest.raises(TermProposalError):
            validate_candidate_curie(bad_curie, "chemical", reg=reg)
