CREATE TABLE accounts (gh_id INTEGER PRIMARY KEY, login TEXT NOT NULL, created_at INTEGER NOT NULL, merged_count INTEGER NOT NULL DEFAULT 0);
CREATE TABLE keys (key_hash TEXT PRIMARY KEY, gh_id INTEGER NOT NULL, scope TEXT NOT NULL CHECK (scope IN ('lease','intake')),
  created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL);
CREATE INDEX keys_by_expiry ON keys (expires_at);
CREATE TABLE verifies (id TEXT PRIMARY KEY, attempts INTEGER NOT NULL DEFAULT 0, used INTEGER NOT NULL DEFAULT 0, expires_at INTEGER NOT NULL);
CREATE TABLE papers (
  paper_id TEXT PRIMARY KEY, title TEXT NOT NULL, lane TEXT NOT NULL CHECK (lane IN ('general','sponsor')),
  topic_id TEXT, set_name TEXT, rank INTEGER NOT NULL CHECK (typeof(rank) = 'integer' AND rank >= 1 AND rank < 9223372036854775807), state TEXT NOT NULL CHECK (state IN ('queued','done')));
CREATE INDEX papers_pick ON papers (state, lane, topic_id, rank);
CREATE INDEX papers_lane ON papers (state, lane, rank);
CREATE INDEX papers_set ON papers (state, lane, set_name, rank);
CREATE INDEX papers_by_id ON papers (state, paper_id);
CREATE TABLE leases (
  paper_id TEXT PRIMARY KEY REFERENCES papers, lease_id TEXT NOT NULL UNIQUE, gh_id INTEGER NOT NULL,
  granted_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, max_until INTEGER NOT NULL, pr INTEGER, pr_checks INTEGER NOT NULL DEFAULT 0);
CREATE INDEX leases_by_account ON leases (gh_id);
CREATE INDEX leases_by_pr ON leases (pr);
CREATE TABLE holds (paper_id TEXT NOT NULL, gh_id INTEGER NOT NULL, until INTEGER NOT NULL, PRIMARY KEY (paper_id, gh_id));
CREATE TABLE declines (paper_id TEXT NOT NULL, gh_id INTEGER NOT NULL, until INTEGER NOT NULL, PRIMARY KEY (paper_id, gh_id));
CREATE INDEX holds_by_until ON holds (until);
CREATE INDEX declines_by_until ON declines (until);
CREATE INDEX declines_by_account ON declines (gh_id, until);
CREATE TABLE counters (k TEXT PRIMARY KEY, n INTEGER NOT NULL, expires_at INTEGER NOT NULL);
CREATE TABLE meta (k TEXT PRIMARY KEY, v INTEGER NOT NULL);
CREATE TRIGGER lease_taken_over BEFORE UPDATE OF lease_id ON leases
  BEGIN INSERT INTO holds VALUES (old.paper_id, old.gh_id,
    CASE WHEN old.pr IS NULL THEN old.expires_at + 86400 ELSE old.granted_at + 604800 + 86400 END)
  ON CONFLICT(paper_id, gh_id) DO UPDATE SET until = MAX(until, excluded.until); END;
