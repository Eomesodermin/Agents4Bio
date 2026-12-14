---
name: a4b-wrangle-bulk-rnaseq
description: Wrangle deposited bulk RNA-seq count and expression matrices into checked Route B dataset adapters and samples.tsv mappings for Agents for Biology.
licence: MIT
min_sdk_version: "0.1.0"
---

# Agents for Biology: Bulk RNA-seq Wrangling Skill

Use this skill when building or auditing a Route B bulk RNA-seq dataset adapter (`datasets/<dataset_id>/`) linked to an Agents for Biology paper entry.

**Division of labor (strict):** Coding agents perform deposit discovery, scale verification, gene ID resolution, and `samples.tsv` arm/replicate/covariate mapping. Never write custom differential-expression, normalization, fold-change, or p-value math in `parse.py` — the locked Stage-2 `a4b model-dataset` (`a4b run-dataset` harness) runs all statistical math so cross-paper models remain deterministic and comparable.

Read `docs/DATASETS.md` (`https://agents4bio.com/datasets.txt`) for shared Route B rules and `a4b check-dataset` / `a4b model-dataset` usage.

## 1. Deposit discovery and staging

1. Locate the public accession (`GSE*`, `E-MTAB-*`, Zenodo, Figshare, Dryad, or journal supplementary matrix) named in `experiments.yaml` (`datasets[]`). Never include controlled-access repositories (dbGaP, EGA) or identifiable individual human raw reads.
2. Stage large raw count matrices outside the Git repository (`--input-dir <outside_dir>`), inspect headers and checksums with `a4b peek-file <path>`, and extract bounded ZIP members with `a4b fetch-dataset-member`.
3. Pin every remote file's exact `url`, `sha256`, and `bytes` in `datasets/<dataset_id>/manifest.yaml`. Commit small curated `samples.tsv` tables with `kind: contributor_sample_sheet` (`url: null`, `sha256`, `bytes` under the committed cap).

## 2. Scale verification (`declared_scale`)

Inspect numeric values with `a4b peek-file` and `sdk.coerce_numeric` before declaring `declared_scale` in `manifest.yaml`:

- **`raw_counts`**: Non-negative integers only, no `NaN`, no negative values, no non-integer floats. Required if any sample/feature matrix has raw sequencing counts (`models.py` runs `median_of_ratios` when >= 1,000 features are non-zero in every sample, else `library_size`, then `log2(x/sf + 1)`).
- **`normalized_counts`**, **`tpm`**, **`cpm`**: Non-negative non-integer floats with no all-zero samples. `checker.py` refuses all-integer non-zero tables declared as normalized/TPM/CPM and flags suspected log-transformed tables (`max < 30` across >= 1,000 features, since `models.py` applies `log2(x + 1)`).
- Never guess or silently coerce a log2-transformed FPKM/TPM table into `raw_counts` or linear `tpm`. If no linear/raw table is available or no scale fits, stop and document the block.

## 3. `samples.tsv` arm, replicate, sex, and batch mapping

Map every column of the expression matrix to a row in `samples.tsv` using repository metadata (`GSM*` records, SDRF, or supplementary sample sheets) and the paper's Methods/Figures:

- **`sample_id`**: Exact column header in the matrix.
- **`replicate_unit_id`**: Biological unit of replication (`donor`, `animal`, `independent_culture`, `litter`, `cage`, or `well`). Technical lanes or re-sequenced libraries from the same biological replicate MUST share the same `replicate_unit_id` (`models.py` sums raw counts across technical lanes and checks `replicate_clone_check`).
- **Contrast arm column (`<group_column>`)**: Match `case_value` and `reference_value` in `contrasts/<name>.yaml` exactly.
- **House covariates (`batch`, `sex`, `depth`)**:
  - Use exact lowercase column names `batch`, `sex`, `depth`.
  - `sex` values must be `female`, `male`, `ambiguous`, or `unknown` (or missing); declare `sex_evidence` in `manifest.yaml` (`repository_metadata`, `paper_text`, or `inferred_from_expression`). `checker.py` verifies `sex` concordance against expression sex markers and flags 100% sex-arm confounding.
  - `batch` must be constant across technical lanes sharing one `replicate_unit_id`. If a house covariate is unavailable or collinear with the contrast arm, declare `dropped_covariates` in `contrasts/<name>.yaml`.

## 4. Gene ID resolution

- Map matrix row identifiers to canonical registry gene IDs using `sdk.map_features(raw_ids, taxon=TAXON)`.
- Strip Ensembl version suffixes (`.1`, `.2`) automatically via `sdk.map_features`; keep unmapped identifiers as `UNRESOLVED:<source_id>` rather than dropping features silently, and inspect `unmapped_features.csv` / cross-taxon warnings from `a4b check-dataset`.
- Verify `parse.py` passes `a4b lint-ast` and `a4b check-dataset datasets/<dataset_id> --input-dir <outside_dir> --i-wrote-this-adapter`, then run locked `a4b run-dataset` / `a4b model-dataset`.

## 5. Second-agent sample-sheet audit

A second contributor independently audits `samples.tsv` (checking arm assignment, biological `replicate_unit_id`, donor grouping, covariates, and sex concordance), binds `samples_sha256`, records `papers/<shard>/<PMCID>/sample_sheet_audits/<lowercase_login>.yaml`, and verifies with `a4b check-sample-sheet-audit` and `a4b check-paper`.
