import { beforeEach, describe, expect, it } from "vitest";
import { Desk, T0, fillPapers, meter, resetDb, seededRandom } from "./helpers.js";

let desk;
let m;
beforeEach(async () => {
  await resetDb();
  desk = new Desk({ random: seededRandom(5) });
  m = meter(desk.env.DB);
  desk.env = { ...desk.env, DB: m.db };
  desk.github = () => new Response("{}", { status: 200 });
});

const SIZES = [100, 5000];
const MOST_ROWS_PER_NEXT = 40;

async function measure(call) {
  m.reset();
  const result = await call();
  return { result, read: m.tally.read };
}

async function seeded(n) {
  await fillPapers(desk.db, n);
  await fillPapers(desk.db, 20, { lane: "sponsor", topic: "t1", start: 1_000_000 });
}

describe("rows read stay small and do not grow with the queue", () => {
  for (const n of SIZES) {
    it(`next: handed out, nothing to hand out, and at the cap, with ${n} queued papers`, async () => {
      await fillPapers(desk.db, n);
      await desk.sweep();
      const key = await desk.addKey(1);

      const set = await measure(() => desk.call("/v1/next", { set: "starter" }, { key }));
      expect(set.result.status).toBe(200);
      expect(set.read).toBeLessThan(MOST_ROWS_PER_NEXT);

      const none = await measure(() => desk.call("/v1/next", { set: "nosuchset" }, { key }));
      expect(none.result.json.error).toBe("queue_empty");
      expect(none.read).toBeLessThan(MOST_ROWS_PER_NEXT);

      const any = await measure(() => desk.call("/v1/next", {}, { key }));
      expect(any.result.status).toBe(200);
      expect(any.read).toBeLessThan(MOST_ROWS_PER_NEXT);

      const capped = await measure(() => desk.call("/v1/next", {}, { key }));
      expect(capped.result.json.error).toBe("too_many_leases");
      expect(capped.read).toBeLessThan(MOST_ROWS_PER_NEXT);

      const named = await measure(() => desk.call("/v1/next", { paper: `PMC${n}` }, { key }));
      expect(named.result.json.error).toBe("too_many_leases");
      expect(named.read).toBeLessThan(MOST_ROWS_PER_NEXT);
    });

    it(`next with a sponsor topic active, with ${n} queued papers`, async () => {
      await seeded(n);
      await desk.sweep();
      let sponsor = null;
      for (let g = 1; g <= 40 && !sponsor; g++) {
        const key = await desk.addKey(g);
        const { result, read } = await measure(() => desk.call("/v1/next", {}, { key }));
        expect(result.status).toBe(200);
        expect(read).toBeLessThan(MOST_ROWS_PER_NEXT);
        if (result.json.topic_label) sponsor = result;
      }
      expect(sponsor).not.toBeNull();
    });
  }

  it("a cron run outside the hourly count refresh reads the same rows at 100 and 5000 papers", async () => {
    const reads = [];
    for (const n of SIZES) {
      await resetDb();
      await fillPapers(desk.db, n);
      desk.now = T0;
      await desk.sweep();
      desk.now = T0 + 600;
      reads.push((await measure(() => desk.sweep())).read);
    }
    expect(reads[1]).toBeLessThanOrEqual(reads[0] + 5);
  });

  it("the count refresh runs once an hour, and a run in between leaves the counts alone", async () => {
    await fillPapers(desk.db, 10);
    await desk.sweep();
    const stats = async () => (await desk.call("/v1/stats", undefined, { method: "GET" })).json;
    expect((await stats()).queue_length).toBe(10);
    await fillPapers(desk.db, 5, { start: 100 });
    desk.now += 600;
    await desk.sweep();
    expect((await stats()).queue_length).toBe(10);
    desk.now += 3000;
    await desk.sweep();
    expect((await stats()).queue_length).toBe(15);
  });

  it("the hourly refresh reads a bounded number of rows per paper", async () => {
    await fillPapers(desk.db, 5000);
    const { read } = await measure(() => desk.sweep());
    expect(read).toBeLessThan(5000 * 12);
  });
});

const CONCURRENT_NEXT_BOUND = 60 * MOST_ROWS_PER_NEXT;
const SKIPPED_PAPERS_MOST = 80;
const PICK_BOUND = 500;

async function keyFor(id) {
  const key = await desk.addKey(id);
  await desk.db.prepare("UPDATE keys SET expires_at = ?1").bind(T0 + 400 * 86400).run();
  return key;
}

async function leasesOf(ghId) {
  return (await desk.rows("SELECT lease_id FROM leases WHERE gh_id = ?1", ghId)).length;
}

describe("concurrent next calls from one account", () => {
  for (const held of [0, 1, 2]) {
    it(`60 at once holding ${held} lease(s), with 5000 general and 200 sponsor papers: rows read stay small and the cap holds`, async () => {
      await fillPapers(desk.db, 5000);
      await fillPapers(desk.db, 200, { lane: "sponsor", topic: "t1", start: 1_000_000 });
      await desk.sweep();
      const key = await keyFor(1);
      for (let i = 0; i < held; i++) expect((await desk.call("/v1/next", {}, { key, ip: `198.18.9.${i + 1}` })).status).toBe(200);

      m.reset();
      const answers = await Promise.all(Array.from({ length: 60 }, (_, i) => desk.call("/v1/next", {}, { key, ip: `198.18.0.${i + 1}` })));
      const codes = answers.map((r) => r.status);
      expect(codes.filter((c) => c === 200)).toHaveLength(2 - held);
      expect(codes.filter((c) => c === 429)).toHaveLength(60 - (2 - held));
      expect(await leasesOf(1)).toBe(2);
      expect(m.tally.read).toBeLessThan(CONCURRENT_NEXT_BOUND);
    });
  }

  it("a take at the cap reads a handful of rows on each of the three lane statements", async () => {
    await fillPapers(desk.db, 5000);
    await fillPapers(desk.db, 200, { lane: "sponsor", topic: "t1", start: 1_000_000 });
    await desk.sweep();
    const key = await keyFor(1);
    await desk.call("/v1/next", { paper: "PMC1" }, { key });
    await desk.call("/v1/next", { paper: "PMC2" }, { key });
    const { STATEMENTS } = await import("../src/statements.generated.js");
    const params = { take_general: [], take_general_set: ["starter"], take_sponsor: ["t1"] };
    for (const [name, extra] of Object.entries(params)) {
      const run = await desk.db.prepare(STATEMENTS[name]).bind("e".repeat(32), 1, T0, 2, ...extra).all();
      expect(run.results).toHaveLength(0);
      expect(run.meta.rows_read, name).toBeLessThan(10);
    }
  });
});

describe("an account's own holds and declines", () => {
  it("20 releases a day, 20 active declines, and a pick that skips at most 80 papers reads a bounded number of rows", async () => {
    await fillPapers(desk.db, 5000);
    await desk.sweep();
    const key = await keyFor(1);
    const release = async (reason, n) => {
      const taken = await desk.call("/v1/next", {}, { key, ip: `198.19.${n % 250}.${Math.floor(n / 250) + 1}` });
      expect(taken.status).toBe(200);
      return desk.call("/v1/release", { lease_id: taken.json.lease_id, reason }, { key, ip: `198.19.${n % 250}.${Math.floor(n / 250) + 100}` });
    };
    const dayOne = Math.floor(T0 / 86400) * 86400 + 3600;
    desk.now = dayOne;
    for (let i = 0; i < 20; i++) expect((await release("declined", i)).status).toBe(200);
    expect((await release("declined", 20)).json).toEqual({ error: "release_limit" });
    expect((await desk.rows("SELECT COUNT(*) AS n FROM declines"))[0].n).toBe(20);

    desk.now = dayOne + 86400;
    expect((await release("declined", 30)).status).toBe(200);
    expect((await desk.rows("SELECT COUNT(*) AS n FROM declines"))[0].n).toBe(20);
    expect((await desk.rows("SELECT COUNT(*) AS n FROM holds WHERE until > ?1", desk.now))[0].n).toBe(1);

    await desk.db.prepare(`INSERT OR IGNORE INTO holds (paper_id, gh_id, until)
      WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < ?1) SELECT 'PMC' || x, 1, ?2 FROM c`).bind(SKIPPED_PAPERS_MOST, desk.now + 3600).run();
    const active = (await desk.rows("SELECT COUNT(*) AS n FROM (SELECT paper_id FROM holds WHERE gh_id = 1 AND until > ?1 UNION SELECT paper_id FROM declines WHERE gh_id = 1 AND until > ?1)", desk.now))[0].n;
    expect(active).toBeGreaterThanOrEqual(SKIPPED_PAPERS_MOST - 1);
    const { result, read } = await measure(() => desk.call("/v1/next", {}, { key, ip: "198.19.250.1" }));
    expect(result.status).toBe(200);
    expect(read).toBeLessThan(PICK_BOUND);
    expect(read * 1440).toBeLessThan(1_000_000);
  });
});

describe("verify per address", () => {
  const verify = (ip) => desk.call("/v1/verify", { login: "nobody", challenge_id: [...crypto.getRandomValues(new Uint8Array(16))].map((b) => b.toString(16).padStart(2, "0")).join(""), issued_at: desk.now }, { ip });
  const counterKey = async (address) => {
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(address));
    return `verify-address:${[...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("")}:${Math.floor(desk.now / 3600)}`;
  };

  it("an IPv6 /48 shares one hourly count, and a call past 30 an hour is refused with no D1 write and no GitHub call", async () => {
    await verify("2001:db8:5:1::1");
    await verify("2001:db8:5:2::1");
    const key = await counterKey("2001:db8:5/48");
    expect((await desk.rows("SELECT n FROM counters WHERE k = ?1", key))[0].n).toBe(2);

    await desk.db.prepare("UPDATE counters SET n = 30 WHERE k = ?1").bind(key).run();
    m.reset();
    const githubBefore = desk.githubCalls.length;
    const refused = await verify("2001:db8:5:3::1");
    expect(refused).toMatchObject({ status: 429, json: { error: "slow_down", retry_after: 60 } });
    expect(m.tally.written).toBe(0);
    expect(desk.githubCalls).toHaveLength(githubBefore);

    desk.now += 3600;
    expect((await verify("2001:db8:5:3::1")).status).toBe(503);
  });

  it("at the global hourly ceiling a verify is refused and the global count is not written", async () => {
    await verify("198.51.100.5");
    const hour = Math.floor(desk.now / 3600);
    await desk.db.prepare("UPDATE counters SET n = 1500 WHERE k = ?1").bind(`verify:${hour}`).run();
    m.reset();
    const githubBefore = desk.githubCalls.length;
    expect((await verify("198.51.100.6")).status).toBe(429);
    expect(m.tally.written).toBeLessThanOrEqual(2);
    expect((await desk.rows("SELECT n FROM counters WHERE k = ?1", `verify:${hour}`))[0].n).toBe(1500);
    expect(desk.githubCalls).toHaveLength(githubBefore);
  });
});
