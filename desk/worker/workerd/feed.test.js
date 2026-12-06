import { beforeEach, describe, expect, it } from "vitest";
import { Desk, T0, meter, resetDb, seededRandom } from "./helpers.js";

const SECRET = "feed-secret-0123456789-0123456789-0123456789";

let desk;
beforeEach(async () => {
  await resetDb();
  desk = new Desk({ random: seededRandom(11) });
  desk.env = { ...desk.env, FEED_SECRET: SECRET };
});

const feed = (body, key = SECRET) => desk.call("/v1/feed", body, { key });
const apply = (body) => feed({ op: "apply", ...body });
const row = (n, extra = {}) => ({ paper: `PMC${n}`, title: `Title ${n}`, lane: "general", set: "starter", rank: n, ...extra });
const rows = (n, start = 1) => [...Array(n)].map((_, i) => row(start + i));
const pull = (paper, id, extra = {}) => ({ state: "open", user: { id }, head: { ref: paper }, title: `${paper}: a title`, ...extra });

describe("feed authentication", () => {
  it("accepts only the feed secret, in constant-time form, and never a desk key", async () => {
    const key = await desk.addKey(1);
    for (const bad of [null, "", "wrong", SECRET + "x", SECRET.slice(1), key]) {
      const r = await feed({ op: "papers" }, bad);
      expect(r.status).toBe(401);
      expect(r.json).toEqual({ error: "feed_forbidden" });
    }
    expect((await feed({ op: "papers" })).status).toBe(200);
    expect((await desk.call("/v1/next", {}, { key: SECRET })).status).toBe(401);
    expect(await desk.rows("SELECT * FROM papers")).toEqual([]);
  });

  it("answers 401 while the feed secret is unset or short, so a caller cannot tell, and the other routes still work", async () => {
    for (const secret of [undefined, "short"]) {
      desk.env = { ...desk.env, FEED_SECRET: secret };
      for (const key of ["short", null]) expect(await feed({ op: "papers" }, key)).toMatchObject({ status: 401, json: { error: "feed_forbidden" } });
    }
    expect((await desk.call("/v1/stats", undefined, { method: "GET" })).status).toBe(200);
  });

  it("refuses a body over 256 KB and the wrong method or media type", async () => {
    const big = { op: "apply", upsert: [], pad: "x".repeat(257 * 1024) };
    expect((await feed(big)).status).toBe(413);
    expect((await desk.call("/v1/feed", undefined, { method: "GET", key: SECRET })).status).toBe(405);
    expect((await desk.call("/v1/feed", undefined, { key: SECRET, raw: "{}", headers: { "content-type": "text/plain" } })).status).toBe(415);
  });
});

describe("feed validation", () => {
  const refused = async (body, status = 400) => {
    expect(await apply(body)).toMatchObject({ status, json: { error: status === 400 ? "bad_request" : "too_many_items" } });
    expect(await desk.rows("SELECT * FROM papers")).toEqual([]);
  };

  it("refuses every malformed row and writes nothing", async () => {
    const bad = [
      row(1, { rank: 0 }), row(1, { rank: -3 }), row(1, { rank: 1.5 }), row(1, { rank: 2 ** 53 }), row(1, { rank: "1" }), row(1, { rank: null }),
      row(1, { paper: "pmc1" }), row(1, { paper: "PMC" }), row(1, { paper: "PMC1234567890123" }), row(1, { paper: "PPR1" }),
      row(1, { title: "" }), row(1, { title: "x".repeat(301) }), row(1, { title: "a\nb" }), row(1, { title: "a‮b" }), row(1, { title: 5 }),
      row(1, { title: "caf\u00e9" }), row(1, { title: "\ud800x" }), row(1, { title: "a\u200bb" }), row(1, { title: "a\ue000b" }), row(1, { title: "a\u007fb" }),
      row(1, { lane: "other" }), row(1, { set: "bad set" }), row(1, { set: undefined }), row(1, { topic: "t1" }), row(1, { extra: 1 }),
      row(1, { lane: "sponsor", set: undefined }), row(1, { lane: "sponsor", set: undefined, topic: "bad topic" }),
      row(1, { lane: "sponsor", topic: "t1" }), "PMC1", null, [],
    ];
    for (const r of bad) await refused({ upsert: [r] });
    await refused({ upsert: [row(1), row(1)] });
    await refused({ upsert: [row(1)], done: ["PMC1"] });
    await refused({ done: ["PMC1"], remove: ["PMC1"] });
    await refused({ done: ["x"] });
    await refused({ remove: [1] });
    await refused({ return_prs: [0] });
    await refused({ return_prs: [1.5] });
    await refused({ return_prs: [4, 4] });
    await refused({ upsert: {} });
    await refused({ unknown: [] });
    await refused({ upsert: rows(481) }, 413);
    await refused({ upsert: rows(400), done: ["PMC1000"], remove: ["PMC1001"], return_prs: [...Array(80).keys()].map((i) => i + 1) }, 413);
  });

  it("takes a sponsor row with a topic and no set, and a rank near the top of the safe range", async () => {
    const r = await apply({ upsert: [{ paper: "PMC5", title: "T", lane: "sponsor", topic: "t1", rank: Number.MAX_SAFE_INTEGER }] });
    expect(r.status).toBe(200);
    expect(await desk.rows("SELECT lane, topic_id, set_name, rank FROM papers")).toEqual([{ lane: "sponsor", topic_id: "t1", set_name: null, rank: Number.MAX_SAFE_INTEGER }]);
  });

  it("the table itself refuses a rank outside 1 to 2^63-2", async () => {
    const insert = (rank) => desk.db.prepare(`INSERT INTO papers VALUES ('PMC9', 't', 'general', NULL, 's', ${rank}, 'queued')`).run();
    for (const rank of ["0", "-1", "9223372036854775807", "1.5"]) await expect(insert(rank)).rejects.toThrow();
    await insert("9223372036854775806");
  });
});

describe("feed writes", () => {
  it("writes a row only when it is new or a field changed, and never revives a done paper", async () => {
    const m = meter(desk.env.DB);
    desk.env = { ...desk.env, DB: m.db };
    expect((await apply({ upsert: rows(50) })).json.changed.upserted).toBe(50);
    m.reset();
    expect((await apply({ upsert: rows(50) })).json).toEqual({ ok: true, changed: { upserted: 0, done: 0, removed: 0, returned: 0, review_upserted: 0, review_done: 0, review_removed: 0 } });
    expect(m.tally.written).toBe(0);
    const edited = rows(50);
    edited[3].title = "New title";
    edited[4].rank = 999;
    edited[5].set = "other";
    expect((await apply({ upsert: edited })).json.changed.upserted).toBe(3);

    await apply({ done: ["PMC7"] });
    expect((await apply({ upsert: [row(7, { title: "Changed" })] })).json.changed.upserted).toBe(0);
    expect(await desk.rows("SELECT state, title FROM papers WHERE paper_id = 'PMC7'")).toEqual([{ state: "done", title: "Title 7" }]);
  });

  it("removes queued papers, keeps one that holds a lease, and leaves done papers alone", async () => {
    await apply({ upsert: rows(4) });
    const a = await desk.addKey(1);
    const taken = (await desk.call("/v1/next", {}, { key: a })).json.paper;
    await apply({ done: ["PMC4"] });
    const r = await apply({ remove: ["PMC1", "PMC2", "PMC3", "PMC4", "PMC99"] });
    expect(r.json.changed.removed).toBe(taken === "PMC4" ? 2 : 2);
    const left = (await desk.rows("SELECT paper_id, state FROM papers ORDER BY paper_id")).map((p) => `${p.paper_id}:${p.state}`);
    expect(left).toEqual([`${taken}:queued`, "PMC4:done"].sort());
  });

  it("an account's lease on a paper that goes done is cleared and the account can take again", async () => {
    await apply({ upsert: rows(3) });
    const a = await desk.addKey(1);
    const one = (await desk.call("/v1/next", { paper: "PMC1" }, { key: a })).json;
    const two = (await desk.call("/v1/next", { paper: "PMC2" }, { key: a })).json;
    expect((await desk.call("/v1/next", {}, { key: a })).json.error).toBe("too_many_leases");
    desk.github = () => new Response(JSON.stringify(pull("PMC1", 1)), { status: 200 });
    expect((await desk.call("/v1/beat", { lease_id: one.lease_id, pr: 12 }, { key: a })).json.pr_confirmed).toBe(true);
    expect((await feed({ op: "leases" })).json).toEqual({ leases: [{ pr: 12, paper: "PMC1" }], more: false });

    const merged = await apply({ done: ["PMC1"] });
    expect(merged.json.changed).toMatchObject({ done: 1 });
    expect(await desk.rows("SELECT paper_id FROM leases")).toEqual([{ paper_id: "PMC2" }]);
    expect((await desk.call("/v1/next", { paper: "PMC1" }, { key: a })).json).toEqual({ error: "done" });
    const again = await desk.call("/v1/next", {}, { key: a });
    expect(again.json.paper).toBe("PMC3");
    expect(two.paper).toBe("PMC2");
  });

  it("a pull request that closed unmerged returns the paper to the queue and holds it back from that account only", async () => {
    await apply({ upsert: rows(2) });
    const a = await desk.addKey(1);
    const b = await desk.addKey(2);
    const lease = (await desk.call("/v1/next", { paper: "PMC1" }, { key: a })).json;
    desk.github = () => new Response(JSON.stringify(pull("PMC1", 1)), { status: 200 });
    await desk.call("/v1/beat", { lease_id: lease.lease_id, pr: 31 }, { key: a });
    expect((await desk.call("/v1/next", { paper: "PMC1" }, { key: b })).json.error).toBe("taken");

    const r = await apply({ return_prs: [31, 32] });
    expect(r.json.changed.returned).toBe(1);
    expect(await desk.rows("SELECT * FROM leases")).toEqual([]);
    expect(await desk.rows("SELECT paper_id, gh_id, until FROM holds")).toEqual([{ paper_id: "PMC1", gh_id: 1, until: T0 + 86400 }]);
    expect((await desk.call("/v1/next", { paper: "PMC1" }, { key: a })).json.error).toBe("taken");
    expect((await desk.call("/v1/next", { paper: "PMC1" }, { key: b })).json.paper).toBe("PMC1");
    expect((await desk.call("/v1/next", { paper: "PMC2" }, { key: a })).json.paper).toBe("PMC2");
  });
});

describe("feed reads", () => {
  it("pages queued papers by paper id and leases by pull request number, 480 at a time", async () => {
    for (let i = 0; i < 2; i++) await apply({ upsert: rows(480, 1 + i * 480) });
    await apply({ done: ["PMC5"] });
    const seen = [];
    let after = "";
    let pages = 0;
    for (;;) {
      const r = (await feed({ op: "papers", after })).json;
      pages++;
      seen.push(...r.papers.map((p) => p.paper));
      expect(r.papers.length).toBeLessThanOrEqual(480);
      if (!r.more) break;
      after = r.papers[r.papers.length - 1].paper;
    }
    expect(pages).toBe(2);
    expect(seen).toHaveLength(959);
    expect(seen).not.toContain("PMC5");
    expect(new Set(seen).size).toBe(959);
    expect((await feed({ op: "papers", after: "PMC" })).status).toBe(400);
    expect((await feed({ op: "papers", after: 5 })).status).toBe(400);
    expect((await feed({ op: "leases", after: -1 })).status).toBe(400);
    expect((await feed({ op: "nothing" })).status).toBe(400);
    expect((await feed({ op: "papers", extra: 1 })).status).toBe(400);
  });
});

describe("rows read and written per feed request", () => {
  const READ_PER_ITEM = 10;
  const WRITTEN_PER_ITEM = 6;

  it("a full request of 480 new rows, 480 changed rows, 480 done, 480 removed or 480 returned stays inside 10 rows read and 6 rows written per item (4,800 and 2,880 a request)", async () => {
    const m = meter(desk.env.DB);
    desk.env = { ...desk.env, DB: m.db };
    const measure = async (body) => {
      m.reset();
      const r = await apply(body);
      expect(r.status).toBe(200);
      return { items: Object.values(body).reduce((n, list) => n + list.length, 0), read: m.tally.read, written: m.tally.written, changed: r.json.changed };
    };
    const results = {};
    results.insert = await measure({ upsert: rows(480) });
    results.update = await measure({ upsert: rows(480).map((r) => ({ ...r, title: `${r.title} v2`, rank: r.rank + 1000 })) });
    results.unchanged = await measure({ upsert: rows(480).map((r) => ({ ...r, title: `${r.title} v2`, rank: r.rank + 1000 })) });
    results.done = await measure({ done: rows(480).map((r) => r.paper) });
    await apply({ upsert: rows(480, 1000) });
    results.remove = await measure({ remove: rows(480, 1000).map((r) => r.paper) });

    await apply({ upsert: rows(40, 5000) });
    const keys = [];
    for (let i = 1; i <= 20; i++) keys.push(await desk.addKey(i));
    desk.github = (url) => {
      const pr = Number(url.split("/").pop());
      return new Response(JSON.stringify(pull(`PMC${5000 + pr}`, pr)), { status: 200 });
    };
    for (let i = 0; i < 20; i++) {
      const lease = (await desk.call("/v1/next", { paper: `PMC${5001 + i}` }, { key: keys[i] })).json;
      expect((await desk.call("/v1/beat", { lease_id: lease.lease_id, pr: i + 1 }, { key: keys[i] })).json.pr_confirmed).toBe(true);
    }
    results.returned = await measure({ return_prs: [...Array(20).keys()].map((i) => i + 1) });

    expect(results.insert.changed.upserted).toBe(480);
    expect(results.update.changed.upserted).toBe(480);
    expect(results.unchanged).toMatchObject({ written: 0, changed: { upserted: 0 } });
    expect(results.done.changed.done).toBe(0 + 480);
    expect(results.remove.changed.removed).toBe(480);
    expect(results.returned.changed.returned).toBe(20);
    for (const [name, r] of Object.entries(results)) {
      expect(r.read, name).toBeLessThanOrEqual(READ_PER_ITEM * r.items);
      expect(r.written, name).toBeLessThanOrEqual(WRITTEN_PER_ITEM * r.items);
    }
    expect(READ_PER_ITEM * 480).toBeLessThanOrEqual(4800);
    expect(WRITTEN_PER_ITEM * 480).toBeLessThanOrEqual(2880);
  });

  it("a list page of 480 papers or leases reads at most 1,000 rows and writes none", async () => {
    const m = meter(desk.env.DB);
    desk.env = { ...desk.env, DB: m.db };
    await apply({ upsert: rows(480) });
    await apply({ done: rows(300, 1000).map((r) => r.paper) });
    m.reset();
    const r = await feed({ op: "papers" });
    expect(r.json.papers).toHaveLength(480);
    expect(m.tally.read).toBeLessThanOrEqual(1000);
    expect(m.tally.written).toBe(0);
    m.reset();
    await feed({ op: "leases" });
    expect(m.tally.read).toBeLessThanOrEqual(1);
    expect(m.tally.written).toBe(0);
  });
});
