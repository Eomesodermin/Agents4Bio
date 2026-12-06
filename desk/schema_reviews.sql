CREATE TABLE reviews (
  paper_id TEXT NOT NULL, task TEXT NOT NULL CHECK (task IN ('review','rerun')), title TEXT NOT NULL,
  contributor_id INTEGER, contributor_login TEXT, merged_at INTEGER NOT NULL,
  slots INTEGER NOT NULL CHECK (slots IN (1,2)), filed TEXT NOT NULL DEFAULT '[]', filed_ids TEXT NOT NULL DEFAULT '[]', bound_commit TEXT NOT NULL DEFAULT '', state TEXT NOT NULL CHECK (state IN ('queued','done')),
  PRIMARY KEY (paper_id, task), CHECK (contributor_id IS NOT NULL OR contributor_login IS NOT NULL));
CREATE INDEX reviews_pick ON reviews (state, task, merged_at, paper_id);
CREATE INDEX reviews_by_id ON reviews (state, (paper_id || ':' || task));
CREATE TABLE review_leases (
  paper_id TEXT NOT NULL, task TEXT NOT NULL, gh_id INTEGER NOT NULL, lease_id TEXT NOT NULL UNIQUE,
  granted_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, max_until INTEGER NOT NULL, PRIMARY KEY (paper_id, task, gh_id));
CREATE INDEX review_leases_by_account ON review_leases (gh_id);
CREATE INDEX review_leases_by_expiry ON review_leases (expires_at);
