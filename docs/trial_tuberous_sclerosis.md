# One-Disease Trial: Tuberous Sclerosis

Dec 2, 2026

The schema design for imported sources (`docs/schema_design_imports.md`) named four results that would mean the design is wrong and should be reworked before any bulk import. This trial ran one disease end to end to find out. Two of the four happened.

## How it was run

The trial was set up so that it could fail.

- **The criteria came first.** What passes and what fails each of the four outcomes was written down before the paper was re-entered and before any linking code existed.
- **Two agents, kept apart.** One agent re-entered the pilot paper on Tsc2 loss in neural stem cells (PMC10724693) from its dry-run draft. It resolved identifiers and recorded the disease the model stands for. It was not told the backbone's disease ID or how linking would work. A second agent wrote the linking rule, the derived rows and the five-part view against fixtures of its own, and did not see the real entry.
- **A prediction came before the join.** After the entry was delivered and before the code was, what the entry alone implied was written down: 6 of 14 claims would link, and no "affects" row would be produced.
- **The entry was not edited afterwards.** The code was run on the entry as delivered.

Inputs: the paper entry on branch `kan-129-tsc2-entry` (commit `55091bd`), the code on branch `kan-129-disease-view` (commit `7f8ee54`), and the Open Targets slice for tuberous sclerosis (MONDO:0001734, release 26.09) with the licence layers set on Dec 1 and 2, 2026. The outputs are in `docs/trial_tuberous_sclerosis/`.

## What the entry held

The content agent changed identifiers and context fields only. All 14 claims kept their IDs, quotes, relationships and directions, and the entry passed the paper check.

- Every claim's subject is a knockout of mouse Tsc2, now resolved to its Ensembl ID.
- Four readout genes, one brain region (for two of three contexts), one cell type and one assay were resolved.
- Phospho-4E-BP stayed unresolved, because the registry has the gene and not its phospho-form. Eight readouts that are phrases stayed unresolved.
- The paper has three contexts. The agent recorded the disease on one: the in-vivo electroporation model, which the authors call "a model of TSC hamartomas". It chose MONDO:0001734, the same ID the backbone uses. It left the disease empty on the cultured neural stem cells and on the single-nucleus data, because the authors do not call either a disease model in so many words.
- The one context with a disease has an unresolved tissue. The draft put two regions, the ventricular-subventricular zone and the striatum, in a field that holds one.

## Results

| | Open core | Open core with share-alike |
| --- | --- | --- |
| Claims in the entry | 14 | 14 |
| Claims whose context records the disease | 6 | 6 |
| Claims linked to the backbone by rule | 6 | 6 |
| Link rows (6 claims by 5 TSC2 edges) | 30 | 30 |
| "Affects" rows: tissues | 0 | 0 |
| "Affects" rows: cell types | 0 | 0 |
| Genes associated with the disease | 422 | 422 |
| Regulation rows | 5 | 5 |
| Drugs with a target | 0 | 10 |
| Drugs acting on a gene associated in the view | 0 | 1 |

All six links are through a one-to-one, high-confidence ortholog (mouse Tsc2 to human TSC2). Every link is `proposed` and every claim is unverified, because a claim verification status is not built.

## Verdicts

**1. Do claims connect to the backbone by rule? No.** The criterion was that every claim perturbing a gene whose human ortholog is associated with the disease links from the rule alone. All 14 claims perturb Tsc2. Six linked. The other eight sit in contexts with no disease recorded, and the rule requires the disease. The rule itself held: it gave no link in any of the negative controls below.

**2. Can "disease affects this tissue" rows be derived? No.** No row was produced. The six claims that record the disease have no resolved tissue and no cell type. The eight claims with a resolved tissue record no disease. A second problem stands even if rows had been produced: this knockout was delivered into one brain region by the experimenter, and no field in an entry says so. A row would report where the experiment was done, not where the disease acts.

**3. Does the open core answer enough? In part.**
- Associated genes: yes. 422 genes, with TSC2 and TSC1 first, each supported by five open sources, and the six linked claims shown under TSC2.
- Regulation: five rows, all from the six linked claims. Every readout in them is an unresolved phrase, so they can be read and cannot be joined to anything.
- Tissues and cell types: no, for the reasons under verdict 2. Licences are not the cause.
- Drugs: the open core alone lists 11 drugs linked to the disease and no drug target, as expected, since targets come from a share-alike source. With the share-alike layer, 10 drugs have targets and one of them acts on a gene associated with the disease in the view: aspirin on PTGS2, which is associated through a mouse phenotype score. That meets the criterion as written and is not a useful answer. Everolimus, the approved drug, is recorded against FKBP1A, and neither FKBP1A nor MTOR is associated with the disease in this view.

**4. Does the query need knowledge of the storage layout? No.** One command with the disease ID returns all five parts and says which layer answered each. It takes two folder paths, and the drug targets need a second run on the combined layer, which the output of the first run points to.

## Controls

Each control was run on a copy of the real entry against the real backbone. None is a result about the paper.

| Control | Claims linked |
| --- | --- |
| No disease recorded on any context | 0 |
| A different disease on the context (Parkinson disease) | 0 |
| A perturbed gene with no human ortholog (Xist) | 0 |
| Mtor under a different disease, open core and unreviewed layer | 0 |
| Subject is a gene and not a perturbation | 0 |
| Mtor under the trial disease, open core | 0, because MTOR is not associated there |
| Mtor under the trial disease, unreviewed layer | 6, through text-mining edges |

## What the result would have been with one field filled differently

These are counterfactuals, run on copies. They are not results.

- With the disease recorded on all three contexts, 14 of 14 claims link, and one tissue row (8 claims) and one cell-type row (5 claims) are produced. An agent following the paper would not record it that way, because the authors present only one of the three systems as a disease model.
- With one region also given for the unresolved tissue, the tissue row holds all 14 claims.

So the rule does not need a hand-written link per claim. It needs the disease to be on record, and the entry format made it easy to leave off.

## What changes before a bulk import

The owner accepted all six of these on Dec 2, 2026. None is built yet.

1. **Record the disease a model stands for once, on the model.** Today it is a field of each context, and a careful agent fills it only where the authors say so in that context. This paper makes the same knockout in two ways, by electroporation into one region and by an inducible Cre in neural stem cells, and the authors call only the first a disease model. So a model record alone would link the same 6 claims. It is the weaker gene-only link in proposal 2 that carries the other 8.
2. **Grade a gene-only link.** A claim that perturbs a disease gene, with no disease on record, could link at a weaker, visible grade instead of not at all.
3. **Let a context name more than one tissue.** One field held two regions and so resolved to none.
4. **Record how a perturbation was delivered.** Without it an "affects" row cannot separate "the disease affects this tissue" from "the experimenter put the knockout there".
5. **Give readouts that are not genes somewhere to resolve to.** Phospho-proteins, phenotypes and processes made up 10 of the 14 objects and all stayed unresolved.
6. **Ask for all of this in the agent instructions.** The dry-run agents, told nothing, recorded no disease at all.

The imported tables, the licence layers and the single query command held up and need no rework from this trial.

## Limits

- One paper. Its 14 claims share one shape, a knockout of one gene, so this tested one pattern once.
- One content agent ran once. Its instruction said to record a disease only where the authors present the system as a model of it, and not to infer one from the gene. A looser instruction would have linked more claims. The dry-run draft, written with no instruction about disease, recorded none. The outcome depends on that wording, which is itself the finding in proposal 1.
- No data is wired for this paper, so the evidence under an edge is claims only. Whether deposited data supports each claim was not tested.
- Every claim is unverified, and every link is proposed.
- Disease matching is by exact ID. The registry holds no disease hierarchy, so a context recording a subtype would not have matched. The agent happened to choose the backbone's own term.

## Reproducing it

With the paper entry and the code on one checkout, and the slice's tables built:

```
a4b compile-edges --tables-dir <tables> --out-dir <views> --combine open_core share_alike
a4b disease-view MONDO:0001734 --papers-root papers --views-dir <views> --layer open_core
a4b disease-view MONDO:0001734 --papers-root papers --views-dir <views> --layer combined
```
