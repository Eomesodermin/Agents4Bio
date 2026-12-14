"""Tests for cell_line taxon scoping in contexts, models, variables, and claims (KAN-137)."""

from __future__ import annotations

import copy
from pathlib import Path
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import (  # noqa: E402
    _iter_experiment_entities,
    check_registry_ids,
    validate_entry_docs,
)

VALID_ENTRY_DIR = REPO_ROOT / "tests" / "fixtures" / "kan144" / "valid_entry"

HUMAN = "NCBITaxon:9606"
MOUSE = "NCBITaxon:10090"
MOUSE_DOMESTICUS_ALIAS = "NCBITaxon:10092"
PIG = "NCBITaxon:9823"
HAMSTER = "NCBITaxon:10036"
RICE_ALIAS = "NCBITaxon:4530"


@pytest.fixture(scope="module")
def reg(session_reg: Registry) -> Registry:
    return session_reg


def _entry(
    *,
    taxon: str = HUMAN,
    host_taxon: str | None = None,
    cell_line: dict[str, Any] | None = None,
    model_id: str | None = None,
    model_taxon: str | None = None,
    omit_ctx_taxon: bool = False,
) -> dict[str, dict[str, Any]]:
    docs = {
        name: yaml.safe_load((VALID_ENTRY_DIR / f"{name}.yaml").read_text(encoding="utf-8"))
        for name in ("paper", "experiments", "claims", "links")
    }
    for doc in docs.values():
        doc["schema_version"] = "0.4"

    ctx: dict[str, Any] = {
        "context_id": "ctx_cl",
        "anatomy": [],
        "cell_type": [],
        "model_system": "human_cell_line" if taxon == HUMAN and host_taxon is None else "animal_cell_line",
        "sex": "not_reported",
        "age_or_stage": "not_reported",
    }
    if not omit_ctx_taxon:
        ctx["taxon"] = taxon
    if host_taxon is not None:
        ctx["host_taxon"] = host_taxon
    if model_id is not None:
        ctx["model_id"] = model_id
        docs["experiments"]["models"] = [
            {
                "model_id": model_id,
                "taxon": model_taxon or taxon,
                "perturbations": [],
                "delivery": {"mode": "in_culture"},
                "models_disease": [],
            }
        ]
    else:
        docs["experiments"]["models"] = []
    if cell_line is not None:
        ctx["cell_line"] = cell_line

    docs["experiments"]["contexts"] = [ctx]
    docs["experiments"]["experiments"] = [
        {
            "experiment_id": "E1",
            "locator": "Figure 1A",
            "assay": "UNRESOLVED:viability assay",
            "design": "controlled_laboratory_experiment",
            "context_id": "ctx_cl",
            "variable": {
                "action": "treatment",
                "entity": {"kind": "chemical", "id": "CHEBI:9168", "label": "rapamycin"},
                "delivery": {"mode": "in_culture"},
            },
            "reported_n": 3,
            "reported_unit": "independent_culture",
            "data_availability": {"kind": "not_deposited", "accession_or_file": None},
        }
    ]
    docs["claims"]["claims"] = [
        {
            "claim_id": "FIX.c1",
            "subject": {
                "action": "treatment",
                "entity": {"kind": "chemical", "id": "CHEBI:9168", "label": "rapamycin"},
            },
            "predicate": "decreases",
            "object": {"kind": "phenotype", "label": "cell viability"},
            "direction": "decrease",
            "context_id": "ctx_cl",
            "comparison": {"type": "two_group", "comparator": {"label": "vehicle control"}},
            "significance": "significant",
            "claim_type": "qualitative_result",
            "asserted_strength": "causal",
            "author_certainty": "demonstrated",
            "backed_by": ["E1"],
            "rests_on": "text",
            "locator": {
                "section": "Results",
                "figure_or_table": "Figure 1A",
                "quote": "Rapamycin decreased cell viability relative to control.",
            },
        }
    ]
    docs["links"]["links"] = []
    return docs


@pytest.mark.parametrize("label", ["HK2", "HT29", "HOK"])
def test_human_omitted_id_cell_line_ignores_cross_species_primary_names(reg: Registry, label: str) -> None:
    entry = _entry(taxon=HUMAN, cell_line={"kind": "cell_line", "label": label})
    assert validate_entry_docs(entry, reg=reg, strict_unresolved=True) == []


def test_human_omitted_id_hek293t_still_triggers_primary_name_error(reg: Registry) -> None:
    entry = _entry(taxon=HUMAN, cell_line={"kind": "cell_line", "label": "HEK293T"})
    errs = validate_entry_docs(entry, reg=reg, strict_unresolved=True)
    assert len(errs) == 1
    assert "CVCL_0063" in errs[0] and "contexts[0].cell_line" in errs[0], errs


@pytest.mark.parametrize(
    ("label", "expected_cvcl"),
    [
        ("HT29", "CVCL_A8EZ"),
        ("B16", "CVCL_F936"),
    ],
)
def test_mouse_omitted_id_cell_line_matches_mouse_primary_names(
    reg: Registry,
    label: str,
    expected_cvcl: str,
) -> None:
    ctx_entry = _entry(taxon=MOUSE, cell_line={"kind": "cell_line", "label": label})
    errs = validate_entry_docs(ctx_entry, reg=reg, strict_unresolved=True)
    assert len(errs) == 1 and expected_cvcl in errs[0], errs

    # Model perturbations also pass model.taxon for cell_line (e.g. PMC13346636 B16 in mouse).
    pert_entry = _entry(taxon=MOUSE, model_id="m1", model_taxon=MOUSE)
    pert_entry["experiments"]["models"][0]["perturbations"] = [
        {"action": "other", "entity": {"kind": "cell_line", "label": label}}
    ]
    pert_errs = validate_entry_docs(pert_entry, reg=reg, strict_unresolved=True)
    assert len(pert_errs) == 1 and expected_cvcl in pert_errs[0] and "models[0].perturbations[0]" in pert_errs[0], (
        pert_errs
    )


@pytest.mark.parametrize(
    ("bad_id", "label", "expected_taxon"),
    [
        ("CVCL_YE28", "HK2", "NCBITaxon:27689"),
        ("CVCL_A8EZ", "HT29", MOUSE),
    ],
)
def test_human_context_rejects_wrong_species_explicit_cell_line_id(
    reg: Registry,
    bad_id: str,
    label: str,
    expected_taxon: str,
) -> None:
    entry = _entry(taxon=HUMAN, cell_line={"kind": "cell_line", "id": bad_id, "label": label})
    errs = validate_entry_docs(entry, reg=reg, strict_unresolved=True)
    assert len(errs) == 1
    assert bad_id in errs[0] and expected_taxon in errs[0] and HUMAN in errs[0], errs


@pytest.mark.parametrize(
    ("good_id", "label"),
    [
        ("CVCL_0302", "HK-2"),
        ("CVCL_0320", "HT-29"),
    ],
)
def test_human_context_accepts_human_cell_line_ids(reg: Registry, good_id: str, label: str) -> None:
    entry = _entry(taxon=HUMAN, cell_line={"kind": "cell_line", "id": good_id, "label": label})
    assert validate_entry_docs(entry, reg=reg, strict_unresolved=True) == []


def test_host_taxon_allows_graft_and_host_taxa_and_rejects_third_party(reg: Registry) -> None:
    # Xenograft: human SiHa (CVCL_0032) in mouse host (PMC13052040 / PMC13799533)
    xeno = _entry(
        taxon=HUMAN,
        host_taxon=MOUSE,
        cell_line={"kind": "cell_line", "id": "CVCL_0032", "label": "SiHa"},
    )
    assert validate_entry_docs(xeno, reg=reg, strict_unresolved=True) == []

    # Heterologous transfection: pig gene in hamster BHK-21 host (PMC13386991)
    bhk = _entry(
        taxon=PIG,
        host_taxon=HAMSTER,
        cell_line={"kind": "cell_line", "id": "CVCL_1915", "label": "BHK-21"},
    )
    assert validate_entry_docs(bhk, reg=reg, strict_unresolved=True) == []

    # Heterologous transfection: mouse gene in human HepG2 host (PMC13525414)
    hepg2 = _entry(
        taxon=MOUSE,
        host_taxon=HUMAN,
        cell_line={"kind": "cell_line", "id": "CVCL_0027", "label": "HepG2"},
    )
    assert validate_entry_docs(hepg2, reg=reg, strict_unresolved=True) == []

    # Experiment variable and claim cell_line in a host_taxon context also allow graft or host taxon
    xeno_var_and_claim = _entry(taxon=HUMAN, host_taxon=MOUSE)
    xeno_var_and_claim["experiments"]["experiments"][0]["variable"]["entity"] = {
        "kind": "cell_line",
        "id": "CVCL_0032",
        "label": "SiHa",
    }
    xeno_var_and_claim["claims"]["claims"][0]["subject"]["entity"] = {
        "kind": "cell_line",
        "id": "CVCL_0032",
        "label": "SiHa",
    }
    assert validate_entry_docs(xeno_var_and_claim, reg=reg, strict_unresolved=True) == []

    # Explicit third-party fish CVCL_YE28 is rejected in contexts, variables, and claims
    fish_ctx = _entry(
        taxon=HUMAN,
        host_taxon=MOUSE,
        cell_line={"kind": "cell_line", "id": "CVCL_YE28", "label": "HK2"},
    )
    fish_ctx_errs = validate_entry_docs(fish_ctx, reg=reg, strict_unresolved=True)
    assert len(fish_ctx_errs) == 1 and "CVCL_YE28" in fish_ctx_errs[0] and "NCBITaxon:27689" in fish_ctx_errs[0], (
        fish_ctx_errs
    )

    fish_claim = _entry(taxon=HUMAN, host_taxon=MOUSE)
    fish_claim["claims"]["claims"][0]["object"] = {"kind": "cell_line", "id": "CVCL_YE28", "label": "HK2"}
    fish_claim_errs = validate_entry_docs(fish_claim, reg=reg, strict_unresolved=True)
    assert len(fish_claim_errs) == 1 and "CVCL_YE28" in fish_claim_errs[0], fish_claim_errs

    # Omitted-id HK2 in 9606/10090 host_taxon context produces 0 errors (no fish match)
    omitted_hk2 = _entry(taxon=HUMAN, host_taxon=MOUSE, cell_line={"kind": "cell_line", "label": "HK2"})
    assert validate_entry_docs(omitted_hk2, reg=reg, strict_unresolved=True) == []

    # Omitted-id HEK293T in 9606/10090 host_taxon context still catches human CVCL_0063
    omitted_293t = _entry(taxon=HUMAN, host_taxon=MOUSE, cell_line={"kind": "cell_line", "label": "HEK293T"})
    errs_293t = validate_entry_docs(omitted_293t, reg=reg, strict_unresolved=True)
    assert len(errs_293t) == 1 and "CVCL_0063" in errs_293t[0], errs_293t


def test_host_taxon_explicit_cell_line_taxon_rules(reg: Registry) -> None:
    # JSON Schema restricts explicit entity.taxon to gene/rna/protein; check_registry_ids validates cell_line.taxon if supplied.
    ok = _entry(
        taxon=HUMAN,
        host_taxon=MOUSE,
        cell_line={"kind": "cell_line", "id": "CVCL_0032", "label": "SiHa", "taxon": HUMAN},
    )
    schema_errs = validate_entry_docs(ok, reg=reg, strict_unresolved=True)
    assert len(schema_errs) == 1 and "only a gene, RNA or protein carries its own taxon" in schema_errs[0], schema_errs
    assert check_registry_ids(ok, reg, "entry", strict_unresolved=True) == []

    # Explicit cell_line.taxon overrides host_taxon pair: claiming mouse line under taxon=9606 fails
    mismatch = _entry(
        taxon=HUMAN,
        host_taxon=MOUSE,
        cell_line={"kind": "cell_line", "id": "CVCL_A8EZ", "label": "HT29", "taxon": HUMAN},
    )
    mismatch_errs = check_registry_ids(mismatch, reg, "entry", strict_unresolved=True)
    assert len(mismatch_errs) == 1 and "CVCL_A8EZ" in mismatch_errs[0], mismatch_errs

    # Malformed or unknown explicit cell_line.taxon fails loudly
    bad_fmt = _entry(
        taxon=HUMAN,
        host_taxon=MOUSE,
        cell_line={"kind": "cell_line", "id": "CVCL_0032", "label": "SiHa", "taxon": "human"},
    )
    assert any("human" in e for e in check_registry_ids(bad_fmt, reg, "entry", strict_unresolved=True))

    oq_unknown = _entry(taxon=HUMAN, host_taxon=MOUSE)
    oq_unknown["claims"]["claims"][0]["claim_type"] = "open_question"
    oq_unknown["claims"]["claims"][0]["direction"] = "not_stated"
    oq_unknown["claims"]["claims"][0]["object"] = {
        "kind": "cell_line",
        "id": "CVCL_0032",
        "label": "SiHa",
        "taxon": "NCBITaxon:99999999",
    }
    oq_errs = check_registry_ids(oq_unknown, reg, "entry", strict_unresolved=True)
    assert any("NCBITaxon:99999999" in e for e in oq_errs), oq_errs


def test_taxon_aliases_and_model_fallback_resolve_for_cell_line(
    reg: Registry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_get = reg.get

    def _get_with_mouse_alias(term_id: str) -> dict[str, Any] | None:
        if term_id == MOUSE_DOMESTICUS_ALIAS:
            return {
                "id": MOUSE_DOMESTICUS_ALIAS,
                "type": "taxon",
                "name": "Mus musculus domesticus",
                "alias_of": MOUSE,
            }
        return orig_get(term_id)

    monkeypatch.setattr(reg, "get", _get_with_mouse_alias)

    # 1. Alias on ctx.taxon resolves 10092 -> 10090
    ctx_alias = _entry(
        taxon=MOUSE_DOMESTICUS_ALIAS,
        cell_line={"kind": "cell_line", "id": "CVCL_F936", "label": "B16"},
    )
    assert validate_entry_docs(ctx_alias, reg=reg, strict_unresolved=True) == []

    # 2. Alias on models[ctx_mid].taxon fallback (when ctx.taxon absent) resolves 10092 -> 10090
    model_alias = _entry(
        omit_ctx_taxon=True,
        model_id="m_dom",
        model_taxon=MOUSE_DOMESTICUS_ALIAS,
        cell_line={"kind": "cell_line", "id": "CVCL_F936", "label": "B16"},
    )
    assert check_registry_ids(model_alias, reg, "entry", strict_unresolved=True) == []

    omitted_ht29 = _entry(
        omit_ctx_taxon=True,
        model_id="m_dom",
        model_taxon=MOUSE_DOMESTICUS_ALIAS,
        cell_line={"kind": "cell_line", "label": "HT29"},
    )
    ht29_errs = check_registry_ids(omitted_ht29, reg, "entry", strict_unresolved=True)
    assert len(ht29_errs) == 1 and "CVCL_A8EZ" in ht29_errs[0], ht29_errs

    # 3. Alias on ctx.host_taxon resolves 10092 -> 10090
    host_alias = _entry(
        taxon=HUMAN,
        host_taxon=MOUSE_DOMESTICUS_ALIAS,
        cell_line={"kind": "cell_line", "id": "CVCL_F936", "label": "B16"},
    )
    assert validate_entry_docs(host_alias, reg=reg, strict_unresolved=True) == []

    # 4. Real rice alias (4530 -> 39947) in session_reg still rejects human cell line
    rice_bad = _entry(
        taxon=RICE_ALIAS,
        cell_line={"kind": "cell_line", "id": "CVCL_0302", "label": "HK-2"},
    )
    rice_errs = validate_entry_docs(rice_bad, reg=reg, strict_unresolved=True)
    assert len(rice_errs) == 1 and "NCBITaxon:39947" in rice_errs[0], rice_errs


def test_hybrid_unspecified_taxon_cell_line_accepted_in_any_context(reg: Registry) -> None:
    hybrid = reg.get("CVCL_0464")
    assert hybrid is not None and hybrid["type"] == "cell_line" and hybrid.get("taxon") is None

    for ctx_kwargs in (
        {"taxon": HUMAN},
        {"taxon": MOUSE},
        {"taxon": HUMAN, "host_taxon": MOUSE},
    ):
        entry = _entry(
            **ctx_kwargs,
            cell_line={"kind": "cell_line", "id": "CVCL_0464", "label": "NG108-15"},
        )
        assert validate_entry_docs(entry, reg=reg, strict_unresolved=True) == [], ctx_kwargs


def test_iter_tuples_disease_state_and_fail_loud_invalid_context_taxa(reg: Registry) -> None:
    # _iter_experiment_entities keeps yielding 3-tuples, with disease_state yielding None
    entry = _entry(taxon=HUMAN, cell_line={"kind": "cell_line", "id": "CVCL_0302", "label": "HK-2"})
    entry["experiments"]["contexts"][0]["disease_state"] = {
        "kind": "disease",
        "id": "MONDO:0005148",
        "label": "type 2 diabetes mellitus",
    }
    items = list(_iter_experiment_entities(entry["experiments"]))
    assert all(len(item) == 3 for item in items)
    by_field = {tuple(p): dt for p, _, dt in items}
    assert by_field[("contexts", 0, "cell_line")] == HUMAN
    assert by_field[("contexts", 0, "disease_state")] is None
    assert validate_entry_docs(entry, reg=reg, strict_unresolved=True) == []

    # Non-str / empty taxon on context or host_taxon fails loudly instead of disabling taxon filtering
    for bad_val in ("", "   ", 123, "human"):
        bad_ctx = copy.deepcopy(entry)
        bad_ctx["experiments"]["contexts"][0]["taxon"] = bad_val
        errs = check_registry_ids(bad_ctx, reg, "entry", strict_unresolved=True)
        assert any("contexts[0].taxon" in e for e in errs), (bad_val, errs)

    for bad_host in (None, "", 123, "mouse"):
        bad_host_entry = _entry(
            taxon=HUMAN,
            host_taxon=MOUSE,
            cell_line={"kind": "cell_line", "id": "CVCL_YE28", "label": "HK2"},
        )
        bad_host_entry["experiments"]["contexts"][0]["host_taxon"] = bad_host
        errs = check_registry_ids(bad_host_entry, reg, "entry", strict_unresolved=True)
        assert any("contexts[0].host_taxon" in e for e in errs), (bad_host, errs)
        assert any("CVCL_YE28" in e for e in errs), (bad_host, errs)
