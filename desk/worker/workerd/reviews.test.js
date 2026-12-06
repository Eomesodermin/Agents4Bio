import { beforeEach, describe, expect, it } from "vitest";
import { Desk, T0, resetDb, seededRandom } from "./helpers.js";

const SECRET = "feed-secret-0123456789-0123456789-0123456789";
const DAY = 86400;

let desk;
beforeEach(async () => {
  await resetDb();
  desk = new Desk({ random: seededRandom(21) });
  desk.env = { ...desk.env, FEED_SECRET: SECRET };
});

const nextOf = (key, body = {}) => desk.call("/v1/next", body, { key });
const apply = (body) => desk.call("/v1/feed", { op: "apply", ...body }, { key: SECRET });
const review = (n, extra = {}) => ({ paper: `PMC${n}`, task: "review", title: `Title ${n}`, contributor: 900, login: "someone", merged_at: T0 - 3600, slots: 2, filed: [], filed_ids: [], bound: "a".repeat(40), ...extra });

describe("review kind selection", () => {
  it("an absent kind behaves as before when no review is overdue, and a fresh review is not offered", async () => {
    await desk.addPaper("PMC1");
    await desk.addReview("PMC50", { mergedAt: T0 - 3600 });
    const a = await desk.addKey(1);
    expect((await nextOf(a)).json).toMatchObject({ paper: "PMC1", set: "starter" });
    expect((await nextOf(a)).json.error).toBe("queue_empty");
  });

  it("an overdue review jumps the queue for any, but not for paper", async () => {
    await desk.addPaper("PMC1");
    await desk.addReview("PMC50", { mergedAt: T0 - DAY - 10 });
    const a = await desk.addKey(1);
    const b = await desk.addKey(2);
    const forPaper = await nextOf(a, { kind: "paper" });
    expect(forPaper.json.paper).toBe("PMC1");
    expect(forPaper.json.kind).toBeUndefined();
    const forAny = await nextOf(b, { kind: "any" });
    expect(forAny.status).toBe(200);
    expect(forAny.json).toMatchObject({ kind: "review", paper: "PMC50", title: "Title of PMC50", beat_every: 1800, expires_at: T0 + 5400, max_until: T0 + 43200 });
    expect(forAny.json.set).toBeUndefined();
  });

  it("an absent kind means paper: an overdue review is never handed to it, and kind any is explicit", async () => {
    await desk.addPaper("PMC1");
    await desk.addPaper("PMC2", { rank: 2 });
    await desk.addReview("PMC50", { mergedAt: T0 - DAY - 10 });
    const a = await desk.addKey(1);
    const absent = (await nextOf(a)).json;
    expect(absent).toMatchObject({ paper: "PMC1", set: "starter" });
    expect(absent.kind).toBeUndefined();
    expect((await nextOf(a, { set: "starter" })).json).toMatchObject({ paper: "PMC2" });
    expect(await desk.rows("SELECT paper_id FROM review_leases")).toEqual([]);
    expect((await nextOf(await desk.addKey(2), { kind: "any", set: "starter" })).json).toMatchObject({ kind: "review", paper: "PMC50" });
  });

  it("the bodies the client sends for review and rerun are accepted", async () => {
    await desk.addReview("PMC50");
    await desk.addReview("PMC51", { task: "rerun" });
    const a = await desk.addKey(1);
    expect((await nextOf(a, { kind: "review" })).json).toMatchObject({ kind: "review", paper: "PMC50" });
    expect((await nextOf(a, { kind: "rerun" })).json).toMatchObject({ kind: "rerun", paper: "PMC51" });
  });

  it("review hands a review of any age, oldest merge first, and never a paper", async () => {
    await desk.addPaper("PMC1");
    await desk.addReview("PMC51", { mergedAt: T0 - 600 });
    await desk.addReview("PMC50", { mergedAt: T0 - 1200 });
    const a = await desk.addKey(1);
    expect((await nextOf(a, { kind: "review" })).json.paper).toBe("PMC50");
    expect((await nextOf(a, { kind: "review" })).json.paper).toBe("PMC51");
    expect((await nextOf(a, { kind: "review" })).json.error).toBe("too_many_leases");
    const b = await desk.addKey(2);
    const none = await nextOf(await desk.addKey(3), { kind: "review", paper: undefined });
    expect(none.json.paper).toBe("PMC50");
    await desk.db.prepare("DELETE FROM reviews").run();
    expect((await nextOf(b, { kind: "review" })).json).toEqual({ error: "queue_empty" });
    expect(await desk.rows("SELECT paper_id FROM leases")).toEqual([]);
  });

  it("refuses an unknown kind and a review request that names a paper or a set", async () => {
    const a = await desk.addKey(1);
    for (const body of [{ kind: "other" }, { kind: 1 }, { kind: null }, { kind: "review", paper: "PMC1" }, { kind: "review", set: "starter" }]) {
      expect((await nextOf(a, body)).status, JSON.stringify(body)).toBe(400);
    }
  });

  it("a named paper is a paper request even with kind any", async () => {
    await desk.addPaper("PMC1");
    await desk.addReview("PMC50", { mergedAt: T0 - DAY - 10 });
    expect((await nextOf(await desk.addKey(1), { kind: "any", paper: "PMC1" })).json.paper).toBe("PMC1");
  });
});

describe("review leases", () => {
  it("never hands a contributor the review of their own paper, under any kind", async () => {
    await desk.addReview("PMC50", { contributor: 7, mergedAt: T0 - DAY - 10 });
    const own = await desk.addKey(7);
    expect((await nextOf(own, { kind: "review" })).json.error).toBe("queue_empty");
    expect((await nextOf(own, { kind: "any" })).json.error).toBe("queue_empty");
    expect((await nextOf(await desk.addKey(8), { kind: "review" })).json.paper).toBe("PMC50");
  });

  it("serves two different reviewers and then no one, and a second request by the same account is refused", async () => {
    await desk.addReview("PMC50");
    const [a, b, c] = [await desk.addKey(1), await desk.addKey(2), await desk.addKey(3)];
    expect((await nextOf(a, { kind: "review" })).json.paper).toBe("PMC50");
    expect((await nextOf(a, { kind: "review" })).json.error).toBe("queue_empty");
    expect((await nextOf(b, { kind: "review" })).json.paper).toBe("PMC50");
    expect((await nextOf(c, { kind: "review" })).json.error).toBe("queue_empty");
    expect(await desk.rows("SELECT gh_id FROM review_leases ORDER BY gh_id")).toEqual([{ gh_id: 1 }, { gh_id: 2 }]);
  });

  it("one open slot means one lease", async () => {
    await desk.addReview("PMC50", { slots: 1 });
    expect((await nextOf(await desk.addKey(1), { kind: "review" })).status).toBe(200);
    expect((await nextOf(await desk.addKey(2), { kind: "review" })).json.error).toBe("queue_empty");
  });

  it("review leases count toward the per-account cap together with paper leases", async () => {
    await desk.addPaper("PMC1");
    await desk.addPaper("PMC2", { rank: 2 });
    await desk.addReview("PMC50");
    const a = await desk.addKey(1);
    expect((await nextOf(a, { kind: "review" })).status).toBe(200);
    expect((await nextOf(a, { kind: "paper" })).status).toBe(200);
    expect((await nextOf(a, { kind: "paper" })).json.error).toBe("too_many_leases");
    expect((await nextOf(a, { kind: "review" })).json.error).toBe("too_many_leases");
    const young = await desk.addKey(2, { createdAt: T0 - 3600 });
    expect((await nextOf(young, { kind: "review" })).status).toBe(200);
    expect((await nextOf(young, { kind: "paper" })).json.error).toBe("too_many_leases");
  });

  it("beat extends a review lease and release holds the review back from that account only", async () => {
    await desk.addReview("PMC50");
    const a = await desk.addKey(1);
    const b = await desk.addKey(2);
    const taken = (await nextOf(a, { kind: "review" })).json;
    desk.now = T0 + 1800;
    expect((await desk.call("/v1/beat", { lease_id: taken.lease_id }, { key: a })).json).toEqual({ expires_at: T0 + 1800 + 5400, max_until: T0 + 43200, pr_confirmed: false });
    expect((await desk.call("/v1/beat", { lease_id: taken.lease_id }, { key: b })).status).toBe(403);
    expect((await desk.call("/v1/release", { lease_id: taken.lease_id }, { key: b })).status).toBe(403);
    expect((await desk.call("/v1/release", { lease_id: taken.lease_id, reason: "blocked" }, { key: a })).json).toEqual({ ok: true });
    expect(await desk.rows("SELECT * FROM review_leases")).toEqual([]);
    expect((await nextOf(a, { kind: "review" })).json.error).toBe("queue_empty");
    expect((await nextOf(b, { kind: "review" })).json.paper).toBe("PMC50");
    expect(await desk.rows("SELECT paper_id FROM holds")).toEqual([{ paper_id: "review:PMC50" }]);
  });

  it("a declined review is not offered to that account again", async () => {
    await desk.addReview("PMC50");
    const a = await desk.addKey(1);
    const taken = (await nextOf(a, { kind: "review" })).json;
    await desk.call("/v1/release", { lease_id: taken.lease_id, reason: "declined" }, { key: a });
    desk.now = T0 + 2 * DAY;
    expect((await nextOf(a, { kind: "review" })).json.error).toBe("queue_empty");
  });

  it("an expired review lease frees its slot after the grace window and becomes a hold at the sweep", async () => {
    await desk.addReview("PMC50", { slots: 1 });
    const a = await desk.addKey(1);
    const b = await desk.addKey(2);
    const taken = (await nextOf(a, { kind: "review" })).json;
    desk.now = T0 + 5400 + 100;
    expect((await nextOf(b, { kind: "review" })).json.error).toBe("queue_empty");
    expect((await desk.call("/v1/beat", { lease_id: taken.lease_id }, { key: a })).status).toBe(410);
    desk.now = T0 + 5400 + 121;
    expect((await nextOf(b, { kind: "review" })).json.paper).toBe("PMC50");
    desk.github = () => new Response("{}", { status: 200 });
    await desk.sweep();
    expect((await desk.rows("SELECT gh_id FROM review_leases")).map((r) => r.gh_id)).toEqual([2]);
    expect((await desk.rows("SELECT paper_id, gh_id FROM holds"))).toEqual([{ paper_id: "review:PMC50", gh_id: 1 }]);
  });

  it("a review and a paper with the same id keep separate holds", async () => {
    await desk.addPaper("PMC50");
    await desk.addReview("PMC50", { contributor: 900 });
    const a = await desk.addKey(1);
    const paper = (await nextOf(a, { kind: "paper" })).json;
    await desk.call("/v1/release", { lease_id: paper.lease_id, reason: "blocked" }, { key: a });
    expect((await nextOf(a, { kind: "review" })).json.paper).toBe("PMC50");
  });
});

describe("review feed", () => {
  it("upserts reviews, reads them back, changes only what differs, and marks them done with their leases", async () => {
    expect((await apply({ review_upsert: [review(50), review(51, { slots: 1 })] })).json.changed).toMatchObject({ review_upserted: 2, review_done: 0 });
    expect((await apply({ review_upsert: [review(50), review(51, { slots: 1 })] })).json.changed.review_upserted).toBe(0);
    expect((await apply({ review_upsert: [review(51, { slots: 2 })] })).json.changed.review_upserted).toBe(1);
    const page = await desk.call("/v1/feed", { op: "reviews" }, { key: SECRET });
    expect(page.json).toEqual({ reviews: [
      { paper: "PMC50", task: "review", title: "Title 50", contributor: 900, login: "someone", merged_at: T0 - 3600, slots: 2, filed: [], filed_ids: [], bound: "a".repeat(40) },
      { paper: "PMC51", task: "review", title: "Title 51", contributor: 900, login: "someone", merged_at: T0 - 3600, slots: 2, filed: [], filed_ids: [], bound: "a".repeat(40) }], more: false });
    const a = await desk.addKey(1);
    await nextOf(a, { kind: "review" });
    const done = await apply({ review_done: [{ paper: "PMC50", task: "review" }] });
    expect(done.json.changed.review_done).toBe(1);
    expect(await desk.rows("SELECT * FROM review_leases")).toEqual([]);
    expect((await apply({ review_upsert: [review(50, { title: "Revived", slots: 1, filed: ["ann", "bob", "cy"], filed_ids: [1, 2, 3] })] })).json.changed.review_upserted).toBe(1);
    expect((await desk.rows("SELECT state, slots, filed FROM reviews WHERE paper_id = 'PMC50'"))[0]).toEqual({ state: "queued", slots: 1, filed: '["ann","bob","cy"]' });
    expect((await desk.call("/v1/feed", { op: "reviews" }, { key: SECRET })).json.reviews.map((r) => r.paper)).toEqual(["PMC50", "PMC51"]);
    await apply({ review_done: [{ paper: "PMC50", task: "review" }] });
    expect((await desk.call("/v1/feed", { op: "reviews" }, { key: SECRET })).json.reviews.map((r) => r.paper)).toEqual(["PMC51"]);
  });

  it("refuses malformed review items and writes nothing", async () => {
    const bads = [
      review(50, { extra: 1 }), review(50, { paper: "PPR1" }), review(50, { title: "" }), review(50, { title: "café" }),
      review(50, { contributor: 0 }), review(50, { contributor: "7" }), review(50, { contributor: 1.5 }),
      review(50, { task: "other" }), review(50, { task: undefined }), review(50, { contributor: null, login: null }), review(50, { contributor: undefined, login: undefined }),
      review(50, { login: "Mixed" }), review(50, { login: "a b" }), review(50, { filed: "ann" }), review(50, { filed: ["Ann"] }),
      review(50, { filed: ["ann", "ann"] }), review(50, { filed: Array.from({ length: 21 }, (_, i) => `u${i}`) }), review(50, { filed: [1] }),
      review(50, { bound: undefined }), review(50, { bound: "" }), review(50, { bound: "A".repeat(40) }), review(50, { bound: "a".repeat(39) }), review(50, { bound: 5 }),
      review(50, { filed_ids: undefined }), review(50, { filed_ids: "7" }), review(50, { filed_ids: [0] }), review(50, { filed_ids: ["7"] }),
      review(50, { filed_ids: [7, 7] }), review(50, { filed_ids: Array.from({ length: 21 }, (_, i) => i + 1) }), review(50, { filed_ids: [1.5] }),
      review(50, { merged_at: 0 }), review(50, { merged_at: 10 ** 10 }), review(50, { merged_at: "1" }),
      review(50, { slots: 0 }), review(50, { slots: 3 }), review(50, { slots: "2" }), null, "PMC50", [],
    ];
    for (const item of bads) expect((await apply({ review_upsert: [item] })).status, JSON.stringify(item)).toBe(400);
    for (const items of [[1], ["PMC1"], [null], [{ paper: "PMC1" }], [{ paper: "PMC1", task: "x" }], [{ paper: "PMC1", task: "review", extra: 1 }]]) expect((await apply({ review_done: items })).status).toBe(400);
    expect((await apply({ review_upsert: review(50) })).status).toBe(400);
    expect((await apply({ review_upsert: [review(50), review(50)] })).status).toBe(400);
    expect((await apply({ review_upsert: [review(50)], review_done: [{ paper: "PMC50", task: "review" }] })).status).toBe(400);
    expect((await apply({ review_upsert: [...Array(481)].map((_, i) => review(1000 + i)) })).status).toBe(413);
    expect(await desk.rows("SELECT * FROM reviews")).toEqual([]);
  });

  it("needs a contributor id, and accepts a missing login, a rerun beside a review of the same paper, and filed logins and ids", async () => {
    for (const item of [review(50, { contributor: undefined }), review(50, { contributor: null })]) expect((await apply({ review_upsert: [item] })).status).toBe(400);
    const rows = [review(50, { login: null }), review(51, { login: undefined }), review(50, { task: "rerun", filed: ["ann"], filed_ids: [41], slots: 1 })];
    expect((await apply({ review_upsert: rows })).json.changed.review_upserted).toBe(3);
    const page = (await desk.call("/v1/feed", { op: "reviews" }, { key: SECRET })).json.reviews;
    expect(page.map((r) => `${r.paper}:${r.task}`)).toEqual(["PMC50:rerun", "PMC50:review", "PMC51:review"]);
    expect(page[0]).toMatchObject({ filed: ["ann"], filed_ids: [41], slots: 1 });
    expect(page[1]).toMatchObject({ contributor: 900, login: null });
    expect(page[2]).toMatchObject({ contributor: 900, login: null });
    const next = await desk.call("/v1/feed", { op: "reviews", after: "PMC50:review" }, { key: SECRET });
    expect(next.json.reviews.map((r) => r.paper)).toEqual(["PMC51"]);
    expect((await desk.call("/v1/feed", { op: "reviews", after: "PMC50" }, { key: SECRET })).status).toBe(400);
    await apply({ review_done: [{ paper: "PMC50", task: "rerun" }] });
    expect((await desk.rows("SELECT paper_id, task, state FROM reviews ORDER BY paper_id, task"))
      .map((r) => `${r.paper_id}:${r.task}:${r.state}`)).toEqual(["PMC50:rerun:done", "PMC50:review:queued", "PMC51:review:queued"]);
  });

  it("stats count open and overdue reviews, leaving out reviews with no free slot", async () => {
    await desk.addReview("PMC50", { mergedAt: T0 - DAY - 5, slots: 1 });
    await desk.addReview("PMC51", { mergedAt: T0 - DAY - 5 });
    await desk.addReview("PMC52", { mergedAt: T0 - 100 });
    await desk.addReview("PMC53", { mergedAt: T0 - DAY - 5, state: "done" });
    await nextOf(await desk.addKey(1), { kind: "review" });
    desk.github = () => new Response("{}", { status: 200 });
    await desk.sweep();
    const stats = (await desk.call("/v1/stats", undefined, { method: "GET" })).json;
    expect(stats).toMatchObject({ reviews_open: 2, reviews_overdue: 1, reruns_open: 0 });
    await desk.addReview("PMC60", { task: "rerun", mergedAt: T0 - DAY - 5 });
    await desk.addReview("PMC61", { task: "rerun", state: "done" });
    desk.now = T0 + 3400;
    await desk.sweep();
    expect((await desk.call("/v1/stats", undefined, { method: "GET" })).json).toMatchObject({ reviews_open: 2, reviews_overdue: 1, reruns_open: 1 });
  });
});

describe("contributor, filed accounts and reruns", () => {
  it("never hands a task to the contributor by login, whatever the case, or by id", async () => {
    await desk.addReview("PMC50", { contributor: 901, login: "ann" });
    await desk.addReview("PMC51", { contributor: 7, login: null, mergedAt: T0 - 10 });
    const byLogin = await desk.addKey(1, { login: "Ann" });
    expect((await nextOf(byLogin, { kind: "review" })).json.paper).toBe("PMC51");
    const byId = await desk.addKey(7, { login: "other" });
    expect((await nextOf(byId, { kind: "review" })).json.paper).toBe("PMC50");
    const neither = await desk.addKey(2, { login: "carol" });
    expect((await nextOf(neither, { kind: "review" })).json.paper).toBe("PMC50");
  });

  it("never hands a task to an account that already filed it, and lower-cases the account login", async () => {
    await desk.addReview("PMC50", { filed: ["bob"], slots: 1 });
    await desk.addReview("PMC51", { filed: ["ann"], slots: 1, mergedAt: T0 - 10 });
    const bob = await desk.addKey(2, { login: "Bob" });
    expect((await nextOf(bob, { kind: "review" })).json.paper).toBe("PMC51");
    const ann = await desk.addKey(1, { login: "ann" });
    expect((await nextOf(ann, { kind: "review" })).json.paper).toBe("PMC50");
    const both = await desk.addKey(3, { login: "carol" });
    expect((await nextOf(both, { kind: "review" })).json.error).toBe("queue_empty");
  });

  it("a rerun is handed out only for kind rerun, with its own kind, and never a review or a paper", async () => {
    await desk.addPaper("PMC1");
    await desk.addReview("PMC50", { task: "rerun", mergedAt: T0 - DAY - 100 });
    await desk.addReview("PMC51", { task: "review", mergedAt: T0 - 100 });
    const a = await desk.addKey(1);
    expect((await nextOf(a, { kind: "any" })).json.paper).toBe("PMC1");
    const b = await desk.addKey(2);
    expect((await nextOf(b, { kind: "review" })).json).toMatchObject({ kind: "review", paper: "PMC51" });
    const c = await desk.addKey(3);
    const rerun = await nextOf(c, { kind: "rerun" });
    expect(rerun.json).toMatchObject({ kind: "rerun", paper: "PMC50", title: "Title of PMC50", beat_every: 1800 });
    expect((await nextOf(c, { kind: "rerun" })).json.error).toBe("queue_empty");
    expect((await nextOf(c, { kind: "paper" })).json.error).toBe("queue_empty");
    const d = await desk.addKey(4);
    expect((await nextOf(d, { kind: "rerun", paper: "PMC1" })).status).toBe(400);
    expect((await nextOf(d, { kind: "rerun", set: "starter" })).status).toBe(400);
  });

  it("an overdue rerun does not jump the queue for any", async () => {
    await desk.addReview("PMC50", { task: "rerun", mergedAt: T0 - 5 * DAY });
    expect((await nextOf(await desk.addKey(1), { kind: "any" })).json.error).toBe("queue_empty");
  });

  it("a review and a rerun of one paper keep separate slots, holds and leases, and one account may take both", async () => {
    await desk.addReview("PMC50", { task: "review", slots: 1 });
    await desk.addReview("PMC50", { task: "rerun", slots: 1 });
    const a = await desk.addKey(1);
    const review = (await nextOf(a, { kind: "review" })).json;
    const rerun = (await nextOf(a, { kind: "rerun" })).json;
    expect([review.kind, rerun.kind]).toEqual(["review", "rerun"]);
    await desk.call("/v1/release", { lease_id: rerun.lease_id, reason: "blocked" }, { key: a });
    expect(await desk.rows("SELECT paper_id FROM holds")).toEqual([{ paper_id: "rerun:PMC50" }]);
    expect((await nextOf(a, { kind: "rerun" })).json.error).toBe("queue_empty");
    expect((await desk.rows("SELECT task FROM review_leases")).map((r) => r.task)).toEqual(["review"]);
  });
});

describe("review lane fixes", () => {
  it("never hands a task to an account that was renamed: the contributor id and the filed ids decide", async () => {
    await desk.addReview("PMC50", { contributor: 1, login: "alice", mergedAt: T0 - 30 });
    await desk.addReview("PMC51", { filed: ["old_name"], filedIds: [2], slots: 1, mergedAt: T0 - 20 });
    const renamedOwner = await desk.addKey(1, { login: "alice2" });
    expect((await nextOf(renamedOwner, { kind: "review" })).json.paper).toBe("PMC51");
    const renamedFiler = await desk.addKey(2, { login: "bob2" });
    expect((await nextOf(renamedFiler, { kind: "review" })).json.paper).toBe("PMC50");
    expect((await nextOf(renamedFiler, { kind: "review" })).json.error).toBe("queue_empty");
  });

  it("a row with no contributor id is never handed out", async () => {
    await desk.addReview("PMC50", { contributor: null, login: "alice" });
    expect((await nextOf(await desk.addKey(1, { login: "alice2" }), { kind: "review" })).json.error).toBe("queue_empty");
  });

  it("removes queued tasks the feed no longer wants, except one with a live lease, and reports the count", async () => {
    await desk.addReview("PMC50", { mergedAt: T0 - 30 });
    await desk.addReview("PMC51", { mergedAt: T0 - 20 });
    await desk.addReview("PMC52", { mergedAt: T0 - 10, state: "done" });
    await nextOf(await desk.addKey(1), { kind: "review" });
    const gone = [{ paper: "PMC50", task: "review" }, { paper: "PMC51", task: "review" }, { paper: "PMC52", task: "review" }, { paper: "PMC53", task: "rerun" }];
    expect((await apply({ review_remove: gone })).json.changed).toMatchObject({ review_removed: 1, review_upserted: 0, review_done: 0 });
    expect((await desk.rows("SELECT paper_id FROM reviews ORDER BY paper_id")).map((r) => r.paper_id)).toEqual(["PMC50", "PMC52"]);
    for (const items of [[1], [{ paper: "PMC1" }], [{ paper: "PMC1", task: "x" }], [{ paper: "PMC1", task: "review", extra: 1 }]]) expect((await apply({ review_remove: items })).status).toBe(400);
    expect((await apply({ review_remove: [{ paper: "PMC50", task: "review" }], review_done: [{ paper: "PMC50", task: "review" }] })).status).toBe(400);
  });

  it("stats count review leases in leases_held", async () => {
    await desk.addReview("PMC50");
    await desk.addPaper("PMC1");
    await nextOf(await desk.addKey(1), { kind: "review" });
    await nextOf(await desk.addKey(2), { kind: "paper" });
    desk.github = () => new Response("{}", { status: 200 });
    await desk.sweep();
    expect((await desk.call("/v1/stats", undefined, { method: "GET" })).json.leases_held).toBe(2);
  });

  it("an empty review queue answers queue_empty and a request for a kind never reaches the paper queue", async () => {
    await desk.addPaper("PMC1");
    const a = await desk.addKey(1);
    expect((await nextOf(a, { kind: "review" })).json).toEqual({ error: "queue_empty" });
    expect((await nextOf(a, { kind: "rerun" })).json).toEqual({ error: "queue_empty" });
    expect(await desk.rows("SELECT * FROM leases")).toEqual([]);
  });
});

describe("bound commit", () => {
  it("is stored with the row, read back, and a changed commit with a new contributor id updates a queued row", async () => {
    await apply({ review_upsert: [review(50)] });
    expect((await apply({ review_upsert: [review(50)] })).json.changed.review_upserted).toBe(0);
    const rebound = review(50, { bound: "b".repeat(40), contributor: 901 });
    expect((await apply({ review_upsert: [rebound] })).json.changed.review_upserted).toBe(1);
    const page = (await desk.call("/v1/feed", { op: "reviews" }, { key: SECRET })).json.reviews;
    expect(page[0]).toMatchObject({ contributor: 901, bound: "b".repeat(40) });
    expect((await nextOf(await desk.addKey(901, { login: "mallory2" }), { kind: "review" })).json.error).toBe("queue_empty");
  });
});
