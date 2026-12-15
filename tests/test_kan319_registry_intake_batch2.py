"""KAN-319: Registry Intake Batch 2 (#298, #321, #333, #338, #348, #360, #966, #971, #1000)."""

from __future__ import annotations

import copy
import gzip
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import zipfile

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.map_postprocess import _canonicalize_node_key  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import validate_entry_docs  # noqa: E402
from a4b.server.node_ids import is_valid_node_id  # noqa: E402
from a4b.term_proposals import TermProposalError, validate_candidate_curie  # noqa: E402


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
            "paper_id": "PMC_FIXTURE_KAN319",
            "kind": "research",
            "pmcid": "PMC_FIXTURE_KAN319",
            "title": "Fixture entry for KAN-319 registry intake batch 2",
            "year": 2026,
            "journal": None,
            "access_status": "open_access_reuse",
            "license": "CC-BY-4.0",
            "retracted": False,
            "provenance": {"contributor": "kan319_fixture", "agent": "a4b", "model": "none"},
        },
        "experiments": {
            "schema_version": "0.4",
            "paper_id": "PMC_FIXTURE_KAN319",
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
                    "experiment_id": "K319.e01",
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
            "paper_id": "PMC_FIXTURE_KAN319",
            "claims": [
                {
                    "claim_id": "PMC_FIXTURE_KAN319.c01",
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
                    "backed_by": ["K319.e01"],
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


def test_chmo_gc_fid_admitted_and_resolves(reg: Registry) -> None:
    rec = reg.get("CHMO:0001736")
    assert rec is not None and rec["type"] == "assay"
    assert rec["name"] == "gas chromatography-flame ionisation detection"
    assert {"GC-FID", "GC/FID", "GCFID", "gas chromatography-flame ionization detection"} <= set(rec["synonyms"])
    assert reg.lookup("GC-FID", kind="assay")[0]["id"] == "CHMO:0001736"
    assert is_valid_node_id("CHMO:0001736")
    assert validate_candidate_curie("CHMO:0001736", "assay", reg=reg) == "CHMO:0001736"

    assert validate_entry_docs(_v04_entry(assay="CHMO:0001736"), reg=reg, strict_unresolved=True) == []


def test_ncit_tunel_vetted_subset_admitted_and_scoped(reg: Registry) -> None:
    rec = reg.get("NCIT:C19815")
    assert rec is not None and rec["type"] == "assay"
    assert rec["name"] == "TdT-Mediated dUTP Nick End Labeling Assay"
    assert "TUNEL Assay" in rec["synonyms"]
    hits = reg.lookup("TUNEL Assay", kind="assay")
    assert hits[0]["id"] == "NCIT:C19815"
    assert is_valid_node_id("NCIT:C19815")
    assert validate_candidate_curie("NCIT:C19815", "assay", reg=reg) == "NCIT:C19815"

    # Non-vetted NCIT terms remain absent so broad NCIT concepts do not pollute the registry
    assert reg.get("NCIT:C61257") is None
    assert reg.get("NCIT:C135454") is None

    assert validate_entry_docs(_v04_entry(assay="NCIT:C19815"), reg=reg, strict_unresolved=True) == []


def test_mesh_lipofuscin_chemical_admitted_and_validated(reg: Registry) -> None:
    rec = reg.get("MeSH:D008062")
    assert rec is not None and rec["type"] == "chemical"
    assert rec["name"] == "Lipofuscin"
    hits = reg.lookup("lipofuscin", kind="chemical")
    assert hits[0]["id"] == "MeSH:D008062"
    assert is_valid_node_id("chemical:MeSH:D008062")
    assert validate_candidate_curie("MeSH:D008062", "chemical", reg=reg) == "MeSH:D008062"

    entry = _v04_entry(chem_entity={"kind": "chemical", "id": "MeSH:D008062", "label": "lipofuscin"})
    assert validate_entry_docs(entry, reg=reg, strict_unresolved=True) == []


def test_obi_data_transformation_and_stato_assays_admitted_without_edam(reg: Registry) -> None:
    expected_assays = {
        "OBI:0200000": "data transformation",
        "OBI:0002567": "sequence alignment",
        "OBI:0200115": "pearson correlation coefficient calculation",
        "OBI:0200102": "regression analysis method",
        "OBI:0200103": "multiple linear regression analysis",
        "OBI:0200176": "Fisher's exact test",
        "OBI:0200200": "chi square test",
        "STATO:0000108": "linear regression for analysis of continuous dependent variable",
        "STATO:0000285": "hypergeometric test",
        "STATO:0000372": "generalized least squares estimation",
        "STATO:0000143": "Bayesian model selection",
    }
    for tid, name in expected_assays.items():
        rec = reg.get(tid)
        assert rec is not None and rec["type"] == "assay", tid
        assert rec["name"] == name, tid
        assert is_valid_node_id(tid), tid
        assert validate_entry_docs(_v04_entry(assay=tid), reg=reg, strict_unresolved=True) == []

    # Non-process STATO terms (distributions, models) remain excluded from assay
    assert reg.get("STATO:0000501") is None  # Weibull probability distribution
    assert reg.get("STATO:0000464") is None  # linear mixed model

    # EDAM (CC BY-SA) must remain completely excluded
    for fn in ("registry_v1_terms.jsonl.gz", "registry_v1_sets.jsonl.gz"):
        with gzip.open(REPO_ROOT / "registry" / fn, "rt", encoding="utf-8") as fh:
            assert not any('"EDAM:' in line for line in fh), fn


def test_unresolved_batch2_and_new_issue_items_stay_clean(reg: Registry) -> None:
    unresolved_assays = [
        "UNRESOLVED:TANGO sequence-based protein aggregation prediction",
        "UNRESOLVED:functional annotation enrichment analysis",
        "UNRESOLVED:computational mutagenesis with aggregation prediction",
        "UNRESOLVED:Weibull percentile estimator of aging rate",
        "UNRESOLVED:phylogenetic generalized least-squares comparative analysis",
        "UNRESOLVED:Bayesian phylogenetic mixed-model analysis",
        "UNRESOLVED:Smurf intestinal permeability assay",
    ]
    for assay_val in unresolved_assays:
        assert validate_entry_docs(_v04_entry(assay=assay_val), reg=reg, strict_unresolved=True) == [], assay_val

    # Unresolved labels matching primary names of newly admitted assays are refused under strict_unresolved
    for primary_lbl in (
        "UNRESOLVED:gas chromatography-flame ionisation detection",
        "UNRESOLVED:TdT-Mediated dUTP Nick End Labeling Assay",
        "UNRESOLVED:data transformation",
        "UNRESOLVED:linear regression for analysis of continuous dependent variable",
    ):
        errs = validate_entry_docs(_v04_entry(assay=primary_lbl), reg=reg, strict_unresolved=True)
        assert errs and "exactly matches primary registry assay name" in errs[0], (primary_lbl, errs)

    # #1000 bavachin and #971 Tris-EDTA buffer remain ID-less chemicals; CHEBI:67770 (2-star Xestoproxamine B) is absent
    assert reg.get("CHEBI:67770") is None
    assert reg.lookup("bavachin", kind="chemical") == []
    for chem_label in ("bavachin", "Tris-EDTA buffer"):
        entry = _v04_entry(chem_entity={"kind": "chemical", "label": chem_label})
        assert validate_entry_docs(entry, reg=reg, strict_unresolved=True) == [], chem_label

    # #971 Stentor coeruleus (NCBITaxon:5963) has no gene table; lf4/mob1 stay ID-less and invented IDs fail
    assert not reg.has_gene_table("NCBITaxon:5963")
    stentor_entry = _v04_entry(
        taxon="NCBITaxon:5963",
        model_system="microbial_culture",
        claim_obj={"kind": "gene", "label": "lf4"},
    )
    assert validate_entry_docs(stentor_entry, reg=reg, strict_unresolved=True) == []

    bad_stentor = _v04_entry(
        taxon="NCBITaxon:5963",
        model_system="microbial_culture",
        claim_obj={"kind": "gene", "id": "STENTOR_FAKE_1", "label": "lf4"},
    )
    errs_st = validate_entry_docs(bad_stentor, reg=reg, strict_unresolved=True)
    assert errs_st and "no gene table for NCBITaxon:5963" in errs_st[0], errs_st


def test_negative_controls_and_licence_metadata(reg: Registry) -> None:
    for bad_assay in ("CHMO:9999999", "STATO:9999999", "NCIT:C9999999", "EDAM:operation_2436"):
        errs = validate_entry_docs(_v04_entry(assay=bad_assay), reg=reg)
        assert errs and "is not an assay in the registry" in errs[0], (bad_assay, errs)

    entry_bad_mesh = _v04_entry(chem_entity={"kind": "chemical", "id": "MeSH:D999999", "label": "unknown"})
    assert validate_entry_docs(entry_bad_mesh, reg=reg)

    with pytest.raises(TermProposalError):
        validate_candidate_curie("CHMO:0001736", "chemical", reg=reg)
    with pytest.raises(TermProposalError):
        validate_candidate_curie("MeSH:D008062", "assay", reg=reg)
    with pytest.raises(TermProposalError):
        validate_candidate_curie("MeSH:C012345", "chemical", reg=reg)
    with pytest.raises(TermProposalError):
        validate_candidate_curie("NCIT:C19815", "chemical", reg=reg)
    with pytest.raises(TermProposalError):
        validate_candidate_curie("STATO:0000108", "chemical", reg=reg)

    # Strict CURIE shapes for MeSH (D* only) and NCIT (C* only) across node_ids and JSON schema
    assert not is_valid_node_id("MeSH:C012345")
    assert not is_valid_node_id("chemical:MeSH:C012345")
    assert not is_valid_node_id("NCIT:X19815")
    assert not is_valid_node_id("NCIT:C19815_bad")

    errs_mesh_c = validate_entry_docs(
        _v04_entry(chem_entity={"kind": "chemical", "id": "MeSH:C012345", "label": "lipofuscin"}),
        skip_registry=True,
    )
    assert errs_mesh_c and "a chemical takes a ChEBI or MeSH identifier" in errs_mesh_c[0], errs_mesh_c

    errs_gene_mesh = validate_entry_docs(
        _v04_entry(claim_obj={"kind": "gene", "id": "MeSH:D008062", "label": "Lipofuscin"}),
        skip_registry=True,
    )
    assert errs_gene_mesh and "gene and rna take a registry gene identifier" in errs_gene_mesh[0], errs_gene_mesh

    aliases = {("measured_outcome", "fluorescence level"): "level"}
    for suffix_id in ("MeSH:D008062", "CHMO:0001736", "STATO:0000108", "NCIT:C19815"):
        assert _canonicalize_node_key(f"fluorescence level of {suffix_id}", "measured_outcome", aliases) == f"level of {suffix_id}"

    manifest = yaml.safe_load((REPO_ROOT / "registry" / "registry_v1_sources.yaml").read_text(encoding="utf-8"))
    by_key = {s["key"]: s for s in manifest["sources"]}
    assert "edam" not in by_key
    assert by_key["chmo"]["licence"] == "CC BY 4.0"
    assert by_key["stato"]["licence"] == "CC BY 3.0"
    assert by_key["ncit"]["licence"] == "CC BY 4.0"
    assert "National Library of Medicine" in by_key["mesh"]["licence_quote"]
    for key in ("chmo", "stato", "ncit", "mesh"):
        assert by_key[key]["licence_layer"] == "open_core"
        assert len(by_key[key]["sha256"]) == 64

    lic_doc = (REPO_ROOT / "LICENSE-DATA.md").read_text(encoding="utf-8")
    for needle in ("CHMO", "STATO", "CC BY 3.0", "NCI Thesaurus", "NLM MeSH", "MeSH:D008062"):
        assert needle in lic_doc, needle


def test_builder_vetted_ncit_and_mesh_fail_loudly_when_missing_or_obsolete(tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location("kan319_build_registry_v1", REPO_ROOT / "scripts" / "build_registry_v1.py")
    builder = importlib.util.module_from_spec(spec)
    sys.modules["kan319_build_registry_v1"] = builder
    spec.loader.exec_module(builder)

    bad_ncit = tmp_path / "ncit_obs.zip"
    with zipfile.ZipFile(bad_ncit, "w") as zf:
        zf.writestr("Thesaurus.txt", "C19815\turi\tC19770\tTUNEL Assay\tdef\tTUNEL Assay\tObsolete_Concept\tLab\t\n")
    with pytest.raises(RuntimeError, match="Obsolete_Concept"):
        builder.parse_ontology(bad_ncit, "ncit", builder.Exclusions())

    missing_ncit = tmp_path / "ncit_missing.zip"
    with zipfile.ZipFile(missing_ncit, "w") as zf:
        zf.writestr("Thesaurus.txt", "C99999\turi\tC19770\tOther Assay\tdef\tOther Assay\t\tLab\t\n")
    with pytest.raises(RuntimeError, match="NCIT:C19815"):
        builder.parse_ontology(missing_ncit, "ncit", builder.Exclusions())

    mixed_ncit = tmp_path / "ncit_mixed.zip"
    with zipfile.ZipFile(mixed_ncit, "w") as zf:
        zf.writestr(
            "Thesaurus.txt",
            "C19815\turi1\tC19770\tTdT-Mediated dUTP Nick End Labeling Assay|TUNEL Assay\tdef\tTdT-Mediated dUTP Nick End Labeling Assay\t\tLab\t\n"
            "C61257\turi2\tC19770\tUnvetted Row\tdef\tUnvetted Row\t\tLab\t\n",
        )
    ncit_terms, _, ncit_hdr = builder.parse_ontology(mixed_ncit, "ncit", builder.Exclusions())
    assert [t["id"] for t in ncit_terms] == ["NCIT:C19815"]
    assert ncit_hdr["parents"] == [("NCIT:C19815", "NCIT:C19770", "is_a")]

    bad_mesh = tmp_path / "desc.gz"
    with gzip.open(bad_mesh, "wt", encoding="utf-8") as f:
        f.write("<DescriptorRecordSet></DescriptorRecordSet>")
    with pytest.raises(RuntimeError, match="MeSH:D008062"):
        builder.parse_ontology(bad_mesh, "mesh", builder.Exclusions())

    mixed_mesh = tmp_path / "desc_mixed.gz"
    with gzip.open(mixed_mesh, "wt", encoding="utf-8") as f:
        f.write(
            "<DescriptorRecordSet>"
            "<DescriptorRecord><DescriptorUI>D008062</DescriptorUI><DescriptorName><String>Lipofuscin</String></DescriptorName></DescriptorRecord>"
            "<DescriptorRecord><DescriptorUI>D000001</DescriptorUI><DescriptorName><String>Calcimycin</String></DescriptorName></DescriptorRecord>"
            "</DescriptorRecordSet>"
        )
    mesh_terms, _, _ = builder.parse_ontology(mixed_mesh, "mesh", builder.Exclusions())
    assert [t["id"] for t in mesh_terms] == ["MeSH:D008062"]

    # Ancestor filtering: keep both OBI:0000070 and OBI:0200000 descendants while dropping terms under neither
    obi_obo = tmp_path / "obi.obo"
    obi_obo.write_text(
        "format-version: 1.2\ndata-version: test-obi\n\n"
        "[Term]\nid: OBI:0000070\nname: assay\n\n"
        "[Term]\nid: OBI:0200000\nname: data transformation\n\n"
        "[Term]\nid: OBI:0000001\nname: wet assay\nis_a: OBI:0000070\n\n"
        "[Term]\nid: OBI:0200001\nname: transform only\nis_a: OBI:0200000\n\n"
        "[Term]\nid: OBI:0009999\nname: outside both\nis_a: BFO:0000001\n",
        encoding="utf-8",
    )
    obi_terms, _, _ = builder.parse_ontology(obi_obo, "obi", builder.Exclusions())
    assert {t["id"] for t in obi_terms} == {"OBI:0000070", "OBI:0000001", "OBI:0200000", "OBI:0200001"}

    stato_zip = tmp_path / "stato.zip"
    with zipfile.ZipFile(stato_zip, "w") as zf:
        zf.writestr(
            "2026-04-20/stato.obo",
            "format-version: 1.2\ndata-version: test-stato\n\n"
            "[Term]\nid: STATO:0000001\nname: stato assay\nis_a: OBI:0000070\n\n"
            "[Term]\nid: STATO:0000108\nname: linear regression for analysis of continuous dependent variable\nis_a: OBI:0200000\n\n"
            "[Term]\nid: STATO:0000501\nname: Weibull probability distribution\nis_a: BFO:0000001\n",
        )
    stato_terms, _, _ = builder.parse_ontology(stato_zip, "stato", builder.Exclusions())
    assert {t["id"] for t in stato_terms} == {"STATO:0000001", "STATO:0000108"}


def test_b1_deduplication_and_canonical_obi_efo_ranking(reg: Registry) -> None:
    # Duplicate CHMO/STATO/OBI:0200199 counterparts of OBI/EFO assays are excluded
    for dup_id in (
        "CHMO:0000054",
        "CHMO:0000061",
        "CHMO:0000067",
        "CHMO:0000068",
        "CHMO:0000087",
        "CHMO:0000089",
        "CHMO:0000102",
        "CHMO:0000204",
        "CHMO:0000470",
        "CHMO:0000497",
        "CHMO:0000524",
        "CHMO:0000560",
        "CHMO:0000575",
        "CHMO:0000591",
        "CHMO:0000613",
        "CHMO:0000701",
        "CHMO:0000702",
        "CHMO:0001085",
        "CHMO:0001200",
        "STATO:0000073",
        "STATO:0000518",
        "STATO:0000571",
        "STATO:0000572",
        "OBI:0200199",
    ):
        assert reg.get(dup_id) is None, dup_id

    # Genuine CHMO gaps and broader non-duplicate terms remain admitted
    for gap_id in ("CHMO:0001736", "CHMO:0000080", "CHMO:0000073", "CHMO:0000291", "CHMO:0000103", "CHMO:0001806"):
        assert reg.get(gap_id) is not None, gap_id

    expected_top = {
        "FACS": "OBI:0000916",
        "flow cytometry": "OBI:0000916",
        "LC-MS/MS": "OBI:0003930",
        "mass spectrometry": "EFO:0002774",
        "EM": "OBI:0001631",
        "electron microscopy": "OBI:0001631",
        "CLSM": "OBI:0003857",
        "confocal fluorescence microscopy assay": "OBI:0003857",
        "light microscopy assay": "OBI:0003854",
        "fluorescence microscopy": "OBI:0003855",
        "NMR": "OBI:0000623",
        "SAXS": "OBI:0002108",
        "CE-MS": "OBI:0003741",
        "MALDI-IMS": "OBI:0003099",
        "ECL": "OBI:0003780",
        "gas chromatography mass spectrometry": "OBI:0003110",
        "ISS": "EFO:0008989",
        "MSP": "OBI:0001684",
        "SRS": "OBI:0001680",
        "Fisher's exact test": "OBI:0200176",
        "data imputation": "OBI:0200061",
        "PLS-DA": "OBI:0200107",
        "confocal microscopy": "OBI:0003857",
        "surface plasmon resonance": "OBI:0000923",
    }
    for label, want_id in expected_top.items():
        hits = reg.lookup(label, kind="assay")
        assert hits and hits[0]["id"] == want_id, (label, want_id, hits[:3])

    for pref_lbl, want_id in (("confocal microscopy", "OBI:0003857"), ("surface plasmon resonance", "OBI:0000923")):
        assert reg.lookup(pref_lbl)[0]["id"] == want_id
        assert reg.lookup(pref_lbl.title(), kind="assay", limit=1)[0]["id"] == want_id
        assert all(t["type"] == "chemical" for t in reg.lookup(pref_lbl, kind="chemical"))

    confocal_errs = validate_entry_docs(_v04_entry(assay="UNRESOLVED:confocal microscopy"), reg=reg, strict_unresolved=True)
    assert confocal_errs and "'OBI:0003857', 'CHMO:0000103'" in confocal_errs[0], confocal_errs
    assert validate_entry_docs(_v04_entry(assay="UNRESOLVED:surface plasmon resonance"), reg=reg, strict_unresolved=True) == []

    # Kept children of deduplicated CHMO/STATO terms retain re-pointed is_a parents
    sample_children = {"CHMO:0000080", "CHMO:0000073", "CHMO:0000103", "CHMO:0000593", "CHMO:0000580", "CHMO:0000065", "STATO:0000520"}
    children_with_isa: set[str] = set()
    with gzip.open(REPO_ROOT / "registry" / "registry_v1_parents.tsv.gz", "rt", encoding="utf-8") as fh:
        next(fh)
        for line in fh:
            child_id, _parent_id, rel = line.rstrip("\n").split("\t")
            if rel == "is_a" and child_id in sample_children:
                children_with_isa.add(child_id)
    assert children_with_isa == sample_children

    for ok_unresolved in (
        "UNRESOLVED:flow cytometry",
        "UNRESOLVED:mass spectrometry",
        "UNRESOLVED:fluorescence microscopy",
        "UNRESOLVED:electron microscopy",
        "UNRESOLVED:microscopy",
        "UNRESOLVED:nuclear magnetic resonance spectroscopy",
        "UNRESOLVED:secondary ion mass spectrometry",
        "UNRESOLVED:gas chromatography mass spectrometry",
    ):
        assert validate_entry_docs(_v04_entry(assay=ok_unresolved), reg=reg, strict_unresolved=True) == [], ok_unresolved


def test_registry_assay_lookup_ranks_obi_efo_ahead_of_data_transformation_and_chmo_stato(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg_dir = tmp_path / "reg"
    reg_dir.mkdir()

    def _gz_write(rel: str, text: str) -> tuple[str, int]:
        p = reg_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(p, "wt", encoding="utf-8") as fh:
            fh.write(text)
        return hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_size

    terms = [
        {"id": "CHMO:0000001", "type": "assay", "name": "shared method", "source": "chmo", "synonyms": ["SHMETH"]},
        {"id": "STATO:0000001", "type": "assay", "name": "shared method", "source": "stato", "synonyms": ["SHMETH"]},
        {"id": "OBI:0000001", "type": "assay", "name": "shared method", "source": "obi", "synonyms": ["SHMETH"]},
        {"id": "OBI:0003999", "type": "assay", "name": "shared method", "source": "obi", "synonyms": ["SHMETH"]},
        {"id": "CHMO:0000103", "type": "assay", "name": "confocal microscopy", "source": "chmo", "synonyms": []},
        {"id": "OBI:0003857", "type": "assay", "name": "confocal fluorescence microscopy assay", "source": "obi", "synonyms": []},
        {"id": "CHMO:0000624", "type": "assay", "name": "surface plasmon resonance", "source": "chmo", "synonyms": []},
        {"id": "OBI:0000923", "type": "assay", "name": "surface plasmon resonance binding assay", "source": "obi", "synonyms": []},
    ]
    snap_sha, snap_bytes = _gz_write(
        "registry_v1_terms.jsonl.gz",
        "".join(json.dumps(t) + "\n" for t in terms),
    )
    orth_sha, _ = _gz_write("registry_v1_orthologs.tsv.gz", "mouse_gene\thuman_gene\trelation_type\tensembl_homology_type\tmember_type\tis_high_confidence\tgoc_score\twga_coverage\n")
    tax_sha, _ = _gz_write("registry_v1_species_taxa.jsonl.gz", '{"id":"NCBITaxon:9606","type":"taxon","name":"Homo sapiens","rank":"species","source":"test","synonyms":[]}\n')
    par_sha, _ = _gz_write(
        "registry_v1_parents.tsv.gz",
        "child_id\tparent_id\trelation\nOBI:0003999\tOBI:0000070\tis_a\nOBI:0000001\tOBI:0200000\tis_a\n",
    )
    (reg_dir / "curated_synonyms.yaml").write_text("schema_version: '0.1'\nsynonyms: []\n", encoding="utf-8")
    manifest = {
        "snapshot": {"file": "registry_v1_terms.jsonl.gz", "sha256": snap_sha, "bytes": snap_bytes, "terms": len(terms)},
        "orthologs": {"file": "registry_v1_orthologs.tsv.gz", "sha256": orth_sha, "taxon": "NCBITaxon:10090", "source": "test", "release": "1", "relations": 0},
        "species_taxa": {"file": "registry_v1_species_taxa.jsonl.gz", "sha256": tax_sha},
        "parents": {"file": "registry_v1_parents.tsv.gz", "sha256": par_sha, "relations": 2},
    }
    (reg_dir / "registry_v1_sources.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    monkeypatch.setenv("A4B_REGISTRY_INDEX", str(tmp_path / "mini.sqlite"))

    mini = Registry.load(REPO_ROOT, data_dir=reg_dir)
    try:
        assert [t["id"] for t in mini.lookup("shared method", kind="assay")] == [
            "OBI:0003999",
            "OBI:0000001",
            "CHMO:0000001",
            "STATO:0000001",
        ]
        assert [t["id"] for t in mini.lookup("SHMETH", kind="assay")] == [
            "OBI:0003999",
            "OBI:0000001",
            "CHMO:0000001",
            "STATO:0000001",
        ]
        assert [t["id"] for t in mini.primary_name_matches("shared method", {"assay"})] == [
            "OBI:0003999",
            "OBI:0000001",
            "CHMO:0000001",
            "STATO:0000001",
        ]
        from a4b.schema_v02 import _check_assay_value

        errs = _check_assay_value("UNRESOLVED:shared method", "$.experiments[0].assay", mini, strict_unresolved=True)
        assert errs and "('OBI:0003999', 'OBI:0000001', 'CHMO:0000001', 'STATO:0000001')" in errs[0], errs

        assert mini.lookup("confocal microscopy", kind="assay", limit=1)[0]["id"] == "OBI:0003857"
        assert mini.lookup("surface plasmon resonance", kind="assay", limit=1)[0]["id"] == "OBI:0000923"
        cm_errs = _check_assay_value("UNRESOLVED:confocal microscopy", "x", mini, strict_unresolved=True)
        assert cm_errs and "('OBI:0003857', 'CHMO:0000103')" in cm_errs[0], cm_errs
        spr_errs = _check_assay_value("UNRESOLVED:surface plasmon resonance", "x", mini, strict_unresolved=True)
        assert spr_errs and "('OBI:0000923', 'CHMO:0000624')" in spr_errs[0], spr_errs
    finally:
        mini.close()


def _load_builder():
    spec = importlib.util.spec_from_file_location("kan319_build_registry_v1", REPO_ROOT / "scripts" / "build_registry_v1.py")
    builder = importlib.util.module_from_spec(spec)
    sys.modules["kan319_build_registry_v1"] = builder
    spec.loader.exec_module(builder)
    return builder


def test_deduplicate_assay_ontologies_rules_and_parent_repointing() -> None:
    builder = _load_builder()
    excl = builder.Exclusions()
    parsed = {
        "obi": (
            [
                {"id": "OBI:0000070", "type": "assay", "name": "assay", "synonyms": []},
                {"id": "OBI:0000623", "type": "assay", "name": "NMR spectroscopy assay", "synonyms": ["Nuclear magnetic resonance spectroscopy"]},
                {"id": "OBI:0001631", "type": "assay", "name": "electron microscopy imaging assay", "synonyms": ["electron microscopy"]},
                {"id": "OBI:0001680", "type": "assay", "name": "Sos-recruitment assay", "synonyms": ["SRS"]},
                {"id": "OBI:0002108", "type": "assay", "name": "small-angle scattering 3D assay", "synonyms": ["SAXS"]},
                {"id": "OBI:0003097", "type": "assay", "name": "liquid chromatography mass spectrometry assay", "synonyms": []},
                {"id": "OBI:0003110", "type": "assay", "name": "gas chromatography mass spectrometry assay", "synonyms": []},
                {"id": "OBI:0200000", "type": "assay", "name": "data transformation", "synonyms": []},
                {"id": "OBI:0200199", "type": "assay", "name": "gas chromatography mass spectrometry", "synonyms": []},
                {"id": "OBI:0200999", "type": "assay", "name": "kept dt child", "synonyms": []},
            ],
            {},
            {
                "parents": [
                    ("OBI:0200999", "OBI:0200199", "is_a"),
                ],
                "xref_aliases": {"OBI:0003097": ["CHMO:0000524"]},
                "data_transformation_only_ids": {"OBI:0200000", "OBI:0200199", "OBI:0200999"},
            },
        ),
        "efo": (
            [
                {"id": "EFO:0001000", "type": "assay", "name": "baz spectroscopy assay", "synonyms": []},
            ],
            {},
            {"parents": [], "xref_aliases": {}},
        ),
        "chmo": (
            [
                {"id": "CHMO:0000068", "type": "assay", "name": "electron microscopy", "synonyms": []},
                {"id": "CHMO:0000080", "type": "assay", "name": "transmission electron microscopy", "synonyms": []},
                {"id": "CHMO:0000204", "type": "assay", "name": "small-angle X-ray scattering", "synonyms": ["SAXS"]},
                {"id": "CHMO:0000524", "type": "assay", "name": "unrelated xref label", "synonyms": []},
                {"id": "CHMO:0000675", "type": "assay", "name": "stimulated Raman spectroscopy", "synonyms": ["SRS"]},
                {"id": "CHMO:0001806", "type": "assay", "name": "nuclear magnetic resonance method", "synonyms": ["NMR method"]},
                {"id": "CHMO:0009001", "type": "assay", "name": "synonym spectrometry holder", "synonyms": ["baz spectrometry"]},
                {"id": "CHMO:0009002", "type": "assay", "name": "baz spectrometry", "synonyms": []},
                {"id": "CHMO:0009003", "type": "assay", "name": "chain child", "synonyms": []},
                {"id": "CHMO:0009004", "type": "assay", "name": "chain mid", "synonyms": []},
            ],
            {},
            {
                "parents": [
                    ("CHMO:0000080", "CHMO:0000068", "is_a"),
                    ("CHMO:0000080", "OBI:0001631", "is_a"),
                    ("CHMO:0009003", "CHMO:0009004", "is_a"),
                    ("CHMO:0009004", "CHMO:0000068", "is_a"),
                ],
                "xref_aliases": {},
            },
        ),
        "stato": (
            [
                {"id": "STATO:0000901", "type": "assay", "name": "kept stato child", "synonyms": []},
            ],
            {},
            {
                "parents": [("STATO:0000901", "OBI:0200199", "is_a")],
                "xref_aliases": {},
            },
        ),
    }
    parsed["chmo"][0].remove({"id": "CHMO:0009004", "type": "assay", "name": "chain mid", "synonyms": []})
    parsed["chmo"][0].append({"id": "CHMO:0009004", "type": "assay", "name": "baz spectrometry", "synonyms": []})

    builder._deduplicate_assay_ontologies(parsed, excl)

    kept_obi = {t["id"] for t in parsed["obi"][0]}
    kept_chmo = {t["id"] for t in parsed["chmo"][0]}
    assert "OBI:0200199" not in kept_obi
    assert "OBI:0200999" in kept_obi
    assert ("OBI:0200999", "OBI:0003110", "is_a") in parsed["obi"][2]["parents"]

    for dropped in ("CHMO:0000068", "CHMO:0000204", "CHMO:0000524", "CHMO:0009002", "CHMO:0009004"):
        assert dropped not in kept_chmo, dropped
    for kept in ("CHMO:0000080", "CHMO:0000675", "CHMO:0001806", "CHMO:0009001", "CHMO:0009003"):
        assert kept in kept_chmo, kept

    chmo_parents = parsed["chmo"][2]["parents"]
    assert chmo_parents == [
        ("CHMO:0000080", "OBI:0001631", "is_a"),
        ("CHMO:0009003", "EFO:0001000", "is_a"),
    ]
    assert parsed["stato"][2]["parents"] == [("STATO:0000901", "OBI:0003110", "is_a")]


def test_build_invokes_assay_dedup_and_writes_repointed_parents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builder = _load_builder()
    cfg = {
        "species": [
            {
                "key": "human",
                "taxon": "NCBITaxon:9606",
                "scientific_name": "Homo sapiens",
                "ensembl_name": "homo_sapiens",
                "core": True,
                "assembly": "GRCh38",
                "release": "116",
                "provider": "ensembl",
                "gtf": "https://example.org/human.gtf.gz",
            },
            {
                "key": "mouse",
                "taxon": "NCBITaxon:10090",
                "scientific_name": "Mus musculus",
                "ensembl_name": "mus_musculus",
                "core": False,
                "assembly": "GRCm39",
                "release": "116",
                "provider": "ensembl",
                "gtf": "https://example.org/mouse.gtf.gz",
                "orthologs": {
                    "file": "registry_v1_orthologs.tsv.gz",
                    "urls": ["https://example.org/Compara.116.protein_default.homologies.tsv.gz"],
                },
            },
        ],
        "ortholog_reference": "human",
        "taxonomy": {"url": "https://example.org/taxdmp_2026-12-01.zip"},
    }
    sources_dir = tmp_path / "sources"
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    dl_log = {}
    for src in builder.all_sources(cfg):
        p = builder._path(sources_dir, src)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"stub")
        dl_log[src["key"]] = {"retrieved": "2026-12-01"}
    (sources_dir / "downloads.json").write_text(json.dumps(dl_log), encoding="utf-8")

    monkeypatch.setattr(builder, "verify_source", lambda *a, **kw: None)
    monkeypatch.setattr(builder, "load_species_genes", lambda *a, **kw: {})
    monkeypatch.setattr(builder, "mark_ambiguous", lambda *a, **kw: {})
    monkeypatch.setattr(
        builder,
        "parse_taxonomy",
        lambda *a, **kw: (
            [
                {"id": "NCBITaxon:9606", "type": "taxon", "name": "Homo sapiens", "rank": "species", "source": "test", "synonyms": []},
                {"id": "NCBITaxon:10090", "type": "taxon", "name": "Mus musculus", "rank": "species", "source": "test", "synonyms": []},
            ],
            {},
        ),
    )

    def _fake_parse_onto(_path, key, _excl):
        if key == "obi":
            return (
                [{"id": "OBI:0001631", "type": "assay", "name": "electron microscopy imaging assay", "synonyms": ["electron microscopy"]}],
                {"terms": 1},
                {"data_version": "test", "header_licence": [], "parents": [], "xref_aliases": {}, "data_transformation_only_ids": set()},
            )
        if key == "chmo":
            return (
                [
                    {"id": "CHMO:0000068", "type": "assay", "name": "electron microscopy", "synonyms": []},
                    {"id": "CHMO:0000080", "type": "assay", "name": "transmission electron microscopy", "synonyms": []},
                ],
                {"terms": 2},
                {"data_version": "test", "header_licence": [], "parents": [("CHMO:0000080", "CHMO:0000068", "is_a")], "xref_aliases": {}},
            )
        return ([], {"terms": 0}, {"data_version": "test", "header_licence": [], "parents": [], "xref_aliases": {}})

    monkeypatch.setattr(builder, "parse_ontology", _fake_parse_onto)
    monkeypatch.setattr(builder, "parse_compara", lambda *a, **kw: {"mouse": []})

    builder.build(sources_dir, cfg, out_dir)
    with gzip.open(out_dir / "registry_v1_terms.jsonl.gz", "rt", encoding="utf-8") as fh:
        term_ids = {json.loads(line)["id"] for line in fh}
    assert "CHMO:0000068" not in term_ids
    assert {"OBI:0001631", "CHMO:0000080"} <= term_ids
    with gzip.open(out_dir / "registry_v1_parents.tsv.gz", "rt", encoding="utf-8") as fh:
        parent_rows = [tuple(line.rstrip("\n").split("\t")) for line in fh][1:]
    assert ("CHMO:0000080", "OBI:0001631", "is_a") in parent_rows
