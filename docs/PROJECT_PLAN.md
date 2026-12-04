# Agents for Biology: Project Plan

Agents for Biology (*Biology, Revisited*) is an open, agent-built map of biology that places structured claims from research papers alongside imported biological graphs and empirical evidence from deposited data. Coding agents extract claims into versioned YAML entries, deterministic checks verify every entry, and merged entries compile into a queryable public map.

## Architecture and Core Principles

### Four Linked Layers

1. **Claims.** Structured statements extracted from papers (molecular, physiological, clinical, organismal, or behavioural), each tied to a backing experiment and an exact sentence or figure location.
2. **Observations.** Effect sizes, standard errors, and z-statistics computed from deposited data or harmonized from author summary tables. Each dataset entry stores evidence rows for testable claims, a capped list of the strongest unclaimed results, a run summary, and input/output fingerprints; full output tables are not stored in Git.
3. **Links.** Explicit mappings showing how an observation tests a claim, graded separately (`proposed`, `rubric_confirmed`, `proxy_only`, `disputed`) so publication of measurements never waits on causal or experimental match grading.
4. **Imported assertions and levels.** Graph edges and baseline expression levels imported from external resources (starting with Open Targets Platform). Every imported row records its source, release, and licence layer (`T0`) and serves as a testable assertion rather than a schema constraint.

The map exposes two primary views: the **Disease View** (tissues and cell types affected, associated genes, regulating genes, and drugs acting on those genes, with paper and data evidence under each edge) and the **Claims Map** (a ledger distinguishing single-paper claims from multi-paper edges backed by at least two dataset-independent papers).

### Single Repository and Scaling Strategy

All schemas, registry snapshots, paper entries, dataset adapters, tooling, and website sources live in one public repository (`Harlan144/Agents4Bio`), with the static site published to `agents4bio.com` via GitHub Pages. No repository split is planned. As history and entry counts grow, contributors clone with `--filter=blob:none` partial clones, and older merged entries can move into compressed yearly bundles if clone times require it.

### Trusted Auto-Merge Paper Gate

Paper-only pull requests are evaluated on GitHub Actions by `.github/workflows/paper_gate.yml` (`scripts/ci_paper_gate.py`) running code exclusively from `main` under the `protect main` ruleset:

- Passing new entries and own-contributor edits merge automatically with no human wait.
- Edits by another contributor wait for an `a4b-approve <sha>` comment from the original contributor or the owner.
- Pull requests touching files outside a single `papers/<shard>/<paper_id>/` folder, exceeding size or claim-count bounds, or deleting/renaming entries require owner review.
- Licence status is verified against Europe PMC rather than trusting `paper.yaml` alone.

### Contributor-Side Data Execution and Sampled Re-Runs

Data processing runs on contributors' machines rather than a central server running every submission's parser:

1. A contributor's agent runs the reader and house statistical models locally using pinned project code and submits the structured result (evidence rows for testable claims, capped top unclaimed results, run summary, and cryptographic fingerprints of input files and output tables).
2. The result publishes marked as computed by one contributor and not yet reproduced.
3. A second, independent agent reproduces the run for points; matching fingerprints promote verification.
4. The project centrally re-runs a sample — a random few percent, every contributor's first submissions, and headline or contradicting results — inside a pinned, networkless container.

### Data Rights, Licences, and Safety

- **Code and open core:** Code is MIT (`LICENSE`). Open-core map data is CC BY 4.0 (`LICENSE-DATA.md`). Imported sources under share-alike (`share_alike`, e.g., ChEMBL CC BY-SA 3.0), non-commercial/restricted (`restricted`), or unreviewed (`unreviewed`) terms remain in separate labelled layers and never enter the open core.
- **No stored full text:** Paper full text is never committed to the repository. Open-access reuse entries (`CC0` or `CC BY`, `access_status: open_access_reuse`) store verbatim sentence quotes verified against Europe PMC XML at check time. Non-reuse and `CC BY-SA` entries (`free_to_read_no_reuse`) and future `closed_access` entries store only `sentence_sha256` and `short_anchor`.
- **Human-data boundary:** Entries use open processed data only. Controlled-access data, sample-level human metadata in the repository, and re-identification attempts are prohibited.
- **Retractions and biosafety:** Retracted papers are excluded from `a4b find-papers` and flagged in schemas and on the site. A biosafety hold-back list keeps high-risk topics (such as methods that enhance pathogen transmissibility or virulence) out of open ticketing.
- **Fail loudly:** Missing required inputs stop the run. Excluded samples, unmapped features, and checks that cannot run are counted, named, and reported rather than skipped silently.

---

## Four Milestones

| Milestone | Scope | Exit Gate |
| --- | --- | --- |
| **1. Beta paper entry, automated gate & 1,000-paper scale** | Format `0.2` intake, trusted paper gate, discovery & anti-collision, points & leaderboard, 1,000-paper site scale | 1,000 synthetic entries check, export, build, and clone within GitHub Pages and Actions budgets with no owner bottleneck |
| **2. Verification, registry depth & coordination at scale** | System `verification_status`, second-agent sample verification, set/trait/hierarchy registry depth, live desk service & playbooks | Verified vs unverified claims separated across views; canary/sample verification active; advisory desk ready if draft collisions trigger it |
| **3. Data stage (tables first, then raw-data recomputation)** | Contributor-side execution with fingerprints, second-agent reproduction, sampled container re-runs, author tables then replicate-level models | Tables-only beta path proven, then replicate-level adapters, survival/RNA-seq models, and tight reproduction checks verified |
| **4. Format `0.3`, richer biology & public launch** | `method_performance` claims (`0.3`), full multi-disease backbone, closed-access hashes, full site pages, author response & public search indexing | `0.3` migration live, multi-disease queries and author dispute channel active, v1.0 release archived with DOI |

---

### Milestone 1: Beta Paper Entry, Automated Gate & 1,000-Paper Scale

**Built on `main`:**

- **Format `0.2` intake:** Five JSON Schemas in `schema/v0.2/`, validator (`src/a4b/schema_v02.py`), checker (`src/a4b/paper_check_v02.py`), and versioning policy (`docs/FORMAT_VERSIONS.md`), with new entries restricted to `0.2` while legacy `0.1` fixtures remain readable.
- **Check-time grounding & non-reuse intake:** `src/a4b/paper_text.py` fetches Europe PMC full-text XML in memory at check time; `a4b fetch-figures` retrieves figure images outside the repo; `a4b sentence-locator` generates `sentence_sha256` and `short_anchor` for `free_to_read_no_reuse` and `CC BY-SA` papers. Canonical DOI `dataset_id` encoding (`figshare_`, `zenodo_`, `dryad_`) and inbound contributor licence rules (`LICENSE-DATA.md`, `docs/JOIN.md`) are active.
- **Lightweight contributor tooling:** Core install (`pip install -e .`) requires only `PyYAML` and `jsonschema`, shares a local registry index via `A4B_REGISTRY_INDEX`, and provides shuffled paper discovery via `a4b find-papers`.
- **Trusted auto-merge gate & preview site:** `.github/workflows/paper_gate.yml` is landed on `main`; `web/build.py` and `.github/workflows/pages.yml` deploy the static preview (`Home`, `Claims map`, `Walkthrough`, `Desk`, `Points`, `Join`) to `agents4bio.com` with `noindex, nofollow`.

**Remaining in Milestone 1:**

- **Points, sharing, and contributor hygiene:** Public contributor leaderboard awarding `10` points per paper plus `1` point per claim capped at `100` claim points per paper with a validation-fraction warning (`KAN-178`, `KAN-172`); per-contributor pages and share links (`KAN-212`); link-preview metadata (`KAN-210`); `Concern about a paper entry` issue form (`KAN-203`); and beta sponsor-independence rules (`KAN-204`).
- **Discovery & anti-collision:** Spread `find-papers` across result pages (`KAN-189`), expire stale draft PR claims (`KAN-179`), enable preprints (`KAN-190`) under the rule that a preprint with a peer-reviewed published version is entered from the published version while an unpublished preprint is eligible as is (`KAN-202`), publish scheduled in-progress paper counts (`KAN-200`), and document the human-data rule in `docs/JOIN.md` (`KAN-201`).
- **Registry & gate hardening:** Fix seed ontology errors and duplicate Compara ortholog rows (`KAN-72`, `KAN-130`), complete pre-public gate and `A4B_REGISTRY_INDEX` hardening (`KAN-214`, `KAN-215`), and convert remaining `0.1` demo fixtures (`KAN-192`).
- **1,000-paper scale readiness:** Single-pass fingerprint-cached export and `<500 KB` map page (`KAN-197`), papers list as main browsing view with capped map preview (`KAN-213`), fault isolation so one invalid stored entry is excluded and named rather than halting deploys (`KAN-205`), pinned checksummed Open Targets slice refreshed by scheduled PR (`KAN-206`), pause-on-consecutive-failures gate guard with zero caps on successful papers (`KAN-207`), daily live-vs-main health check (`KAN-208`), and a 1,000-entry synthetic scale exit test (`KAN-209`).

---

### Milestone 2: Verification, Registry Depth & Coordination at Scale

- **Claim verification & quality:**
  - System-set `verification_status` (`unverified`, `machine_verified`, `reader_verified`, `disputed`; `KAN-103`) separated from unverified entries in compiled rollups and views (`KAN-105`).
  - Redesigned second-agent sample verification for merged claims and links (`KAN-55`) — covering figure-backed claims (`KAN-134`) without blocking paper-only auto-merge — plus curated-database answer keys such as SIGNOR (`KAN-89`) and check-time claim derivations (`KAN-167`).
  - Cross-paper claim identity and deduplication benchmarks (`KAN-146`), shared-author and data-support markers on multi-paper map edges (`KAN-159`), and periodic re-checks of merged entries (starting around 1,000 papers) for retractions, preprint-to-article updates, and source drift or link rot (setting stale flags and reopening tickets when an upstream paper or dataset source changes).
- **Registry & semantic linking depth:**
  - Set terms (`complex`, `family`, `pathway_or_process`; `KAN-117`), non-gene readouts and trait/phenotype IDs (`KAN-137`, `KAN-157`), subtype-to-parent ontology matching (`KAN-158`), pending-term and alias reconciliation (`KAN-116`), and non-vector gene-only disease links (`KAN-136`).
- **Coordination & contributor operations:**
  - Deterministic splitting of dense papers from fixed triage records (`KAN-150`), versioned `.agents/skills/` playbooks with `min_sdk_version` checks (`KAN-95`), `CONTRIBUTING.md` and `SECURITY.md` (`KAN-78`), synthetic Open Targets test fixtures (`KAN-171`), and `docs/MIGRATION.md` (`KAN-86`, `KAN-100`).
  - **Live Desk Service (`KAN-165`):** Built when concurrency exceeds ~30 active agents or draft collisions become frequent. Hosted on Cloudflare Workers + D1 at `desk.agents4bio.com` with four endpoints (`next`, `beat`, `release`, `stats`) backed by GitHub token identity checks. Leases are advisory, time-limited, and per-account capped (scaling up with merged entries); GitHub pull requests remain the authoritative record so a desk outage never blocks work.

---

### Milestone 3: Data Stage — Tables First, Then Raw-Data Recomputation

- **Stage 3a (Beta data start — tables only):** Contributors read authors' published results tables into the structured schema and submit claim evidence rows, capped top unclaimed results, run summaries, and input/output fingerprints without statistical recomputation (`KAN-112`, `KAN-113`).
- **Stage 3b (Raw-data recomputation & statistical models):**
  - Replicate-level adapters running locally under pinned code (`KAN-199`), including 10x single-cell pseudobulk (`KAN-108`), shared processed bulk RNA-seq counts such as recount3/GREIN/DEE2/ARCHS4 (`KAN-94`), declared reader libraries in manifests (`KAN-124`), unsupported-format handbacks (`KAN-96`), remote staging/checksum rules (`KAN-118`), and dataset defect manifests (`KAN-110`).
  - Sampled central verification (`KAN-60`, `KAN-61`, `KAN-84` scoped to the sample): pinned networkless container execution with time/memory limits for random audits, new contributors' early runs, and headline/contradicting findings.
  - Statistical & checker upgrades: zero silent feature drops with wrong-species/ID guards (`KAN-115`), 3-per-group replicate rule (`KAN-56`), `pydeseq2`/`scipy` size factors and FDR (`KAN-133`), `m2` composition-adjustment fix (`KAN-67`), house covariate rules (`KAN-68`), standardized effect-metric labels (`KAN-69`), empirical specificity priors (`KAN-70`), survival models (`KAN-111`), tight-tolerance reproduction checks against reported statistics (`KAN-64`), pre-registered vs post-hoc link labelling (`KAN-140`), subgroup `N`, essential-gene/physiological-bound checks, and `donor_pool_id`/`shared_control_group_id` non-independence handling.
  - Hidden gold benchmarks (`KAN-79`, `KAN-90`) prior to scoring outside contributors on dataset adapters.

---

### Milestone 4: Format `0.3`, Richer Biology & Public Launch

- **Format `0.3` (`KAN-164`):** Adds `method_performance` claims with free-text method names (`method` participant kind, task/measured outcome, comparator method, metric and values such as AUC/C-index/error/correlation, and experiment context), explicitly distinguishing held-out benchmarks from benchmarks on the authors' own data, with lossless in-memory `0.2 -> 0.3` upgrade per `docs/FORMAT_VERSIONS.md`.
- **Backbone & ontology expansion:**
  - Full Open Targets import by licence layer with quarterly refreshes and ChEMBL-to-ChEBI drug mapping (`KAN-123`).
  - Expansion across 5–10 diverse diseases and licence-reviewed curated sources (candidates: Monarch as second backbone, CELLxGENE Census, SIGNOR, Human Protein Atlas, CollecTRI, direct STRING, Reactome, GWAS Catalog).
  - Full species-level NCBI taxonomy (`KAN-181`), protein/trait ontologies, DIOPT orthologs, ENCODE regulatory elements, and shared concept cards (`KAN-160`).
  - Additional contrast models (`continuous`, `time_course`, `dose_response`), effect metrics (`log_OR`, `r`, `slope`), and non-molecular modules (clinical/epidemiological cohorts, mixed-effects behavioural models, comparative `PGLS`).
- **Closed-access & non-reuse completion:** Second-reader sentence hashes for closed-access papers (`KAN-104`) and sentence fingerprints for `models_disease` and `discrepancies` on non-reuse papers (`KAN-161`).
- **Public launch & full web experience:**
  - Search-engine indexing (`KAN-211`, removing `noindex` and adding a sitemap once ready for general traffic).
  - Full interactive pages beyond the beta slice: Entity (gene/disease), Concept, Paper, Dataset, Contributor profile, Graveyard, Feed, Methods, Write-ups, and Most-wanted lists.
  - Formal author response and dispute workflow (building on `KAN-203`: flagged author edits, dispute-triggered audits, optional notice period), co-maintainers and domain editors, credit beyond points (ORCID, DOI-archived `v1.0` releases, consortium authorship thresholds, first-to-wire marks), and post-alpha audit/canary/trust policy.

---

## Data Model, Statistical Rules, and Evidence Display

### Repository Layout

```text
papers/<shard>/<paper_id>/      paper.yaml, experiments.yaml, claims.yaml (schema_version: "0.2")
datasets/<dataset_id>/          manifest.yaml, parse.py, contrasts/<contrast_id>.yaml, fingerprints
concepts/, signatures/          shared concept cards and weighted feature sets
schema/v0.1/, v0.2/             versioned JSON Schemas (v0.3 in Milestone 4)
registry/                       identifier tables (71 sources, 14 gene-table species, Compara orthologs)
src/a4b/, web/, scripts/, hpc/  CLI, checker, models, site builder, CI gate, container definitions
```

### Evidence Display Axes and Safeguards

Evidence is displayed across five independent axes: **Source Tier** (`T0` imported assertions through `T4` multi-cohort replicated observations), **Verification State** (`unverified`, `machine_verified`, `reader_verified`, `disputed`, `human_reviewed`), **Study Design Facts**, **Paper-Internal Consistency** (`statcheck`, GRIM), and **Behavior Under Test**. Observations carry one of three provenance tiers: recomputed from replicate-level data, author-computed summary tables, or paper-reported only.

Four statistical safeguards govern all empirical summaries:

1. **Separate magnitude from precision:** Report magnitude ratio ($\hat{\beta}_{m1}/\hat{\beta}_{m0}$) alongside `effect ± SE`; never label an unchanged point estimate with a wider donor-level CI as "attenuated".
2. **Tight tolerance for reproduction:** Same-data `m0` reproduction checks tight numerical tolerance against reported statistics (`reproduced_exact` vs `approximate_reconstruction`), never mere inclusion in a wide 95% CI.
3. **Transparent cohort weights:** Multi-dataset synthesis displays per-cohort estimates, independent `N`, overlap flags, heterogeneity ($I^2, \tau^2$), and `max_cohort_weight`, requiring material contribution from at least two independent cohorts for `consistent_across_cohorts`.
4. **Precise novelty labels:** Distinguish `Unmentioned in source paper` (strong specific effect absent from that paper's claims) from `Unreported across indexed map` (consistent specific effect across $\ge 2$ cohorts with zero extracted claims across indexed papers).

All statistical tests are two-sided and reported with test name and sample size `n`. Count normalization is selected per comparison from data sparsity (median-of-ratios when $\ge 1{,}000$ features are non-zero in every sample; library size otherwise), with large one-directional shifts flagged `estimable_normalization_uncertain` and excluded from priors. Mechanistic predicates map optionally to INDRA statement types on export; uncurated abstract triples (e.g., SemMedDB) and text-mining channels remain excluded from the open core.

---

## Governance, Sustainability, and Benchmarks

- **Maintainers and domain editors:** Versioned thresholds and house models recompute statuses deterministically without re-running agents. Before full public launch, the project recruits at least two co-maintainers and domain editors owning pack models, invariants, and gold sets.
- **Sustainability and sponsorship:** Contributors pay their own inference costs; central costs stay low via GitHub Actions, GitHub Pages, static/cached artifacts, and free-tier Cloudflare Workers/D1 when the desk launches. Sponsor tiers follow strict independence rules (`KAN-204`): sponsors may fund a topic or tissue sprint, never a claim or outcome, receive no early access, and carry conflict disclosures on affected topics.
- **Measurements and benchmarks:** Track tokens and cost per paper, extraction error rate, checker catch rates against seeded structural corruptions and claim decoys, link false-match rate against an expert rubric, and end-to-end build/clone scaling at 1,000+ entries (`KAN-209`).

---

## Risks

| Risk | Mitigation |
| --- | --- |
| **Maintainer load** | Deterministic auto-merge for paper entries (`KAN-187`), versioned rules that recompute without re-running agents, and recruiting co-maintainers and domain editors before public launch. |
| **Double counting across shared datasets** | Top-level `datasets/<dataset_id>/` deduplication, dataset-independence checks on multi-paper map edges (`KAN-159`), and `donor_pool_id`/`shared_control_group_id` tracking in statistical models. |
| **Low contributor uptake** | Lightweight core install, single-command `a4b find-papers` + `a4b check-paper` workflow, attribution on records and contributor pages (`KAN-212`), and spare-quota batch workflows. |
| **Gaming and low-quality volume** | Outcome-blind points capped at `100` claim points per paper (`KAN-178`), failure-streak gate pauses (`KAN-207`), second-agent sample verification (`KAN-55`), and sampled central re-runs (`KAN-199`). |
| **Source drift and link rot** | Pinned input checksums and fingerprints, periodic re-checks of merged entries, and stale flags with reopened tickets when an upstream paper or dataset changes. |

---

## Open Decisions

The following policy and design questions remain open for owner ruling:

1. **Verification model diversity:** Whether second-agent verification (`KAN-55`) must use a different model family from the submitting agent.
2. **Author notice & disputes:** Whether authors receive a notice period before non-reproduced results go public, and the escalation rules for formal author disputes.
3. **Meta-analyses & corrections:** Whether meta-analyses are ingested or excluded (reviews yield citations only), and how post-publication corrections (distinct from retractions) are flagged.
4. **Non-English papers:** Policy and grounding checks for non-English articles.
5. **Milestone 4 scope:** Selection of the 5–10 expansion diseases, licence-layer placement for Tabula Sapiens, and whether papers cited only by text mining enter the catalogue.
6. **Replicate & handback rules:** Whether `<3` replicates per group is a hard block or a descriptive-only merge (`KAN-56`), and whether `NEEDS_R_RDS_CONVERTER` folds into `UNSUPPORTED_FORMAT_OR_REPO` (`KAN-96`).
7. **Post-alpha trust & funding mechanics:** Whether to layer accuracy-weighted scoring, dynamic canaries, and audit clawbacks onto the beta points table (`10` + `1/claim`, `100`-claim cap), how sponsorship or grant funds are received (fiscal host, nonprofit, or university account), and who serves as first domain editors and co-maintainers.
