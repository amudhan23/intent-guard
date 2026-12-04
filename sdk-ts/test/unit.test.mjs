import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { IntentGuard, CustomAdapter, SpendDenied, ServiceUnavailable } from "../dist/index.js";

const json = (status, body) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

function fakeFetch(routes) {
  const calls = [];
  const f = async (url, init) => {
    const u = new URL(url); const key = `${init.method} ${u.pathname}`;
    calls.push({ key, body: init.body ? JSON.parse(init.body) : null, auth: init.headers.authorization });
    const h = routes[key]; if (!h) return json(404, { error: { code: "not_found", message: key } });
    return h(calls.at(-1));
  };
  return { f, calls };
}

test("decide, execute and report", async () => {
  const { f, calls } = fakeFetch({
    "POST /v1/intents": () => json(201, { intent_id: "int_1" }),
    "POST /v1/decisions": () => json(200, { decision_id: "dec_1", outcome: "allow", state: "pending", enforced: true, reasons: [], receipt_id: "rcpt_1" }),
    "POST /v1/decisions/dec_1/report": c => json(200, { decision_id: "dec_1", outcome: "allow", state: c.body.status, enforced: true, reasons: [] }),
  });
  const ig = new IntentGuard({ apiKey: "k", agentId: "travel-bot", baseUrl: "http://x", fetch: f, fallback: null });
  const intent = await ig.registerIntent({ purpose: "trip", expectedTotal: 90000, currency: "USD", expectedCounterparties: ["united.com"], counterpartiesClosed: true });
  assert.equal(intent.id, "int_1");
  const d = await ig.decide({ actionType: "booking", amount: 41000, currency: "USD", counterparty: "united.com", idempotencyKey: "k1", intentId: intent.id });
  assert.equal(d.allowed, true); assert.equal(d.receiptId, "rcpt_1");
  assert.equal(calls[1].body.amount, 41000); assert.equal(calls[1].auth, "Bearer k");
  const paid = [];
  const done = await ig.execute(d, new CustomAdapter(a => { paid.push(a.amount); return { railRef: "ch_1", amount: a.amount }; }), { amount: 41000 });
  assert.equal(done.state, "captured"); assert.deepEqual(paid, [41000]);
  assert.deepEqual(calls[2].body, { status: "captured", amount: 41000, rail_ref: "ch_1" });
});

test("deny raises SpendDenied on execute; API errors carry code", async () => {
  const { f } = fakeFetch({
    "POST /v1/decisions": () => json(200, { decision_id: "dec_2", outcome: "deny", state: "denied", enforced: true, reasons: [{ rule: "budget_exceeded", message: "x" }] }),
    "POST /v1/intents": () => json(422, { error: { code: "intent_over_ceiling", message: "too big" } }),
  });
  const ig = new IntentGuard({ apiKey: "k", agentId: "a", baseUrl: "http://x", fetch: f, fallback: null });
  const d = await ig.decide({ actionType: "booking", amount: 1, currency: "USD", counterparty: "c", idempotencyKey: "k2" });
  await assert.rejects(() => ig.execute(d, new CustomAdapter(() => ({ railRef: null, amount: 0 })), {}), SpendDenied);
  await assert.rejects(() => ig.registerIntent({ purpose: "p", expectedTotal: 1 }), e => e.code === "intent_over_ceiling");
});

test("waitForApproval polls until the hold resolves", async () => {
  let n = 0;
  const { f } = fakeFetch({ "GET /v1/decisions/dec_3": () => json(200, { decision_id: "dec_3", outcome: ++n < 3 ? "hold" : "allow", state: n < 3 ? "held" : "pending", reasons: [] }) });
  const ig = new IntentGuard({ apiKey: "k", agentId: "a", baseUrl: "http://x", fetch: f, fallback: null });
  const d = await ig.waitForApproval("dec_3", 5000, 5);
  assert.equal(d.outcome, "allow"); assert.equal(n, 3);
});

test("degraded mode journals locally and syncs", async () => {
  const dir = mkdtempSync(join(tmpdir(), "ig-")); const jp = join(dir, "j.journal");
  const dead = async () => { throw new TypeError("fetch failed"); };
  const noFb = new IntentGuard({ apiKey: "k", agentId: "lt", baseUrl: "http://x", fetch: dead, retries: 1, journalPath: jp, fallback: null });
  await assert.rejects(() => noFb.decide({ actionType: "payment", amount: 1, currency: "USD", counterparty: "c", idempotencyKey: "o0" }), ServiceUnavailable);
  const ig = new IntentGuard({ apiKey: "k", agentId: "lt", baseUrl: "http://x", fetch: dead, retries: 1, journalPath: jp,
                               fallback: { mode: "local_ceiling", per_transaction: 15000, outage_total: 20000 } });
  const a = await ig.decide({ actionType: "payment", amount: 10000, currency: "USD", counterparty: "c", idempotencyKey: "o1" });
  const b = await ig.decide({ actionType: "payment", amount: 16000, currency: "USD", counterparty: "c", idempotencyKey: "o2" });
  const c = await ig.decide({ actionType: "payment", amount: 10000, currency: "USD", counterparty: "c", idempotencyKey: "o3" });
  const d = await ig.decide({ actionType: "payment", amount: 10000, currency: "USD", counterparty: "c", idempotencyKey: "o4" });
  assert.deepEqual([a.outcome, b.outcome, c.outcome, d.outcome], ["allow", "deny", "allow", "deny"]);
  assert.ok(a.degraded && d.degraded);
  const { f, calls } = fakeFetch({ "POST /v1/sync": c => json(200, { recorded: c.body.entries.length, skipped: 0 }) });
  const back = new IntentGuard({ apiKey: "k", agentId: "lt", baseUrl: "http://x", fetch: f, journalPath: jp, fallback: null });
  assert.deepEqual(await back.sync(), { recorded: 4, skipped: 0 });
  assert.deepEqual(await back.sync(), { recorded: 0, skipped: 0 });
  assert.equal(calls[0].body.entries[1].reasons[0].rule, "degraded.per_transaction");
});

test("retries on 5xx then succeeds", async () => {
  let n = 0;
  const { f } = fakeFetch({ "POST /v1/decisions": () => ++n < 2 ? json(503, {}) : json(200, { decision_id: "dec_4", outcome: "allow", state: "pending", reasons: [] }) });
  const ig = new IntentGuard({ apiKey: "k", agentId: "a", baseUrl: "http://x", fetch: f, fallback: null });
  const d = await ig.decide({ actionType: "booking", amount: 1, currency: "USD", counterparty: "c", idempotencyKey: "k4" });
  assert.equal(d.id, "dec_4"); assert.equal(n, 2);
});
