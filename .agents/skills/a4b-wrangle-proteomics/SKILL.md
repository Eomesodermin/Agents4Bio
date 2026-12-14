---
name: a4b-wrangle-proteomics
description: Wrangle LFQ, TMT, and iBAQ proteomics tables into log2_intensity Route B dataset adapters with NaN missingness and channel/plex samples.tsv mappings.
licence: MIT
min_sdk_version: "0.1.0"
---

# Agents for Biology: Proteomics Wrangling Skill

Use this skill when building or auditing a Route B proteomics dataset adapter (`datasets/<dataset_id>/`) for LFQ, TMT, DIA, or iBAQ protein/peptide tables in Agents for Biology.

**Division of labor (strict):** Coding agents perform deposit discovery, intensity scale detection, missing-value auditing, protein ID resolution, and `samples.tsv` channel/plex mapping. Never write custom differential abundance, hurdle, imputation, or statistical models in `parse.py` — the locked Stage-2 `a4b model-dataset` (`a4b run-dataset` harness) runs all statistical math (OLS `log2FC` + two-sided Fisher `hurdle_p_value`) so cross-paper models remain deterministic and comparable.

Read `docs/DATASETS.md` (`https://agents4bio.com/datasets.txt`) for shared Route B rules and validation commands.

## 1. Deposit discovery and table parsing

1. Locate the public proteomics deposit (PRIDE, MassIVE, ProteomeXchange, Panorama, or journal supplementary tables such as `proteinGroups.txt`, DIA-NN `pg_matrix.tsv`, Spectronaut reports, or supplementary Excel sheets).
2. Stage downloaded files outside Git (`--input-dir <outside_dir>`), inspect columns and SHA-256 via `a4b peek-file`, and use `sdk.read_tsv`, `sdk.read_csv`, or `sdk.read_excel(..., sheet=..., cell_range=...)` with `sdk.coerce_numeric` to detect non-numeric text (`"NA"`, `"Filtered"`, `"Inf"`, comma decimals).
3. Filter out decoy (`REV__`) and contaminant (`CON__`) rows only when explicitly documented in `parse.py` / `manifest.yaml` comments, recording exact filter counts loudly.

## 2. Intensity scale detection (`log2_intensity`) and missing-value semantics

- **Declare `declared_scale: log2_intensity`** in `manifest.yaml` for quantitative proteomics intensities (`author_model_spec.test: hurdle_proteomics` may be noted as metadata).
- **Log2 vs linear LFQ/TMT/iBAQ detection:**
  - `checker.py` refuses `log2_intensity` matrices containing any value `> 64.0` (which indicates linear LFQ/TMT/iBAQ intensities rather than log2 values).
  - If the deposited table reports linear intensities (`> 64`, strictly positive, typical range `10^4`–`10^{11}`), verify from column headers/Methods that values are linear raw/LFQ/TMT intensities and apply `np.log2` cleanly in `parse.py` after turning non-positive/missing placeholders into `NaN`.
  - If the deposited table is already log2-transformed (typically values in `0..35`, or signed log2 ratios centered near `0`), pass values through unchanged — never double-log!
- **Missing-value semantics (critical):**
  - Keep undetected / missing intensities as `NaN`, **never** `0.0`!
  - In `models.py`, `0.0` and negative floats count as **detected** (`np.isfinite`). Imputing zeros or minimum values collapses the hurdle test (`hurdle_p_value = 1.0`) and biases `log2FC`.
  - `checker.py` emits `suspected_zero_for_missing` if more than 5% of finite `log2_intensity` values equal `0.0`. Distinguish genuine `0.0` log2 ratios from zero-padded missing LFQ/iBAQ intensities before exporting.

## 3. Peptide vs protein-group IDs

- Prefer protein-level quantification tables when available; if aggregating peptides or mapping protein groups (`Majority protein IDs` / `Protein.Group`), document the deterministic primary accession rule (for example, leading reviewed UniProt accession or gene symbol column) and resolve via `sdk.map_features(raw_ids, taxon=TAXON)`.
- Retain unmapped proteins as `UNRESOLVED:<source_id>` rather than dropping them silently, and verify `parse.py` never collapses distinct features onto one shared registry ID without explicit handling.

## 4. `samples.tsv` channel/plex, replicate, and covariate mapping

- Map every MS run, TMT reporter channel (`TMT126`–`TMT131`), or LFQ sample column to `sample_id` and its biological `replicate_unit_id` (`donor`, `animal`, `independent_culture`, etc.).
- Record TMT plex or MS acquisition batch in the `batch` column; verify `batch` is constant within technical injections sharing a `replicate_unit_id` and check whether plex is collinear with treatment arm (`dropped_covariates.batch: collinear_with_group:...` when confounded).
- Map `sex` (`female`/`male`/`ambiguous`/`unknown`) with `manifest.yaml` `sex_evidence` when reported.

## 5. Validation and second-agent sample-sheet audit

Run `a4b check-dataset datasets/<dataset_id> --input-dir <outside_dir> --i-wrote-this-adapter` and locked `a4b run-dataset` / `a4b model-dataset`. A second independent contributor audits `samples.tsv` (channel/plex mapping, arm assignment, biological replicate grouping, covariates, sex) and submits `papers/<shard>/<PMCID>/sample_sheet_audits/<lowercase_login>.yaml`.
