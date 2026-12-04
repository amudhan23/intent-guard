/**
 * IntentGuard TypeScript SDK (PRD v2 Phase 3).
 *
 * Amounts are integer minor units. One call, `decide()`, plus `registerIntent()`, `report()`,
 * `waitForApproval()`, `execute()` and the opt-in degraded mode (FR-22) with a local journal.
 */
import { appendFileSync, existsSync, readFileSync, unlinkSync } from "node:fs";

export type Outcome = "allow" | "hold" | "deny";
export type ActionType = "payment" | "transfer" | "trade" | "booking" | "payout" | "refund";

export interface Reason { rule: string; message: string; matched?: unknown }

export interface Decision {
  id: string | null;
  outcome: Outcome;
  state: string;
  enforced: boolean;
  degraded: boolean;
  reasons: Reason[];
  approval: Record<string, unknown> | null;
  receiptId: string | null;
  raw: Record<string, unknown>;
  readonly allowed: boolean;
}

export interface Intent { id: string; raw: Record<string, unknown> }

export interface DecideInput {
  actionType: ActionType;
  amount: number;
  currency: string;
  counterparty: string;
  idempotencyKey: string;
  rail?: string;
  intentId?: string | null;
  metadata?: Record<string, unknown>;
  counterpartyCategory?: string | null;
}

export interface RailResult { railRef: string | null; amount: number; status?: "captured" | "settled" | "failed" }

export interface RailAdapter {
  rail: string;
  authorize(action: Record<string, unknown>, decision: Record<string, unknown>): Promise<RailResult> | RailResult;
}

/** The v1 production path: you supply the function that moves money, with your own keys. */
export class CustomAdapter implements RailAdapter {
  rail = "custom";
  constructor(private readonly exec: (action: Record<string, unknown>, decision: Record<string, unknown>) => Promise<RailResult> | RailResult) {}
  authorize(action: Record<string, unknown>, decision: Record<string, unknown>) { return this.exec(action, decision); }
}

export interface Fallback { mode: "unavailable" | "local_ceiling"; per_transaction?: number; outage_total?: number }

export interface ClientOptions {
  apiKey: string;
  agentId: string;
  baseUrl?: string;
  timeoutMs?: number;
  retries?: number;
  /** undefined = read from the policy; null or {mode:"unavailable"} = disabled */
  fallback?: Fallback | null;
  journalPath?: string;
  fetch?: typeof fetch;
}

export class SpendDenied extends Error { constructor(public decision: Decision) { super(`denied: ${decision.reasons.map(r => r.rule).join(",")}`); } }
export class SpendHeld extends Error { constructor(public decision: Decision) { super(`held: ${decision.reasons.map(r => r.rule).join(",")}`); } }
export class ServiceUnavailable extends Error {}
export class ApiError extends Error { constructor(public status: number, public code: string, message: string) { super(`${status} ${code}: ${message}`); } }

function toDecision(j: Record<string, any>): Decision {
  const d = {
    id: (j.decision_id as string) ?? null,
    outcome: j.outcome as Outcome,
    state: (j.state as string) ?? "",
    enforced: j.enforced !== false,
    degraded: Boolean(j.degraded),
    reasons: (j.reasons as Reason[]) ?? [],
    approval: (j.approval as Record<string, unknown>) ?? null,
    receiptId: (j.receipt_id as string) ?? null,
    raw: j,
  };
  return Object.defineProperty(d, "allowed", { get() { return d.outcome === "allow"; }, enumerable: false }) as Decision;
}

const sleep = (ms: number) => new Promise(r => setTimeout(r, ms));

export class IntentGuard {
  readonly apiKey: string;
  readonly agentId: string;
  baseUrl: string;
  private readonly timeoutMs: number;
  private readonly retries: number;
  private readonly fallbackOpt: Fallback | null | undefined;
  private readonly journalPath: string;
  private readonly fetchImpl: typeof fetch;
  private policy: Record<string, any> | null = null;
  private outageUsed = 0;

  constructor(opts: ClientOptions) {
    this.apiKey = opts.apiKey;
    this.agentId = opts.agentId;
    this.baseUrl = (opts.baseUrl ?? "http://localhost:8080").replace(/\/+$/, "");
    this.timeoutMs = opts.timeoutMs ?? 5000;
    this.retries = opts.retries ?? 3;
    this.fallbackOpt = opts.fallback;
    this.journalPath = opts.journalPath ?? process.env.IG_SDK_JOURNAL ?? `.intentguard-${opts.agentId}.journal`;
    this.fetchImpl = opts.fetch ?? fetch;
  }

  // ------------------------------------------------------------------ http

  private async request(method: string, path: string, body?: unknown, idempotent = true): Promise<Record<string, any>> {
    let last: unknown = null;
    const attempts = idempotent ? this.retries : 1;
    for (let i = 0; i < attempts; i++) {
      let res: Response;
      try {
        res = await this.fetchImpl(this.baseUrl + path, {
          method,
          headers: { authorization: `Bearer ${this.apiKey}`, "content-type": "application/json" },
          body: body === undefined ? undefined : JSON.stringify(body),
          signal: AbortSignal.timeout(this.timeoutMs),
        });
      } catch (e) {
        last = e;
        await sleep(Math.min(2000, 200 * 2 ** i));
        continue;
      }
      if (res.status >= 500) {
        last = new ApiError(res.status, "server_error", (await res.text()).slice(0, 200));
        await sleep(Math.min(2000, 200 * 2 ** i));
        continue;
      }
      if (res.status >= 400) {
        let err: any = {};
        try { err = (await res.json()).error ?? {}; } catch { /* no body */ }
        throw new ApiError(res.status, err.code ?? "error", err.message ?? "");
      }
      const text = await res.text();
      return text ? JSON.parse(text) : {};
    }
    throw new ServiceUnavailable(String(last));
  }

  // ------------------------------------------------------------------ api

  async registerIntent(input: { purpose: string; expectedTotal: number; currency?: string; expectedCounterparties?: string[];
                                counterpartiesClosed?: boolean; deadline?: string; requester?: string }): Promise<Intent> {
    const j = await this.request("POST", "/v1/intents", {
      agent_id: this.agentId, purpose: input.purpose, expected_total: Math.trunc(input.expectedTotal), currency: input.currency ?? null,
      expected_counterparties: input.expectedCounterparties ?? [], counterparties_closed: input.counterpartiesClosed ?? false,
      deadline: input.deadline ?? null, requester: input.requester ?? null,
    });
    return { id: j.intent_id as string, raw: j };
  }

  async decide(input: DecideInput): Promise<Decision> {
    const body = {
      agent_id: this.agentId, action_type: input.actionType, amount: Math.trunc(input.amount), currency: input.currency,
      counterparty: input.counterparty, rail: input.rail ?? "custom", idempotency_key: input.idempotencyKey,
      intent_id: input.intentId ?? null, counterparty_category: input.counterpartyCategory ?? null, metadata: input.metadata ?? {},
    };
    try {
      return toDecision(await this.request("POST", "/v1/decisions", body));
    } catch (e) {
      if (e instanceof ServiceUnavailable) return this.degraded(body);
      throw e;
    }
  }

  async getDecision(id: string): Promise<Decision> { return toDecision(await this.request("GET", `/v1/decisions/${id}`)); }

  async report(decisionId: string, status: "captured" | "settled" | "failed" | "refunded", amount?: number | null, railRef?: string | null): Promise<Decision> {
    return toDecision(await this.request("POST", `/v1/decisions/${decisionId}/report`, { status, amount: amount ?? null, rail_ref: railRef ?? null }));
  }

  /** Poll until the hold resolves or the timeout passes; returns the current decision either way. */
  async waitForApproval(decisionId: string, timeoutMs = 900_000, pollMs = 2000): Promise<Decision> {
    const deadline = Date.now() + timeoutMs;
    for (;;) {
      const d = await this.getDecision(decisionId);
      if (d.state !== "held" || Date.now() >= deadline) return d;
      await sleep(pollMs);
    }
  }

  /** After an allow: run the adapter with your keys, then report the outcome. */
  async execute(decision: Decision, adapter: RailAdapter, action: Record<string, unknown>): Promise<Decision> {
    if (!decision.allowed) throw decision.outcome === "deny" ? new SpendDenied(decision) : new SpendHeld(decision);
    let res: RailResult;
    try {
      res = await adapter.authorize(action, decision.raw);
    } catch (e) {
      await this.report(decision.id!, "failed", null, null);
      throw e;
    }
    return this.report(decision.id!, res.status ?? "captured", res.amount, res.railRef);
  }

  async fetchPolicy(): Promise<Record<string, any>> { this.policy = await this.request("GET", "/v1/policies/active"); return this.policy; }

  // ------------------------------------------------------------------ degraded mode (FR-22)

  private fallbackConfig(): Fallback | null {
    if (this.fallbackOpt !== undefined) return this.fallbackOpt && this.fallbackOpt.mode === "local_ceiling" ? this.fallbackOpt : null;
    const fb = this.policy?.policy?.defaults?.fallback;
    return fb && fb.mode === "local_ceiling" ? fb : null;
  }

  private degraded(body: Record<string, any>): Decision {
    const fb = this.fallbackConfig();
    if (!fb) throw new ServiceUnavailable("decision service unreachable and no fallback is configured (fail closed)");
    let outcome: Outcome = "allow";
    let reasons: Reason[] = [];
    if (body.amount > (fb.per_transaction ?? 0)) {
      outcome = "deny"; reasons = [{ rule: "degraded.per_transaction", message: "above the local outage ceiling", matched: fb.per_transaction }];
    } else if (fb.outage_total !== undefined && this.outageUsed + body.amount > fb.outage_total) {
      outcome = "deny"; reasons = [{ rule: "degraded.outage_total", message: "outage total exhausted", matched: fb.outage_total }];
    }
    if (outcome === "allow") this.outageUsed += body.amount;
    const entry = {
      agent_id: body.agent_id, action_type: body.action_type, amount: body.amount, currency: body.currency, counterparty: body.counterparty,
      rail: body.rail, idempotency_key: body.idempotency_key, outcome, reasons, decided_at: new Date().toISOString().replace(/\.\d{3}Z$/, "Z"),
      policy_version: this.policy?.version ?? null, metadata: body.metadata ?? {},
    };
    appendFileSync(this.journalPath, JSON.stringify(entry) + "\n");
    return toDecision({ ...entry, degraded: true, enforced: true, state: outcome === "allow" ? "pending" : "denied" });
  }

  /** Upload the degraded-mode journal; on success the journal is cleared. */
  async sync(): Promise<{ recorded: number; skipped: number }> {
    if (!existsSync(this.journalPath)) return { recorded: 0, skipped: 0 };
    const entries = readFileSync(this.journalPath, "utf-8").split("\n").filter(Boolean).map(l => JSON.parse(l));
    if (!entries.length) return { recorded: 0, skipped: 0 };
    const out = await this.request("POST", "/v1/sync", { entries });
    unlinkSync(this.journalPath);
    this.outageUsed = 0;
    return { recorded: out.recorded as number, skipped: out.skipped as number };
  }
}
