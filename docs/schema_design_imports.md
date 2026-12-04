# Design Note: Bringing Imported Sources Into the Schema

Dec 1, 2026 · accepted by the owner on Dec 1, 2026 · nothing here is built

**The main finding first.** The plan's picture is "import a graph, then attach paper evidence to its edges". A check on the first pilot paper shows that paper evidence does not attach to imported edges by matching subject, relationship and object. None of the 14 claims from the Tsc2 paper matches any Open Targets edge. The connection has to be made at the nodes, through a model-of-disease statement and an ortholog, and recorded as an explicit, graded link. This note is designed around that.

Each fact is marked **[checked]** when the orchestrating session ran the query or read the file on Dec 1, and **[agent]** when it is a research agent's report. It carries private Jira keys, so remove or move it before the repo goes public. It depends on registry v1 (KAN-114).

## What was checked

**The current schema [checked]**

- A claim must have a backing experiment, a located quote or hash, a context, a claim type, the asserted strength and the author's certainty.
- A claim's `subject` and `object` are free-form: the schema requires only `type` on the subject and `type` plus `id` on the object. The kinds of entity are not listed anywhere.
- There are 22 relationship types (predicates). None is an unsigned "associated with".
- A context has `taxon`, `anatomy`, `cell_type`, `model_system` and `disease_state`.
- Every observation is a comparison under a named model, with an effect and its error.
- Source tiers (`T0` to `T4`) appear in the plan and nowhere in the schemas or the code.
- The project's own validator supports no conditional rules and no `$ref`.

**Real Open Targets rows for one disease, tuberous sclerosis (MONDO_0001734) [checked against its API]**

- 1,449 associated genes. Each row gives the gene's Ensembl ID, an overall score, and a score per evidence type and per source. TSC2 scores 0.887 and TSC1 0.868.
- One gene-disease pair can carry thousands of evidence records: 15,642 for TSC2. The three sampled came from UniProt variants, each with a source, a type, a score, PubMed IDs and a variant ID. An evidence record has 105 possible fields, most of them empty for any one source.
- Expression levels for TSC2: 1,474 rows. The 400 read came from Tabula Sapiens (355), PRIDE (29) and GTEx (16), covering 46 tissues and 91 cell types, each row with a tissue ID, an optional cell-type ID, a median and a unit. The units differ by source.
- The disease-location fields exist and were empty for this disease and three others.

**The join test [checked]**

- All 14 claims in the Tsc2 dry-run entry have the same shape: a knockout of mouse Tsc2 changes a gene or a phenotype, in mouse brain tissue.
- No claim names the disease. Every context has `disease_state` empty, although the paper is a model of tuberous sclerosis.
- The Open Targets edges for this disease are human gene to disease. No claim shares a subject and object with any of them.
- Registry v1 has no mouse-to-human orthologs. `orthologs_of` reads only the three relations in the old seed.

## Design choices

### 1. Where imported edges live

- **Option A, as claims.** Loosen the claim record so an imported edge fits. This removes the requirements that make a claim checkable.
- **Option B, as a separate record (recommended).** Add an `assertion` record for imported edges, stored as data tables, not as files in the repo.

Proposed fields, taken from the rows above: subject ID, object ID, the project's relationship type where one fits, the source's own relationship name kept verbatim, an optional tissue and cell type, the original source, the aggregator it arrived through, the release, a score, the evidence type, publication IDs, the source tier and the licence layer.

Keeping the source's own relationship name means nothing has to be forced into the 22 types. An Open Targets association maps to no existing type, so its mapped field stays empty.

An association and its evidence are two tables. The association is one row per gene-disease pair. The evidence records are far more numerous and are imported only for the pairs a query needs.

### 2. Where expression levels live

A level is how much of a gene or protein is found in a tissue or cell type. It is not a comparison, so it is not an observation as defined today.

- **Recommended:** a `level` record: feature, tissue, optional cell type, value, unit, source, release, licence layer. Units stay as the source gives them and are never mixed in one ranking.

This overlaps the ticket on author summary tables (KAN-112) and the one on data scales (KAN-113). Settle the three together.

### 3. How paper evidence connects to imported edges

This is the choice the join test forces.

- **Option A, merge by key.** Treat a claim as evidence for an edge when subject, relationship and object agree. For the pilot paper this attaches nothing.
- **Option B, explicit graded links (recommended).** Connect a claim to the backbone through its nodes, and record each connection as a link with a status, as the existing `Link` record does for claims and data.

For the Tsc2 paper the chain is: mouse Tsc2 is the ortholog of human TSC2; TSC2 is associated with tuberous sclerosis in the backbone; the knockout is a model of that disease; so each claim says what the disease gene's loss does in a named tissue. That needs three things the project lacks:

1. Orthologs in the registry (KAN-127).
2. The disease a perturbation models, recorded on the context. The field exists and agents left it empty, so the instructions have to ask for it (KAN-120).
3. Resolved IDs. Every ID in the dry-run entry is unresolved; registry v1 resolves the genes (KAN-114).

A link through an ortholog, or through "is a model of", is weaker than a direct match. It carries a link type, and only confirmed links count in a summary.

### 4. "Which tissues and cell types does this disease affect"

No imported graph answers this. Two ways to hold it:

- **Option A, derived (recommended to start).** Compute it when compiling: a verified claim, or a recomputed result, whose context names a tissue or cell type and whose perturbation models the disease, yields a "disease affects this tissue" row that points back to its evidence.
- **Option B, stated.** Add a relationship type so a paper's direct statement that a disease affects a tissue can be extracted as a claim.

They are compatible. A needs no schema change. B adds one relationship type and can wait until a paper needs it.

### 5. Relationship types and entity kinds

- **Recommended:** add no relationship types for the imports. Keep the source's name beside an optional mapped type (choice 1). Add a type only when a paper claim cannot be expressed.
- Entity kinds are not constrained today, so drugs, variants and sets need no schema change to appear. The gap is the reverse: nothing checks that a kind is sensible. That belongs with term reconciliation (KAN-116) and sets (KAN-117).

### 6. Keeping licence layers apart

A single merged view would put share-alike drug edges into the open core.

- **Recommended:** every imported row carries its licence layer, and the compiler writes one edges view per layer. The open-core view contains no share-alike or restricted row. A combined view is built only on request and is labelled with the most restrictive licence in it.

Consequence: in the open core alone, the drug part of the query is empty until a drug source with an open licence is found. The core licence is CC BY 4.0 (KAN-74).

### 7. The same source arriving twice

STRING would arrive through Open Targets and through a direct import.

- **Recommended:** each row records the original source and the route. Where a direct import of a source exists, rows for that source from an aggregator are left out, and the count left out is reported. Two routes to one source never count as two pieces of support.

### 8. Source tier and verification

- Add the source tier to imported rows, so an imported edge is marked as imported wherever it appears.
- Claim verification status is already covered (KAN-103). An imported edge has no status of that kind: it is a statement by its source, to be supported or contradicted by evidence.

### 9. Validation

The validator cannot express "this field is required when that one has this value". The new records are tables, so they are checked in code against a fixed column list and types, with tests, not through the JSON schemas.

## Smallest trial that could overturn this

One disease, tuberous sclerosis, end to end:

1. Import its Open Targets associations, the evidence for its top genes, its drugs, and the levels for those genes.
2. Add orthologs for the genes involved.
3. Re-enter the Tsc2 paper with resolved IDs and its disease model recorded.
4. Compile the per-layer edges views and run the five-part query: tissues and cell types affected, genes associated or regulating, drugs acting on those genes.

The design is wrong, and should be reworked before any bulk import, if any of these happens:

- The paper's claims still cannot be connected to the disease without a link written by hand for each one.
- The "affects" rows cannot be derived from the claims and contexts as recorded.
- The open-core view answers too little of the query to be useful.
- The query needs knowledge of the storage layout that a user could not be expected to have.

## Not in this note

Variants and GWAS study-level records, bulk imports, STRING's regulatory network, the single-cell atlas, and the format of the public query interface. They follow the trial.

## Decisions (all eight accepted by the owner on Dec 1, 2026)

| # | Decision | Decided |
| --- | --- | --- |
| 1 | Imported edges as claims, or as a separate record | Separate record |
| 2 | A new record for expression levels | Yes, settled together with KAN-112 and KAN-113 |
| 3 | Merge evidence by key, or explicit graded links | Explicit graded links |
| 4 | "Disease affects tissue": derived, stated, or both | Derived first |
| 5 | Add relationship types for imports | No; keep the source's name |
| 6 | One edges view, or one per licence layer | One per layer |
| 7 | Same source by two routes | Keep the direct import, report what is left out |
| 8 | Run the one-disease trial before any bulk import | Yes |
