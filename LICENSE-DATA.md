# Data licence

The data in this repository's open core is licensed under the Creative Commons Attribution 4.0 International licence (CC BY 4.0): https://creativecommons.org/licenses/by/4.0/

The code is licensed separately under the MIT licence. See `LICENSE`.

## Contributor licence

By opening a pull request under `papers/`, `registry/`, `schema/`, `concepts/`, or `signatures/`, contributors license their contribution to this project under CC BY 4.0 (`LICENSE-DATA.md`). Code contributions (including scripts, tooling, and dataset adapters) are licensed under the MIT licence (`LICENSE`).

Short quoted sentences copied from open-access reuse papers into `papers/` remain the authors' text under each paper's own licence and are not relicensed by the contributor.

## What the open core covers

- Records written for this project: papers' metadata, experiments, claims, links, dataset manifests, contrasts, and the observations computed from them.
- The registry snapshot in `registry/`, including `registry/seed_terms.yaml`. It is built from third-party sources, each under its own terms. Their releases and licences are listed in `registry/registry_v1_sources.yaml`, and their attribution requirements continue to apply.

## What it does not cover

- Paper text. Open-access reuse entries (`CC0` or `CC BY`, `access_status: open_access_reuse`) store short quoted sentences as locators for claims; those sentences remain the authors' text under each paper's own licence, with attribution owed to the authors. Non-reuse and `CC BY-SA` entries (`free_to_read_no_reuse` and `closed_access`) store no quotes — only sentence hashes (`sentence_sha256`) and short anchors (`short_anchor`).
- Imported sources under share-alike or non-commercial terms. These are kept in separate, labelled layers, each under its source's own licence, and are not merged into the open core.
- Third-party data that a dataset adapter reads. It stays under the terms of the repository it was deposited in.
- Data imported from Open Targets. The platform's own scores are CC0 1.0, but each evidence source keeps its own
  licence. `src/a4b/open_targets_sources.tsv` puts each source in a layer: `open_core`, `share_alike`, `restricted`
  (for example, no commercial use) or `unreviewed` (licence not yet read). Only `open_core` rows belong to the open
  core. The small Open Targets extracts in `tests/fixtures/kan123_open_targets_raw/` are test fixtures and stay under
  each source's own terms.

## Third-party registry terms under other licences

- **Experimental Factor Ontology (EFO, Apache 2.0):** The registry in `registry/` (including `registry/seed_terms.yaml`) holds assay terms from EFO, release v3.96.0 (https://www.ebi.ac.uk/efo/), converted to this project's format. EFO is licensed under the Apache License, Version 2.0 (https://www.apache.org/licenses/LICENSE-2.0). Those terms are distributed under that licence, not CC BY 4.0.
- **Uberon (UBERON, CC BY 3.0):** The registry in `registry/` (including `registry/seed_terms.yaml`) holds anatomy terms from Uberon, release `uberon/releases/2026-11-05/uberon-basic.owl` (https://github.com/obophenotype/uberon), converted to this project's format. Uberon is licensed under CC BY 3.0 (https://creativecommons.org/licenses/by/3.0/). Those terms are distributed under that licence, not CC BY 4.0.
- **STATO (CC BY 3.0):** The registry in `registry/` holds statistical and data-transformation terms (`STATO:*` with ancestor `OBI:0000070` or `OBI:0200000`) from STATO, release `stato/releases/2026-04-20/stato.owl` (`https://github.com/ISA-tools/stato`), converted to this project's format. STATO is licensed under CC BY 3.0 (`http://creativecommons.org/licenses/by/3.0/`). Those terms are distributed under that licence, not CC BY 4.0.

## Attribution

Cite the project and, where a record comes from an imported source, that source and its release:

- **IMPC (CC BY 4.0):** Mouse phenotype evidence from the International Mouse Phenotyping Consortium (IMPC, `www.mousephenotype.org`), CC BY 4.0 (`https://creativecommons.org/licenses/by/4.0/`), as scored by Open Targets; scores reformatted, not otherwise changed. See Wilson et al. 2025, *Nucleic Acids Res.*, `doi:10.1093/nar/gkaf1148`.
- **Open Targets upstream open-core sources (release 26.09):** Gene-disease evidence from Open Targets Platform release 26.09 (`platform.opentargets.org`), drawn from UniProt, Orphanet, GTEx, DICE, ClinVar (NCBI/EMBL-EBI), ClinicalTrials.gov (AACT, NLM), EMA and PMDA. Each source keeps its own terms, shown per row in the `licence` field. Reformatted; data were edited.
- **Open Targets Platform (CC0 1.0):** Open Targets Platform, CC0 1.0. Cite Open Targets (`https://platform-docs.opentargets.org/citation`, Suveges et al. 2026, *Nucleic Acids Res.*, `doi:10.1093/nar/gkag1232`).
- **Plant Ontology (PO, CC BY 4.0):** Plant anatomical entity terms (`PO:*`) imported from Plant Ontology `releases/2026-01-09` (`https://github.com/Planteome/plant-ontology`), licensed under CC BY 4.0 (`http://creativecommons.org/licenses/by/4.0/`).
- **C. elegans Gross Anatomy Ontology (WBbt, CC BY 4.0):** *Caenorhabditis elegans* anatomical terms (`WBbt:*`) imported from WormBase Anatomy `releases/2025-08-19` (`https://github.com/obophenotype/c-elegans-gross-anatomy-ontology`), licensed under CC BY 4.0 (`http://creativecommons.org/licenses/by/4.0/`).
- **ChEBI (CC BY 4.0):** Chemical entities (`CHEBI:*`), including 3-star curated compounds and vetted 2-star open-core inclusions (`CHEBI:5298` genipin, `CHEBI:95010` VER155008, `CHEBI:135005` milnacipran, `CHEBI:136040` levomilnacipran), imported under CC BY 4.0.
- **CHMO (CC BY 4.0):** Chemical Methods Ontology assay terms (`CHMO:*` with ancestor `OBI:0000070`) imported from CHMO `releases/2026-10-26` (`https://github.com/rsc-ontology/rsc-cmo`), licensed under CC BY 4.0 (`https://creativecommons.org/licenses/by/4.0/`).
- **NCI Thesaurus (NCIT, CC BY 4.0):** Vetted assay subset (`NCIT:C19815` *TdT-Mediated dUTP Nick End Labeling Assay*) imported from NCI Thesaurus release `26.11e` (`https://evs.nci.nih.gov/ftp1/NCI_Thesaurus/`), licensed under CC BY 4.0 (`https://creativecommons.org/licenses/by/4.0/`). "NCI Thesaurus" is a trademark of the National Cancer Institute.
- **NLM MeSH (MeSH 2026, U.S. National Library of Medicine Terms and Conditions):** Vetted chemical pigment entry (`MeSH:D008062` *Lipofuscin*) imported from NLM Medical Subject Headings `desc2026.gz` (`https://nlmpubs.nlm.nih.gov/projects/mesh/MESH_FILES/xmlmesh/`), Courtesy of the U.S. National Library of Medicine (`https://www.nlm.nih.gov/databases/download/terms_and_conditions_mesh.html`; MeSH 2026 release, no endorsement implied).
- ***Oryza sativa* Japonica Group gene table (Ensembl Plants / RAP-DB):** `NCBITaxon:39947` (`IRGSP-1.0`) gene table imported from Ensembl Genomes Plants release 63 (`https://plants.ensembl.org/info/about/legal/disclaimer.html`); upstream annotations from the Rice Annotation Project Database (RAP-DB, NARO, `https://rapdb.dna.naro.go.jp/`), whose pages state "All Rights Reserved" with no reuse licence found, redistributed by Ensembl Plants under its disclaimer.
- ***Schizosaccharomyces pombe* gene table (Ensembl Fungi / PomBase, CC BY 4.0):** `NCBITaxon:4896` (`ASM294v2`) gene table imported from Ensembl Genomes Fungi release 63 (`https://fungi.ensembl.org/info/about/legal/disclaimer.html`); upstream curated annotations from PomBase (`https://www.pombase.org/`), licensed under CC BY 4.0 (`https://creativecommons.org/licenses/by/4.0/`).
- ***Escherichia coli* gene table (Ensembl Bacteria / INSDC-ENA):** `NCBITaxon:562` (`ASM584v2`, K-12 MG1655) gene table imported from Ensembl Genomes Bacteria release 63 (`https://bacteria.ensembl.org/info/about/legal/disclaimer.html`); upstream genome annotation from INSDC/ENA (`U00096.3` / `GCA_000005845.2`, University of Wisconsin *E. coli* Genome Project), redistributed by Ensembl Bacteria under its disclaimer, with NCBI Gene symbols and EcoCyc cross-references (`Escherichia_coli_str._K-12_substr._MG1655.gene_info.gz`).
- **NCBI Gene Expression Omnibus (GEO, public domain / NLM Data Policies):** Series matrix, supplementary count, and platform annotation (`.annot.gz`) inputs referenced by Route B (`licence: NCBI-GEO`, `https://ftp.ncbi.nlm.nih.gov/geo/`) and Route C `geo_rnaseq_counts` (`https://www.ncbi.nlm.nih.gov/geo/download/?type=rnaseq_counts`) are public repository data hosted by NCBI/NLM without copyright restrictions placed by NLM (`https://www.ncbi.nlm.nih.gov/home/about/policies/`). Downstream summary vectors computed from GEO series cite the respective GEO accession (`GSE*`) and original depositor study.
