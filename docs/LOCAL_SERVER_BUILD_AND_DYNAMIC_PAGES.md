# Local Server Build, SQLite Slimming, and Dynamic Page Rendering

**Scope:** Track 2 profiling and architecture design for the lab server and `a4b.server`, grounded in a full SLURM profiling run against `public_snapshot` commit `1c1f24535ca6f86cbf7427afa164e47692b35b52` (**4,674** `papers/PMC*/PMC*` directories; 296,883 biological claims; 183,596 nodes; 282,302 links).

> **Summary of Measured Findings**
>
> 1. **`site-bundle.tar.gz` is well under 2 GiB today.** At 4,674 papers, `_site_dist` is 197.1 MiB across 342 files (`site_dist_only.tar.gz` = 13.8 MiB), and the gzip-6 `site-bundle.tar.gz` (static site + full 4.44 GiB `a4b_map.sqlite`, excluding ~20 MiB wheels) is 451.05 MiB (`472,959,519` bytes — 22.02% of GitHub Releases' 2 GiB asset cap).
> 2. **The immediate 2 GiB blockers on `main` (`263cf81d`) are uncompressed checks.** `scripts/pack_site_bundle.py:440` rejects bundles when `total_unpacked > 2 GiB` even though the compressed tarball is 451 MiB, `server/deploy_site.py:53` caps `MAX_UNPACKED_BYTES = 2 GiB`, and `.github/workflows/pages.yml` on `main` uploads raw `a4b_map.sqlite` (4.441 GiB / 4.768 GB) to `map-latest`. Branch `KAN-380` (`e4519d81`) resolves these immediate blockers by publishing deterministic `a4b_map.sqlite.gz` (440.3 MiB, 10.33x), raising `MAX_UNPACKED_BYTES` to 16 GiB and `MAX_ARCHIVE_MEMBERS` to 500,000, and raising the Pages build timeout from 45 to 90 min.
> 3. **68.92% of `a4b_map.sqlite` (3.061 GiB) is `link_bundles` + `link_bundle_members` and their indexes.** Another ~714 MiB is the average-478-byte `link_key` text string and duplicated `context_json` repeated in `claims` and `links`. Replacing `link_key` FKs with integer `link_id`, omitting `context_diff_json` on singleton bundles (at least 88.3% of bundles are singletons), normalizing `context_json` (22,192 distinct values across 579,185 rows), and using integer PKs with `WITHOUT ROWID` join tables reduces `a4b_map.sqlite` from 4.44 GiB to ~0.45–0.60 GiB uncompressed (~60–95 MiB gzip-6) at 4,674 papers. Slimming alone does not fit 100k papers into a 2 GiB release asset; `KAN-383` (`3069be24`, Parquet shards) addresses the 100k data plane.
> 4. **CI memory and runtime are near limits (timeout raised from 45 to 90 min in `KAN-380`, before `KAN-380` 45 min).** On local SSD, `export-site-data` + `web/build.py` + gzip-6 bundling took 37.5 min (39.6 min with a cold `Registry.load()`) and peaked at 15.22 GiB RSS (`postprocess_claims_map`: 5.0 → 14.5 GiB; `build_layered_map_network_payloads`: 7.5 → 12.3 GiB). `server/systemd/a4b-server.service`, `a4b-repo-sync.service`, and `a4b-deploy.service` cap `MemoryMax=1G`, and `KAN-384`'s `a4b-local-build.service` currently caps `MemoryMax=4G` — a sizing conflict that must be raised before enabling local builds at 4.6k+ papers.
> 5. **Static `_site_dist` is currently small because papers and diseases are sharded JSON, not per-paper HTML.** Dynamic serving from read-only `a4b_map.sqlite` starts with `KAN-385`'s JSON API routes (`/api/papers`, `/api/paper/{pmcid}`, `/api/contributor/{handle}`), with server-rendered HTML pages proposed as a later step to eliminate growing JSON shards (`papers/shards/` hits `MAX_SHARD_BYTES = 8 MiB` near ~40k papers) and multi-megabyte HTML pages (the largest contributor page is already 6.59 MiB; `papers/index.html` is 6.01 MiB).

---

## 1. Measured 4,674-Paper Profile (`1c1f2453`)

### 1.1 Environment and Corpus Counts

| Item | Value |
| --- | --- |
| Snapshot commit | `1c1f24535ca6f86cbf7427afa164e47692b35b52` (`public_snapshot`, cloned read-only to local `/tmp` SSD) |
| SLURM jobs | `63566246` (cold `gate_index` on NFS, cancelled at 34m53s) and `63569259` (full build and profile on a `-p short -c 8 --mem=16G` compute node, `COMPLETED`, 41m54s, MaxRSS 15.22G, AveCPU 40m32s, read 130.87G, write 56.97G) |
| `papers/PMC*/PMC*` dirs | 4,674 (0 excluded entries) |
| Biological claims | 296,883 (`claims` table) |
| Method performance claims | 2,328 |
| Nodes / Links / Multi-paper edges | 183,596 nodes / 282,302 links (18 edges, 282,284 single-claim links, 20 `two_paper_edges`) |
| Open Targets rows | 73,777 (13 diseases, release `26.09`, `open_core` layer) |
| Contributors / Reviews / Quests | 23 contributors / 801 reviewed papers (946 reviews) / 5 quests |
| `export/*.json` total | 822.39 MiB (`862,334,172` B; `claims_map.json` alone is 707.50 MiB / `741,869,971` B) |

### 1.2 Step-Level Wall-Clock Time and Memory

| Step / Sub-step | Wall Time | % of Phase | RSS Observed | Notes |
| --- | ---: | ---: | ---: | --- |
| `git clone --no-hardlinks` to local SSD | 25.8 s | — | — | Read-only isolation from NFS |
| `Registry.load()` (cold pre-warm) | 126.9 s | — | — | Writes 957 MiB `registry_v1.sqlite` (once per registry change) |
| `a4b.gate_index` (cold on NFS, job `63566246`) | >2,093 s | — | 625 MiB | Cancelled at 34m53s (AveCPU 11m16s, 11.28G read, 6.20G write); single-threaded full validation scan; not read by `pages.yml` build steps |
| `a4b ot-materialize-views` | 6.4 s | — | 391.5 MiB | 13 diseases, 73,777 edges |
| **`a4b export-site-data` (total)** | **1,741.6 s** | **100.0%** | **15,553.8 MiB** | **29m02s** |
| &nbsp;&nbsp;`build_map_sqlite_release` (total) | 697.8 s | 40.1% | 15,556.6 MiB | Includes `postprocess_claims_map`, inserts, leak check, `VACUUM`, SHA-256 |
| &nbsp;&nbsp;&nbsp;&nbsp;`postprocess_claims_map` | 135.7 s | 7.8% | 5,124 → 14,816 MiB | +9.46 GiB RSS spike in a single call |
| &nbsp;&nbsp;&nbsp;&nbsp;`_sha256_file` | 11.2 s | 0.6% | 15,556.6 MiB | Hashing 4.44 GiB `a4b_map.sqlite` |
| &nbsp;&nbsp;&nbsp;&nbsp;row build / leak check / inserts / `VACUUM` | 550.9 s | 31.6% | 14,816+ MiB | Remainder inside `build_map_sqlite_release` |
| &nbsp;&nbsp;`review_and_rerun_tallies` | 241.3 s | 13.9% | 3,124.5 MiB | Scans reviews and git history across 4,674 papers |
| &nbsp;&nbsp;`review_disagreement` | 224.5 s | 12.9% | 3,394.2 MiB | Compares review verdicts |
| &nbsp;&nbsp;`_load_site_entries` | 186.4 s | 10.7% | 243 → 3,063.5 MiB | Full YAML read + validation |
| &nbsp;&nbsp;`resolve_papers_verification_statuses` | 138.8 s | 8.0% | 3,410.9 MiB | |
| &nbsp;&nbsp;JSON writes + uninstrumented remainder | 124.7 s | 7.2% | ~5,124 MiB | Writes 822.4 MiB across 21 files (`claims_map.json` = 707.5 MiB) |
| &nbsp;&nbsp;`freeze_completed_quests` | 50.4 s | 2.9% | 5,123.6 MiB | Git timestamp checks |
| &nbsp;&nbsp;`claims_map` | 30.8 s | 1.8% | 3,642 → 5,024.9 MiB | |
| &nbsp;&nbsp;`site_data` (13 diseases) | 20.7 s | 1.2% | 5,124.1 MiB | ~1.0–1.4 s per disease |
| &nbsp;&nbsp;`_claims_map_rows_and_years` | 20.1 s | 1.2% | 3,641.6 MiB | |
| &nbsp;&nbsp;Other (`stage1`, `_refuse_demo`, `points`, `profiles`, `reviews`, `quests`) | 6.2 s | 0.4% | — | All under 3 s each |
| **`web/build.py` (total)** | **442.1 s** | **100.0%** | **15,553.8 MiB** | **7m22s** (VmRSS hit 12,643.7 MiB) |
| &nbsp;&nbsp;`map_net.build_layered_map_network_payloads` | 162.3 s | 36.7% | 7,706 → 12,643.7 MiB | +4.82 GiB RSS spike |
| &nbsp;&nbsp;`web._load_papers_metadata` | 159.0 s | 36.0% | 7,705.8 MiB | Re-reads all 4,674 paper YAMLs on disk |
| &nbsp;&nbsp;`paper_pages.build_paper_shards` | 75.5 s | 17.1% | 7,706.3 MiB | Builds 256 FNV-1a JSON shards (118.5 MiB) |
| &nbsp;&nbsp;`web.load_checked_export` | 24.0 s | 5.4% | 7,705.7 MiB | Parses and validates 707.5 MiB `claims_map.json` |
| &nbsp;&nbsp;Remainder (disk writes + misc) | 5.4 s | 1.2% | — | |
| &nbsp;&nbsp;`paper_pages.validate_paper_shards` (2 calls) | 3.1 s | 0.7% | 7,706.3 MiB | |
| &nbsp;&nbsp;`map_net.build_map_network_payload` | 2.8 s | 0.6% | 7,706.6 MiB | |
| &nbsp;&nbsp;`gamification.*` (all combined) | 4.0 s | 0.9% | — | Cross-paper insights 1.7 s, topic leads 1.3 s, footprints 1.0 s |
| &nbsp;&nbsp;`disease_pages.build_disease_view_shards` | 0.8 s | 0.2% | — | 14 JSON files |
| &nbsp;&nbsp;`concept_pages.build_concepts_bundle` | 0.7 s | 0.2% | — | 3 concepts |
| &nbsp;&nbsp;All HTML template rendering combined | < 2.5 s | < 0.6% | — | `claims_map` 1.17 s, 23 contributors 0.23 s, `papers` 0.17 s, `about` 0.14 s, `live` 0.10 s, `desk` 0.09 s, 40 shells 0.08 s, `home` 0.02 s |
| **`site-bundle.tar.gz` (`gzip -6`, PAX)** | **58.5 s** | — | — | Dominated by compressing 4.44 GiB SQLite |
| `site_dist_only.tar.gz` (`gzip -6`) | 2.6 s | — | — | 197.1 MiB → 13.8 MiB |
| **Total build (excl. cold `gate_index`, clone, cold registry)** | **2,248.7 s** | — | **15.22 GiB** | **37.5 min** (39.6 min including cold `Registry.load()`) |

### 1.3 `_site_dist` Size, File Count, and Bundle Compression

| Top-level path | Files | Bytes | Size (MiB) | Share |
| --- | ---: | ---: | ---: | ---: |
| `papers/` (`shards/`: 257 files / 118.54 MiB; `index.html`: 6.01 MiB) | 258 | 130,608,193 | 124.56 MiB | 63.19% |
| `disease/` (`views/`: 14 JSON files) | 15 | 31,450,476 | 29.99 MiB | 15.22% |
| `map/` (6 JSON + `index.html`) | 7 | 28,314,712 | 27.00 MiB | 13.70% |
| `contributors/` (23 HTML pages; largest single page: 6.59 MiB) | 23 | 9,595,521 | 9.15 MiB | 4.64% |
| `live/` (`index.html`) | 1 | 2,970,428 | 2.83 MiB | 1.44% |
| `desk/` (`index.html`) | 1 | 2,510,601 | 2.39 MiB | 1.21% |
| `assets/` (CSS, JS, PNG, WOFF2, SVG) | 15 | 614,509 | 0.59 MiB | 0.30% |
| Root files (`index.html`, `sitemap.xml`, `*.txt`, marker) | 10 | 154,493 | 0.15 MiB | 0.07% |
| `points/`, `quests/`, `join/`, `concepts/`, `feeds/`, `walkthrough/`, `about/`, `support/`, `paper/` | 12 | 430,345 | 0.41 MiB | 0.21% |
| **Total `_site_dist`** | **342** | **206,689,278** | **197.11 MiB** | **100.00%** |

Largest individual files in `_site_dist`:
- `map/links.json`: 13.86 MiB (`14,536,866` B)
- `map/map_layers.json`: 10.48 MiB (`10,990,231` B)
- Largest contributor page (`contributors/<slug>/index.html`): 6.59 MiB (`6,909,922` B)
- `disease/views/MONDO_0007254.json`: 6.10 MiB (`6,401,457` B)
- `papers/index.html`: 6.01 MiB (`6,306,694` B)
- `disease/views/MONDO_0005575.json`: 5.61 MiB (`5,881,345` B)
- `live/index.html`: 2.83 MiB (`2,970,428` B)
- `desk/index.html`: 2.39 MiB (`2,510,601` B)
- Largest paper shard `papers/shards/6a.json`: 0.93 MiB (`976,057` B — 208.8 B/paper, hits `MAX_SHARD_BYTES = 8 MiB` at ~40,170 papers)

Compression checks:
- `site_dist_only.tar.gz` (`gzip -6`): 13.79 MiB (`14,459,386` B) in 2.6 s (14.3x reduction).
- `site-bundle.tar.gz` (`gzip -6`, PAX format, `site/` + `map/a4b_map.sqlite` + `sha256` + `LICENSE-DATA.md`, excluding ~20 MiB wheelhouse): 451.05 MiB (`472,959,519` B) in 58.5 s — 22.02% of GitHub Releases' 2 GiB cap (`archive_members_approx = 347`, well under `main`'s `MAX_ARCHIVE_MEMBERS = 100,000` and `KAN-380`'s `500,000`).

### 1.4 `a4b_map.sqlite` Breakdown (`dbstat`)

- **Uncompressed:** 4,768,198,656 bytes (4.441 GiB / 4.768 GB); `page_size=4096`, `page_count=1,164,111`, `freelist_count=0`, `journal_mode=delete`, `auto_vacuum=0`.
- **Tables:** `2,684,596,224` B (56.3%) | **Indexes:** `2,083,577,856` B (43.7%).
- **Compressed:**
  - `gzip -6` (shipped by `KAN-380`): 461,727,228 B (440.3 MiB, 10.33x) in 63.6 s
  - `zstd -3 -T8` (benchmark for possible future change): 408,101,495 B (389.2 MiB, 11.68x) in 1.8 s
  - `zstd -12 -T8` (benchmark for possible future change): 334,963,048 B (319.4 MiB, 14.23x) in 12.8 s

| Object | Type | Pages | Bytes | Size (MiB) | Share |
| --- | --- | ---: | ---: | ---: | ---: |
| `link_bundles` | table | 289,839 | 1,187,180,544 | 1,132.2 MiB | 24.90% |
| `sqlite_autoindex_link_bundle_members_1` | index | 165,145 | 676,433,920 | 645.1 MiB | 14.19% |
| `link_bundle_members` | table | 154,276 | 631,914,496 | 602.6 MiB | 13.25% |
| `idx_link_bundle_members_key` | index | 153,383 | 628,256,768 | 599.2 MiB | 13.18% |
| `claims` | table | 95,677 | 391,892,992 | 373.7 MiB | 8.22% |
| `links` | table | 73,250 | 300,032,000 | 286.1 MiB | 6.29% |
| `idx_claims_link_key` | index | 40,222 | 164,749,312 | 157.1 MiB | 3.46% |
| `sqlite_autoindex_links_1` | index | 38,350 | 157,081,600 | 149.8 MiB | 3.29% |
| `node_cluster_members` | table | 15,853 | 64,933,888 | 61.9 MiB | 1.36% |
| `idx_link_bundles_layer_src` | index | 15,833 | 64,851,968 | 61.8 MiB | 1.36% |
| `idx_link_bundles_layer_tgt` | index | 14,336 | 58,720,256 | 56.0 MiB | 1.23% |
| `sqlite_autoindex_node_cluster_members_1` | index | 13,992 | 57,311,232 | 54.7 MiB | 1.20% |
| `idx_node_cluster_members_node` | index | 13,988 | 57,294,848 | 54.6 MiB | 1.20% |
| `node_clusters` | table | 12,318 | 50,454,528 | 48.1 MiB | 1.06% |
| `sqlite_autoindex_link_bundles_1` | index | 9,505 | 38,932,480 | 37.1 MiB | 0.82% |
| All remaining tables & indexes (`nodes`, `unresolved_term_candidates`, `open_targets_derived`, `claim_diseases`, `papers`, `method_performance_claims`, `two_paper_edges`, `meta`) | mixed | — | — | ~150 MiB | 3.1% |

Row counts and exact root causes (non-obvious tables checked and ruled out):
- `link_bundles` (1,011,119 rows = `L1`: 278,551, `L2`: 244,949, `L3`: 243,894, `L2_ortholog`: 243,725) + its 3 indexes = 1,349.7 MB (1,287.2 MiB, 28.31%).
  - Column `context_diff_json` alone is 833,159,810 B (794.6 MiB) — avg 824.0 B, max 24,305 B, 446,427 distinct values across 1,011,119 rows.
  - Because `link_bundle_members` has `1,129,208` rows (= 4 × 282,302 links) across `1,011,119` bundles, at least 893,030 bundles (88.3%) are singletons (`L1`: ≥98.7%, `L2`: ≥84.8%, `L3`: ≥84.3%, `L2_ortholog`: ≥84.2%).
- `link_bundle_members` (1,129,208 rows) + its 2 indexes = 1,936.6 MB (1,846.9 MiB, 40.62%).
  - Column `link_key` averages 478.5 B (max 2,982 B) and totals 540.4 MB (515.3 MiB) in table payload, duplicated verbatim in `sqlite_autoindex_link_bundle_members_1` (645.1 MiB) and `idx_link_bundle_members_key` (599.2 MiB).
- `claims` (296,883 rows) and `links` (282,302 rows) repeat the same `link_key` (141.9 MB + 135.1 MB payload, plus 157.1 MiB `idx_claims_link_key` and 149.8 MiB `sqlite_autoindex_links_1`) and repeat identical `context_json` (77.2 MB + 73.0 MB payload, avg 259 B, max 2,400 B), with only 22,192 distinct `context_json` values.
- Ruled out as bloat causes:
  - `open_targets_derived` (73,777 rows): 13.9 MB (0.29%) + 2.8 MB index. (Only queried once in `src/a4b/feeds.py:1258`.)
  - `two_paper_edges` (20 rows): 36 KB (0.00%).
  - `papers` (4,674 rows): 1.7 MB (0.04%).
  - `nodes` (183,596 rows): 23.1 MB (0.48%) + 21.8 MB indexes.
  - `unresolved_term_candidates` (151,747 rows): 16.4 MB (0.34%) + 9.4 MB indexes.
  - `claim_diseases` (70,120 rows): 2.6 MB (0.05%) + 5.3 MB indexes.

### 1.5 Scaling Projections (Unslimmed Architecture)

Linear baseline from 4,674 papers (actual growth for `review_disagreement`, `postprocess_claims_map`, `build_layered_map_network_payloads`, and cross-paper deduplication trends superlinear without incrementalization):

| Corpus Size | Factor | `a4b_map.sqlite` (raw) | `a4b_map.sqlite.gz` | `_site_dist` (raw) | `site-bundle.tar.gz` | Build Wall Time (linear) | Peak Build RSS (linear) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **4,674** (measured) | 1.00x | 4.44 GiB | 440.3 MiB | 197.1 MiB | 451.0 MiB | 37.5 min | 15.2 GiB |
| **10,000** | 2.14x | 9.50 GiB | 942.1 MiB | 421.7 MiB | 965.0 MiB | 80.0 min | 33.3 GiB |
| **25,000** | 5.35x | 23.75 GiB | 2.30 GiB | 1.03 GiB | 2.36 GiB | 199.9 min | 83.2 GiB |
| **100,000** | 21.39x | 95.01 GiB | 9.20 GiB | 4.12 GiB | 9.42 GiB | 799.5 min | 332.7 GiB |

Key scaling thresholds (unslimmed):
- **~10k papers:** exceeds a 16 GB GitHub Actions runner and approaches `KAN-380`'s raised 90-minute timeout (45-minute timeout before `KAN-380`).
- **~21k papers:** compressed `site-bundle.tar.gz` crosses GitHub Releases' 2 GiB asset cap.
- **~24k papers:** full static `_site_dist` crosses GitHub Pages' ~1 GB limit (1.03 GiB at 25k papers).
- **~40k papers:** largest paper shard (`6a.json`) hits `MAX_SHARD_BYTES = 8 MiB`.

---

## 2. Immediate SQLite Slimming Wins (Phase 2A)

Ordered by measured byte savings against `src/a4b/map_sqlite.py` (`_create_schema`, `build_map_sqlite_release`) and `src/a4b/map_postprocess.py`:

1. **Replace `link_key` TEXT with integer `link_id` FK (`links.link_id` already exists).**
   - `link_bundle_members`: `(bundle_int_id INTEGER, link_id INTEGER, PRIMARY KEY (bundle_int_id, link_id)) WITHOUT ROWID`, plus covering index `(link_id, bundle_int_id)`. Eliminates `link_key` (515.3 MiB payload) + both string indexes (645.1 + 599.2 MiB) → saves ~1.73 GiB (~1,770 MiB).
   - `claims`: store `link_id INTEGER NOT NULL` instead of `link_key TEXT` (135.3 MiB payload) and index `claims(link_id)` instead of `idx_claims_link_key` (157.1 MiB) → saves ~270 MiB.
   - `links`: keep `link_key` once as a non-indexed column (or replace the unique index with `link_key_hash BLOB(16)` truncated SHA-256 / BLAKE2b checked for collisions at build time) → saves ~135 MiB on `sqlite_autoindex_links_1` (or ~260 MiB if `link_key` itself moves to a hash).
2. **Omit `context_diff_json` on singleton bundles and stop materializing trivial singleton rows.**
   - In `src/a4b/map_postprocess.py:1807,1866,1989`, `context_diff_json` is emitted on every bundle row (794.6 MiB). For `strict_link_count == 1` (≥88.3% of all bundles), there is nothing to diff; set `context_diff_json` to `NULL` (or omit singleton bundle rows completely and let `query_node_links` in `src/a4b/server/fts.py` fall back to `links` when no bundle covers a `link_id`).
   - Saves ~720–795 MiB from `context_diff_json`, plus ~200 MiB of singleton rows and `idx_link_bundles_layer_src/tgt` entries.
3. **Normalize `context_json` into a lookup table.**
   - Only 22,192 distinct `context_json` strings exist across 296,883 `claims` + 282,302 `links` rows. Adding `contexts(context_id INTEGER PRIMARY KEY, context_json TEXT NOT NULL UNIQUE)` and replacing `context_json` with `context_id INTEGER NOT NULL` on `claims` and `links` (providing backward-compatible SQL views if needed) saves ~135 MiB.
4. **Use integer PKs for `node_clusters` / `nodes` and `WITHOUT ROWID` join tables.**
   - `node_cluster_members` (`cluster_id` avg 48.7 B, `node_id` avg 42.8 B) and its two string indexes total 171.2 MiB. Using `(cluster_int_id INTEGER, node_int_id INTEGER, member_role_id INTEGER)` with `WITHOUT ROWID` cuts `node_clusters` + `node_cluster_members` + indexes from 257.7 MiB → ~55 MiB (saves ~200 MiB).
   - Apply `WITHOUT ROWID` to `claim_diseases` (`PRIMARY KEY (claim_id, disease_id)`) and drop `idx_claims_claim_type` (100% `'biological'` today, 7.7 MiB) / `idx_claims_verification_status` (6.9 MiB) unless queried in hot API paths.
5. **Drop unused legacy column and align compressed release handling with `KAN-380`.**
   - `claims.evidence_summary` is guaranteed empty/null by `scripts/pack_site_bundle.py:254` and `src/a4b/server/fts.py:131`.
   - `src/a4b/feeds.py:1258` is the only consumer of `open_targets_derived` (`SELECT disease_name FROM open_targets_derived WHERE disease_id = ? LIMIT 1`). Keeping it costs 16.7 MB, or replace that lookup with a tiny `diseases(disease_id, disease_name)` table in schema v0.4.
   - `KAN-380` (`e4519d81`) already fixes the `pack_site_bundle.py` and `deploy_site.py` caps (`MAX_UNPACKED_BYTES = 16 GiB`, `MAX_ARCHIVE_MEMBERS = 500_000`, `MAX_BUNDLE_BYTES = 2 GiB` compressed), switches `map-latest` to deterministic `a4b_map.sqlite.gz` (+ `.gz.sha256`, `gzip -6`), and extends `.github/workflows/pages.yml` timeouts (`build`: 45 → 90 min, `publish-map-release`: 5 → 15 min).
   - Possible future compression change (not in `KAN-380`): offering `a4b_map.sqlite.zst` (`zstd -3 -T8`: 389.2 MiB in 1.8 s vs `gzip -6`: 440.3 MiB in 63.6 s — 11.6% smaller and ~35x faster to compress) once clients and `deploy_site.py` support `zstd`.

**Projected post-Phase-2A `a4b_map.sqlite`:**
- At **4,674 papers:** ~0.45–0.60 GiB uncompressed (~8–10x smaller), ~60–95 MiB `gzip -6` (possible future `zstd -3`: ~45–75 MiB).
- Build time impact: skipping ~4 GiB of redundant indexing and `VACUUM` cuts `build_map_sqlite_release` substantially, and `site-bundle.tar.gz` compression drops from 58.5 s to under 10 s.
- At **25k papers (linear from slimmed):** ~2.4–3.2 GiB raw, ~320–510 MiB `gzip -6` (fits under GitHub Releases' 2 GiB asset cap).
- At **100k papers (linear from slimmed):** **~9.6–12.8 GiB raw, ~1.3–2.0 GiB `gzip -6`** — at or over the 2 GiB release-asset cap. **SQLite slimming alone does not make 100k papers fit in one release asset.** `KAN-383` (`3069be24`, `docs/DATA_PLANE_100K_DESIGN.md` + `scripts/export_public_snapshot.py` Parquet shards) is the planned 100k data-plane architecture.

*(Contract note: bump `MAP_SQLITE_SCHEMA_VERSION` from `"0.3"` to `"0.4"` in `src/a4b/map_sqlite.py:44` and update `src/a4b/server/fts.py` (`query_node_links`), `scripts/pack_site_bundle.py`, and `docs/JOIN.md` together. Provide optional compatibility views `v_claims` / `v_links` exposing `link_key` and `context_json` for external SQL analysts.)*

---

## 3. Local Build on the Lab Server (`KAN-384` As Built vs. Future Incremental Work)

Running the site build directly on the lab server avoids GitHub Actions' 16 GB RAM ceiling, 90-minute timeout (`KAN-380`), and repeated cold runner installs. GitHub Actions remains for PR CI checks and any thin public shell (Section 4).

### 3.1 `KAN-384` As Built (`0114084b`)

`KAN-384` introduces a sibling oneshot build unit alongside `server/sync_repo.py` (`a4b-repo-sync.timer`, 5-minute cadence):

- **Script:** `server/build_local_site.py` (full rebuild on each new `HEAD`; returns `status: "noop"` when `HEAD` matches the active release; `--force` overrides).
- **Units:** `server/systemd/a4b-local-build.service` and `server/systemd/a4b-local-build.timer` (`OnBootSec=2min`, `OnUnitActiveSec=15min`, `RandomizedDelaySec=60s`, `Persistent=true`).
- **Sandbox & paths:** `ReadWritePaths=%h/a4b-site`, `PrivateTmp=yes`, `NoNewPrivileges=yes`, `ProtectHome=read-only`, `TimeoutStartSec=2400`, `MemoryMax=4G`, `TasksMax=256`. Environment defaults: `A4B_BUILD_REPO_ROOT=%h/a4b-repo`, `A4B_DEPLOY_ROOT=%h/a4b-site`, `A4B_REGISTRY_INDEX=/var/lib/a4b-submit/registry_v1.sqlite`.
- **Lock & smoke check:** exclusive non-blocking lock `<deploy-root>/.local_build.lock`; smoke check starts `a4b.server` on `127.0.0.1:<smoke_port>/health` (default `8091`) before atomic release promotion.
- **Directory layout** (deploy-root-relative, matching `server/README.md`):

```text
<deploy-root>/
  .local_build.lock
  current -> releases/<commit12>-<sha8>
  releases/<commit12>-<sha8>/
    site/            # static assets, root/docs pages, map JSON
    map/             # a4b_map.sqlite, a4b_map.sqlite.sha256, a4b_map_fts.sqlite, LICENSE-DATA.md
    meta/            # build_meta.json, map_release_meta.json
    venv/            # reused or rebuilt as needed
  state.json
  status.json
```

> **Sizing Gap (Follow-Up Required for `KAN-384`)**
>
> The measured peak RSS for `export-site-data` + `web/build.py` at 4,674 papers is **15.22 GiB** (`15,554 MiB`), while `KAN-384`'s `a4b-local-build.service` currently sets **`MemoryMax=4G`** and `TimeoutStartSec=2400` (40 min, right at the 37.5 min measured wall time). At 4,674 papers, the shipped unit will be OOM-killed (and risks hitting the 40-min timeout). Before enabling `a4b-local-build.timer` on the full corpus, raise `MemoryMax` (e.g., `24G` until Phase 2A + streaming postprocess lower peak RSS) and `TimeoutStartSec` (e.g., `3600`).

### 3.2 Proposed Future Incremental Build Work (Not in `KAN-384`)

The following items are **proposed future work** (none are implemented in `KAN-384` yet):

1. **Duplicate YAML scan fix (easy win, even for full rebuilds):** reuse `papers_meta` from `_load_site_entries` inside `web/build.py` (or write a compact `papers_meta.json` in `export-site-data`) to remove the measured 159.0 s duplicate pass.
2. **Per-paper cache (`<deploy-root>/state/paper_cache.sqlite`):** keyed by `(entry_rel, git_tree_sha)` storing parsed `paper_doc`, normalized `v02_entry`, `claims`, `metadata`, `review_tallies`, `review_verdicts`, and `verification_status` (reusing fingerprint semantics from `src/a4b/gate_index.py`). On commits touching only `papers/PMC*/PMC*/`, only changed/added directories would be re-parsed and validated.
3. **Incremental caveats (unmeasured):**
   - `link_bundles`, `node_clusters`, and `two_paper_edges` are cross-paper structures; a single new paper can modify bundles across many existing papers.
   - Any change under `src/a4b/`, `web/`, `registry/`, or `imports/open_targets_open_core/` forces a full rebuild, which happens frequently during active development.
   - The measured whole-pipeline floor includes cold `Registry.load()` (126.9 s) and `postprocess_claims_map()` (135.7 s). Any incremental target (e.g., `<60 s` for a 14-paper batch) is **unmeasured** and requires first scoping/incrementalizing `postprocess_claims_map`.
4. **Zero-downtime reload handle:** currently `a4b-server.service` resolves `rel=$(readlink -e "$1/current")` at startup (`server/systemd/a4b-server.service:32`), so switching `current` requires a restart. Adding a reloadable bundle handle (stat symlink target ≤1/s or `SIGHUP`) would let in-flight requests finish on old file descriptors during swaps.
5. **Trigger optimization:** optional `target_head` sentinel watched by a systemd `.path` unit if 15-minute timer latency needs to drop.

---

## 4. Dynamic FastAPI Routes and Thin Public Shell

### 4.1 Why Dynamic Serving Matters

At 4,674 papers, `_site_dist` is 342 files / 197.1 MiB because `web/build.py` already shards papers (`papers/shards/00.json`..`ff.json`, 118.5 MiB) and diseases (`disease/views/MONDO_*.json`, 30.0 MiB). Static generation still hits four walls:

1. `paper_pages.build_paper_shards` takes 75.5 s and grows linearly (~26.6 KiB/paper); largest shard `6a.json` hits `MAX_SHARD_BYTES = 8 MiB` at ~40,170 papers.
2. The largest single contributor page is already 6.59 MiB, and `papers/index.html` is 6.01 MiB — heavy for browsers and mobile clients.
3. Static `disease/views/*.json` totals 30.0 MiB across 13 diseases, duplicating `open_targets_derived` and claims already in `a4b_map.sqlite`.
4. Adding per-paper, per-concept, or per-disease HTML pages statically would push file counts into 50k–200k+ and exceed GitHub Pages' ~1 GB limit (~24k papers even with current sharding).

### 4.2 `KAN-385` JSON Layer As Built (`c30651d6`) vs. Proposed HTML Layer

**Built in `KAN-385` (`c30651d6`):** `src/a4b/server/paper_api.py` and `src/a4b/server/__init__.py` add three read-only JSON routes, enabled when `fts_path is not None` (matching `/api/search` and `/api/links`):

- `GET/HEAD /api/papers` (paginated list with sort and substring query validation)
- `GET/HEAD /api/paper/{pmcid}` (paper detail, claims, nodes, method performance claims, two-paper edges)
- `GET/HEAD /api/contributor/{handle}` (contributor summary and paginated papers)

`KAN-385` does **not** add HTML routes, `src/a4b/server/pages.py`, an HTML LRU cache, `ETag`/`304` handling on paper/contributor routes, or an `A4B_DYNAMIC_PAGES` flag.

**Proposed follow-on HTML rendering layer (not yet built):** reuse `web/templates/shell.html`, existing component templates via `web/site_common.py`'s `Environment(loader=FileSystemLoader(...), undefined=StrictUndefined, autoescape=select_autoescape(["html", "xml"]))`, and the `_serve_feed_response` pattern already in `src/a4b/server/__init__.py:626-669` (`open_ro_immutable`, `ETag`, `If-None-Match` → `304`, `Cache-Control`, strict ID regex validation, and `run_with_progress_timeout`):

| Proposed HTML Route | Data Source (`a4b_map.sqlite` RO immutable) | Existing Template / Renderer Reused | Replaces Static Artifact |
| --- | --- | --- | --- |
| `GET /papers/<PMCID>/` (and `/paper/?id=<PMCID>` compat) | `papers`, `claims`, `links`, `method_performance_claims`, `contexts`, plus review/verification metadata | `web/templates/shell.html` + `web/paper_pages.py` helpers | `papers/shards/00..ff.json` (118.5 MiB, 257 files) |
| `GET /concepts/<slug>/` | `nodes` (`kind='concept'`), `links`, `claims`, `papers` | `web/templates/shell.html` + `web/concept_pages.py` | `concepts/<slug>/index.html` |
| `GET /contributors/<slug>/` | Compact `contributors` / `contributor_papers` (or `papers` indexed by `contributor_handle`) | `web/templates/shell.html` + `contributor_hero.html`, `contributor_body.html`, `components/contributor_checks_box.html` | `contributors/<slug>/index.html` (up to 6.59 MiB each) |
| `GET /diseases/<slug>/` (and `/disease/?id=MONDO_...`) | `open_targets_derived`, `claim_diseases`, `claims`, `nodes` | `web/templates/shell.html` + `web/disease_pages.py` / `DiseaseViewService` | `disease/views/MONDO_*.json` (30.0 MiB) |
| `GET /papers/` (paginated) | `papers` indexed by `(added_at DESC, paper_id ASC)` (`idx_papers_added_at` exists) | `web/templates/shell.html` + `papers_hero.html`, `papers_body.html` | `papers/index.html` (6.01 MiB) |
| `GET /api/map/links` & `/map/` | `links`, `link_bundles`, `nodes` (already served by `/api/links` and `/api/search`) | `web/templates/map_body.html`, `components/map_network_stage.html` | Reduces `map/links.json` (13.86 MiB) & `map/map_layers.json` (10.48 MiB) |

Note on quotes: `a4b_map.sqlite` is strictly quote-free (`validate_map_sqlite_no_quotes`). Dynamic paper and concept pages stay quote-free by default; if verbatim quotes are later shown for `open_access_reuse` papers, serve them strictly through `resolve_claim_quote()` from a separate server-local read-only quote store never bundled into public `a4b_map.sqlite` releases.

### 4.3 Thin GitHub Pages Shell and Single-Host Fallback

Once `agents4bio.com` serves dynamic pages from the lab server, GitHub Pages can shrink to a static landing/docs/join shell (<20 MiB total, well under Pages' ~1 GB cap): `index.html`, `about/`, `join/`, `join.txt`, `datasets.txt`, playbook `.txt` files, `walkthrough/`, `support/`, `assets/` (0.59 MiB), `robots.txt`, and `404.html`.

**Availability tradeoff:** hosting dynamic pages on a single lab server makes `agents4bio.com` depend on that host's uptime. A static GitHub Pages thin shell cannot issue true server-side HTTP redirects for deep paths such as `/papers/<PMCID>/` — it can only serve a `404.html` fallback, which is degraded for search crawlers and direct links. Mitigation during server outages:
- Keep static docs, onboarding (`join.txt`), and a clear outage notice on GitHub Pages.
- Keep compiled open-core data independently downloadable from GitHub Releases (`map-latest`: `a4b_map.sqlite.gz` under `KAN-380`, and future Parquet shards under `KAN-383`).
- Retain the previous 3 known-good releases under `<deploy-root>/releases/` for fast local rollback (`ln -sfn`).

### 4.4 Security, Caching, and Resource Hygiene

- **Immutable read-only SQLite:** reuse `open_ro_immutable()` (`?mode=ro&immutable=1`, `check_same_thread=False`) from `src/a4b/server/fts.py:89` with thread-local connections and `run_with_progress_timeout()` (250 ms cap → HTTP `503`).
- **Strict path and parameter validation:**
  - `PMCID`: `SAFE_PMCID_RE = ^PMC[0-9]{1,12}$` (`web/paper_pages.py:15`).
  - `concept` slug: `CONCEPT_SLUG_RE = ^[a-z0-9][a-z0-9_.-]{0,79}$` (`web/concept_pages.py:10`).
  - `contributor` slug: `SAFE_SLUG_RE = ^[a-z0-9][a-z0-9_-]{0,79}$` (`web/site_common.py:129`).
  - `disease` slug/ID: `MONDO_ID_RE = ^MONDO_[0-9]{7}$` (`web/disease_pages.py:11`).
  - Reject invalid inputs with HTTP `400` before querying SQLite; keep `_PathAndMethodGuardMiddleware` (`src/a4b/server/__init__.py:200`) active for traversal, symlink, `..`, `\\`, `\x00`, and `X-Content-Type-Options: nosniff`.
- **HTML escaping:** Jinja2 `autoescape=select_autoescape(["html", "xml"])` + `StrictUndefined`; never interpolate unescaped database strings with `|safe` or `Markup(...)`. Add `Content-Security-Policy` headers alongside `nosniff`.
- **Caching (proposed for HTML layer):**
  - Bounded in-process LRU cache (`collections.OrderedDict`, e.g., 64 MiB budget, cleared on bundle swap) keyed by `(build_commit, route_key)`.
  - Emit strong `ETag = compute_feed_etag(build_commit, route_key)`, return `304 Not Modified` for matching `If-None-Match`, and set `Cache-Control: public, max-age=300, stale-while-revalidate=600` (nginx can optionally add a small `proxy_cache` disk zone for crawler bursts).
  - Paginate `/papers/` and `/contributors/<slug>/` (default 50 rows/page, hard cap 100).
- **Systemd memory:** once `a4b_map.sqlite` drops to ~0.45–0.60 GiB, `a4b-server.service` stays within `MemoryMax=1G` (or `2G` for headroom across Python, LRU cache, and SQLite page cache).

---

## 5. Ordered Implementation Plan

### Phase 2A — SQLite Slimming (1–2 days; builds on `KAN-380`)

- **Already covered by `KAN-380` (`e4519d81`):** `a4b_map.sqlite.gz` (+ `.gz.sha256`, deterministic `gzip -6`), `MAX_UNPACKED_BYTES = 16 GiB`, `MAX_ARCHIVE_MEMBERS = 500_000`, `pages.yml` build timeout 90 min (`publish-map-release` 15 min).
- **Remaining files:** `src/a4b/map_sqlite.py`, `src/a4b/map_postprocess.py`, `src/a4b/server/fts.py`, `src/a4b/feeds.py`, `docs/JOIN.md`, and tests (`tests/test_map_sqlite*.py`, `tests/test_lab_server_p1.py`).
- **Changes:**
  1. Bump `MAP_SQLITE_SCHEMA_VERSION` to `"0.4"`.
  2. Replace `link_key` TEXT with integer `link_id` in `claims` and `link_bundle_members`; use `WITHOUT ROWID` on `link_bundle_members`, `node_cluster_members`, and `claim_diseases`; add `contexts(context_id, context_json)` lookup table.
  3. Set `context_diff_json = NULL` for singleton bundles (or omit singleton rows from `link_bundles`/`link_bundle_members` and fall back to `links` in `fts.py`).
  4. Use integer PKs for `node_clusters` and `nodes` inside join/bundle tables.
  5. Reuse `papers_meta` from `_load_site_entries` inside `web/build.py` (or emit `papers_meta.json` in `export-site-data`) to remove the 159.0 s duplicate YAML scan.
  6. Optional future follow-on: evaluate `a4b_map.sqlite.zst` (389.2 MiB, 1.8 s compress) alongside/replacing `.gz`.
- **Rollback:** keep schema `"0.3"` reader compatibility in `fts.py` for one release; pin the previous `map-latest` release asset SHA.
- **Acceptance checks:**
  - `a4b_map.sqlite` uncompressed at ≥4,674 papers is < 750 MiB (target ~0.45–0.60 GiB, down from 4.441 GiB).
  - `a4b_map.sqlite.gz` (`gzip -6`) is < 100 MiB (target ~60–95 MiB).
  - `site-bundle.tar.gz` is < 150 MiB.
  - `/api/links` (`strict`, `gene`, `bundle`), `/api/search`, `/api/unresolved`, and `/feeds/*` return identical JSON/XML on a 100-node golden fixture before and after Phase 2A.
  - `validate_map_sqlite_no_quotes` passes with zero `quote` columns and empty `evidence_summary`.

### Phase 2B — JSON API (`KAN-385`) and Proposed HTML Rendering (2–3 days)

- **Already built in `KAN-385` (`c30651d6`):** `src/a4b/server/paper_api.py` + `src/a4b/server/__init__.py` JSON routes `GET/HEAD /api/papers`, `/api/paper/{pmcid}`, `/api/contributor/{handle}` (when `fts_path is not None`).
- **Proposed follow-on files:** new `src/a4b/server/pages.py`, `src/a4b/server/__init__.py`, `src/a4b/map_sqlite.py` (compact `contributors` / `contributor_papers` tables if needed), `web/templates/`, `web/paper_pages.py`, `web/concept_pages.py`, `web/contributor_pages.py`, `web/disease_pages.py`, `tests/test_lab_server_*.py`.
- **Proposed changes:**
  1. Add `pages.py` reusing `web/templates/shell.html` and existing Jinja2 templates with `StrictUndefined` + `autoescape=True`, behind a new feature flag (`A4B_DYNAMIC_PAGES=1`, default off until parity verified).
  2. Add read-only HTML routes: `/papers/`, `/papers/{pmcid}/`, `/paper/` (redirect/compat), `/concepts/{slug}/`, `/contributors/{slug}/`, `/diseases/{mondo_id}/`.
  3. Add bounded 64 MiB LRU HTML cache keyed by `(build_commit, route_key)`, `ETag` + `304`, `Cache-Control`, 250 ms SQLite timeout, and strict regex validation on all path parameters.
  4. Add reloadable bundle handle (`stat` symlink target ≤1/s or `SIGHUP`) so `current` swaps without interrupting in-flight requests.
  5. Paginate `/papers/` and `/contributors/{slug}/` (50 rows/page, max 100).
- **Rollback:** leave `A4B_DYNAMIC_PAGES=0` so `StaticFiles` continues serving static HTML.
- **Acceptance checks:**
  - Every HTML response under `/papers/{pmcid}/`, `/contributors/{slug}/`, `/concepts/{slug}/`, `/diseases/{mondo_id}/` is < 150 KiB (down from 6.59 MiB for the largest contributor page and 6.01 MiB for `papers/index.html`).
  - p95 warm TTFB < 10 ms and p95 cold SQLite render < 100 ms under 32 concurrent requests.
  - Fuzz tests reject `..`, `%2e%2e`, null bytes, and invalid PMCIDs/slugs/MONDO IDs with `400`/`403`/`404`; XSS payloads in DB fixtures are HTML-escaped.
  - `SIGHUP` symlink swap between two release dirs serves zero HTTP `5xx` responses across 1,000 continuous requests.

### Phase 2C — Lab Server Local Build (`KAN-384`) & Thin GitHub Pages Shell (2–3 days)

- **Already built in `KAN-384` (`0114084b`):** `server/build_local_site.py`, `server/systemd/a4b-local-build.service`, `server/systemd/a4b-local-build.timer` (15-min timer, full rebuild per new `HEAD`, `--force`, `<deploy-root>/.local_build.lock`, smoke check on `127.0.0.1:8091/health`, currently `MemoryMax=4G` and `TimeoutStartSec=2400`).
- **Required `KAN-384` follow-up before enabling at 4.6k+ papers:** raise `MemoryMax` in `a4b-local-build.service` from `4G` to `24G` (or lower peak RSS first via Phase 2A + streaming `postprocess_claims_map`) and raise `TimeoutStartSec` from `2400` to `3600`.
- **Proposed follow-on work:**
  1. Add persistent per-paper cache (`<deploy-root>/state/paper_cache.sqlite`) and incremental SQLite update path; benchmark against a 14-paper batch commit (incremental runtime is currently unmeasured).
  2. Switch `.github/workflows/pages.yml` to publish only a <20 MiB thin landing/docs/join shell once dynamic HTML serving is live (keeping full build available via `workflow_dispatch`, and keeping `map-latest` + `KAN-383` Parquet snapshot releases independently downloadable if the lab server is down).
- **Rollback:** disable `a4b-local-build.timer` and re-enable `a4b-deploy.timer` / full `pages.yml` deploy; `<deploy-root>/releases/` retains prior known-good builds for `ln -sfn` rollback.
- **Acceptance checks:**
  - Full cold rebuild on the lab server completes within the updated `MemoryMax` and `TimeoutStartSec` and passes smoke check on `127.0.0.1:8091/health`.
  - Unchanged `HEAD` triggers a <1 s `noop` exit.
  - Thin GitHub Pages artifact is < 20 MiB and builds in < 30 s (excluding runner checkout).
  - Simulated corrupt paper YAML fails loudly and writes `exclusions.csv` (or aborts promotion on setup error), leaving `current` untouched.
  - For 100k-paper scale, data distribution uses `KAN-383` Parquet shards rather than a single `a4b_map.sqlite` release asset.
