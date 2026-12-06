import { beforeEach, describe, expect, it } from "vitest";
import { Desk, HOST, T0, meter, resetDb, seededRandom } from "./helpers.js";

let desk;
beforeEach(async () => {
  await resetDb();
  desk = new Desk({ random: seededRandom(3) });
});

const gists = (...list) => (url) => new Response(JSON.stringify(url.includes("/gists") ? list : { id: 42, created_at: "2015-01-01T00:00:00Z" }), { status: 200 });
const verifyBody = (c) => ({ login: "alice", challenge_id: c.challenge_id, issued_at: c.issued_at });
const randomId = () => [...crypto.getRandomValues(new Uint8Array(16))].map((b) => b.toString(16).padStart(2, "0")).join("");

describe("per-address limits", () => {
  it("one address cannot stop another address's enrolment by flooding verify, and the flood stops before the database", async () => {
    const m = meter(desk.env.DB);
    desk.env = { ...desk.env, DB: m.db };
    desk.github = gists();
    const statuses = {};
    for (let i = 0; i < 301; i++) {
      const r = await desk.call("/v1/verify", { login: "nobody", challenge_id: randomId(), issued_at: desk.now }, { ip: "203.0.113.50" });
      statuses[r.status] = (statuses[r.status] ?? 0) + 1;
    }
    expect(statuses[404]).toBeLessThanOrEqual(20);
    expect(statuses[429]).toBeGreaterThanOrEqual(281);
    expect(desk.githubCalls.length).toBeLessThanOrEqual(20);

    m.reset();
    const githubBefore = desk.githubCalls.length;
    const refused = await desk.call("/v1/verify", { login: "nobody", challenge_id: randomId(), issued_at: desk.now }, { ip: "203.0.113.50" });
    expect(refused).toMatchObject({ status: 429, json: { error: "slow_down", retry_after: 60 } });
    expect(m.tally).toMatchObject({ read: 0, written: 0 });
    expect(desk.githubCalls).toHaveLength(githubBefore);

    const c = (await desk.call("/v1/challenge", { login: "alice" })).json;
    desk.github = gists({ description: `a4b-desk v1 ${HOST} ${c.nonce}`, owner: { login: "alice", id: 42 } });
    expect((await desk.call("/v1/verify", verifyBody(c), { ip: "203.0.113.51" })).status).toBe(200);
  });

  it("the global verify ceiling is not reached by a few hundred verifies from different addresses", async () => {
    desk.github = gists();
    for (let i = 0; i < 301; i++) {
      const r = await desk.call("/v1/verify", { login: "nobody", challenge_id: randomId(), issued_at: desk.now }, { ip: `192.0.2.${(i % 250) + 1}` });
      expect(r.status).toBe(404);
    }
  });

  it("every route is limited per address, and addresses are counted separately", async () => {
    const statuses = new Set();
    for (let i = 0; i < 250; i++) statuses.add((await desk.call("/v1/stats", undefined, { method: "GET", ip: "203.0.113.60" })).status);
    expect(statuses).toEqual(new Set([200, 429]));
    expect((await desk.call("/v1/stats", undefined, { method: "GET", ip: "203.0.113.61" })).status).toBe(200);
  });

  it("an IPv6 address is limited by its /64, and an IPv6 neighbour in another /64 is not", async () => {
    const statuses = new Set();
    for (let i = 0; i < 250; i++) statuses.add((await desk.call("/v1/stats", undefined, { method: "GET", ip: `2001:db8:1:2:${i.toString(16)}::1` })).status);
    expect(statuses).toEqual(new Set([200, 429]));
    expect((await desk.call("/v1/stats", undefined, { method: "GET", ip: "2001:db8:1:3::1" })).status).toBe(200);
  });

  it("a request without an address is refused", async () => {
    const response = await desk.call("/v1/stats", undefined, { method: "GET", ip: null });
    expect(response.status).toBe(400);
  });
});

describe("refusing to serve when misconfigured", () => {
  const status = async (env) => {
    desk.env = { ...desk.env, ...env };
    return (await desk.call("/v1/stats", undefined, { method: "GET" })).status;
  };

  it("serves with a real repository, a 32-byte secret and the bindings", async () => {
    expect(await status({})).toBe(200);
  });

  it("refuses while GITHUB_REPO is the placeholder or missing", async () => {
    expect(await status({ GITHUB_REPO: "REPLACE_OWNER/REPLACE_REPO" })).toBe(503);
    expect(await status({ GITHUB_REPO: undefined })).toBe(503);
  });

  it("refuses a CHALLENGE_SECRET under 32 bytes", async () => {
    expect(await status({ CHALLENGE_SECRET: "x".repeat(31) })).toBe(503);
    expect(await status({ CHALLENGE_SECRET: "x".repeat(32) })).toBe(200);
  });

  it("refuses without the rate-limit bindings", async () => {
    expect(await status({ ADDR_LIMIT: undefined })).toBe(503);
  });
});

describe("beat limit", () => {
  it("allows 120 beats an hour per account, then slow_down, and a new hour starts again", async () => {
    await desk.addPaper("PMC1");
    const key = await desk.addKey(1);
    const lease = (await desk.call("/v1/next", {}, { key })).json.lease_id;
    const beat = (n) => desk.call("/v1/beat", { lease_id: lease }, { key, ip: `203.0.113.${100 + (n % 100)}` });
    for (let i = 0; i < 120; i++) expect((await beat(i)).status).toBe(200);
    expect(await beat(120)).toMatchObject({ status: 429, json: { error: "slow_down" } });
    desk.now += 3600;
    expect((await beat(0)).status).toBe(200);
  });
});

describe("pull request leases are bounded to 7 days", () => {
  const DAY = 86400;
  const prLease = async (ghId = 1, paper = "PMC1") => {
    await desk.addPaper(paper);
    const key = await desk.addKey(ghId);
    await desk.call("/v1/next", { paper }, { key });
    await desk.db.prepare("UPDATE leases SET pr = 9 WHERE paper_id = ?1").bind(paper).run();
    await desk.db.prepare("UPDATE keys SET expires_at = ?1").bind(T0 + 100 * DAY).run();
    return key;
  };
  const github = () => { desk.github = () => new Response("{}", { status: 200 }); };

  it("counts toward the cap and holds the paper for 6 days, and not after 7 days plus the grace window", async () => {
    const key = await prLease();
    await desk.addPaper("PMC2", { rank: 2 });
    const other = await desk.addKey(2);
    await desk.db.prepare("UPDATE keys SET expires_at = ?1").bind(T0 + 100 * DAY).run();
    desk.now = T0 + 6 * DAY;
    expect((await desk.call("/v1/next", { paper: "PMC2" }, { key })).status).toBe(200);
    expect((await desk.call("/v1/next", {}, { key })).json.error).toBe("too_many_leases");
    expect((await desk.call("/v1/next", { paper: "PMC1" }, { key: other })).json.error).toBe("taken");

    desk.now = T0 + 7 * DAY + 121;
    const taken = await desk.call("/v1/next", { paper: "PMC1" }, { key: other });
    expect(taken.status).toBe(200);
    expect(await desk.rows("SELECT until FROM holds WHERE paper_id = 'PMC1' AND gh_id = 1")).toEqual([{ until: T0 + 8 * DAY }]);
  });

  it("the sweep ends an old pull request lease, writes the 24 h hold, and frees the account", async () => {
    const key = await prLease();
    await desk.addPaper("PMC2", { rank: 2 });
    github();
    desk.now = T0 + 7 * DAY - 10;
    await desk.sweep();
    expect(await desk.rows("SELECT paper_id FROM leases")).toEqual([{ paper_id: "PMC1" }]);
    desk.now = T0 + 7 * DAY + 121;
    await desk.sweep();
    expect(await desk.rows("SELECT * FROM leases")).toEqual([]);
    expect(await desk.rows("SELECT paper_id, gh_id, until FROM holds")).toEqual([{ paper_id: "PMC1", gh_id: 1, until: T0 + 8 * DAY }]);
    expect((await desk.call("/v1/next", { paper: "PMC1" }, { key })).json.error).toBe("taken");
    expect((await desk.call("/v1/next", { paper: "PMC2" }, { key })).status).toBe(200);
  });

  it("a 60-day-old pull request lease is gone after a sweep and the account can take again", async () => {
    const key = await prLease();
    github();
    desk.now = T0 + 60 * DAY;
    await desk.sweep();
    expect(await desk.rows("SELECT * FROM leases")).toEqual([]);
    expect(await desk.rows("SELECT * FROM holds")).toEqual([]);
    expect((await desk.call("/v1/next", {}, { key })).json.paper).toBe("PMC1");
  });
});
