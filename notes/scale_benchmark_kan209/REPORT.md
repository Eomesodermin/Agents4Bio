# KAN-209 Scale Benchmark Report (1,000 Synthetic Format-0.2 Papers)

## Summary

We benchmarked the Agents for Biology pipeline at **1,000 synthetic format-0.2 paper entries** (**12,496 claims**, **3,000 YAML files**, **11.14 MiB** raw YAML) using `scripts/benchmark_scale.py` on a Linux compute node (4 allocated CPUs, 6 GiB memory limit, Python 3.13.5, Git 2.52.1, node-local `/tmp` workspace and cached SQLite registry index).

- **All 1,000 synthetic entries passed** `a4b check-paper`, `a4b export-site-data`, and `web/build.py` with **0 validation errors** and **0 excluded entries**.
- **Peak memory stayed modest:** `export-site-data` had the highest per-process peak RSS at **406.97 MiB** (426,737,664 bytes), well within the 6 GiB allocation (`sacct` sampled job MaxRSS: `0.26G`).
- **Primary bottleneck:** `a4b export-site-data` took **443.35 s (7.39 min)** for 1,000 papers — nearly 10x slower than running `check_entry` over all 1,000 papers in one process (**45.94 s**). A 50-paper `cProfile` trace shows `_load_site_entries` (re-parsing `paper.yaml` up to 7 times per entry with pure-Python `yaml.SafeLoader` and re-running full `jsonschema` Draft 2020-12 validation on already-checked stored entries) accounts for the bulk of runtime.
- **Site build stays compact under KAN-213:** `web/build.py` completed in **9.33 s** (261.92 MiB peak RSS), producing a **5.22 MiB** static site (`map/index.html`: **1.98 MiB** capped at **200** preview links out of **8,410**; `papers/index.html`: **828.79 KiB** with **1,000** rows).

---

## Synthetic Corpus Configuration

- **Entries:** 1,000 format-0.2 folders (`PMC9000001`–`PMC9001000`, sharded under `papers/PMC9000/` and `papers/PMC9001/`)
- **Claims:** 12,496 total (10–15 per paper, mean **12.50**), generated with `seed = 209` in **12.28 s**
- **Entities & provenance:** 250 real human Ensembl genes (including `MONDO:0001734` Open Targets genes), 60 real MONDO diseases (including `MONDO:0001734` and `MONDO:0004975`), 20 UBERON anatomies, 10 EFO/OBI assays, 25 synthetic contributors, 10 synthetic journals, years 2016–2026
- **Graph connectivity:** 317 unique nodes, **8,410 links** (**56 multi-paper edges**, **8,354 single-paper claims**; 20 `different_datasets`, 8,390 `different_paper_ids`)
- **Disk size of `papers/`:** 11,686,171 bytes (**11.14 MiB** across 3,000 files)

---

## Stage 1: Entry Validation (`a4b check-paper`)

Measured with `--text` (offline quote + figure-label + schema + registry validation) against sibling text files:

| Mode | Entries Checked | Wall Time | Per-Paper Speed | Peak RSS |
| --- | ---: | ---: | ---: | ---: |
| Cold-start CLI (`a4b check-paper --json`, 20-entry sample) | 20 | 13.67 s | 0.6837 s (median 0.6715 s; min 0.6131 s; max 0.8857 s) | 42.13 MiB |
| Cold-start CLI (extrapolated to 1,000 entries sequentially) | 1,000 | **683.69 s** (~11.4 min) | 0.6837 s | 42.13 MiB |
| Warm persistent process (`paper_check_v02.check_entry`) | 1,000 | **45.94 s** (0.32 s first entry + registry; 45.32 s remaining 999) | **45.36 ms** | 43.82 MiB |

**Takeaway:** Per-PR CI (`check-paper` on 1 changed paper) takes ~0.68 s. Full-corpus re-validation only scales well if kept in a single Python process (45.9 s vs 11.4 min for 1,000 sequential CLI invocations).

---

## Stage 2: Site Data Export (`a4b export-site-data`)

Open Targets setup (`imports/open_targets/MONDO_0001734`):
- `a4b ot-build-tables`: **2.78 s**, **251.06 MiB** peak RSS
- `a4b compile-edges`: **4.10 s**, **333.46 MiB** peak RSS

`a4b export-site-data MONDO:0001734`:
- **Wall time:** **443.35 s** (7.39 min)
- **Peak RSS:** **406.97 MiB** (426,737,664 bytes)
- **Total export directory:** **16,136,793 bytes (15.39 MiB)** across 6 files

| Output File | Size (bytes) | Human Size | Notes |
| --- | ---: | ---: | --- |
| `claims_map.json` | 14,967,323 | 14.27 MiB | 12,496 claims, 317 nodes, 8,410 links (56 edges, 8,354 claims) |
| `MONDO_0001734.json` | 838,123 | 818.48 KiB | Disease page payload |
| `contributors.json` | 327,050 | 319.38 KiB | 25 contributor profiles |
| `points.json` | 3,782 | 3.69 KiB | 25 contributor point rows |
| `index.json` | 486 | 486 B | Manifest (`excluded_entries: 0`) |
| `exclusions.csv` | 29 | 29 B | Header only (0 exclusions) |

---

## Stage 3: Static Site Build (`web/build.py`)

Command: `python -I web/build.py --export-dir ... --site-url https://agents4bio.com --github-repo example-org/Agents4Bio`

- **Wall time:** **9.33 s**
- **Peak RSS:** **261.92 MiB** (274,653,184 bytes)
- **Total `_site_dist`:** **5,470,266 bytes (5.22 MiB)** across **46 files**
- **`map/index.html`:** **2,079,197 bytes (1.98 MiB)** — `KAN-213` cap active (`data-map-preview-banner="capped"`, **200** of 8,410 links rendered)
- **`papers/index.html`:** **848,686 bytes (828.79 KiB)** — **1,000** rows rendered

**Takeaway:** At 1,000 papers, `web/build.py` is fast (9.33 s) and `map/index.html` stays bounded (~2.0 MiB) thanks to the `KAN-213` 200-link preview cap. Notice `claims_map.json` itself is already **14.27 MiB** (uncompressed JSON with `indent=1`) for ~12.5k claims; if client-side search or full-map downloads are later added, gzip/splitting or compact JSON will matter before 10k papers.

---

## Stage 4: Local Bare Git Repo Clones (`full` vs `--filter=blob:none`)

Bare repository (1,000 synthetic papers = 3,000 YAML files + `README.md`, single commit, repacked): **1,293,263 bytes (1.23 MiB)**. Cloned over `file://` URI so upload-pack partial clone filters are exercised without hardlinking.

| Clone Variant | Wall Time | `.git` Size | Total Clone Size | Worktree Files |
| --- | ---: | ---: | ---: | ---: |
| `git clone` (full) | 0.2624 s | 1.56 MiB (1,632,064 B) | 12.70 MiB (13,318,274 B) | 3,001 |
| `git clone --filter=blob:none` | 0.2794 s | 1.79 MiB (1,879,443 B) | 12.94 MiB (13,565,653 B) | 3,001 |
| `git clone --filter=blob:none --sparse` | 0.0831 s | 543.34 KiB (556,381 B) | 543.38 KiB (556,420 B) | 1 |

*(Note: per-child `os.wait4` `ru_maxrss` is omitted for these sub-second `git` clones because Linux `fork()` inherits the Python parent's 67.53 MiB high-water mark before `exec()`.)*

**Takeaway:**
- On a single-commit snapshot without `--sparse`, `--filter=blob:none` still fetches all `HEAD` blobs during checkout, adding a second lazy-fetch negotiation and promisor metadata overhead (0.279 s vs 0.262 s; `.git` 1.79 MiB vs 1.56 MiB).
- On multi-commit repositories, `--filter=blob:none` omits all historical paper blobs from older commits. When paired with `--sparse` (`git clone --filter=blob:none --sparse`), initial clone size drops by **95.9%** (12.70 MiB → 543 KiB) and worktree checkout drops from 3,001 files to 1.

---

## Measured Bottlenecks & Scaling Recommendations

A 50-paper `cProfile` run of `export_site_data` (11.36 s total) and inspection of `src/a4b/site.py`, `src/a4b/normaliser.py`, and `src/a4b/schema_v02.py` pinpoint why `export-site-data` took **443.35 s** at 1,000 papers:

1. **Repeated pure-Python YAML parsing (`yaml.safe_load`, 41% of `export_site_data` CPU in 50-paper profile):** `paper.yaml` is parsed repeatedly per paper across `_refuse_demo` (called twice), `_best_effort_paper_id`, `entry_version`, and `load_entry` (~7 `yaml.safe_load` calls per paper), using the pure-Python `SafeLoader` instead of `yaml.CSafeLoader` (libyaml) and without passing parsed `paper_doc` forward.
2. **Full `jsonschema` Draft 2020-12 re-validation during site export (`validate_entry_docs`, 34% in 50-paper profile):** `_load_site_entries` re-runs full JSON Schema validation and `_claims_defs` lookups on every stored entry during site build, even though entries were already gated on PR merge. In addition, `schema_v02._claims_defs` calls `_schema_dir(None)` -> `find_repo_root()` repeatedly when `repo_root` is omitted.
3. **Uncached SQLite lookups in `Registry.get` (`_db_get`):** Each entity ID in `validate_entry_docs`, `claims_map` (`_thing`), and `disease_view` runs an uncached SQLite `SELECT` against `registry_v1.sqlite`. On shared/network filesystems (observed in a 20-paper interactive profile where SQLite was not in `/tmp`), `sqlite3.Connection.execute` consumed **54% of runtime (~4.7 ms/query)**; adding a small in-memory LRU cache on `Registry._db_get` (keyed by `(term_id, taxa)`) would eliminate ~95%+ of duplicate queries across repeated gene/disease/anatomy IDs.
4. **Compact JSON for `claims_map.json`:** At 1,000 papers (~12.5k claims), `claims_map.json` with `indent=1` is already **14.27 MiB**. Switching `claims_map.json` to compact formatting (`separators=(",", ":")`) or gzipping for transport will keep export artifacts manageable toward 10,000+ papers.
