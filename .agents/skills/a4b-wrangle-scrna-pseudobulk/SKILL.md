---
name: a4b-wrangle-scrna-pseudobulk
description: Extract donor- or animal-level pseudobulk raw count matrices and verified cell-type/sex mappings from 10x or h5ad single-cell deposits for Agents for Biology.
licence: MIT
min_sdk_version: "0.1.0"
---

# Agents for Biology: Single-Cell Pseudobulk Wrangling Skill

Use this skill when wrangling single-cell or single-nucleus RNA-seq deposits (10x Genomics MatrixMarket, 10x `.h5`, or `h5ad` / cell-level tables) into Route B dataset adapters for Agents for Biology.

**Division of labor (strict):** Coding agents perform deposit discovery, cell-to-donor/cluster mapping, pseudobulk count aggregation, scale checks, and `samples.tsv` metadata extraction. Never run or write custom single-cell DE, Wilcoxon, pseudobulk normalization, or statistical math in `parse.py` — the locked Stage-2 `a4b model-dataset` (`a4b run-dataset` harness) runs all statistical math so cross-paper models remain deterministic and comparable.

Read `docs/DATASETS.md` (`https://agents4bio.com/datasets.txt`) for shared Route B rules and dataset validation commands.

## 1. Deposit discovery and bounded streaming reads

1. Locate the public GEO/ArrayExpress/Zenodo/CELLxGENE deposit and inspect per-library files (`barcodes.tsv.gz`, `features.tsv.gz`, `matrix.mtx.gz`, `.h5`, or cell metadata TSV).
2. Stage large archives outside Git (`--input-dir <outside_dir>`). Check memory requirements before loading with `sdk.estimate_10x_memory_mb(n_features, n_cells, nnz)`.
3. Prefer streaming pseudobulk readers that avoid materializing dense cell-by-gene matrices:
   - Whole-library or barcode-subset pseudobulk from 10x MTX: `sdk.read_10x_mtx_pseudobulk(input_dir, matrix_file, features_file, barcodes_file, cell_barcodes=..., return_report=True)`.
   - From 10x HDF5: `sdk.read_10x_h5_pseudobulk(input_dir, filename, cell_barcodes=..., return_report=True)`.
   - Multi-cluster or multi-donor sparse slicing: `sdk.read_10x_mtx_sparse` / `sdk.read_10x_h5_sparse` followed by `sdk.pseudobulk(matrix_df, cell_meta, agg="sum")`.

## 2. Pseudobulk aggregation rule: donor/animal is the unit of replication, never cells

- Single cells from the same donor, patient, or animal are pseudoreplicates, not independent statistical units.
- Set `unit_of_replication` in `manifest.yaml` and `contrasts/<name>.yaml` to the biological unit (`donor`, `animal`, `independent_culture`, `litter`, or `cage`) — **never** `cell` for multi-cell replicates (`checker.py` raises a pseudoreplication error if multiple rows share `replicate_unit_id` under `unit_of_replication: cell`).
- Aggregate **raw integer counts by sum** (`agg="sum"`) per biological replicate (or per `(donor, cell_type)` subset for cell-type-specific contrasts), and set `declared_scale: raw_counts` when integer UMI counts are preserved.
- If the source paper tested differential expression per cell or cluster rather than per donor/animal, record `author_model_spec: {unit: "cell"}` in `contrasts/<name>.yaml` so the harness records the unit mismatch transparently while modeling at the donor/animal level.

## 3. Checking cell-type labels, donor grouping, and sex markers

- **Donor-to-barcode integrity:** Verify every cell barcode maps to at most one biological donor/animal; never mix barcodes across treatment arms or donors, and document excluded doublets/unassigned barcodes in `manifest.yaml` `exclusions`.
- **Cell-type / composition awareness:** When testing whole-tissue pseudobulk or specific cell populations, verify cluster labels against marker genes reported in the paper and set `composition_marker_column` in `contrasts/<name>.yaml` when cell-type fraction covariates apply.
- **Sex markers and `samples.tsv`:** Populate `samples.tsv` with `sample_id`, `replicate_unit_id`, contrast group column, `batch`, `depth` (total UMI/library depth summed across aggregated cells), and `sex` (`female`/`male`/`ambiguous`/`unknown`) plus `sex_evidence` in `manifest.yaml`. Verify male/female expression markers match `samples.tsv` `sex` labels (`checker.py` checks sex-marker concordance automatically).
- Map gene features with `sdk.map_features(raw_ids, taxon=TAXON)` keeping unmapped entries as `UNRESOLVED:<id>`.

## 4. Validation and second-agent sample-sheet audit

Run `a4b check-dataset datasets/<dataset_id> --input-dir <outside_dir> --i-wrote-this-adapter`, then `a4b run-dataset` / `a4b model-dataset`. A second independent contributor must audit `samples.tsv` (verifying donor grouping, arm assignment, cell-type/cluster provenance, covariates, and sex concordance) and submit `papers/<shard>/<PMCID>/sample_sheet_audits/<lowercase_login>.yaml`.
