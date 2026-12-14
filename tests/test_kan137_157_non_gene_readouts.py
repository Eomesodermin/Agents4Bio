"""Tests for KAN-137 (non-gene readouts & modified protein forms) and KAN-157 (OBA/EFO measured outcomes)."""

from __future__ import annotations

import gzip
import importlib.util
import json
from pathlib import Path
import sys
from typing import Any

import pytest
import yaml

from a4b import site
from a4b.claim_identity import blind_pass_finding_key, claim_end, claim_thing
from a4b.cli import main as cli_main
from a4b.normaliser import term_of
from a4b.registry import Registry
from a4b.schema_v02 import (
    CLAIM_OPTIONAL_ID_KINDS,
    REGISTRY_TYPE_BY_KIND,
    entry_marks,
    id_pattern,
    validate_entry,
    validate_entry_docs,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def repo_reg() -> Registry:
    return Registry.load(REPO_ROOT)


def _v04_entry(
    subject: dict[str, Any] | None = None,
    obj: dict[str, Any] | None = None,
    *,
    taxon: str = "NCBITaxon:9606",
    context_extra: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    ctx: dict[str, Any] = {
        "context_id": "ctx_fixture",
        "taxon": taxon,
        "anatomy": [],
        "cell_type": [],
        "model_system": "human_cell_line" if taxon == "NCBITaxon:9606" else "plant_whole_organism",
        "sex": "not_reported",
        "age_or_stage": "not_reported",
    }
    if context_extra:
        ctx.update(context_extra)
    subj = subject or {
        "action": "treatment",
        "entity": {"kind": "chemical", "id": "CHEBI:9168", "label": "rapamycin"},
    }
    target_obj = obj or {
        "kind": "measured_outcome",
        "id": "EFO:0004338",
        "label": "body weight",
    }
    return {
        "paper": {
            "schema_version": "0.4",
            "registry_version": "2026.12.ensembl-verified-v0.2",
            "paper_id": "PMC_FIXTURE_KAN137_157",
            "kind": "research",
            "pmcid": "PMC_FIXTURE_KAN137_157",
            "title": "Fixture entry for KAN-137 and KAN-157 validation",
            "year": 2026,
            "journal": None,
            "access_status": "open_access_reuse",
            "license": "CC-BY-4.0",
            "retracted": False,
            "provenance": {"contributor": "kan137_fixture", "agent": "a4b", "model": "none"},
        },
        "experiments": {
            "schema_version": "0.4",
            "paper_id": "PMC_FIXTURE_KAN137_157",
            "models": [],
            "contexts": [ctx],
            "experiments": [
                {
                    "experiment_id": "K137.e01",
                    "locator": "Figure 1",
                    "assay": "UNRESOLVED:fixture assay",
                    "design": "controlled_laboratory_experiment",
                    "context_id": "ctx_fixture",
                    "variable": {
                        "action": "treatment",
                        "entity": {"kind": "chemical", "id": "CHEBI:9168", "label": "rapamycin"},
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
            "paper_id": "PMC_FIXTURE_KAN137_157",
            "claims": [
                {
                    "claim_id": "PMC_FIXTURE_KAN137_157.c01",
                    "subject": subj,
                    "predicate": "decreases",
                    "object": target_obj,
                    "direction": "decrease",
                    "context_id": "ctx_fixture",
                    "comparison": {"type": "two_group", "comparator": {"label": "vehicle control"}},
                    "significance": "significant",
                    "claim_type": "quantitative_result",
                    "asserted_strength": "causal",
                    "author_certainty": "demonstrated",
                    "backed_by": ["K137.e01"],
                    "rests_on": "text",
                    "locator": {
                        "section": "Results",
                        "figure_or_table": "Figure 1A",
                        "quote": "Rapamycin decreased the measured readout compared to vehicle.",
                    },
                }
            ],
        },
    }


def test_protein_accepts_family_complex_and_lipidation_form(repo_reg: Registry) -> None:
    assert {"gene", "protein_family", "complex"} <= REGISTRY_TYPE_BY_KIND["protein"]

    schema = json.loads((REPO_ROOT / "schema/v0.4/claims.schema.json").read_text(encoding="utf-8"))
    mod_enum = schema["$defs"]["modification_type"]["enum"]
    assert "lipidation" in mod_enum

    # phospho-4E-BP resolves cleanly to FPLX:EIF4EBP + phosphorylation form without bare gene guesswork
    e_4ebp = _v04_entry(
        obj={
            "kind": "protein",
            "id": "FPLX:EIF4EBP",
            "label": "p4E-BP",
            "form": {"modifications": [{"type": "phosphorylation"}]},
        }
    )
    assert validate_entry_docs(e_4ebp, reg=repo_reg) == []

    # LC3-II resolves cleanly to FPLX:MAP1LC3 + lipidation form
    e_lc3 = _v04_entry(
        obj={
            "kind": "protein",
            "id": "FPLX:MAP1LC3",
            "label": "LC3-II",
            "form": {"modifications": [{"type": "lipidation"}]},
        }
    )
    assert validate_entry_docs(e_lc3, reg=repo_reg) == []

    # Complex Portal complex ID is valid on kind 'protein'
    e_cpx = _v04_entry(
        obj={
            "kind": "protein",
            "id": "CPX-503",
            "label": "mTORC1",
        }
    )
    assert validate_entry_docs(e_cpx, reg=repo_reg) == []

    # Taxon-less protein_family on a species without a gene table passes without gene-table failure
    e_no_table = _v04_entry(
        taxon="NCBITaxon:4081",
        obj={"kind": "protein", "id": "FPLX:EIF4EBP", "label": "4E-BP"},
    )
    assert validate_entry_docs(e_no_table, reg=repo_reg) == []

    # Wrong types are still refused on protein
    for bad_id in ("OBA:2060173", "MONDO:0005148"):
        e_bad_pfx = _v04_entry(obj={"kind": "protein", "id": bad_id, "label": "bad"})
        assert validate_entry_docs(e_bad_pfx, reg=repo_reg), bad_id

    e_bad_cc = _v04_entry(obj={"kind": "protein", "id": "GO:0005634", "label": "nucleus"})
    errs_cc = validate_entry_docs(e_bad_cc, reg=repo_reg)
    assert errs_cc and "has registry type 'cellular_component'" in errs_cc[0], errs_cc

    # PTM quality mark fires on lipidation/lipidated phrasing without form
    e_unmarked = _v04_entry(obj={"kind": "protein", "id": "FPLX:MAP1LC3", "label": "lipidated LC3"})
    marks = entry_marks(e_unmarked, REPO_ROOT, reg=repo_reg)
    assert any(mark_kind == "label_modification_without_form" for _, mark_kind, _ in marks), marks


def test_unlocked_ids_complex_cell_line_cc_pathway_and_idless_kinds(repo_reg: Registry) -> None:
    for kind in ("complex", "cell_line", "cellular_component", "pathway_or_process", "measured_outcome"):
        assert kind in CLAIM_OPTIONAL_ID_KINDS

    valid_cases = [
        {"kind": "complex", "id": "FPLX:mTORC1", "label": "mTORC1"},
        {"kind": "complex", "id": "CPX-503", "label": "mTORC1 complex"},
        {"kind": "cellular_component", "id": "GO:0005634", "label": "nucleus"},
        {"kind": "pathway_or_process", "id": "GO:0006915", "label": "apoptotic process"},
        {"kind": "pathway_or_process", "id": "R-HSA-165159", "label": "MTOR signalling"},
        {"kind": "cell_line", "id": "CVCL_0030", "label": "HeLa"},
    ]
    for obj in valid_cases:
        errs = validate_entry_docs(_v04_entry(obj=obj), reg=repo_reg)
        assert errs == [], (obj, errs)

    # Context cell_line accepts CVCL_* IDs too
    e_ctx_cl = _v04_entry(context_extra={"cell_line": {"kind": "cell_line", "id": "CVCL_0030", "label": "HeLa"}})
    assert validate_entry_docs(e_ctx_cl, reg=repo_reg) == []

    # Kinds with no identifier source still refuse ids
    for idless_kind in ("variant", "exposure", "other"):
        obj = {"kind": idless_kind, "id": "X:1", "label": "test"}
        if idless_kind == "other":
            obj["description"] = "test description"
        errs = validate_entry_docs(_v04_entry(obj=obj), reg=repo_reg)
        assert any("no identifier source" in e for e in errs), (idless_kind, errs)


def test_oba_and_efo_traits_open_core_checksums_and_no_hpo(repo_reg: Registry) -> None:
    assert "trait" in repo_reg.term_types()

    src_doc = yaml.safe_load((REPO_ROOT / "registry/registry_v1_sources.yaml").read_text(encoding="utf-8"))
    by_key = {entry["key"]: entry for entry in src_doc["sources"] if isinstance(entry, dict) and "key" in entry}

    assert "oba" in by_key and "efo_traits" in by_key
    oba_src = by_key["oba"]
    efo_src = by_key["efo_traits"]
    assert oba_src["licence"] == "CC0 1.0"
    assert oba_src["licence_layer"] == "open_core"
    assert len(oba_src["sha256"]) == 64
    assert oba_src["counts"]["terms"] == 25364

    assert efo_src["licence"] == "Apache 2.0"
    assert efo_src["licence_layer"] == "open_core"
    assert len(efo_src["sha256"]) == 64
    assert efo_src["counts"]["terms"] == 7833
    assert efo_src["counts"]["kept_measurement"] == 7571
    assert efo_src["counts"]["kept_phenotype"] == 262

    # All sources and set terms are open_core; no HPO anywhere
    for entry in src_doc["sources"]:
        assert entry.get("licence_layer") == "open_core", entry
        assert "hp.obo" not in str(entry.get("file", "")).lower()

    assert src_doc["set_terms"]["terms_by_licence_layer"] == {"open_core": src_doc["set_terms"]["terms"]}

    with gzip.open(REPO_ROOT / "registry/registry_v1_sets.jsonl.gz", "rt", encoding="utf-8") as fh:
        hp_ids = [json.loads(line)["id"] for line in fh if json.loads(line)["id"].startswith("HP:")]
    assert hp_ids == []

    # Verify OBA (standard and VT*), EFO direct, and EFO measurement-stripped synonymous hits
    assert repo_reg.get("OBA:VT0001259")["type"] == "trait"
    assert repo_reg.get("OBA:2060173")["type"] == "trait"
    assert repo_reg.get("EFO:0004338")["type"] == "trait"
    iop_hits = repo_reg.lookup("intraocular pressure", limit=5, kind="trait")
    assert any(h["id"] == "EFO:0004695" for h in iop_hits), iop_hits

    # Verify EFO assay (OBI:0000070 descendant) and EFO disease are excluded from trait type
    assert repo_reg.exists("EFO:0004338", expected_types={"trait"})
    assert not repo_reg.exists("OBI:0000854", expected_types={"trait"})
    assert not repo_reg.exists("MONDO:0005148", expected_types={"trait"})
    # EFO -> OBA cross-ontology parent edges preserved in registry_v1_parents.tsv.gz
    parents = repo_reg.parents_of("EFO:0004345")
    assert any(p["id"] == "OBA:2060173" for p in parents), parents


def test_measured_outcome_validation_and_exclusions(repo_reg: Registry) -> None:
    assert REGISTRY_TYPE_BY_KIND["measured_outcome"] >= {"trait", "phenotype", "pathway_or_process"}

    # Bare and qualified measured_outcomes resolve to OBA (incl. VT), EFO, MP, and GO_BP
    for mo_id, lbl in (
        ("EFO:0004338", "body weight"),
        ("OBA:VT0001259", "body mass"),
        ("OBA:2060173", "eye amount"),
        ("MP:0001262", "decreased body weight"),
        ("GO:0006915", "apoptotic process"),
    ):
        errs = validate_entry_docs(_v04_entry(obj={"kind": "measured_outcome", "id": mo_id, "label": lbl}), reg=repo_reg)
        assert errs == [], (mo_id, errs)

    # Diseases, genes, chemicals, anatomies, assays, cell_types, protein_families are rejected on measured_outcome
    for bad_id, lbl in (
        ("MONDO:0005148", "type 2 diabetes mellitus"),
        ("ENSG00000142208", "AKT1"),
        ("CHEBI:9168", "rapamycin"),
        ("UBERON:0002107", "liver"),
        ("OBI:0000854", "western blot assay"),
        ("CL:0000047", "neural stem cell"),
        ("FPLX:EIF4EBP", "4E-BP"),
    ):
        errs = validate_entry_docs(_v04_entry(obj={"kind": "measured_outcome", "id": bad_id, "label": lbl}), reg=repo_reg)
        assert errs, f"{bad_id} must be rejected on measured_outcome"


def test_cli_lookup_kind_types_and_batch_filtering(repo_reg: Registry, capsys, monkeypatch) -> None:
    monkeypatch.chdir(REPO_ROOT)
    # --kind measured_outcome returns traits/phenotypes/processes and respects id_pattern
    rc = cli_main(["lookup", "body mass", "--kind", "measured_outcome", "--limit", "5", "--compact"])
    assert rc == 0
    compact_out = capsys.readouterr().out
    assert " | trait | " in compact_out and ("OBA:" in compact_out or "EFO:" in compact_out), compact_out

    # JSON mode verifies exact record structure and type filtering
    rc = cli_main(["lookup", "body mass", "--kind", "measured_outcome", "--limit", "5"])
    assert rc == 0
    hits = json.loads(capsys.readouterr().out)
    assert hits, hits
    ids = [h["id"] for h in hits]
    assert any(i.startswith(("OBA:", "EFO:", "MP:")) for i in ids), ids
    assert all(h["type"] in {"trait", "phenotype", "pathway_or_process"} for h in hits)

    # --kind protein surfaces protein_family (FPLX) alongside genes
    rc = cli_main(["lookup", "EIF4EBP", "--kind", "protein", "--taxon", "NCBITaxon:9606", "--limit", "10"])
    assert rc == 0
    hits_prot = json.loads(capsys.readouterr().out)
    assert any(h["id"] == "FPLX:EIF4EBP" for h in hits_prot), hits_prot

    # --types trait,phenotype queries both explicitly
    rc = cli_main(["lookup", "body weight", "--types", "trait,phenotype", "--limit", "3"])
    assert rc == 0
    hits_types = json.loads(capsys.readouterr().out)
    assert hits_types and all(h["type"] in {"trait", "phenotype"} for h in hits_types)

    # --batch --kind measured_outcome --compact filters batch lines cleanly
    rc = cli_main(["lookup", "--batch", "body mass", "intraocular pressure", "--kind", "measured_outcome", "--limit", "3", "--compact"])
    assert rc == 0
    batch_compact = capsys.readouterr().out
    assert "OBA:VT0001259" in batch_compact and "EFO:0004695" in batch_compact, batch_compact

    # --batch JSON mode preserves structure
    rc = cli_main(["lookup", "--batch", "body mass", "intraocular pressure", "--kind", "measured_outcome", "--limit", "3"])
    assert rc == 0
    batch_out = json.loads(capsys.readouterr().out)
    by_q = {entry["query"]: entry["hits"] for entry in batch_out}
    assert "body mass" in by_q and "intraocular pressure" in by_q
    assert any(h["id"] == "EFO:0004695" for h in by_q["intraocular pressure"]), batch_out


def test_trait_tier_ranks_below_core_terms_for_untyped_lookup(repo_reg: Registry) -> None:
    assert repo_reg._type_tier("OBA:2060173") == 1
    assert repo_reg._type_tier("EFO:0004338") == 1
    assert repo_reg._type_tier("MONDO:0013199") == 0

    # At equal match level, tier-0 core ontologies rank ahead of tier-1 traits
    anemia_hits = repo_reg.lookup("anemia", limit=5)
    assert anemia_hits and anemia_hits[0]["type"] in {"disease", "phenotype"}
    assert repo_reg._type_tier(anemia_hits[0]["id"]) == 0

    # Typed lookups isolate protein targets (FTL/CPX-26673) vs measured outcomes (EFO:0004459) cleanly
    ferritin_prot = repo_reg.lookup("ferritin", taxon="NCBITaxon:9606", limit=5, kind=REGISTRY_TYPE_BY_KIND["protein"] & set(repo_reg.term_types()))
    assert any(h["id"] in {"ENSG00000087086", "CPX-26673"} for h in ferritin_prot), ferritin_prot

    ferritin_traits = repo_reg.lookup("ferritin", limit=5, kind=REGISTRY_TYPE_BY_KIND["measured_outcome"] & set(repo_reg.term_types()))
    assert any(h["id"] == "EFO:0004459" and h["type"] == "trait" for h in ferritin_traits), ferritin_traits


def _write_v04_paper(root: Path, paper_id: str, obj: dict[str, Any]) -> Path:
    docs = _v04_entry(obj=obj)
    docs["paper"]["paper_id"] = paper_id
    docs["paper"]["pmcid"] = paper_id
    docs["paper"]["provenance"]["contributor"] = f"contributor_{paper_id}"
    docs["experiments"]["paper_id"] = paper_id
    docs["claims"]["paper_id"] = paper_id
    docs["claims"]["claims"][0]["claim_id"] = f"{paper_id}.c01"
    pdir = root / paper_id
    pdir.mkdir(parents=True, exist_ok=True)
    for name in ("paper", "experiments", "claims"):
        (pdir / f"{name}.yaml").write_text(yaml.safe_dump(docs[name], sort_keys=False), encoding="utf-8")
    return pdir


def test_measured_outcome_with_id_preserves_measures_identity(repo_reg: Registry, tmp_path: Path) -> None:
    mo_vhl = {
        "kind": "measured_outcome",
        "id": "GO:0010467",
        "label": "gene expression",
        "measures": {"kind": "gene", "id": "ENSG00000134086", "label": "VHL"},
    }
    mo_keap1 = {
        "kind": "measured_outcome",
        "id": "GO:0010467",
        "label": "gene expression",
        "measures": {"kind": "gene", "id": "ENSG00000079999", "label": "KEAP1"},
    }
    mo_unres = {
        "kind": "measured_outcome",
        "id": "GO:0010467",
        "label": "gene expression",
        "measures": {"kind": "chemical", "label": "synthetic probe X"},
    }
    mo_noid = {
        "kind": "measured_outcome",
        "label": "IC50",
        "measures": {"kind": "chemical", "label": "synthetic probe X"},
    }

    assert claim_thing(repo_reg, mo_vhl) == (
        "measured_outcome",
        "GO:0010467 of ENSG00000134086",
        "gene expression of VHL",
        True,
        False,
    )
    assert claim_thing(repo_reg, mo_keap1) == (
        "measured_outcome",
        "GO:0010467 of ENSG00000079999",
        "gene expression of KEAP1",
        True,
        False,
    )
    assert claim_thing(repo_reg, mo_unres) == (
        "measured_outcome",
        "GO:0010467 of synthetic probe x",
        "gene expression of synthetic probe X",
        False,
        True,
    )
    assert claim_end(mo_vhl, "measured_outcome:GO:0010467 of ENSG00000134086", reg=repo_reg) != claim_end(
        mo_keap1, "measured_outcome:GO:0010467 of ENSG00000079999", reg=repo_reg
    )

    assert term_of(mo_vhl) == "GO:0010467 of ENSG00000134086"
    assert term_of(mo_keap1) == "GO:0010467 of ENSG00000079999"
    assert term_of(mo_unres) == "GO:0010467 of UNRESOLVED:synthetic probe X"
    assert term_of(mo_noid) == "UNRESOLVED:IC50 of synthetic probe X"

    base_claim = _v04_entry()["claims"]["claims"][0]
    for reg_arg in (repo_reg, None):
        assert blind_pass_finding_key({**base_claim, "object": mo_vhl}, reg=reg_arg) != blind_pass_finding_key(
            {**base_claim, "object": mo_keap1}, reg=reg_arg
        )

    papers_dir = tmp_path / "papers"
    for pid, obj in (("PMC9900101", mo_vhl), ("PMC9900102", mo_keap1)):
        pdir = _write_v04_paper(papers_dir, pid, obj)
        assert validate_entry(pdir, reg=repo_reg) == []

    rows, years, left_out = site.claims_map_input(papers_dir, repo_reg)
    cmap = site.claims_map(rows, years, left_out, repo_reg)
    mo_nodes = {n["id"]: n for n in cmap["nodes"] if n["kind"] == "measured_outcome"}
    assert set(mo_nodes) == {
        "measured_outcome:GO:0010467 of ENSG00000134086",
        "measured_outcome:GO:0010467 of ENSG00000079999",
    }
    assert len(cmap["links"]) == 2
    assert all(lk["status"] == "claim" and lk["n_papers"] == 1 for lk in cmap["links"]), cmap["links"]

    # Two independent papers measuring the same target still corroborate into an edge.
    p3 = _write_v04_paper(papers_dir, "PMC9900103", mo_vhl)
    assert validate_entry(p3, reg=repo_reg) == []
    cmap2 = site.claims_map(*site.claims_map_input(papers_dir, repo_reg), repo_reg)
    by_target = {lk["target"]: lk for lk in cmap2["links"]}
    assert by_target["measured_outcome:GO:0010467 of ENSG00000134086"]["status"] == "edge"
    assert by_target["measured_outcome:GO:0010467 of ENSG00000079999"]["status"] == "claim"


def test_complex_accepts_go_cc_and_mo_refuses_reactome_and_wbphenotype(repo_reg: Registry) -> None:
    cc_term = repo_reg.get("GO:0005681")
    assert cc_term is not None and cc_term["type"] == "cellular_component"
    assert validate_entry_docs(
        _v04_entry(obj={"kind": "complex", "id": "GO:0005681", "label": "spliceosomal complex"}),
        reg=repo_reg,
    ) == []

    for bad_id, lbl in (
        ("R-HSA-165159", "MTOR signalling"),
        ("WBPhenotype:0000061", "extended life span"),
    ):
        errs = validate_entry_docs(
            _v04_entry(obj={"kind": "measured_outcome", "id": bad_id, "label": lbl}),
            reg=repo_reg,
        )
        assert errs, f"{bad_id} must be refused on measured_outcome"


def test_cli_lookup_types_compact_filter_batch_prefixes_and_conflicts(
    repo_reg: Registry, capsys, monkeypatch
) -> None:
    monkeypatch.chdir(REPO_ROOT)

    # --types filters results when --kind is omitted (tier-0 diseases must not leak into --types trait)
    rc = cli_main(["lookup", "anemia", "--types", "trait", "--limit", "5"])
    assert rc == 0
    trait_hits = json.loads(capsys.readouterr().out)
    assert trait_hits and all(h["type"] == "trait" for h in trait_hits), trait_hits

    # --kind and --types cannot be combined
    rc = cli_main(["lookup", "body weight", "--kind", "measured_outcome", "--types", "trait"])
    assert rc == 2
    assert "cannot be combined" in capsys.readouterr().err

    # --compact with --kind measured_outcome omits R-HSA-* and WBPhenotype:* hits
    for non_mo_id in ("R-HSA-165159", "WBPhenotype:0000061"):
        rc = cli_main(["lookup", non_mo_id, "--kind", "measured_outcome", "--compact"])
        assert rc == 0
        out = capsys.readouterr().out
        assert non_mo_id not in out and "(no matches)" in out, (non_mo_id, out)

    # --batch supports participant kind prefixes (measured_outcome:, protein:) as well as registry types
    rc = cli_main(
        ["lookup", "--batch", "measured_outcome:anemia", "protein:EIF4EBP", "--taxon", "NCBITaxon:9606", "--limit", "5"]
    )
    assert rc == 0
    batch_out = json.loads(capsys.readouterr().out)
    by_q = {entry["query"]: entry for entry in batch_out}
    mo_entry = by_q["measured_outcome:anemia"]
    assert mo_entry["kind"] == "measured_outcome"
    assert mo_entry["hits"] and all(
        h["type"] in REGISTRY_TYPE_BY_KIND["measured_outcome"] for h in mo_entry["hits"]
    ), mo_entry
    prot_entry = by_q["protein:EIF4EBP"]
    assert prot_entry["kind"] == "protein"
    assert any(h["id"] == "FPLX:EIF4EBP" for h in prot_entry["hits"]), prot_entry


def test_trait_sql_tier_prefers_core_ontology_at_limit_one(repo_reg: Registry) -> None:
    # Both MP:0002871 (phenotype) and EFO:0004285 (trait) match "albuminuria" identically; EFO < MP lexicographically.
    sql_rows = repo_reg._db_rank(0, "albuminuria", None, 1)
    assert sql_rows == [("MP:0002871", len("albuminuria"), None, 0)], sql_rows

    hits = repo_reg.lookup("albuminuria", limit=1)
    assert len(hits) == 1
    assert hits[0]["id"] == "MP:0002871" and hits[0]["type"] == "phenotype", hits


def test_builder_parse_oba_and_parse_efo_traits_fixtures(tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location("kan137_build_registry_v1", REPO_ROOT / "scripts" / "build_registry_v1.py")
    assert spec is not None and spec.loader is not None
    brv1 = importlib.util.module_from_spec(spec)
    sys.modules["kan137_build_registry_v1"] = brv1
    spec.loader.exec_module(brv1)

    raw_dir = tmp_path / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    (raw_dir / "oba-basic.obo").write_text(
        "\n".join([
            "format-version: 1.2",
            "data-version: oba/releases/2026-01-01/oba-basic.obo",
            "",
            "[Term]",
            "id: OBA:2060173",
            "name: eye amount",
            'synonym: "eye count" EXACT []',
            "is_a: OBA:0000001 ! biological attribute",
            "",
            "[Term]",
            "id: OBA:9999999",
            "name: obsolete trait",
            "is_obsolete: true",
            "",
            "[Term]",
            "id: PATO:0000070",
            "name: amount",
            "",
        ]),
        encoding="utf-8",
    )
    (raw_dir / "efo.obo").write_text(
        "\n".join([
            "format-version: 1.2",
            "data-version: efo/releases/v3.96.0/efo.obo",
            "",
            "[Term]",
            "id: EFO:0001444",
            "name: measurement",
            "",
            "[Term]",
            "id: EFO:0000651",
            "name: phenotype",
            "",
            "[Term]",
            "id: OBI:0000070",
            "name: assay",
            "",
            "[Term]",
            "id: EFO:0000408",
            "name: disease",
            "",
            "[Term]",
            "id: EFO:0004338",
            "name: body weight measurement",
            "is_a: EFO:0001444 ! measurement",
            "",
            "[Term]",
            "id: EFO:0009001",
            "name: disease measurement",
            "is_a: EFO:0001444 ! measurement",
            "is_a: EFO:0000408 ! disease",
            "",
            "[Term]",
            "id: EFO:0009002",
            "name: assay phenotype",
            "is_a: EFO:0000651 ! phenotype",
            "is_a: OBI:0000070 ! assay",
            "",
        ]),
        encoding="utf-8",
    )

    by_key = {
        "oba": {"key": "oba", "url": "https://example.org/oba-basic.obo"},
        "efo_traits": {"key": "efo_traits", "url": "https://example.org/efo.obo"},
    }
    meta: dict[str, dict[str, Any]] = {"oba": {}, "efo_traits": {}}
    excl = brv1.Exclusions()

    oba_terms, _ = brv1.parse_oba(
        tmp_path,
        {"licence": "CC0 1.0", "licence_layer": "open_core", "release": "2026-01-01"},
        by_key,
        excl,
        meta,
    )
    assert [t["id"] for t in oba_terms] == ["OBA:2060173"]
    assert oba_terms[0]["type"] == "trait"

    efo_terms, _ = brv1.parse_efo_traits(
        tmp_path,
        {"licence": "Apache 2.0", "licence_layer": "open_core", "release": "v3.96.0"},
        by_key,
        excl,
        meta,
    )
    kept_ids = {t["id"] for t in efo_terms}
    assert "EFO:0004338" in kept_ids
    assert "EFO:0009001" not in kept_ids
    assert "EFO:0009002" not in kept_ids
    assert "EFO:0000408" not in kept_ids
    assert "OBI:0000070" not in kept_ids
    assert all(t["type"] == "trait" for t in efo_terms)
    bw = next(t for t in efo_terms if t["id"] == "EFO:0004338")
    assert bw.get("ambiguous_synonyms") == ["body weight"]
    assert meta["efo_traits"]["counts"]["excluded_assay_or_disease"] == 3
