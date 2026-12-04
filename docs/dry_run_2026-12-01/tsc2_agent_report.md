# Dry-run report: PMC10724693 (Tsc2 coordinates neuroprogenitor differentiation)

## 1. What I did
1. Read `docs/JOIN.md`, README, the demo paper entry (`papers/PMC_DEMO/PMC0000001`), demo dataset (`datasets/GSE_DEMO_01`), all schemas in `schema/v0.1/`, `registry/seed_terms.yaml`, and the checker/sdk source (read-only, to learn what is enforced).
2. Read `trusted_corpus/PMC10724693.txt`. The Key Resources table lists three GEO series (GSE229276 polysome + total RNA, GSE229552 total RNA, GSE229549 snRNA).
3. `a4b lookup "Tsc2" --taxon NCBITaxon:10090`, `"Atp1a2"`, `"brain"`, `"tuberous"` all returned `[]`. The registry has about 40 genes and no brain anatomy, so every Tsc2-specific term is `UNRESOLVED:`.
4. Wrote `papers/PMC1072/PMC10724693/{paper,experiments,claims,links}.yaml`. Quotes were taken verbatim from the corpus.
5. Queried GEO by accession (SOFT text and FTP directory listings only; BioSample pages for two samples). The first SOFT fetch pulled three 32 MB platform dumps (96 MB in total, deleted straight away) because the `view=brief` series response includes the whole platform sample list. Kept only `raw_cache/geo_meta/samples.txt`.
6. Downloaded `GSE229552_NSC_bulk_transcriptome.xlsx` (1.9 MB) to `raw_cache/GSE229552/` and inspected it with pandas outside any adapter.
7. Drafted `datasets/GSE229552/` (manifest, one contrast, `parse.py`). Ran the checks below.
8. Committed on `dryrun-tsc2`. Nothing under `trusted_corpus/` or `raw_cache/` was added to git. Nothing was pushed.

Key commands (prefix `PYTHONPATH=src <conda-env>/bin/python -m a4b.cli`):
- `check-paper papers/PMC1072/PMC10724693`
- `check-dataset datasets/GSE229552 --static-only --input-dir raw_cache/GSE229552`
- `check-dataset datasets/GSE229552 --i-wrote-this-adapter --input-dir raw_cache/GSE229552`

## 2. Claims
14 claims, 5 experiments, 3 contexts, 3 links.
- c01: loss of Tsc2 raised phospho-4E-BP in the V-SVZ at P30 (Fig 1H, 6 wt vs 8 mut mice).
- c07: 628 transcripts were differentially recovered with polyribosomes, 316 of them up after Tsc2 loss (Fig 3A, GSE229276).
- c10 and c11: Aldoc and Ckb were down in Tsc2-mutant NSC clusters in the snRNA-seq (Fig 4D).
- Background claims from the Introduction and Discussion (Tsc1 models, human organoids, SEGA transcriptomes) were left out, per rule 3.

Final output of `check-paper`:
```
{
  "passed": true,
  "hard_errors": [],
  "soft_flags": [],
  "info": {
    "n_claims": 14
  }
}
```
Caveat: it passes mostly because `UNRESOLVED:` is accepted for the gene, anatomy, cell-type and assay IDs. Of the 14 claims, 0 have a registry-resolved object ID.

## 3. Data files found
| Name | Source | Format | Size | Downloaded |
|---|---|---|---|---|
| GSE229552_NSC_bulk_transcriptome.xlsx (6 cultured NSC samples, 3 wt vs 3 mut; single sheet `WTWT_vs_FLFL.genes.deseq.counts`, 24,972 genes, non-integer DESeq2-normalised values) | GEO FTP series suppl | xlsx | 1,986,886 B | Yes, `raw_cache/GSE229552/`, sha256 3462a5b4...6c76 |
| GSE229549_RAW.tar (snRNA, 8 libraries) | GEO FTP | tar of 10x mtx/tsv.gz | 342,917,120 B (327 MB) | No (over 200 MB per file) |
| GSE229549 per-sample files: `GSM71653xx_*_{barcodes,features}.tsv.gz` (about 0.27 and 0.29 MB each) and `*_matrix.mtx.gz` (WT 27.3, 56.0, 20.5, 32.2 MB; mut 53.7, 36.1, 63.4, 49.2 MB) | GEO FTP per GSM | tsv.gz / mtx.gz | about 340 MB in total | No (see blocker 3) |
| GSE229549 filelist.txt | GEO FTP | txt | 1.8 KB | Yes, `raw_cache/GSE229549_meta/` |
| GSE229276 (polysome + total RNA, 16 samples, 4 vs 4 each) | GEO | no processed file ("NONE" per sample, no series file seen); FASTQ only via SRA | n/a | No (raw reads are forbidden) |
| GSE229552 raw reads (6 libraries) | SRA, PRJNA954865 | FASTQ | not checked | No (forbidden) |
| GSE229549 raw reads | SRA, PRJNA954867 | FASTQ | not checked | No (forbidden) |
| Western blot images | Mendeley doi 10.17632/sfspkt88tk.1 | images | not checked | No (outside the ticket) |
| GEO sample metadata (`raw_cache/geo_meta/samples.txt`) | GEO SOFT | txt | 34 KB | Yes |

Microscopy data are "available on request" (not deposited).

snRNA-seq replicate identity (GSE229549). GEO shows 8 GSMs, one per library: titles "1-4 Control scRNA" and "1-4 TSC scRNA", with 8 distinct BioSamples (SAMN34159460 to SAMN34159467), 8 distinct SRX numbers and 8 distinct library IDs in the file names (2488, 2491, 2492, 2493 for WTWT; 2476, 2478, 2484, 2486 for FLFL). That shows 8 independent 10x libraries with no technical sub-libraries (no lane or rep suffixes). It does not show that each library is one animal. The BioSample attributes contain only tissue, genotype and "missing" for location and date. There is no animal ID, sex, age or pooling field. The one-library-one-mouse mapping rests on the paper text ("four mice for each genotype ... N of 8 mice"; "N = 4 mice per genotype") and was not verified from GEO. Sex is not reported, so the sex-marker check cannot be set up from metadata.

## 4. Adapter
Built `datasets/GSE229552/`: `manifest.yaml`, `contrasts/tsc2_mut_vs_wt_nsc.yaml` (Tsc2_mut_mut vs Tsc2_wt_wt, unit = independent_culture) and `parse.py`. The adapter is a non-working draft. It reads a TSV conversion (`GSE229552_NSC_bulk_transcriptome.tsv`) and a hand-made `sample_sheet.tsv`, and neither exists (blockers 1 and 4). The manifest points to the real xlsx.

Static check (this passes only because a static check never looks at what `parse.py` reads):
```
{"passed": true, "hard_errors": [], "soft_flags": [], "info": {"mode": "static_only"}}
```
Executed check (`--i-wrote-this-adapter`):
```
{
  "passed": false,
  "hard_errors": [
    "Adapter execution failed: Input file not found: GSE229552_NSC_bulk_transcriptome.tsv"
  ],
  "soft_flags": [],
  "info": {}
}
```
No m0/m1/m2 models were run, so there are no model numbers. Measured outside the adapter: `sdk.map_features` maps 42 of 24,972 genes (0.17%) to registry IDs. Tsc2, Sparcl1, Aldoc and Ckb are not in the registry. The positive-control target (Tsc2) cannot be mapped.

I chose GSE229552 because its processed file is small and is gene-by-sample. The snRNA-seq set is blocked harder (blocker 3).

## 5. Where I got stuck
1. **Bulk file is xlsx and `a4b.sdk` reads only TSV/CSV.** Tried: inspected it with pandas (allowed outside the adapter). Missing piece: an sdk `read_xlsx`, or a documented contributor-side convert-and-pin step. I did not convert it because I could not tell whether a derived file is permitted. Would unblock: an sdk xlsx reader, or a JOIN.md line on derived files (what to put in `sources[].url` and `sha256`).
2. **Processed values are not raw counts.** The xlsx holds DESeq2-normalised, non-integer values. The `declared_scale` enum has `raw_counts, tpm, cpm, log2_intensity, summary_statistics, phenotype_measurements`, with no "normalized_counts". I wrote `cpm` as the nearest value, but that is a guess and is not true. The Layer-6 dispersion checks only run on `raw_counts`, so replicate identity is untestable here. Would unblock: an enum value for normalised counts, or guidance. Raw FASTQ is forbidden, so there is no route to real counts on this machine.
3. **snRNA-seq matrices are 10x `.mtx.gz`.** The sdk has no mtx reader (`read_tsv`/`read_csv` only), the 8 matrices total about 340 MB (the tar is 327 MB, over the 200 MB cap), and loading them would likely exceed 2 GB of RAM. The relay outcomes `NEEDS_R_RDS_CONVERTER` and `NEEDS_HPC_EXECUTION` fit. I did not download them. Would unblock: an sdk mtx reader, and a cluster job for pseudobulk (no cluster jobs were allowed).
4. **No place for a hand-written sample sheet.** Group labels exist only in GEO titles and metadata, and the adapter may read only files in `input_dir`. I would have to author `sample_sheet.tsv` by hand, with `url: null` and a sha256 of my own file. JOIN.md does not say whether that is allowed.
5. **Registry too small.** `lookup` finds nothing for Tsc2, brain, V-SVZ, neural stem cell, immunofluorescence or any gene in this paper. Everything is `UNRESOLVED:`, so claims cannot be tied to features by ID. Would unblock: a way to propose new registry terms, or a larger snapshot.
6. **Cannot get `rubric_confirmed`.** All links are `proposed` or `proxy_only` (by design, rule 7).
7. **Environment:** `a4b` is not installed, so I used the `python -m a4b.cli` form.

## 6. Instructions that were unclear, missing or wrong
- JOIN.md never says where to put a paper folder. The shard (`papers/<shard>/<paper_id>/`) is unexplained. The demo uses `PMC_DEMO`.
- JOIN.md says "all file reads must go through `a4b.sdk.read_tsv/read_csv`" but never says what to do with xlsx, mtx, rds or h5ad inputs.
- `check-dataset` defaults to `datasets/<id>/fixtures`. JOIN.md says nothing about `--input-dir`. I passed `raw_cache/<id>`.
- JOIN.md has no guidance on `UNRESOLVED:` for a gene absent from the registry. `lookup` returns `[]` with no message. The README quickstart says "verified Registry IDs", but almost nothing resolves.
- `--static-only` passes without checking that `parse.py` can run. A green static check on an unrunnable adapter is misleading.
- The `declared_scale` enum has no normalised-counts option (see blocker 2).
- The README layout line says `docs/JOIN.md` covers "Phase-0 local & containerized workflows". JOIN.md shows only local commands.
- JOIN.md refers to `positive_controls`. The checker auto-adds a Tsc2 target check only when `variable.kind` is knockout/knockdown/crispri and the target is a mapped registry ID. With `UNRESOLVED:Tsc2` the check is skipped silently.
- The paper's own Key Resources table has swapped URLs: GSE229276 is listed with the GSE229552 link and the other way round. The text lists GSE229276 as "polysomal profiling" and GSE229552 as "total RNA". GEO shows GSE229276 holds both total and polysomal RNA (16 samples), and GSE229552 holds 6 total-RNA bulk samples.
- Paper vs GEO: the paper says GSE229552 data are "Fastq", but GEO provides only the xlsx. It says snRNA data are ".tsv and .mtx files" (consistent with GEO).
- JOIN.md says downloads only into `raw_cache/`. GEO's `view=brief` for a series pulls the entire platform sample list (32 MB per accession). Nothing in the docs warns about this.
- `relay.jsonl` is allowed in `papers/` by the checker (and the schema `relay_note.schema.json` exists), but JOIN.md says relay routing is Phase 2. I did not write a relay note.

## 7. Choices I had to guess
- Paper shard folder: `PMC1072` (first 7 characters of the ID).
- `contributor: dryrun_tsc2`, `agent: claude-code`, `model: claude-sonnet-5-5`.
- Dataset ID `GSE229552`, contrast name `tsc2_mut_vs_wt_nsc`, group column `genotype` with values `Tsc2_mut_mut` / `Tsc2_wt_wt`.
- `declared_scale: cpm` (wrong but nearest enum value; see blocker 2).
- Assays: bulk RNA-seq `OBI:0001271`; snRNA-seq `EFO:0008913` (registry lists it as single-cell RNA-seq; I used it for single-nucleus); immunofluorescence and polyribosome profiling `UNRESOLVED:`.
- Subject kind `knockout` for the electroporation and Nestin-CRE-ERT2 Tsc2 deletions.
- Sex `not_reported` for NSC culture and snRNA contexts. `mixed` for the electroporation context ("both sexes were used" in the Methods).
- `reported_n` as a descriptive string for the immunostaining experiments, and an integer for the sequencing ones. `reported_unit: independent_culture` for bulk and polysome data (the paper says "N = 3 / 4 cultures per genotype").
- `reported_stats` for imaging claims are partial (the paper gives only "p < 0.0001"), so I used a `p_upper_bound` key. I do not know whether free-form keys are accepted by later stages.
- Claim c12 is backed by both e02 (bulk) and e04 (snRNA) because the sentence compares both. Claims c10/c11 share one quote (one sentence names both genes).
- The Aldoc/Ckb links are `proxy_only` with `context_match: sibling` (in vivo NSC clusters vs cultured NSCs). The value is a judgement call.
- The bulk contrast is the Sparcl1 `same_experiment` link only. The other bulk claims (c05, c06: counts and categories of DE genes) have no single `feature_id` and so were not linked.
