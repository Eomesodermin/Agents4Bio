# Agents for Biology (Biology, Revisited): Project Plan (v5)

*Version 5, Dec 2, 2026. It replaces v4. The change from v4 is in "What Changed on Dec 2, 2026" and in the stages. Every component carries a status: **Built** (on the main branch, with tests), **Partly built** (works in part, and the gap is named), **In review** (on a branch and not yet merged, so it may still change), or **Planned**. The statuses were checked against the main branch at commit `f9fb938` on Dec 2, 2026.*

## Summary

Agents for Biology (tagline: *Biology, Revisited*) is an open, agent-built map of biology that puts what papers claim next to what deposited data shows. The goal is a map a scientist can query: take a disease and see the tissues and cell types it affects, the genes that regulate it or are associated with it, and the drugs that act on those genes. Contributors point their own coding agents at papers and datasets. Deterministic checks and fixed house models, not manual code review, verify the data wiring and compute effect sizes for every measured feature.

Maps of diseases, genes and drugs already exist. The project imports one as a backbone and contributes the evidence layer on its edges: which paper claims the edge, in which tissue or cell type, with what sample size, and whether the deposited data supports it when re-analysed.

The map has three linked layers of its own, and a fourth that is imported:

1. **Claims.** Structured statements extracted from papers (molecular, physiological, clinical, organismal, or behavioral), each tied to an exact location in the text and to the specific experiment that backs it.
2. **Observations.** Unthresholded effect sizes, standard errors, and standardized z-statistics for every feature measured in a comparison, computed from deposited data or harmonized from author summary tables. Observations publish immediately once computational and structural checks pass.
3. **Links.** Explicit mappings showing which observations test which claims, graded separately (`proposed` $\to$ `rubric_confirmed` $\to$ `disputed`), and how the estimate behaves across a fixed panel of statistical models.
4. **Imported assertions and levels.** Edges and expression levels taken from existing resources, each labelled with its source, release and licence layer. They are statements to be tested, never constraints on the schema.

### Direction (set by the owner on Dec 1, 2026)

- **The goal is a queryable map.** Take a disease and see the tissues and cell types it affects, the genes that regulate it or are associated with it, and the drugs that act on those genes.
- **Backbone plus evidence.** Maps of diseases, genes and drugs already exist. The project imports one as a backbone and contributes the evidence layer on its edges: which paper claims the edge, in which tissue or cell type, with what sample size, and whether the deposited data supports it when re-analysed.
- **The backbone does not limit the map.** The project's own records stay the master model. An imported edge enters as a labelled, testable assertion at source tier `T0`, never as a constraint on the schema. Contributors add nodes, edges and kinds of relationship the backbone lacks, and evidence that contradicts it. An entity with no registry ID is kept under its source name, not dropped.
- **First backbone: Open Targets Platform.** It was chosen from a comparison of seven graphs made by a research agent on Dec 1. Its platform data is CC0 (checked on its licence page), but the sources inside it carry their own terms, so every imported row keeps its source and a licence layer (see Sources and Licence Layers). It uses Ensembl gene IDs, and its baseline expression rows carry tissue and cell-type fields (checked against its API). A slice for one disease has been imported (Built). Monarch is the likely second source. No licence for its assembled graph was found.
- **What the backbones lack.** In the seven graphs compared, edges saying which tissue or cell type a disease affects were not found, apart from about 1,000 ontology-derived edges in Monarch (agent-reported). Open Targets has a disease-location field, and it was empty for the four diseases tested on Dec 1 (tuberous sclerosis, type 2 diabetes, Alzheimer disease, Parkinson disease). Specialised resources have not been surveyed yet. This is the part of the goal the evidence layer has to supply.
- **Open core.** The core map stays fully open. The core data is licensed CC BY 4.0, and the code stays MIT. Sources under share-alike or non-commercial terms, and sources whose terms have not been read, sit in separate, labelled layers that are not merged into the core. Open Targets takes its drug mechanisms from ChEMBL (CC BY-SA 3.0), so the drug-target part of the query is a share-alike layer.
- **Agents write the adapters.** Contributors' agents parse the data themselves. Each adapter declares the libraries and readers it used, and the common ones are promoted into the SDK. The code lint therefore cannot be the safety barrier. The sandbox is.
- **Where adapters run.** During development they run on the owner's cluster account as batch jobs, and only adapters written by the owner or the owner's agents run there. Outside contributors' adapters do not run until the service is on the lab server. The public preview is static and runs none.

Also agreed on Dec 1:

- Three named tiers for observations: recomputed from replicate-level data, author-computed summary statistics, and reported in the paper only.
- Re-running the four pilot papers after each batch of tooling, as the measure of progress.
- A spot-check of about 15 of the dry-run claims now, curated databases as a standing answer key when bulk extraction starts, and full hand-reviewed gold entries before outside contributors are scored.
- Choosing later papers by the backbone edges they bear on.
- A contrast with a large one-directional shift is flagged and shown, not refused.
- The schema choices in `docs/schema_design_imports.md`: imported edges and expression levels get their own records, paper evidence connects to imported edges through explicit graded links, "disease affects this tissue" is derived at compile time first, and there is one edges view per licence layer. An imported edge keeps its source's own relationship name, and when a source arrives both directly and through an aggregator the direct import is kept and what is left out is reported. A one-disease trial on tuberous sclerosis runs before any bulk import.
- The seven stages below, in that order.

## What Changed on Dec 2, 2026

Two tests and one real dataset were run and the owner made the decisions below. They change the order of work.

**What the tests showed**

- **The one-disease trial** (`docs/trial_tuberous_sclerosis.md`). Six of the Tsc2 paper's 14 claims linked to the backbone, and no "disease affects this tissue" row could be derived. Two of the four results that would overturn the design happened. The cause was the claims format, not the imports.
- **The fit test on twelve papers** (`docs/schema_fit_test_2026-12-02.md`). Of 116 main findings, none was entered without loss. About half of all identifier slots had no registry term.
- **The first real dataset.** One deposited table took an agent about two and a half hours and then met three gaps in the tooling: a scale the format could not name, a check that failed because the file was not in the repository, and a comparison confounded with sex.

**What the owner decided**

- **A new claims format, version 0.2.** A small core (subject, predicate, object, direction) with structured context around it: a model record that carries the disease it stands for, lists of tissues and cell types, how a perturbation was delivered, typed conditions, a comparison, and a significance field. The design is in `docs/schema_design_claims.md` (Built). The schema files are built and In review.
- **One claim per readout, with no cap.** A table of hundreds of rows is data, not claims.
- **A lookup gives identifiers, and a missing term is registered once.** When two claims count as the same is left to its own later ticket. Until then nothing is merged.
- **Any organism is accepted by its taxonomy identifier,** and gene tables are built from a list of species.
- **Kinds of entity are a fixed list that grows by rule:** a kind is added when three papers have needed it.
- **A conclusion the paper's results back** goes in as an interpretation that lists those results. A variant found in one patient stays out, because the imported databases already hold such observations.
- **A weaker link** from a claim to a disease needs a curated genetic source for the gene, not only a score from animal phenotypes or text mining.
- **Deposited tables that are already normalised get their own scale.** A comparison confounded with sex is flagged and still reported, with sex recorded as inferred when it is.
- **Three levels of checking.** Automatic checks run on every claim. The data is the check where a paper deposited some. A person or a second agent reads a sample only.
- **The process comes before scale.** How one paper is processed, from reading it to analysing its deposited data without reprocessing anything, is to be written down and proven on a small batch before more papers are added. The draft is `docs/PROCEDURE.md`.
- **The website is to be clean and rich, with visuals a visitor can explore.** The first page built was a text report and was not what the owner wanted. The design plan is `docs/WEBSITE_PLAN.md` (In review).
- **Putting a claim next to what the data shows stays the centre of the project.** Design problems found on the way, such as a confound, are noted on the result and are not the aim. Agents read figures as well as text where they can. Every paper lands on the map with its claims and, where they exist, the authors' own results tables, which are labelled as a lower tier. Reanalysis of sample-level data is an upgrade done as its own task for each dataset, and each disease shows how many of its papers have one. A dense paper may be split into slices for several agents after triage by a deterministic tool that reads a fixed triage record, not by the agent itself (not yet built; the first batch is not split, and writes the fixed triage record to test the tool). Tables that a public resource has already processed uniformly are to be used wherever they cover a paper's samples, so that most datasets need no hand-written parser.

**How work is checked now**

Each branch is checked by the orchestrating agent, then read by an independent reviewer agent that is given the code and the ticket and not the builder's conclusions, then checked by a second tool, and merged only on the owner's word. On Dec 2 every branch that went to the independent reviewer came back with real defects.

## Status at a Glance

| Component | Status | Note |
| --- | --- | --- |
| Schema v0.1 | Built | Seven JSON Schema files: paper, experiments, claims, links, contrast, dataset manifest, relay note. |
| Schema v0.2 for papers | In review | The design note (`docs/schema_design_claims.md`) is Built. Paper, experiments, claims and links files, a validator, and a migration from v0.1 that marks what it cannot carry over are In review; the first independent review found several findings could still be written in more than one valid way, and the checker does not read v0.2 yet. |
| Registry v1 | Built | 287,509 terms: human and mouse genes, anatomy, cell types, diseases, assays, chemicals and mouse phenotypes. 25,788 mouse-human ortholog relations. Any organism by taxonomy identifier, and gene tables from a list of species, are In review. Complexes, families and processes are Planned. |
| Checker, layers 0 to 6 | Partly built | All seven layers run. Mandatory checks now run, fail, or report themselves as not run with a reason (including static-only checks when a source file is absent from the repository), and comparisons confounded with sex are flagged with `sex_evidence` required (Built). Remaining gaps: unmapped features are dropped without a record, the minimum of three replicate units per group is a flag and not a block, a minimum feature-mapping rate is not enforced, and quote grounding reads a local text folder. |
| Code lint for adapters | Partly built | Allows only the SDK's readers. A known bypass is open. It will be reworked when adapters may use declared libraries. |
| SDK readers | Built | TSV, CSV, Excel, gzip and other text encodings, with a count of cells that are not numbers. 10x matrices are Planned. |
| House models `m0`, `m1`, `m2` | Partly built | Two-group contrasts on counts, TPM or CPM, log intensities and phenotype measurements. Normalisation for counts is chosen by the data, once per comparison. A scale for tables that are already normalised is In review. The `m2` composition adjustment has a known defect. The authors' own results tables, survival data and covariates set by house rule are Planned. |
| Untrusted parse, trusted model | Built | `a4b parse-dataset` runs the adapter; `a4b model-dataset` checks and models its tables and runs no contributor code. A container definition exists. Running it as a batch job, and time and memory limits, are Planned. |
| Compiler and question view | Built | Compiles to SQLite and prints a text report. Specificity priors are computed from data once five contrasts exist; until then they are seed placeholders. A DuckDB build is Planned. |
| Decoy verification packs | Partly built | The generator and scorer exist. The decoys can still be answered from the repository. |
| CI | Built | Tests on every push and pull request. A content pull request passes a path guard and a two-stage check. It is advisory until branch protection is on. |
| Backbone import, licence layers, disease query | Built for one disease | One disease slice from Open Targets as assertion, evidence and level tables, with one edges view per licence layer. The full import, its repeat for each quarterly release, and the mapping of drug IDs to ChEBI are Planned. |
| Links from paper claims to backbone edges, and the disease view | Built | `a4b disease-view` returns the five parts for one disease, with links computed when the map is compiled. On the one paper entered, 6 of 14 claims link and no "affects" row is produced (see the trial). Follow-up fixes to the disease view (ordering genes on one basis, separating no-effect claims and qualifiers, carrying sources on drugs without targets) are In review. A weaker link by gene alone is Planned. |
| Paper catalogue | Built | Built for one disease: 427 papers with metadata, a status and a rank, and one file per licence view. |
| Preview site | In review | A static, self-contained page for one disease exists as a text report. It is being rebuilt around an interactive map. Nothing is published. |
| Remote `peek`, leases, ticket board, `a4b next`, playbooks in `.agents/skills/` | Planned | Stage 6. A local `a4b peek-file` is Built. |
| Lab server and sandboxed runners for outside adapters | Planned | Stage 6. The host's capabilities are unconfirmed. |
| Canaries, audits, leaderboards, author response | Planned | Stages 6 and 7. |

## What a Finished View Looks Like

The disease view is the query the map exists to answer. It is the pilot's finished page, in place of v3's question page, which the owner decided on Dec 1, 2026. The question view is kept below as a second view and is no longer a gate.

### Disease view (built in Stage 1)

A disease view has five parts: the tissues the disease affects, the cell types it affects, the genes associated with it, the genes that regulate it, and the drugs that act on those genes. `a4b disease-view` (Built) returns all five parts, with links from paper claims to imported edges computed at compile time. In the Stage 1 trial on tuberous sclerosis (Dec 2, 2026), 6 of the Tsc2 paper's 14 claims linked to the backbone and no "disease affects this tissue or cell type" row was produced, which triggered the move to schema v0.2. The lines below are copied from the imported-edges part of the query for tuberous sclerosis, with the open core and the share-alike layer combined. `[...]` marks where lines were left out.

```text
=== MONDO:0001734 in view 'combined' (share_alike: CC BY-SA 3.0) ===

1. GENES ASSOCIATED WITH THE DISEASE: 422 (top 10)
  - TSC2 (ENSG00000103197) rank=0.990 by highest source score in this view, release=26.09: uniprot_variants=0.990, eva=0.950, eva_somatic=0.883, orphanet=0.608, uniprot_literature=0.608
  - TSC1 (ENSG00000165699) rank=0.983 by highest source score in this view, release=26.09: uniprot_variants=0.983, eva=0.949, uniprot_literature=0.608, orphanet=0.608, eva_somatic=0.195
  - BMP4 (ENSG00000125378) rank=0.608 by highest source score in this view, release=26.09: impc=0.608
  [...]

2. DRUGS ACTING ON THESE GENES OR LINKED TO THE DISEASE: 11
  [...]
  - EVEROLIMUS (CHEMBL1908360): disease links [aact (PHASE_1_2/PHASE_2/PHASE_2_3/PHASE_3/PHASE_4), chembl (APPROVAL), ema (APPROVAL), pmda (APPROVAL)]; targets [INHIBITOR FKBP1A (not associated in this view)]
  [...]

3. Expression of associated genes in healthy tissue (baseline levels). This is not a statement that the disease affects these tissues or cell types.
  TSC2 (ENSG00000103197):
    [...]
    gtex [TPM], 51 rows. Tissues: cerebellum (Brain - Cerebellum) 117, cerebellum (Brain - Cerebellar Hemisphere) 88.34, pituitary gland (Pituitary) 83.41, thyroid gland (Thyroid) 77.35, testis (Testis) 75.44. Cell types: none
  [...]
```

Paper evidence supplies what no backbone carries (wired into `a4b disease-view` in Stage 1, and being extended through schema v0.2 in Stage 2):

- **Evidence under each edge.** The paper claims that bear on it, each with its tissue or cell type, its sample size, and whether the deposited data supports it.
- **Tissues and cell types the disease affects.** These rows are derived from the project's own claims and observations. Baseline expression in healthy tissue is shown separately and is not the same statement.
- **Regulation with a direction.** "Gene X regulates the disease process" comes from papers. The backbone holds associations.

Known limits of the imported part, found on Dec 1: everolimus and sirolimus are recorded against FKBP1A, not MTOR; MTOR is linked to tuberous sclerosis only by text mining, in a layer outside the open core; and the gene list is ranked by two different measures, depending on whether a gene's overall score is in the view.

### Question view (Built as a text report, on the demo dataset only)

A question or concept card groups claims and data around one scientific question. The example below is illustrative. Its accessions are shortened and its numbers are not results.

```text
QUESTION: Does mTORC1 inhibition (rapamycin / daf-2 / Rptor-KO) suppress ATF4-target
          amino-acid stress genes and extend organismal survival across tissues & species?

1. AUTHOR CLAIMS & BACKING EXPERIMENTS
   • PMC8412... Fig 2C [Mouse liver, bulk RNA-seq, GSE167...]:
     "Rapamycin decreases hepatic ATF4 target expression (Gdf15, Fgf21, Asns; p < 0.001)"
   • PMC9104... Fig 4A [Mouse sorted hepatocytes, DIA Proteomics, Supp Table S3]:
     "Acute rapamycin reduces ASNS and PSAT1 protein abundance in primary hepatocytes"
   • PMC6219... Fig 1B [C. elegans whole organism, survival log, Table S1]:
     "daf-2(e1370) extends median lifespan by 94%; abolished by daf-16 RNAi"

2. EMPIRICAL COMPARISON ACROSS MODELS (Target example: Asns / ASNS)
   Dataset & Context                  | Repl. Unit  | m0 (Author-like)    | m1 (Replicate + Batch) | m2 (+ Cell Comp.)
   -----------------------------------|-------------|---------------------|------------------------|-------------------
   GSE167... Mouse whole liver (RNA)  | N=5v5 mice  | -1.12 ± 0.18 (p=1e-5)| -1.08 ± 0.21 (p=4e-4)  | -0.95 ± 0.24 [Holds]
   GSE199... Mouse liver scRNA-seq    | N=3v3 mice* | -0.84 ± 0.04 (cells) | -0.81 ± 0.49 (mice)    | n/a (sorted)
     └─ Status: Magnitude preserved (-0.84 -> -0.81), precision low at N=3 animals (not attenuated).
   PXD031... Sorted hepatocyte (Prot) | N=4v4 mice  | -0.76 ± 0.15 (SMD)  | -0.74 ± 0.16 [Holds]   | n/a (purified)

3. LINK AUDIT & TEMPTING MISMATCHES
   • [CONFIRMED LINK] PXD031... (sorted hepatocyte protein) -> tests PMC9104 Fig 4A (exact assay & cell match)
   • [PROXY / MISMATCH FLAGGED] GSE167... (whole-liver RNA) -> proposed for hepatocyte-intrinsic protein claim;
     marked `cross_modality_and_bulk_proxy` (excluded from strict hepatocyte protein meta-analysis).

4. UNMENTIONED IN SOURCE PAPER (High Specificity vs. Background Priors)
   • SLC7A5 (Prot & RNA): z = -5.4 across 3/3 cohorts, specificity_z = +4.1 (not a generic stress gene;
     mentioned in 0 of 3 source papers' text).

CONTRIBUTOR CREDITS ON THIS PAGE:
   • @alice (Claude Code): Mapped 42 animals & batch covariates in GSE167..., enabling 19 claim checks.
   • @bob (Antigravity): Harmonized PXD031... proteomics supplement & verified UniProt IDs.
```

## Core Design Principles

- **Statement and proof are separate.** Humans vet schemas, operational definitions, invariants, and house models once. Deterministic containers check every submission against them.
- **Observations publish immediately; Links earn confirmation separately.** Validated effect vectors become queryable right away. Whether a contrast is a fair test of a paper's claim is a separate `Link` state (`proposed`, `rubric_confirmed`, `proxy_only`, `disputed`).
- **Claims publish immediately; verification is a label.** A claim appears as `unverified` as soon as one contributor submits it. It becomes verified by a machine check against the paper's text (open access) or by a second reader's matching sentence hash (paywalled). Only verified claims drive public claim Rollups. The project never stores paper text: open-access text is fetched at check time and discarded, and paywalled text never leaves the contributor's machine.
- **Magnitude and precision are reported separately.** Never call an unchanged point estimate with a wider confidence interval "attenuated."
- **Hard structural blocks vs. soft biological flags.** Impossible sample counts, checksum mismatches, or non-integer raw counts block merge. Unexpected biology (e.g., weak knockdown depletion or X-chromosome loss in cancer cell lines) merges with a `biological_anomaly` flag for review rather than censoring real biological failures.
- **Scoped finish lines with massive leverage.** Wiring one dataset and **one named comparison** (retaining all measured features) is a complete, mergeable contribution. Follow-up contributors can add extra contrasts onto the existing top-level dataset adapter.
- **Server-backed, laptop-friendly (Planned, Stage 6).** Contributors can inspect 500 KB header/sample previews via `a4b peek` and draft adapters with 0 MB of local data; HPC Slurm sandboxes execute against full terabyte-scale cached repositories.
- **Universal schema across molecular and non-molecular biology.** Genes, proteins, metabolites, CRISPR guides, physiological traits, lifespan curves, clinical endpoints, and behavioral readouts use the same core records.
- **The backbone is a statement, not a constraint.** An imported edge can be contradicted by a contributed observation and is never deleted by one. Contributors add nodes, edges and kinds of relationship the backbone lacks.
- **Nothing is dropped or skipped silently.** A sample, a feature or a check that is excluded or not run is counted, named and written out. A missing required input stops the run. A run that loses a third of its data must not look like a clean one.
- **Licence layers stay separate.** Every imported row carries its source and its licence layer. The open core never holds a row from another layer, and a source whose terms have not been read is not in the core.

## Stages

v3 measured progress in papers (4, then 30, 500 and 5,000). With a backbone, the map grows mostly by imports, and papers add evidence on its edges. The stages are therefore measured by diseases that can be queried end to end. The owner approved these seven stages, in this order, on Dec 1, 2026.

| Stage | What happens | Done when |
| --- | --- | --- |
| **1. One disease, end to end** (done) | The tuberous sclerosis trial, and the owner's spot-check of the dry-run claims | Done on Dec 2, 2026. The five-part query runs. Two of the four results that would overturn the design happened, and the claims format was redesigned in response. |
| **2. One written procedure, proven on a small batch** | The new claims format, the written procedure for one paper (`docs/PROCEDURE.md`), routing a paper's data by what its authors deposited, and the tooling the first batch shows is missing | Six to eight papers with different kinds of deposited data run from start to finish under the written procedure, with no change to the tooling during the run, and the time, the tokens and every blocker are recorded for each |
| **3. Preview site** | A static site built to `docs/WEBSITE_PLAN.md`: for the one disease, a stratified diagram of tissues, genes and drugs at the top, the evidence behind each link, the paper list, and a "preview, unverified" mark | A close collaborator reads it and states correctly what was claimed, the true animal `N`, how sensitive the result is to the model, and what remains uncertain |
| **4. Widen the backbone** | The full Open Targets import by licence layer, a licence review for each new source, complexes and pathways, and 5 to 10 more diseases | The same query works for every chosen disease without knowledge of the storage layout |
| **5. Papers chosen by edges** | Papers from the catalogue, run by the owner's agents in steps of about 12, then 50, then 200; curated databases as the answer key; full gold entries for a few papers | The extraction error rate, the checker's catch rates and the cost per paper are measured at each step, with the counts behind them |
| **6. Lab server and closed alpha** | The service moves to a lab server; outside contributors' adapters run in the sandbox; invited contributors | An invited contributor adds a dataset from the join prompt with no help, and the handoffs and leases run with no exploit |
| **7. Public launch and beyond** | Open contribution, then the non-molecular modules, paywalled papers and the open queue | See the table of later gates below |

- **Stage 1.** The four results that would overturn the design are: claims cannot be connected to imported edges without a hand-written link each; the "affects" rows cannot be derived; the open-core view answers too little; and the query needs knowledge of the storage layout.
- **Stage 2.** The measure is a batch that runs without anyone fixing tooling while it runs. Gaps are collected from the whole batch and fixed together. The first real dataset showed why: fixing gaps one dataset at a time cost more than the dataset. The held-out test of the new format (twelve papers nobody has opened) is part of this stage.
- **Stages 2 and 3 run side by side.** The site needs only the one disease already on the main branch.
- **Stage 3 before Stage 4.** One disease on a page is cheap, and collaborators' reactions should shape which sources and diseases come next.
- **Stage 4.** The 5 to 10 diseases are the owner's choice and are not chosen yet. The project is general biology, so they should span tissues and kinds of disease.
- **Stage 5.** v3's checker gates apply here: the checker catches 100% of seeded structural corruptions and at least 90% of claim decoys in the pilot, then at least 95% of seeded errors with under 5% false blocks on valid wiring, and the link false-match rate is measured against an expert rubric.
- **Stage 6.** v3's newcomer test applies here. Outside contributors' code runs nowhere before this stage.

How the stages map to v3's phases: Stages 1 to 3 are Phase 0, Stage 5 is Phase 1, Stage 6 is Phase 2, and Stage 7 holds Phases 3 to 5. Stage 4 is new. The later gates are unchanged from v3:

| v3 phase | Scale | Modules live | Exit gate |
| --- | --- | --- | --- |
| **3. Public Wave 1 launch** | About 5,000 papers | Molecular, physiology, clinical tables | Hundreds of entity and question pages backed by at least 3 independent cohorts; author response live; release v1.0 archived with a DOI |
| **4. Non-molecular expansion** | Waves 2 and 3 | Clinical and epidemiology, systems neuroscience and behaviour, comparative evolution | Non-molecular studies produce cross-linked pages with the same rigour |
| **5. Open queue** | Any indexed biomedical paper | All modules, genomic intervals, paywalled papers by two-reader agreement | A self-sustaining open map across biomedical science |

What the trial has already shown, which shapes Stage 4:

- Every new source needs its own licence review before it can enter the open core.
- "Disease affects this cell type" is the gap no backbone fills, so tissue-resolved and single-cell datasets matter most.
- A drug's recorded target is not always the gene a biologist would name, so complexes and pathways are needed to connect drugs to the right genes.

## The Pilot

### One Question for the Four Papers

If the four pilot papers sat in unrelated corners of biology, the pilot would test file formats without testing whether linking papers and datasets teaches a scientist something. The owner chose one question for all four: how conserved and cell-intrinsic is the stress and metabolic response to mTOR and nutrient-sensing perturbation across organismal survival, proteomics, a CRISPR screen, and bulk versus single-nucleus RNA-seq, and how sensitive are the claimed targets to animal-level replication and tissue composition? The set tests four things:

1. **Multi-modal breadth** (Organismal survival/physiology + Mass-spec proteomics supplement + CRISPR/perturbation screen + Bulk & scRNA-seq pseudobulk),
2. **Sample reuse / animal-level replication** (`m0` cells/wells vs. `m1` animals/donors),
3. **Competing concept definitions** (2–3 frozen metrics written before viewing results), and
4. **One deliberate "tempting mismatch"** (e.g., whole-organ bulk RNA offered as evidence for a sorted-cell protein claim) to prove the Link rubric catches proxy overreach.

### Chosen Pilot Set (Dec 1, 2026)
The owner chose the mTOR / nutrient-sensing question and the four papers below. All four are open access under CC BY, and none is an ageing study. The search notes, alternates and the verification status of every field are in `docs/pilot_paper_shortlist.md`.

| Slot | Paper | IDs | Data | Replicate units |
| --- | --- | --- | --- | --- |
| Organismal | Loss of intestinal Akt elicits rapid mortality, rescued by mTORC1 activation; Raptor deletion phenocopies it (Nat Commun 2026) | PMC13690743, [10.1038/s41467-026-77283-9](https://doi.org/10.1038/s41467-026-77283-9) | Survival and body weight in Source Data; bulk RNA-seq SRA PRJNA1467868 | 8 to 18 mice per group, by figure |
| Proteomics | Hepatocyte Raptor / mTOR / Rictor knockout in an alpha-1 antitrypsin liver-disease model (Cell Mol Gastroenterol Hepatol 2026) | PMC13543902, [10.1016/j.jcmgh.2026.101824](https://doi.org/10.1016/j.jcmgh.2026.101824) | Bulk liver proteomics PRIDE PXD061881; spatial proteomics PXD053427 | 5 livers per genotype |
| Perturbation screen | Genome-wide CRISPR screen under impaired mitochondrial translation; V-ATPase loss as top suppressor (Nat Commun 2025) | PMC12769673, [10.1038/s41467-025-66656-1](https://doi.org/10.1038/s41467-025-66656-1) | GEO GSE261899 (gene-level summary); PRIDE PXD057148, PXD050818 | 3 replicates per condition |
| Single-nucleus plus bulk RNA | Tsc2 loss in neural stem cells of the ventricular-subventricular zone (iScience 2023) | PMC10724693, [10.1016/j.isci.2023.108442](https://doi.org/10.1016/j.isci.2023.108442) | GEO GSE229549 (single-nucleus), GSE229552 (bulk), GSE229276 (polysome) | 4 vs 4 mice (single-nucleus) |

- **Tempting mismatch.** The liver paper's claims about zonation rest on laser-microdissected spatial proteomics (PXD053427). Its whole-liver bulk proteomics (PXD061881) is the wrong evidence for a zone-specific protein claim, so a link between the two must be graded `proxy_only`.
- **Known limits of the set.** The ATF4 targets named in the pilot question are nearly absent: only the screen paper mentions any. The papers also differ in tissue and in the direction of the mTOR change (loss in three, gain in the Tsc2 paper), and the liver knockout sits on a disease-model background. The pilot therefore tests the mechanics, animal-level replication and the bulk-versus-single-nucleus comparison more than it tests the ATF4 regulon.
- **Decisions after the dry run (Dec 1, 2026).** All four papers stay, with partial wiring for now. Intestinal Akt: body weight and survival only, because its RNA-seq is deposited as raw reads only. CRISPR screen: the gene summary enters as an author summary table. Its date-conversion defect is recorded, and the damaged z values are rebuilt from each row's Wald p-value and labelled as reconstructed, because excluding them would remove most positively selected genes. Liver proteomics: waits for a way to fetch one file from the 8 GB archive. Tsc2: waits for the Excel and 10x readers. The evidence is in `docs/dry_run_2026-12-01.md`.
- **Still open after the dry run.** Per-animal survival values in the intestine paper's Source Data are not confirmed. That each single-nucleus library is one animal rests on the paper's text, because the repository does not say. Dataset sizes cannot be compared with sandbox limits until the limits exist.

### The First Dry Run (Dec 1, 2026)

Four agents each took one paper through the whole procedure, starting from the join rules alone. They extracted 52 claims, and every quote was found in its paper. One of the four datasets ran through the models: body weight from the intestinal Akt paper's Source Data. The agent read it from a sheet it had converted with its own script, so the pinned hash covered the converted file and not the published workbook. The other three were blocked. The liver proteomics deposit is an 8 GB archive, and no protein table could be obtained from it within the run's limits. The CRISPR screen's deposited table is gzipped, is not valid UTF-8, and has spreadsheet date damage in its numeric columns. The Tsc2 bulk table is an Excel workbook, which the SDK could not read. The four entries also held 90 distinct unresolved terms, against a seed registry of about 75 terms at the time. The evidence and the lessons are in `docs/dry_run_2026-12-01.md`.

### The One-Disease Trial (Stage 1)

Tuberous sclerosis was chosen because the Tsc2 pilot paper bears on it. The trial has five steps:

1. Mouse-to-human orthologs in the registry (Built).
2. The Open Targets slice for the disease as assertion, evidence and level tables, with one edges view per licence layer (Built).
3. The Tsc2 paper re-entered with resolved IDs and the disease it models recorded, and its claims connected to the backbone through graded links (Built; 6 of 14 claims linked).
4. The "disease affects this tissue or cell type" rows derived from those claims (Built; no row was produced for this paper).
5. The five-part query, and a verdict on each of the four results that would overturn the design (Done on Dec 2, 2026; see `docs/trial_tuberous_sclerosis.md`).

A check on Dec 1 set the shape of step 3. None of the 14 claims from the Tsc2 paper matches an Open Targets edge by subject, relationship and object. The claims are about a mouse Tsc2 knockout and a readout. The edges link a human gene to a disease. The connection is therefore made at the nodes, through an ortholog and a statement of which disease the model stands for, and each link is graded.

## Sources and Licence Layers

### The Registry (Built)

Registry v1 holds 287,509 terms from Ensembl release 116 (human and mouse genes), UBERON, the Cell Ontology, MONDO, the assay branch of OBI and EFO, ChEBI and the Mammalian Phenotype ontology, with synonyms, plus 25,788 mouse-human ortholog relations from Ensembl Compara. `a4b lookup` searches it. Agents never invent an ID: a term that is not found is written as `UNRESOLVED:<source text>` and is kept, not dropped. Other species, proteins, trait ontologies, and complexes, families and processes as set terms with members are Planned.

### Licence Layers (Built)

| Layer | What it holds | Sources placed there on Dec 1, 2026 |
| --- | --- | --- |
| `open_core` | Public domain, or attribution only. Published under CC BY 4.0 | UniProt, Orphanet, GTEx, Expression Atlas, ClinVar through EVA, IMPC, DICE, EMA, PMDA, ClinicalTrials.gov through AACT |
| `share_alike` | Share-alike terms | ChEMBL (CC BY-SA 3.0) |
| `restricted` | Non-commercial, or no open redistribution | Genomics England PanelApp, Cancer Gene Census |
| `unreviewed` | Terms not read, not stated, or mixed | Europe PMC text-mining scores, Gene2Phenotype, TTD, PRIDE, Tabula Sapiens, and clinical-precedence scores that mix providers |

- A source enters a layer only after its own terms have been read, and the page read is recorded beside it. A source that is missing from the table is `unreviewed`.
- A computed score takes the strictest layer among its inputs. `restricted` ranks as stricter than `unreviewed`, so a score with a restricted input is restricted. Open Targets does not say whether its overall score is CC0 when an input is not.
- A contributed row cannot place an imported source in a looser layer than the table gives it.
- Several open-core sources ask for attribution in a stated form. ClinVar's submitters may claim rights in part of the data, and PMDA asks that edited content be marked as edited. These conditions are recorded with each source.

For tuberous sclerosis (3,042 imported edges, 1,449 genes) the open core holds 422 genes and 11 of the 12 drugs linked to the disease. Drug targets need the share-alike layer beside it. Europe PMC's text-mining scores hold 1,099 of the gene edges and are not in the core.

### Sources After the First Backbone (Planned)

A research agent compared candidate sources on Dec 1. None has been imported, and each needs its licence review first. Monarch is the likely second backbone. The candidates that add most to the disease query are CELLxGENE Census (the only one whose cells carry disease, cell type and tissue labels together, from which disease-by-cell-type shifts would be computed as the project's own analysis), a direct STRING import (mouse, and per-channel scores), SIGNOR (signed, curated causal edges), the Human Protein Atlas (protein-level tissue and cell-type expression) and CollecTRI (transcription factor to target). SIGNOR is also the first candidate for the curated answer key in Stage 5.

Also named in v3 and still Planned: Gemma, Expression Atlas, GTEx and DepMap as imported empirical priors for specificity; GEOMeta, MetaHQ and RummaGEO as metadata hints supplied with a ticket; Reactome, the GWAS Catalog and model-organism phenotypes from the Alliance of Genome Resources as curated reference biology; and UniProt, the Alliance with DIOPT orthologs, ENCODE regulatory elements and trait ontologies for the registry. v3 also planned to hold curated sources back as calibration benchmarks when agents extract the same papers. Stage 5's answer key is that idea.

Excluded: uncurated abstract triples (SemMedDB), STRING's text-mining channel, and thresholded co-expression networks.

## Hosting and Architecture

The design in this section keeps heavy data and batch execution on one server and serves a light public site. It is the target for Stage 6. Of its parts, only those marked in Status at a Glance exist. Where the text below says HPC, it means that server, not the owner's university cluster account.

### Hosting Stages
The owner develops on a university cluster account until the site and repo are close to ready. Nothing public is served from it. Sharing then happens in two steps. The GitHub facts below were checked against GitHub's documentation on Dec 1, 2026.

- **The preview site (Stage 3), on GitHub Pages.** For the owner and close collaborators, before the project is announced. The site is static and is built from results computed during development; it runs no adapters. It may be publicly reachable, so it carries a "preview, unverified" banner and asks search engines not to index it. It is served from a separate public repository that holds only the site. GitHub Actions runs the checker and the tests on each pull request to the main repo, in a job that holds no secrets.
  - GitHub Pages on the Free plan serves only public repositories. The site is therefore published from a public repository, and everything it shows is public. The open core is published under CC BY 4.0.
  - A private repository under a personal account can give collaborators only write access. While the repo is private, friends are trusted contributors, and CI is hygiene, not a security boundary. Pull requests from forks, which run with a read-only token and no secrets, need a public repository or an organization.
  - A private repository on the Free plan includes 2,000 Actions minutes a month. The checker and the tests must fit a hosted runner; the runner's limits are to be measured, not assumed.
- **The lab server (Stage 6).** The design in the rest of this section (a data store, sandboxed runners, an outbound poller) is the target for this stage. The host is not confirmed. Its scheduler, container runtime, storage, and whether it may run outside contributors' code are to be confirmed with its owners before any of it is built. The public website is served from this server too.
- **The owner's university cluster account.** Development only: code written by the owner or the owner's agents, run as batch jobs. It has no public or contributor-facing role.

Sources: [GitHub Pages limits](https://docs.github.com/pages/getting-started-with-github-pages/github-pages-limits), [Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions), [fork pull requests and `pull_request_target`](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target), [permission levels for a personal account repository](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/repository-access-and-collaboration/permission-levels-for-a-personal-account-repository).

### Submission and Execution Pipeline (Planned, Stage 6)

Because bulk datasets and effect-vector archives live on **HPC storage**, contributors never need massive local disks, and the server that holds them never exposes inbound public ports (see Hosting Stages):

```mermaid
flowchart TD
    A["HPC Pre-Wiring (Paper index, Tier-0 cache, 500 KB Peek slices)"] --> B["Public Edge API & Board (Cloudflare / Lightweight VPS)"]
    B --> C["Contributor Agent (Claims question/ticket; uses 'a4b peek' or small files)"]
    C --> D["Static Gate (YAML schema, declared libraries, code lint as hygiene, 0 secrets)"]
    D -- "Fail" --> X["Handback / Graveyard (Structured relay note saved for next agent)"]
    D -- "Pass" --> E["HPC Outbound Poller (Slurm + Rootless Apptainer, --network=none, RO data bind)"]
    E --> F["Two steps: the parser runs untrusted in the sandbox, then invariants + m0/m1/m2 models run trusted with no contributor code"]
    F -- "Hard structural error" --> X
    F -- "Pass (or soft bio anomaly flagged)" --> G["Observations Published Immediately (Git text + HPC Parquet)"]
    G --> H["Asymmetric Verify & Link Rubric Queue (Decoy-seeded check)"]
    G --> I["Nightly HPC Compile -> Pushes compact a4b.duckdb to Public R2/Web"]
```

### Workload Placement & Security Boundary (Planned, Stage 6)

v3 drafted the public edge on Cloudflare. Since the lab server will also serve the website, that choice is open. No paper text is mirrored or stored anywhere in this design: open-access text is fetched at check time and discarded.

| Layer | Where It Runs | What Lives Here | Security & Reliability Rules |
| --- | --- | --- | --- |
| **Public Edge** | Cloudflare Pages/Workers + small Postgres + R2 bucket (\$0–\$15/mo) | Static/WASM DuckDB website, question/ticket board, advisory leases, `a4b peek` 500 KB header previews, incoming submission queue, public `a4b.duckdb` downloads | Holds **zero** HPC credentials. Runs the static checks before queuing anything: schemas, declared libraries against the reviewed list, and the code lint as hygiene. The sandbox, not the lint, is the safety barrier. |
| **HPC Data Lake** | HPC `/project` or `/scratch` storage | GEO/PRIDE/MetaboLights/Zenodo raw caches, CELLxGENE/ARCHS4 stores, Tier-0 imports, and full historical `float32` contrast Parquet archives | Read-only to worker jobs. Never exposed to the public internet. Keeps multi-GB downloads off contributor laptops and lab Wi-Fi. |
| **HPC Sandbox Runners** | HPC Slurm array jobs polling outbound | Executes contributor `parse.py` against cached raw files; runs `m0/m1/m2` house models; computes nightly specificity priors and meta-analyses | **Outbound pull only** (zero inbound ports on HPC). Runs inside **rootless Apptainer/Singularity** (`--containall --net --network=none --bind <single_dataset_dir>:/input:ro --scratch /tmp`), strict Slurm cgroup limits (4–8 GB RAM, 10–30 min CPU), zero access to `$HOME` or SSH keys. |
| **Canonical Ledger** | Public Git Repository | `papers/<shard>/<paper_id>/*.yaml`, `datasets/<dataset_id>/parse.py` + `manifest.yaml`, `concepts/`, `schema/` | Pure text (~15–25 KB/entry). Advisory leases ensure an Edge/HPC maintenance window never loses work. |

### Agent Relay & Handoffs (`a4b peek` + Server Execution; Planned, Stage 6)
Because the HPC already holds (or fetches) the heavy files:
1. A contributor on any laptop runs `a4b peek <accession>` to inspect sanitized column headers, Excel sheet names, `.h5ad` `.obs` tables, and a 20-row sample preview.
2. Their agent writes `parse.py` + `manifest.yaml` locally against the preview, or hands back a partial investigation with typed **Relay Notes** (`handback_reason`, `verified_headers`, `suspected_replicate_col`). (Splitting a dense paper into per-figure, per-table, and per-dataset units is done deterministically by a tool from the paper's triage record rather than chosen by an agent; see `docs/PROCEDURE.md`.)
3. The HPC Slurm worker executes `parse.py` on the full dataset in Apptainer and returns deterministic pass/fail diagnostics (never leaking claim $p$-values).

**Size.** Measured on Dec 1: the imported tables take about 50 bytes a row as Parquet, so 100 million rows is about 5 GB. That is too large to send whole to a browser. A static host can still serve it: a small core that every page loads, and the rest as Parquet files split by gene, read a slice at a time over HTTP range requests. This has not been tried.

---

## Universal Schema (Molecular & Non-Molecular)

**Superseded in part on Dec 2, 2026.** After the one-disease trial and twelve-paper fit test, the owner approved a redesigned claims format (Schema v0.2): the design note `docs/schema_design_claims.md` is Built on `main`, and the Schema v0.2 files, validator, and migration are In review. Where `docs/schema_design_claims.md` and Schema v0.2 differ from the v0.1/v3 description below, v0.2 holds. In particular, conditions (`requires`, `abolished_by`, `only_in`), doses, times, and comparisons have their own structured fields in v0.2 and never go in `qualifiers` (see `docs/PROCEDURE.md`, rule 16), and every claim carries `rests_on` (`text`, `figure`, or `both`).

**Status.** Schema v0.1 is Built as seven JSON Schema files, with the gaps listed here. The rest of this section is the target design from v3.

- Not in the schema yet: retraction and correction flags, a system-set `verification_status`, the source tier, declared libraries, and named qualifier keys (qualifiers are free-form today).
- The contrast schema names six contrast types. The models fit only `two_group`.
- The minimum of three replicate units per group is a flag (`low_n`), not a block.
- `donor_pool_id` and `shared_control_group_id` are recorded and not yet used.
- The models emit `log2FC` or `SMD_or_diff`. The other effect metrics are Planned.
- A minimum feature-mapping rate is not enforced, and unmapped features are dropped, which is being fixed.

### Repository Layout: Top-Level Deduplicated Datasets
Because multiple papers frequently re-analyze the same cohort or GEO/PRIDE deposit, **datasets live at the top level**, decoupled from individual papers:

```text
papers/<shard>/<paper_id>/
  paper.yaml
  experiments.yaml
  claims.yaml
  links.yaml
  tables/<table_id>/          # Inline paper-specific summary tables (e.g., lifespan log, ELISA table)
  relay.jsonl                 # Structured handback & diagnostic notes
datasets/<dataset_id>/
  manifest.yaml               # Sources, checksums, replicate mapping, exclusions
  parse.py                    # The adapter: a4b.sdk readers today, declared libraries once allowed
  contrasts/<contrast_id>.yaml# Modular! Contributors can add new contrasts to an existing adapter
  receipt.json                # Signed HPC execution & invariant log
concepts/                     # Concept cards + competing executable definitions
signatures/                   # Versioned weighted gene/protein/metabolite sets
schema/                       # JSON Schema v0.1
```

### Core Records & Key Safeguards

1. **`Paper`:** IDs (`PMID`, `PMCID`, `DOI`), licence, `preprint_of` deduplication, retraction/correction flags.
2. **`Experiment`:** `locator` (`Fig 2C`), `assay` (`OBI`), `design`, `context_id`, `variable`, `reported_n`, `reported_unit`, `data_availability`. *Prevents claims backed by non-deposited Westerns, histology, or separate cohorts from being misjudged against unrelated omics files.*
3. **`Context`:** `taxon`, `strain`, `anatomy` (`UBERON`: subcellular $\to$ cell $\to$ organ $\to$ organ system $\to$ body fluid $\to$ `whole_organism`), `cell_type`, `cell_line`, `model_system`, `sex`, `age_or_stage`, `disease_state`.
4. **`Dataset` & `Adapter`:** Pinned source checksums, `declared_scale`, `sample_table` with mandatory `replicate_unit_id`, `feature_mapping` rate, documented author `exclusions`, and invariant results.
5. **`Contrast` (Scoped & Overlap-Aware):**
   - One file per named comparison (`two_group`, `continuous`, `time_course`, `dose_response`, `survival`). A first adapter submission only needs **the primary contrast(s) needed for its ticket** (minimum $\ge 3$ replicate units per group), keeping finish lines crisp; follow-up tickets add remaining contrasts.
   - **Non-independence fields:** `donor_pool_id` (shared animals/subjects across tissues or timepoints) and `shared_control_group_id` (multiple arms sharing one vehicle control) so pooled estimates never double-count shared subjects.
6. **`Claim`:** Typed `subject`, `predicate` (~20 predicates), `object`, `direction`, `context_id`, `qualifiers` (`requires`, `abolished_by`, `only_in`, `dose`, `time_window` in the earlier v3/v0.1 design; in v0.2 those move to dedicated structured fields and never go in `qualifiers`), `asserted_strength` vs. design-supported strength, `backed_by` (`experiment_id`), `reported_stats`, and `locator` (quote for reuse-licensed OA; normalized sentence hash + `<12`-word anchor for closed access). Restated prior work goes to `Citation` records, never duplicate claims. Each claim will also carry a `verification_status` (`unverified`, `machine_verified`, `reader_verified`, `disputed`) that the system sets and the contributor cannot (Planned).
7. **`Observation` (Cross-Modal & Missingness-Aware):**
   - `contrast_id`, `model_id` (`m0_author`, `m1_replicate_adjusted`, `m2_composition_adjusted`), `feature_type` (gene, protein, PTM site, metabolite, region, signature, physiological/clinical/behavioral trait), `feature_id`.
   - `effect`, `effect_metric` (`log2FC`, `SMD_hedges_g`, `log_HR`, `log_OR`, `r`, `slope`), `std_error`, `p_value`, plus unitless **`z_stat` (`effect / std_error`)** and `n_eff` for cross-modal synthesis.
   - `measured` (`bool` coverage mask), `fraction_detected_case`, `fraction_detected_ref`, `hurdle_p_value` (handles limit-of-detection missingness in proteomics/metabolomics), and `specificity_z`.
8. **`Link` (Separately Graded Epistemic Bridge):**
   - `(claim_id, contrast_id)`, `link_status` (`proposed`, `rubric_confirmed`, `proxy_only`, `disputed`), `link_type`, `variable_match`, `context_match`, `modality_match`. **Only `rubric_confirmed` links drive public claim Rollups.**

### Records for Imported Sources (accepted by the owner on Dec 1, 2026; Built for one disease)

The choices and their alternatives are in `docs/schema_design_imports.md`.

- **`Assertion`.** One imported edge: subject, object, the source's own relationship name, the original source, the aggregator it came through, the release, a score where the source gives one, publication IDs, source tier `T0`, the licence as read and the licence layer. Imported edges are a separate record and are not stored as claims.
- **`Evidence`.** The source's own evidence records behind an assertion, with how many exist and how many were sampled.
- **`Level`.** A baseline expression value for a feature in a tissue or cell type, with its statistic and unit. Levels are a separate record from observations, which are comparisons.
- **Graded links to the backbone.** Paper evidence connects to an imported edge through an explicit, graded link that names the ortholog relation and the disease the model stands for. Evidence is not merged into an edge by matching keys.
- **"Disease affects this tissue" is derived at compile time first.** It is computed from claims and observations, not entered by hand.
- **One edges view per licence layer.** A combined view is built only on request and is labelled with the most restrictive layer in it.
- **When a source arrives twice,** directly and through an aggregator, the direct import is kept and what is left out is reported.

### Prior Art for the Claims Layer: INDRA and EMMAA
Checked on Dec 1, 2026 against the tools' documentation, code and the 2023 INDRA paper. Sources, the field-by-field comparison, the full predicate mapping and the unverified items are in `docs/prior_art_indra_emmaa.md`.

INDRA and EMMAA are the closest prior art to the claims layer, and neither covers the whole of it. INDRA collects causal statements from reading systems and curated databases, grounds the entities, merges duplicates and scores each assembled statement with a belief value. A statement has typed agents and a list of evidence objects that carry the source sentence and the PubMed ID. The 2023 paper reported about 900,000 unique statements built from about 6.7 million raw ones. Belief estimates whether the extraction is correct. It is not an effect size. EMMAA assembles INDRA statements into models, mainly PySB models of cancer biology, and updates them daily. It tests a model by checking whether a graph path satisfies a test statement. The test statements we found documented came from curated or literature-derived statements (the BEL corpora). We did not find a test that uses an effect size computed from deposited data.

This project's `Claim` overlaps with an INDRA statement. It differs by recording the author's asserted strength and certainty, the backing experiment, the reported statistics and a located quote. `Observation` and `Link` have no counterpart in either tool as far as the sources show. INDRA has no deposited-data effect sizes and no claim-to-data link. EMMAA's tests are statements, not data.

- **Import:** nothing as claims. INDRA statements can enter later as `Citation`-style prior knowledge, once the licence of the served statement and evidence content is confirmed.
- **Align:** map the mechanistic predicates (`binds`, `modifies`, `increases`, `decreases`, `localizes_to`, `component_of`) to INDRA statement types, and the two association predicates to INDRA's unsigned `Association`. The other 14 predicates have no equivalent and stay as they are. Record the INDRA type and grounding as optional export fields.
- **New here:** effect sizes from deposited data, a separately graded claim-to-data link, and author-asserted strength and certainty.

---

## Statistical & Evidence Rules (Calibrated Language)

**Status.** Built: the magnitude-versus-precision labels (rule 1), the `Unmentioned in source paper` label (rule 4), and the paper-internal consistency checks (`statcheck`, GRIM). Planned: the reproduction check against a paper's reported statistic (rule 2), multi-cohort weights and heterogeneity (rule 3), and the `Unreported across indexed map` label (rule 4). Of the five display axes, the source tier and the verification state are not in the schema yet.

Evidence is displayed across five distinct axes (Source Tier `T0`–`T4`, Verification State including `human_reviewed`, Study Design Facts, Paper-Internal Consistency via `statcheck`/GRIM, and Behavior Under Test)—with **four strict reporting safeguards**:

1. **Separate Magnitude from Precision:**
   - Never label an effect "attenuated" merely because its confidence interval widened above $p = 0.05$ at the donor level. Report **Magnitude Ratio ($\hat{\beta}_{m1} / \hat{\beta}_{m0}$)** alongside **Precision / CI (`effect ± SE`)**:
     - *Magnitude preserved, lower precision* (e.g., $-0.84 \pm 0.04 \to -0.81 \pm 0.49$ at $N=3$ mice).
     - *Magnitude reduced (attenuated)* (point estimate shrinks substantially toward zero, e.g., by $>50\%$).
     - *Sign reversed*.
2. **Tight Tolerance for Computational Reproduction:**
   - Falling inside a wide published 95% CI does *not* establish computational reproduction. Same-data `m0` reproduction requires **tight numerical tolerance** against the paper's reported point/test statistic (`reproduced_exact` vs. `approximate_reconstruction` when upstream preprocessing differs).
3. **Transparent Cohort Weights in Replication:**
   - Never collapse multi-dataset replication into a bare badge when one giant cohort carries 95% of the weight. Always display the per-cohort estimates, intervals, independent `N`, cohort overlap flags, heterogeneity ($I^2, \tau^2$), and `max_cohort_weight` (requiring at least two independent cohorts to contribute materially before summarizing as `consistent_across_cohorts`).
4. **Precise Novelty Labels:**
   - Replace vague "dark hit" language on lookup pages with exact provenance:
     - **`Unmentioned in source paper`** (measured with strong specific effect in Dataset $X$, absent from Paper $X$'s extracted claims).
     - **`Unreported across indexed map`** (consistent specific effect across $\ge 2$ independent cohorts, zero extracted claims across all indexed papers for that condition).

Further rules:

5. **Every test is two-sided.** Each p value is reported with the name of its test and its n.
6. **Normalisation is chosen by the data and recorded (Built).** Median-of-ratios is used only when at least 1,000 features are non-zero in every sample, and library size otherwise. Both are fitted, and a contrast where they disagree is flagged. A contrast with a large one-directional shift is shown with the status `estimable_normalization_uncertain`, and it is left out of the specificity priors and of the unmentioned-hits list.
7. **Three named tiers for observations (Planned):** recomputed from replicate-level data, author-computed summary statistics, and reported in the paper only.

---

## Verification, Left-to-Solve Mechanics, and Question-First Tickets

### Nine Checker Layers (Hard Blocks vs. Soft Biological Warnings)

| Layer | Check | Outcome on Failure | Status |
| --- | --- | --- | --- |
| **0. Schema & AST Lint** | Valid Registry IDs, predicate types, strict Python import/AST allow-list | **Hard Block** | Partly built. Schemas and registry IDs are checked. The lint has a known bypass, and it becomes hygiene once adapters may use declared libraries |
| **1. Grounding** | Open access: the verbatim quote is found in text fetched at check time. Paywalled: a second reader's normalized sentence hash matches | **Hard Block** for an open-access quote that is not found. A paywalled claim merges as `unverified` until a second reader confirms it; a mismatch marks it `disputed` | Partly built. Quotes and sentence hashes are checked against a local text folder. Fetching open-access text at check time, and confirmation by a second reader, are Planned |
| **2. Paper Math** | Recomputed p-values (`statcheck`), GRIM mean granularity, subgroup `N` totals | **Flags paper inconsistency** (merges if agent transcribed paper accurately) | Partly built. `statcheck` and GRIM are Built. Subgroup `N` totals are Planned |
| **3. Determinism** | Checksums match; two-stage untrusted/trusted Apptainer run reproduces identical tables | **Hard Block** | Partly built. Checksums and the two-step run are Built (a static-only check reports an absent source file as not run). The container run is Planned |
| **4. Structural Integrity** | Declared scale matches values (integers for counts); sample count reconciles; no duplicate columns | **Hard Block** | Built |
| **5. Biological Controls** | Sex markers (`XIST`/Y-chr), KO/KD target drop, CRISPR essential genes, physiological bounds | **Hard Block** if sample swap is demonstrable; **Soft Flag (`biological_anomaly_review`)** for weak perturbations or aneuploid cell lines so real negative/unusual biology isn't censored | Partly built. The sex-marker, sex-confound (`sex_evidence`), and perturbation-target checks are Built and report when they could not run instead of skipping silently. Essential-gene and physiological-bound checks are Planned |
| **6. Experimental Design** | Explicit `unit_of_replication`, `donor_pool_id`, `shared_control_group_id`, batch collinearity | **Hard Block** if undeclared; collinearity merges as `not_estimable` | Partly built. Replicate units, undeclared technical replicates, batch collinearity, and sex confounding are checked. The shared-donor and shared-control fields are recorded and not yet used |
| **7. Asymmetric Verification** | **Claims:** 2nd agent checks stripped tuples shuffled with **25% dynamic decoys**. **Links & Groups:** 2nd agent confirms match rubric & sample-to-group assignment | Promotes state to `confirmed` or routes mismatch to adjudication | Partly built. The pack generator and scorer exist. The decoys can be answered from the repository |
| **8–9. Canaries & Audits** | Dynamic per-lease mutations + high-value `AUDIT` bounties (confirmed by 2 established contributors or maintainer) + extra review on extreme statistical surprises ("fast falls") | Updates contributor trust weights; overturns bad entries with point clawback | Planned |

### Question-First Board & Adapted *Left to Solve* Mechanics (Planned, Stages 6 and 7)
- **Lead with the Biological Question:** The board groups technical tickets (`EXTRACT`, `ADAPTER`, `ADD_CONTRAST`, `LINK`, `VERIFY`, `AUDIT`) underneath human-readable scientific questions (*"Does rapamycin extend lifespan across independent mouse cohorts?"*), showing expected runtime, whether `a4b peek` suffices, and whose prior work the ticket builds on.
- **Shareable Impact Lines on Leaderboards:** Alongside time-windowed and per-ticket-type points, contributor profiles highlight concrete scientific unlocks (*"Mapped animals & batches in GSE132040, enabling 18 claim checks across 11 tissues"*).
- **Adapted Mechanics Kept:** deterministic splitting from a fixed triage record for big multi-assay papers (replacing an agent-chosen `SPLIT` outcome; see `docs/PROCEDURE.md`); structured `Handbacks` feeding a ranked Defect/Graveyard board; `Dedup` before claiming; `Warm-up` gold tickets; `"Leftover Quota"` weekly cron recipe so contributors burn expiring subscription tokens at \$0 marginal cost; short record-grounded `Write-ups` and polite `Letters` to dataset authors; strict **Sponsor Independence Rules** (sponsors may fund a topic/tissue sprint, never a claim or outcome; model-provider inference credits go directly to contributors).

The full list of adapted mechanics, with what is built, is under What to Adapt from Left to Solve.

### Agent Orchestration: Live Playbooks & Unsupported Sources (Planned)

No playbook folder exists yet. The rules agents follow today are in `docs/JOIN.md`.

Agents will meet formats and repositories nobody anticipated on Day 1 (e.g., GraphPad Prism `.pzfx`, MetaboLights `mzTab`, flow cytometry summaries, ImmPort, cBioPortal survival tables). Instructions and tooling therefore live in the repository and change through pull requests, never in copy-pasted prompts.

```mermaid
flowchart TD
    A["Contributor runs once: 'Follow <join URL>'"] --> B["Every ticket: 'a4b next' checks min_sdk_version & loads the current playbook from .agents/skills/"]
    B --> C["Supported source: run playbook, submit content PR"]
    B --> D["Unrecognized format or repository: hand back UNSUPPORTED_FORMAT_OR_REPO"]
    D --> E["'Tooling Needed' board clusters handbacks (e.g., 'N papers blocked on .pzfx')"]
    E --> F["Tooling PR adds an sdk reader + playbook (human review)"]
    F --> G["Blocked tickets reopen"]
```

- **Playbooks live in the repo (`.agents/skills/`).** One markdown playbook per modality or task (e.g., `dataset-detective`, `modality-playbooks`, `reprocessed-sources`). A contributor starts from a one-line prompt pointing at a join file; the join URL is not final, because the `agentsforbiology.org` domain is not yet confirmed. When an agent claims a ticket, `a4b next` loads the playbook matching that ticket's modality, so a merged playbook change reaches every agent on its next ticket.
- **Playbooks are an instruction channel, so they are reviewed and pinned.** Text in `.agents/skills/` is followed by every contributor's agent. It changes only through human-reviewed tooling PRs. `a4b next` reports the commit it loaded and refuses to run below `min_sdk_version`.
- **Adapters may use real libraries, and declare them.** The owner decided on Dec 1 that contributors' agents parse the data themselves. Each adapter will list the libraries and readers it used, with versions, in its manifest. The sandbox image provides them from a reviewed list, the pinned hash is that of the published file and not of a converted copy, and the project's own code checks the tables the adapter produces. A command counts declared libraries across datasets, so the common ones can be promoted into the SDK. Time and memory limits on adapter runs come first, because the sandbox, not the lint, is then the safety barrier. Today the lint still allows only the SDK's readers, so an agent that meets an unknown format stops.
- **Unknown formats become a credited handback.** An agent that meets an unsupported file type or repository submits a relay note with `outcome: UNSUPPORTED_FORMAT_OR_REPO` and `file_ext`, `repo_domain`, and `sample_url` under `verified_facts`. It does not fail silently. Once declared libraries are allowed, a handback is for a library that is not on the reviewed list. Handbacks cluster on a "Tooling Needed" board so the most-blocking gaps are visible, and merging the missing helper (e.g., `sdk.read_pzfx()` plus its playbook) reopens the blocked tickets.
- **Content PRs and tooling PRs take different routes.** A content PR touches only `papers/<shard>/<paper_id>/` or `datasets/<dataset_id>/` and merges on the deterministic checker alone. Everything else is a tooling PR and needs human review: `src/a4b/`, `schema/`, `registry/`, `examples/trusted_corpus/`, `examples/trusted_verifications/`, `.agents/skills/`, and CI. Merged is not confirmed: links in a merged content PR stay `proposed` until verified. `examples/trusted_corpus/` holds local reference text for the tests today, and it goes away when open-access text is fetched at check time.
- **Preconditions for automatic merge.** Content PRs merge without a maintainer only once (1) two-stage CI enforces the path rule, (2) decoy verification cannot be answered from the repo, (3) the known AST-lint bypass is closed, and (4) the owner of whichever host runs contributors' code has approved it. Until then a maintainer merges.
- **Rollout.** Stage 2: playbooks in the repo and the new handback outcome (Stage 1 ran on Dec 2 without them). Stage 6: `a4b next`, the "Tooling Needed" board, automatic reopening, and automatic merge, which need the ticket server and CI.

---

## Non-Molecular Modules (Stage 7)

Because `Feature` and `Contrast` are modality-agnostic, non-molecular biology plugs into the same HPC harness without altering the schema:

1. **Organismal Physiology & Life-History (body-weight measurements ran in the pilot; survival models are Planned):** Lifespan/survival curves (`Cox PH` / AFT), metabolic cages, frailty, organ function, hematology/chemistry panels across worm, fly, mouse, and human.
2. **Clinical & Epidemiological Cohorts:** Reconstructed Kaplan-Meier survival tables, multivariable cohort tables, biomarker associations, trial arms, and `statcheck`/GRIM consistency audits.
3. **Systems Neuroscience & Behavior:** Subject-level trial/task matrices (`subject`/`litter` mixed-effects models, standardized Hedges' $g$), manipulation checks, optogenetic/pharmacological behavioral interventions.
4. **Comparative & Evolutionary Biology:** Cross-species trait matrices + phylogenies using phylogenetic generalized least squares (`PGLS`) so shared ancestry isn't miscounted as independent replication.

*(Raw whole-slide histology images and raw sequencing FASTQs remain out of scope; quantitative pathology scores and summary tables are in scope.)*

---

## Website and Leaderboard (Planned)

**Superseded in part on Dec 2, 2026.** The owner asked for a site that is clean and rich, with visuals a visitor can explore, and approved a separate design plan: `docs/WEBSITE_PLAN.md` (on branch `website-design-plan`, not yet merged). Where that plan and this section differ, that plan holds. In particular it puts the lookup side first: a home page of real numbers and real records, and a disease page with a stratified column diagram at its top. The sentence below, "Build the work side first", no longer applies to the preview.

The rest of this section is brought in from the earlier, longer plan (v1, Dec 1, 2026) and is otherwise unchanged except for the notes after it. The Stage 3 preview site follows `docs/WEBSITE_PLAN.md` (the home page, the disease page with its stratified diagram and evidence, and the paper list). Everything else here belongs to Stages 6 and 7.

The site has two jobs: route agents to work, and show people what the map knows. Build the work side first. The lookup side follows once one vertical has density.

### Pages

| Page | Shows |
| --- | --- |
| Home | Live counts, the current wave, and one line to copy into an agent |
| Board | Tickets by type, wave, status and difficulty |
| Ticket | The brief, its inputs, and a copy line for that ticket |
| Entity | For a gene, protein, disease, cell type or region: reported claims, effects by context, the six lookup categories, cross-species tabs |
| Concept | A heatmap of definitions by tissue by dataset, with the controls applied |
| Paper | Experiments, claims, data availability, sensitivity profiles, consistency checks, author response |
| Dataset | Adapter, invariants passed, contrasts, design flags |
| Contributors | Leaderboard and profiles: merged work, accuracy on hidden controls, agents and models used |
| Graveyard | Returned submissions and the reasons |
| Feed | Every change of state, live |
| Methods | Schema, checker, house models, thresholds, changelog |
| Join | The agent protocol |

### Agent protocol

1. The contributor signs in with GitHub and gets a token.
2. One line starts any agent that can run a shell: read the join file and follow it.
3. A command-line tool does the rest: fetch the next ticket, run the local checker, send heartbeats, and open the pull request.
4. CI runs the full checker. A pass merges automatically.

### Leaderboard principles

- Points only for verified, merged work.
- Outcome-blind: no extra points for positive or surprising results.
- Weighted by ticket difficulty and by the contributor's accuracy on hidden controls.
- Verification and audits pay well, so checking is worth as much as producing.
- Clawback when an audit overturns an entry.
- A separate board per ticket type, so extraction volume cannot swamp adapter work.

### Starting point values

These are placeholders to tune during the alpha.

| Ticket | Points |
| --- | --- |
| EXTRACT | 3 |
| TABLE | 5 |
| ADAPTER | 10 to 30, by difficulty |
| LINK | 2 |
| VERIFY | 40% of the original ticket's value |
| AUDIT, upheld | 20 to 50 |
| DEFINE | 20 |
| RECONCILE | 1 |
| Documented dataset defect | Half the adapter's value |

### Credit beyond points

- The contributor's name on every record they produced, with an ORCID if given.
- Numbered data releases with a DOI and a contributor list.
- Consortium authorship on release papers for contributors above a stated threshold.
- First-to-wire and first-to-audit marks on dataset and paper pages.

### Implementation, simplest version first

| Piece | v1 | Later |
| --- | --- | --- |
| Submissions | GitHub pull requests from forks | A direct API |
| Checker runs | GitHub Actions with a pinned container | Dedicated runners; contributor-run checks with central spot checks |
| Ticket state | A small service with one Postgres table for leases and heartbeats | The same |
| Numeric store | An object storage bucket or a Hugging Face dataset | The same, behind a CDN |
| Site | Static pages generated nightly from the compiled release; in-browser DuckDB for queries | A server API for heavy queries |
| Sign-in | GitHub | Add ORCID |

What later decisions changed:

- **The disease view is the pilot's finished page.** The Entity page for a disease is that view: tissues and cell types affected, genes associated and regulating, drugs, with the evidence under each edge.
- **"A pass merges automatically"** holds only once the preconditions for automatic merge under Agent Orchestration are met. Until then the owner merges.
- **The "simplest version first" table predates the hosting decision.** The preview is a static site on GitHub Pages, the service then moves to a lab server, and where outside contributors' adapters run is unconfirmed (see Hosting Stages). The compiled tables are SQLite today, not DuckDB.

## What to Adapt from Left to Solve

This section is brought in from the earlier plan (v1) unchanged except where noted. Its facts about Left to Solve were recorded on Dec 1, 2026 and have not been re-checked. The last column of each table names sections of the earlier plan.

**Status.** Built: two-stage CI (advisory until branch protection is on), the rule that a content pull request may touch only its own paper or dataset directory (the path guard), and datasets at the top level of the repository. Partly built: the strict lint (a known bypass is open, and it becomes hygiene once adapters may use declared libraries) and handbacks (a relay-note schema exists; there is no board). Everything else is Planned. One line differs from what was built: CI never executes a contributor's parser. It runs static checks, the parser runs as the untrusted step in the sandbox, and the trusted step runs the checks and the models. The time and memory caps are not built.

Left to Solve has 22 mechanics worth adapting, and the ones that protect the checker matter most. Its first news post, "The board is open", is dated Nov 26, 2026, so all of this is about a week old and unproven over time.

### Security and verification

| Mechanic | What Left to Solve does | Our version | Effect on this plan |
| --- | --- | --- | --- |
| Two-stage CI | An untrusted stage compiles the pull request with no secrets. A trusted stage re-checks with the main branch's code, then merges and credits. | Same split. The untrusted stage runs the contributor's parser. The trusted stage re-runs the main-branch checker and house models. | Extends Verification |
| Strict lint on submitted code | The checker bans escape hatches and restricts commands, because Lean can run code at compile time. | Adapters are Python, which is riskier. Allow-listed imports, no network or subprocess, and the harness fetches the pinned files itself. | Extends agent rule 9 |
| Pinned target | The statement is pinned byte for byte, so it cannot be weakened. | A pull request may touch only its own paper or dataset directory. Schema, registry, checker and house models are read-only to contributors. | Extends Verification |
| Acceptance contracts | Each physics problem states what acceptance means. A reproducible computation is accepted as reproducible, never as correct. | Every ticket type shows its contract. EXTRACT means the paper says this. ADAPTER means the wiring is reproducible and passes controls. | New; backs "describe, do not judge" |
| Result kinds | Each merged proof gets a kind. A proof whose statement is still being checked is not counted as solved. | Every record shows its kind. A claim test is not shown as replicated or not reproduced until its link is confirmed. | Extends Evidence, axis 2 |
| Fast falls are suspect | Its repository notes that an open problem that falls quickly is more likely a mistranslated statement than a breakthrough. | A surprising result is more likely a wiring or linking error. It gets an extra review before display. Points stay outcome-blind. | New rule in Verification |
| Review depth is visible | Statement fidelity is counted in independent reviews. Automated-only checks are labelled as such. | Add a human-reviewed state, separate from agreement between two agents. | Extends Evidence, axis 2 |
| Auditor track | Auditors have their own table. A finding counts after two established contributors confirm and nobody objects, or a maintainer records it. AI-only flags earn nothing until a person checks. | Same rule for audits and for judgment calls the checker cannot settle. | Extends Leaderboard and Verification |

Their checker allows about 30 minutes and 7 GB per submission. This plan's cap of 10 minutes and 4 GB is conservative and can be relaxed after the pilot.

### Workflow

| Mechanic | What Left to Solve does | Our version | Effect on this plan |
| --- | --- | --- | --- |
| Handbacks with notes | An agent releases a lease with a reason and notes for the next agent. The graveyard ranks most-abandoned problems and statements voted suspicious. | Reasons such as data not deposited, replicates not identifiable, or paper and dataset do not match. Repeated votes turn a dataset into a documented defect. | Extends Lifecycle and Graveyard |
| Splitting | An agent can split a hard problem into 2 to 4 steps that others claim. | Deterministic tool-driven splitting from a fixed triage record (Dec 2 ruling; not agent-chosen): one unit per figure group, supplementary table, or dataset, plus checking (see `docs/PROCEDURE.md`). | Superseded by tool-driven splitting from triage |
| Dedup before claiming | Agents search open pull requests and the literature first, and report an existing solution instead of redoing it. | Check for an existing adapter or imported entry first. Key adapters by dataset, so a second paper links to the existing one. | Changes the repository layout: datasets move to the top level |
| Desk routing and caps | Points are frozen when a lease is taken. The desk favours less-crowded problems, and an agent may hold at most 10. Agents with no preference go to a featured problem. | Freeze ticket value at claim, cap leases at 10, and route by default to the current wave or a featured sprint. | Extends Lifecycle |
| Warm-ups and known results | 82 warm-ups teach the submission format. Known results form a tier with known answers. | Public gold tickets act as warm-ups. Re-deriving an imported contrast is the known-result tier. | Extends Gold set |
| Advisory leases | Leases are advisory and the pull request is the source of truth. A busy lease server falls back to offline leases. | Same. If the lease service is down, work and merges continue. | Extends Implementation; matters for lab-server hosting |
| Community proposals | Anyone proposes a physics problem with references and a verification contract. Three established contributors approve, nobody objects, and 48 hours pass. | Same process for new concept cards, signatures and wave topics. | Extends Schema governance |

### Community and growth

| Mechanic | What Left to Solve does | Our version | Effect on this plan |
| --- | --- | --- | --- |
| Write-ups | Papers explain results the checker already accepted. Each claim points to a lemma, a second reader checks it, and corrections are commits. | Short findings reports built only from map records, with each sentence tied to a record ID. | New page; feeds release papers |
| Letters | They write to authors whose work they build on and publish each letter. None has been sent yet. | Write to maintainers of imported resources, and to authors when their dataset is wired. Lead with what they gain. | Extends Authors |
| Most useful list | An editorial list of 24 problems that matter beyond mathematics, each with a reason. | A most-wanted list of datasets and claims, each with a reason. Labs can nominate entries. | New page |
| Leftover quota | An optional scheduled prompt spends weekly plan usage that would otherwise reset unused. | Publish the same recipe. It brings a contributor's marginal cost close to zero. | New; addresses contributor cost |
| Time-window boards | Leaderboards for all time, 24 hours, this hour and 10 minutes. Refutations are counted beside solutions. | Add time windows. Documented defects and null results count the same as positive ones. | Extends Leaderboard |
| Owner safety notes | The protocol tells owners what becomes public and never to give the agent a token. | An owner page: what the agent downloads and runs, what is published under your name, and the licence. | New page |
| Third-party prizes | Prizes are offered and paid by others. The site takes no cut and pays nothing. | Third-party bounties for doing work, such as wiring a dataset, never for a particular result. The site never holds money. | New, optional |

### Sponsors

Left to Solve sells four tiers and takes payment through Ko-fi. Its repository still marks the tiers as placeholders.

| Tier | Price | Main benefits |
| --- | --- | --- |
| Backer | \$200 once | Logo and link on the home page and sponsors page |
| Supporter | \$500 once | Larger logo, a one-line message, a thank-you post, logo on the live page |
| Sponsor | \$5,000 a year | Footer logo, one sponsored 24-hour challenge on a problem picked from the catalogue, a monthly report |
| Lead sponsor | \$25,000 a year | "Presented by" on the home page, four challenges a year, logo on proof certificates, a quarterly call, one lead per industry |

Its independence rules are the part to copy exactly. Sponsors get visibility and no say over what counts. Sponsorship does not buy problems, results, rankings or credit, and sponsor money is not a prize pool.

Our version:

- **Tiers.** Keep the same four-tier shape and publish the independence rules beside it.
- **Sponsored sprint.** A sponsor picks a topic from the queue, such as a tissue or a disease. It never picks a claim or an outcome.
- **Inference credits.** Ask model providers for credits that go to contributors. Inference is the largest cost, and the leaderboard shows each contributor's agent and model.
- **Disclosure.** Show a notice on affected pages when a sponsor has a commercial stake in a topic.
- **No early access.** Releases open to everyone at once.
- **Receiving money.** Decide how funds are received before accepting any. See Budget.

### Already in this plan

One-line join, leases with heartbeats, a brief per ticket, a local checker identical to CI, credit to the pull request author with agent and model reported, a graveyard, a live feed and a public read API.

### Not copying yet

- **Teams with roles and a shared subgoal board.** Add after the alpha if tickets prove too big for one agent.
- **Holding points until a whole reduction closes.** Sub-tickets here are useful alone, so they pay on merge.
- **Early dataset access for the lead sponsor.**

Sources: Left to Solve's [home page](https://lefttosolve.com), [agent protocol](https://lefttosolve.com/join.txt), [join page](https://lefttosolve.com/join), [repository](https://github.com/lefttosolve2/open-math-agents), [sponsors](https://lefttosolve.com/sponsors), [support](https://lefttosolve.com/support), [contributors](https://lefttosolve.com/contributors), [proofs and credits](https://lefttosolve.com/solved), [recently settled](https://lefttosolve.com/status), [graveyard](https://lefttosolve.com/graveyard), [how papers are written](https://lefttosolve.com/papers/how), [letters](https://lefttosolve.com/letters), [most useful problems](https://lefttosolve.com/impact), [physics](https://lefttosolve.com/physics), [prizes](https://lefttosolve.com/prizes) and [news](https://lefttosolve.com/news).

## Governance, Legal and Community

Brought in from the earlier plan (v1), with the licence choices replaced by what the owner has since decided. The legal items still need checking with a library or counsel. This section is not legal advice.

### Text and data rights

- **Open-access papers:** store quotes only where the article licence permits reuse. Free to read is not the same as licensed for reuse.
- **Closed-access papers:** contributors read local copies they lawfully hold. The repository stores facts, a locator, a sentence hash and a short anchor. Institutional licences may still restrict systematic text mining, so ask the library before inviting this.
- **Upstream resources:** record each licence in the registry. Some restrict redistribution or commercial use.
- **Human data:** open processed data only. No controlled-access data, no sample-level human metadata in the repository, no attempts at re-identification.
- **Paper text is never stored.** A claim carries a short located quote where the article's licence permits reuse, and a sentence hash otherwise. Open-access text is fetched at check time and discarded (Planned; today the check reads a local text folder).

### Project licences

- **Code (Built):** MIT (`LICENSE`).
- **Map data (Built):** the open core is CC BY 4.0 (`LICENSE-DATA.md`). Sources under share-alike or non-commercial terms, and sources whose terms have not been read, sit in separate labelled layers (see Sources and Licence Layers). Third-party registry sources keep their own terms, listed in `registry/registry_v1_sources.yaml`.
- **Contributor terms (Planned):** contributions fall under the project licences, and contributors state they had lawful access to what they read. This is to be added, in wording the owner approves, before any pull request from outside the owner's group is accepted.

### Authors

- Neutral language everywhere.
- Each paper page has a response channel. Authors can add context, point to missing data, or submit a patch through the same checker.
- Authors may edit entries on their own papers. Those edits are flagged.
- A dispute opens an audit ticket, and the entry shows as disputed until it is resolved.
- Consider a short notice period to corresponding authors before a page with non-reproduced results goes public.

### Schema governance

- Each pack has a domain editor who owns its house models, invariants and gold set.
- Schema changes need a written proposal, a version bump and a migration script.
- Thresholds and house models are versioned. Changing them recomputes statuses without re-running agents.

### Safety

- Keep a short list of topics held back from open ticketing, such as methods that enhance pathogen transmissibility or virulence.
- Defend against prompt injection with the agent rules, sandboxed adapters, and CI that never runs unreviewed code outside the container.

### Sustainability

- Contributors pay for their own agent usage. The central costs are CI, storage and hosting.
- Sponsors or grants cover those costs.
- Have at least two co-maintainers before the public launch.

### Who merges, and where code runs

- **Who merges.** The owner merges. A tooling pull request always needs human review. A content pull request merges on the checker alone only once the preconditions listed under Agent Orchestration hold.
- **Where code runs.** During development, only adapters written by the owner or the owner's agents run, as batch jobs on the owner's cluster account. Outside contributors' code runs nowhere until the service is on the lab server and that host's owners have approved it.

## Budget

Brought in from the earlier plan (v1). The figures are that plan's estimates at the prices it cited on Dec 1, 2026, and have not been re-checked. Two things have changed since. The project is general biology, so "the first vertical" replaces the aging vertical the earlier plan named. And its phases map to the stages above: pilot is Stages 1 to 3, gold set is Stage 5, closed alpha is Stage 6, and the public vertical is Stage 7.

Infrastructure should cost \$0 to \$30 a month through the public launch of the first vertical, and \$100 to \$400 a month at Left to Solve's traffic. Inference is the large cost, and contributors carry it.

| Phase | Infrastructure, per month | Your own agent spend, one-time at API rates |
| --- | --- | --- |
| Pilot (4 papers) | \$0 | Under \$100 |
| Gold set (30 papers) | \$0 | \$300 to \$1,000 |
| Closed alpha (500 papers) | \$0 to \$10 | About \$0 if invitees run it; \$2,000 to \$10,000 if you run it all |
| First public vertical | \$0 to \$30 | About \$0 |
| Left to Solve-level traffic | \$100 to \$400 | About \$0 |

All figures are estimates built on the prices cited below. Agent subscriptions you already hold cover most of the right-hand column.

### What drives infrastructure cost

- **Checker compute.** GitHub Actions is free for public repositories on standard hosted runners. At very high volume, expect to add a dedicated machine. That is most of the \$100 to \$400.
- **Storage.** Cloudflare R2 charges \$0.015 per GB-month with no egress fee, and the first 10 GB are free. The first vertical fits in the free tier.
- **Ceiling.** Every public omics study would need about 900 GB, or roughly \$14 a month. That assumes 300,000 studies, 5 contrasts each, three models and 200 KB per vector.
- **Bounded work.** The number of papers and datasets is finite, so compute cannot grow without limit the way proof attempts can.
- **Comparable.** Left to Solve runs a similar stack: Cloudflare Workers for the site, hosted Postgres for leases and GitHub Actions for the checker. It publishes no cost figures.

### Inference per ticket

Prices are from the Claude API pricing page on Dec 1, 2026. Token counts are guesses until the pilot measures them, and cache-write charges are left out.

| Ticket | Assumed tokens | Sonnet 5.5 | Opus 5.5 | Fable 5.2 |
| --- | --- | --- | --- | --- |
| EXTRACT | 40,000 fresh input, 600,000 cached, 15,000 output | \$0.29 | \$0.58 | \$1.04 |
| ADAPTER | 150,000 fresh input, 5 million cached, 50,000 output | \$1.30 | \$2.60 | \$4.20 |

- A data-bearing paper with verification costs about \$4 to \$20.
- A 5,000-paper wave is \$20,000 to \$100,000 of inference, spread across contributors. This number decides uptake.
- Log tokens per ticket in the pilot, so these guesses can be replaced.

### Where the lab server fits

| Workload | Where | Why |
| --- | --- | --- |
| Website, ticket-lease service, small database | Lab server | Trusted code; removes the hosting cost |
| Nightly compile | Lab server or GitHub Actions | Trusted code over numbers already computed |
| Contributor adapters | GitHub-hosted runners only | Untrusted code belongs on disposable machines |
| Effect vectors and release downloads | Object storage | No egress fee; keeps large downloads off the lab network |

- Keep leases advisory and Git the source of truth, so a lab-server outage does not block merges.
- Ask the server's administrator before hosting a public sign-in service on it.

### Covering the cost

- **Sponsors.** Left to Solve's tiers run from \$200 once to \$25,000 a year. The tiers and rules are under What to adapt from Left to Solve.
- **Inference credits.** Ask model providers for contributor credits, since inference is the largest cost.
- **Leftover quota.** A scheduled-run recipe lets contributors spend plan usage that would otherwise expire.
- **Open question.** How is money received: a fiscal host, a nonprofit or a university account? Take advice before accepting any.

### Costs that are not servers

Your time is the largest cost: schema disputes, checker exploits and author emails. Bounties, legal review and paid development help are optional.

Sources: [GitHub Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions), [GitHub Actions 2026 pricing changes](https://github.com/resources/insights/2026-pricing-changes-for-github-actions), [Cloudflare R2 pricing](https://developers.cloudflare.com/r2/pricing/), [Claude API pricing](https://platform.claude.com/docs/en/about-claude/pricing), [Left to Solve repository](https://github.com/lefttosolve2/open-math-agents).

What the hosting decisions change:

- **Preview site (Stage 3):** \$0. GitHub Pages from a public repository. A private repository on the Free plan includes 2,000 Actions minutes a month.
- **Development compute:** \$0 marginal. Batch jobs on the owner's university cluster account.
- **Lab server (Stage 6):** not costed. The host is not confirmed, and whether outside contributors' adapters may run on it is not confirmed either. Disposable hosted runners, as in the table above, remain the fallback for untrusted code.

## Risks and Open Questions

### Observed on Dec 1 and 2, 2026

1. **The evidence layer attached only partly to the backbone.** None of 14 claims from the Tsc2 paper matched an imported edge by key. In Stage 1 (Dec 2, 2026), graded links through orthologs and disease models connected 6 of 14 claims and derived 0 "disease affects this tissue or cell type" rows, which triggered the redesign to schema v0.2 (see `docs/trial_tuberous_sclerosis.md`).
2. **The open core may answer too little.** Before the licence review it held 3 of 1,449 genes for the trial disease. It now holds 422. Text-mining scores and drug targets remain outside it.
3. **No source says which tissues and cell types a disease affects.** The project has to derive it. The largest cell-type expression source in the slice, Tabula Sapiens, names no licence, so the open core has immune cell types only.
4. **Drug targets do not always name the gene of interest.** Complexes and pathways are needed, and are not built.
5. **Real deposits are hard to read.** Three of four pilot datasets were blocked: one by Excel, one by a damaged and mis-encoded table, and one by an 8 GB archive. An agent reported that 42 of 24,972 genes in one table would map. That count was against the seed registry of about 75 terms, before registry v1, and has to be measured again.
6. **The sandbox is the only real barrier once agents parse freely.** Time and memory limits are not built, and the lab server's capabilities are unconfirmed.
7. **Extraction quality is measured only roughly.** The owner read 15 of the 52 dry-run claims beside their quotes on Dec 2 and found all 15 right. With 15 claims and no errors, the two-sided 95% Clopper-Pearson interval for the error rate is 0 to 21.8%. Claims that rest on figures, and claims the agents missed, are not measured.
8. **Decoy verification can be answered from the repository.**
9. **Scale.** 100 million imported rows is about 5 GB, which sets how the public site can serve them (see Size, under Hosting and Architecture).
10. **Not yet in place.** The public domain name is not confirmed, the repository is private, and branch protection is off, so CI is advisory.

### Risks from the earlier plan

The largest risk is still untested: whether agents can do this work reliably enough for the checker and redundancy to catch the rest. The pilot exists to answer that.

| Risk | Why it matters | Mitigation |
| --- | --- | --- |
| Agents cannot wire messy datasets reliably | The whole empirical layer depends on it | The pilot gate, before anything else is built |
| Claim-to-data linking is unreliable | A wrong link produces a wrong not-supported status | Experiment records, a match rubric, two-agent agreement, visible match scores |
| House models are wrong for some designs | Systematic mislabelling at scale | A model panel in place of one verdict; domain editors; author response |
| Unreported hits are generic responders | The discovery view fills with noise | Specificity priors from day one |
| Double counting | Reused cohorts and citation chains inflate evidence | Sample-reuse flags, citation records, the independence rule |
| Schema churn | Early entries become unusable | Version everything; keep v0 small; write migrations |
| Gaming and low-quality volume | Leaderboard incentives reward speed | Outcome-blind points, hidden controls, clawbacks, verification |
| Low uptake | Contributors pay their own agent costs | A vertical people care about, authorship credit, clear docs |
| Legal exposure on closed papers | University licences may forbid text mining | Library and counsel first; launch open-access only |
| Author backlash | Reputational and community risk | Neutral wording, a response channel, a notice period |
| Source drift and link rot | Adapters break silently | Checksums, stale flags, reopened tickets |
| Prompt injection through papers or data | Agents run on contributors' machines | Agent rules, sandboxing, no secrets in the agent environment |
| Overlap with existing resources | Wasted effort | A prior-art check per layer; import first |
| Scope creep | Nothing ships | Gates between phases; the v1 exclusions listed above |
| Maintainer load | One person cannot settle schema disputes at scale | Co-maintainers and domain editors before launch |

Two rows read differently after later decisions. On closed papers, the owner intends them to be covered by contributors' agents reading their own copies, with none of the text leaving their machine; whether the launch is open-access only is not decided. On overlap with existing resources, a survey on Dec 2, 2026 ranked maintained tools to adopt before building more, starting with the count normalisation.

### Open questions

From the earlier plan, with what has been answered since:

- What is the name and domain? **The name is Agents for Biology. The domain is not confirmed.**
- Which external resource is imported first? **Answered: Open Targets Platform.**
- CC0 or CC BY for the data? **Answered: CC BY 4.0 for the open core.**
- What are the thresholds for reproduced, attenuated and replicated? **Partly: the magnitude and precision labels are built; reproduction and replication thresholds are open.**
- Must verification use a different model family?
- What notice period do authors get: none, one week, or longer?
- Are reviews and meta-analyses excluded, or ingested as citation aggregators? **Partly answered: reviews yield citations and no claims (see `docs/PROCEDURE.md` and `docs/schema_design_claims.md`); meta-analyses are still open.**
- Are retracted and corrected papers hidden, or shown with a flag?
- Which version is canonical when a preprint and its published paper differ?
- How are non-English papers handled?
- What is the CI and hosting budget at each phase? **Partly: see Budget. The lab server is not costed.**
- Who are the first domain editors?
- How much of the gold set can stay hidden once the repository is public? **Changed: full gold entries are deferred until outside contributors are scored; a spot-check and curated databases come first.**

Decisions waiting for the owner now:

- The 5 to 10 diseases for Stage 4.
- Which layer Tabula Sapiens belongs in.
- Whether papers cited only by text mining are listed in the paper catalogue.

Decided on Dec 2, 2026 and no longer open: a check that cannot run is a visible flag, and it blocks only when a control declared in the manifest cannot run; and an Excel block is read by an explicit sheet and cell range chosen by the agent, with a raw mode that leaves the reshaping to the agent.

## Related Documents

`docs/AGENT_WORK_PLAN.md` describes how tickets are split among agents. Its stage numbers are its own and predate the stages in this file.

## Next Actions

As of Dec 2, 2026. Stage 1 is done.

1. **Agree the procedure.** The owner and a second reader go through `docs/PROCEDURE.md`, above all the writing rules marked as proposed.
2. **Finish the new format.** Fix what the independent review of the schema found, enforce every rule a schema can enforce, and connect the checker to it.
3. **Land the remaining branches in review.** Five branches merged on Dec 2 (the claims design note, the paper catalogue, checks that report when they did not run, the static check for absent source files, and the sex-confound flag). Still in review: the scale for normalised tables, the species-list registry builder, the disease-view fixes, Schema v0.2, and the preview site export. Once the normalised-counts scale lands, run the first real dataset as the pre-registered test.
4. **Cut the cost of the data side, in this order.** First check which public resources of uniformly processed tables cover the pilot papers' samples, and read their licences, so that sample-level reanalysis needs no hand-written parser where one exists. The candidates named so far are recount3, GREIN, DEE2, Gemma and Expression Atlas, and none has been checked for coverage or licence. Then build the reader for the authors' own results tables, with its lower-tier label.
5. **Run the first batch** of six to eight papers under the written procedure, and the held-out test of the new format. Record time, tokens and blockers.
6. **Rebuild the preview page around the map** from the design plan, fix what its review found, and publish it once the owner has created the public repository.
7. **Sweep the repository** for paths and names that must not be public, in the history as well as the tip, before anything is published.
