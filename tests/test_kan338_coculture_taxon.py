"""KAN-338: co-culture / host-symbiont / host-pathogen participant taxon validation."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.compiler import dataset_ids_seen, normal_claim_rows  # noqa: E402
from a4b.normaliser import context_signature, read_entry  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import (  # noqa: E402
    check_registry_ids,
    unresolved_term_summary,
    validate,
    validate_entry_docs,
)

VALID_ENTRY_DIR = REPO_ROOT / "tests" / "fixtures" / "kan144" / "valid_entry"

COTTON_TAXON = "NCBITaxon:3635"
AM_FUNGUS_TAXON = "NCBITaxon:588596"
MOUSE_TAXON = "NCBITaxon:10090"
RAT_TAXON = "NCBITaxon:10116"
HUMAN_TAXON = "NCBITaxon:9606"
SALMONELLA_TAXON = "NCBITaxon:28901"
RICE_TAXON = "NCBITaxon:39947"
RICE_SPECIES_ALIAS = "NCBITaxon:4530"


@pytest.fixture(scope="module")
def reg(session_reg: Registry) -> Registry:
    return session_reg


def _base_v04_entry(
    *,
    paper_id: str = "PMC13505469",
    taxon: str = COTTON_TAXON,
    co_taxa: list[str] | None = None,
    model_system: str = "plant_whole_organism",
    anatomy: list[dict] | None = None,
    models: list[dict] | None = None,
    variable: dict | None = None,
) -> dict:
    docs = {
        name: yaml.safe_load((VALID_ENTRY_DIR / f"{name}.yaml").read_text(encoding="utf-8"))
        for name in ("paper", "experiments", "claims", "links")
    }
    for doc in docs.values():
        doc["schema_version"] = "0.4"
        doc["paper_id"] = paper_id
    docs["paper"]["pmcid"] = paper_id

    ctx: dict = {
        "context_id": "ctx_main",
        "taxon": taxon,
        "anatomy": anatomy if anatomy is not None else [{"kind": "anatomy", "id": "PO:0009005", "label": "root"}],
        "cell_type": [],
        "model_system": model_system,
        "sex": "not_reported",
        "age_or_stage": "seedling",
    }
    if co_taxa is not None:
        ctx["co_taxa"] = co_taxa
    if models:
        ctx["model_id"] = models[0]["model_id"]

    exp: dict = {
        "experiment_id": "e01",
        "locator": "Figure 1A",
        "assay": "UNRESOLVED:RT-qPCR",
        "design": "controlled_laboratory_experiment",
        "context_id": "ctx_main",
        "reported_n": 6,
        "reported_unit": "plant",
        "data_availability": {"kind": "not_deposited", "accession_or_file": None},
    }
    if variable is not None:
        exp["variable"] = variable

    docs["experiments"]["models"] = models or []
    docs["experiments"]["contexts"] = [ctx]
    docs["experiments"]["experiments"] = [exp]
    docs["claims"]["claims"] = [
        {
            "claim_id": f"{paper_id}.c01",
            "subject": {"kind": "rna", "label": "GhPT1"},
            "predicate": "positively_associated_with",
            "object": {"kind": "rna", "label": "RiPT4", "taxon": AM_FUNGUS_TAXON},
            "direction": "increase",
            "context_id": "ctx_main",
            "claim_type": "qualitative_result",
            "asserted_strength": "associational",
            "author_certainty": "demonstrated",
            "significance": "significant",
            "comparison": {"type": "continuous"},
            "backed_by": ["e01"],
            "rests_on": "both",
            "locator": {
                "section": "Results",
                "figure_or_table": "Figure 1A",
                "quote": "Expression of GhPT1 correlated with fungal RiPT4 in colonized cotton roots.",
            },
        }
    ]
    docs["links"]["links"] = []
    return docs


# ------------------------------------------------------------------ Positive cases


def test_cotton_and_am_fungus_coculture_via_co_taxa_passes_and_preserves_signature(
    reg: Registry, tmp_path: Path
) -> None:
    entry = _base_v04_entry(taxon=COTTON_TAXON, co_taxa=[AM_FUNGUS_TAXON])
    # Both omitted-taxon host gene and explicit-taxon symbiont gene pass even under strict_unresolved.
    assert validate_entry_docs(entry, reg=reg, strict_unresolved=True) == []

    # Explicit host taxon on the cotton gene also passes.
    explicit_host = copy.deepcopy(entry)
    explicit_host["claims"]["claims"][0]["subject"]["taxon"] = COTTON_TAXON
    assert validate_entry_docs(explicit_host, reg=reg, strict_unresolved=True) == []

    # Neither cotton nor AM fungus has a gene table, so unresolved_term_summary does not flag their genes.
    summary = unresolved_term_summary(entry, reg=reg)
    assert all(not t.startswith("rna:") for t in summary["unresolved_terms"]), summary

    # context_signature distinguishes monoculture from co-culture and is order-independent over co_taxa.
    ctx_co = entry["experiments"]["contexts"][0]
    ctx_plain = {k: v for k, v in ctx_co.items() if k != "co_taxa"}
    assert context_signature(ctx_co, None) != context_signature(ctx_plain, None)
    ctx_multi_a = {**ctx_co, "co_taxa": [AM_FUNGUS_TAXON, SALMONELLA_TAXON]}
    ctx_multi_b = {**ctx_co, "co_taxa": [SALMONELLA_TAXON, AM_FUNGUS_TAXON]}
    assert context_signature(ctx_multi_a, None) == context_signature(ctx_multi_b, None)

    # Normalisation & compilation preserve participant taxon cleanly.
    entry_dir = tmp_path / "PMC13505469"
    entry_dir.mkdir()
    for name in ("paper", "experiments", "claims", "links"):
        (entry_dir / f"{name}.yaml").write_text(yaml.safe_dump(entry[name], sort_keys=False), encoding="utf-8")
    norm = read_entry(entry_dir, reg, REPO_ROOT)
    rows = normal_claim_rows(norm, dataset_ids_seen([norm])[norm["paper_id"]])
    assert len(rows) == 1
    assert json.loads(rows[0]["object_json"])["taxon"] == AM_FUNGUS_TAXON


def test_cotton_and_am_fungus_via_experiment_variable_organism_treatment_passes(reg: Registry) -> None:
    entry = _base_v04_entry(
        taxon=COTTON_TAXON,
        variable={
            "action": "treatment",
            "entity": {
                "kind": "organism",
                "id": AM_FUNGUS_TAXON,
                "label": "Rhizophagus irregularis",
            },
            "delivery": {"mode": "in_culture"},
        },
    )
    assert validate_entry_docs(entry, reg=reg, strict_unresolved=True) == []


def test_mouse_macrophage_and_salmonella_coculture_via_co_taxa_and_model_perturbation(reg: Registry) -> None:
    # 1. Via model.perturbations organism treatment + genetic perturbation of pathogen gene in experiment.variable
    model = {
        "model_id": "m_salm",
        "taxon": MOUSE_TAXON,
        "perturbations": [
            {
                "action": "treatment",
                "entity": {
                    "kind": "organism",
                    "id": SALMONELLA_TAXON,
                    "label": "Salmonella enterica",
                },
            }
        ],
        "delivery": {"mode": "in_culture"},
        "models_disease": [],
    }
    entry = _base_v04_entry(
        paper_id="PMC9900001",
        taxon=MOUSE_TAXON,
        model_system="animal_primary_ex_vivo",
        anatomy=[],
        models=[model],
        variable={
            "action": "knockout",
            "entity": {"kind": "gene", "label": "invA", "taxon": SALMONELLA_TAXON},
            "delivery": {"mode": "in_culture"},
        },
    )
    entry["experiments"]["experiments"][0]["reported_unit"] = "independent_culture"
    entry["claims"]["claims"][0].update({
        "subject": {
            "action": "knockout",
            "entity": {"kind": "gene", "label": "invA", "taxon": SALMONELLA_TAXON},
        },
        "predicate": "decreases",
        "object": {"kind": "rna", "id": "ENSMUSG00000002496", "label": "Tsc2"},
        "direction": "decrease",
        "asserted_strength": "causal",
        "comparison": {"type": "two_group", "comparator": {"label": "wild-type Salmonella"}},
    })
    assert validate_entry_docs(entry, reg=reg, strict_unresolved=True) == []

    # Salmonella has no gene table, so unresolved_term_summary does not miscount invA as unresolved mouse gene.
    summary = unresolved_term_summary(entry, reg=reg)
    assert "gene:invA" not in summary["unresolved_terms"], summary

    # Host mouse gene omitting its registry ID is still caught under strict_unresolved=True.
    omitted_host_id = copy.deepcopy(entry)
    del omitted_host_id["claims"]["claims"][0]["object"]["id"]
    errs_host = validate_entry_docs(omitted_host_id, reg=reg, strict_unresolved=True)
    assert any("ENSMUSG00000002496" in e and "omitted id" in e for e in errs_host), errs_host

    # Supplying a mouse gene ID on a Salmonella-tagged gene fails (no gene table for Salmonella).
    bad_pathogen_id = copy.deepcopy(entry)
    bad_pathogen_id["claims"]["claims"][0]["subject"]["entity"]["id"] = "ENSMUSG00000002496"
    errs_bad_id = validate_entry_docs(bad_pathogen_id, reg=reg)
    assert any(SALMONELLA_TAXON in e and "no gene table" in e for e in errs_bad_id), errs_bad_id

    # 2. Via context.co_taxa (without a model)
    co_entry = _base_v04_entry(
        paper_id="PMC9900002",
        taxon=MOUSE_TAXON,
        co_taxa=[SALMONELLA_TAXON],
        model_system="animal_primary_ex_vivo",
        anatomy=[],
    )
    co_entry["experiments"]["experiments"][0]["reported_unit"] = "independent_culture"
    co_entry["claims"]["claims"][0].update({
        "subject": {"kind": "rna", "id": "ENSMUSG00000002496", "label": "Tsc2"},
        "object": {"kind": "protein", "label": "SifA", "taxon": SALMONELLA_TAXON},
    })
    assert validate_entry_docs(co_entry, reg=reg, strict_unresolved=True) == []


def test_two_gene_table_species_coculture_and_alias_canonicalization(reg: Registry) -> None:
    # Mouse + Human co-culture via co_taxa: human gene requires explicit taxon, rejects mismatched IDs.
    entry = _base_v04_entry(
        paper_id="PMC9900003",
        taxon=MOUSE_TAXON,
        co_taxa=[HUMAN_TAXON],
        model_system="animal_primary_ex_vivo",
        anatomy=[],
    )
    entry["experiments"]["experiments"][0]["reported_unit"] = "independent_culture"
    entry["claims"]["claims"][0].update({
        "subject": {"kind": "rna", "id": "ENSMUSG00000002496", "label": "Tsc2"},
        "object": {"kind": "rna", "id": "ENSG00000141510", "label": "TP53", "taxon": HUMAN_TAXON},
    })
    assert validate_entry_docs(entry, reg=reg, strict_unresolved=True) == []

    # Omitting entity.taxon on the human gene fails (defaults to mouse context taxon).
    no_tx = copy.deepcopy(entry)
    del no_tx["claims"]["claims"][0]["object"]["taxon"]
    errs_no_tx = validate_entry_docs(no_tx, reg=reg)
    assert any("ENSG00000141510" in e and HUMAN_TAXON in e and MOUSE_TAXON in e for e in errs_no_tx), errs_no_tx

    # Wrong species ID with valid co_taxa entity.taxon fails against the gene's species.
    wrong_id = copy.deepcopy(entry)
    wrong_id["claims"]["claims"][0]["object"]["id"] = "ENSMUSG00000002496"
    errs_wrong_id = validate_entry_docs(wrong_id, reg=reg)
    assert any("ENSMUSG00000002496" in e and MOUSE_TAXON in e and HUMAN_TAXON in e for e in errs_wrong_id), errs_wrong_id

    # Alias taxon canonicalization: co_taxa uses rice species alias 4530, entity uses canonical 39947 (and vice versa).
    rice_co = _base_v04_entry(
        paper_id="PMC9900004",
        taxon=COTTON_TAXON,
        co_taxa=[RICE_SPECIES_ALIAS],
    )
    rice_co["claims"]["claims"][0]["object"] = {
        "kind": "rna",
        "id": "Os01g0895100",
        "label": "VIPP1",
        "taxon": RICE_TAXON,
    }
    assert validate_entry_docs(rice_co, reg=reg, strict_unresolved=True) == []

    rice_co_rev = copy.deepcopy(rice_co)
    rice_co_rev["experiments"]["contexts"][0]["co_taxa"] = [RICE_TAXON]
    rice_co_rev["claims"]["claims"][0]["object"]["taxon"] = RICE_SPECIES_ALIAS
    assert validate_entry_docs(rice_co_rev, reg=reg, strict_unresolved=True) == []


# ------------------------------------------------------------------ Negative (fail-closed) cases


def test_undeclared_third_species_and_plain_contexts_fail_closed(reg: Registry) -> None:
    # 1. Human gene in pure rat context fails closed (both with id and id-less).
    rat_entry = _base_v04_entry(
        paper_id="PMC9900010",
        taxon=RAT_TAXON,
        model_system="animal_in_vivo",
        anatomy=[],
    )
    rat_entry["experiments"]["experiments"][0]["reported_unit"] = "animal"
    rat_entry["claims"]["claims"][0].update({
        "subject": {"kind": "rna", "label": "Tsc2"},
        "object": {"kind": "gene", "id": "ENSG00000141510", "label": "TP53", "taxon": HUMAN_TAXON},
    })
    errs_rat = validate_entry_docs(rat_entry, reg=reg)
    assert len(errs_rat) == 1
    assert HUMAN_TAXON in errs_rat[0] and RAT_TAXON in errs_rat[0], errs_rat

    rat_idless = copy.deepcopy(rat_entry)
    del rat_idless["claims"]["claims"][0]["object"]["id"]
    errs_rat_idless = validate_entry_docs(rat_idless, reg=reg)
    assert len(errs_rat_idless) == 1
    assert "participant taxon" in errs_rat_idless[0] and HUMAN_TAXON in errs_rat_idless[0], errs_rat_idless

    # 2. Undeclared AM fungus in plain cotton context fails closed.
    plain_cotton = _base_v04_entry(taxon=COTTON_TAXON)
    errs_plain = validate_entry_docs(plain_cotton, reg=reg)
    assert len(errs_plain) == 1
    assert "participant taxon" in errs_plain[0] and AM_FUNGUS_TAXON in errs_plain[0] and COTTON_TAXON in errs_plain[0], errs_plain

    # 3. Undeclared third species (human) inside a cotton + AM fungus co-culture still fails closed,
    #    including when the foreign gene id is not in the registry (reports taxon mismatch, not no-gene-table).
    third_sp = _base_v04_entry(taxon=COTTON_TAXON, co_taxa=[AM_FUNGUS_TAXON])
    third_sp["claims"]["claims"][0]["object"] = {
        "kind": "gene",
        "id": "ENSG00000141510",
        "label": "TP53",
        "taxon": HUMAN_TAXON,
    }
    errs_third = validate_entry_docs(third_sp, reg=reg)
    assert len(errs_third) == 1
    assert "participant taxon" in errs_third[0] and HUMAN_TAXON in errs_third[0] and COTTON_TAXON in errs_third[0], errs_third

    third_unknown = copy.deepcopy(third_sp)
    third_unknown["claims"]["claims"][0]["object"]["id"] = "ENSG00000999999"
    errs_third_unknown = validate_entry_docs(third_unknown, reg=reg)
    assert len(errs_third_unknown) == 1
    assert (
        "participant taxon" in errs_third_unknown[0]
        and HUMAN_TAXON in errs_third_unknown[0]
        and COTTON_TAXON in errs_third_unknown[0]
    ), errs_third_unknown

    # 4. Organism perturbation on ctx_main does NOT leak to a sibling mock context ctx_mock.
    two_ctx = _base_v04_entry(
        taxon=COTTON_TAXON,
        variable={
            "action": "treatment",
            "entity": {"kind": "organism", "id": AM_FUNGUS_TAXON, "label": "Rhizophagus irregularis"},
            "delivery": {"mode": "in_culture"},
        },
    )
    two_ctx["experiments"]["contexts"].append({
        **copy.deepcopy(two_ctx["experiments"]["contexts"][0]),
        "context_id": "ctx_mock",
    })
    two_ctx["experiments"]["experiments"].append({
        **{k: v for k, v in copy.deepcopy(two_ctx["experiments"]["experiments"][0]).items() if k != "variable"},
        "experiment_id": "e02",
        "context_id": "ctx_mock",
    })
    two_ctx["claims"]["claims"].append({
        **copy.deepcopy(two_ctx["claims"]["claims"][0]),
        "claim_id": "PMC13505469.c02",
        "context_id": "ctx_mock",
        "backed_by": ["e02"],
    })
    errs_leak = validate_entry_docs(two_ctx, reg=reg)
    assert len(errs_leak) == 1
    assert "$.claims[1].object.taxon" in errs_leak[0] and AM_FUNGUS_TAXON in errs_leak[0], errs_leak


@pytest.mark.parametrize(
    "bad_co_taxa",
    [
        [],
        "NCBITaxon:588596",
        ["Rhizophagus irregularis"],
        ["NCBITaxon:abc"],
        ["NCBITaxon:588596\n"],
        [588596],
        ["NCBITaxon:588596", "NCBITaxon:588596"],
        ["unknown_from_v0_1"],
    ],
)
def test_malformed_co_taxa_fails_schema_validation(reg: Registry, bad_co_taxa: object) -> None:
    entry = _base_v04_entry(taxon=COTTON_TAXON)
    entry["experiments"]["contexts"][0]["co_taxa"] = bad_co_taxa
    errs = validate_entry_docs(entry, reg=reg)
    assert errs, f"expected validation error for co_taxa={bad_co_taxa!r}"
    assert any("co_taxa" in e for e in errs), errs


def test_co_taxa_registry_checks_nonexistent_and_direct_calls(
    reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Direct check_registry_ids catches malformed co_taxa even if JSON schema is bypassed.
    bad_direct = _base_v04_entry(taxon=COTTON_TAXON)
    bad_direct["experiments"]["contexts"][0]["co_taxa"] = ["fungus"]
    errs_direct = check_registry_ids(bad_direct, reg, "entry")
    assert any("$.contexts[0].co_taxa[0]" in e for e in errs_direct), errs_direct

    # Standalone validate(exp_doc, "experiments", reg=reg) validates co_taxa against taxonomy when loaded.
    monkeypatch.setattr(reg, "taxonomy_loaded", lambda: True)
    bad_ncbi = _base_v04_entry(taxon=COTTON_TAXON, co_taxa=["NCBITaxon:99999999"])
    errs_exp = validate(bad_ncbi["experiments"], "experiments", reg=reg)
    assert any("$.contexts[0].co_taxa[0]" in e and "NCBITaxon:99999999" in e for e in errs_exp), errs_exp
