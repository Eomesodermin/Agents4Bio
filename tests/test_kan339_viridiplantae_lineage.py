"""KAN-339: lineage-based Viridiplantae check for is_plant_taxon across NCBI Taxonomy."""

from __future__ import annotations

import gzip
import hashlib
import importlib.util
import shutil
from pathlib import Path
import sys
import zipfile

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.registry import (  # noqa: E402
    PLANT_LINEAGE_TAXON,
    PLANT_TAXA,
    VIRIDIPLANTAE_TAXA_FILE,
    VIRIDIPLANTAE_TAXA_SHA256,
    Registry,
    _validate_viridiplantae_taxa_file,
    is_plant_taxon,
)
from a4b.schema_v02 import _primary_registry_matches, validate_entry_docs  # noqa: E402
from a4b.term_proposals import TermProposalError, validate_candidate_curie  # noqa: E402

VALID_ENTRY_DIR = REPO_ROOT / "tests" / "fixtures" / "kan144" / "valid_entry"

VIRIDIPLANTAE_SAMPLES = (
    ("NCBITaxon:33090", "Viridiplantae"),
    ("NCBITaxon:3702", "Arabidopsis thaliana"),
    ("NCBITaxon:3711", "Brassica rapa"),
    ("NCBITaxon:3635", "Gossypium hirsutum"),
    ("NCBITaxon:4097", "Nicotiana tabacum"),
    ("NCBITaxon:3847", "Glycine max"),
    ("NCBITaxon:4565", "Triticum aestivum"),
    ("NCBITaxon:39947", "Oryza sativa Japonica Group"),
    ("NCBITaxon:4530", "Oryza sativa"),
    ("NCBITaxon:3218", "Physcomitrium patens"),
    ("NCBITaxon:3197", "Marchantia polymorpha"),
    ("NCBITaxon:3055", "Chlamydomonas reinhardtii"),
    ("NCBITaxon:3329", "Picea abies"),
    ("NCBITaxon:3483", "Cannabis sativa"),
    ("NCBITaxon:2711", "Citrus sinensis"),
    ("NCBITaxon:57918", "Fragaria vesca"),
    ("NCBITaxon:3058", "merged Chlamydomonas taxon"),
)

NON_PLANT_SAMPLES = (
    ("NCBITaxon:9606", "Homo sapiens"),
    ("NCBITaxon:10090", "Mus musculus"),
    ("NCBITaxon:9598", "Pan troglodytes"),
    ("NCBITaxon:4932", "Saccharomyces cerevisiae"),
    ("NCBITaxon:559292", "Saccharomyces cerevisiae S288C"),
    ("NCBITaxon:588596", "Rhizophagus irregularis"),
    ("NCBITaxon:747089", "Rhizophagus irregularis DAOM 197198w"),
    ("NCBITaxon:562", "Escherichia coli"),
    ("NCBITaxon:2697049", "SARS-CoV-2"),
    ("NCBITaxon:1", "root"),
    ("NCBITaxon:2", "Bacteria"),
    ("NCBITaxon:2759", "Eukaryota"),
    ("NCBITaxon:4751", "Fungi"),
    ("NCBITaxon:33208", "Metazoa"),
)


@pytest.fixture(scope="module")
def reg(session_reg: Registry) -> Registry:
    return session_reg


def _plant_anatomy_entry(taxon: str, *, anatomy_id: str | None, label: str = "leaf") -> dict:
    docs = {
        name: yaml.safe_load((VALID_ENTRY_DIR / f"{name}.yaml").read_text(encoding="utf-8"))
        for name in ("paper", "experiments", "claims", "links")
    }
    for doc in docs.values():
        doc["schema_version"] = "0.4"
        doc["paper_id"] = "PMC13613154"
    docs["paper"]["pmcid"] = "PMC13613154"
    ent: dict[str, str] = {"kind": "anatomy", "label": label}
    if anatomy_id is not None:
        ent["id"] = anatomy_id
    docs["experiments"]["models"] = [
        {
            "model_id": "m_ctx",
            "taxon": taxon,
            "perturbations": [],
            "delivery": {"mode": "in_culture"},
            "models_disease": [],
        }
    ]
    docs["experiments"]["contexts"] = [
        {
            "context_id": "ctx_one",
            "model_id": "m_ctx",
            "taxon": taxon,
            "anatomy": [dict(ent)],
            "cell_type": [],
            "model_system": "animal_in_vivo",
            "sex": "mixed",
            "age_or_stage": "adult",
        }
    ]
    docs["experiments"]["experiments"] = [
        {
            "experiment_id": "e_one",
            "locator": "Figure 1A",
            "assay": "UNRESOLVED:anatomy phenotyping assay",
            "design": "controlled_laboratory_experiment",
            "context_id": "ctx_one",
            "variable": {
                "action": "treatment",
                "entity": {"kind": "chemical", "id": "CHEBI:5298", "label": "genipin"},
                "dose": {"value": 2, "unit": "mM"},
                "delivery": {"mode": "in_culture"},
            },
            "reported_n": 10,
            "reported_unit": "population",
            "data_availability": {"kind": "not_deposited", "accession_or_file": None},
        }
    ]
    docs["claims"]["claims"] = [
        {
            "claim_id": "PMC13613154.c01",
            "subject": {
                "action": "treatment",
                "entity": {"kind": "chemical", "id": "CHEBI:5298", "label": "genipin"},
            },
            "predicate": "decreases",
            "object": dict(ent),
            "direction": "decrease",
            "context_id": "ctx_one",
            "claim_type": "qualitative_result",
            "asserted_strength": "causal",
            "author_certainty": "demonstrated",
            "significance": "significant",
            "comparison": {"type": "two_group", "comparator": {"label": "vehicle control"}},
            "backed_by": ["e_one"],
            "rests_on": "both",
            "locator": {
                "section": "Results",
                "figure_or_table": "Figure 1A",
                "quote": "Genipin treatment reduced tissue growth relative to vehicle control.",
            },
        }
    ]
    docs["links"]["links"] = []
    return docs


@pytest.mark.parametrize(("taxon", "name"), VIRIDIPLANTAE_SAMPLES)
def test_viridiplantae_taxa_recognized_and_scoped_for_po(
    reg: Registry, taxon: str, name: str
) -> None:
    assert is_plant_taxon(taxon, reg), name
    assert is_plant_taxon(taxon), name

    hits = reg.lookup("leaf", taxon=taxon, kind="anatomy")
    assert hits and hits[0]["id"] == "PO:0025034", (taxon, name, hits[:3])

    assert validate_candidate_curie("PO:0025034", "anatomy", reg=reg, taxon=taxon) == "PO:0025034"
    matches = _primary_registry_matches(reg, "anatomy", "leaf", taxon=taxon)
    assert any(m["id"] == "PO:0025034" for m in matches), (taxon, matches)


@pytest.mark.parametrize("taxon", ("NCBITaxon:3711", "NCBITaxon:3635", "NCBITaxon:3329", "NCBITaxon:3483", "NCBITaxon:3218"))
def test_non_model_plant_entries_accept_po_and_flag_omitted_id(reg: Registry, taxon: str) -> None:
    valid_entry = _plant_anatomy_entry(taxon, anatomy_id="PO:0025034", label="leaf")
    assert validate_entry_docs(valid_entry, reg=reg, strict_unresolved=True) == []

    omitted_entry = _plant_anatomy_entry(taxon, anatomy_id=None, label="leaf")
    errs = validate_entry_docs(omitted_entry, reg=reg, strict_unresolved=True)
    assert any("PO:0025034" in e and "omitted id" in e for e in errs), errs


@pytest.mark.parametrize(("taxon", "name"), NON_PLANT_SAMPLES)
def test_non_plant_taxa_rejected_and_primary_matches_skip_po(
    reg: Registry, taxon: str, name: str
) -> None:
    assert not is_plant_taxon(taxon, reg), name
    assert not is_plant_taxon(taxon), name

    root_hits = reg.lookup("root", taxon=taxon, kind="anatomy", limit=5)
    assert all(not h["id"].startswith("PO:") for h in root_hits), (taxon, root_hits)

    with pytest.raises(TermProposalError, match="scoped to plant anatomy"):
        validate_candidate_curie("PO:0025034", "anatomy", reg=reg, taxon=taxon)

    assert _primary_registry_matches(reg, "anatomy", "leaf", taxon=taxon) == []


@pytest.mark.parametrize("taxon", ("NCBITaxon:9606", "NCBITaxon:10090", "NCBITaxon:588596", "NCBITaxon:562", "NCBITaxon:2697049"))
def test_non_plant_entries_refuse_po_and_allow_omitted_leaf_label(reg: Registry, taxon: str) -> None:
    bad_po = _plant_anatomy_entry(taxon, anatomy_id="PO:0025034", label="leaf")
    errs = validate_entry_docs(bad_po, reg=reg)
    assert any("PO:0025034" in e for e in errs), (taxon, errs)

    omitted = _plant_anatomy_entry(taxon, anatomy_id=None, label="leaf")
    assert validate_entry_docs(omitted, reg=reg, strict_unresolved=True) == []


@pytest.mark.parametrize(
    "bad_taxon",
    (
        None,
        "",
        "plant",
        "3702",
        "NCBITaxon:",
        "NCBITaxon:abc",
        "NCBITaxon:0",
        "NCBITaxon:03702",
        "NCBITaxon:-3702",
        "NCBITaxon:999999999",
    ),
)
def test_unknown_and_malformed_taxa_fail_closed(reg: Registry, bad_taxon: object) -> None:
    assert not is_plant_taxon(bad_taxon, reg)  # type: ignore[arg-type]
    assert not is_plant_taxon(bad_taxon)  # type: ignore[arg-type]
    if isinstance(bad_taxon, str) and bad_taxon == "NCBITaxon:999999999":
        assert _primary_registry_matches(reg, "anatomy", "leaf", taxon=bad_taxon) == []


def test_lineage_graph_traversal_and_cycle_safety() -> None:
    class _StubReg:
        def __init__(self, records: dict[str, dict], parents: dict[str, list[dict]] | None = None) -> None:
            self._records = records
            self._parents = parents or {}

        def _viridiplantae_ranges(self):
            return None

        def get(self, term_id: str):
            return self._records.get(term_id)

        def parents_of(self, term_id: str, relations=None):
            del relations
            return self._parents.get(term_id, [])

    stub = _StubReg(
        records={
            "NCBITaxon:9000001": {"id": "NCBITaxon:9000001", "parent_id": "NCBITaxon:9000002"},
            "NCBITaxon:9000002": {"id": "NCBITaxon:9000002", "parent_id": PLANT_LINEAGE_TAXON},
            "NCBITaxon:9000010": {"id": "NCBITaxon:9000010", "parent_id": "NCBITaxon:9000011"},
            "NCBITaxon:9000011": {"id": "NCBITaxon:9000011", "parent_id": "NCBITaxon:9000010"},
            "NCBITaxon:9000012": {"id": "NCBITaxon:9000012", "parent_id": "NCBITaxon:9000012"},
            "NCBITaxon:9000020": {"id": "NCBITaxon:9000020", "alias_of": "NCBITaxon:9000021"},
            "NCBITaxon:9000021": {"id": "NCBITaxon:9000021", "alias_of": "NCBITaxon:9000020"},
            "NCBITaxon:9000030": {"id": "NCBITaxon:9000030", "alias_of": "NCBITaxon:9000001"},
        },
        parents={
            "NCBITaxon:9000040": [{"id": "NCBITaxon:9000041", "relation": "is_a"}],
            "NCBITaxon:9000041": [{"id": PLANT_LINEAGE_TAXON, "relation": "is_a"}],
            "NCBITaxon:9000050": [{"id": "NCBITaxon:9000051", "relation": "is_a"}],
            "NCBITaxon:9000051": [{"id": "NCBITaxon:9000050", "relation": "is_a"}],
        },
    )

    assert is_plant_taxon("NCBITaxon:9000001", stub)
    assert is_plant_taxon("NCBITaxon:9000030", stub)
    assert is_plant_taxon("NCBITaxon:9000040", stub)
    assert not is_plant_taxon("NCBITaxon:9000010", stub)
    assert not is_plant_taxon("NCBITaxon:9000012", stub)
    assert not is_plant_taxon("NCBITaxon:9000020", stub)
    assert not is_plant_taxon("NCBITaxon:9000050", stub)
    assert not is_plant_taxon("NCBITaxon:9000099", stub)

    # Unbounded chain in a hostile stub is capped and fails closed.
    class _InfiniteParentStub:
        def _viridiplantae_ranges(self):
            return None

        def get(self, term_id: str):
            num = int(term_id.split(":", 1)[1])
            return {"id": term_id, "parent_id": f"NCBITaxon:{num + 1}"}

    assert not is_plant_taxon("NCBITaxon:8000001", _InfiniteParentStub())


def test_viridiplantae_artifact_pinned_and_fails_loudly_on_tamper(
    reg: Registry, tmp_path: Path
) -> None:
    artifact = REPO_ROOT / "registry" / VIRIDIPLANTAE_TAXA_FILE
    assert artifact.is_file()
    got_sha = hashlib.sha256(artifact.read_bytes()).hexdigest()
    assert got_sha == VIRIDIPLANTAE_TAXA_SHA256

    manifest = yaml.safe_load((REPO_ROOT / "registry" / "registry_v1_sources.yaml").read_text(encoding="utf-8"))
    block = manifest["viridiplantae_taxa"]
    assert block["file"] == VIRIDIPLANTAE_TAXA_FILE
    assert block["sha256"] == VIRIDIPLANTAE_TAXA_SHA256
    assert block["root_taxon"] == PLANT_LINEAGE_TAXON

    for legacy_taxon in PLANT_TAXA:
        assert is_plant_taxon(legacy_taxon, reg), legacy_taxon

    # Tampered, missing, or symlinked file fails loudly.
    bad_dir = tmp_path / "reg_bad"
    bad_dir.mkdir()
    shutil.copy2(REPO_ROOT / "registry" / "registry_v1_sources.yaml", bad_dir / "registry_v1_sources.yaml")
    with pytest.raises(FileNotFoundError, match=VIRIDIPLANTAE_TAXA_FILE):
        _validate_viridiplantae_taxa_file(bad_dir)

    tampered = bad_dir / VIRIDIPLANTAE_TAXA_FILE
    with gzip.open(tampered, "wt", encoding="utf-8") as f:
        f.write("start_id\tend_id\n33090\t33090\n")
    with pytest.raises(RuntimeError, match="does not match pinned sha256"):
        _validate_viridiplantae_taxa_file(bad_dir)

    tampered.unlink()
    tampered.symlink_to(artifact)
    with pytest.raises(RuntimeError, match="symlink"):
        _validate_viridiplantae_taxa_file(bad_dir)


def test_build_viridiplantae_taxa_builder_handles_cycles_and_merged_ids(tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location(
        "build_viridiplantae_taxa", REPO_ROOT / "scripts" / "build_viridiplantae_taxa.py"
    )
    builder = importlib.util.module_from_spec(spec)
    sys.modules["build_viridiplantae_taxa"] = builder
    spec.loader.exec_module(builder)

    zip_path = tmp_path / "mini_taxdmp.zip"
    nodes = "\n".join([
        "1\t|\t1\t|\tno rank\t|",
        "2759\t|\t1\t|\tsuperkingdom\t|",
        "33090\t|\t2759\t|\tkingdom\t|",
        "3702\t|\t33090\t|\tspecies\t|",
        "3703\t|\t3702\t|\tsubspecies\t|",
        "3711\t|\t33090\t|\tspecies\t|",
        "9606\t|\t2759\t|\tspecies\t|",
        "800001\t|\t800002\t|\tspecies\t|",
        "800002\t|\t800001\t|\tspecies\t|",
    ]) + "\n"
    merged = "3704\t|\t3702\t|\n9999\t|\t9606\t|\n"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("nodes.dmp", nodes)
        zf.writestr("merged.dmp", merged)

    out_gz = tmp_path / "viridiplantae_taxa.tsv.gz"
    summary = builder.build_viridiplantae_taxa(zip_path, out_gz)
    assert summary["active_taxa"] == 4
    assert summary["merged_taxa"] == 1
    assert summary["taxa"] == 5
    assert summary["ranges"] == 3  # 3702-3704, 3711-3711, 33090-33090
    with gzip.open(out_gz, "rt", encoding="utf-8") as f:
        lines = f.read().splitlines()
    assert lines == ["start_id\tend_id", "3702\t3704", "3711\t3711", "33090\t33090"]

    with pytest.raises(RuntimeError, match="sha256"):
        builder.build_viridiplantae_taxa(zip_path, out_gz, expected_taxdmp_sha256="0" * 64)

    # Merged ID colliding with an active non-plant node fails loudly.
    bad_zip = tmp_path / "bad_taxdmp.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("nodes.dmp", nodes)
        zf.writestr("merged.dmp", "9606\t|\t3702\t|\n")
    with pytest.raises(RuntimeError, match="non-Viridiplantae"):
        builder.build_viridiplantae_taxa(bad_zip, out_gz)
