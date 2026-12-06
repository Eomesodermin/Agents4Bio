# desk Worker

One Cloudflare Worker (`src/index.js`, plain ES module, no runtime dependencies) over a D1 database. Every `/v1/` route is limited per address with Workers rate-limit bindings (`ADDR_LIMIT` 120 a minute for all routes, `VERIFY_ADDR_LIMIT` 10 a minute for `verify`; IPv6 is keyed by its /64, and by its /48 for `verify`), before any GitHub call. `verify` also counts 30 an hour per address in D1 (`counter_bump_capped`; a refused call writes nothing). An account may release 20 leases a day (`release_limit`, 429) and holds at most 20 active declines; a `declined` release past that is a plain 24 h hold. The Worker answers 503 until `GITHUB_REPO` is set, `CHALLENGE_SECRET` has 32 bytes or more and both bindings exist. Routes under `/v1/`: `challenge`, `verify`, `next`, `beat`, `release` (POST, JSON) and `stats` (GET). The desk is advisory: it hands out paper leases and holds no write access to the repository.

All SQL lives in `../statements.sql` and `../schema.sql`. `npm run gen` writes `src/statements.generated.js` and `migrations/0001_schema.sql` from them, and a test fails if either is stale. Run it after editing either SQL file.

Once a database exists, `migrations/0001_schema.sql` is frozen: `wrangler d1 migrations` matches migrations by file name, so a changed 0001 never reaches a database that applied the old one. Schema changes then go in new files, `0002_*.sql` and up. A test pins the checksum of 0001 in `migrations/0001_schema.sha256`. Update that file, and regenerate, only before the first deploy.

## Run the tests
Node 22 and the pinned dev tools (`npm ci --ignore-scripts`):
```
npm test                      # node --test (generated files, hygiene), then vitest on workerd with a local D1
PYTHONPATH=../../src python e2e/client_e2e.py   # the real Python client against `wrangler dev --local`
```
Nothing reaches Cloudflare or GitHub. The GitHub calls are replaced by a fake `fetch` in the tests.

## The feed route
`POST /v1/feed` takes `Authorization: Bearer <FEED_SECRET>` (compared in constant time against the Worker's secret; 401, the same as a wrong secret, until it has 32 bytes or more), a JSON body up to 256 KB, and one of three ops. Only the feed script (`src/a4b/desk_feed.py`, run by `.github/workflows/desk_feed.yml`) calls it.
- `{op: "papers", after}` and `{op: "leases", after}`: queued papers by `paper_id`, and leases with a confirmed pull request by number, 480 at a time, `more` says whether another page follows. At most 480 rows are returned and about 2 rows read per row returned.
- `{op: "apply", upsert, done, remove, return_prs}`: at most 480 items in all (413 `too_many_items` past that), no paper id twice. `upsert` rows (`paper`, `title` of 1 to 300 printable ASCII characters (code points 0x20 to 0x7e, the rule of the client's `_printable`; anything else is a 400), `lane`, `rank` a safe integer of 1 or more, and `set` for the general lane or `topic` for the sponsor lane) write a row only when it is new or a field changed and never revive a `done` paper. `done` clears the paper's lease and marks it done. `remove` deletes queued papers that hold no lease. `return_prs` writes a 24 h hold for each lease with that pull request number and deletes the lease, so the paper is queued again.
- Per item the statements read at most 10 rows and write at most 6 (measured, asserted in `workerd/feed.test.js`), so one request reads at most 4,800 rows and writes at most 2,880. Ids and numbers travel as one JSON text parameter each (`json_each`), in chunks of 120 per statement.
- The feed secret can add and remove queue rows and end leases of papers marked done or returned. It cannot read or create keys.
- Accepted worst case of a leaked feed secret: one `done` request of 480 papers ends the lease of every paper it names, whether or not a pull request exists, and marks them done for good, so about 42 requests use the daily D1 write budget and the whole queue can be marked done. A per-request cap would only multiply the request count, because the per-address limit is the only other bound. To recover, rotate the secret (`npx --no-install wrangler secret put FEED_SECRET` and the `DESK_FEED_SECRET` environment secret in GitHub, to the same new value) and set the wrongly done papers back with `UPDATE papers SET state = 'queued' WHERE state = 'done' AND paper_id IN (...)` in the D1 console, then let the feed run.

## Deploy (owner)
The Worker, the D1 database and the two GitHub environments are set up in this order. Run every local `wrangler` command as `npx --no-install wrangler` from this folder after `npm ci --ignore-scripts`.
1. In Cloudflare, make an account-owned API token scoped to "Specified Workers" for `a4b-desk` plus D1 Edit, and note the account id. Paste neither anywhere but GitHub's environment form in step 3.
2. On the laptop: `npx --no-install wrangler d1 create a4b-desk`. Put the printed database id into `wrangler.toml` (`database_id`) and set `GITHUB_REPO` and `SITE_ORIGIN` there. Merge that change to `main` by reviewed pull request. The deploy workflow refuses while any `REPLACE` placeholder remains.
3. In the repository settings make two environments and add no repository secrets.
   - `desk-deploy`: deployment branches limited to `main`, the owner as required reviewer, secrets `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID`.
   - `desk-feed`: deployment branches limited to `main`, no reviewer, secret `DESK_FEED_SECRET` (a random value of 32 or more bytes). Leave the variable `DESK_ORIGIN` unset for now.
4. Run the workflow "Deploy desk" from `main` and approve it. It tests the Worker, applies the D1 migrations and deploys.
5. On the laptop set the Worker's secrets, each with `npx --no-install wrangler secret put <NAME>`: `CHALLENGE_SECRET` (random, 32+ bytes), `GITHUB_READ_TOKEN` (fine-grained, public read only) and `FEED_SECRET` (the same value as `DESK_FEED_SECRET`). The Worker answers 503 until the first two are set.
6. Open `<workers.dev address>/v1/stats` and check `read_token_ok` is `true` after the next cron (10 minutes).
7. Optional check before the first feed run, from a checkout: `PYTHONPATH=src python -m a4b.desk_feed --dry-run` reads Europe PMC and GitHub, sends nothing to the desk and prints counts.
8. Set the variable `DESK_ORIGIN` of `desk-feed` to the workers.dev origin (`https://...`, no path) and run "Feed desk" once by hand. After the next hourly count refresh `stats` shows the queue. The workflow then runs every 6 hours.
9. Last, in a separate reviewed change, set `DESK_ORIGIN` in `src/a4b/desk_client.py` so `a4b next` uses the desk.
