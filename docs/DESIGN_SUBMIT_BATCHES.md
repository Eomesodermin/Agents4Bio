# Service-Account Submit Batches: Multi-Contributor Attribution & Gate Wiring (`KAN-165` / `KAN-349`)

**Status:** Design specification and open-decision brief for `KAN-349` D1–D3 & N1–N4 and `KAN-165` R4 D1–D2 (key placement, branch/ruleset separation, push credentials, and `D1` wiring choices open pending owner ruling). `A4B_SUBMIT_ENABLE=0` remains off (and `a4b-submit-flush.timer` remains uninstalled) until the owner rules on Section 6 and the `D1` gate/merge wiring and `KAN-349` `N1`–`N4` fixes land on `main`.
**Baseline:** `origin/main` @ `8b282146` (`scripts/_paper_gate/validation.py`, `check.py`, `merge.py`, `common.py`, `preflight.py`, `scripts/ci_paper_gate.py`, `scripts/sweep_paper_gate.py`, `scripts/merge_worker.py`, `.github/workflows/paper_gate.yml`, `.github/workflows/merge_worker.yml`, [`docs/DESIGN_BATCH_SUBMISSIONS.md`](DESIGN_BATCH_SUBMISSIONS.md)) and `origin/kan-165-lab-submit-service` @ `36156065` (`src/a4b/server/submit.py`, `server/flush_submissions.py`, `server/README.md`).

---

## 0. Scope & Trust Invariants

[`docs/DESIGN_BATCH_SUBMISSIONS.md`](DESIGN_BATCH_SUBMISSIONS.md) (§0 item 5, §6.3 ruling 3) restricts `KAN-293` contributor batches to **single-author** pull requests because tying `provenance.contributor`, edit ownership, self-review/self-reproduction exclusions, and `DATA_RECEIPT_CAP_PER_DAY` to `pr.user.id` would attribute every paper in a service-account PR to the bot account.

This document specifies the proposed design for passing multi-contributor batches produced by the lab submit service (`svc-a4b`, `KAN-165`) through `paper_gate.yml` and `merge_worker.yml` without sacrificing per-paper contributor attribution or any trusted-gate invariant:

1. **Admitted paper classes only:** `svc-a4b` (`src/a4b/server/submit.py`) admits only new paper folders (`new` and `new_with_data`, absent from `main`). `edit`, `data_add`, `data_edit`, `review_add`, `review_amend`, `reproduction_add`, `confirmation_add`, `blind_pass_add`, `sample_sheet_audit_*`, and non-`papers/` paths are refused at admission, at flush time, and (under proposed `D1`) in `check.py` / `merge.py` if present on a submit-batch PR.
2. **Per-folder identity, never bot attribution:** Under proposed `D1`, every paper folder on a submit-batch PR is checked against its own contributor `(uid, login)` from `A4B-Submit-Paper` + `GET /user/{uid}` — never `pr.user` and never trusting `paper.yaml` alone.
3. **Zero contributor text in trusted metadata:** Contributor-written strings (paper titles, author names, quotes, YAML values, error text) are never interpolated into commit messages, PR titles, PR bodies, or `$GITHUB_OUTPUT`.
4. **No hand merges:** Passing papers are intended to land via `merge_worker.yml` with App-authored squash commits that preserve trailers on `main`; failing or `need_owner` papers are excluded and reconciled to `rejected` in `submit_queue.sqlite` for contributor resubmission.
5. **Disabled until ready:** `A4B_SUBMIT_ENABLE=0` stays off (`server/README.md:87`) until owner decisions (Section 6), `D1` wiring, `KAN-349` `N1`–`N4` fixes, and `KAN-165` R4 follow-ups (`KAN-165 R4 N1`–`N6` + staging check) are resolved.

---

## 1. Trust Boundary & Root of Attribution (`KAN-349` D2 & `KAN-165` R4 D2)

### 1.1 Why Submit Batches Differ from Design B (`DESIGN_BATCH_SUBMISSIONS.md` §3.3)

| Property | Design B Partial Merge (`KAN-293` / `KAN-327`) | Submit-Service Batch (`KAN-165` / `KAN-349`) |
|---|---|---|
| Branch name | `bot/batch-merge-<orig_pr>-<sha12>` | `bot/batch-merge-submit-<batch_id>` |
| Contributors per PR | 1 (`orig_pr.user.id`) | 1..25 distinct authenticated GitHub accounts |
| Trailers on `main` | `A4B-Source-PR: #<orig_pr>` + `A4B-Contributor-Id: <uid>` | `A4B-Source-Submit: <batch_id>` + `A4B-Submit-Paper: <folder> <uid>` (1..25 lines) |
| External GitHub cross-check | `api.get_pr(orig_pr)["user"]["id"] == uid` (immutable PR creator ID) | **None.** Submissions arrive over HTTPS (`POST /api/v1/submit`) with `Authorization: Bearer <token>` verified via `GET /user`; no per-contributor GitHub PR exists. |
| Root of attribution | GitHub's immutable `orig_pr.user.id` + `APP_BOT_ID` | **`svc-a4b` (`submit_queue.sqlite` + `a4b-submit-flush.service`) + the credential/App opening `bot/batch-merge-submit-*` PRs** |

Because there is no `#<orig_pr>` for `lookup_original_contributor_id` (`scripts/_paper_gate/validation.py:3956`; submit-branch block at `:4087-4123`) to cross-check, `lookup_original_contributor_id` trusts each `<uid>` written in `A4B-Submit-Paper: <folder> <uid>` under two code-enforced conditions and one external repository assumption:

1. *(Code-enforced)* The commit lies on first-parent `main` and touches only `papers/<shard>/<PMCID>/...` folders whose set equals the `A4B-Submit-Paper` folder set (`1..25`);
2. *(Code-enforced)* The PR on `bot/batch-merge-submit-<batch_id>` matches `A4B-Source-Submit: <batch_id>`, lies in the same repository on `base: main`, and passes `_verify_bot_batch_pr_obj` (`validation.py:3889-3920`: `user` at `:3902` and `merged_by` at `:3903` verified as `APP_BOT_ID`); and
3. *(External GitHub repository setting — not verified by `validation.py` or any code in the repo)* A GitHub repository branch ruleset on `refs/heads/bot/batch-merge-*` (`DESIGN_BATCH_SUBMISSIONS.md:301, 403`) is assumed to restrict `create`, `update`, and `delete` exclusively to the trusted App actor(s), blocking human write users and `github-actions[bot]`. Nothing in `scripts/_paper_gate/` queries or verifies that ruleset.

### 1.2 Reconciling `DESIGN_BATCH_SUBMISSIONS.md` §5.1 (Key Placement & Push Credential)

`DESIGN_BATCH_SUBMISSIONS.md` §5.1 requires keeping the write App private key (`A4B_APP_ID` / `A4B_APP_PRIVATE_KEY`, `APP_BOT_ID = 368426817`) out of any CI job that installs packages or parses contributor YAML (`gate`, `pushbound`), exposing it strictly inside `merge` / `merge_worker.yml` (stdlib + `git` only, zero contributor checkout).

On the lab server (`KAN-165` R4, `server/README.md`, `server/flush_submissions.py`), the two systemd units split privilege:

- **`a4b-server.service`** (public HTTPS `/api/v1/submit`): parses untrusted payloads, runs `check_paper_dir` in an isolated temp dir, writes `submit_queue.sqlite` (`0600`), and holds **zero** GitHub write credentials (`InaccessiblePaths=` blocks `submit-flush.env` and the flusher repo checkout).
- **`a4b-submit-flush.service`** (5-minute local timer): reads `submit_queue.sqlite` and `origin/main` using stdlib-only `parse_yaml_stdlib` / `extract_paper_ids_regex`, builds index-only commits without checking out contributor files, pushes `bot/batch-merge-submit-<batch_id>`, and opens the PR.

However, two facts create an unresolved conflict with `DESIGN_BATCH_SUBMISSIONS.md` §5.1 that requires owner rulings (Section 6):

1. **YAML parsing vs. App key:** `flush_submissions.py` parses `paper.yaml` strings on the lab server (from `origin/main` and already-admitted `submit_queue.sqlite` rows) while `KAN-349` (`validation.py:3902-3903, 4065`) currently trusts submit-batch trailers only when `APP_BOT_ID` both opened and merged the PR.
2. **How the flusher currently pushes vs. opens PRs (`flush_submissions.py`):** Only PR reconciliation (`:1720-1734, 1806-1820`) and PR creation (`:2040-2069`) use the resolved `gh_token` (`A4B_APP_ID` + `A4B_APP_PRIVATE_KEY_PATH` at `:1410-1430`, or PAT fallback `A4B_FLUSH_GITHUB_TOKEN` at `:1431-1433`). The branch push itself (`:2033-2038`) runs a plain `git push <remote> <head_sha>:refs/heads/<branch_name>` using whatever git credential the lab checkout already holds — **not** the App installation token via `http.extraheader`. Furthermore, nothing in `flush_submissions.py` executes `PUT /merge`.

#### Key-Placement Options & Compromise Blast Radius

Three architectural options are open for owner ruling (Section 6):

- **Option A (Write App key on lab server — matches shipped `KAN-349` + `KAN-165` R4 code):** `a4b-submit-flush.service` holds `A4B_APP_ID` + `A4B_APP_PRIVATE_KEY_PATH` to open/reconcile PRs (and push over HTTPS if wired via `http.extraheader`), while `.github/workflows/merge_worker.yml` currently reads `A4B_APP_PRIVATE_KEY` as a plain repository secret (`:53-54`, gated only by the job-level `if:` condition including `github.ref == 'refs/heads/main'` at `:33`, with no `environment:` key). Scoping `merge-worker` to a `main`-only GitHub Environment is an open `KAN-325` F1 recommendation not yet built — and even if applied to CI, it would not constrain the lab-server copy of the key.
  - *Plain compromise consequence:* Because `APP_BOT_ID` is the sole bypass actor on `bot/batch-merge-*` (`DESIGN_BATCH_SUBMISSIONS.md:301, 403`) and holds `contents: write` + `pull-requests: write`, **a compromised lab server / flusher host holding `A4B_APP_ID` can push arbitrary branches under `bot/batch-merge-*`, forge Design B PRs, close or comment on other PRs, and call `PUT /merge` onto `main` as `APP_BOT_ID`**.
- **Option B (Write App strictly in CI; dedicated submit-only App `A4B_SUBMIT_APP_ID` on lab server):** Keep `A4B_APP_ID` (`a4b-gate-merger[bot]`) exclusively inside GitHub Actions `merge-worker`. Provision a third, submit-only GitHub App (`A4B_SUBMIT_APP_ID` / `SUBMIT_APP_BOT_ID`) for `a4b-submit-flush.service`.
  - *Ruleset overlap & `main` merge caveat (`KAN-349` review F3, R2 E2):* Today's `DESIGN_BATCH_SUBMISSIONS.md:301, 403` documents only one ruleset (`refs/heads/bot/batch-merge-*` with `APP_BOT_ID` as sole bypass actor), which covers `bot/batch-merge-submit-*`. A submit-only App cannot push `bot/batch-merge-submit-*` under that ruleset unless either: (B1) incoming submit branches move to a **non-overlapping prefix** outside `bot/batch-merge-*` (e.g. `bot/submit-intake-<batch_id>`, updating `flush_submissions.py` and tests), while proposed `merge_worker` `-pm-` child branches stay under `bot/batch-merge-submit-*-pm-*` restricted to `APP_BOT_ID` — which requires **two** branch-prefix constants in `validation.py` (`:3360, 4087`) so `lookup_original_contributor_id` accepts both; or (B2) rulesets are split by pattern so `SUBMIT_APP_BOT_ID` can write only incoming submit branches and never `bot/batch-merge-<orig_pr>-*` or proposed `-pm-` branches. In addition, because pushing branches and opening PRs requires `contents: write` and `pull-requests: write`, a `main` branch protection / ruleset (none is currently documented in the repo) is an explicit prerequisite if `A4B_SUBMIT_APP_ID` is to be blocked from calling `PUT /merge` onto `main` directly.
  - *Code & doc deltas:* Adds a third App to `DESIGN_BATCH_SUBMISSIONS.md` §5.1's per-job token table (extending/superseding the two-App table), and requires updating `_verify_bot_batch_pr_obj` / `lookup_original_contributor_id` (`validation.py`) so incoming submit-batch PRs accept `user.id == SUBMIT_APP_BOT_ID` while `merged_by.id == APP_BOT_ID`.
- **Option C (Neither write key on lab server):** The lab server holds no GitHub write or PR-creation credential and opens no PRs; instead, an external/CI puller or signed queue export fetched by a separate trusted job creates the PRs (not built in `KAN-165` R4).

#### Per-Option Compromise Comparison

Under **both Option A and Option B**, a compromised lab server or `submit_queue.sqlite` can write any `uid` into `A4B-Submit-Paper: <folder> <uid>` alongside a matching `paper.yaml` login (`GET /user/{uid}`), attributing a newly landed paper to **any real GitHub account** (which then governs future `edit`/`data_add` ownership and self-review/self-reproduction exclusions for that paper). Options differ on what else a stolen host credential can do (note that no `main` branch protection / ruleset is documented in the repository today):

| Compromised Credential | Can Open Submit PRs? | Can Forge Attribution to Any GitHub `uid`? | Can Close / Comment on Other PRs? | Can Touch Design B `bot/batch-merge-<orig_pr>-*`? | Can `PUT /merge` onto `main`? |
|---|---|---|---|---|---|
| **Option A (`A4B_APP_ID` on lab server)** | Yes | Yes | **Yes** (`pull-requests: write`) | **Yes** (sole bypass actor on `bot/batch-merge-*`) | **Yes** (`APP_BOT_ID` merger key) |
| **Option B (`A4B_SUBMIT_APP_ID` + prefix/ruleset split)** | Yes | Yes | **Yes** (`pull-requests: write`) | **No** (once B1/B2 prefix/ruleset split is enforced) | **Yes unless blocked by an external `main` ruleset** (none documented; without gate/`APP_BOT_ID`, `lookup_original_contributor_id` fails closed at `validation.py:3903`, but the commit lands on `main`) |
| **Option C (no write key on lab server)** | No | Only if external PR creator trusts unsigned DB | No | No | No |
| **PAT fallback (`A4B_FLUSH_GITHUB_TOKEN`)** | Yes (as service user) | **No** (refused by `lookup_original_contributor_id` at `validation.py:3903, 4065`) | **Yes** (if PAT has `pull-requests: write`) | No (if `bot/batch-merge-*` ruleset enforced) | **Yes unless blocked by an external `main` ruleset** (any write PAT with `contents: write` + `pull-requests: write` suffices) |

*PAT fallback (`A4B_FLUSH_GITHUB_TOKEN`, `flush_submissions.py:1431-1433`):* When the flusher opens a PR using a non-App PAT fallback, `gate` runs with the service account as PR author and **fails every folder** on `provenance.contributor != author_login` (`check.py:3115`, `merge.py:144`), and `merge_worker.py:1156` still skips the PR by `head_ref.startswith("bot/batch-merge-")`. Every row in the PR therefore churns until `A4B_FLUSH_PR_TIMEOUT_S` (`86400` s, `flush_submissions.py:40`) rejects it. Currently `flush_submissions.py` does not refuse to start when `A4B_FLUSH_GITHUB_TOKEN` is set alongside `A4B_SUBMIT_ENABLE=1`; whether to fail loudly in startup code is an open decision (Section 6).

---

## 2. Canonical Branch, Trailers, Commit Hygiene & `KAN-349` `N1`–`N4` Fixes (`KAN-349` D3, N1–N4)

### 2.1 Canonical Names (Superseding Ticket Title & `KAN-165` R3)

| Artifact | Superseded Variants | Canonical Format (`KAN-349` / `KAN-165` R4) |
|---|---|---|
| Branch | `bot/submit-batch-*`, `submit-batch-*` | `bot/batch-merge-submit-<batch_id>` (`_SUBMIT_BATCH_BRANCH_PREFIX = "bot/batch-merge-submit-"` at `validation.py:3360`; `<batch_id>` matches `^[A-Za-z0-9._-]{1,80}$` at `:3362`, 16 lowercase hex chars at `flush_submissions.py:1980, 2028`) *(Note: renamed only if Option B1 chooses a non-overlapping prefix.)* |
| Batch ID trailer | — | `A4B-Source-Submit: <batch_id>` (exactly 1 line in final paragraph, matching `<batch_id>` in `head.ref`; `flush_submissions.py:2020`) |
| Paper owner trailer | `A4B-Contributor-Id: <uid>` | `A4B-Submit-Paper: papers/<PMCID[:7]>/<PMCID> <uid>` (1..25 sorted lines in final paragraph; positive integer `uid` not in `_DISALLOWED_TRAILER_ACTOR_IDS`; `flush_submissions.py:2021`) |

### 2.2 Strict Commit Message & PR Hygiene

`_has_design_b_attribution_trailers` (`validation.py:3427-3431`) returns `True` if `A4B-Source-PR:` or `A4B-Contributor-Id:` appears **anywhere** in the commit message (even outside the final paragraph), which immediately voids `parse_submit_batch_attribution_trailers` for the **entire batch** (`validation.py:4093`). Any unknown `A4B-*` key or malformed non-trailer line in the final paragraph likewise voids attribution (`validation.py:3489-3510`).

Therefore, `server/flush_submissions.py` (at PR creation) and proposed `D1` `scripts/_paper_gate/merge.py` / `merge_worker.py` (at full squash merge and partial `-pm-` child commit/squash creation) MUST enforce:

1. **Zero contributor-written text** in commit messages, PR titles, and PR bodies (no paper titles, author lists, quotes, or contributor YAML strings).
2. **Deterministic machine-generated commit format:**
   ```text
   Add submit batch <batch_id> (<n> papers)

   A4B-Source-Submit: <batch_id>
   A4B-Submit-Paper: papers/PMC1111/PMC1111001 101
   A4B-Submit-Paper: papers/PMC2222/PMC2222002 202
   ```
   (Single-paper subject: `Add paper <PMCID>`; `flush_submissions.py:1983-1985`.) Generated strictly via `format_submit_batch_attribution_trailers(batch_id, pairs)` (`validation.py:3516`). Child `-pm-` commits built by `merge_worker` use the exact same machine-generated format.
3. **Deterministic PR title & body:** Title contains only PMCIDs and counts (`Batch submit: PMC1, ...`); body contains `Paper:` / `Papers:` header, `Blocked: none`, PMCIDs, server-generated `submission_id`s, and numeric `contributor_id`s (`flush_submissions.py:2049-2067`, compatible with `check_body_rules` and `check_batch_body_rules` at `validation.py:2539, 2566`).

### 2.3 Required `KAN-349` Follow-Up Fixes (`KAN-349 N1`–`N4`)

1. **`KAN-349 N3` (Require `paper.yaml` creation per listed folder):** Today `_submit_batch_touched_paper_folders` (`validation.py:3923-3953`) checks only that touched folders equal `set(candidate_map.keys())`, which permits modifying an existing folder on `main`. Before enabling `A4B_SUBMIT_ENABLE=1`, tighten `_submit_batch_touched_paper_folders` (and `check.py` / `merge.py` submit-batch classification) to require that every folder listed in `A4B-Submit-Paper` **adds** `papers/<shard>/<PMCID>/paper.yaml` (`A` status against parent `HEAD`, absent on `main` prior to that commit).
2. **`KAN-349 N1` (Cache key by `added_folder`):** In `lookup_original_contributor_id` (`validation.py:4033`), change `cache_key = (commit_sha, norm_folder or rel_path)` to `cache_key = (commit_sha, added_folder or rel_path)` so exact `-M100%` renames across folders never pollute sibling folder lookups in a shared memo.
3. **`KAN-349 N2` & `N4` (Sibling resolver & mutant gaps):** Update `_resolve_commit_contributor_details` (`validation.py:3651-3656`) to check `_has_submit_batch_attribution_trailers` alongside `_parse_batch_attribution_trailers`, and add tests closing surviving mutants `m22`, `m23`, `m26` (caller `..` path check), and `m27` (multiple add records).

---

## 3. Proposed Per-Folder Check Parity & Flagged / Partial Batch Lifecycle (`KAN-349` D1–D2 & `KAN-165` R4 D1)

### 3.1 Proposed Per-Folder Identity Resolution (`provenance == uid`)

When `gate` (`check.py`) or `merge_worker` (`merge.py`) inspects a submit-batch PR (`bot/batch-merge-submit-<16hex>`):

1. Parse `parse_submit_batch_attribution_trailers` from the PR head commit (`head_sha`), verify zero Design B trailers anywhere in the message, bind `batch_id` to `head.ref`, verify `1..25` folders, and verify exact equality between trailer folders and PR-touched folders.
2. For every folder `f` in the batch, look up `uid = folder_map[f]` and resolve the current GitHub account via `GET /user/{uid}` (memoized by `uid` in `lookup_memo`, refusing ghost/bot/invalid users) to obtain `(folder_author_id, folder_author_login)`.
   - *Why `GET /user/{uid}` is required:* `A4B-Submit-Paper` carries `<folder> <uid>` without a login string. Resolving `uid -> login` directly from GitHub prevents a stale or mismatched `paper.yaml` `provenance.contributor` from passing and binds `paper.yaml` to the real GitHub account behind `uid`.
3. Pass `(folder_author_login, folder_author_id)` — **never** `pr.user` — into per-folder checks and `_verify_folder_rules_on_main`.

### 3.2 Check Matrix Parity Table (Single-Author vs. Proposed Submit-Batch `D1`)

| Check | Single-Author PR (`KAN-293`) | Proposed Service-Account Submit Batch (`D1`) |
|---|---|---|
| Allowed folder classes | `new`, `new_with_data`, `edit`, `data_add`, `data_edit`, `review_*`, `reproduction_add`, etc. | **`new` and `new_with_data` only** (plus `already_merged` on re-runs); any other class fails closed (`fail`). |
| `paper.yaml` `provenance.contributor` | Exact match with `pr.user.login` (`check.py:3115`, `merge.py:143-144`) | Exact match with `folder_author_login` from `GET /user/{uid}` (`KAN-165 R4 N3` exact-case parity). |
| `data.yaml` `provenance` (`new_with_data`) | `contributor` (case-insensitive) & `contributor_id` == `pr.user` (`_check_data_provenance_matches_author`) | `contributor` (case-insensitive) == `folder_author_login` & `contributor_id` == `folder_author_id` (`uid`). |
| Schema, licence, fetched text, copy check, data sources, path leaks, soft limits, `view_entry` / `export_site_data` dry run | Phase-1 process pool + Phase-2 `KAN-291` incremental export (`check.py`) | Identical Phase-1 + Phase-2 execution per folder (`check.py`), independent per-folder verdicts (`pass` / `fail` / `not_checked` / `need_owner` / `already_merged`). |
| `PMCID` / `PMID` / `DOI` / `qualified_id` uniqueness | Against `main` + intra-batch (`find_intrabatch_collisions`) + merge-time re-verify | Identical against `main` + intra-batch + merge-time re-verify. |
| `edit` / `data_add` / `data_edit` ownership (downstream PRs) | Resolved via `lookup_original_contributor_id` (`orig_pr.user.id`) | **Refused inside submit batches.** Downstream PRs on `main` resolve `lookup_original_contributor_id` -> `uid` from `A4B-Submit-Paper` (`test_kan349` #1, #2, #5, #6). |
| Self-review / self-reproduction / confirmation / blind-pass | Checked against `pr.user.id` + `lookup_original_contributor_id` | **Refused inside submit batches.** Downstream PRs on `main` resolve `lookup_original_contributor_id` -> `uid`, blocking self-review/self-reproduction even across login renames (`test_kan349` #3, #4). |
| `DATA_RECEIPT_CAP_PER_DAY` (`5/day`) | `count_receipts_by_id(repo_root, pr.user.id)` + batch | Not triggered (`reproduction_add` refused); if ever admitted later, must be evaluated **per `folder_author_id`**, never summed under the bot ID. |
| Submission rate / concurrency caps | `pushbound` (`MAX_CONCURRENT_GATES_PER_AUTHOR`), `PUSH_TRIGGER_MAX_PER_AUTHOR_PER_HOUR` | `pushbound` skips `sender.type == 'Bot'`; per-contributor active-queue caps (`429`) and nginx `1r/s` throttling enforced at `/api/v1/submit`, plus `max_batch <= 25` per 5-min flush tick. |

### 3.3 Proposed Squash Trailer Preservation, Partial Merges & Flagged / Failed Batches (`KAN-165` R4 D1)

Because `merge_worker.py:2241` calls `merge_pr` (`common.py:565-572`, `merge_method: "squash"`) with a synthesized `commit_message`, a generic message would strip `A4B-Source-Submit` and `A4B-Submit-Paper` from the commit on `main`, causing `lookup_original_contributor_id` to fail closed on every paper in the batch (`KAN-165` R4 D1).

Under the **proposed `D1` design** (not yet implemented on `main`), four deterministic outcomes require **zero owner hand-merges**:

1. **Full pass (`verdict == "merge"`, `0` `dropped_pmcids`, `0` `already_merged`):**
   - `merge_worker` re-verifies all folders against fresh `main` (`_verify_batch_for_merge`), verifies the head commit's trailers match `head.ref` and the exact folder set, and calls `PUT /repos/{repo}/pulls/{pr}/merge` (`merge_method: "squash"`) with `commit_message` containing the **verbatim verified trailer paragraph** (`format_submit_batch_attribution_trailers(batch_id, pairs)`). Deletes the submit branch post-merge. `flush_submissions.py` reconciles all rows to `merged`.
2. **Partial pass (`verdict == "partial_merge"`, or `>= 1` `dropped_pmcids` / `already_merged` leaving `>= 1` passing folder):**
   - `merge_worker` calls `build_index_only_commit` in submit-batch mode for `merge_subset` ONLY, with a proposed child branch `bot/batch-merge-submit-<sub_batch_id>` where `<sub_batch_id>` is `<batch_id>-pm-<orig_pr>-<checked_sha[:8]>` (`<= 80` chars, valid under `_SUBMIT_BATCH_ID_RE`, new proposed `-pm-` child convention not yet implemented in `scripts/`), using the same zero-contributor-text machine subject (`Add paper <PMCID>` or `Add submit batch <sub_batch_id> (<n> papers)`) and regenerating the trailer paragraph via `format_submit_batch_attribution_trailers(sub_batch_id, [(cls.folder, uid_by_folder[cls.folder]) for cls in merge_subset])` so `touched_folders == set(trailer_map.keys())`.
   - `merge_worker` opens and verifies the child bot PR (`_verify_pr_for_merge`), squash-merges it with the regenerated trailer paragraph in `commit_message`, and deletes the child branch.
   - *Proposed PR-closure choice (differs from Design B):* Unlike Design B human PRs (which stay open when `fail` / `need_owner` folders remain so the contributor can push fixes), submit-batch contributors have no fork branch. Once no `not_checked` folder remains on the original submit PR, `merge_worker` **closes** the original PR and deletes its branch so `flush_submissions.py`'s reconciler immediately marks landed rows `merged` (via `main` blob hashes) and unlanded `fail` / `need_owner` rows `rejected` for local fix + resubmission via `POST /api/v1/submit`. *(Alternative: leave open until `A4B_FLUSH_PR_TIMEOUT_S = 86400` s expires; owner choice in Section 6.)*
3. **All `already_merged`, or `0` passing with no `not_checked` (`fail` / `need_owner` / `empty_subset`):**
   - `merge_worker` closes the submit-batch PR cleanly and deletes its branch; `flush_submissions.py` reconciles `main`-present rows to `merged` and remaining unlanded rows to `rejected`.
4. **Transient `not_checked` or `stale_checker` remaining:**
   - Leave the original submit-batch PR open so `sweep_paper_gate.py` retries automatically (`MAX_RERUNS_PER_KEY = 2`, or `1` per `main` SHA for `stale_checker`). If retries still fail before `A4B_FLUSH_PR_TIMEOUT_S` (`86400` s), `flush_submissions.py` times out and closes the PR cleanly (Section 6 asks whether an owner notice is also wanted).

> [!CAUTION]
> **Never hand-merge a `bot/batch-merge-submit-*` PR in the GitHub UI.** `_verify_bot_batch_pr_obj` (`validation.py:3903`) requires `merged_by` to be `APP_BOT_ID`. A human-merged commit fails closed in `lookup_original_contributor_id`, stripping ownership from every paper in the batch. Meanwhile, `flush_submissions.py`'s reconciler still sees the landed blob hashes on `main` and marks the queue rows `merged` with **no alert to the owner** that GitHub ownership attribution was lost for the batch. To intervene on a stuck batch, close the PR cleanly so `flush_submissions.py` reconciles landed papers and rejects unlanded ones for resubmission.

---

## 4. Proposed `D1` Wiring Specification (`paper_gate.yml`, `sweep_paper_gate.py`, `check.py`, `merge.py`, `merge_worker.py`)

This section documents the concrete **proposed `D1` code changes** (not yet implemented on `main`) needed before enabling `A4B_SUBMIT_ENABLE=1`:

1. **Distinguish incoming submit-batch PRs from internal Design B and proposed partial-merge bot PRs (`scripts/_paper_gate/common.py`, `preflight.py`, `sweep_paper_gate.py`, `merge_worker.py`):**
   - Define `SUBMIT_BATCH_BRANCH_RE` matching incoming submit branches (currently `^bot/batch-merge-submit-[0-9a-f]{16}$`, or the Option B1 non-overlapping prefix if chosen) and `is_submit_batch_pr(pr, repo)` checking `head.repo.full_name == repo`, `SUBMIT_BATCH_BRANCH_RE`, and `user.id == SUBMIT_BOT_ID` (`APP_BOT_ID` under Option A; `SUBMIT_APP_BOT_ID` under Option B; `type == "Bot"`). If Option B1 moves incoming submit branches off `bot/batch-merge-*` while keeping proposed `-pm-` child branches on `bot/batch-merge-submit-*-pm-*`, `validation.py` (`:3360, 4087`) needs **two** branch-prefix constants so `lookup_original_contributor_id` recognizes both prefixes.
   - Update **all** skip checks explicitly (including `preflight.py:249`, which shares `common.is_batch_merge_bot_pr` today):
     - `common.is_batch_merge_bot_pr(pr, repo)` (`common.py:785`, used by `check.py:2054` and `preflight.py:249`);
     - `preflight.py:249` — give `preflight` its own explicit bot-PR guard (`is_batch_merge_bot_pr(pr, api.repo) or is_submit_batch_pr(pr, api.repo)`) so changing `common.is_batch_merge_bot_pr` to admit submit PRs in `check.py` does **not** expose submit batches to `issue_comment` `a4b-approve` triggers;
     - `sweep_paper_gate._is_batch_merge_bot_pr(pr, repo)` (`sweep_paper_gate.py:745-764`, its own local copy); and
     - `merge_worker.py:1156` (which currently skips raw `head_ref.startswith("bot/batch-merge-")` **in addition to** `is_batch_merge_bot_pr`).
     These checks skip Design B (`bot/batch-merge-<orig_pr>-<sha12>`) and proposed `-pm-` child partial-merge PRs while **admitting** incoming `is_submit_batch_pr` PRs.
2. **`.github/workflows/paper_gate.yml`:**
   - `pushbound` (`lines 113-121`): continue skipping bot PRs (`github.event.sender.type != 'Bot'`), so submit batches bypass `pushbound` (`needs.pushbound.result == 'skipped'`) and rely on `/api/v1/submit` queue caps + 5-min flush batching.
   - `gate` (`lines 202-219`): currently `gate`'s `pull_request_target` branch requires `github.event.sender.type != 'Bot'` (`line 209`), `!github.event.pull_request.draft` (`line 210`), and `!(head.repo.full_name == github.repository && startsWith(head.ref, 'bot/batch-merge-') && user.id == 368426817 && user.type == 'Bot')` (`lines 211-214`). Because the App opens the submit PR (`sender.type == 'Bot'`), `D1` must **relax `sender.type != 'Bot'` (`line 209`) specifically for incoming submit-batch PRs** (`head.repo.full_name == github.repository && <incoming submit branch> && user.id == <SUBMIT_BOT_ID> && user.type == 'Bot'`), while keeping `sender.type != 'Bot'` and exclusions in place for Design B and proposed `-pm-` child PRs. *(Alternative: run a separate workflow/job for submit batches; owner choice in Section 6.)* Keep `gate` on `A4B_READ_APP_ID` only (zero write keys).
3. **`scripts/sweep_paper_gate.py`:**
   - Update `_is_batch_merge_bot_pr` (`lines 745-764`) to admit incoming `is_submit_batch_pr` PRs for `not_checked` and `stale_checker` retries, giving submit-batch PRs a bounded concurrency bucket so they do not collide with human authors or starve human PRs.
4. **`scripts/_paper_gate/check.py`:**
   - Admit `is_submit_batch_pr(pr, api.repo)` past line `2054`.
   - Pass `max_papers=_SUBMIT_BATCH_MAX_PAPERS` (`25`) to `classify_batch_pr_files` (`line 2221`) when `is_submit_batch_pr` is true (independent of human `BATCH_MAX_PAPERS`).
   - Parse and validate the head commit's `A4B-Source-Submit` + `A4B-Submit-Paper` trailers (zero Design B trailers, `head.ref` match, `paper.yaml` added per folder per `KAN-349 N3`, and `kind in ("new", "new_with_data", "already_merged")` only), resolve each folder's `folder_author_login` via memoized `GET /user/{uid}`, and pass `(folder_author_login, folder_author_id)` per folder into Phase-1 and metadata/provenance checks (`lines 3115-3117, 3133`).
5. **`scripts/_paper_gate/merge.py` & `scripts/merge_worker.py`:**
   - `merge_worker.py:1156`: Admit `is_submit_batch_pr(pr, api.repo)` into `candidates` (requiring `checked` or `partial-merge` label as usual), while continuing to skip Design B and proposed `-pm-` bot PRs.
   - `_verify_batch_for_merge` (`merge.py:835`) & `_verify_folder_rules_on_main` (`merge.py:111`): For submit-batch PRs, allow `max_papers=25`, re-verify head commit trailers + `KAN-349 N3` `paper.yaml` add check + `new`/`new_with_data` restriction, resolve per-folder `(folder_author_login, folder_author_id)` via `GET /user/{uid}`, and verify each folder against its own contributor (`merge.py:143-144`).
   - Route both full and partial submit-batch merges through trailer-preserving squash merge (`Section 3.3`).
6. **`server/flush_submissions.py` (Push Credential & `A4B_FLUSH_GITHUB_TOKEN` Guard, pending Section 6 rulings):**
   - Wire whichever push credential the owner approves (e.g., passing the App installation token over HTTPS via `GIT_CONFIG_COUNT`/`http.extraheader` at `flush_submissions.py:2033-2038`, matching `merge.py:799-803`), and — if approved — fail loudly at startup when `A4B_SUBMIT_ENABLE=1` and `A4B_FLUSH_GITHUB_TOKEN` is set.

---

## 5. Rollout Checklist (`A4B_SUBMIT_ENABLE=0` Until Complete)

`A4B_SUBMIT_ENABLE=0` remains disabled on the lab server (`server/README.md:87`) and `a4b-submit-flush.timer` remains uninstalled until all of the following are merged and verified:

1. **Owner & maintainer decisions resolved** (Section 6 below).
2. **`KAN-349 N1`–`N4` fixes merged** (`added_folder` cache key, `N3` `paper.yaml` creation check, `N2` sibling resolver alignment, `N4` mutant tests).
3. **`D1` wiring merged** across `paper_gate.yml`, `sweep_paper_gate.py`, `common.py`, `validation.py`, `check.py`, `merge.py`, `merge_worker.py`, and `flush_submissions.py`, with end-to-end tests covering full merge, partial merge (`-pm-`), `fail`/`need_owner` closure, trailer preservation on `main`, and downstream `edit`/`review_add`/`reproduction_add` ownership checks.
4. **`KAN-165` R4 follow-up items (`KAN-165 R4 N1`–`N6`) & staging check closed:**
   - `KAN-165 R4 N1` (`pr_failed` timeout), `N2` (raise on bad `base_ref`), `N3` (`paper.yaml` exact-case + adding a `paper.yaml` provenance cross-check in `src/a4b/server/submit.py` / `validation.py` analogous to `gate_val._cross_check_data_provenance` at `submit.py:947` and `check.py:915`), `N4` (`A4B_SUBMIT_FETCH_TEXT=0` guard), `N5` (close retry), `N6` (unified `/var/lib/a4b-submit` path).
   - **Staging check (`KAN-165 R4`):** `a4b-server.service` runs as a `systemctl --user` unit, where `StateDirectory=a4b-submit` resolves under the user's state folder rather than `/var/lib`. Creating `/var/lib/a4b-submit` (`server/README.md:91`) requires root; confirm the real state path and verify the unit starts. (`A4B_REGISTRY_INDEX` is inert while `A4B_SUBMIT_ENABLE=0`: the live server loads the registry only when that file exists.)

---

## 6. Open Owner & Maintainer Decisions

### 6.1 Owner Decisions Required

1. **Where may the write GitHub App key (`A4B_APP_ID`) live? (`KAN-165` R4 D2 / `DESIGN_BATCH_SUBMISSIONS.md` §5.1):**
   - **(A)** On the lab server inside `a4b-submit-flush.service` (accepting that a compromised flusher host can push to `bot/batch-merge-*`, forge Design B PRs, and call `PUT /merge` onto `main`);
   - **(B)** Only in CI (`merge-worker`), with a separate submit-only GitHub App (`A4B_SUBMIT_APP_ID`) on the lab server (superseding `DESIGN_BATCH_SUBMISSIONS.md` §5.1's two-App table and requiring `validation.py` to accept `user == SUBMIT_APP_BOT_ID` + `merged_by == APP_BOT_ID`); or
   - **(C)** Neither: the lab server opens no PRs and a separate trusted job pulls/opens them.
2. **If (B): is a third GitHub App acceptable, how should rulesets avoid the `bot/batch-merge-*` overlap, and will `main` branch protection block un-gated merges?**
   - Move incoming submit branches to a non-overlapping prefix outside `bot/batch-merge-*` (updating `flush_submissions.py` and tests, and adding a second branch-prefix constant in `validation.py:3360, 4087` so proposed `-pm-` child branches stay restricted to `APP_BOT_ID`); or
   - Keep `bot/batch-merge-submit-*` and split the repository ruleset by pattern (verify externally on GitHub).
   - **Explicit `main` ruleset prerequisite:** Confirm/configure a `main` branch protection / ruleset blocking direct `PUT /merge` by `A4B_SUBMIT_APP_ID` (and write PATs), since no `main` ruleset is currently documented in the repository; also decide whether to adopt `KAN-325` F1's `main`-only Environment for `.github/workflows/merge_worker.yml`'s `A4B_APP_PRIVATE_KEY`.
3. **What credential pushes the batch branch from the lab server (`flush_submissions.py:2033-2038`)?**
   - Pass the App installation token over HTTPS (`http.extraheader`, matching `merge.py:799-803` — reuses the App key already needed for PR creation; ties push to App actor);
   - Use a separate repository deploy key (separates git push credential from API token, but needs the deploy key added as a bypass actor if the target branch prefix is ruleset-protected); or
   - Have the service create commits/PRs via the GitHub Git Data API without `git push` (no git credential on disk, but uses REST Git Data API calls instead of `git push`).
4. **Lab-server attribution-forgery risk:** Under both (A) and (B), a compromised lab server or `submit_queue.sqlite` can attribute a newly landed paper to any real GitHub account (`uid`).
   - Accept this as the `svc-a4b` trust boundary; or
   - Add an external cross-check (e.g., re-verifying submitter identity or signing queue rows with a key held off the server).
5. **24 h timeout visibility:** When a submit-batch PR times out after `A4B_FLUSH_PR_TIMEOUT_S` (`86400` s) without being checked/merged:
   - Silently mark rows `rejected` in `submit_queue.sqlite` as built; or
   - Post/send an owner alert after `N` hours.

### 6.2 Maintainer (`D1` Build) Decisions

1. **PAT fallback guard:** Have `flush_submissions.py` fail loudly at startup if `A4B_SUBMIT_ENABLE=1` and `A4B_FLUSH_GITHUB_TOKEN` is set (refusing non-attributable PAT runs in production), or rely on operator configuration.
2. **Workflow structure:** Relax `sender.type != 'Bot'` for incoming submit-batch PRs inside the shared `.github/workflows/paper_gate.yml: gate` job, or run a separate workflow/job for submit batches.
3. **Partial-merge PR closure & staging check timing:** Close the original submit-batch PR immediately once all `not_checked` folders settle (Section 3.3 Case 2) vs. leaving it open until `A4B_FLUSH_PR_TIMEOUT_S`; confirm whether the `systemctl --user` `StateDirectory` staging check runs before or after the `D1` wiring PR.
