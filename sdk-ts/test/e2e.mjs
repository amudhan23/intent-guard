// End to end against a live server: IG_URL and IG_API_KEY (an admin key with the example policy published).
import assert from "node:assert/strict";
import { IntentGuard, CustomAdapter } from "../dist/index.js";
const url = process.env.IG_URL ?? "http://127.0.0.1:8080", key = process.env.IG_API_KEY;
if (!key) { console.error("set IG_API_KEY"); process.exit(2); }
const ig = new IntentGuard({ apiKey: key, agentId: "travel-bot", baseUrl: url, fallback: null });
const intent = await ig.registerIntent({ purpose: "TS e2e", expectedTotal: 90000, currency: "USD", expectedCounterparties: ["united.com", "marriott.com"], counterpartiesClosed: true });
const run = Date.now();
const d = await ig.decide({ actionType: "booking", amount: 41000, currency: "USD", counterparty: "united.com", idempotencyKey: `ts-${run}-1`, intentId: intent.id });
assert.equal(d.outcome, "allow", JSON.stringify(d.reasons));
const done = await ig.execute(d, new CustomAdapter(a => ({ railRef: "ch_ts", amount: a.amount })), { amount: 41000 });
assert.equal(done.state, "captured");
const denied = await ig.decide({ actionType: "booking", amount: 160000, currency: "USD", counterparty: "united.com", idempotencyKey: `ts-${run}-2`, intentId: intent.id });
assert.equal(denied.outcome, "deny");
console.log("TS SDK e2e OK:", d.id, done.state, denied.reasons[0].rule);
