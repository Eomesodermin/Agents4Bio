"""Tests for KAN-300: reject single-gene stand-in IDs for named multi-subunit complexes."""

from __future__ import annotations

import copy
import gzip
import hashlib
import json
import socket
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
        # PTM prefixes, phospho-site parens, ratio, and relative_to_total wrappers
        ("NCBITaxon:9606", "protein", "ENSG00000132356", "p-AMPK (Thr172)", "FPLX:AMPK"),
        ("NCBITaxon:10090", "protein", "ENSMUSG00000024927", "p-NF-\u03baB", "FPLX:NFkappaB"),
        ("NCBITaxon:10090", "protein", "ENSMUSG00000024927", "p-NF-\u03baB/NF-\u03baB", "FPLX:NFkappaB"),
        ("NCBITaxon:9606", "protein", "ENSG00000198793", "phospho-mTORC1 relative to total mTORC1", "FPLX:mTORC1"),
        # Wrong-gene acronym collisions matching a complex's primary name
        ("NCBITaxon:9606", "protein", "ENSG00000164951", "PDH", "FPLX:PDH"),
        ("NCBITaxon:9606", "protein", "ENSG00000204256", "FSH", "FPLX:FSH"),
        ("NCBITaxon:9606", "protein", "ENSG00000083444", "LH", "FPLX:LH"),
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
    assert not is_kan116_unresolved_error(errs[0])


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
    assert any("models[0].perturbations[0].entity.id" in e for e in errs), errs
    assert any("claims[0].conditions[0].entity.id" in e for e in errs), errs
    assert any("claims[1].object.measures.id" in e for e in errs), errs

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
        # Homomeric single-gene complexes (< 2 distinct subunit genes)
        ("NCBITaxon:10090", {"kind": "protein", "id": "ENSMUSG00000028645", "label": "GLUT1"}),
        ("NCBITaxon:9606", {"kind": "protein", "id": "ENSG00000117394", "label": "GLUT1 (SLC2A1)"}),
        ("NCBITaxon:10090", {"kind": "protein", "id": "ENSMUSG00000063727", "label": "OPG"}),
        # Legitimate PTM / subunit / non-complex protein labels (KAN-116 F1 guard)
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
        json.dumps({"id": "ENSMUSG00000028991", "type": "gene", "taxon": "NCBITaxon:10090", "name": "Mtor", "synonyms": []}),
        json.dumps({"id": "GO:0032991", "type": "cellular_component", "name": "protein-containing complex", "synonyms": []}),
        json.dumps({"id": "GO:0099901", "type": "cellular_component", "name": "TORC1-like assembly", "synonyms": ["TORC1A"]}),
        json.dumps({"id": "GO:0005634", "type": "cellular_component", "name": "nucleus", "synonyms": ["nuclear compartment"]}),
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
        ],
    )
    mems_sha, _ = _write_gz(
        "registry_v1_set_members.tsv.gz",
        [
            "set_id\tgene_id\tmember_role\tstoichiometry\tsource\trelease\tlicence\tlicence_layer",
            "GO:0099901\tENSG00000198793\tannotated_gene\t\tgoa\t1\tCC0\topen_core",
            "GO:0099901\tENSG00000141564\tannotated_gene\t\tgoa\t1\tCC0\topen_core",
            "GO:0005634\tENSG00000198793\tannotated_gene\t\tgoa\t1\tCC0\topen_core",
            "GO:0005634\tENSG00000141564\tannotated_gene\t\tgoa\t1\tCC0\topen_core",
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
        "parents": {"file": "registry_v1_parents.tsv.gz", "sha256": par_sha, "relations": 1},
        "set_members": {"file": "registry_v1_set_members.tsv.gz", "sha256": mems_sha, "relations": 4},
        "species_taxa": {"file": "registry_v1_species_taxa.jsonl.gz", "sha256": stax_sha},
        "mondo_exact_synonyms": {"file": "mondo_exact_synonyms.tsv.gz", "sha256": MONDO_EXACT_SYNONYMS_SHA256},
    }
    (reg_dir / "registry_v1_sources.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

    synth = Registry.load(REPO_ROOT, data_dir=reg_dir)
    try:
        mtor = synth.get("ENSMUSG00000028991")
        assert mtor is not None
        # GO:0099901 is under GO:0032991 and has 2 human members -> catches mouse ortholog stand-in
        hits = synth.complex_standin_matches("TORC1A", mtor)
        assert [h["id"] for h in hits] == ["GO:0099901"]
        # GO:0005634 (nucleus) is not under GO:0032991 -> never treated as a complex
        assert synth.complex_standin_matches("nucleus", mtor) == []
        assert synth._go_complex_ids_cache is not None
        assert len(synth._complex_human_members_cache) >= 1
        assert len(synth._gene_human_orthologs_cache) >= 1
    finally:
        synth.close()

    assert synth._go_complex_ids_cache is None
    assert len(synth._complex_human_members_cache) == 0
    assert len(synth._gene_human_orthologs_cache) == 0


def test_fake_registry_without_complex_helper_does_not_crash() -> None:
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
    assert validate_entry_docs(docs, REPO_ROOT, reg=_MinimalReg(), strict_unresolved=True) == []
