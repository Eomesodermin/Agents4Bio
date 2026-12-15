"""KAN-341: Registry Intake Batch 3 (#1115 S. pombe, #1113 GO molecular_function, #1030 milnacipran/levomilnacipran, #1021 K-NAA)."""

from __future__ import annotations

import copy
import gzip
import importlib.util
from pathlib import Path
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b._cli.lookup import _resolve_lookup_filter  # noqa: E402
from a4b.compiler import SET_TYPES  # noqa: E402
from a4b.registry import EXACT_SYNONYM, Registry  # noqa: E402
from a4b.schema_v02 import _KIND_BY_REGISTRY_TYPE, REGISTRY_TYPE_BY_KIND, validate_entry_docs  # noqa: E402
from a4b.server.node_ids import is_valid_node_id  # noqa: E402
from a4b.term_proposals import TermProposalError, validate_candidate_curie  # noqa: E402

POMBE_TAXON = "NCBITaxon:4896"
POMBE_STRAIN_TAXON = "NCBITaxon:284812"


@pytest.fixture(scope="module")
def reg(session_reg: Registry) -> Registry:
    return session_reg


def _v04_entry(
    *,
    taxon: str = "NCBITaxon:9606",
    model_system: str = "human_cell_line",
    chem_entity: dict | None = None,
    claim_obj: dict | None = None,
    predicate: str = "decreases",
    direction: str = "decrease",
) -> dict:
    chem = chem_entity or {"kind": "chemical", "id": "CHEBI:9168", "label": "rapamycin"}
    obj = claim_obj or {"kind": "measured_outcome", "id": "EFO:0004338", "label": "body weight"}
    return {
        "paper": {
            "schema_version": "0.4",
            "registry_version": "2026.12.ensembl-verified-v0.2",
            "paper_id": "PMC_FIXTURE_KAN341",
            "kind": "research",
            "pmcid": "PMC_FIXTURE_KAN341",
            "title": "Fixture entry for KAN-341 registry intake batch 3",
            "year": 2026,
            "journal": None,
            "access_status": "open_access_reuse",
            "license": "CC-BY-4.0",
            "retracted": False,
            "provenance": {"contributor": "kan341_fixture", "agent": "a4b", "model": "none"},
        },
        "experiments": {
            "schema_version": "0.4",
            "paper_id": "PMC_FIXTURE_KAN341",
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
                    "experiment_id": "K341.e01",
                    "locator": "Figure 1A",
                    "assay": "UNRESOLVED:fixture assay",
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
            "paper_id": "PMC_FIXTURE_KAN341",
            "claims": [
                {
                    "claim_id": "PMC_FIXTURE_KAN341.c01",
                    "subject": {"action": "treatment", "entity": copy.deepcopy(chem)},
                    "predicate": predicate,
                    "object": copy.deepcopy(obj),
                    "direction": direction,
                    "context_id": "ctx1",
                    "comparison": {"type": "two_group", "comparator": {"label": "vehicle control"}},
                    "significance": "significant",
                    "claim_type": "quantitative_result",
                    "asserted_strength": "causal",
                    "author_certainty": "demonstrated",
                    "backed_by": ["K341.e01"],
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


def test_pombe_genes_strain_alias_and_orthologs(reg: Registry) -> None:
    assert reg.has_gene_table(POMBE_TAXON)
    assert not reg.has_gene_table(POMBE_STRAIN_TAXON)
    alias_rec = reg.get(POMBE_STRAIN_TAXON)
    assert alias_rec is not None and alias_rec.get("alias_of") == POMBE_TAXON

    expected_genes = {
        "alx1": "SPAC2G11.05c",
        "cmp7": "SPBC1604.18c",
        "pcp1": "SPAC6G9.06c",
        "atb2": "SPBC800.05c",
        "fta3": "SPBP8B7.12c",
        "byr4": "SPAC222.10c",
        "cdc16": "SPAC6F6.08c",
        "cdc7": "SPBC21.06c",
        "cdc11": "SPCC1739.11c",
        "spg1": "SPAC1565.06c",
        "sad1": "SPBC12D12.01",
        "cdc2": "SPBC11B10.09",
        "wee1": "SPCC18B5.03",
        "tor2": "SPBC216.07c",
    }
    for symbol, gid in expected_genes.items():
        hits = reg.lookup(symbol, kind="gene", taxon=POMBE_TAXON)
        assert hits and hits[0]["id"] == gid, (symbol, hits[:3])
        assert hits[0]["taxon"] == POMBE_TAXON
        rec = reg.get(gid)
        assert rec is not None and rec["type"] == "gene" and rec["taxon"] == POMBE_TAXON
        assert validate_candidate_curie(gid, "gene", reg=reg) == gid
        assert validate_candidate_curie(gid, "gene") == gid
        assert is_valid_node_id(f"gene:{gid}")

    for bad_sp in ("SPfoo", "SPAC123", "SP."):
        with pytest.raises(TermProposalError):
            validate_candidate_curie(bad_sp, "gene")

    # Strain alias NCBITaxon:284812 resolves to NCBITaxon:4896 genes with notice
    strain_hits = reg.lookup("alx1", kind="gene", taxon=POMBE_STRAIN_TAXON)
    assert strain_hits and strain_hits[0]["id"] == "SPAC2G11.05c"
    assert strain_hits.notices and "NCBITaxon:284812" in strain_hits.notices[0]

    # Pan Compara orthologs link S. pombe genes to human reference genes
    tor2_orths = reg.orthologs_of("SPBC216.07c")
    assert any(
        r["target"] == "ENSG00000198793"
        and r["source"] == "Ensembl Genomes Pan Compara"
        and r["is_high_confidence"] is True
        for r in tor2_orths
    )
    cdc2_orths = reg.orthologs_of("SPBC11B10.09")
    assert any(r["target"] == "ENSG00000250506" and r["source"] == "Ensembl Genomes Pan Compara" for r in cdc2_orths)

    # Both species taxon and strain alias validate v0.4 entries strictly
    for tx in (POMBE_TAXON, POMBE_STRAIN_TAXON):
        entry = _v04_entry(
            taxon=tx,
            model_system="microbial_culture",
            claim_obj={"kind": "gene", "id": "SPAC2G11.05c", "label": "alx1"},
        )
        assert validate_entry_docs(entry, reg=reg, strict_unresolved=True) == []

    manifest = yaml.safe_load((REPO_ROOT / "registry" / "registry_v1_sources.yaml").read_text(encoding="utf-8"))
    by_key = {s["key"]: s for s in manifest["sources"]}
    for key in (
        "ensembl_gtf_fission_yeast",
        "ensembl_uniprot_fission_yeast",
        "ncbi_gene_info_fission_yeast",
        "compara_protein_fission_yeast",
    ):
        assert "PomBase" in by_key[key]["licence_note"]
        assert "CC BY 4.0" in by_key[key]["licence_note"]
        assert len(by_key[key]["sha256"]) == 64

    lic_doc = (REPO_ROOT / "LICENSE-DATA.md").read_text(encoding="utf-8")
    assert "Schizosaccharomyces pombe" in lic_doc and "PomBase" in lic_doc


def test_go_molecular_function_admitted_with_goa_and_schema_support(reg: Registry) -> None:
    assert "molecular_function" in REGISTRY_TYPE_BY_KIND["pathway_or_process"]
    assert "molecular_function" in REGISTRY_TYPE_BY_KIND["measured_outcome"]
    assert "molecular_function" not in REGISTRY_TYPE_BY_KIND["cellular_component"]
    assert "molecular_function" not in REGISTRY_TYPE_BY_KIND["complex"]
    assert _KIND_BY_REGISTRY_TYPE["molecular_function"] == "pathway_or_process"
    assert "molecular_function" in SET_TYPES

    pb = reg.get("GO:0005515")
    assert pb is not None and pb["type"] == "molecular_function" and pb["name"] == "protein binding"
    assert is_valid_node_id("measured_outcome:GO:0005515 of ENSG00000165699")

    rec = reg.get("GO:0005085")
    assert rec is not None and rec["type"] == "molecular_function"
    assert rec["name"] == "guanyl-nucleotide exchange factor activity"
    assert rec["licence"] == "CC BY 4.0" and rec["licence_layer"] == "open_core"

    # Obsolete GO:0005086 must remain excluded from registry
    assert reg.get("GO:0005086") is None

    hits_mf = reg.lookup("guanyl-nucleotide exchange factor activity", kind="molecular_function")
    assert hits_mf and hits_mf[0]["id"] == "GO:0005085"
    hits = reg.lookup(
        "guanyl-nucleotide exchange factor activity",
        kind={"pathway_or_process", "molecular_function"},
    )
    assert hits and hits[0]["id"] == "GO:0005085"
    valid_kinds_list = reg.term_types()
    valid_kinds = set(valid_kinds_list)
    assert "molecular_function" in _resolve_lookup_filter("pathway_or_process", None, valid_kinds, valid_kinds_list)
    assert "molecular_function" in _resolve_lookup_filter("measured_outcome", None, valid_kinds, valid_kinds_list)
    assert is_valid_node_id("pathway_or_process:GO:0005085")
    assert validate_candidate_curie("GO:0005085", "pathway_or_process", reg=reg) == "GO:0005085"

    members = reg.members_of("GO:0005085")
    assert len(members) > 100
    assert all(m["set_id"] == "GO:0005085" and m["source"] == "goa_human" for m in members)

    # Validates under both pathway_or_process and measured_outcome without a new participant_kind
    for kind in ("pathway_or_process", "measured_outcome"):
        entry = _v04_entry(
            claim_obj={"kind": kind, "id": "GO:0005085", "label": "guanyl-nucleotide exchange factor activity"},
        )
        assert validate_entry_docs(entry, reg=reg, strict_unresolved=True) == []

    # Enriched_in with molecular_function GO ID as pathway_or_process object validates cleanly
    enriched_entry = _v04_entry(
        predicate="enriched_in",
        direction="present",
        claim_obj={"kind": "pathway_or_process", "id": "GO:0005085", "label": "guanyl-nucleotide exchange factor activity"},
    )
    enriched_entry["claims"]["claims"][0]["subject"] = {
        "kind": "gene_set",
        "label": "upregulated genes",
        "defined_as": "genes upregulated after treatment",
    }
    enriched_entry["claims"]["claims"][0]["asserted_strength"] = "associational"
    assert validate_entry_docs(enriched_entry, reg=reg, strict_unresolved=True) == []

    # Obsolete GO blocklist on pathway_or_process stays enforced
    bad_obs = _v04_entry(claim_obj={"kind": "pathway_or_process", "id": "GO:0007568", "label": "aging"})
    errs_obs = validate_entry_docs(bad_obs, reg=reg)
    assert errs_obs and "GO:0007568" in errs_obs[0]

    # Non-MF kinds reject MF terms, and strict mode catches omitted MF IDs via _KIND_BY_REGISTRY_TYPE
    for bad_kind in ("cellular_component", "complex"):
        errs_kind = validate_entry_docs(
            _v04_entry(claim_obj={"kind": bad_kind, "id": "GO:0005515", "label": "protein binding"}),
            reg=reg,
        )
        assert errs_kind and "molecular_function" in errs_kind[0]
    for strict_kind in ("pathway_or_process", "measured_outcome", "other"):
        obj = {"kind": strict_kind, "label": "guanyl-nucleotide exchange factor activity"}
        if strict_kind == "other":
            obj["description"] = "test enzyme activity"
        errs_omitted = validate_entry_docs(
            _v04_entry(claim_obj=obj),
            reg=reg,
            strict_unresolved=True,
        )
        assert errs_omitted and "GO:0005085" in errs_omitted[0], (strict_kind, errs_omitted)

    # Molecular_function sits in tier 1 behind tier-0 ontology terms in SQL and Python lookup ranking
    assert reg.get("GO:0004784")["type"] == "molecular_function"
    assert reg.get("MONDO:0008428")["type"] == "disease"
    assert reg._db_rank(EXACT_SYNONYM, "sod", None, 1, ("disease", "molecular_function"))[0][0] == "MONDO:0008428"
    sod_ids = [h["id"] for h in reg.lookup("sod", kind=("disease", "molecular_function"), limit=5)]
    assert sod_ids.index("MONDO:0008428") < sod_ids.index("GO:0004784")


def test_chebi_milnacipran_levomilnacipran_admitted_and_knaa_stays_idless(reg: Registry) -> None:
    # #1030: milnacipran (CHEBI:135005) and levomilnacipran (CHEBI:136040)
    mil = reg.get("CHEBI:135005")
    assert mil is not None and mil["type"] == "chemical" and mil["name"] == "milnacipran"
    assert reg.lookup("milnacipran", kind="chemical")[0]["id"] == "CHEBI:135005"
    assert validate_candidate_curie("CHEBI:135005", "chemical", reg=reg) == "CHEBI:135005"
    assert is_valid_node_id("chemical:CHEBI:135005")
    assert validate_entry_docs(
        _v04_entry(chem_entity={"kind": "chemical", "id": "CHEBI:135005", "label": "milnacipran"}),
        reg=reg,
        strict_unresolved=True,
    ) == []

    levo = reg.get("CHEBI:136040")
    assert levo is not None and levo["type"] == "chemical" and levo["name"] == "levomilnacipran"
    assert reg.lookup("levomilnacipran", kind="chemical")[0]["id"] == "CHEBI:136040"
    assert validate_candidate_curie("CHEBI:136040", "chemical", reg=reg) == "CHEBI:136040"
    assert is_valid_node_id("chemical:CHEBI:136040")
    assert validate_entry_docs(
        _v04_entry(chem_entity={"kind": "chemical", "id": "CHEBI:136040", "label": "levomilnacipran"}),
        reg=reg,
        strict_unresolved=True,
    ) == []

    # Non-existent IUPHAR xref CHEBI:264035, HCl salts, and opposite enantiomer remain absent
    for excluded_id in ("CHEBI:264035", "CHEBI:31854", "CHEBI:751596", "CHEBI:94468"):
        assert reg.get(excluded_id) is None, excluded_id

    # #1021: potassium 1-naphthaleneacetate has no exact open term; anion/acid are distinct
    assert reg.lookup("potassium 1-naphthaleneacetate", kind="chemical") == []
    assert reg.get("CHEBI:156230")["name"] == "1-naphthaleneacetate"
    assert reg.get("CHEBI:32918")["name"] == "1-naphthaleneacetic acid"
    knaa_entry = _v04_entry(chem_entity={"kind": "chemical", "label": "potassium 1-naphthaleneacetate"})
    assert validate_entry_docs(knaa_entry, reg=reg, strict_unresolved=True) == []


def test_builder_fail_loud_for_chebi_and_goa_f_aspect(tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location("kan341_build_registry_v1", REPO_ROOT / "scripts" / "build_registry_v1.py")
    builder = importlib.util.module_from_spec(spec)
    sys.modules["kan341_build_registry_v1"] = builder
    spec.loader.exec_module(builder)

    bad_chebi = tmp_path / "chebi_missing.obo"
    bad_chebi.write_text(
        "format-version: 1.2\ndata-version: test\n\n"
        "[Term]\nid: CHEBI:5298\nname: genipin\nsubset: 2:STAR\n"
        "[Term]\nid: CHEBI:95010\nname: VER155008\nsubset: 2:STAR\n"
        "[Term]\nid: CHEBI:135005\nname: milnacipran\nsubset: 2:STAR\n",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="CHEBI:136040"):
        builder.parse_ontology(bad_chebi, "chebi", builder.Exclusions())

    bad_chebi_135005 = tmp_path / "chebi_missing_135005.obo"
    bad_chebi_135005.write_text(
        "format-version: 1.2\ndata-version: test\n\n"
        "[Term]\nid: CHEBI:5298\nname: genipin\nsubset: 2:STAR\n"
        "[Term]\nid: CHEBI:95010\nname: VER155008\nsubset: 2:STAR\n"
        "[Term]\nid: CHEBI:136040\nname: levomilnacipran\nsubset: 2:STAR\n",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="CHEBI:135005"):
        builder.parse_ontology(bad_chebi_135005, "chebi", builder.Exclusions())

    good_chebi = tmp_path / "chebi_vetted.obo"
    good_chebi.write_text(
        "format-version: 1.2\ndata-version: test\n\n"
        "[Term]\nid: CHEBI:5298\nname: genipin\nsubset: 2:STAR\n"
        "[Term]\nid: CHEBI:95010\nname: VER155008\nsubset: 2:STAR\n"
        "[Term]\nid: CHEBI:135005\nname: milnacipran\nsubset: 2:STAR\n"
        "[Term]\nid: CHEBI:136040\nname: levomilnacipran\nsubset: 2:STAR\n",
        encoding="utf-8",
    )
    parsed_chebi, _, _ = builder.parse_ontology(good_chebi, "chebi", builder.Exclusions())
    parsed_chebi_ids = {t["id"] for t in parsed_chebi}
    assert {"CHEBI:135005", "CHEBI:136040"} <= parsed_chebi_ids

    # parse_go_and_goa keeps molecular_function terms and F-aspect GOA links
    raw = tmp_path / "raw"
    raw.mkdir()
    (raw / "go-basic.obo").write_text(
        "format-version: 1.2\ndata-version: test\n\n"
        "[Term]\nid: GO:0005085\nname: guanyl-nucleotide exchange factor activity\nnamespace: molecular_function\n",
        encoding="utf-8",
    )
    with gzip.open(raw / "goa_human.gaf.gz", "wt", encoding="utf-8") as f:
        f.write("!gaf-version: 2.2\n")
        f.write("UniProtKB\tP12345\tTEST\tenables\tGO:0005085\tREF:1\tIDA\t\tF\tTest\tTEST\tprotein\ttaxon:9606\t20260101\tUniProt\t\n")
        f.write("UniProtKB\tP12345\tTEST\tenables\tGO:0005085\tREF:2\tIDA\t\tX\tTest\tTEST\tprotein\ttaxon:9606\t20260101\tUniProt\t\n")

    class _StubResolver:
        def by_uniprot(self, acc: str) -> list[str]:
            return ["ENSG00000000001"] if acc == "P12345" else []

    by_key = {
        "go": {"key": "go", "url": "https://example.invalid/go-basic.obo"},
        "goa_human": {"key": "goa_human", "url": "https://example.invalid/goa_human.gaf.gz"},
    }
    meta = {"go": {}, "goa_human": {}}
    go_terms, go_mems, _ = builder.parse_go_and_goa(
        tmp_path,
        {"licence": "CC BY 4.0", "licence_layer": "open_core", "release": "test"},
        {"key": "goa_human", "licence": "CC BY 4.0", "licence_layer": "open_core", "release": "test"},
        by_key,
        _StubResolver(),
        builder.Exclusions(),
        meta,
    )
    assert len(go_terms) == 1 and go_terms[0]["type"] == "molecular_function"
    assert go_mems == [["GO:0005085", "ENSG00000000001", "annotated_gene", "", "goa_human", "test", "CC BY 4.0", "open_core"]]
    assert meta["goa_human"]["counts"]["dropped_aspect_X"] == 1
