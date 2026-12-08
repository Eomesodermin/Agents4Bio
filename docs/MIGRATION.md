# Hosting, Reproduction, and Lab-Server Migration Checklist

This document explains the hosting stages, where each part of Agents for Biology runs, how to reproduce the GitHub, Pages, and Cloudflare Desk setup, and what is required if project maintenance and sampled data re-runs (`KAN-60`, `KAN-61`, `KAN-84`) later move onto a dedicated lab server.

## Hosting Stages

- **Stage 1 (active): GitHub + GitHub Pages + Cloudflare Workers/D1.** Code, schemas, entries, automated checks, static site hosting (`https://agents4bio.com`), and advisory coordination live on GitHub and Cloudflare (`docs/PROJECT_PLAN.md`).
- **Stage 2 (open decision): Dedicated lab server.** Moving ongoing maintenance or adding sampled container re-runs (`KAN-60`, `KAN-61`, `KAN-84`) onto a dedicated lab server remains an unscheduled cutover decision. Neither a shared compute cluster nor a personal computer hosts the live service.

---

## 1. What Runs Where and Trust Boundaries

| Component | Host / Runtime | Code Executed & Permissions |
| --- | --- | --- |
| **Contributor extraction & table runs** (`a4b check-paper`, `a4b ingest-table`, `a4b check-data`, `a4b check-review`, `a4b reproduce-data`) | Contributor machines (fork clones) | Full paper XML checks and authors' table readers run on the contributor's machine. Pull requests submit YAML metadata and cryptographic fingerprints; no full text or raw replicate data enters Git. |
| **Advisory PR CI** (`.github/workflows/ci.yml`) | GitHub Actions (`pull_request`) | Executes PR-checked code (`tests` runs `pip install -e ".[dev]"` and `pytest`; `stage1` runs `pip install -e .`, `a4b check-paper`, and `a4b check-dataset --static-only`; `parse.py` is never executed) strictly **unprivileged** with top-level `permissions: contents: read` only. Never holds write tokens or merge authority. |
| **Trusted paper & data merge gate** (`.github/workflows/paper_gate.yml`, `.github/workflows/paper_gate_sweep.yml`) | GitHub Actions (`pull_request_target`, `issue_comment`, `workflow_dispatch`, `schedule`) | `pull_request_target` and `issue_comment` execute trusted workflow code from the default branch (`main`); `workflow_dispatch` uses the selected ref. `preflight`, `pushbound`, and `gate` run read-only; write-scoped jobs (`paper_gate.yml` `merge` with `contents/pull-requests/actions: write`, `report` with `pull-requests: write`, `queue` with `pull-requests/actions: write`, and `paper_gate_sweep.yml` `sweep` with `actions: write`) never check out PR code (`merge` checks out `main`; `sweep` uses `persist-credentials: false`). |
| **Static site, map/registry releases & Open Targets refresh** (`.github/workflows/pages.yml`, `.github/workflows/registry_index.yml`, `.github/workflows/refresh_ot_slice.yml`, `.github/workflows/health_check.yml`) | GitHub Actions -> GitHub Pages (`https://agents4bio.com`) | Unprivileged `build` jobs install dependencies and build artifacts read-only. Write-scoped jobs (`pages.yml` `publish-map-release` with `contents: write` and `deploy` with `pages/id-token: write`; `registry_index.yml` `publish` with `contents: write`; `refresh_ot_slice.yml` `open-pr` with `contents/pull-requests: write`; `health_check.yml` `health-check` with `issues: write`) never install PR dependencies; jobs that check out code check out only the default branch with `persist-credentials: false` (`deploy` and `publish` download artifacts without checking out code). |
| **Coordination desk** (`desk/worker/`, `desk/schema.sql`, `desk/statements.sql`, `src/a4b/desk_client.py`, `src/a4b/desk_feed.py`) | Cloudflare Workers + D1 (`.github/workflows/desk_deploy.yml`, `.github/workflows/desk_feed.yml`) | Issues advisory, time-limited paper and claim-review leases (`a4b next`, `a4b beat`, `a4b release`). Holds zero write access to the GitHub repository; pull requests remain authoritative, and outages fall back to `a4b find-papers`. `desk_deploy.yml` (`main`, owner-approved `desk-deploy` environment) and `desk_feed.yml` (`main`, `desk-feed` environment) use `contents: read` only (`desk_feed.yml` also reads pull requests). |
| **Dedicated lab server (future / optional)** | Dedicated non-personal lab host (when decided) | Intended host for maintenance tooling and Milestone 3b isolated container re-runs (`KAN-60`, `KAN-61`, `KAN-84`). Unreviewed contributor code must never execute directly on the host OS. |

---

## 2. Reproducing the GitHub, Pages, and Desk Setup (Checklist)

Use this checklist either to rebuild `Harlan144/Agents4Bio` cleanly or to stand up an independent mirror under another GitHub repository and domain.

### Independent Mirror Changes (Skip If Rebuilding `Harlan144/Agents4Bio`)

- [ ] Update hard-coded `github.repository == 'Harlan144/Agents4Bio'` job guards in `.github/workflows/pages.yml` (`build`, `deploy`, `publish-map-release`), `.github/workflows/health_check.yml` (`health-check`), `.github/workflows/refresh_ot_slice.yml` (`build`, `open-pr`), `.github/workflows/paper_gate_sweep.yml` (`sweep`), and `.github/workflows/registry_index.yml` (`build`, `publish`) — otherwise those jobs skip silently on another repository.
- [ ] Replace hard-coded `https://agents4bio.com` URLs in `.github/workflows/pages.yml` (`web/build.py --site-url`), `.github/workflows/health_check.yml` (`web/build.py` and `check_site_health.py --site-url`), and `desk/worker/wrangler.toml` (`SITE_ORIGIN`), plus `GITHUB_REPO` in `desk/worker/wrangler.toml`.
- [ ] Update `.github/CODEOWNERS` and the `Harlan144/Agents4Bio` repository defaults in `src/a4b/` (`cli.py`, `map_sqlite.py`, `paper_search.py`, `registry_release.py`, `site.py`) if local CLI commands on a mirror should default to the mirror's releases and upstream repository.

### Repository, Identity, Branch Protection, and Pages

1. **Identity and licences:** Configure Git commits with a GitHub noreply email rather than a personal address, keep MIT (`LICENSE`) for code and CC BY 4.0 (`LICENSE-DATA.md`) for open-core map data, and keep `CONTRIBUTING.md` and `SECURITY.md` accurate.
2. **Pre-push hygiene:** Run the path-leak scanner before public pushes and keep `scripts/check_path_leaks.py` enforced in CI:
   ```bash
   python -I scripts/check_path_leaks.py --git --fail-on-unlisted-skips
   ```
3. **Branch protection (`protect main` ruleset) and Actions settings:**
   - Require pull requests before merging, block force-pushes, and block branch deletion. Avoid requiring human approvals or external status checks on `main` that would block `.github/workflows/paper_gate.yml` from squash-merging passing paper PRs.
   - Allow trusted `paper_gate.yml` runs (reading checked-out `main` code) to squash-merge passing paper, Stage-1 `data.yaml`, and second-agent review/reproduction PRs.
   - Enable **"Allow GitHub Actions to create and approve pull requests"** in repository Actions settings so `.github/workflows/refresh_ot_slice.yml` (`open-pr`) can open and update weekly Open Targets refresh pull requests with `GITHUB_TOKEN`.
   - Set fork pull-request workflow approval policy intentionally (unprivileged `ci.yml` vs. trusted `paper_gate.yml` push/comment preflight).
4. **GitHub Pages and custom domain:** Set Pages build source to **GitHub Actions** (served by `.github/workflows/pages.yml`). Configure the custom domain in GitHub Pages repository settings and DNS (no `CNAME` file is committed). Note that `SITE_ORIGIN` in `desk/worker/wrangler.toml` controls only the Desk Worker's CORS header (`desk/worker/src/index.js`), not Pages DNS/domain routing.

### Cloudflare Desk Token, Environments, Worker, and D1 (in order; see `desk/worker/README.md`)

5. **Create a scoped Cloudflare API token first:** In Cloudflare, create an account-owned token scoped strictly to `Specified Workers` (`a4b-desk`) plus `D1 Edit`, and note the Cloudflare account ID. Paste the token and account ID nowhere except GitHub's environment form in step 7.
6. **Provision D1 and update `desk/worker/wrangler.toml`:** Sign in to Cloudflare on the workstation (`npx --no-install wrangler login`) before creating the D1 database:
   ```bash
   cd desk/worker
   npm ci --ignore-scripts
   npx --no-install wrangler d1 create a4b-desk
   ```
   Put the returned `database_id` plus `GITHUB_REPO` and `SITE_ORIGIN` into `desk/worker/wrangler.toml` (leaving zero `REPLACE` placeholders) and merge by reviewed pull request.
7. **Create GitHub Environments (never store deployment tokens as repository-wide secrets):**
   - `desk-deploy`: deployment branches limited to `main`, owner as required reviewer, secrets `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID` from step 5.
   - `desk-feed`: deployment branches limited to `main` (no manual reviewer so schedules run), secret `DESK_FEED_SECRET` (random 32+ bytes, never printed to logs or committed), leaving variable `DESK_ORIGIN` empty for now.
8. **Deploy the Worker and apply D1 migrations:** Run `.github/workflows/desk_deploy.yml` (`Deploy desk`) from `main` and approve it in `desk-deploy`. It runs `npm test`, applies D1 migrations, and deploys the Worker.
9. **Set Worker secrets directly via Wrangler prompts:**
   ```bash
   cd desk/worker
   npx --no-install wrangler secret put CHALLENGE_SECRET   # random 32+ bytes
   npx --no-install wrangler secret put GITHUB_READ_TOKEN  # fine-grained, public read only
   npx --no-install wrangler secret put FEED_SECRET        # exact match to DESK_FEED_SECRET
   ```
10. **Verify and wire the feed:**
    - Check `<workers.dev-origin>/v1/stats` and confirm `read_token_ok` becomes `true` after the 10-minute cron fires.
    - Optional local dry run: `PYTHONPATH=src python -m a4b.desk_feed --dry-run`.
    - Set the `desk-feed` environment variable `DESK_ORIGIN` to the `workers.dev` HTTPS origin (`https://...`, no trailing path) and run `.github/workflows/desk_feed.yml` (`Feed desk`) once manually.
    - In a separate reviewed change, verify or update `DESK_ORIGIN` in `src/a4b/desk_client.py`.

### Verification Checklist

- [ ] Full Python suite passes (`PYTHONPATH=src python -m pytest tests -q`).
- [ ] Desk Worker suite passes (`cd desk/worker && npm test`).
- [ ] `python -I scripts/check_path_leaks.py --git --fail-on-unlisted-skips` exits 0.
- [ ] `.github/workflows/pages.yml` deploys cleanly and serves built HTML + `a4b_map.sqlite` release.
- [ ] `.github/workflows/health_check.yml` passes against the live site.
- [ ] `<workers.dev-origin>/v1/stats` returns `200 OK` with `read_token_ok: true`, and shows populated queue counts after the next hourly count refresh.
- [ ] A sample pull request touching one folder under `papers/` is evaluated cleanly by `.github/workflows/paper_gate.yml`.

---

## 3. Dedicated Lab Server Setup and Cutover Checklist (Conditional on Cutover Decision)

Use this checklist **if and when** the project decides to move maintenance tooling and Milestone 3b sampled re-runs onto a dedicated lab server. One-off heavy compute jobs can still clone clean checkouts on an institutional cluster when needed.

### Machine and Account Preparation

- [ ] Provision a dedicated non-personal OS account for project operations (no personal email, personal SSH keys, browser profiles, or unrelated credentials).
- [ ] Disable sleep/hibernation and enable automatic restart after power loss.
- [ ] Install pinned base tools: Git, Python 3.13 (conda, uv, or venv), Node 22 (`desk/worker` tests and Wrangler), and a rootless container runtime reserved for Milestone 3b sampled re-runs.

### Credentials and Trust Hygiene

- [ ] Generate fresh SSH deploy keys for both the private development repository and the public snapshot repository on the new host; revoke old host keys only after cutover completes.
- [ ] Generate fresh, minimally scoped API tokens (issue tracker, GitHub read/repo tokens) directly on the new host rather than copying credential stores.
- [ ] Keep operational tokens and secrets outside any repository checkout.

### Clone Fresh vs. Transfer vs. Rebuild

- **Clone fresh:** Private and public Git repositories (`git clone --filter=blob:none ...`), then create a fresh editable environment (`pip install -e ".[datasets]"`).
- **Transfer with checksum verification (`rsync -c`):**
  - Unversioned operational notes, review logs, and design records (audit for secrets or private names, then place under private Git version control).
  - Pinned registry source downloads if offline rebuilds or reproducibility checks are needed.
  - Pre-publication pilot/benchmark folders that hold paper-derived files (kept strictly off GitHub and backed up privately).
- **Do not copy (rebuild or recreate on demand):**
  - Ephemeral feature worktrees (push active branches before cutover and re-create only active worktrees).
  - Prebuilt SQLite index caches (`registry/build/registry_v1.sqlite` — rebuild locally, fetch with `a4b fetch-registry-index`, or set `A4B_REGISTRY_INDEX`).
  - Rendered static site preview directories.

### Acceptance Test and Quiet Cutover

1. On the same commit, run the full `pytest` suite (`PYTHONPATH=src python -m pytest tests -q`) and `desk/worker` (`npm test`) on the new host and verify identical pass counts.
2. Freeze merges and active reviews briefly before cutover, record a final handoff state note, and restart automation on the new host from that commit.
3. Cap concurrent full test runs on the host so memory-heavy suites do not starve one another.
4. Keep the previous host read-only during a soak period and keep an encrypted off-machine backup (such as an external disk) for unversioned private data and benchmark sets.

---

## 4. Open Questions for the Lab Server (Before Milestone 3b Sampled Re-Runs)

Before turning on central sampled re-runs (`KAN-60`, `KAN-61`, `KAN-84`) or hosting submitted workloads on a lab server, confirm these operational answers with the server's owners:

1. **Container runtime and isolation:** Which rootless container runtime is supported, and can every sampled run execute with `--network=none`, a read-only root filesystem, dropped capabilities, and strict CPU/RAM/disk/wall-time quotas?
2. **Storage paths and scratch bounds:** Where do pinned public dataset caches live, what per-job scratch quota applies, and what retention/cleanup schedule removes unpacked downloads?
3. **Private backup and audit retention:** What encrypted off-machine backup target protects hidden gold benchmarks (`KAN-79`, `KAN-90`) and review/audit logs if the local disk fails?
4. **Network and firewall posture:** Does the server operate purely via outbound polling (fetching approved GitHub commits/mirrors and posting results), or must it expose any authenticated endpoint?
5. **Scheduling and concurrency:** How many simultaneous container re-runs and test suites may run concurrently without interfering with lab workloads sharing the host?
