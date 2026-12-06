-- Named statements for the desk. Each block starts with "-- name:" and "-- params:", then one SQL statement.
-- Parameters are numbered (?1, ?2, ...), the form D1 binds. Times are Unix seconds from the Worker's clock.
-- A statement carries at most 100 parameters (D1's limit on the free plan).
-- The take statements use a 120 s grace window: a lease counts toward the cap, and blocks a takeover, until
-- 120 s after its expires_at, so a take whose bound time arrives out of order cannot see a live lease as expired.
-- A lease with a pull request counts, and holds its paper, for 7 days (604800 s) after granted_at, plus the same grace.
-- The cap sits in the lane picks as a lower bound on p.rank: at the cap the index range is empty, so a take reads a
-- handful of rows however many papers are queued. Ranks are positive integers.

-- name: take_general
-- params: ?1 lease_id, ?2 gh_id, ?3 now, ?4 cap
INSERT INTO leases (paper_id, lease_id, gh_id, granted_at, expires_at, max_until, pr)
SELECT p.paper_id, ?1, ?2, ?3, ?3+5400, ?3+43200, NULL
FROM papers p LEFT JOIN leases l ON l.paper_id = p.paper_id
WHERE p.state = 'queued' AND p.lane = 'general'
  AND (l.paper_id IS NULL OR (l.gh_id <> ?2 AND ((l.pr IS NULL AND l.expires_at <= ?3 - 120)
    OR (l.pr IS NOT NULL AND l.granted_at <= ?3 - 120 - 604800))))
  AND NOT EXISTS (SELECT 1 FROM holds h WHERE h.paper_id = p.paper_id AND h.gh_id = ?2 AND h.until > ?3)
  AND NOT EXISTS (SELECT 1 FROM declines d WHERE d.paper_id = p.paper_id AND d.gh_id = ?2 AND d.until > ?3)
  AND p.rank >= CASE WHEN (SELECT COUNT(*) FROM leases x WHERE x.gh_id = ?2
    AND (x.expires_at > ?3 - 120 OR (x.pr IS NOT NULL AND x.granted_at > ?3 - 120 - 604800))) < ?4
    THEN -9223372036854775808 ELSE 9223372036854775807 END
ORDER BY p.rank LIMIT 1
ON CONFLICT(paper_id) DO UPDATE SET lease_id=excluded.lease_id, gh_id=excluded.gh_id, granted_at=excluded.granted_at,
  expires_at=excluded.expires_at, max_until=excluded.max_until, pr=NULL, pr_checks=0
  WHERE (leases.pr IS NULL AND leases.expires_at <= ?3 - 120)
    OR (leases.pr IS NOT NULL AND leases.granted_at <= ?3 - 120 - 604800)
RETURNING paper_id, lease_id, expires_at, max_until;

-- name: take_general_set
-- params: ?1 lease_id, ?2 gh_id, ?3 now, ?4 cap, ?5 set name
INSERT INTO leases (paper_id, lease_id, gh_id, granted_at, expires_at, max_until, pr)
SELECT p.paper_id, ?1, ?2, ?3, ?3+5400, ?3+43200, NULL
FROM papers p LEFT JOIN leases l ON l.paper_id = p.paper_id
WHERE p.state = 'queued' AND p.lane = 'general' AND p.set_name = ?5
  AND (l.paper_id IS NULL OR (l.gh_id <> ?2 AND ((l.pr IS NULL AND l.expires_at <= ?3 - 120)
    OR (l.pr IS NOT NULL AND l.granted_at <= ?3 - 120 - 604800))))
  AND NOT EXISTS (SELECT 1 FROM holds h WHERE h.paper_id = p.paper_id AND h.gh_id = ?2 AND h.until > ?3)
  AND NOT EXISTS (SELECT 1 FROM declines d WHERE d.paper_id = p.paper_id AND d.gh_id = ?2 AND d.until > ?3)
  AND p.rank >= CASE WHEN (SELECT COUNT(*) FROM leases x WHERE x.gh_id = ?2
    AND (x.expires_at > ?3 - 120 OR (x.pr IS NOT NULL AND x.granted_at > ?3 - 120 - 604800))) < ?4
    THEN -9223372036854775808 ELSE 9223372036854775807 END
ORDER BY p.rank LIMIT 1
ON CONFLICT(paper_id) DO UPDATE SET lease_id=excluded.lease_id, gh_id=excluded.gh_id, granted_at=excluded.granted_at,
  expires_at=excluded.expires_at, max_until=excluded.max_until, pr=NULL, pr_checks=0
  WHERE (leases.pr IS NULL AND leases.expires_at <= ?3 - 120)
    OR (leases.pr IS NOT NULL AND leases.granted_at <= ?3 - 120 - 604800)
RETURNING paper_id, lease_id, expires_at, max_until;

-- name: take_sponsor
-- params: ?1 lease_id, ?2 gh_id, ?3 now, ?4 cap, ?5 topic
INSERT INTO leases (paper_id, lease_id, gh_id, granted_at, expires_at, max_until, pr)
SELECT p.paper_id, ?1, ?2, ?3, ?3+5400, ?3+43200, NULL
FROM papers p LEFT JOIN leases l ON l.paper_id = p.paper_id
WHERE p.state = 'queued' AND p.lane = 'sponsor' AND p.topic_id = ?5
  AND (l.paper_id IS NULL OR (l.gh_id <> ?2 AND ((l.pr IS NULL AND l.expires_at <= ?3 - 120)
    OR (l.pr IS NOT NULL AND l.granted_at <= ?3 - 120 - 604800))))
  AND NOT EXISTS (SELECT 1 FROM holds h WHERE h.paper_id = p.paper_id AND h.gh_id = ?2 AND h.until > ?3)
  AND NOT EXISTS (SELECT 1 FROM declines d WHERE d.paper_id = p.paper_id AND d.gh_id = ?2 AND d.until > ?3)
  AND p.rank >= CASE WHEN (SELECT COUNT(*) FROM leases x WHERE x.gh_id = ?2
    AND (x.expires_at > ?3 - 120 OR (x.pr IS NOT NULL AND x.granted_at > ?3 - 120 - 604800))) < ?4
    THEN -9223372036854775808 ELSE 9223372036854775807 END
ORDER BY p.rank LIMIT 1
ON CONFLICT(paper_id) DO UPDATE SET lease_id=excluded.lease_id, gh_id=excluded.gh_id, granted_at=excluded.granted_at,
  expires_at=excluded.expires_at, max_until=excluded.max_until, pr=NULL, pr_checks=0
  WHERE (leases.pr IS NULL AND leases.expires_at <= ?3 - 120)
    OR (leases.pr IS NOT NULL AND leases.granted_at <= ?3 - 120 - 604800)
RETURNING paper_id, lease_id, expires_at, max_until;

-- name: take_paper
-- params: ?1 lease_id, ?2 gh_id, ?3 now, ?4 cap, ?5 paper_id
INSERT INTO leases (paper_id, lease_id, gh_id, granted_at, expires_at, max_until, pr)
SELECT p.paper_id, ?1, ?2, ?3, ?3+5400, ?3+43200, NULL
FROM papers p LEFT JOIN leases l ON l.paper_id = p.paper_id
WHERE p.state = 'queued' AND p.paper_id = ?5
  AND (l.paper_id IS NULL OR (l.gh_id <> ?2 AND ((l.pr IS NULL AND l.expires_at <= ?3 - 120)
    OR (l.pr IS NOT NULL AND l.granted_at <= ?3 - 120 - 604800))))
  AND NOT EXISTS (SELECT 1 FROM holds h WHERE h.paper_id = p.paper_id AND h.gh_id = ?2 AND h.until > ?3)
  AND NOT EXISTS (SELECT 1 FROM declines d WHERE d.paper_id = p.paper_id AND d.gh_id = ?2 AND d.until > ?3)
  AND (SELECT COUNT(*) FROM leases x WHERE x.gh_id = ?2
    AND (x.expires_at > ?3 - 120 OR (x.pr IS NOT NULL AND x.granted_at > ?3 - 120 - 604800))) < ?4
ORDER BY p.rank LIMIT 1
ON CONFLICT(paper_id) DO UPDATE SET lease_id=excluded.lease_id, gh_id=excluded.gh_id, granted_at=excluded.granted_at,
  expires_at=excluded.expires_at, max_until=excluded.max_until, pr=NULL, pr_checks=0
  WHERE (leases.pr IS NULL AND leases.expires_at <= ?3 - 120)
    OR (leases.pr IS NOT NULL AND leases.granted_at <= ?3 - 120 - 604800)
RETURNING paper_id, lease_id, expires_at, max_until;

-- name: beat
-- params: ?1 lease_id, ?2 gh_id, ?3 now
UPDATE leases SET expires_at = MIN(?3+5400, max_until)
WHERE lease_id = ?1 AND gh_id = ?2 AND expires_at > ?3
RETURNING expires_at, max_until, pr IS NOT NULL AS pr_confirmed;

-- name: pr_check
-- params: ?1 lease_id, ?2 gh_id, ?3 now. Run before each GitHub read; returns a row for at most 3 checks per lease.
UPDATE leases SET pr_checks = pr_checks + 1
WHERE lease_id = ?1 AND gh_id = ?2 AND expires_at > ?3 AND pr IS NULL AND pr_checks < 3
RETURNING paper_id, pr_checks;

-- name: pr_check_refund
-- params: ?1 lease_id, ?2 gh_id. Run when GitHub itself failed, so an outage does not use up the lease's 3 checks.
UPDATE leases SET pr_checks = pr_checks - 1 WHERE lease_id = ?1 AND gh_id = ?2 AND pr IS NULL AND pr_checks > 0;

-- name: mark_pr_open
-- params: ?1 lease_id, ?2 gh_id, ?3 now, ?4 pr number. Run only after GitHub showed an open pull request by this account naming the paper.
UPDATE leases SET pr = CAST(?4 AS INTEGER)
WHERE lease_id = ?1 AND gh_id = ?2 AND expires_at > ?3 AND pr IS NULL AND typeof(?4) IN ('integer', 'real') AND ?4 = CAST(?4 AS INTEGER) AND ?4 > 0
  AND NOT EXISTS (SELECT 1 FROM leases o WHERE o.pr = CAST(?4 AS INTEGER))
RETURNING paper_id, pr;

-- name: release_hold
-- params: ?1 lease_id, ?2 gh_id, ?3 now. Run first: a released live lease cannot be retaken by its account for 24 h.
INSERT OR REPLACE INTO holds (paper_id, gh_id, until)
SELECT paper_id, gh_id, ?3 + 86400 FROM leases
WHERE lease_id = ?1 AND gh_id = ?2 AND pr IS NULL AND expires_at > ?3;

-- name: release_decline
-- params: ?1 lease_id, ?2 gh_id, ?3 now, ?4 most active declines. Run second, only for reason "declined". An account at its most keeps the 24 h hold from release_hold instead.
INSERT OR REPLACE INTO declines (paper_id, gh_id, until)
SELECT paper_id, gh_id, ?3 + 2592000 FROM leases
WHERE lease_id = ?1 AND gh_id = ?2 AND pr IS NULL
  AND (SELECT COUNT(*) FROM declines d WHERE d.gh_id = ?2 AND d.until > ?3) < ?4;

-- name: release_delete
-- params: ?1 lease_id, ?2 gh_id, ?3 now. Run last. An expired row is left in place because it is the account's hold until the sweep.
DELETE FROM leases
WHERE lease_id = ?1 AND gh_id = ?2 AND pr IS NULL AND expires_at > ?3
RETURNING paper_id;

-- name: expire_to_hold
-- params: ?1 now. Sweep step 1: each unproven lease that has expired becomes a hold for its account.
INSERT OR REPLACE INTO holds (paper_id, gh_id, until)
SELECT paper_id, gh_id, expires_at + 86400 FROM leases
WHERE pr IS NULL AND expires_at <= ?1 AND expires_at + 86400 > ?1;

-- name: sweep_leases
-- params: ?1 now. Sweep step 2, after expire_to_hold.
DELETE FROM leases WHERE pr IS NULL AND expires_at <= ?1;

-- name: expire_pr_to_hold
-- params: ?1 now. Sweep step 1: each lease whose pull request has held it for 7 days becomes a 24 h hold, counted from the end of the 7 days.
INSERT OR REPLACE INTO holds (paper_id, gh_id, until)
SELECT paper_id, gh_id, granted_at + 604800 + 86400 FROM leases
WHERE pr IS NOT NULL AND granted_at + 604800 <= ?1 AND granted_at + 604800 + 86400 > ?1;

-- name: sweep_pr_leases
-- params: ?1 now. Sweep step 2, after expire_pr_to_hold.
DELETE FROM leases WHERE pr IS NOT NULL AND granted_at + 604800 <= ?1;

-- name: sweep_holds
-- params: ?1 now
DELETE FROM holds WHERE until <= ?1;

-- name: sweep_declines
-- params: ?1 now
DELETE FROM declines WHERE until <= ?1;

-- name: sweep_counters
-- params: ?1 now
DELETE FROM counters WHERE expires_at <= ?1;

-- name: sweep_verifies
-- params: ?1 now
DELETE FROM verifies WHERE expires_at <= ?1;

-- name: sweep_keys
-- params: ?1 now
DELETE FROM keys WHERE expires_at <= ?1;

-- name: meta_leases_held
-- params: ?1 now
INSERT OR REPLACE INTO meta (k, v)
SELECT 'leases_held', COUNT(*) FROM leases WHERE expires_at > ?1 OR (pr IS NOT NULL AND granted_at > ?1 - 604800);

-- name: meta_queue_length
-- params: ?1 now
INSERT OR REPLACE INTO meta (k, v)
SELECT 'queue_length', COUNT(*) FROM papers p LEFT JOIN leases l ON l.paper_id = p.paper_id
WHERE p.state = 'queued' AND (l.paper_id IS NULL OR (l.pr IS NULL AND l.expires_at <= ?1)
  OR (l.pr IS NOT NULL AND l.granted_at <= ?1 - 604800));

-- name: meta_done
-- params: none
INSERT OR REPLACE INTO meta (k, v) SELECT 'done', COUNT(*) FROM papers WHERE state = 'done';

-- name: meta_clear_sets
-- params: none. Run before meta_by_set so a set that emptied loses its count.
DELETE FROM meta WHERE k >= 'set:' AND k < 'set;';

-- name: meta_by_set
-- params: none
INSERT OR REPLACE INTO meta (k, v)
SELECT 'set:' || set_name, COUNT(*) FROM papers WHERE state = 'queued' AND set_name IS NOT NULL GROUP BY set_name;

-- name: meta_clear_topics
-- params: none. Run before meta_topics.
DELETE FROM meta WHERE k >= 'topic:' AND k < 'topic;';

-- name: meta_topics
-- params: none. One row per sponsor topic with a queued paper, read by `next` instead of the papers table.
INSERT OR REPLACE INTO meta (k, v)
SELECT 'topic:' || topic_id, 1 FROM papers WHERE state = 'queued' AND lane = 'sponsor' AND topic_id IS NOT NULL GROUP BY topic_id;

-- name: meta_counts_at
-- params: ?1 now. Marks the time the paper-count rows were last refreshed.
INSERT OR REPLACE INTO meta (k, v) VALUES ('counts_at', ?1);

-- name: counts_at
-- params: none
SELECT v FROM meta WHERE k = 'counts_at';

-- name: meta_updated
-- params: ?1 now
INSERT OR REPLACE INTO meta (k, v) VALUES ('updated_at', ?1);

-- name: stats
-- params: none. The public stats call reads this and nothing else.
SELECT k, v FROM meta;

-- name: key_lookup
-- params: ?1 key_hash, ?2 now. The account behind a desk key, with the facts the take cap needs.
SELECT k.gh_id, a.created_at, a.merged_count FROM keys k JOIN accounts a ON a.gh_id = k.gh_id
WHERE k.key_hash = ?1 AND k.scope = 'lease' AND k.expires_at > ?2;

-- name: account_upsert
-- params: ?1 gh_id, ?2 login, ?3 github created_at
INSERT INTO accounts (gh_id, login, created_at) VALUES (?1, ?2, ?3)
ON CONFLICT(gh_id) DO UPDATE SET login = excluded.login, created_at = excluded.created_at
RETURNING gh_id;

-- name: key_insert
-- params: ?1 key_hash, ?2 gh_id, ?3 now, ?4 expires_at
INSERT INTO keys (key_hash, gh_id, scope, created_at, expires_at) VALUES (?1, ?2, 'lease', ?3, ?4);

-- name: verify_open
-- params: ?1 challenge id, ?2 expires_at
INSERT OR IGNORE INTO verifies (id, expires_at) VALUES (?1, ?2);

-- name: verify_attempt
-- params: ?1 challenge id, ?2 now. Past 5 attempts, or once used or expired, nothing is returned.
UPDATE verifies SET attempts = attempts + 1
WHERE id = ?1 AND used = 0 AND attempts < 5 AND expires_at > ?2
RETURNING attempts;

-- name: verify_use
-- params: ?1 challenge id. The single winner gets a row.
UPDATE verifies SET used = 1 WHERE id = ?1 AND used = 0 RETURNING id;

-- name: counter_bump
-- params: ?1 key, ?2 expires_at
INSERT INTO counters (k, n, expires_at) VALUES (?1, 1, ?2)
ON CONFLICT(k) DO UPDATE SET n = n + 1
RETURNING n;

-- name: counter_bump_capped
-- params: ?1 key, ?2 expires_at, ?3 most. Returns a row only while the count is below ?3; a refused call writes nothing.
INSERT INTO counters (k, n, expires_at) VALUES (?1, 1, ?2)
ON CONFLICT(k) DO UPDATE SET n = n + 1 WHERE n < ?3
RETURNING n;

-- name: lease_by_id
-- params: ?1 lease_id
SELECT gh_id, expires_at, pr FROM leases WHERE lease_id = ?1;

-- name: lease_count
-- params: ?1 gh_id, ?2 now. Leases that count toward the cap, with the same grace window as the take statements.
SELECT COUNT(*) AS n FROM leases WHERE gh_id = ?1 AND (expires_at > ?2 - 120 OR (pr IS NOT NULL AND granted_at > ?2 - 120 - 604800));

-- name: paper_by_id
-- params: ?1 paper_id
SELECT paper_id, title, lane, topic_id, set_name, state FROM papers WHERE paper_id = ?1;

-- name: active_topics
-- params: none. The sponsor topics the cron found with a queued paper.
SELECT k FROM meta WHERE k >= 'topic:' AND k < 'topic;';

-- name: meta_read_token
-- params: ?1 1 when GitHub accepted the read token, else 0
INSERT OR REPLACE INTO meta (k, v) VALUES ('read_token_ok', ?1);

-- name: feed_papers_page
-- params: ?1 after this paper_id, ?2 page size. Feed read: queued papers in paper_id order, through papers_by_id.
SELECT paper_id, title, lane, topic_id, set_name, rank FROM papers
WHERE state = 'queued' AND paper_id > ?1 ORDER BY paper_id LIMIT ?2;

-- name: feed_pr_leases_page
-- params: ?1 after this pull request number, ?2 page size. Feed read: leases with a confirmed pull request, through leases_by_pr.
SELECT pr, paper_id FROM leases WHERE pr IS NOT NULL AND pr > ?1 ORDER BY pr LIMIT ?2;

-- name: feed_upsert
-- params: ?1 JSON array of {paper, title, lane, topic, set, rank}. Writes a row only when it is new or a field changed, and never touches a done paper.
INSERT INTO papers (paper_id, title, lane, topic_id, set_name, rank, state)
SELECT json_extract(j.value, '$.paper'), json_extract(j.value, '$.title'), json_extract(j.value, '$.lane'),
  json_extract(j.value, '$.topic'), json_extract(j.value, '$.set'), json_extract(j.value, '$.rank'), 'queued'
FROM json_each(?1) j WHERE true
ON CONFLICT(paper_id) DO UPDATE SET title = excluded.title, lane = excluded.lane, topic_id = excluded.topic_id,
  set_name = excluded.set_name, rank = excluded.rank
  WHERE papers.state = 'queued' AND (papers.title IS NOT excluded.title OR papers.lane IS NOT excluded.lane
    OR papers.topic_id IS NOT excluded.topic_id OR papers.set_name IS NOT excluded.set_name OR papers.rank IS NOT excluded.rank);

-- name: feed_done_leases
-- params: ?1 JSON array of paper ids. Run before feed_done: a merged paper holds no lease, so its account can take again.
DELETE FROM leases WHERE paper_id IN (SELECT value FROM json_each(?1));

-- name: feed_done
-- params: ?1 JSON array of paper ids
UPDATE papers SET state = 'done' WHERE state = 'queued' AND paper_id IN (SELECT value FROM json_each(?1));

-- name: feed_remove
-- params: ?1 JSON array of paper ids. A queued paper that holds a lease is left in place (the lease references it).
DELETE FROM papers WHERE state = 'queued' AND paper_id IN (SELECT value FROM json_each(?1))
  AND NOT EXISTS (SELECT 1 FROM leases l WHERE l.paper_id = papers.paper_id);

-- name: feed_pr_hold
-- params: ?1 JSON array of pull request numbers, ?2 now. Run before feed_pr_return: the account that held a returned paper cannot retake it for 24 h.
INSERT INTO holds (paper_id, gh_id, until)
SELECT paper_id, gh_id, ?2 + 86400 FROM leases WHERE pr IN (SELECT value FROM json_each(?1)) AND true
ON CONFLICT(paper_id, gh_id) DO UPDATE SET until = MAX(until, excluded.until);

-- name: feed_pr_return
-- params: ?1 JSON array of pull request numbers. The leased paper is queued again.
DELETE FROM leases WHERE pr IN (SELECT value FROM json_each(?1));
