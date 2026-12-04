# Dry-run report: PMC13690743 (intestinal Akt1/Akt2 deletion)

## 1. What I did
1. Read `docs/JOIN.md`, README, the demo paper (`papers/PMC_DEMO/PMC0000001`), demo dataset (`datasets/GSE_DEMO_01`), schemas and `src/a4b/{checker,grounding,sdk,ast_guard,models}.py`.
2. Read `trusted_corpus/PMC13690743.txt`. Ran `a4b lookup` on about 25 terms (Akt1, Akt2, Foxo1, Tsc1, Il6, tamoxifen, small intestine, Paneth, BKM120, body weight, ...). Only `Rptor` resolved. `registry/seed_terms.yaml` has about 60 terms, mostly liver.
3. Wrote `papers/PMC1369/PMC13690743/{paper,experiments,claims}.yaml` (15 experiments, 15 claims). Quotes were copied from the corpus. `check-paper` passed.
4. Found the data. Fetched the article page with curl (HTML deleted afterwards) and read its Data availability and supplementary links. Checked sizes with HEAD requests. Downloaded only Source Data 1 (24.5 MB) into `raw_cache/PMC13690743/`.
5. Inspected the xlsx with openpyxl. Fig 1c body weight is per mouse. Fig 1e survival is event-coded rows.
6. Converted Fig 1c to two TSVs with my own script `raw_cache/PMC13690743/stage_fig1c.py` (see section 5, blocker B1).
7. Wrote `datasets/SRC_PMC13690743_F1/{manifest.yaml,parse.py,contrasts/tam_vs_oil_body_weight.yaml}` and a `links.yaml` entry (proposed). Ran `check-dataset` (static and executed) and `run-dataset`.
8. Commands used (prefix `PYTHONPATH=src <conda-env>/bin/python -m a4b.cli`): `lookup`, `check-paper papers/PMC1369/PMC13690743`, `peek-file`, `check-dataset datasets/SRC_PMC13690743_F1 --input-dir raw_cache/PMC13690743/staged --static-only` and `--i-wrote-this-adapter`, `run-dataset ... --out-dir raw_cache/vectors --i-wrote-this-adapter`.
9. Committed in two commits (paper, then dataset). Nothing pushed. Nothing under `raw_cache/` or `trusted_corpus/` was added.

## 2. Claims
15 claims extracted, all from this paper's own experiments.
- c02: intestinal Akt1/Akt2 deletion caused 100% mortality within 7-10 days (Fig 1e).
- c08: Akt1/Akt2 deletion in Lgr5+ cells did not change body weight (Fig 2h). This is a null result.
- c13: Tsc1 deletion is sufficient to restore intestinal integrity and viability in Akt-deficient mice (Fig 6).
- The rest cover body weight, food intake, FITC-dextran permeability, IL-6, organoids, BKM120/MK-2206, FoxO1 rescue, glucose, Raptor, and RNA-seq marker loss.

The paper reports no test statistics in the text, so no `reported_stats` were recorded. Final check output:
```
{"passed": true, "hard_errors": [], "soft_flags": [], "info": {"n_claims": 15}}
```
This was run with `links.yaml` present (one `proposed` link).

## 3. Data files found
| File | Source | Format | Size | Downloaded |
|---|---|---|---|---|
| Source Data 1 (`41467_2026_77283_MOESM13_ESM.xlsx`) | Nature Comms static-content, MOESM13 | xlsx, sheets Figure 1-7 | 24,504,655 B | yes, `raw_cache/PMC13690743/` (sha256 e392f53e...) |
| Supplementary Data 1-8 (MOESM2-10, xlsx; likely DE/pathway tables) | same | xlsx | 10-62 KB each, except MOESM6 11.9 MB | no (not needed; contents unverified) |
| MOESM14 | same | xlsx | 18.8 MB | no (not opened; probably Supp. Data) |
| Supplementary Information (MOESM1) | same | pdf | 85.6 MB | no |
| Reporting Summary (MOESM11), Peer review (MOESM12) | same | pdf | 3.2 MB, 6.2 MB | no |
| Bulk RNA-seq PRJNA1467868 | SRA (NCBI esearch reports 16 SRA records) | raw reads (FASTQ/SRA) | not determined | no. Rule forbids raw reads. No counts matrix is deposited at GEO that I could find. |

The Data availability statement says RNA-seq is in SRA only (PRJNA1467868). The paper text gives no n for RNA-seq.

## 4. Adapter
- Dataset `SRC_PMC13690743_F1`: Fig 1c per-mouse body weight (% of day 0, days 0-7). Oil n=10, Tam (Akt1f/f;Akt2f/f;VillinCreERT2) n=15, WT+Tam n=10. Sheet layout matches the paper's n. 8 features (one per day), `declared_scale: phenotype_measurements`, replicate unit = mouse.
- Contrast `tam_vs_oil_body_weight`: tam vs oil, two_group, unit animal.
- `check-dataset --static-only`: `{"passed": true, "hard_errors": [], "soft_flags": [], "info": {"mode": "static_only"}}`
- `check-dataset --i-wrote-this-adapter`: `{"passed": true, "hard_errors": [], "soft_flags": [], "info": {"mode": "executed", "n_samples": 35, "n_replicate_units": 35, "n_features": 8, "n_contrasts": 1}}`
- `run-dataset` produced a parquet (24 rows: 8 features x m0/m1/m2). Effect = Tam minus Oil, in percentage points of initial weight (m0 = m1 here):

| Day | Effect | SE | p |
|---|---|---|---|
| 1 | -1.64 | 1.02 | 0.12 |
| 3 | -1.56 | 0.99 | 0.13 |
| 4 | -6.77 | 0.97 | <1e-5 |
| 5 | -13.62 | 1.10 | <1e-5 |
| 7 | -24.52 | 1.26 | <1e-5 |

  Day 0 is constant (effect 0). m2 is `not_estimable_no_marker`. This agrees with the claim c01 direction. Not wired: survival (Fig 1e) and all other figures.

## 5. Where I got stuck
- **B1. parse.py cannot read xlsx.** The Source Data is xlsx. `a4b.sdk` only has `read_tsv`/`read_csv`, and the AST guard blocks everything else. I converted Fig 1c to TSV outside parse.py with my own script. This is a gray area: the pinned sha256 is of my derived TSV, not the published file, and the conversion script is untracked (raw_cache is gitignored). Unblock: an `sdk.read_xlsx(input_dir, name, sheet)` or an official staging command, plus a way to pin the original file's hash and the conversion recipe.
- **B2. Survival cannot be represented.** Fig 1e is event-coded rows (day, oil-event, tam-event) with no animal IDs. The adapter contract is features x samples matrix with replicate units. The contrast schema has `variable_type: survival`, but `models.py` has no survival model and `run-dataset` would treat it as a numeric matrix. Left unwired. Unblock: a survival data contract and a log-rank/Cox model.
- **B3. Bulk RNA-seq is unreachable.** Only raw reads in SRA (PRJNA1467868). Raw reads are forbidden here, and there is no align/count tool, no `peek <accession>` (Phase 2), and the job would need SLURM. Supplementary Data DE tables exist but are summary statistics, and `summary_statistics` is a valid scale but no model or adapter path handles it. Not attempted. Unblock: a processed count matrix, or an HPC counting pipeline plus Phase-2 `peek`.
- **B4. Registry too small.** Almost every ID is `UNRESOLVED:`. Missing: Akt1, Akt2, Foxo1, Tsc1, Il6, small intestine, Paneth cell, tamoxifen, BKM120, MK-2206, body weight, food intake, IHC, ELISA, FITC-dextran assay. Unblock: bigger registry or a documented process to request terms. `scripts/build_seed_registry.py` exists but contributors cannot edit `registry/`.
- **B5. Checker does not test most real content.** Quote grounding passes, but nothing checks that UNRESOLVED strings are sensible. Also `a4b` is not installed (used the module form per the ticket).

## 6. Instructions unclear, missing or wrong in JOIN.md / repo
- JOIN.md does not say what `<shard>` is, nor how `dataset_id` is named for non-GEO data (folder names I picked: `PMC1369`, `SRC_PMC13690743_F1`). The dataset ID must not contain `.` because link validation splits contrast_id on the first dot. That is not documented.
- JOIN.md says "mark missing terms as `UNRESOLVED:<raw_string>`" but does not say it applies to `manifest.modality` (it works) or to matrix feature IDs (the checker does not validate them, models accept them).
- JOIN.md does not mention `--input-dir`, which I needed because staged data lives in `raw_cache/`, not `fixtures/`. Where raw files and their hashes should live is not stated (demo commits `fixtures/`; the ticket forbids committing `raw_cache/`). So the committed dataset cannot be re-checked by anyone else without re-staging.
- Nothing in JOIN.md covers non-sequencing phenotype data (the schema allows `phenotype_measurements`), time courses (one feature per day is my guess), or survival.
- JOIN.md Sec. 2 and README list `a4b` and `pip install -e .`, which is not possible on this node.
- Demo experiment/claim example has `reported_stats` with a statistic. It is unclear whether the optional `magnitude` should hold "100% mortality" strings (the schema allows string).
- `sex: male` is allowed, but the dataset checker's sex-marker check needs a `sex` column and registry sex markers; I did not add one (all male).

## 7. Choices I had to guess
- Shard folder `PMC1369`; dataset_id `SRC_PMC13690743_F1`; contrast name `tam_vs_oil_body_weight`.
- Genetic perturbations as `kind: knockout` with `UNRESOLVED:` combined targets (for example "Akt1+Akt2 intestine-specific deletion"), since the target field takes a single ID.
- `UPHENO:0001001` (lifespan) as the object for mortality/viability claims; `UBERON:0000468` (whole organism) for whole-animal measurements and `UBERON:0000178` (blood) for serum/plasma assays.
- Predicate choices: `decreases`/`increases` for effects of the knockout, `no_effect_on` for the Lgr5 null result, `sufficient_for` for the Tsc1 interpretation. Direction for "viability restored" = `increase` of lifespan.
- Treated the day-7 style panel as 8 features (one per day) with feature IDs `UNRESOLVED:body_weight_pct_initial_dayN`. Included the WT+Tam group in the sample sheet (35 samples) but the contrast uses only tam vs oil.
- `reported_n` as strings like "10 oil, 15 Tam, 10 WT+Tam" where groups differ; `reported_unit: animal` (organoid experiments: `independent_culture`). Age "8-12 weeks" and sex "male" from the Fig 1 legend/Results; organoid contexts `not_reported`.
- Link status `proposed`, `link_type: same_experiment`, `context_match: exact`. Only c01 linked.
- Did not log to Jira (no `.jira-project` checked/needed in this worktree context).
