import { STATEMENTS } from "./statements.generated.js";

const MAX_BODY = 2048;
const FEED_MAX_BODY = 256 * 1024;
const FEED_MAX_ITEMS = 480;
const FEED_CHUNK = 120;
const FEED_TITLE_MAX = 300;
const FILED_MAX = 20;
const BEAT_EVERY = 1800;
const CHALLENGE_TTL = 600;
const GRACE = 120;
const KEY_TTL = 7 * 86400;
const YOUNG_ACCOUNT = 3 * 86400;
const NEXT_PER_HOUR = 60;
const VERIFY_PER_HOUR = 600;
const VERIFY_PER_ADDRESS_HOUR = 30;
const RELEASES_PER_DAY = 20;
const MOST_DECLINES = 20;
const BEAT_PER_HOUR = 120;
const COUNTS_EVERY = 3300;
const KEYS_PER_DAY = 5;
const GITHUB_MAX_BYTES = 1_000_000;
const GITHUB_TIMEOUT_MS = 5000;
const SPONSOR_SHARE = 0.5;
const TOPIC_SHARE = 0.25;
const SPONSOR_LABEL = "Priority topic";
const REVIEW_OVERDUE = 86400;
const KINDS = ["paper", "review", "rerun", "any"];
const TASK = /^(review|rerun)$/;
const LOWER_LOGIN = /^[a-z0-9-]{1,39}$/;

const PAPER = /^PMC[0-9]{1,12}$/;
const LOGIN = /^[A-Za-z0-9-]{1,39}$/;
const SET_NAME = /^[A-Za-z0-9_-]{1,40}$/;
const HEX32 = /^[0-9a-f]{32}$/;
const HEX64 = /^[0-9a-f]{64}$/;
const FEED_TITLE = /^[\x20-\x7e]+$/;
const TITLE_PMCID = /^((?:PMC|PPR)[0-9]{1,12}):/;

class HttpError extends Error {
  constructor(status, code, retryAfter) {
    super(code);
    this.status = status;
    this.code = code;
    this.retryAfter = retryAfter;
  }
}

class GithubError extends Error {
  constructor(message, refund = false) {
    super(message);
    this.refund = refund;
  }
}

const bad = () => new HttpError(400, "bad_request");

function reply(status, body, extra = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json", "cache-control": "no-store", "x-content-type-options": "nosniff", ...extra },
  });
}

function errorReply(e) {
  if (!(e instanceof HttpError)) {
    console.error(e instanceof Error ? e.name : "non-error thrown");
    return reply(500, { error: "internal" });
  }
  const body = { error: e.code };
  if (e.retryAfter !== undefined) body.retry_after = e.retryAfter;
  return reply(e.status, body);
}

const randomBytes = (ctx, n) => (ctx.random ? ctx.random(n) : crypto.getRandomValues(new Uint8Array(n)));

const hex = (bytes) => [...new Uint8Array(bytes)].map((b) => b.toString(16).padStart(2, "0")).join("");

async function sha256Hex(text) {
  return hex(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text)));
}

async function hmacHex(secret, text) {
  const key = await crypto.subtle.importKey("raw", new TextEncoder().encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return hex(await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(text)));
}

async function readJson(request, limit = MAX_BODY) {
  if (!(request.headers.get("content-type") || "").toLowerCase().startsWith("application/json")) throw new HttpError(415, "unsupported_media_type");
  const declared = request.headers.get("content-length");
  if (declared !== null && !(Number(declared) <= limit)) throw new HttpError(413, "too_large");
  const chunks = [];
  let size = 0;
  if (request.body) {
    const reader = request.body.getReader();
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.length;
      if (size > limit) {
        await reader.cancel();
        throw new HttpError(413, "too_large");
      }
      chunks.push(value);
    }
  }
  const all = new Uint8Array(size);
  let at = 0;
  for (const c of chunks) {
    all.set(c, at);
    at += c.length;
  }
  let data;
  try {
    data = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(all));
  } catch {
    throw bad();
  }
  if (data === null || typeof data !== "object" || Array.isArray(data)) throw bad();
  return data;
}

export function addressKey(ip, groupCount = 4) {
  if (typeof ip !== "string" || ip.length === 0 || ip.length > 45) throw bad();
  if (!ip.includes(":")) return ip;
  const mapped = /^::ffff:([0-9]{1,3}(?:\.[0-9]{1,3}){3})$/i.exec(ip);
  if (mapped) return mapped[1];
  const parts = ip.toLowerCase().split("::");
  if (parts.length > 2) throw bad();
  const side = (text) => (text === "" ? [] : text.split(":"));
  const [head, tail] = [side(parts[0]), parts.length === 2 ? side(parts[1]) : []];
  const groups = parts.length === 2 ? [...head, ...Array(8 - head.length - tail.length).fill("0"), ...tail] : head;
  if (groups.length !== 8 || !groups.every((g) => /^[0-9a-f]{1,4}$/.test(g))) throw bad();
  return `${groups.slice(0, groupCount).map((g) => parseInt(g, 16).toString(16)).join(":")}/${groupCount * 16}`;
}

function configProblem(env) {
  if (typeof env.GITHUB_REPO !== "string" || !/^(?!REPLACE)[A-Za-z0-9_.-]+\/(?!REPLACE)[A-Za-z0-9_.-]+$/.test(env.GITHUB_REPO)) return "GITHUB_REPO is not set";
  if (typeof env.CHALLENGE_SECRET !== "string" || new TextEncoder().encode(env.CHALLENGE_SECRET).length < 32) return "CHALLENGE_SECRET is shorter than 32 bytes";
  if (typeof env.ADDR_LIMIT?.limit !== "function" || typeof env.VERIFY_ADDR_LIMIT?.limit !== "function") return "rate-limit bindings are missing";
  return null;
}

async function limitAddress(ctx, request, path) {
  const key = addressKey(request.headers.get("cf-connecting-ip"));
  if (!(await ctx.env.ADDR_LIMIT.limit({ key })).success) throw new HttpError(429, "slow_down", 60);
  if (path !== "/v1/verify") return;
  const verifyKey = addressKey(request.headers.get("cf-connecting-ip"), 3);
  if (!(await ctx.env.VERIFY_ADDR_LIMIT.limit({ key: verifyKey })).success) throw new HttpError(429, "slow_down", 60);
  const counted = await first(ctx, "counter_bump_capped", `verify-address:${await sha256Hex(verifyKey)}:${Math.floor(ctx.now / 3600)}`, ctx.now + 7200, VERIFY_PER_ADDRESS_HOUR);
  if (!counted) throw new HttpError(429, "slow_down", 60);
}

const first = (ctx, name, ...params) => ctx.db.prepare(STATEMENTS[name]).bind(...params).first();
const stmt = (ctx, name, ...params) => ctx.db.prepare(STATEMENTS[name]).bind(...params);

async function counter(ctx, key, ttl) {
  return (await first(ctx, "counter_bump", key, ctx.now + ttl)).n;
}

async function github(ctx, path) {
  let response;
  try {
    response = await ctx.fetch(`https://api.github.com${path}`, {
      headers: {
        authorization: `Bearer ${ctx.env.GITHUB_READ_TOKEN}`,
        accept: "application/vnd.github+json",
        "user-agent": "Mozilla/5.0",
        "x-github-api-version": "2022-11-28",
      },
      redirect: "manual",
      signal: AbortSignal.timeout(GITHUB_TIMEOUT_MS),
    });
  } catch (e) {
    console.error("github request failed:", e instanceof Error ? e.name : "non-error thrown");
    throw new GithubError("github unreachable", true);
  }
  if (response.status !== 200) throw new GithubError("github refused", response.status === 429 || response.status >= 500);
  const text = await response.text();
  if (text.length > GITHUB_MAX_BYTES) throw new GithubError("github answer too large");
  try {
    return JSON.parse(text);
  } catch {
    throw new GithubError("github answer is not JSON");
  }
}

function isoSeconds(seconds) {
  return new Date(seconds * 1000).toISOString().replace(/\.\d{3}Z$/, "Z");
}

async function nonceFor(ctx, login, challengeId, issuedAt) {
  return hmacHex(ctx.env.CHALLENGE_SECRET, `${login}|${challengeId}|${issuedAt}`);
}

async function challenge(ctx, body) {
  if (typeof body.login !== "string" || !LOGIN.test(body.login)) throw bad();
  const login = body.login.toLowerCase();
  const challengeId = hex(randomBytes(ctx, 16));
  return reply(200, {
    challenge_id: challengeId, issued_at: ctx.now,
    nonce: await nonceFor(ctx, login, challengeId, ctx.now), expires_in: CHALLENGE_TTL,
  });
}

async function verify(ctx, body) {
  if (typeof body.login !== "string" || !LOGIN.test(body.login)) throw bad();
  if (typeof body.challenge_id !== "string" || !HEX32.test(body.challenge_id)) throw bad();
  if (!Number.isSafeInteger(body.issued_at) || body.issued_at <= 0) throw bad();
  const login = body.login.toLowerCase();
  const issuedAt = body.issued_at;
  if (issuedAt > ctx.now || ctx.now - issuedAt > CHALLENGE_TTL) throw new HttpError(410, "challenge_expired");

  const hour = Math.floor(ctx.now / 3600);
  if (!(await first(ctx, "counter_bump_capped", `verify:${hour}`, ctx.now + 7200, VERIFY_PER_HOUR))) throw new HttpError(429, "slow_down", 60);
  await stmt(ctx, "verify_open", body.challenge_id, issuedAt + CHALLENGE_TTL).run();
  if (!(await first(ctx, "verify_attempt", body.challenge_id, ctx.now))) throw new HttpError(410, "challenge_expired");

  const line = `a4b-desk v1 ${ctx.host} ${await nonceFor(ctx, login, body.challenge_id, issuedAt)}`;
  let owner;
  let created;
  try {
    const gists = await github(ctx, `/users/${login}/gists?since=${isoSeconds(issuedAt)}&per_page=30`);
    if (!Array.isArray(gists)) throw new GithubError("unexpected gist listing");
    const found = gists.find((g) => g && typeof g === "object" && g.description === line && g.owner && typeof g.owner === "object"
      && typeof g.owner.login === "string" && g.owner.login.toLowerCase() === login && Number.isSafeInteger(g.owner.id) && g.owner.id > 0);
    if (!found) throw new HttpError(404, "not_found_yet");
    owner = found.owner;
    const user = await github(ctx, `/user/${owner.id}`);
    created = Date.parse(user && user.created_at);
    if (!user || user.id !== owner.id || !Number.isFinite(created)) throw new GithubError("unexpected user record");
  } catch (e) {
    if (e instanceof GithubError) throw new HttpError(503, "github_unavailable");
    throw e;
  }

  if ((await counter(ctx, `keys:${owner.id}:${Math.floor(ctx.now / 86400)}`, 2 * 86400)) > KEYS_PER_DAY) throw new HttpError(429, "slow_down", 60);
  if (!(await first(ctx, "verify_use", body.challenge_id))) throw new HttpError(410, "challenge_expired");
  const key = hex(randomBytes(ctx, 32));
  const expiresAt = ctx.now + KEY_TTL;
  await ctx.db.batch([
    stmt(ctx, "account_upsert", owner.id, owner.login, Math.floor(created / 1000)),
    stmt(ctx, "key_insert", await sha256Hex(key), owner.id, ctx.now, expiresAt),
  ]);
  return reply(200, { key, expires_at: expiresAt });
}

async function authenticate(ctx, request) {
  const match = /^Bearer ([0-9a-f]{64})$/.exec(request.headers.get("authorization") || "");
  const row = match && (await first(ctx, "key_lookup", await sha256Hex(match[1]), ctx.now));
  if (!row) throw new HttpError(401, "key_invalid");
  return { ghId: row.gh_id, young: ctx.now - row.created_at < YOUNG_ACCOUNT && row.merged_count === 0 };
}

function laneAttempts(topics, rand) {
  const sponsor = () => ["sponsor", topics[Math.floor(rand() * topics.length)]];
  const general = () => ["general", null];
  if (topics.length === 0) return [general()];
  const share = Math.min(SPONSOR_SHARE, TOPIC_SHARE * topics.length);
  return rand() < share ? [sponsor(), general()] : [general(), sponsor()];
}

async function next(ctx, body, who) {
  if (body.paper !== undefined && (typeof body.paper !== "string" || !PAPER.test(body.paper))) throw bad();
  if (body.set !== undefined && (typeof body.set !== "string" || !SET_NAME.test(body.set))) throw bad();
  if (body.kind !== undefined && !KINDS.includes(body.kind)) throw bad();
  const kind = body.kind ?? "paper";
  if ((kind === "review" || kind === "rerun") && (body.paper !== undefined || body.set !== undefined)) throw bad();
  const hour = Math.floor(ctx.now / 3600);
  if ((await counter(ctx, `next:${who.ghId}:${hour}`, 7200)) > NEXT_PER_HOUR) throw new HttpError(429, "slow_down", 60);

  const cap = who.young ? 1 : 2;
  if ((await first(ctx, "lease_count", who.ghId, ctx.now)).n >= cap) throw new HttpError(429, "too_many_leases");
  const leaseId = hex(randomBytes(ctx, 16));
  if (kind === "review" || kind === "rerun" || (kind === "any" && body.paper === undefined)) {
    const task = kind === "rerun" ? "rerun" : "review";
    const wanted = kind === "any" ? ctx.now - REVIEW_OVERDUE : ctx.now;
    const review = await first(ctx, "take_review", leaseId, who.ghId, ctx.now, cap, wanted, task);
    if (review) {
      const row = await first(ctx, "review_by_id", review.paper_id, review.task);
      return reply(200, {
        kind: row.task, paper: row.paper_id, title: row.title, lease_id: review.lease_id,
        expires_at: review.expires_at, beat_every: BEAT_EVERY, max_until: review.max_until,
      });
    }
    if (kind !== "any") {
      if ((await first(ctx, "lease_count", who.ghId, ctx.now)).n >= cap) throw new HttpError(429, "too_many_leases");
      throw new HttpError(404, "queue_empty");
    }
  }
  let taken = null;
  if (body.paper !== undefined) {
    taken = await first(ctx, "take_paper", leaseId, who.ghId, ctx.now, cap, body.paper);
  } else {
    const rand = () => new DataView(randomBytes(ctx, 4).buffer).getUint32(0) / 2 ** 32;
    const topics = (await ctx.db.prepare(STATEMENTS.active_topics).all()).results.map((r) => r.k.slice("topic:".length));
    for (const [lane, topic] of laneAttempts(topics, rand)) {
      taken = lane === "sponsor" ? await first(ctx, "take_sponsor", leaseId, who.ghId, ctx.now, cap, topic)
        : body.set !== undefined ? await first(ctx, "take_general_set", leaseId, who.ghId, ctx.now, cap, body.set)
          : await first(ctx, "take_general", leaseId, who.ghId, ctx.now, cap);
      if (taken) break;
    }
  }
  if (!taken) {
    if (body.paper !== undefined) {
      const paper = await first(ctx, "paper_by_id", body.paper);
      if (!paper) throw new HttpError(404, "no_paper");
      if (paper.state === "done") throw new HttpError(409, "done");
    }
    if ((await first(ctx, "lease_count", who.ghId, ctx.now)).n >= cap) throw new HttpError(429, "too_many_leases");
    throw body.paper !== undefined ? new HttpError(409, "taken") : new HttpError(404, "queue_empty");
  }
  const paper = await first(ctx, "paper_by_id", taken.paper_id);
  const out = {
    paper: paper.paper_id, title: paper.title, set: paper.set_name, lease_id: taken.lease_id,
    expires_at: taken.expires_at, beat_every: BEAT_EVERY, max_until: taken.max_until,
  };
  if (paper.lane === "sponsor") out.topic_label = SPONSOR_LABEL;
  return reply(200, out);
}

function namesPaper(pull, paperId) {
  const branch = pull.head && typeof pull.head === "object" ? pull.head.ref : null;
  const title = typeof pull.title === "string" ? TITLE_PMCID.exec(pull.title) : null;
  return branch === paperId && title !== null && title[1] === paperId;
}

async function confirmPr(ctx, leaseId, ghId, pr) {
  const check = await first(ctx, "pr_check", leaseId, ghId, ctx.now);
  if (!check) return false;
  let pull;
  try {
    pull = await github(ctx, `/repos/${ctx.env.GITHUB_REPO}/pulls/${pr}`);
  } catch (e) {
    if (!(e instanceof GithubError)) throw e;
    if (e.refund) await stmt(ctx, "pr_check_refund", leaseId, ghId).run();
    return false;
  }
  const ok = pull && typeof pull === "object" && pull.state === "open" && pull.user && pull.user.id === ghId && namesPaper(pull, check.paper_id);
  return Boolean(ok && (await first(ctx, "mark_pr_open", leaseId, ghId, ctx.now, pr)));
}

async function ownedLease(ctx, leaseId, ghId) {
  let lease = await first(ctx, "lease_by_id", leaseId);
  if (lease) lease.review = false;
  else if ((lease = await first(ctx, "review_lease_by_id", leaseId))) lease.review = true;
  if (!lease) throw new HttpError(404, "no_lease");
  if (lease.gh_id !== ghId) throw new HttpError(403, "not_yours");
  return lease;
}

function leaseIdOf(body) {
  if (typeof body.lease_id !== "string" || !HEX32.test(body.lease_id)) throw bad();
  return body.lease_id;
}

async function beat(ctx, body, who) {
  const leaseId = leaseIdOf(body);
  if (body.pr !== undefined && (!Number.isSafeInteger(body.pr) || body.pr <= 0)) throw bad();
  if ((await counter(ctx, `beat:${who.ghId}:${Math.floor(ctx.now / 3600)}`, 7200)) > BEAT_PER_HOUR) throw new HttpError(429, "slow_down", 60);
  const row = (await first(ctx, "beat", leaseId, who.ghId, ctx.now)) ?? (await first(ctx, "beat_review", leaseId, who.ghId, ctx.now));
  if (!row) {
    await ownedLease(ctx, leaseId, who.ghId);
    throw new HttpError(410, "lease_expired");
  }
  let confirmed = row.pr_confirmed === 1;
  if (!confirmed && body.pr !== undefined) confirmed = await confirmPr(ctx, leaseId, who.ghId, body.pr);
  return reply(200, { expires_at: row.expires_at, max_until: row.max_until, pr_confirmed: confirmed });
}

async function release(ctx, body, who) {
  const leaseId = leaseIdOf(body);
  if (body.reason !== undefined && !["done", "blocked", "declined"].includes(body.reason)) throw bad();
  if ((await counter(ctx, `release:${who.ghId}:${Math.floor(ctx.now / 86400)}`, 2 * 86400)) > RELEASES_PER_DAY) throw new HttpError(429, "release_limit");
  const lease = await ownedLease(ctx, leaseId, who.ghId);
  if (!lease.review && lease.pr !== null) throw new HttpError(409, "pr_open");
  const suffix = lease.review ? "_review" : "";
  const steps = [stmt(ctx, `release_hold${suffix}`, leaseId, who.ghId, ctx.now)];
  if (body.reason === "declined") steps.push(stmt(ctx, `release_decline${suffix}`, leaseId, who.ghId, ctx.now, MOST_DECLINES));
  steps.push(stmt(ctx, `release_delete${suffix}`, leaseId, who.ghId, ctx.now));
  await ctx.db.batch(steps);
  return reply(200, { ok: true });
}

async function stats(ctx) {
  const meta = new Map((await ctx.db.prepare(STATEMENTS.stats).all()).results.map((r) => [r.k, r.v]));
  const count = (k) => (Number.isSafeInteger(meta.get(k)) ? meta.get(k) : 0);
  const bySet = {};
  for (const [k, v] of meta) {
    if (k.startsWith("set:") && SET_NAME.test(k.slice(4)) && Number.isSafeInteger(v)) bySet[k.slice(4)] = v;
  }
  const headers = { "cache-control": "public, max-age=60" };
  if (/^https:\/\/[A-Za-z0-9.-]+(:[0-9]{1,5})?$/.test(ctx.env.SITE_ORIGIN || "")) headers["access-control-allow-origin"] = ctx.env.SITE_ORIGIN;
  return reply(200, {
    leases_held: count("leases_held"), queue_length: count("queue_length"), done: count("done"), by_set: bySet,
    read_token_ok: meta.get("read_token_ok") === 1, updated_at: count("updated_at"),
    reviews_open: count("reviews_open"), reviews_overdue: count("reviews_overdue"), reruns_open: count("reruns_open"),
  }, headers);
}


async function feedAuthenticate(ctx, request) {
  const secret = ctx.env.FEED_SECRET;
  if (typeof secret !== "string" || new TextEncoder().encode(secret).length < 32) throw new HttpError(401, "feed_forbidden");
  const given = /^Bearer (.{1,512})$/.exec(request.headers.get("authorization") || "");
  const [a, b] = await Promise.all([sha256Hex(given ? given[1] : ""), sha256Hex(secret)]);
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  if (!given || diff !== 0) throw new HttpError(401, "feed_forbidden");
  return null;
}

function feedList(body, key, check) {
  const list = body[key] ?? [];
  if (!Array.isArray(list)) throw bad();
  list.forEach(check);
  return list;
}

function feedRow(row) {
  if (row === null || typeof row !== "object" || Array.isArray(row)) throw bad();
  const allowed = ["paper", "title", "lane", "topic", "set", "rank"];
  if (!Object.keys(row).every((k) => allowed.includes(k))) throw bad();
  if (typeof row.paper !== "string" || !PAPER.test(row.paper)) throw bad();
  if (typeof row.title !== "string" || row.title.length < 1 || row.title.length > FEED_TITLE_MAX || !FEED_TITLE.test(row.title)) throw bad();
  if (!Number.isSafeInteger(row.rank) || row.rank < 1) throw bad();
  const name = (v) => typeof v === "string" && SET_NAME.test(v);
  if (row.lane === "general" ? !(name(row.set) && row.topic === undefined) : !(row.lane === "sponsor" && name(row.topic) && row.set === undefined)) throw bad();
}

function feedTaskKey(row) {
  if (row === null || typeof row !== "object" || Array.isArray(row)) throw bad();
  if (typeof row.paper !== "string" || !PAPER.test(row.paper) || typeof row.task !== "string" || !TASK.test(row.task)) throw bad();
}

function feedReviewDone(row) {
  feedTaskKey(row);
  if (Object.keys(row).length !== 2) throw bad();
}

function feedReviewRow(row) {
  feedTaskKey(row);
  if (!Object.keys(row).every((k) => ["paper", "task", "title", "contributor", "login", "merged_at", "slots", "filed", "filed_ids", "bound"].includes(k))) throw bad();
  const login = (v) => typeof v === "string" && LOWER_LOGIN.test(v);
  const id = (v) => Number.isSafeInteger(v) && v >= 1;
  if (!id(row.contributor) || typeof row.bound !== "string" || !/^[0-9a-f]{40}$/.test(row.bound)) throw bad();
  if (row.login !== undefined && row.login !== null && !login(row.login)) throw bad();
  if (!Array.isArray(row.filed) || row.filed.length > FILED_MAX || !row.filed.every(login) || new Set(row.filed).size !== row.filed.length) throw bad();
  if (!Array.isArray(row.filed_ids) || row.filed_ids.length > FILED_MAX || !row.filed_ids.every(id) || new Set(row.filed_ids).size !== row.filed_ids.length) throw bad();
  if (typeof row.title !== "string" || row.title.length < 1 || row.title.length > FEED_TITLE_MAX || !FEED_TITLE.test(row.title)) throw bad();
  if (!Number.isSafeInteger(row.merged_at) || row.merged_at < 1 || row.merged_at >= 10 ** 10) throw bad();
  if (row.slots !== 1 && row.slots !== 2) throw bad();
}

const FEED_PAGE = {
  papers: { statement: "feed_papers_page", cursor: (after) => (after === "" || (typeof after === "string" && PAPER.test(after))), key: "papers",
    out: (r) => ({ paper: r.paper_id, title: r.title, lane: r.lane, topic: r.topic_id, set: r.set_name, rank: r.rank }), last: (r) => r.paper_id, empty: "" },
  reviews: { statement: "feed_reviews_page", cursor: (after) => (after === "" || (typeof after === "string" && /^PMC[0-9]{1,12}:(review|rerun)$/.test(after))), key: "reviews",
    out: (r) => ({ paper: r.paper_id, task: r.task, title: r.title, contributor: r.contributor_id, login: r.contributor_login, merged_at: r.merged_at, slots: r.slots, filed: JSON.parse(r.filed), filed_ids: JSON.parse(r.filed_ids), bound: r.bound_commit }),
    last: (r) => `${r.paper_id}:${r.task}`, empty: "" },
  leases: { statement: "feed_pr_leases_page", cursor: (after) => Number.isSafeInteger(after) && after >= 0, key: "leases",
    out: (r) => ({ pr: r.pr, paper: r.paper_id }), last: (r) => r.pr, empty: 0 },
};

async function feedPage(ctx, body, page) {
  const after = body.after ?? page.empty;
  if (Object.keys(body).some((k) => k !== "op" && k !== "after") || !page.cursor(after)) throw bad();
  const rows = (await stmt(ctx, page.statement, after, FEED_MAX_ITEMS).all()).results;
  return reply(200, { [page.key]: rows.map(page.out), more: rows.length === FEED_MAX_ITEMS });
}

async function feedApply(ctx, body) {
  if (Object.keys(body).some((k) => !["op", "upsert", "done", "remove", "return_prs", "review_upsert", "review_done", "review_remove"].includes(k))) throw bad();
  const paperId = (v) => {
    if (typeof v !== "string" || !PAPER.test(v)) throw bad();
  };
  const upsert = feedList(body, "upsert", feedRow);
  const done = feedList(body, "done", paperId);
  const remove = feedList(body, "remove", paperId);
  const returned = feedList(body, "return_prs", (v) => {
    if (!Number.isSafeInteger(v) || v < 1) throw bad();
  });
  const reviewUpsert = feedList(body, "review_upsert", feedReviewRow);
  const reviewDone = feedList(body, "review_done", feedReviewDone);
  const reviewRemove = feedList(body, "review_remove", feedReviewDone);
  if (upsert.length + done.length + remove.length + returned.length + reviewUpsert.length + reviewDone.length + reviewRemove.length > FEED_MAX_ITEMS) throw new HttpError(413, "too_many_items");
  const ids = [...upsert.map((r) => r.paper), ...done, ...remove];
  const reviewIds = [...reviewUpsert, ...reviewDone, ...reviewRemove].map((r) => `${r.paper}:${r.task}`);
  if (new Set(ids).size !== ids.length || new Set(returned).size !== returned.length || new Set(reviewIds).size !== reviewIds.length) throw bad();

  const steps = [];
  const counted = [];
  const add = (kind, name, items, ...extra) => {
    for (let i = 0; i < items.length; i += FEED_CHUNK) {
      steps.push(stmt(ctx, name, JSON.stringify(items.slice(i, i + FEED_CHUNK)), ...extra));
      counted.push(kind);
    }
  };
  add(null, "feed_done_leases", done);
  add("done", "feed_done", done);
  add(null, "feed_pr_hold", returned, ctx.now);
  add("returned", "feed_pr_return", returned);
  add("removed", "feed_remove", remove);
  add("upserted", "feed_upsert", upsert.map((r) => ({ paper: r.paper, title: r.title, lane: r.lane, topic: r.topic ?? null, set: r.set ?? null, rank: r.rank })));
  const taskKey = (r) => ({ paper: r.paper, task: r.task });
  add(null, "feed_review_done_leases", reviewDone.map(taskKey));
  add("review_done", "feed_review_done", reviewDone.map(taskKey));
  add("review_upserted", "feed_review_upsert", reviewUpsert.map((r) => ({ ...taskKey(r), title: r.title, contributor: r.contributor ?? null, login: r.login ?? null, merged_at: r.merged_at, slots: r.slots, filed: JSON.stringify(r.filed), filed_ids: JSON.stringify(r.filed_ids), bound: r.bound })));
  add("review_removed", "feed_review_remove", reviewRemove.map(taskKey), ctx.now);
  const changed = { upserted: 0, done: 0, removed: 0, returned: 0, review_upserted: 0, review_done: 0, review_removed: 0 };
  if (steps.length > 0) {
    (await ctx.db.batch(steps)).forEach((r, i) => {
      if (counted[i] !== null) changed[counted[i]] += r.meta.changes;
    });
  }
  return reply(200, { ok: true, changed });
}

async function feed(ctx, body) {
  const op = body.op;
  if (op === "apply") return await feedApply(ctx, body);
  if (Object.hasOwn(FEED_PAGE, op)) return await feedPage(ctx, body, FEED_PAGE[op]);
  throw bad();
}

const POST_ROUTES = {
  "/v1/challenge": { run: challenge },
  "/v1/verify": { run: verify },
  "/v1/next": { run: next, auth: true },
  "/v1/beat": { run: beat, auth: true },
  "/v1/release": { run: release, auth: true },
  "/v1/feed": { run: feed, feed: true },
};

function context(env, deps, request) {
  return {
    env, db: env.DB, host: new URL(request.url).hostname,
    now: deps.now ? deps.now() : Math.floor(Date.now() / 1000),
    fetch: deps.fetch || ((url, init) => fetch(url, init)), random: deps.random,
  };
}

export async function handle(request, env, deps = {}) {
  try {
    const path = new URL(request.url).pathname;
    const ctx = context(env, deps, request);
    const problem = configProblem(env);
    if (problem) {
      console.error(problem);
      throw new HttpError(503, "not_configured");
    }
    if (path.startsWith("/v1/")) await limitAddress(ctx, request, path);
    if (path === "/v1/stats") {
      if (request.method !== "GET") throw new HttpError(405, "method_not_allowed");
      return await stats(ctx);
    }
    const route = Object.hasOwn(POST_ROUTES, path) ? POST_ROUTES[path] : null;
    if (!route) throw new HttpError(404, "not_found");
    if (request.method !== "POST") throw new HttpError(405, "method_not_allowed");
    const who = route.auth ? await authenticate(ctx, request) : route.feed ? await feedAuthenticate(ctx, request) : null;
    return await route.run(ctx, await readJson(request, route.feed ? FEED_MAX_BODY : MAX_BODY), who);
  } catch (e) {
    return errorReply(e);
  }
}

export async function sweep(env, deps = {}) {
  const ctx = context(env, deps, new Request("https://desk.invalid/"));
  const now = ctx.now;
  const graceNow = now - GRACE;
  const countsAt = await ctx.db.prepare(STATEMENTS.counts_at).first();
  const refreshCounts = !countsAt || now - countsAt.v >= COUNTS_EVERY;
  const steps = [
    stmt(ctx, "expire_to_hold", graceNow), stmt(ctx, "expire_pr_to_hold", graceNow), stmt(ctx, "expire_review_to_hold", graceNow),
    stmt(ctx, "sweep_leases", graceNow), stmt(ctx, "sweep_pr_leases", graceNow), stmt(ctx, "sweep_review_leases", graceNow),
    ...["sweep_holds", "sweep_declines", "sweep_counters", "sweep_verifies", "sweep_keys", "meta_leases_held"].map((name) => stmt(ctx, name, now)),
  ];
  if (refreshCounts) {
    steps.push(
      stmt(ctx, "meta_queue_length", now), stmt(ctx, "meta_reviews_open", now), stmt(ctx, "meta_reviews_overdue", now), stmt(ctx, "meta_reruns_open", now),
      ctx.db.prepare(STATEMENTS.meta_done),
      ctx.db.prepare(STATEMENTS.meta_clear_sets), ctx.db.prepare(STATEMENTS.meta_by_set),
      ctx.db.prepare(STATEMENTS.meta_clear_topics), ctx.db.prepare(STATEMENTS.meta_topics), stmt(ctx, "meta_counts_at", now),
    );
  }
  steps.push(stmt(ctx, "meta_updated", now));
  await ctx.db.batch(steps);
  let ok = 0;
  try {
    await github(ctx, "/rate_limit");
    ok = 1;
  } catch (e) {
    if (!(e instanceof GithubError)) throw e;
  }
  await stmt(ctx, "meta_read_token", ok).run();
}

export default {
  fetch: (request, env) => handle(request, env),
  scheduled: (_controller, env, ctx) => ctx.waitUntil(sweep(env)),
};
