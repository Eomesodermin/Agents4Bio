import { env as baseEnv } from "cloudflare:test";
import { SCHEMA } from "../src/statements.generated.js";
import { handle, sweep } from "../src/index.js";

export const T0 = 1_800_000_000;
export const HOST = "desk.example";
export const CANARY = "CANARY-7c1e";

const sha256Hex = async (t) =>
  [...new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(t)))].map((b) => b.toString(16).padStart(2, "0")).join("");

export async function resetDb() {
  const db = baseEnv.DB;
  const objects = (await db.prepare("SELECT type, name FROM sqlite_master WHERE type IN ('trigger','table','index') AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '_cf_%'").all()).results;
  await db.prepare("DROP TABLE IF EXISTS leases").run();
  for (const type of ["trigger", "table"]) {
    for (const o of objects.filter((x) => x.type === type)) await db.prepare(`DROP ${type.toUpperCase()} IF EXISTS ${o.name}`).run();
  }
  for (const s of SCHEMA) await db.prepare(s).run();
}

export function seededRandom(seed) {
  let a = seed >>> 0;
  const word = () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0);
  };
  return (n) => {
    const out = new Uint8Array(n);
    for (let i = 0; i < n; i += 4) new DataView(out.buffer).setUint32(i, word());
    return out;
  };
}

let nextAddress = 0;

export class Desk {
  constructor({ random } = {}) {
    this.ip = `198.51.${Math.floor(nextAddress / 250)}.${(nextAddress++ % 250) + 1}`;
    this.now = T0;
    this.random = random;
    this.githubCalls = [];
    this.github = (url) => new Response("{}", { status: 404 });
    this.env = { ...baseEnv, CHALLENGE_SECRET: "test-secret-0123456789-0123456789-0123456789", GITHUB_READ_TOKEN: "test-token", GITHUB_REPO: "owner/repo", SITE_ORIGIN: "https://site.example" };
    this.deps = {
      now: () => this.now,
      random: random,
      fetch: async (url, init) => {
        this.githubCalls.push({ url: String(url), init });
        return this.github(String(url), init);
      },
    };
  }

  get db() {
    return this.env.DB;
  }

  async call(path, body, { key, method = "POST", raw, headers = {}, ip = this.ip } = {}) {
    const h = { ...headers };
    if (ip !== null) h["cf-connecting-ip"] = ip;
    if (raw === undefined && body !== undefined && !("content-type" in h)) h["content-type"] = "application/json";
    if (key) h.authorization = `Bearer ${key}`;
    const init = { method, headers: h };
    if (method !== "GET") init.body = raw !== undefined ? raw : JSON.stringify(body ?? {});
    const response = await handle(new Request(`https://${HOST}${path}`, init), this.env, this.deps);
    const text = await response.text();
    let json = null;
    try {
      json = JSON.parse(text);
    } catch {
      json = null;
    }
    return { status: response.status, json, text, headers: response.headers };
  }

  sweep() {
    return sweep(this.env, this.deps);
  }

  async addKey(ghId, { login = `user${ghId}`, createdAt = T0 - 400 * 86400, merged = 0 } = {}) {
    const key = [...(this.random ? this.random(32) : crypto.getRandomValues(new Uint8Array(32)))].map((b) => b.toString(16).padStart(2, "0")).join("");
    await this.db.batch([
      this.db.prepare("INSERT OR REPLACE INTO accounts (gh_id, login, created_at, merged_count) VALUES (?1, ?2, ?3, ?4)").bind(ghId, login, createdAt, merged),
      this.db.prepare("INSERT INTO keys (key_hash, gh_id, scope, created_at, expires_at) VALUES (?1, ?2, 'lease', ?3, ?4)").bind(await sha256Hex(key), ghId, T0, T0 + 7 * 86400),
    ]);
    return key;
  }

  async addPaper(id, { rank = 1, lane = "general", topic = null, set = "starter", state = "queued" } = {}) {
    await this.db.prepare("INSERT INTO papers (paper_id, title, lane, topic_id, set_name, rank, state) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)")
      .bind(id, `Title of ${id}`, lane, topic, set, rank, state).run();
  }

  async addReview(id, { task = "review", contributor = 900, login = null, mergedAt = T0 - 3600, slots = 2, filed = [], filedIds = [], bound = "", state = "queued" } = {}) {
    await this.db.prepare("INSERT INTO reviews (paper_id, task, title, contributor_id, contributor_login, merged_at, slots, filed, filed_ids, bound_commit, state) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11)")
      .bind(id, task, `Title of ${id}`, contributor, login, mergedAt, slots, JSON.stringify(filed), JSON.stringify(filedIds), bound, state).run();
  }

  async rows(sql, ...params) {
    return (await this.db.prepare(sql).bind(...params).all()).results;
  }
}

export function meter(db) {
  const tally = { read: 0, written: 0 };
  const note = (meta) => {
    tally.read += meta.rows_read;
    tally.written += meta.rows_written;
  };
  const wrap = (stmt) => ({
    _inner: stmt,
    bind: (...p) => wrap(stmt.bind(...p)),
    first: async () => {
      const r = await stmt.all();
      note(r.meta);
      return r.results[0] ?? null;
    },
    all: async () => {
      const r = await stmt.all();
      note(r.meta);
      return r;
    },
    run: async () => {
      const r = await stmt.run();
      note(r.meta);
      return r;
    },
  });
  return {
    db: {
      prepare: (sql) => wrap(db.prepare(sql)),
      batch: async (stmts) => {
        const out = await db.batch(stmts.map((s) => s._inner));
        out.forEach((r) => note(r.meta));
        return out;
      },
    },
    tally,
    reset: () => {
      tally.read = 0;
      tally.written = 0;
    },
  };
}

export async function fillPapers(db, n, { lane = "general", topic = null, set = "starter", start = 1 } = {}) {
  await db.prepare(`INSERT INTO papers (paper_id, title, lane, topic_id, set_name, rank, state)
    WITH RECURSIVE c(x) AS (SELECT ?1 UNION ALL SELECT x + 1 FROM c WHERE x < ?2)
    SELECT 'PMC' || CAST(x AS INTEGER), 'Title ' || CAST(x AS INTEGER), ?3, ?4, ?5, x, 'queued' FROM c`).bind(start, start + n - 1, lane, topic, set).run();
}
