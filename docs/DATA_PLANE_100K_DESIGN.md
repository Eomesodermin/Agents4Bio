# 100k-Paper Off-GitHub Data Plane Design

## 1. Purpose and Measured Bottlenecks

The current GitHub-hosted corpus workflow hits three hard ceilings well before 100,000 papers:

1. **GitHub Releases asset cap (2 GiB):** At the measured public snapshot (`1c1f24535ca6f86cbf7427afa164e47692b35b52`), uncompressed `a4b_map.sqlite` is already **4.77 GB (4.44 GiB)** — **2.22× larger** than GitHub Releases' 2 GiB single-asset limit.
2. **Full-rebuild compute and memory:** Running `export-site-data` across all 4,674 `paper.yaml` entries in `public_snapshot` required **1,585.66 s (26m 26s)** and **15.18 GiB peak RSS** (OOM-killed under a 12 GB limit before succeeding under 28 GB), exceeding typical hosted CI runner headroom. Scaled linearly, a full unoptimized rebuild at 100k papers would require **~325 GiB RSS**, far beyond a single commodity host unless replaced by an incremental/out-of-core builder.
3. **Git repository growth:** Raw unpacked `papers/` is **319.20 MB** across 14,983 files (`123.52 MB` `.git/` total; `90.92 MB` across 23 packfiles). Scaling linearly to 100k papers pushes a full clone past **~2.6 GB** of `.git` objects and **~6.8 GB** working tree (~320,000 files).

Exporting the 6 core normalized open-core tables from `a4b_map.sqlite` into Zstd-compressed Parquet (`scripts/export_public_snapshot.py`) removes the distribution bottleneck: **32.56 MB** total for those 6 tables (vs. 4.77 GB for the full 14-table indexed SQLite file), plus **29.19 MB** for 5 sharded YAML `tar.gz` archives (**10.93× smaller** than unpacked `papers/`).

---

## 2. Empirical Measurements at 4,674 Papers & Projections

All measurements come from a single clean SLURM benchmark against `public_snapshot` at commit `1c1f24535ca6f86cbf7427afa164e47692b35b52` (4,674 `paper.yaml` entries, 14,983 files, 296,883 claims, 183,596 nodes, 282,302 links, 2,328 method performance claims, 20 two-paper edges, 73,777 Open Targets rows).

> Note on paper count: `public_snapshot` at `1c1f24535ca6f86cbf7427afa164e47692b35b52` contains **4,674** `paper.yaml` files (more recent than the earlier 4,642-paper count); all 4,674 appear in `a4b_map.sqlite` (`papers` table) and in `archives/papers_0000.tar.gz`–`papers_0004.tar.gz`. Projections below scale linearly from `n = 4,674` (`63.52` claims/paper, `39.28` nodes/paper, `60.40` links/paper).

### 2.1 Size Comparison & Linear Projections

| Artifact | Measured Bytes (4,674 papers) | Measured Size (4,674 papers) | Linear 25k Papers | Linear 100k Papers |
| --- | ---: | ---: | ---: | ---: |
| Raw unpacked `papers/` (local disk, 14,983 files) | 319,202,093 | 319.20 MB (304.41 MiB) | 1.71 GB (1.59 GiB) | 6.83 GB (6.36 GiB) |
| Raw unpacked `papers/` (NFS apparent `du -sb`) | 350,918,622 | 350.92 MB (334.66 MiB) | 1.88 GB (1.75 GiB) | 7.51 GB (6.99 GiB) |
| Git pack directory (`.git/objects/pack`, 23 packs) | 90,920,079 | 90.92 MB (86.71 MiB) | 486.31 MB (463.78 MiB) | 1.95 GB (1.81 GiB) |
| Git metadata (`.git/` total) | 123,521,010 | 123.52 MB (117.80 MiB) | 660.68 MB (630.07 MiB) | 2.64 GB (2.46 GiB) |
| Uncompressed `a4b_map.sqlite` (all 14 tables + indexes) | 4,768,198,656 | 4.77 GB (4.44 GiB) | 25.50 GB (23.75 GiB) | 102.02 GB (95.01 GiB) |
| Gzipped `a4b_map.sqlite.gz` (`compresslevel=6`) | 458,509,420 | 458.51 MB (437.27 MiB) | 2.45 GB (2.28 GiB) | 9.81 GB (9.14 GiB) |
| Parquet: `papers.parquet` (4,674 rows) | 445,158 | 445.16 KB | 2.38 MB (2.27 MiB) | 9.52 MB (9.08 MiB) |
| Parquet: `claims.parquet` (296,883 rows) | 12,600,932 | 12.60 MB (12.02 MiB) | 67.40 MB (64.28 MiB) | 269.60 MB (257.11 MiB) |
| Parquet: `nodes.parquet` (183,596 rows) | 4,274,991 | 4.27 MB (4.08 MiB) | 22.87 MB (21.81 MiB) | 91.46 MB (87.23 MiB) |
| Parquet: `links.parquet` (282,302 rows) | 15,160,449 | 15.16 MB (14.46 MiB) | 81.09 MB (77.33 MiB) | 324.36 MB (309.33 MiB) |
| Parquet: `method_performance_claims.parquet` (2,328 rows) | 60,031 | 60.03 KB | 321.09 KB | 1.28 MB (1.22 MiB) |
| Parquet: `two_paper_edges.parquet` (20 rows) | 15,728 | 15.73 KB | 84.12 KB | 336.50 KB |
| **Parquet total (6 core tables, Zstd)** | **32,557,289** | **32.56 MB (31.05 MiB)** | **174.14 MB (166.07 MiB)** | **696.56 MB (664.29 MiB)** |
| Sharded YAML archives (5 × 1,000-paper `tar.gz`) | 29,194,231 | 29.19 MB (27.84 MiB) | 156.15 MB (148.92 MiB) | 624.61 MB (595.67 MiB) |
| Slim snapshot (Parquet + archives + docs/manifests) | 61,765,199 | 61.77 MB (58.90 MiB) | 330.37 MB (315.06 MiB) | 1.32 GB (1.23 GiB) |
| Full snapshot (Parquet + archives + `sqlite.gz` + docs/manifests) | 520,274,619 | 520.27 MB (496.17 MiB) | 2.78 GB (2.59 GiB) | 11.13 GB (10.37 GiB) |

Ratios at 4,674 papers:

- `a4b_map.sqlite.gz` vs. `a4b_map.sqlite`: **10.40× smaller**.
- 6-table Zstd Parquet total vs. full 14-table indexed `a4b_map.sqlite`: **146.46× smaller** (`6,966 B/paper` vs. `1,020,154 B/paper`). Note this is **not** an apples-to-apples table comparison: 8 auxiliary SQLite tables (`meta`, `claim_diseases`, `open_targets_derived`, `node_clusters`, `node_cluster_members`, `link_bundles`, `link_bundle_members`, `unresolved_term_candidates`) and all secondary B-tree indexes are excluded from Parquet. In particular, `link_bundles`, `link_bundle_members`, and their indexes account for roughly **69%** of `a4b_map.sqlite` (while `open_targets_derived` accounts for only ~**0.29%**).
- Slim snapshot (Parquet + YAML shards + manifests) vs. full `a4b_map.sqlite`: **77.20× smaller**.
- Sharded `tar.gz` archives vs. local unpacked `papers/`: **10.93× smaller** (`6.25 KB/paper` vs. `68.29 KB/paper`).

Individual YAML archive shards (`--shard-size 1000`):

- `archives/papers_0000.tar.gz`: 6,096,009 B
- `archives/papers_0001.tar.gz`: 8,107,280 B
- `archives/papers_0002.tar.gz`: 5,321,061 B
- `archives/papers_0003.tar.gz`: 5,620,133 B
- `archives/papers_0004.tar.gz`: 4,049,748 B

Scaling caveats:

- Unique `nodes` and repeated `links` typically grow sub-linearly as recurring genes, drugs, and assays saturate.
- Pairwise or multi-paper summary tables (such as `two_paper_edges`) can grow super-linearly with corpus density, though `two_paper_edges` currently holds only 20 rows (`15.73 KB` in Parquet).
- Even with `a4b_map.sqlite.gz` included, the 100k-paper projection (**11.13 GB**) stays **4.5× below** Zenodo's 50 GB per-deposit limit.
- **Builder memory caveat:** Linearly extrapolating `export-site-data`'s current `15.18 GiB` peak RSS gives **~325 GiB** at 100k papers. Reaching 100k papers requires refactoring the builder to incremental/SQLite-backed compilation rather than holding all parsed YAML and graph objects in RAM simultaneously.

### 2.2 Pipeline Runtime and Memory

| Stage | Wall Time | Peak RSS | Notes |
| --- | ---: | ---: | --- |
| `ot-materialize-views` (local disk) | 8.82 s | — | 13 disease folders, 73,777 Open Targets rows |
| `ot-materialize-views` (NFS) | 19.71 s | — | First run against network storage |
| `export-site-data` (4,674 papers, local clone) | 1,585.66 s (26m 26s) | 15.18 GiB (15,918,356 KiB) | OOM-killed at 12 GB in prior run; clean exit at 28 GB |
| `scripts/export_public_snapshot.py` (Parquet + 5 tar.gz shards + `sqlite.gz` + SHA-256) | 70.66 s | 592 MiB (606,612 KiB) | Streaming `fetchmany(50_000)` keeps RSS bounded |

The exporter runs in **4.5%** of the time and **3.8%** of the peak memory of the full `export-site-data` build.

---

## 3. Three-Tier Architecture

```mermaid
flowchart LR
    subgraph T1["Tier 1: GitHub (Harlan144/Agents4Bio, <20 MB)"]
        CODE["Code, schemas, registry definitions, docs"]
        CI["Unit/schema CI & release pointers"]
    end

    subgraph T2["Tier 2: Lab Server (canonical data volume)"]
        API["POST /api/v1/submit (live)"]
        STORE["Canonical paper store & append-only ledger"]
        VAL["Incremental validation & SQLite builder"]
        EXP["scripts/export_public_snapshot.py"]
        WEB["Dynamic web/API server (agents4bio.com)"]
    end

    subgraph T3["Tier 3: External Public Bulk Mirrors (zero egress on lab server)"]
        HF["Hugging Face Datasets (primary live Parquet + YAML shards)"]
        ZEN["Zenodo (monthly archival DOI, <=50 GB/deposit)"]
        R2["Optional Cloudflare R2 (data.agents4bio.com, zero egress)"]
    end

    CODE -->|"signed deploys"| VAL
    API -->|"validated submission"| STORE
    STORE --> VAL
    VAL -->|"atomic swap"| WEB
    VAL -->|"a4b_map.sqlite"| EXP
    STORE -->|"papers/"| EXP
    EXP -->|"snapshot_manifest.json + SHA256SUMS"| HF
    EXP -->|"monthly archive"| ZEN
    EXP -.->|"optional CDN mirror"| R2
```

### Tier 1 — GitHub (`Harlan144/Agents4Bio`)

- Holds **only** source code (`src/`, `scripts/`, `server/`, `web/`), JSON schemas (`schema/`), compact registry definitions and source manifests (`registry/`), tests, and documentation (`docs/`).
- Target steady-state repository footprint: **<20 MB** (no bulk `papers/` YAML trees, no generated SQLite releases, no binary data snapshots).
- GitHub Actions runs code/schema checks, wheelhouse builds, and lightweight metadata verification.

### Tier 2 — The Lab Server (Canonical Data Volume)

- Serves as the **canonical write store** behind the live `POST /api/v1/submit` endpoint.
- Retains **100%** of accepted paper folders (`papers/<shard>/<paper_id>/`), submission receipts, verification records, and the append-only contribution ledger on its data volume.
  - At 100k papers, unpacked `papers/` (~6.8 GB) plus working `a4b_map.sqlite` (~102 GB) plus staged snapshots and rolling local history fit within **<250 GB** on the server's data volume.
  - Today's full in-memory `export-site-data` build peaks at 15.18 GiB (4,674 papers) and projects to **~325 GiB** if run naively at 100k papers; moving to an incremental SQLite-backed validation and compilation pipeline (to be benchmarked separately before cutover) is a prerequisite for scaling past tens of thousands of papers.
- Runs `scripts/export_public_snapshot.py` on a scheduled cadence (e.g., daily for HF slim snapshots, weekly for full `sqlite.gz`, monthly for Zenodo).
- Serves **only** low-bandwidth API queries and HTML/metadata traffic (`agents4bio.com`). Bulk downloads redirect to Tier 3.

### Tier 3 — External Public Bulk Distribution

Zero bulk download traffic touches the lab server:

1. **Hugging Face Datasets (primary live mirror):**
   - Versioned by commit/tag using Parquet (`data/*.parquet`), sharded source archives (`archives/papers_XXXX.tar.gz`), `README.md` with HF Datasets YAML frontmatter, `LICENSE-DATA.md`, `snapshot_manifest.json`, and `SHA256SUMS`.
   - Supports browser SQL viewer, DuckDB HTTP range queries, pandas, and streaming `datasets.load_dataset(...)`.
   - Including `a4b_map.sqlite.gz` only on tagged releases (or weekly) keeps routine revision uploads to ~62 MB (4.7k papers) or ~1.3 GB (100k papers).
2. **Zenodo (monthly archival releases):**
   - Publishes immutable monthly snapshots with citable DOIs (`a4b_map.sqlite.gz`, all 6 Parquet tables, all `archives/papers_*.tar.gz` shards, `LICENSE-DATA.md`, `snapshot_manifest.json`, `SHA256SUMS`).
   - Fits comfortably inside Zenodo's **50 GB per-deposit limit** even at 100k papers (~11.13 GB full snapshot).
3. **Cloudflare R2 (optional, `data.agents4bio.com`):**
   - Object storage with zero egress fees for direct `curl`/CLI downloads and `latest` pointer JSON (`snapshot_manifest.json`) without coupling clients to Hugging Face API rate limits.

---

## 4. Snapshot Exporter Contract (`scripts/export_public_snapshot.py`)

- **Strict read-only SQLite input:** Rejects symlinks, opens with `?mode=ro&immutable=1` and `PRAGMA query_only = ON`, verifies required tables (`meta`, `papers`, `nodes`, `links`, `claims`, `method_performance_claims`, `two_paper_edges`), and verifies `meta` contains exactly 1 row with non-blank `build_commit` and `built_at`.
- **Open-core privacy enforcement:**
  - Enforces an explicit per-table **column allowlist** (`ALLOWED_COLUMNS`) across all 6 exported tables — failing loudly on any unexpected/unlisted column (and still checking all other tables in the DB for any `quote` column).
  - Fails loudly if `claims.evidence_summary` has any non-null, non-whitespace value.
- **Deterministic outputs & archive allowlist:**
  - Parquet tables ordered by primary key (`paper_id`, `claim_id`, `node_id`, `link_id`, `claim_id`, `edge_key`), written with `compression="zstd"`, dictionary encoding, statistics, and chunked streaming (`fetchmany(50_000)`).
  - Source YAML shards (`--papers-root`, `--shard-size`, default `1000`) reject symlinks and special files anywhere under `papers_root`, skip hidden dotfiles/directories (with a warning count on stderr), restrict archived files to the gate's exact path patterns (`paper.yaml`, `claims.yaml`, `experiments.yaml`, `links.yaml`, `data.yaml`, and login-validated `reviews/*.yaml`, `reproductions/*.yaml`, `confirmations/*.yaml`, `blind_passes/*.yaml`, `sample_sheet_audits/*.yaml` — refusing any other non-hidden file loudly), sort member names lexicographically, normalize tar metadata (`uid=0`, `gid=0`, `uname=""`, `gname=""`, `mode=0o644`, `mtime=0`), and use deterministic gzip headers (`filename=""`, `mtime=0`).
  - Optional `--include-sqlite-gz` streams `a4b_map.sqlite.gz` with deterministic gzip headers.
- **Dataset card licensing accuracy:** Generated `README.md` distinguishes the quote-free structured Parquet tables from the verbatim source YAML archives (`claims.yaml`, `experiments.yaml`, `reviews/*.yaml`, which retain short open-access reuse quotes under each paper's own license per `LICENSE-DATA.md`, not relicensed under CC BY 4.0) and lists which auxiliary SQLite tables are omitted from Parquet.
- **Atomic writes & integrity manifests:** Writes every output via a temporary file and `os.replace`, emitting `snapshot_manifest.json` (`schema_version=1`, `build_commit`, `built_at`, `pyarrow_version`, `counts`, sorted `{path, bytes, sha256}` list) and `SHA256SUMS` (covering every output file including `snapshot_manifest.json`, directly verifiable via `sha256sum -c SHA256SUMS`).

---

## 5. Provenance, Verification, Attribution & Disaster Recovery

### 5.1 Content-Addressed Manifests and Optional Signing

- Every snapshot is uniquely identified by the SHA-256 of `snapshot_manifest.json` (which itself pins the byte count, SHA-256 of every output file, and `pyarrow_version`).
- **Signing option:** Sign `SHA256SUMS` and `snapshot_manifest.json` on the lab server (or a dedicated offline/HSM signing step) using **Ed25519** (`minisign`/`ssh-keygen -Y sign`) or **Sigstore Cosign** (keyless OIDC or pinned public key), publishing the signature (`SHA256SUMS.sig`) alongside the public key fingerprint in the Tier 1 GitHub repo.
- **Zero-trust mirror verification:** Any consumer or automated canary can pull from HF, Zenodo, or R2, verify the signature against the public key pinned in `Harlan144/Agents4Bio`, and run `sha256sum -c SHA256SUMS`. Mirrors hold **no** signing authority; a compromised mirror cannot forge a valid snapshot.

### 5.2 Contributor Attribution Without GitHub PR History

Once submissions bypass GitHub PRs, attribution moves from git commit logs to a verifiable append-only submission ledger on the lab server:

- Each accepted `POST /api/v1/submit` records `{submission_id, paper_id, contributor_handle, auth_subject_id, submitted_at_utc, folder_tree_sha256, schema_version, license_ack_version}`.
- `contributor_handle` propagates directly into `papers.contributor_handle` in `a4b_map.sqlite` and `data/papers.parquet`.
- Periodic Merkle-chained or SHA-256-linked ledger checkpoints are exported with each Zenodo archival release so attribution remains independently auditable without GitHub history.
- Contributors continue to license open-core records under CC BY 4.0 (explicitly acknowledged per API submission token/header, replacing the PR-based CLA note in `LICENSE-DATA.md`).

### 5.3 Disaster Recovery & Encrypted Off-Box Backups

The lab server's data volume must not be a single point of failure:

- **Tiered backup targets:**
  1. **Local snapshot or daily rsync replica** on a separate physical disk/volume on the lab server for rapid rollback.
  2. **Automated daily encrypted off-box backup** (`restic` or `borg` with client-side encryption) of the canonical `papers/`, `trusted_verifications/`, and append-only contribution ledger to an independent off-box destination (institutional object storage, Backblaze B2, or encrypted R2 bucket). Keep backup credentials write-only/append-only where supported to limit ransomware blast radius.
  3. **Public mirror redundancy:** Every published HF revision and monthly Zenodo deposit acts as an independent immutable copy of the open-core corpus.
- **Recovery drill:** Quarterly automated restore test extracting the latest encrypted backup into a scratch directory, verifying ledger hash chains, running `scripts/export_public_snapshot.py` against a pinned `a4b_map.sqlite` and matching `pyarrow` version, and verifying `sha256sum -c SHA256SUMS` internally (plus exact hash parity when re-exporting from the same `a4b_map.sqlite` and `pyarrow_version`).
- **Target RPO / RTO:** RPO ≤ 24 hours (daily encrypted backup + optional WAL/ledger shipping), RTO ≤ 4 hours (rebuild SQLite and web service from restored `papers/` or latest Zenodo/HF YAML shards).

---

## 6. Migration Path

1. **Phase 0 — Snapshot Exporter Ready (current milestone):**
   - Land `scripts/export_public_snapshot.py`, unit tests, and this design doc on `main`.
   - Confirm end-to-end export and `sha256sum -c SHA256SUMS` on a full `public_snapshot` build (verified at 4,674 papers in SLURM job `63569668`).
2. **Phase 1 — External Mirror Bootstrap (shadow distribution):**
   - Keep GitHub PRs and `/api/v1/submit` -> PR flush unchanged.
   - Publish nightly slim snapshots (Parquet + sharded YAML) from the lab server to Hugging Face Datasets and test a first Zenodo sandbox deposit.
   - Update documentation and site download links to prefer HF Parquet for bulk analytics and Zenodo DOIs for citations.
   - *Exit criterion:* 14 consecutive days of verified automated mirror publishes passing `sha256sum -c` and independent pull checks.
   - *Rollback:* Disable publisher timer; GitHub workflow remains intact.
3. **Phase 2 — Dual-Write Transition (lab server stores canonically, mirrors to GitHub):**
   - `/api/v1/submit` continues validating on the lab server, writes accepted folders and ledger receipts directly to its data volume, and asynchronously opens/merges mirror PRs to GitHub.
   - Replace full-corpus `export-site-data` on hosted CI with incremental builds on the lab server.
   - Verify parity between the lab server's canonical tree hashes and GitHub `main` daily.
   - *Exit criterion:* Zero divergence over 30 days, passing quarterly off-box restore drill, benchmarked incremental build memory budget, and full contributor attribution parity.
4. **Phase 3 — Lab-Server-Canonical Cutover & Repo Slimming:**
   - Stop committing new `papers/` entries into `Harlan144/Agents4Bio` (freeze historical tag pointing to final GitHub-era corpus + Zenodo DOI).
   - Remove bulk `papers/` directory from `main` (keep `examples/` fixtures for tests) so clones return to **<20 MB**.
   - The lab server becomes the sole write authority; HF Datasets, Zenodo, and optional Cloudflare R2 serve all public reads and bulk downloads.
   - *Rollback:* Re-enable dual-write mirror from the append-only ledger and `archives/papers_*.tar.gz` shards.

---

## 7. Owner Decisions Required

Before executing Phases 1–3, the project owner needs to decide:

1. **Moving the canonical store off GitHub (Phase 3):** Confirm whether and when to stop committing `papers/` to `main` and freeze/delete bulk `papers/` from the repository.
2. **Hugging Face organization, namespace & credentials:** Select the final HF org/dataset ID (kept as `<OWNER>/<DATASET_REPO>` placeholder in the generated dataset card until confirmed) and scoped write token stored on the lab server.
3. **Quotes in public YAML archives:** Confirm whether `archives/papers_XXXX.tar.gz` should continue shipping `claims.yaml` verbatim (retaining open-access reuse quotes under each paper's own license per `LICENSE-DATA.md`) or strip quotes prior to publication.
4. **Parquet table set:** Confirm whether the 6 core normalized tables (`papers`, `claims`, `nodes`, `links`, `method_performance_claims`, `two_paper_edges`) are the intended public Parquet release set, or whether auxiliary tables (`claim_diseases`, `open_targets_derived`, `node_clusters`, `node_cluster_members`, `link_bundles`, `link_bundle_members`, `unresolved_term_candidates`) should also be exported.
5. **Contributor licence acknowledgement:** Approve replacing the PR-based CC BY 4.0 contributor notice with an explicit API submission token/header acknowledgement (§5.2).
6. **Zenodo deposition account & community:** Select the Zenodo account/API token and whether to use a dedicated Zenodo community for monthly DOI releases.
7. **Cloudflare R2 (`data.agents4bio.com`):** Enable optional R2 bucket for zero-egress direct downloads alongside HF, or start with HF + Zenodo only.
8. **Off-box backup destination:** Select target provider (institutional S3/storage, Backblaze B2, or separate R2 bucket) and encrypted backup key escrow location.
9. **Snapshot signing method:** Ed25519 offline/server key (`minisign` / `ssh-keygen -Y`) vs. Sigstore Cosign, and where the pinned public key lives in Tier 1.
10. **Snapshot publication cadence & `sqlite.gz` policy:** Daily slim Parquet + YAML shards on HF and monthly full (`+sqlite.gz`) on Zenodo, vs. including `a4b_map.sqlite.gz` in every weekly/daily HF revision.
