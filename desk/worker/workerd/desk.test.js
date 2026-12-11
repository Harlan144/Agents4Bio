import { createExecutionContext, createScheduledController, waitOnExecutionContext } from "cloudflare:test";
import { beforeEach, describe, expect, it } from "vitest";
import worker, { handle } from "../src/index.js";
import { CANARY, Desk, HOST, T0, resetDb, seededRandom } from "./helpers.js";

let desk;
beforeEach(async () => {
  await resetDb();
  desk = new Desk({ random: seededRandom(1) });
});

const GRACE = 121;
const nextOf = (key, body = {}, ip) => desk.call("/v1/next", body, { key, ip });

describe("lease lifecycle", () => {
  it("takes, beats, releases, and holds the paper back from the releasing account", async () => {
    await desk.addPaper("PMC1");
    const a = await desk.addKey(1);
    const b = await desk.addKey(2);
    const taken = await nextOf(a, { set: "starter" });
    expect(taken.status).toBe(200);
    expect(taken.json).toMatchObject({ paper: "PMC1", title: "Title of PMC1", set: "starter", beat_every: 1800, expires_at: T0 + 5400, max_until: T0 + 43200 });
    expect(taken.json.lease_id).toMatch(/^[0-9a-f]{32}$/);
    expect(taken.json.topic_label).toBeUndefined();

    desk.now = T0 + 1800;
    const beat = await desk.call("/v1/beat", { lease_id: taken.json.lease_id }, { key: a });
    expect(beat.json).toEqual({ expires_at: T0 + 1800 + 5400, max_until: T0 + 43200, pr_confirmed: false });

    expect((await nextOf(b)).json.error).toBe("queue_empty");
    const released = await desk.call("/v1/release", { lease_id: taken.json.lease_id, reason: "blocked" }, { key: a });
    expect(released).toMatchObject({ status: 200, json: { ok: true } });
    expect(await desk.rows("SELECT * FROM leases")).toEqual([]);
    expect((await nextOf(a)).json.error).toBe("queue_empty");
    expect((await nextOf(b)).json.paper).toBe("PMC1");
  });

  it("a declined paper is never offered to that account again, but is to others", async () => {
    await desk.addPaper("PMC1");
    const a = await desk.addKey(1);
    const b = await desk.addKey(2);
    const lease = (await nextOf(a)).json.lease_id;
    await desk.call("/v1/release", { lease_id: lease, reason: "declined" }, { key: a });
    desk.now = T0 + 5 * 86400;
    expect((await nextOf(a, { paper: "PMC1" })).json.error).toBe("taken");
    expect((await nextOf(b, { paper: "PMC1" })).status).toBe(200);
  });

  it("reports a done paper and an unknown paper by name", async () => {
    await desk.addPaper("PMC1", { state: "done" });
    const a = await desk.addKey(1);
    expect((await nextOf(a, { paper: "PMC1" })).json).toEqual({ error: "done" });
    expect((await nextOf(a, { paper: "PMC2" })).json).toEqual({ error: "no_paper" });
  });
});

describe("races and the cap", () => {
  it("two accounts racing for one paper: one wins", async () => {
    await desk.addPaper("PMC1");
    const [a, b] = [await desk.addKey(1), await desk.addKey(2)];
    const results = await Promise.all([nextOf(a, { paper: "PMC1" }), nextOf(b, { paper: "PMC1" })]);
    expect(results.map((r) => r.status).sort()).toEqual([200, 409]);
    expect(await desk.rows("SELECT * FROM leases")).toHaveLength(1);
  });

  it("ten accounts racing for one paper through next: one wins", async () => {
    await desk.addPaper("PMC1");
    const keys = await Promise.all([...Array(10).keys()].map((i) => desk.addKey(i + 1)));
    const results = await Promise.all(keys.map((k) => nextOf(k)));
    expect(results.filter((r) => r.status === 200)).toHaveLength(1);
  });

  it("one account racing for four papers never gets a third lease", async () => {
    for (let i = 1; i <= 4; i++) await desk.addPaper(`PMC${i}`, { rank: i });
    const a = await desk.addKey(1);
    const results = await Promise.all([...Array(4)].map(() => nextOf(a)));
    expect(results.filter((r) => r.status === 200)).toHaveLength(2);
    expect(results.filter((r) => r.json.error === "too_many_leases")).toHaveLength(2);
    expect(await desk.rows("SELECT * FROM leases WHERE gh_id = 1")).toHaveLength(2);
  });

  it("a young account gets one lease, an established one two", async () => {
    for (let i = 1; i <= 3; i++) await desk.addPaper(`PMC${i}`, { rank: i });
    const young = await desk.addKey(1, { createdAt: T0 - 86400 });
    expect((await nextOf(young)).status).toBe(200);
    expect((await nextOf(young)).json.error).toBe("too_many_leases");
    const old = await desk.addKey(2);
    expect((await nextOf(old)).status).toBe(200);
    expect((await nextOf(old)).status).toBe(200);
    expect((await nextOf(old)).json.error).toBe("too_many_leases");
  });

  it("a young account with a merged entry is treated as established", async () => {
    for (let i = 1; i <= 2; i++) await desk.addPaper(`PMC${i}`, { rank: i });
    const a = await desk.addKey(1, { createdAt: T0 - 86400, merged: 1 });
    expect((await nextOf(a)).status).toBe(200);
    expect((await nextOf(a)).status).toBe(200);
  });

  it("sixty next calls an hour per account, then slow_down", async () => {
    const a = await desk.addKey(1);
    for (let i = 0; i < 60; i++) expect((await nextOf(a)).json.error).toBe("queue_empty");
    const refused = await nextOf(a);
    expect(refused).toMatchObject({ status: 429, json: { error: "slow_down", retry_after: 60 } });
    desk.now += 3600;
    expect((await nextOf(a)).json.error).toBe("queue_empty");
  });
});

describe("picking within a set", () => {
  it("hands out only papers of the requested general set, in rank order, and queue_empty when the set has none", async () => {
    await desk.addPaper("PMC1", { rank: 1, set: "alpha" });
    await desk.addPaper("PMC2", { rank: 2, set: "beta" });
    await desk.addPaper("PMC3", { rank: 3, set: "beta" });
    const [a, b, c] = [await desk.addKey(1), await desk.addKey(2), await desk.addKey(3)];
    expect((await nextOf(a, { set: "beta" })).json).toMatchObject({ paper: "PMC2", set: "beta" });
    expect((await nextOf(b, { set: "beta" })).json.paper).toBe("PMC3");
    expect((await nextOf(c, { set: "gamma" })).json.error).toBe("queue_empty");
    expect((await nextOf(c)).json.paper).toBe("PMC1");
  });
});

describe("expiry, grace window, holds and the 12 h cap", () => {
  it("a paper is takeable 120 s after expiry, and the old holder is then held off for 24 h", async () => {
    await desk.addPaper("PMC1");
    const [a, b] = [await desk.addKey(1), await desk.addKey(2)];
    const lease = (await nextOf(a)).json;
    desk.now = lease.expires_at + 60;
    expect((await nextOf(b, { paper: "PMC1" })).json.error).toBe("taken");
    desk.now = lease.expires_at + GRACE;
    expect((await nextOf(a, { paper: "PMC1" })).json.error).toBe("taken");
    const second = await nextOf(b, { paper: "PMC1" });
    expect(second.status).toBe(200);
    desk.now = second.json.expires_at + GRACE;
    expect((await nextOf(a, { paper: "PMC1" })).status).toBe(409);
    desk.now = lease.expires_at + 86400 + 1;
    expect((await nextOf(a, { paper: "PMC1" })).status).toBe(200);
  });

  it("after the sweep an expired lease becomes a 24 h hold for its account", async () => {
    await desk.addPaper("PMC1");
    const a = await desk.addKey(1);
    const lease = (await nextOf(a)).json;
    desk.now = lease.expires_at + 60;
    await desk.sweep();
    expect(await desk.rows("SELECT * FROM leases")).toHaveLength(1);
    expect((await nextOf(await desk.addKey(2), { paper: "PMC1" })).json.error).toBe("taken");
    desk.now = lease.expires_at + GRACE + 10;
    await desk.sweep();
    expect(await desk.rows("SELECT * FROM leases")).toEqual([]);
    desk.now = lease.expires_at + GRACE + 15;
    expect((await nextOf(a, { paper: "PMC1" })).json.error).toBe("taken");
    desk.now = lease.expires_at + 86400 - 5;
    expect((await nextOf(a, { paper: "PMC1" })).json.error).toBe("taken");
    desk.now = lease.expires_at + 86400 + 5;
    await desk.sweep();
    expect((await nextOf(a, { paper: "PMC1" })).status).toBe(200);
  });

  it("beat after expiry is refused with 410", async () => {
    await desk.addPaper("PMC1");
    const a = await desk.addKey(1);
    const lease = (await nextOf(a)).json;
    desk.now = lease.expires_at;
    expect((await desk.call("/v1/beat", { lease_id: lease.lease_id }, { key: a })).json).toEqual({ error: "lease_expired" });
  });

  it("beat on an unknown lease is 404 and on someone else's lease is 403 without changing it", async () => {
    await desk.addPaper("PMC1");
    const [a, b] = [await desk.addKey(1), await desk.addKey(2)];
    const lease = (await nextOf(a)).json;
    expect((await desk.call("/v1/beat", { lease_id: "0".repeat(32) }, { key: a })).json).toEqual({ error: "no_lease" });
    desk.now += 600;
    expect((await desk.call("/v1/beat", { lease_id: lease.lease_id }, { key: b })).json).toEqual({ error: "not_yours" });
    expect((await desk.rows("SELECT expires_at FROM leases"))[0].expires_at).toBe(lease.expires_at);
  });

  it("release by a non-holder is refused and changes nothing", async () => {
    await desk.addPaper("PMC1");
    const [a, b] = [await desk.addKey(1), await desk.addKey(2)];
    const lease = (await nextOf(a)).json;
    const refused = await desk.call("/v1/release", { lease_id: lease.lease_id, reason: "declined" }, { key: b });
    expect(refused).toMatchObject({ status: 403, json: { error: "not_yours" } });
    expect(await desk.rows("SELECT gh_id FROM leases")).toEqual([{ gh_id: 1 }]);
    expect(await desk.rows("SELECT * FROM declines")).toEqual([]);
    expect(await desk.rows("SELECT * FROM holds")).toEqual([]);
  });

  it("beats stop at the 12 h cap, the lease then lapses, and the account is held for 24 h", async () => {
    await desk.addPaper("PMC1");
    const [a, b] = [await desk.addKey(1), await desk.addKey(2)];
    const lease = (await nextOf(a)).json;
    let last;
    for (let t = 1800; t <= 41400; t += 1800) {
      desk.now = T0 + t;
      last = await desk.call("/v1/beat", { lease_id: lease.lease_id }, { key: a });
      expect(last.json.expires_at).toBeLessThanOrEqual(lease.max_until);
    }
    expect(last.json.expires_at).toBe(lease.max_until);
    desk.now = lease.max_until + 1;
    expect((await desk.call("/v1/beat", { lease_id: lease.lease_id }, { key: a })).status).toBe(410);
    desk.now = lease.max_until + GRACE;
    expect((await nextOf(a, { paper: "PMC1" })).json.error).toBe("taken");
    const taken = await nextOf(b, { paper: "PMC1" });
    expect(taken.status).toBe(200);
    desk.now = lease.max_until + 86400 - 5;
    expect((await nextOf(a, { paper: "PMC1" })).status).toBe(409);
  });
});

describe("pull request proof on beat", () => {
  const pull = (over = {}) => ({ state: "open", title: "PMC1: a paper", head: { ref: "PMC1" }, user: { id: 1 }, ...over });
  const setup = async () => {
    await desk.addPaper("PMC1");
    const a = await desk.addKey(1);
    return { a, lease: (await nextOf(a)).json.lease_id };
  };

  it("confirms an open pull request by the same account that names the paper", async () => {
    const { a, lease } = await setup();
    desk.github = () => new Response(JSON.stringify(pull()), { status: 200 });
    const beat = await desk.call("/v1/beat", { lease_id: lease, pr: 12 }, { key: a });
    expect(beat.json.pr_confirmed).toBe(true);
    expect(desk.githubCalls[0].url).toBe("https://api.github.com/repos/owner/repo/pulls/12");
    expect(desk.githubCalls[0].init.headers["user-agent"]).toBe("Mozilla/5.0");
    expect((await desk.rows("SELECT pr FROM leases"))[0].pr).toBe(12);
  });

  it("refuses another author, a closed pull request, another paper, and gives up after 3 checks", async () => {
    const { a, lease } = await setup();
    for (const body of [pull({ user: { id: 2 } }), pull({ state: "closed" }), pull({ title: "PMC2: x" })]) {
      desk.github = () => new Response(JSON.stringify(body), { status: 200 });
      expect((await desk.call("/v1/beat", { lease_id: lease, pr: 12 }, { key: a })).json.pr_confirmed).toBe(false);
    }
    desk.github = () => new Response(JSON.stringify(pull()), { status: 200 });
    expect((await desk.call("/v1/beat", { lease_id: lease, pr: 12 }, { key: a })).json.pr_confirmed).toBe(false);
    expect(desk.githubCalls).toHaveLength(3);
  });

  it("needs the branch and the title to both name the paper", async () => {
    const { a, lease } = await setup();
    for (const body of [pull({ title: "x" }), pull({ head: { ref: "some-branch" } }), pull({ title: "PMC2: x" }), pull({ head: { ref: "PMC2" } })]) {
      desk.github = () => new Response(JSON.stringify(body), { status: 200 });
      expect((await desk.call("/v1/beat", { lease_id: lease, pr: 12 }, { key: a })).json.pr_confirmed).toBe(false);
    }
    expect(desk.githubCalls).toHaveLength(3);
  });

  it("an unreachable or failing GitHub does not use up the checks, but a missing pull request does", async () => {
    const { a, lease } = await setup();
    const checks = async () => (await desk.rows("SELECT pr_checks FROM leases"))[0].pr_checks;
    for (const status of [500, 429, 500, 429]) {
      desk.github = () => new Response("{}", { status });
      expect((await desk.call("/v1/beat", { lease_id: lease, pr: 12 }, { key: a })).json.pr_confirmed).toBe(false);
      expect(await checks()).toBe(0);
    }
    desk.github = () => { throw new TypeError("network"); };
    await desk.call("/v1/beat", { lease_id: lease, pr: 12 }, { key: a });
    expect(await checks()).toBe(0);
    desk.github = () => new Response("{}", { status: 404 });
    await desk.call("/v1/beat", { lease_id: lease, pr: 12 }, { key: a });
    expect(await checks()).toBe(1);
    desk.github = () => new Response(JSON.stringify(pull()), { status: 200 });
    expect((await desk.call("/v1/beat", { lease_id: lease, pr: 12 }, { key: a })).json.pr_confirmed).toBe(true);
  });

  it("refuses a pull request number that is already on another lease", async () => {
    await desk.addPaper("PMC1");
    await desk.addPaper("PMC2", { rank: 2 });
    const a = await desk.addKey(1);
    const [one, two] = [(await nextOf(a)).json.lease_id, (await nextOf(a)).json.lease_id];
    desk.github = (url) => new Response(JSON.stringify(pull({ title: "PMC2: x", head: { ref: "PMC2" } })), { status: 200 });
    await desk.db.prepare("UPDATE leases SET pr = 12 WHERE lease_id = ?1").bind(one).run();
    expect((await desk.call("/v1/beat", { lease_id: two, pr: 12 }, { key: a })).json.pr_confirmed).toBe(false);
    expect((await desk.rows("SELECT pr FROM leases WHERE lease_id = ?1", two))[0].pr).toBe(null);
  });

  it("answers 409 pr_open when a lease with a pull request is released, and keeps the lease", async () => {
    const { a, lease } = await setup();
    desk.github = () => new Response(JSON.stringify(pull()), { status: 200 });
    await desk.call("/v1/beat", { lease_id: lease, pr: 12 }, { key: a });
    expect(await desk.call("/v1/release", { lease_id: lease }, { key: a })).toMatchObject({ status: 409, json: { error: "pr_open" } });
    expect(await desk.rows("SELECT * FROM leases")).toHaveLength(1);
  });
});

describe("sponsor lane", { timeout: 120000 }, () => {
  const addMany = (rows) => desk.db.batch(rows.map(([id, opts]) =>
    desk.db.prepare("INSERT INTO papers (paper_id, title, lane, topic_id, set_name, rank, state) VALUES (?1, ?2, ?3, ?4, ?5, ?6, 'queued')")
      .bind(id, `Title of ${id}`, opts.lane ?? "general", opts.topic ?? null, "starter", opts.rank)));
  const seed = async () => {
    await addMany([...Array(400)].map((_, i) => [`PMC${100000 + i}`, { rank: i + 1 }]));
    for (const [t, base] of [["t1", 200000], ["t2", 300000], ["t3", 400000]]) {
      await addMany([...Array(150)].map((_, i) => [`PMC${base + i}`, { rank: i + 1, lane: "sponsor", topic: t }]));
    }
    await desk.sweep();
  };
  const draw = async (n) => {
    const out = [];
    for (let g = 1; g <= n; g++) {
      const key = await desk.addKey(g);
      const r = await nextOf(key, {}, `203.0.113.${g}`);
      expect(r.status).toBe(200);
      out.push((await desk.rows("SELECT lane, topic_id FROM papers WHERE paper_id = ?1", r.json.paper))[0]);
      if (out.at(-1).lane === "sponsor") expect(r.json.topic_label).toBe("Priority topic");
    }
    return out;
  };

  it("keeps sponsor draws near half overall and near a quarter per topic with 3 topics", async () => {
    await seed();
    const rows = await draw(200);
    const share = rows.filter((r) => r.lane === "sponsor").length / rows.length;
    expect(share).toBeGreaterThan(0.42);
    expect(share).toBeLessThanOrEqual(0.58);
    for (const t of ["t1", "t2", "t3"]) {
      const s = rows.filter((r) => r.topic_id === t).length / rows.length;
      expect(s).toBeLessThanOrEqual(0.25 + 0.09);
    }
  });

  it("with one topic the sponsor share is a quarter", async () => {
    await addMany([...Array(400)].map((_, i) => [`PMC${100000 + i}`, { rank: i + 1 }]));
    await addMany([...Array(150)].map((_, i) => [`PMC${200000 + i}`, { rank: i + 1, lane: "sponsor", topic: "t1" }]));
    await desk.sweep();
    const rows = await draw(200);
    const share = rows.filter((r) => r.lane === "sponsor").length / rows.length;
    expect(share).toBeGreaterThan(0.17);
    expect(share).toBeLessThan(0.33);
  });

  it("an empty lane is served by the other", async () => {
    await desk.addPaper("PMC1", { lane: "sponsor", topic: "t1" });
    await desk.addPaper("PMC2");
    await desk.sweep();
    const [a, b] = [await desk.addKey(1), await desk.addKey(2)];
    const got = [(await nextOf(a)).json.paper, (await nextOf(b)).json.paper].sort();
    expect(got).toEqual(["PMC1", "PMC2"]);
  });
});

describe("identity", () => {
  const issue = async (login = "Alice") => {
    const c = (await desk.call("/v1/challenge", { login })).json;
    const line = `a4b-desk v1 ${HOST} ${c.nonce}`;
    return { c, line };
  };
  const gists = (...list) => (url) => new Response(JSON.stringify(url.includes("/gists") ? list : { id: 42, created_at: "2015-01-01T00:00:00Z" }), { status: 200 });
  const gist = (description, owner = { login: "Alice", id: 42 }) => ({ description, owner });

  it("issues a key bound to the id and login GitHub reports, and the key leases", async () => {
    const { c, line } = await issue("alice");
    desk.github = gists(gist("someone else's"), gist(line, { login: "Alice", id: 42 }));
    const v = await desk.call("/v1/verify", { login: "alice", challenge_id: c.challenge_id, issued_at: c.issued_at, gh_id: 7, owner: { login: "victim", id: 99 } });
    expect(v.status).toBe(200);
    expect(v.json.key).toMatch(/^[0-9a-f]{64}$/);
    expect(v.json.expires_at).toBe(T0 + 7 * 86400);
    const call = desk.githubCalls[0];
    expect(call.url).toContain("https://api.github.com/users/alice/gists?since=");
    expect(call.init.headers.authorization).toBe("Bearer test-token");
    expect(call.init.headers["user-agent"]).toBe("Mozilla/5.0");
    expect(call.init.redirect).toBe("manual");
    expect(await desk.rows("SELECT gh_id, login FROM accounts")).toEqual([{ gh_id: 42, login: "Alice" }]);
    expect(await desk.rows("SELECT key_hash FROM keys")).toHaveLength(1);
    expect(JSON.stringify(await desk.rows("SELECT * FROM keys"))).not.toContain(v.json.key);

    await desk.addPaper("PMC1");
    const taken = await nextOf(v.json.key, { login: "victim", gh_id: 7, gh: 7 });
    expect(taken.status).toBe(200);
    expect(await desk.rows("SELECT gh_id FROM leases")).toEqual([{ gh_id: 42 }]);
  });

  it("a gist whose owner is another login is refused, whatever the request claims", async () => {
    const { c, line } = await issue("alice");
    desk.github = gists(gist(line, { login: "mallory", id: 666 }));
    const v = await desk.call("/v1/verify", { login: "alice", challenge_id: c.challenge_id, issued_at: c.issued_at, owner: { login: "alice", id: 666 } });
    expect(v).toMatchObject({ status: 404, json: { error: "not_found_yet" } });
    expect(await desk.rows("SELECT * FROM keys")).toEqual([]);
    expect(await desk.rows("SELECT * FROM accounts")).toEqual([]);
  });

  it("a nonce made for one login does not verify another", async () => {
    const { c, line } = await issue("victim");
    desk.github = gists(gist(line, { login: "mallory", id: 666 }));
    const v = await desk.call("/v1/verify", { login: "mallory", challenge_id: c.challenge_id, issued_at: c.issued_at });
    expect(v.status).toBe(404);
  });

  it("a challenge is used once: a second verify is refused and makes no second key", async () => {
    const { c, line } = await issue();
    desk.github = gists(gist(line));
    const body = { login: "Alice", challenge_id: c.challenge_id, issued_at: c.issued_at };
    expect((await desk.call("/v1/verify", body)).status).toBe(200);
    expect(await desk.call("/v1/verify", body)).toMatchObject({ status: 410, json: { error: "challenge_expired" } });
    expect(await desk.rows("SELECT * FROM keys")).toHaveLength(1);
  });

  it("two verifies racing on one challenge give one key", async () => {
    const { c, line } = await issue();
    desk.github = gists(gist(line));
    const body = { login: "Alice", challenge_id: c.challenge_id, issued_at: c.issued_at };
    const results = await Promise.all([desk.call("/v1/verify", body), desk.call("/v1/verify", body)]);
    expect(results.filter((r) => r.status === 200)).toHaveLength(1);
    expect(await desk.rows("SELECT * FROM keys")).toHaveLength(1);
  });

  it("allows five attempts per challenge, then the challenge is dead", async () => {
    const { c, line } = await issue();
    const body = { login: "Alice", challenge_id: c.challenge_id, issued_at: c.issued_at };
    desk.github = gists();
    for (let i = 0; i < 5; i++) expect((await desk.call("/v1/verify", body)).status).toBe(404);
    desk.github = gists(gist(line));
    expect((await desk.call("/v1/verify", body)).status).toBe(410);
  });

  it("refuses an old challenge by the desk's own clock, and a forged issue time finds nothing", async () => {
    const { c, line } = await issue();
    desk.github = gists(gist(line));
    expect((await desk.call("/v1/verify", { login: "Alice", challenge_id: c.challenge_id, issued_at: c.issued_at - 1 })).status).toBe(404);
    desk.now += 601;
    expect((await desk.call("/v1/verify", { login: "Alice", challenge_id: c.challenge_id, issued_at: c.issued_at })).status).toBe(410);
  });

  it("a GitHub failure is a 503 and does not consume the challenge", async () => {
    const { c, line } = await issue();
    const body = { login: "Alice", challenge_id: c.challenge_id, issued_at: c.issued_at };
    desk.github = () => new Response("nope", { status: 403 });
    expect((await desk.call("/v1/verify", body)).json).toEqual({ error: "github_unavailable" });
    desk.github = gists(gist(line));
    expect((await desk.call("/v1/verify", body)).status).toBe(200);
  });

  it("limits keys to five a day per account", async () => {
    desk.github = (url) => new Response(JSON.stringify(url.includes("/gists") ? [gist(desk.line)] : { id: 42, created_at: "2015-01-01T00:00:00Z" }), { status: 200 });
    for (let i = 0; i < 6; i++) {
      const { c, line } = await issue();
      desk.line = line;
      const v = await desk.call("/v1/verify", { login: "Alice", challenge_id: c.challenge_id, issued_at: c.issued_at });
      expect(v.status).toBe(i < 5 ? 200 : 429);
    }
  });

  it("an unknown, expired or malformed key is 401", async () => {
    const stale = await desk.addKey(1);
    for (const key of ["a".repeat(64), "short", undefined]) {
      const r = await desk.call("/v1/next", {}, key ? { key } : {});
      expect(r).toMatchObject({ status: 401, json: { error: "key_invalid" } });
    }
    desk.now = T0 + 8 * 86400;
    expect((await nextOf(stale)).status).toBe(401);
  });
});

describe("input handling", () => {
  let key;
  beforeEach(async () => {
    key = await desk.addKey(1);
  });

  it("refuses an oversized body", async () => {
    const big = JSON.stringify({ set: "x".repeat(3000) });
    expect(await desk.call("/v1/next", undefined, { key, raw: big, headers: { "content-type": "application/json" } })).toMatchObject({ status: 413, json: { error: "too_large" } });
    expect((await desk.call("/v1/next", undefined, { key, raw: "{}", headers: { "content-type": "application/json", "content-length": "99999" } })).status).toBe(413);
  });

  it("refuses malformed JSON, non-objects, other content types and bad methods", async () => {
    const json = { "content-type": "application/json" };
    expect((await desk.call("/v1/next", undefined, { key, raw: "{not json", headers: json })).status).toBe(400);
    expect((await desk.call("/v1/next", undefined, { key, raw: "[1]", headers: json })).status).toBe(400);
    expect((await desk.call("/v1/next", undefined, { key, raw: "null", headers: json })).status).toBe(400);
    expect((await desk.call("/v1/next", undefined, { key, raw: "", headers: json })).status).toBe(400);
    expect((await desk.call("/v1/next", undefined, { key, raw: "{}", headers: { "content-type": "text/plain" } })).status).toBe(415);
    expect((await desk.call("/v1/next", undefined, { key, raw: "{}" })).status).toBe(415);
    expect((await desk.call("/v1/next", undefined, { key, method: "GET" })).status).toBe(405);
    expect((await desk.call("/v1/nothing", {}, { key })).status).toBe(404);
    expect((await desk.call("/v1/constructor", {}, { key })).status).toBe(404);
  });

  it("validates every field strictly", async () => {
    const lid = "a".repeat(32);
    const cases = [
      ["/v1/next", { paper: "pmc1" }], ["/v1/next", { paper: "PMC" }], ["/v1/next", { paper: "PMC1234567890123" }],
      ["/v1/next", { paper: 5 }], ["/v1/next", { set: "bad set!" }], ["/v1/next", { set: "x".repeat(41) }],
      ["/v1/beat", {}], ["/v1/beat", { lease_id: "A".repeat(32) }], ["/v1/beat", { lease_id: lid, pr: -1 }],
      ["/v1/beat", { lease_id: lid, pr: 1.5 }], ["/v1/beat", { lease_id: lid, pr: "12" }],
      ["/v1/release", { lease_id: lid, reason: "other" }], ["/v1/release", { lease_id: 5 }],
      ["/v1/challenge", {}], ["/v1/challenge", { login: "a b" }], ["/v1/challenge", { login: "x".repeat(40) }],
      ["/v1/verify", { login: "alice", challenge_id: "zz", issued_at: T0 }],
      ["/v1/verify", { login: "alice", challenge_id: lid, issued_at: "1" }],
    ];
    for (const [path, body] of cases) {
      const r = await desk.call(path, body, { key });
      expect([path, body, r.status]).toEqual([path, body, 400]);
      expect(r.json).toEqual({ error: "bad_request" });
    }
  });

  it("reflects no caller text and leaks no stack or SQL in any response", async () => {
    const lid = "b".repeat(32);
    const calls = [
      ["/v1/next", { paper: CANARY, set: CANARY, login: CANARY }, key],
      ["/v1/next", { paper: "PMC77", set: CANARY, login: CANARY }, key],
      ["/v1/beat", { lease_id: CANARY, pr: CANARY }, key],
      ["/v1/beat", { lease_id: lid, pr: 4, login: CANARY }, key],
      ["/v1/release", { lease_id: lid, reason: CANARY }, key],
      ["/v1/release", { lease_id: lid, login: CANARY }, key],
      ["/v1/challenge", { login: CANARY + "!" }, undefined],
      ["/v1/verify", { login: CANARY, challenge_id: lid, issued_at: T0 }, undefined],
      ["/v1/verify", { login: "alice", challenge_id: CANARY, issued_at: CANARY }, undefined],
      [`/v1/${CANARY}`, { login: CANARY }, key],
      ["/v1/next", { login: CANARY }, CANARY.padEnd(64, "0")],
    ];
    const seen = [];
    for (const [path, body, k] of calls) {
      const r = await desk.call(path, body, { key: k, headers: { "x-canary": CANARY } });
      seen.push(r);
      expect(r.text).not.toContain(CANARY);
      expect(r.text).not.toMatch(/SELECT|INSERT|UPDATE|\bat \S+:\d+|\bError\b|stack|sqlite|D1_/);
      if (r.json) expect(Object.keys(r.json).every((k2) => ["error", "retry_after", "ok", "paper", "title", "set", "lease_id", "expires_at", "max_until", "beat_every", "pr_confirmed", "challenge_id", "issued_at", "nonce", "expires_in"].includes(k2))).toBe(true);
    }
    const bad = await desk.call("/v1/next", undefined, { key, raw: `{"paper":"${CANARY}`, headers: { "content-type": "application/json" } });
    expect(bad.text).not.toContain(CANARY);
    expect(new Set(seen.filter((r) => r.status === 400).map((r) => r.text))).toEqual(new Set([JSON.stringify({ error: "bad_request" })]));
  });

  it("an internal failure answers with a constant body", async () => {
    await desk.db.prepare("DROP TABLE keys").run();
    const r = await desk.call("/v1/next", {}, { key });
    expect(r).toMatchObject({ status: 500, text: JSON.stringify({ error: "internal" }) });
  });
});

describe("sweep and stats", () => {
  it("stats carries integers, a boolean and set names only, and ignores query strings", async () => {
    await desk.addPaper("PMC1");
    await desk.addPaper("PMC2", { state: "done" });
    await desk.addPaper("PMC3", { set: "ageing" });
    const a = await desk.addKey(1);
    await nextOf(a, { paper: "PMC1" });
    desk.github = () => new Response("{}", { status: 200 });
    await desk.sweep();
    const r = await desk.call("/v1/stats?x=" + CANARY, undefined, { method: "GET" });
    expect(r.status).toBe(200);
    expect(r.json).toEqual({ leases_held: 1, queue_length: 1, done: 1, by_set: { ageing: 1, starter: 1 }, read_token_ok: true, updated_at: T0, reviews_open: 0, reviews_overdue: 0, reruns_open: 0 });
    expect(r.text).not.toContain(CANARY);
    expect(r.headers.get("access-control-allow-origin")).toBe("https://site.example");
    expect(r.headers.get("cache-control")).toBe("public, max-age=60");
    expect((await desk.call("/v1/stats", {}, { method: "POST" })).status).toBe(405);
  });

  it("stats before any sweep is zeros, and a failing read token shows as false", async () => {
    expect((await desk.call("/v1/stats", undefined, { method: "GET" })).json).toEqual({ leases_held: 0, queue_length: 0, done: 0, by_set: {}, read_token_ok: false, updated_at: 0, reviews_open: 0, reviews_overdue: 0, reruns_open: 0 });
    desk.github = () => new Response("{}", { status: 401 });
    await desk.sweep();
    expect((await desk.call("/v1/stats", undefined, { method: "GET" })).json.read_token_ok).toBe(false);
  });

  it("the sweep removes expired keys and keeps live ones", async () => {
    const live = await desk.addKey(1);
    await desk.db.prepare("INSERT INTO keys VALUES ('old', 1, 'lease', ?1, ?2)").bind(T0, T0 + 10).run();
    desk.now = T0 + 100;
    desk.github = () => new Response("{}", { status: 200 });
    await desk.sweep();
    expect((await desk.rows("SELECT key_hash FROM keys")).map((r) => r.key_hash)).toHaveLength(1);
    expect((await nextOf(live)).json.error).toBe("queue_empty");
  });

  it("a set that has emptied loses its count in stats at the next refresh", async () => {
    await desk.addPaper("PMC1", { set: "oldset" });
    desk.github = () => new Response("{}", { status: 200 });
    await desk.sweep();
    expect((await desk.call("/v1/stats", undefined, { method: "GET" })).json.by_set).toEqual({ oldset: 1 });
    await desk.db.prepare("UPDATE papers SET state = 'done'").run();
    desk.now += 3600;
    await desk.sweep();
    expect((await desk.call("/v1/stats", undefined, { method: "GET" })).json.by_set).toEqual({});
  });

  it("the sweep keeps a pull-request lease and drops expired holds, declines, counters and verifies", async () => {
    await desk.addPaper("PMC1");
    const a = await desk.addKey(1);
    const lease = (await nextOf(a)).json.lease_id;
    await desk.db.prepare("UPDATE leases SET pr = 5").run();
    await desk.db.batch([
      desk.db.prepare("INSERT INTO holds VALUES ('PMC9', 1, ?1)").bind(T0 + 10),
      desk.db.prepare("INSERT INTO declines VALUES ('PMC9', 1, ?1)").bind(T0 + 10),
      desk.db.prepare("INSERT INTO verifies (id, expires_at) VALUES ('v', ?1)").bind(T0 + 10),
    ]);
    desk.now = T0 + 100_000;
    desk.github = () => new Response("{}", { status: 200 });
    await desk.sweep();
    expect(await desk.rows("SELECT lease_id FROM leases")).toEqual([{ lease_id: lease }]);
    expect(await desk.rows("SELECT * FROM holds")).toEqual([]);
    expect(await desk.rows("SELECT * FROM declines")).toEqual([]);
    expect(await desk.rows("SELECT * FROM verifies")).toEqual([]);
    expect(await desk.rows("SELECT * FROM counters WHERE expires_at <= ?1", desk.now)).toEqual([]);
  });
});

describe("production wiring", () => {
  const withGlobalFetch = async (stub, body) => {
    const real = globalThis.fetch;
    globalThis.fetch = stub;
    try {
      await body();
    } finally {
      globalThis.fetch = real;
    }
  };

  it("the built-in fetch is called bare when no fake is injected, through handle and through the cron entry", async () => {
    const seen = [];
    await withGlobalFetch(async (url, init) => {
      seen.push({ url: String(url), ua: init?.headers?.["user-agent"] });
      return new Response(JSON.stringify(String(url).includes("/gists") ? [] : { id: 1 }), { status: 200 });
    }, async () => {
      const c = (await desk.call("/v1/challenge", { login: "alice" })).json;
      const bare = new Desk();
      const response = await handle(new Request(`https://${HOST}/v1/verify`, {
        method: "POST", headers: { "content-type": "application/json", "cf-connecting-ip": "203.0.113.7" },
        body: JSON.stringify({ login: "alice", challenge_id: c.challenge_id, issued_at: c.issued_at }),
      }), { ...bare.env, GITHUB_READ_TOKEN: "t" }, { now: () => c.issued_at });
      expect(response.status).toBe(404);
      expect(seen[0].url).toContain("https://api.github.com/users/alice/gists");
      expect(seen[0].ua).toBe("Mozilla/5.0");

      const ctx = createExecutionContext();
      await worker.scheduled(createScheduledController(), { ...desk.env, GITHUB_READ_TOKEN: "t" }, ctx);
      await waitOnExecutionContext(ctx);
      expect(seen.at(-1).url).toBe("https://api.github.com/rate_limit");
      expect(seen.at(-1).ua).toBe("Mozilla/5.0");
      expect((await desk.rows("SELECT v FROM meta WHERE k = 'read_token_ok'"))[0].v).toBe(1);
    });
  });

  it("the default export serves fetch and exposes scheduled", async () => {
    const ctx = createExecutionContext();
    const response = await worker.fetch(new Request(`https://${HOST}/v1/stats`, { headers: { "cf-connecting-ip": "203.0.113.8" } }), desk.env, ctx);
    await waitOnExecutionContext(ctx);
    expect(response.status).toBe(200);
    expect(typeof worker.scheduled).toBe("function");
  });
});
