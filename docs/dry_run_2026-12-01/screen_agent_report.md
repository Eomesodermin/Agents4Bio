# Dry-run report: PMC12769673 (v-ATPase / mitochondrial dysfunction), branch `dryrun-screen`

## 1. What I did
1. Read `docs/JOIN.md`, README, the demo paper/dataset, all schemas, and `src/a4b/{checker,sdk,ast_guard,models,grounding}.py` (source read to understand what is enforced).
2. Read `trusted_corpus/PMC12769673.txt` (126 long lines; Results, Discussion, Methods).
3. `a4b lookup` for ATP6AP1, ATP6V1A, HEK293, kidney, actinonin, chloramphenicol: all return `[]`. Registry (`registry/seed_terms.yaml`) has about 75 terms, mostly mouse; only 5 human genes (ATF4, ASNS, SLC7A5, XIST, RPS4Y1). Used `UNRESOLVED:` for everything else.
4. Wrote `papers/PMC1276/PMC12769673/{paper,experiments,claims,links}.yaml`. `check-paper` passes.
5. Listed GEO FTP for GSE261899 (curl on the directory index), found one supplementary file (1.5 MB gz) and the series matrix (2.2 KB). Downloaded both into `raw_cache/GSE261899/`.
6. Inspected the table with pandas (latin-1 read, local only): found it is corrupted (see section 5).
7. Wrote `datasets/GSE261899/{manifest.yaml,parse.py,contrasts/act_vs_etoh.yaml}`. Static check passes; executed check fails at `sdk.read_tsv` (blocker B1).
8. Commands that mattered: `PYTHONPATH=src <conda-env>/bin/python -m a4b.cli check-paper papers/PMC1276/PMC12769673`; `... check-dataset datasets/GSE261899 --input-dir raw_cache/GSE261899 --static-only` and `--i-wrote-this-adapter`.

## 2. Claims
8 claims extracted, all from this paper's own experiments (6 experiments, 2 contexts).
- c01: knockout of multiple v-ATPase subunits suppresses actinonin-induced growth arrest in the HEK293 CRISPR screen ("sole significant extra-mitochondrial suppressor").
- c02: ATP6AP1 loss is the strongest suppressor in that screen.
- c06: ATP6AP1 knockout raises lysosomal pH (about 4.4 to 4.8, quantitative, magnitude 0.4 derived by me from WT 4.4 / KO 4.8).
- others: glycolysis genes synthetic sick (c03), KO insensitive to actinonin (c04), higher membrane potential (c05), concanamycin A rescue in HEK293 (c07) and patient fibroblasts (c08).
- No claim has `reported_stats` (the text gives p values only inside figure legends as asterisks, not per claim).

Final output of the paper check (also run with links.yaml present):
```
{
  "passed": true,
  "hard_errors": [],
  "soft_flags": [],
  "info": {
    "n_claims": 8
  }
}
```
Links: c01, c02, c03 -> `GSE261899.act_vs_etoh`, all `proposed`, `same_experiment`.

## 3. Data files found
| name | source | format | size | downloaded |
|---|---|---|---|---|
| GSE261899_CRISPR_vATPase_output_.mle.gene_summary.txt.gz | GEO ftp suppl/ | MAGeCK-MLE gene summary, tab text, 19,112 genes x 26 cols | 1,529,974 B (1.5 MB) | yes, `raw_cache/GSE261899/` |
| GSE261899_series_matrix.txt.gz | GEO ftp matrix/ | GEO metadata (12 samples, 3 replicates x ETOH/ACT/CAP/ACTCAP, no data table) | 2,205 B | yes (I gunzipped for reading, then deleted the .txt copies) |
| SRA raw reads (SRX23991172 onward, PRJNA1089540) | GEO relation links | FASTQ amplicon reads | not checked | no (rules forbid raw reads) |
| Proteomics PXD057148, PXD050818 | named in ticket | PRIDE raw MS | not checked | no. I did not query PRIDE; ticket-reported only, and the staged text has no data-availability statement, so I could not confirm which accession is which figure |
| Paper Source Data file / Supplementary Table 1 | Nature Commun. | xlsx | not staged | no |

Note: the staged corpus text contains no Data availability section, so GSE261899 comes from the ticket and was confirmed only via GEO (series pubmed id 41339359 matches this paper).

## 4. Adapter
Built `datasets/GSE261899/` with one contrast `GSE261899.act_vs_etoh` (case ACT, reference EtOH; this is the comparison behind the paper's Fig. 1E/2A "EtOH|z vs ACT|z" sigma plot where v-ATPase subunits are the headline suppressors). The adapter reads the gz file with `sdk.read_tsv`, maps symbols via `sdk.map_features`, and builds a features x 4-conditions matrix of MLE betas with `samples_df` = the four conditions.

Static check final output:
```
{ "passed": true, "hard_errors": [], "soft_flags": [], "info": { "mode": "static_only" } }
```
Executed check (`--i-wrote-this-adapter`) final output:
```
{ "passed": false, "hard_errors": [ "Adapter execution failed: 'utf-8' codec can't decode byte 0xe8 in position 16229: invalid continuation byte" ], "soft_flags": [], "info": {} }
```
No model numbers: `run-dataset` was not run because the checker gate fails. Even if it loaded, it would be uninformative (B2, B3).

## 5. Where I got stuck
**B1. Deposited table is not UTF-8 and is corrupted by spreadsheet auto-conversion (data defect).** `sdk.read_tsv` uses default utf-8 and cannot take an encoding. Byte 0xe8 is in the string "Mèrz 46" (German-locale Excel turned a number into the date "March 46"). Reading with latin-1 shows the z-score columns contain date-mangled cells such as "Jan-79", "17-Jan", "6-Jan", "Mèrz 46": EtOH|z 149 cells, treatmentAct|beta 1, treatmentAct|z 573, treatmentCAP|z 206, treatmentCAP|wald-p-value 1 ("3,00E-07", decimal comma), treatmentACTCa|z 218. Total 1,148 of 458,688 numeric cells, affecting 882 of 19,112 genes (4.6%). One gene symbol is also a date ("1-Dec"); 25 genes names contain MARCH/SEPT. Beta columns are almost intact (1 bad cell). Tried: plain read, latin-1 read (local only, to diagnose). Not done: re-encoding or repairing the file (would change the pinned sha256 and is a workaround). Would unblock: an `encoding` argument or `errors` handling in `sdk.read_tsv`, plus a project rule for documented dataset defects (an exclusions mechanism for cells/features, since `exclusions` only lists sample_ids).
**B2. `pd.to_numeric` is blocked by AST hygiene.** Any `to_*` attribute except `to_numpy/to_list` is rejected, so an adapter cannot coerce the mangled cells to NaN even after B1. Needs an `a4b.sdk` numeric-coercion helper that counts and reports dropped cells.
**B3. Registry cannot map the screen's genes.** `sdk.map_features` silently drops anything not in the 75-term seed registry, so only ATF4/ASNS/SLC7A5/XIST/RPS4Y1 could ever map (none of the v-ATPase genes). ATP6AP1/ATP6V1A etc. are not available as human Ensembl IDs. Needs a human Ensembl registry build (`scripts/build_seed_registry.py` needs network and I may not edit registry/). Also `map_features` drops silently, contrary to the project's own rule of counting exclusions.
**B4. Data model mismatch.** The pipeline expects samples x features with biological replicates (n>=3 per group). The only deposited table is a gene-level MAGeCK-MLE summary with no per-replicate values (raw sgRNA counts are only in SRA reads, forbidden). Conditions as "samples" give n=1 per group, so models m0/m1/m2 would be not estimable (design flag low_n). `declared_scale: summary_statistics` exists in the schema but nothing in checker/models handles it (metric falls to "SMD_or_diff"); there is no way to submit precomputed per-gene effect/z/FDR. Would unblock: a summary-statistics adapter contract (feature, effect, se/p) or a sgRNA count table source.
**B5. MLE betas are ambiguous.** Column semantics (EtOH|beta looks like baseline dropout; treatment betas look like conditions relative to it?) are not stated in GEO. I picked betas as the matrix without being able to confirm. The paper plots "EtOH|z vs Drug|z" difference.
**B6. Source Data and proteomics not available offline in scope.** Claims c04-c08 have no deposited data I could reach; no adapters attempted.

## 6. Instructions unclear, missing or wrong
- JOIN.md never says what folder shard name to use under `papers/` (demo uses `PMC_DEMO/PMC0000001`).
- JOIN.md says `a4b` command; not installed here (given workaround). README quickstart `pip install -e .` conflicts with "do not pip install".
- JOIN.md section 1 rule 4 says reads must go through `read_tsv/read_csv` but gives no way to read gz, xlsx, or non-UTF-8 files; supplementary tables are often these.
- Nothing says how to represent a dataset defect (rule: "documented dataset defects count") or where to record it. `exclusions` takes only sample_ids.
- The checker requires contrast `context.cell_type` to equal the claim context `cell_type` string exactly, else link must be `proxy_only`; undocumented in JOIN.md. The error text suggests a cell-type mismatch when the field is just missing.
- `a4b lookup` is only useful for ~75 terms; no guidance on when to use `UNRESOLVED:` beyond one line. The checker accepts `UNRESOLVED:` anywhere, including perturbation targets and links.
- `check-dataset` default input dir is `<dataset>/fixtures`; contributors must know `--input-dir raw_cache/<id>` (not in JOIN.md). `url`/sha256 in manifest vs the "do not commit raw_cache" rule is not explained.
- No instruction on reading a data-availability statement; staged corpus text lacked one (no "Data availability" section).
- `claims.schema` requires `object.id`, `subject.target`; for phenotypes/gene sets there is no ID scheme, so I used UNRESOLVED strings throughout.

## 7. Choices I had to guess
- Shard folder `papers/PMC1276/` (first 7 digits of the PMC id); dataset folder `datasets/GSE261899/`; contrast id `GSE261899.act_vs_etoh`.
- `access_status: open_access_reuse`, `license: CC-BY-4.0`, `year: 2025` (paper says 2025 with issue copyright 2026), `pmid 41339359` (from GEO series record).
- Provenance: contributor `dryrun_contributor`, agent `claude-code`, model `claude-sonnet-5-5`.
- Chose ACT vs EtOH because the paper's headline finding is v-ATPase subunits as suppressors of actinonin mistranslation stress (Fig. 1E/2A); ACT vs ACTCAP (Fig. 1F) is the other candidate.
- Mapped the cell line to `cell_line: HEK293` and anatomy `UNRESOLVED:kidney` (UBERON kidney not in registry; I did not invent an ID).
- `reported_n: 3`, `independent_culture` for screen and for figures stating three independent experiments; `"not_reported"` where the legend says "independent experiments" without n.
- `claim_type: qualitative_result`, `asserted_strength: causal`, `author_certainty: demonstrated` for all (knockouts/inhibitors with the authors' own conclusion wording).
- c06 magnitude 0.4 is my arithmetic from the text (4.4 vs 4.8).
- `declared_scale: summary_statistics`, `unit_of_replication: independent_culture`, `expected_sample_count: 4` (conditions, not replicates; honestly n=1 per condition in the table).
- Manifest points to the .gz exactly as deposited (sha256 of the GEO file).
- `positive_controls: []`: the auto target check requires `variable.kind` knockout and a registry-resolved target; none applies.
