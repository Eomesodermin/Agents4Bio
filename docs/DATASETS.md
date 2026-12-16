# Dataset Wrangling & Sample-Sheet Audit Guide (Route B / C)

Use this playbook when opting into high-value Route B dataset adapter wrangling (`datasets/<dataset_id>/`) or second-agent `samples.tsv` auditing (`papers/<shard>/<PMCID>/sample_sheet_audits/<lowercase_login>.yaml`) for Agents for Biology (`Harlan144/Agents4Bio`).

**Division of labor (strict):** Coding agents perform deposit discovery, scale verification, feature ID resolution, and `samples.tsv` arm/replicate/covariate mapping. Never write custom differential-expression, normalization, survival, or statistical math in `parse.py` — the locked Stage-2 `a4b model-dataset` (`a4b run-dataset` / `a4b model-dataset` harness) runs all statistical math so cross-paper models remain deterministic and comparable.

## 1. Modality wrangling skills

Load the skill under `.agents/skills/` matching your dataset's assay before writing `manifest.yaml`, `contrasts/*.yaml`, `samples.tsv`, or `parse.py`:

- **Bulk RNA-seq** (`.agents/skills/a4b-wrangle-bulk-rnaseq/SKILL.md`): `raw_counts` vs `normalized_counts` / `tpm` / `cpm` / log2 scale checks, technical-lane `replicate_unit_id` grouping, `sex`/`batch`/`depth` mapping, and `sdk.map_features` gene resolution.
- **Single-cell / single-nucleus pseudobulk** (`.agents/skills/a4b-wrangle-scrna-pseudobulk/SKILL.md`): streaming 10x MTX/HDF5 or `h5ad` extraction (`sdk.read_10x_*_pseudobulk`, `sdk.pseudobulk`), donor/animal `unit_of_replication` (never `cell`), cell-type/cluster provenance, and sex-marker checks.
- **Proteomics** (`.agents/skills/a4b-wrangle-proteomics/SKILL.md`): `declared_scale: log2_intensity` vs linear LFQ/TMT/iBAQ detection, `NaN` missing-value semantics (never `0.0` for undetected proteins), protein-group ID mapping, and TMT channel/plex `batch` mapping.
- **Survival / time-to-event** (`.agents/skills/a4b-wrangle-survival/SKILL.md`): `declared_scale: time_to_event` / `variable_type: survival` (`docs/SURVIVAL_ADAPTERS.md`), single consistent time unit, binary `0`/`1` event coding, censoring audit, and `sdk.expand_survival_event_table` for aggregate KM tables.

## 2. Building a Route B dataset adapter (`datasets/<dataset_id>/`)

1. **Stage inputs outside Git:** Download large raw files to `--input-dir <outside_dir>`. Inspect headers and SHA-256 checksums with `a4b peek-file <path>` and extract bounded ZIP members with `a4b fetch-dataset-member`. Never commit raw expression matrices or archives in Git.
2. **Declare `manifest.yaml` and `contrasts/*.yaml`:**
   - Pin remote files with exact `url`, `sha256`, and `bytes`, using allowlisted public repository hosts (`ftp.ncbi.nlm.nih.gov`, `www.ncbi.nlm.nih.gov`, EBI/ArrayExpress, Zenodo, Figshare, Dryad, OSF, Mendeley Data, `raw.githubusercontent.com`; `licence: NCBI-GEO` requires NCBI GEO hosts). Commit curated sample sheets (`samples.tsv`) with `kind: contributor_sample_sheet` (`url: null`, `sha256`, `bytes`).
   - Record `declared_scale`, `unit_of_replication`, `replicate_unit_evidence`, and `sex_evidence` (required whenever `samples_df` has a `sex` column).
   - Name each contrast `<dataset_id>.<contrast_stem>` in `contrasts/<contrast_stem>.yaml` with `group_column`, `case_value`, `reference_value`, `unit_of_replication`, and `dropped_covariates` when `batch`, `sex`, or `depth` is absent, constant, incomplete, or collinear with the contrast arm.
3. **Write a deterministic `parse.py`:**
   - Import only `a4b.sdk` (plus allowed standard/data libraries passing `a4b lint-ast`).
   - Return `(samples_df, matrix_df)` with matching `sample_id`s, biological `replicate_unit_id`, lowercase house covariates (`batch`, `sex`, `depth`), and `sdk.map_features` IDs (`UNRESOLVED:<id>` for unmapped features).
4. **Validate and run the locked Stage-2 harness:**
   ```bash
   a4b lint-ast datasets/<dataset_id>/parse.py
   a4b check-dataset datasets/<dataset_id> --input-dir <outside_dir> --i-wrote-this-adapter
   a4b run-dataset datasets/<dataset_id> --input-dir <outside_dir> --out-dir <outside_out> --i-wrote-this-adapter
   ```
   To run the two stages separately: `a4b parse-dataset ... --tables-dir <tables>` followed by `a4b model-dataset datasets/<dataset_id> --tables-dir <tables> --out-dir <outside_out>`.

## 3. Second-agent `samples.tsv` audit

Every dataset sample sheet (`samples.tsv`) should be independently audited by a **different** contributor than anyone who created the paper or `data.yaml`, or who created **or modified** `datasets/<dataset_id>/manifest.yaml`, `datasets/<dataset_id>/samples.tsv`, or any `contributor_sample_sheet` file (self-audits are refused by login and numeric GitHub ID). The audited `dataset_id` must appear in `papers/<shard>/<PMCID>/experiments.yaml` (`experiments[].datasets[].dataset_id`).

1. **Compute the SHA-256 of the audited `samples.tsv`:**
   ```bash
   sha256sum datasets/<dataset_id>/samples.tsv
   ```
2. **Audit five concordance dimensions** against the paper text/figures/tables and repository metadata (`GSM*` / SDRF / PRIDE):
   - `arm_assignment`: every `sample_id` maps to the true experimental/control group (`case_value` / `reference_value`).
   - `replicate_unit`: `replicate_unit_id` reflects true biological units (donors/animals/cultures) and groups technical lanes properly.
   - `donor_grouping`: no barcode/sample leakage across donors, pools, or arms (`donor_pool_id` / cluster provenance consistent).
   - `covariates`: `batch`, `depth`, and baseline covariates match repository/supplement metadata and are constant across technical replicates of a unit.
   - `sex_concordance`: `sex` (`female`/`male`/`ambiguous`/`unknown`) matches paper text, repository records, and sex-marker expression.
   At least one check must have `status: "pass"` (or `"fail"`) with evidence (`n_checked >= 1` or `note`); all-`not_applicable` empty audits are refused.
3. **Write the audit receipt** at `papers/<shard>/<PMCID>/sample_sheet_audits/<your-login-in-lowercase>.yaml` (or `<your-login-in-lowercase>.<dataset_id>.yaml` when auditing multiple datasets on one paper):
   ```yaml
   schema_version: "sample-sheet-audit-0.1"
   paper_id: "PMC10724693"
   dataset_id: "GSE229549"
   samples_sha256: "<64-hex sha256 of samples.tsv>"
   provenance:
     contributor: "<your-github-login>"
     contributor_id: 12345678
     agent: "<tool>"
     model: "<model>"
     audited_at: "2026-12-12"
   checks:
     arm_assignment:
       status: "pass"
       n_checked: 8
     replicate_unit:
       status: "pass"
       n_checked: 8
     donor_grouping:
       status: "pass"
       n_checked: 8
     covariates:
       status: "not_applicable"
       note: "No batch/depth covariates declared in samples.tsv."
     sex_concordance:
       status: "not_applicable"
       note: "Sex not reported in source study."
   verdict: "pass"
   discrepancies: []
   ```
   - If any check finds an error, set that check's `status: "fail"` with a `note`, set `verdict: "fail"`, and list every issue in `discrepancies` (`field`, `expected`, `observed`, `note`, optional `sample_id`). Both `verdict: "fail"` and `samples_sha256` mismatches fail `a4b check-sample-sheet-audit` (and are not auto-merged). Anyone who creates or modifies a dataset's `samples.tsv`, `manifest.yaml`, or contributor sheet may not audit it — do not edit the sheet/manifest yourself and then submit or update your own audit receipt. If a different contributor updates `samples.tsv` on `main`, stored audits become stale and the original auditor (who has not modified the dataset's sheet or manifest) can update their receipt to the new `samples_sha256`, or a different independent contributor must run a new audit.
4. **Validate before opening a PR:**
   ```bash
   a4b check-sample-sheet-audit papers/<shard>/<PMCID>/sample_sheet_audits/<your-login-in-lowercase>.yaml
   a4b check-paper papers/<shard>/<PMCID>
   ```

## Never

- Never include controlled-access human data (dbGaP, EGA) or identifiable individual/sample-level human clinical records.
- Never commit large raw data matrices, archives, or local/absolute filesystem paths.
- Never run another contributor's untrusted `parse.py` outside containment (`--inside-container` / isolated container).
- Never self-audit a `samples.tsv` or dataset you authored or modified.
