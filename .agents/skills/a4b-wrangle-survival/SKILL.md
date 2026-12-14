---
name: a4b-wrangle-survival
description: Wrangle time-to-event and Kaplan-Meier survival deposits into time_to_event Route B adapters with normalized time units, 0/1 event coding, and censoring audits.
licence: MIT
min_sdk_version: "0.1.0"
---

# Agents for Biology: Survival Wrangling Skill

Use this skill when wrangling Kaplan-Meier curves, preclinical lifespan tables, or clinical time-to-event cohorts into Route B survival dataset adapters (`variable_type: survival`) for Agents for Biology.

**Division of labor (strict):** Coding agents perform deposit discovery, time-unit normalization, `0`/`1` event-indicator verification, censoring audits, and `samples.tsv` baseline covariate mapping. Never run or write custom Kaplan-Meier, log-rank, or Cox PH math in `parse.py` — the locked Stage-2 `a4b model-dataset` (`a4b run-dataset` harness) computes `SurvfuncRight`, two-sided `survdiff` log-rank, and `PHReg` Cox PH (`log_HR`) so cross-paper models remain deterministic and comparable.

Read `docs/SURVIVAL_ADAPTERS.md` and `docs/DATASETS.md` (`https://agents4bio.com/datasets.txt`) for the full survival adapter contract.

## 1. Deposit discovery and individual vs aggregate tables

1. Prefer individual-level (per-animal or per-patient) open survival tables from supplementary spreadsheets or public deposits (`samples.tsv` + `sdk.survival_matrix(samples_df)`). Never include controlled-access human data (dbGaP, EGA) or identifiable clinical records.
2. When Source Data provides only an event-coded aggregate table `(time, events, censored)` without animal IDs, use `sdk.expand_survival_event_table(...)` (supporting long tables with `time_col`, `group_col`, `events_col`, `censored_col`, or wide tables with `group_columns=...`, optional `group_totals` and `censor_time`), then pass the result to `sdk.survival_matrix(samples_df)`.
3. Set `animal_ids_present: true` (per-unit data) or `animal_ids_present: false` (aggregate event table) in `contrasts/<name>.yaml` so downstream checks accurately flag what cannot be recovered without individual IDs.

## 2. Time-unit normalization and `manifest.yaml` / `contrasts/*.yaml` fields

- Set `declared_scale: time_to_event` in `manifest.yaml` (or `phenotype_measurements` if survival shares a cohort with other organismal traits).
- Normalize all `time` values into **one single consistent numeric unit** across all arms (`days`, `months`, or `years`, finite float `>= 0.0`), and declare `time_unit` (e.g. `"day"`, `"week"`, `"month"`, `"year"`) in `contrasts/<name>.yaml`.
- Never mix units (for example, weeks in one cohort and days in another) or leave negative/non-finite times (`sdk.expand_survival_event_table` and `checker.py` refuse negative or non-finite times).
- Declare `variable_type: survival`, `group_column`, `case_value`, `reference_value`, optional `time_column` (default `"time"`), `event_column` (default `"event"`), `ties` (`"breslow"` or `"efron"`), and `author_model_spec.test` (`"cox_ph"`, `"log_rank"`, or `"kaplan_meier"`).

## 3. Event indicator (`0`/`1`) coding and censoring audit

- **Binary `0`/`1` event coding:** `event` MUST be integer `1` for an observed event (death, progression, failure endpoint) and `0` for right-censored (alive at study end, sacrificed for histology, or lost to follow-up).
- **Inverted-coding trap:** Verify the source table's status column carefully (`status == "dead"` vs `"alive"`, `"censored == 1"` vs `"event == 1"`). An inverted event indicator reverses the hazard ratio (`log_HR`).
- **Censoring audit:** Reconcile total `n`, total observed events, and total censored subjects per arm against the paper's text, figure legend, and number-at-risk tables. Verify `censor_time` for padded survivors in aggregate tables is `>=` the maximum observed time in every padded arm, and never drop censored subjects from the cohort.

## 4. Baseline covariates in `samples.tsv`

- For per-unit tables, include one row per animal/unit with `sample_id`, `replicate_unit_id`, `<group_column>`, `time`, `event`, and baseline covariates (`sex`, `batch`) when reported (`sex_evidence` in `manifest.yaml`).
- For aggregate event tables (`animal_ids_present: false`), do not fabricate per-animal covariates (`batch`/`sex`) that are absent from the source table.

## 5. Validation and second-agent sample-sheet audit

Run `a4b check-dataset datasets/<dataset_id> --input-dir <outside_dir> --i-wrote-this-adapter` and locked `a4b run-dataset` / `a4b model-dataset`. A second independent contributor audits `samples.tsv` (arm assignment, `time` unit, `0`/`1` event coding, censoring counts, baseline covariates, and sex concordance) and submits `papers/<shard>/<PMCID>/sample_sheet_audits/<lowercase_login>.yaml`.
