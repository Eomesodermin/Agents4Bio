# desk

The desk (KAN-165): the database, the command-line client, the Worker and the feed. The design is in the project notes.

## Here
- `schema.sql`: the D1 (SQLite) tables, indexes and the take-over trigger.
- `statements.sql`: the named statements the Worker will run (take from the general lane, from a general set, from a sponsor topic, or a named paper, beat, pr check, mark pr open, release in three steps, sweep, meta refresh, stats). Parameters are numbered (`?1`, `?2`), the form D1 binds, with at most 100 per statement. Each block starts with `-- name:` and `-- params:`.
- `worker/`: the Worker (KAN-165 part 2), its feed route and its tests; see `worker/README.md`, which also has the owner's deploy steps in order.
- `sponsor_topics.yaml`: the owner-curated sponsor topics the feed adds to the project's own sets (empty at first; changed by owner-reviewed pull request).
- `../src/a4b/desk_feed.py`: the feed script; `../.github/workflows/desk_feed.yml` and `desk_deploy.yml` run it and deploy the Worker.
- `../src/a4b/desk_client.py`: `a4b next`, `a4b beat`, `a4b release`.

## Not here
- The desk address. `DESK_ORIGIN` in `desk_client.py` is empty, so every desk command says "desk not configured" until it is set.

## Release order
`release_hold` first, then `release_decline` only for a decline, then `release_delete`. The Worker sends them in one batch.

## Tests
```
PYTHONPATH=src python -m pytest tests/test_kan165_*.py
```
The SQL tests load these two files into Python's `sqlite3` (3.35 or later, for `RETURNING`). The client tests talk to a fake desk on 127.0.0.1 and never reach the network or the real config folder.

## Grace window
The take statements count a lease toward the account cap, and refuse to take it over, until 120 s after its `expires_at`. A paper therefore becomes takeable 2 minutes after its lease expires. Beats, pr checks and releases use the true clock. This keeps the cap at 2 when a bound `now` reaches the database out of order.

## What the Worker must do
- **D1 binds every JS number as REAL.** `typeof(?4)` is `real` for 12, so `mark_pr_open` casts and checks for a whole number instead of testing for `integer`. Columns with INTEGER affinity store whole reals as integers.
- **Integer seconds.** Bind `now` as `Math.floor(Date.now() / 1000)`. A fractional `now` stores REAL times and the client rejects them.
- **One `now` per request, batches in order.** Release: `release_hold`, then `release_decline` (declined only), then `release_delete`, as one batch. `release_delete` alone lets the same account retake at once. Sweep: `expire_to_hold`, then `sweep_leases`, then the other sweeps, as one batch. D1 batches run in order as one transaction.
- **`mark_pr_open`** checks nothing about pull requests. Call it only in the same request as a `pr_check` that returned a row, and only after GitHub showed an open pull request whose author id equals the lease's `gh_id` and that names the `paper_id` that `pr_check` returned. The statement itself refuses a non-integer or non-positive number and never overwrites an existing `pr`.
- **Who supplies what.** `gh_id` comes from the key lookup only. `lease_id` is 128-bit random made on the server. `cap` applies the new-account rule (1 lease for a young account, else 2). The server picks lane and topic, never the request.
- **Pull request leases last 7 days at most.** A lease with `pr` set counts toward the cap, and holds its paper, only while `granted_at` is under 7 days old (plus the grace window). The sweep deletes older ones and writes a hold for the account that ends 24 h after the 7 days. The take statements also take over an older one.
- **The cap is an index bound.** The three lane picks fold the per-account cap into `p.rank >= CASE WHEN <below cap> THEN min ELSE max END`, so at the cap the index range is empty and a take reads a handful of rows however many papers are queued. Ranks are positive integers.
- **Picks never use `OR`.** `take_general` uses `papers_lane`, `take_general_set` uses `papers_set`, `take_sponsor` uses `papers_pick` (`topic_id = ?5`). The sponsor topics come from `meta` rows `topic:<id>` that the cron writes. The paper-count rows (`queue_length`, `done`, `set:*`, `topic:*`) are refreshed once an hour; leases held and the sweeps run on every cron.
- **Feed statements** (`feed_*`, written): `feed_pr_hold` and `feed_pr_return` write a hold before a `pr_open` lease is returned, `feed_done_leases` clears leases of papers that go done, `feed_remove` never deletes a leased paper, and `feed_upsert` never revives a done paper. The 6-hour stale-draft rule is applied by the feed script when it decides which papers an open pull request claims. `papers.rank` must be an integer from 1 to 2^63-2 (a CHECK on the table, and the Worker accepts safe integers of 1 or more).
- **Schema loading.** Load `schema.sql` through D1 migrations, not `exec()`, which splits on newlines. Keep `BEGIN` and `END` in upper case. Trigger support, the upsert inside the trigger and `INSERT ... SELECT ... ON CONFLICT ... RETURNING` have been run on SQLite only, not on D1.
