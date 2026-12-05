# KAN-218 Design Note: Scheduled Paper Gate Sweep

**Goal:** Recover open non-draft paper PRs that lack a current `paper_gate.yml` verdict without manual intervention, without allowing unchecked content onto `main`, and without infinite rerun or API-flood loops.

## Scope & Security Model

- Workflow `.github/workflows/paper_gate_sweep.yml` runs on `schedule` (`*/30 * * * *`) + `workflow_dispatch`, gated to `github.repository == 'Harlan144/Agents4Bio' && github.ref == 'refs/heads/main'`.
- Top-level `permissions: {}`; single `sweep` job has `permissions: {pull-requests: read, actions: write}` only; `actions/checkout` SHA-pinned with `persist-credentials: false`; runs `python3 -I scripts/sweep_paper_gate.py`.
- Pull request numbers (`int > 0`) and `head.sha` (`^[0-9a-f]{40}$`) come strictly from the GitHub `/pulls` listing API, never from PR title, body, or branch text. No PR code is ever checked out.

## Decisions on Blocking Findings (Fable Review `0ce885f`)

### B1. Case 2: 403 on merge when fork branch is behind `main` across `.github/workflows/` changes

- **Mechanism:** When a fork branch predates a `.github/workflows/` change on `main`, `GITHUB_TOKEN` in `merge` lacks `workflows` scope and `PUT /pulls/{n}/merge` can fail with HTTP 403 until the branch merges `main`.
- **Options:**
  1. **Sticky instruction (recommended for v1, zero new secrets):** In `run_merge`, catch HTTP 403 on `PUT /pulls/{n}/merge`, emit a distinct reason (`"403 on merge: press Update branch on GitHub to sync with main"`), and leave the sticky comment telling the contributor (or maintainer) to click **Update branch**; the resulting `synchronize` event re-runs the gate cleanly.
  2. **Scoped GitHub App token (`workflows: write`):** Give only the `merge` job (or a separate `update-branch` workflow) a GitHub App installation token to call `PUT /pulls/{n}/update-branch` when behind across `.github/workflows/`. Higher privilege surface; defer unless contributor friction warrants it.
- **Owner ruling (2026-12-05):** Approved **Option 1** (no GitHub App token). `run_merge` catches non-rate-limit HTTP 403, exports `merge_status=behind_main_403`, and `report` posts a distinct sticky naming both `gh pr update-branch <n>` and **Update branch**, noting 403 can also have other causes, with `status: behind_main_403` in the anchored footer. `docs/JOIN.md` instructs contributors to sync their fork with `main` before branching. The sweep treats `status: behind_main_403` on the current SHA as `"waiting on contributor"` (not stale).

### B2. Case 3: Concurrency cancellations (both `gate` and `merge` jobs)

- `paper_gate.yml` uses `concurrency: group: paper-gate-merge, cancel-in-progress: false`, which keeps at most 1 running + 1 pending merge job. Dispatching multiple passing PRs per sweep cancels excess pending merges.
- **Fixes:**
  1. Dispatch `1` per sweep when any `paper_gate.yml` run is active, or `2` when no gate run is active (matches the 1-running + 1-pending `paper-gate-merge` queue; a 20-PR burst recovers at 2–4 PRs/hour with zero self-inflicted cancellations).
  2. In `evaluate_pr`, treat any sticky comment whose reason includes `merge job did not succeed (result=cancelled)` (or `not_checked` / Europe PMC unavailable) as needing a rerun, bounded by the 24-hour caps.
  3. Count only completed runs with `conclusion in {"success", "failure"}` within the last 24 hours toward rerun caps so cancelled runs never burn retry budget and retries reset after 24 hours (stated in the sticky).

### B3. Per-`(pr, sha)` rerun caps, body-hash staleness, and fairness

- **Per-`(pr, sha, body_hash)` and total per-`(pr, sha)` caps (24h window):** `paper_gate.yml` accepts optional informational-only `head_sha` (40-hex) and `body_hash` (12-hex) `workflow_dispatch` inputs for `run-name` (`Paper gate #<pr> <sha> <body_hash>`). `sweep_paper_gate.py` validates both strictly before dispatching; `ci_paper_gate.py check` never acts on `inputs.head_sha` and always reads the real head SHA from the GitHub API. The sweep queries `GET /actions/workflows/paper_gate.yml/runs?event=workflow_dispatch&created=>=<24h>&per_page=100` (paginated up to 5 pages; at 1–2 dispatches per 30 min sweep, 100 runs covers ~2 days) and enforces BOTH `MAX_RERUNS_PER_KEY = 2` per `(pr, sha, body_hash)` and `MAX_RERUNS_PER_SHA = 5` total per `(pr, sha)` across body hashes in the last 24 hours.
- **Body-hash staleness (replaces `pr.updated_at > comment.updated_at`):** Comments and label edits bump `pr.updated_at`, letting a noisy PR reset caps or self-loop on 1 s clock skew. Instead, `ci_paper_gate.py` records `body_sha256[:12]` of the PR description in the anchored final-line sticky footer (`_mode: <mode> · sha: <40hex> · body: <12hex>_`); the sweep re-dispatches on a body change only when the current PR body hash differs (bounded by the total per-`(pr, sha)` cap of 5 in 24h).
- **Fairness & error isolation:**
  - Iterate oldest-updated open PRs first (`sort=updated&direction=asc`) so busy PRs cannot starve older ones.
  - Anchor sticky footer parsing to the final line (`(?:\A|\n)_mode: ([a-z_]+) · sha: ([0-9a-f]{40})(?: · body: ([0-9a-f]{12}))?(?: · status: ([a-z0-9_]+))?_\Z`), and truncate `reasons` in `render_sticky_comment` before appending the footer so the footer is never cut off.
  - Pin `github-actions[bot]` numeric `user.id == 41898282` alongside `type == "Bot"` and `login == "github-actions[bot]"`.
  - Raise `SweepError` on malformed `workflow_runs` payloads; isolate per-PR `SweepError`s into `skipped`/`errors` and exit 1 after finishing remaining PRs; paginate open PRs up to 10 pages (emitting `::warning::` at the page cap).
