# Schema-Fit Test on Twelve Papers

Dec 2, 2026

The one-disease trial showed the record format failing on the one paper it was tried on. Before the schema is changed on that evidence alone, twelve more papers were written down in the current format to see what else does not fit. No dataset was wired, no figure was read, and nothing was merged.

The short result: across 116 main findings in twelve papers, none was entered without loss. 81 were entered with something essential missing and 35 were not entered. Every entry still passed the paper check.

## How it was run

- **The sample was drawn first, with a recorded seed (20261202).** Six papers came from open-access research articles under CC BY with a deposited-data accession, any field of biology, first published 2022 to 2025: a random day, then a random eligible paper from that day. Six came at random from the 101 eligible papers among the 422 publications cited on the tuberous sclerosis backbone edges. The sample was used as drawn.
- **What would be measured was fixed before any agent ran.**
- **One agent per paper, each working alone.** Each got the paper's text with figure legends and back matter, the schema and the agent instructions on the main branch, and one added instruction: when something does not fit, record what and why and do not force it. Each was told not to read the project's notes on known problems with the format, and each reported that it had not.
- **Each agent listed the paper's main findings before extracting anything.** That list is the denominator. It then entered at most 12 claims and reported, for each finding, whether it was entered fully, entered with loss, or not entered.
- **The entries were checked afterwards.** The paper check was re-run on all twelve, and claims and unresolved terms were counted from the entry files, not from the agents' own totals.

## The sample

| | Paper | Kind, as the agent judged it | Main findings | Entered fully | With loss | Not entered | Claims |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Random | PMC9865638, mTORC2 under hypoxia in leukaemia stem cells | Research | 10 | 0 | 9 | 1 | 12 |
| Random | PMC10661562, a long non-coding RNA in colorectal liver metastasis | Research | 10 | 0 | 9 | 1 | 12 |
| Random | PMC9935392, proteomic time course of breast cancer cells | Research | 10 | 0 | 8 | 2 | 11 |
| Random | PMC11836771, allopolyploid marsh orchids | Research | 10 | 0 | 8 | 2 | 12 |
| Random | PMC12067993, a herbal decoction in rats | Research | 10 | 0 | 9 | 1 | 12 |
| Random | PMC8804340, circulating vesicles after surgery in mice | Research | 9 | 0 | 3 | 6 | 7 |
| Backbone | PMC4728318, eye-specific Tsc1 mouse model | Research | 9 | 0 | 8 | 1 | 12 |
| Backbone | PMC5726644, imaging of kidney tumours under everolimus | Research | 9 | 0 | 5 | 4 | 10 |
| Backbone | PMC10565506, a long-read sequencing method | Method | 10 | 0 | 4 | 6 | 5 |
| Backbone | PMC3520048, mTOR inhibitors in tuberous sclerosis | Review | 9 | 0 | 0 | 9 | 0 |
| Backbone | PMC7553946, soticlestat in mice | Research | 10 | 0 | 9 | 1 | 11 |
| Backbone | PMC12348565, trans-sodium crocetinate in lung injury | Research | 10 | 0 | 9 | 1 | 12 |
| | **All twelve** | | **116** | **0** | **81** | **35** | **116** |
| | Research articles only (10) | | 97 | 0 | 77 | 20 | 111 |

## Why findings did not fit

For each finding that was not entered fully, the agent wrote what was lost. Those 116 statements were then sorted by theme with fixed keyword rules. A statement can fall under several themes. The sorting was done once, by keyword, and was not checked by a second reader.

| Theme | Papers (of 12) | Findings (of 116) |
| --- | --- | --- |
| A condition or third party held only in free-text qualifiers | 12 | 43 |
| Several readouts in one result: a panel of markers, several genes, several measures | 12 | 37 |
| An entity with no kind or no term: a phospho-form, a gene set, a pathway, a phenotype, a cell line, a measurement | 11 | 46 |
| A null or non-significant result | 11 | 17 |
| Numbers or statistics missing, or only in figures or free text | 9 | 19 |
| A time course, a dose response or survival | 7 | 14 |
| More than two groups or arms reduced to one comparison | 6 | 14 |
| The context cannot hold it: two species, a site, a compartment | 6 | 10 |
| Left out because of this test's own cap of 12 claims | 3 | 6 |

The agents also chose one reason from a fixed list for 52 of the findings, mostly the ones not entered. By that list, the reasons seen in three or more papers were: more than two parties or a conditional claim (6 papers, 14 findings), a quantity or statistic that cannot be expressed (5 papers, 10), a null or negative result (4 papers, 4), no relationship type that fits (4 papers, 5), and an entity kind with nowhere to go (3 papers, 6). The rule set before the run was that a reason seen in three or more papers has to be handled before the schema change is built. All five qualify.

## Terms

Counted from the entry files, 263 identifier slots held a registry ID and 251 held an unresolved term: 49% unresolved. The agents listed 100 unresolved terms and classified them by kind:

| Kind | Terms |
| --- | --- |
| Phenotype or measured outcome | 23 |
| Assay | 16 |
| Pathway or process | 9 |
| Protein form (phospho-site, isoform) | 8 |
| Anatomy | 6 |
| Cell line | 6 |
| Chemical | 6 |
| Cell type | 4 |
| Disease | 4 |
| Organism | 3 |
| Variant | 3 |
| Other | 12 |

Two papers used rats and one used plants. The registry holds human and mouse only, so in those three the species itself was unresolved.

## What the trial found, seen again

The questions the one-disease trial raised were asked of every paper.

| | Papers (of 12) |
| --- | --- |
| Presents a disease model | 9 |
| A context needed more than one tissue or cell type | 10 |
| How a perturbation was delivered matters to the meaning | 11 |
| Key evidence is only in figures | 9 |

One agent, on a different paper, tried to record "a mouse model of this disease, with this genotype" in the disease field, was rejected by the check, and fell back to the bare disease ID. That is the gap the trial found, reached independently.

## Other findings

- **The paper check passes too easily.** It passed a review entered with zero claims, and it passed entries in which most terms are unresolved. A pass says the entry is well-formed, not that it says anything.
- **One paper was a review and one was a method paper.** The index labelled both as research articles. The review has no experiments of its own, so by the project's rule none of its nine findings is a claim. Six of the method paper's ten findings could not be entered: there is no relationship for "detects" or "validates", no entity kind for a genetic variant, and no place for a claim about a method.
- **One of the six backbone papers is not about tuberous sclerosis.** It abbreviates trans-sodium crocetinate as "TSC". It is cited on the disease's edges through the text-mining source, which is in the unreviewed layer.
- **Shard folders were named four different ways** for twelve papers, keeping two, three, four or five digits of the paper ID. The instructions do not give the rule.
- **A xenograft needs two species in one context,** the host and the implanted cells.

## What this means for the schema

The owner accepted items 2 to 6 on Dec 2, 2026, alongside the three changes item 1 confirms. Items 7 and 8 are proposals he has not ruled on. None is built.

1. **The changes already accepted are confirmed, not just for one paper.** Recording the disease on the model, several tissues per context, and how a perturbation was delivered each came up in nine or more of twelve papers.
2. **Conditions need structure.** A stimulus, a genetic background, a co-treatment or a rescue changes what a claim means, and today each sits in a free-text qualifier. This was the most common loss, in all twelve papers.
3. **A result often has several readouts.** One sentence reports a panel, and one claim holds one object. Either a claim can carry several objects from one experiment, or the instructions say plainly to enter one claim per readout with no cap. Part of this loss came from this test's own cap.
4. **More kinds of entity.** Phospho-forms, gene sets, pathways and processes, measured outcomes, cell lines, variants, and species beyond human and mouse.
5. **Designs beyond two groups.** Several arms, a time course, a dose response and survival each need a way to be stated as a claim, not only as a contrast on data.
6. **Null results need care.** "No effect" exists as a relationship. A non-significant trend, and a null over many unnamed targets, have nowhere to go.
7. **A kind of paper, with its own treatment.** Reviews as citation aggregators and as an answer key, never as claims. Method papers as a method record, with their biological by-products as ordinary claims.
8. **The check should fail an entry that says nothing,** and should report the share of unresolved terms.

## Limits

- **"Entered fully" is strict, and the count of zero should be read with that in mind.** A finding counted as entered with loss whether one readout of five was left out or the meaning changed. The agents were told to record every loss.
- **The denominator is each agent's own list of main findings.** Another reader would list different ones.
- **One agent per paper, one run each, one model.** Nobody checked that what was entered is right. This measures whether a paper can be written down, not whether it was written down correctly.
- **The cap of 12 claims was this test's rule,** not the project's, and it was named as the cause of six of the losses.
- **Twelve papers show the common misfits and miss the rare ones.** The random half came from papers with deposited data, so papers without data are not represented.
- **No figures were read.** Nine of twelve agents said key evidence was only there.
- **The themes were sorted by keyword, once.**

## Files

The draw script, its log, the list of papers, the agents' brief, the aggregation script and each agent's report and entry are kept outside the repository, with the paper texts, which are not committed anywhere.
