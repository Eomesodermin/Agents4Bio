"""KAN-308: KAN-117 follow-ups (F1 lookup ordering/kind validation, F2 registry/rollup/builder gaps, F4 map_features type filter, F8 INDEX_FORMAT=8)."""

from __future__ import annotations

import collections
import gzip
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import sys
import zipfile

import numpy as np
import pandas as pd
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import sdk  # noqa: E402
from a4b._sqlite import sqlite3  # noqa: E402
from a4b.compiler import compile_set_evidence  # noqa: E402
from a4b.registry import INDEX_FORMAT, Registry  # noqa: E402
from a4b.registry_release import build_registry_release_bundle  # noqa: E402

HUMAN = "NCBITaxon:9606"
MOUSE = "NCBITaxon:10090"
XENOPUS = "NCBITaxon:8355"

MTOR_H, RPTOR_H, MLST8_H = "ENSG00000198793", "ENSG00000141564", "ENSG00000167965"
MTOR_M, ATF4_M, TRP53_M = "ENSMUSG00000028991", "ENSMUSG00000042406", "ENSMUSG00000059552"


def _obs_row(contrast_id: str, feature_id: str, effect: float = 1.0) -> dict:
    return {
        "contrast_id": contrast_id,
        "model_id": "m1_replicate_adjusted",
        "model_status": "estimable",
        "observation_kind": "replicate_model",
        "source_tier": "replicate_model",
        "feature_id": feature_id,
        "effect": np.float32(effect),
        "effect_metric": "log2FC",
        "std_error": np.float32(0.2),
        "p_value": np.float32(1e-4),
        "q_value": np.float32(1e-3),
        "z_stat": np.float32(effect / 0.2),
        "n_units_case": np.int32(4),
        "n_units_ref": np.int32(4),
        "measured": True,
    }


def _build_mini_sources(root: Path, *, include_f2_builder_cases: bool = False):
    spec = importlib.util.spec_from_file_location("build_registry_v1", REPO_ROOT / "scripts" / "build_registry_v1.py")
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)

    sources = root / "sources"
    raw = sources / "raw"
    raw.mkdir(parents=True)

    def gz(rel: str, lines: list[str]) -> None:
        p = raw / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(p, "wt", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    def plain(rel: str, lines: list[str]) -> None:
        p = raw / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")

    ens = "https://ftp.example.org"
    cfg = {
        "ortholog_reference": "human",
        "taxonomy": {"url": f"{ens}/taxdmp_2026-12-01.zip"},
        "species": [
            {
                "key": "human",
                "taxon": HUMAN,
                "scientific_name": "Homo sapiens",
                "ensembl_name": "homo_sapiens",
                "core": True,
                "assembly": "GRCh38",
                "release": "Ensembl 116",
                "provider": "ensembl",
                "gtf": f"{ens}/Homo_sapiens.GRCh38.116.gtf.gz",
                "uniprot": f"{ens}/Homo_sapiens.GRCh38.116.uniprot.tsv.gz",
                "ncbi_gene_info": f"{ens}/Homo_sapiens.gene_info.gz",
                "ncbi_id_from": ["Ensembl"],
                "ncbi_nomenclature_xrefs": ["HGNC"],
                "orthologs": {"urls": [f"{ens}/homologies/homo_sapiens/Compara.116.protein_default.homologies.tsv.gz"]},
            },
            {
                "key": "mouse",
                "taxon": MOUSE,
                "scientific_name": "Mus musculus",
                "ensembl_name": "mus_musculus",
                "core": True,
                "assembly": "GRCm39",
                "release": "Ensembl 116",
                "provider": "ensembl",
                "gtf": f"{ens}/Mus_musculus.GRCm39.116.gtf.gz",
                "orthologs": {
                    "file": "registry_v1_orthologs.tsv.gz",
                    "urls": [f"{ens}/homologies/mus_musculus/Compara.116.protein_default.homologies.tsv.gz"],
                },
            },
        ],
        "set_sources": {
            "famplex": {
                "release": "0.0.5",
                "licence": "CC0 1.0",
                "licence_layer": "open_core",
                "licence_url": f"{ens}/famplex/LICENSE.txt",
                "licence_checked": "2026-12-03",
                "licence_quote": "CC0 1.0 Universal",
                "subdir": "famplex/0.0.5",
                "files": {
                    "famplex_entities": f"{ens}/famplex/entities.csv",
                    "famplex_relations": f"{ens}/famplex/relations.csv",
                    "famplex_equivalences": f"{ens}/famplex/equivalences.csv",
                    "famplex_grounding": f"{ens}/famplex/grounding_map.csv",
                },
            },
            "complex_portal": {
                "url": f"{ens}/complex_portal/9606.tsv",
                "subdir": "complex_portal",
                "release": "2026-11-20",
                "licence": "CC0 1.0",
                "licence_layer": "open_core",
                "licence_url": f"{ens}/complex_portal/license.md",
                "licence_checked": "2026-12-03",
                "licence_quote": "Creative Commons Public Domain (CC0) License",
            },
            "go": {
                "url": f"{ens}/go-basic.obo",
                "release": "releases/2026-07-26",
                "licence": "CC BY 4.0",
                "licence_layer": "open_core",
                "licence_url": "obo header terms:license",
                "licence_checked": "2026-12-03",
                "licence_quote": "http://creativecommons.org/licenses/by/4.0/",
            },
            "goa": {
                "key": "goa_human",
                "url": f"{ens}/goa_human.gaf.gz",
                "release": "2026-05-21",
                "licence": "CC BY 4.0",
                "licence_layer": "open_core",
                "licence_url": f"{ens}/go-citation-policy",
                "licence_checked": "2026-12-03",
                "licence_quote": "Creative Commons Attribution 4.0 License",
            },
            "reactome": {
                "release": "98",
                "licence": "CC0 1.0",
                "licence_layer": "open_core",
                "licence_url": f"{ens}/reactome/license",
                "licence_checked": "2026-12-03",
                "licence_quote": "Creative Commons Public Domain Dedication (CC0)",
                "subdir": "reactome/98",
                "pathway_prefix": "R-HSA-",
                "files": {
                    "reactome_pathways": f"{ens}/reactome/ReactomePathways.txt",
                    "reactome_relations": f"{ens}/reactome/ReactomePathwaysRelation.txt",
                    "reactome_gmt": f"{ens}/reactome/ReactomePathways.gmt.zip",
                },
            },
            "cellosaurus": {
                "url": f"{ens}/cellosaurus.obo",
                "release": "57.0",
                "licence": "CC BY 4.0",
                "licence_layer": "open_core",
                "licence_url": f"{ens}/cellosaurus/README",
                "licence_checked": "2026-12-03",
                "licence_quote": "Creative Commons Attribution 4.0 International (CC BY 4.0)",
            },
        },
    }

    rptor_para = "ENSG00000999001"
    shared_sym_1 = "ENSG00000999002"
    shared_sym_2 = "ENSG00000999004"
    gtf_lines = [
        f'1\tens\tgene\t1\t10\t.\t+\t.\tgene_id "{MTOR_H}"; gene_name "MTOR"; gene_biotype "protein_coding";',
        f'1\tens\tgene\t20\t30\t.\t+\t.\tgene_id "{RPTOR_H}"; gene_name "RPTOR"; gene_biotype "protein_coding";',
        f'1\tens\tgene\t40\t50\t.\t+\t.\tgene_id "{MLST8_H}"; gene_name "MLST8"; gene_biotype "protein_coding";',
        f'1\tens\tgene\t60\t70\t.\t+\t.\tgene_id "{rptor_para}"; gene_name "RPTOR_P"; gene_biotype "protein_coding";',
        f'1\tens\tgene\t80\t90\t.\t+\t.\tgene_id "{shared_sym_1}"; gene_name "DUPSYM"; gene_biotype "protein_coding";',
    ]
    if include_f2_builder_cases:
        gtf_lines.append(
            f'1\tens\tgene\t100\t110\t.\t+\t.\tgene_id "{shared_sym_2}"; gene_name "DUPSYM"; gene_biotype "protein_coding";'
        )
    gz("Homo_sapiens.GRCh38.116.gtf.gz", gtf_lines)
    gz(
        "Homo_sapiens.GRCh38.116.uniprot.tsv.gz",
        [
            "gene_stable_id\ttranscript_stable_id\tprotein_stable_id\txref\tdb_name\tinfo_type\txref_identity\tensembl_identity\tlinkage_type",
            f"{MTOR_H}\tT1\tP1\tP42345\tUniprot/SWISSPROT\tDIRECT\t100\t100\t-",
            f"{RPTOR_H}\tT2\tP2\tQ8N122\tUniprot/SWISSPROT\tDIRECT\t100\t100\t-",
            f"{rptor_para}\tT3\tP3\tQ8N122\tUniprot/SWISSPROT\tDIRECT\t100\t100\t-",
        ],
    )
    gz(
        "Homo_sapiens.gene_info.gz",
        [
            "#tax_id\tGeneID\tSymbol\tLocusTag\tSynonyms\tdbXrefs\tchromosome\tmap_location\tdescription\ttype_of_gene\tSymbol_from_nomenclature_authority\tFull_name_from_nomenclature_authority\tNomenclature_status\tOther_designations\tModification_date\tFeature_type",
            f"9606\t2475\tMTOR\t-\tFRAP1\tEnsembl:{MTOR_H}|HGNC:HGNC:3942\t1\t1p36\tmTOR\tprotein-coding\tMTOR\tmTOR\tO\t-\t20260101\t-",
            f"9606\t57521\tRPTOR\t-\tRaptor\tEnsembl:{RPTOR_H}|HGNC:HGNC:30287\t17\t17q25\traptor\tprotein-coding\tRPTOR\traptor\tO\t-\t20260101\t-",
            f"9606\t64223\tMLST8\t-\tGbetaL\tEnsembl:{MLST8_H}|HGNC:HGNC:24825\t16\t16p13\tMLST8\tprotein-coding\tMLST8\tMLST8\tO\t-\t20260101\t-",
        ],
    )
    gz(
        "Mus_musculus.GRCm39.116.gtf.gz",
        [f'1\tens\tgene\t1\t10\t.\t+\t.\tgene_id "{MTOR_M}"; gene_name "Mtor"; gene_biotype "protein_coding";'],
    )
    compara_rows = [
        "gene_stable_id\tprotein_stable_id\tspecies\tidentity\thomology_type\thomology_gene_stable_id\t"
        "homology_protein_stable_id\thomology_species\thomology_identity\tdn\tds\tgoc_score\twga_coverage\t"
        "is_high_confidence\thomology_id",
        f"{MTOR_M}\tMP1\tmus_musculus\t99\tortholog_one2one\t{MTOR_H}\tHP1\thomo_sapiens\t99\tNULL\tNULL\t100\t100.0\t1\t1",
    ]
    gz("compara/homo_sapiens/Compara.116.protein_default.homologies.tsv.gz", compara_rows)
    gz("compara/mus_musculus/Compara.116.protein_default.homologies.tsv.gz", compara_rows)

    with zipfile.ZipFile(raw / "taxdmp_2026-12-01.zip", "w") as z:
        z.writestr("nodes.dmp", "9606\t|\t1\t|\tspecies\t|\n10090\t|\t1\t|\tspecies\t|\n")
        z.writestr(
            "names.dmp",
            "9606\t|\tHomo sapiens\t|\t\t|\tscientific name\t|\n10090\t|\tMus musculus\t|\t\t|\tscientific name\t|\n",
        )

    obo = "format-version: 1.2\ndata-version: test\n\n[Term]\nid: {id}\nname: {name}\n{extra}\n"
    for fname, (tid, lbl, extra) in {
        "uberon-basic.obo": ("UBERON:0000001", "test organ", ""),
        "po.obo": ("PO:0025131", "plant anatomical entity", ""),
        "wbbt.obo": ("WBbt:0005745", "pseudocoelom", ""),
        "cl-basic.obo": ("CL:0000001", "test cell", ""),
        "mondo.obo": ("MONDO:0000001", "test disease", ""),
        "mp.obo": ("MP:0000001", "test phenotype", ""),
        "obi.obo": ("OBI:0000001", "test assay", "is_a: OBI:0000070"),
        "efo.obo": ("EFO:0000001", "test efo assay", "is_a: OBI:0000070"),
        "chmo.obo": ("CHMO:0001736", "gc-fid", "is_a: OBI:0000070"),
    }.items():
        plain(fname, [obo.format(id=tid, name=lbl, extra=extra)])
    (raw / "stato").mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(raw / "stato" / "2026-04-20.zip", "w") as z:
        z.writestr("2026-04-20/stato.obo", obo.format(id="STATO:0000108", name="linear regression", extra="is_a: OBI:0200000"))
    (raw / "ncit").mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(raw / "ncit" / "Thesaurus_26.11e.FLAT.zip", "w") as z:
        z.writestr("Thesaurus.txt", "C19815\thttp://ncicb.nci.nih.gov/xml/owl/EVS/Thesaurus.owl#C19815\tC19770\tTUNEL Assay\tMethod\tTUNEL Assay\t\tLaboratory Procedure\tCTRP\n")
    (raw / "mesh").mkdir(parents=True, exist_ok=True)
    with gzip.open(raw / "mesh" / "desc2026.gz", "wt", encoding="utf-8") as f:
        f.write('<DescriptorRecordSet><DescriptorRecord><DescriptorUI>D008062</DescriptorUI><DescriptorName><String>Lipofuscin</String></DescriptorName><ConceptList><Concept><TermList><Term><String>Lipofuscin</String></Term></TermList></Concept></ConceptList></DescriptorRecord></DescriptorRecordSet>\n')
    gz(
        "chebi.obo.gz",
        [
            obo.format(id="CHEBI:1", name="test chemical", extra="subset: 3:STAR"),
            "[Term]\nid: CHEBI:5298\nname: genipin\nsubset: 2:STAR\n",
            "[Term]\nid: CHEBI:95010\nname: VER155008\nsubset: 2:STAR\n",
            "[Term]\nid: CHEBI:135005\nname: milnacipran\nsubset: 2:STAR\n",
            "[Term]\nid: CHEBI:136040\nname: levomilnacipran\nsubset: 2:STAR\n",
        ],
    )

    if include_f2_builder_cases:
        plain("famplex/0.0.5/entities.csv", ["mTORC1", "TORC_SUPER", "DUP_FAM"])
        plain(
            "famplex/0.0.5/relations.csv",
            [
                "HGNC,MTOR,partof,FPLX,mTORC1",
                "FPLX,mTORC1,isa,FPLX,TORC_SUPER",
                "HGNC,DUPSYM,isa,FPLX,DUP_FAM",
            ],
        )
        plain("famplex/0.0.5/equivalences.csv", ["GO,GO:0031931,mTORC1", "GO,GO:0000999,mTORC1"])
    else:
        plain("famplex/0.0.5/entities.csv", ["mTORC1"])
        plain("famplex/0.0.5/relations.csv", ["HGNC,MTOR,partof,FPLX,mTORC1", "HGNC,RPTOR,partof,FPLX,mTORC1"])
        plain("famplex/0.0.5/equivalences.csv", ["GO,GO:0031931,mTORC1"])
    plain("famplex/0.0.5/grounding_map.csv", ["mTORC1,FPLX,mTORC1,,,,"])

    cp_rows = [
        "#Complex ac\tRecommended name\tAliases for complex\tTaxonomy identifier\tIdentifiers (and stoichiometry) of molecules in complex\tEvidence Code\tExperimental evidence\tGo Annotations\tCross references\tDescription\tComplex properties\tComplex assembly\tLigand\tDisease\tAgonist\tAntagonist\tComment\tSource\tExpanded participant list",
        "CPX-503\tmTORC1 complex\tMammalian TORC1\t9606\tP42345(2)|Q8N122(2)\tECO:0000353\t-\tGO:0031931(TORC1 complex)\t-\tdesc\tprop\tHeterodimer\t-\t-\t-\t-\t-\tintact\tP42345(2)|Q8N122(2)",
    ]
    if include_f2_builder_cases:
        # Unbracketed shared accession Q8N122 -> paralog_subunit (r4b_shared_accession_keeps_subunit_role);
        # Bracketed single-gene accession [P42345,Q99999] -> paralog_subunit (b_cp_paralog_role_lost).
        cp_rows.append(
            "CPX-PARA\tParalog complex\t-\t9606\t[P42345,Q99999](1)\tECO:0000353\t-\t-\t-\tdesc\tprop\tMonomer\t-\t-\t-\t-\t-\tintact\t[P42345,Q99999](1)"
        )
    plain("complex_portal/9606.tsv", cp_rows)

    plain(
        "go-basic.obo",
        [
            "format-version: 1.2\ndata-version: releases/2026-07-26\nproperty_value: terms:license http://creativecommons.org/licenses/by/4.0/\n\n"
            "[Term]\nid: GO:0008150\nname: biological_process\nnamespace: biological_process\n\n"
            "[Term]\nid: GO:0032008\nname: positive regulation of TOR signaling\nnamespace: biological_process\nis_a: GO:0008150 ! biological_process\n\n"
            "[Term]\nid: GO:0032991\nname: protein-containing complex\nnamespace: cellular_component\n\n"
            "[Term]\nid: GO:0031931\nname: TORC1 complex\nnamespace: cellular_component\nis_a: GO:0032991 ! protein-containing complex\n\n"
            "[Term]\nid: GO:0099901\nname: child process\nnamespace: biological_process\nrelationship: part_of GO:0032008 ! positive regulation of TOR signaling\n"
        ],
    )
    gz(
        "goa_human.gaf.gz",
        [
            "!gaf-version: 2.2",
            "UniProtKB\tP42345\tMTOR\tinvolved_in\tGO:0032008\tFAKE_REF:1\tIDA\t\tP\tmTOR\tMTOR\tprotein\ttaxon:9606\t20260101\tUniProt\t\t",
            "UniProtKB\tP42345\tMTOR\tinvolved_in\tGO:0099901\tFAKE_REF:2\tIDA\t\tP\tmTOR\tMTOR\tprotein\ttaxon:9606\t20260101\tUniProt\t\t",
            "UniProtKB\tQ8N122\tRPTOR\tpart_of\tGO:0099901\tFAKE_REF:3\tIDA\t\tP\traptor\tRPTOR\tprotein\ttaxon:9606\t20260101\tUniProt\t\t",
        ],
    )
    plain("reactome/98/ReactomePathways.txt", ["R-HSA-166208\tmTORC1-mediated signalling\tHomo sapiens"])
    plain("reactome/98/ReactomePathwaysRelation.txt", [])
    with zipfile.ZipFile(raw / "reactome/98/ReactomePathways.gmt.zip", "w") as z:
        z.writestr("ReactomePathways.gmt", "mTORC1-mediated signalling\tR-HSA-166208\tMTOR\n")
    plain(
        "cellosaurus.obo",
        [
            "format-version: 1.2\ndata-version: 57.0\n\n"
            "[Term]\nid: CVCL_2119\nname: MOLM-13\nxref: NCBI_TaxID:9606 ! Homo sapiens\n"
        ],
    )

    log = {
        src["key"]: {"retrieved": "2026-12-03", "bytes": 1, "sha256": builder.sha256(builder._path(sources, src))}
        for src in builder.all_sources(cfg)
    }
    (sources / "downloads.json").write_text(json.dumps(log), encoding="utf-8")

    out = root / "built"
    builder.build(sources, cfg, out)
    (out / "curated_synonyms.yaml").write_text(
        yaml.safe_dump({"schema_version": "0.1", "synonyms": []}), encoding="utf-8"
    )
    return out


def _tamper_built(
    built_dir: Path,
    dest: Path,
    *,
    extra_sets: list[dict] = (),
    extra_terms: list[dict] = (),
    extra_members: list[str] = (),
) -> Path:
    shutil.copytree(built_dir, dest, ignore=shutil.ignore_patterns("build", "registry_v1_taxonomy.jsonl.gz"))
    manifest_path = dest / "registry_v1_sources.yaml"
    m = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))

    if extra_sets:
        sets_path = dest / "registry_v1_sets.jsonl.gz"
        with gzip.open(sets_path, "rt", encoding="utf-8") as f:
            lines = f.read().splitlines()
        with gzip.open(sets_path, "wt", encoding="utf-8") as f:
            f.write("\n".join([*lines, *(json.dumps(s, separators=(",", ":")) for s in extra_sets)]) + "\n")
        m["set_terms"]["sha256"] = hashlib.sha256(sets_path.read_bytes()).hexdigest()
        m["set_terms"]["terms"] += len(extra_sets)

    if extra_terms:
        snap_path = dest / "registry_v1_terms.jsonl.gz"
        with gzip.open(snap_path, "rt", encoding="utf-8") as f:
            lines = f.read().splitlines()
        with gzip.open(snap_path, "wt", encoding="utf-8") as f:
            f.write("\n".join([*lines, *(json.dumps(t, separators=(",", ":")) for t in extra_terms)]) + "\n")
        m["snapshot"]["sha256"] = hashlib.sha256(snap_path.read_bytes()).hexdigest()
        m["snapshot"]["terms"] += len(extra_terms)

    if extra_members:
        members_path = dest / "registry_v1_set_members.tsv.gz"
        with gzip.open(members_path, "rt", encoding="utf-8") as f:
            lines = f.read().splitlines()
        with gzip.open(members_path, "wt", encoding="utf-8") as f:
            f.write("\n".join([*lines, *extra_members]) + "\n")
        m["set_members"]["sha256"] = hashlib.sha256(members_path.read_bytes()).hexdigest()
        m["set_members"]["relations"] += len(extra_members)

    manifest_path.write_text(yaml.safe_dump(m, sort_keys=False), encoding="utf-8")
    return dest


def test_f4_map_features_only_maps_own_species_genes_real_registry(
    session_reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sdk._Registry, "load", classmethod(lambda cls, *_a, **_kw: session_reg))

    # Human dataset: own-species genes resolve; set terms, cell lines, chemicals, diseases, and mouse genes stay UNRESOLVED.
    human_inputs = [
        "TP53",
        "MTOR",
        "mTORC1",
        "FPLX:mTORC1",
        "CPX-503",
        "autophagy",
        "GO:0006914",
        "R-HSA-166208",
        "HeLa",
        "CVCL_0030",
        "CVCL_HF85",
        "AP-1",
        "B1",
        "rapamycin",
        "CHEBI:9168",
        "Alzheimer disease",
        "MONDO:0004975",
        "Gm10156",
        TRP53_M,
    ]
    h_map, h_rate = sdk.map_features(human_inputs, taxon=HUMAN)
    assert h_map["TP53"] == "ENSG00000141510"
    assert h_map["MTOR"] == MTOR_H
    for non_gene in human_inputs[2:]:
        assert h_map[non_gene] == f"UNRESOLVED:{non_gene}", (non_gene, h_map[non_gene])
    assert h_rate == pytest.approx(2 / len(human_inputs))

    # Mouse dataset: own-species genes resolve; human IDs and set/cell-line labels stay UNRESOLVED.
    mouse_inputs = ["Atf4", "Trp53", "ENSG00000141510", "mTORC1", "FPLX:mTORC1", "CPX-503", "HeLa", "CVCL_A2ID", "GO:0006914"]
    m_map, m_rate = sdk.map_features(mouse_inputs, taxon=MOUSE)
    assert m_map["Atf4"] == ATF4_M
    assert m_map["Trp53"] == TRP53_M
    for non_mouse in mouse_inputs[2:]:
        assert m_map[non_mouse] == f"UNRESOLVED:{non_mouse}", (non_mouse, m_map[non_mouse])
    assert m_rate == pytest.approx(2 / len(mouse_inputs))

    # Species without a gene table (Xenopus laevis): nothing resolves to sets, cell lines, or other taxa's genes.
    xen_inputs = ["TP53", "mTORC1", "AKT", "ERK", "HeLa", "autophagy", "CPX-503", "FPLX:mTORC1", "CVCL_0030"]
    x_map, x_rate = sdk.map_features(xen_inputs, taxon=XENOPUS)
    assert x_map == {x: f"UNRESOLVED:{x}" for x in xen_inputs}
    assert x_rate == 0.0


def test_f4_map_features_synthetic_type_and_taxon_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeReg:
        terms = {
            "FPLX:mTORC1": {"id": "FPLX:mTORC1", "type": "complex", "name": "mTORC1", "synonyms": ["TORC1"]},
            "CVCL_FAKE": {"id": "CVCL_FAKE", "type": "cell_line", "taxon": HUMAN, "name": "Trp53", "synonyms": ["CL_SYN"]},
            "CHEBI:1": {"id": "CHEBI:1", "type": "chemical", "name": "glucose", "synonyms": ["Glc"]},
            "ENSG00000141510": {"id": "ENSG00000141510", "type": "gene", "taxon": HUMAN, "name": "TP53", "synonyms": ["p53"]},
            "ENSMUSG00000059552": {"id": "ENSMUSG00000059552", "type": "gene", "taxon": MOUSE, "name": "Trp53", "synonyms": ["p53"]},
            "GENE_NOTAX": {"id": "GENE_NOTAX", "type": "gene", "name": "OrphanGene", "synonyms": []},
        }

    monkeypatch.setattr(sdk._Registry, "load", classmethod(lambda cls, *_a, **_kw: _FakeReg()))
    mp, rate = sdk.map_features(["TP53", "Trp53", "mTORC1", "glucose", "CL_SYN", "OrphanGene"], taxon=HUMAN)
    assert mp == {
        "TP53": "ENSG00000141510",
        "Trp53": "UNRESOLVED:Trp53",
        "mTORC1": "UNRESOLVED:mTORC1",
        "glucose": "UNRESOLVED:glucose",
        "CL_SYN": "UNRESOLVED:CL_SYN",
        "OrphanGene": "UNRESOLVED:OrphanGene",
    }
    assert rate == pytest.approx(1 / 6)


def test_f1_lookup_pool_tier_sql_ordering_cell_line_grouping_and_kind_validation(tmp_path: Path) -> None:
    base_built = _build_mini_sources(tmp_path / "base", include_f2_builder_cases=False)
    base_reg = Registry.load(REPO_ROOT, data_dir=base_built)
    n_pool_ties = len(base_reg._seed) + 25
    base_reg.close()

    # Overfill the SQLite candidate pool with tied complexes so SQL-level tier ordering (tr) decides whether ZZZ_POOL:DISEASE survives.
    extra_sets = [
        {
            "id": f"AAA_POOL:{i:04d}",
            "type": "complex",
            "name": "POOL_TIE_LABEL",
            "source": "fake 1.0",
            "licence": "CC0 1.0",
            "licence_layer": "open_core",
            "synonyms": [],
        }
        for i in range(n_pool_ties)
    ]
    extra_sets.append(
        {
            "id": "AAA_CL:GROUP_TEST",
            "type": "cell_line",
            "taxon": HUMAN,
            "name": "CL_VS_GENE_TIE",
            "source": "fake 1.0",
            "licence": "CC BY 4.0",
            "licence_layer": "open_core",
            "synonyms": [],
        }
    )
    extra_terms = [
        {
            "id": "ZZZ_POOL:DISEASE",
            "type": "disease",
            "name": "POOL_TIE_LABEL",
            "source": "fake 1.0",
            "synonyms": [],
        },
        {
            "id": "ENSG00000999010",
            "type": "gene",
            "taxon": HUMAN,
            "name": "CLGENE1",
            "source": "Ensembl 116",
            "synonyms": ["CL_VS_GENE_TIE"],
        },
        {
            "id": "ENSG00000999011",
            "type": "gene",
            "taxon": HUMAN,
            "name": "SEEDCLGENE",
            "source": "Ensembl 116",
            "synonyms": ["SEED_CL_VS_GENE"],
        },
    ]
    tampered = _tamper_built(base_built, tmp_path / "reg", extra_sets=extra_sets, extra_terms=extra_terms)
    reg = Registry.load(REPO_ROOT, data_dir=tampered)
    try:
        # Kills r4_pool_tier_dropped and r4_sql_sets_before_ontology
        pool_hits = reg.lookup("POOL_TIE_LABEL", taxon=HUMAN, limit=1)
        assert [h["id"] for h in pool_hits] == ["ZZZ_POOL:DISEASE"]

        # Kills r4_cell_lines_in_species_group: without taxon, cell_line sits in None group after HUMAN gene even at exact name vs synonym
        cl_hits = reg.lookup("CL_VS_GENE_TIE", limit=1)
        assert [h["id"] for h in cl_hits] == ["ENSG00000999010"]

        # Kills r4_seed_nongene_keeps_taxon_group: seed non-gene carrying taxon stays in None group after HUMAN gene
        reg._seed["SEED_CL:TAX_TEST"] = {
            "id": "SEED_CL:TAX_TEST",
            "type": "cell_line",
            "taxon": HUMAN,
            "name": "SEED_CL_VS_GENE",
            "synonyms": [],
        }
        seed_hits = reg.lookup("SEED_CL_VS_GENE", limit=1)
        assert [h["id"] for h in seed_hits] == ["ENSG00000999011"]

        # Kills r4_kind_list_not_validated: invalid kind inside a collection raises ValueError
        with pytest.raises(ValueError, match="kind must be one of"):
            reg.lookup("mTORC1", kind={"gene", "FAKE_kind"})
    finally:
        reg.close()


def test_f2_registry_and_rollup_edge_cases(tmp_path: Path) -> None:
    base_built = _build_mini_sources(tmp_path / "base", include_f2_builder_cases=False)
    # Give GO:0032008 a direct subunit row for RPTOR_H alongside propagated goa_human from GO:0099901
    tampered = _tamper_built(
        base_built,
        tmp_path / "reg",
        extra_members=[
            f"GO:0032008\t{RPTOR_H}\tsubunit\t1\tcomplex_portal\t2026-11-20\tCC0 1.0\topen_core",
        ],
    )
    reg = Registry.load(REPO_ROOT, data_dir=tampered)
    try:
        # Kills r4_members_propagated_overrides_direct: direct (MTOR_H, goa_human) on GO:0032008 is NOT overwritten by child GO:0099901
        by_gene = {m["gene_id"]: m for m in reg.members_of("GO:0032008")}
        assert by_gene[MTOR_H]["member_role"] == "annotated_gene"
        assert by_gene[RPTOR_H]["member_role"] in {"subunit", "transitive_annotated_gene"}

        # Kills r4_rollup_includes_annotation_links: CPX-503 has go_annotations=['GO:0031931'] and NO xrefs
        obs = pd.DataFrame([_obs_row("FAKE_C1", MTOR_H), _obs_row("FAKE_C1", RPTOR_H)])
        cpx_rollup = compile_set_evidence("CPX-503", obs, reg=reg)
        assert cpx_rollup["equivalent_set_ids"] == []

        # Kills r4_propagated_role_outranks_subunit: direct subunit (priority 0) outranks transitive_annotated_gene (priority 6)
        go_rollup = compile_set_evidence("GO:0032008", obs, reg=reg)
        by_hgid = {m["human_gene_id"]: m for m in go_rollup["by_contrast"][0]["measured_members"]}
        assert by_hgid[RPTOR_H]["member_role"] == "subunit"
    finally:
        reg.close()

    # Inject dangling SQL rows directly to verify runtime guards on equivalents_of and members_of
    # (kills r4_equiv_unknown_root_not_empty and r4_members_nonset_root_accepted).
    idx_path = tampered / "build" / "registry_v1.sqlite"
    conn = sqlite3.connect(idx_path)
    try:
        conn.execute("INSERT INTO term_equivalences VALUES ('FAKE_SET:GHOST', 'FPLX:mTORC1', 'equivalence')")
        conn.execute(
            "INSERT INTO set_members VALUES ('MONDO:0000001', ?, 'subunit', '1', 'fake', '1.0', 'CC0 1.0', 'open_core')",
            (MTOR_H,),
        )
        conn.commit()
    finally:
        conn.close()

    reg_sql = Registry.load(REPO_ROOT, data_dir=tampered)
    try:
        assert reg_sql.equivalents_of("FAKE_SET:GHOST") == []
        assert reg_sql.members_of("MONDO:0000001") == []
    finally:
        reg_sql.close()


def test_f2_builder_symbol_paralog_equivalence_and_famplex_hierarchy(tmp_path: Path) -> None:
    out = _build_mini_sources(tmp_path / "f2_builder", include_f2_builder_cases=True)
    built_manifest = yaml.safe_load((out / "registry_v1_sources.yaml").read_text(encoding="utf-8"))

    # Kills r4b_eq_target_missing_not_named
    assert built_manifest["exclusions"].get("famplex_equivalences: equivalence target not in kept set terms") == 1
    with gzip.open(out / "registry_v1_exclusions.tsv.gz", "rt", encoding="utf-8") as f:
        excl_rows = [line.rstrip("\n").split("\t") for line in f]
    assert ["famplex_equivalences", "FPLX:mTORC1<->GO:0000999", "equivalence target not in kept set terms"] in excl_rows

    reg = Registry.load(REPO_ROOT, data_dir=out)
    try:
        # Kills r4b_symbol_first_gene_only
        assert {m["gene_id"] for m in reg.members_of("FPLX:DUP_FAM")} == {"ENSG00000999002", "ENSG00000999004"}

        # Kills r4b_shared_accession_keeps_subunit_role (unbracketed Q8N122 maps to 2 genes -> paralog_subunit)
        cpx_roles = {m["gene_id"]: m["member_role"] for m in reg.members_of("CPX-503")}
        assert cpx_roles == {
            MTOR_H: "subunit",
            RPTOR_H: "paralog_subunit",
            "ENSG00000999001": "paralog_subunit",
        }

        # Kills b_cp_paralog_role_lost (bracketed [P42345,Q99999] where P42345 maps to 1 gene -> paralog_subunit)
        para_roles = {m["gene_id"]: m["member_role"] for m in reg.members_of("CPX-PARA")}
        assert para_roles == {MTOR_H: "paralog_subunit"}

        # Kills r4b_famplex_isa_parent_of_complex_is_family and r4b_famplex_transitive_role_always_isa
        torc_super = reg.get("FPLX:TORC_SUPER")
        assert torc_super is not None and torc_super["type"] == "complex"
        super_mems = {m["gene_id"]: m["member_role"] for m in reg.members_of("FPLX:TORC_SUPER")}
        assert super_mems == {MTOR_H: "transitive_partof"}
    finally:
        reg.close()


def test_f8_index_format_8_and_registry_release_bundle(tmp_path: Path) -> None:
    assert INDEX_FORMAT == "8"
    out = _build_mini_sources(tmp_path / "f8_src", include_f2_builder_cases=False)
    bundle = build_registry_release_bundle(tmp_path / "bundle", repo_root=REPO_ROOT, data_dir=out)
    assert bundle["index_format"] == "8"
    assert bundle["snapshot_sha256_format"].endswith(":format8")
