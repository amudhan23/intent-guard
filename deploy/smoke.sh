#!/usr/bin/env bash
# Smoke test for a hosted IntentGuard: creates a tenant, publishes the example policy, exercises
# allow / deny / hold / approve, exports the chain, verifies it offline, and checks the pages.
#
#   IG_URL=https://<app>.fly.dev IG_BOOTSTRAP_TOKEN=... ./deploy/smoke.sh [tenant_id]
#
# Needs curl and python3 (with the intentguard package importable, or pip install -e . first).
set -euo pipefail

: "${IG_URL:?set IG_URL, e.g. https://myapp.fly.dev}"
: "${IG_BOOTSTRAP_TOKEN:?set IG_BOOTSTRAP_TOKEN}"
TENANT="${1:-smoke-$(date +%s)}"
HERE="$(cd "$(dirname "$0")/.." && pwd)"
J='content-type: application/json'
pass() { printf '  ok   %s\n' "$*"; }
fail() { printf '  FAIL %s\n' "$*" >&2; exit 1; }
need() { command -v "$1" >/dev/null || fail "$1 is required"; }
need curl; need python3
jq_() { python3 -c "import sys,json; d=json.load(sys.stdin); print(eval(sys.argv[1], {'d': d}))" "$1"; }

echo "IntentGuard smoke test against $IG_URL (tenant $TENANT)"

# 1. up, over TLS
code=$(curl -s -o /dev/null -w '%{http_code}' "$IG_URL/healthz")
[ "$code" = "200" ] || fail "/healthz returned $code"
[[ "$IG_URL" == https://* ]] || echo "  warn IG_URL is not https; passkeys will not work"
store=$(curl -s "$IG_URL/healthz" | jq_ "d['store']")
[ "$store" = "True" ] || fail "store unreachable (healthz store=false)"
pass "healthz, store reachable"

# 2. the development bootstrap token is refused
code=$(curl -s -o /dev/null -w '%{http_code}' -X POST "$IG_URL/v1/tenants" -H "x-bootstrap-token: dev-bootstrap-token" -H "$J" -d '{"tenant_id":"x","name":"x"}')
[ "$code" = "401" ] || [ "$code" = "403" ] || fail "development bootstrap token was accepted ($code)"
pass "development bootstrap token refused"

# 3. tenant + policy
out=$(curl -s -X POST "$IG_URL/v1/tenants" -H "x-bootstrap-token: $IG_BOOTSTRAP_TOKEN" -H "$J" -d "{\"tenant_id\":\"$TENANT\",\"name\":\"$TENANT\"}")
KEY=$(echo "$out" | jq_ "d['api_key']") || fail "tenant creation failed: $out"
A="authorization: Bearer $KEY"
policy=$(python3 - "$HERE/policies/example.yaml" "$TENANT" <<'EOF'
import sys, json, yaml
p = yaml.safe_load(open(sys.argv[1])); p["tenant"] = sys.argv[2]
print(json.dumps({"source": yaml.safe_dump(p, sort_keys=False)}))
EOF
)
curl -sf -X PUT "$IG_URL/v1/policies" -H "$A" -H "$J" -d "$policy" >/dev/null || fail "policy upload"
curl -sf -X POST "$IG_URL/v1/policies/1/publish" -H "$A" >/dev/null || fail "policy publish"
pass "tenant created, policy v1 published"

# 4. allow / deny / hold / approve
intent=$(curl -sf -X POST "$IG_URL/v1/intents" -H "$A" -H "$J" -d '{"agent_id":"travel-bot","purpose":"smoke","expected_total":150000,"expected_counterparties":["united.com","marriott.com"],"counterparties_closed":true}' | jq_ "d['intent_id']")
dec() { curl -sf -X POST "$IG_URL/v1/decisions" -H "$A" -H "$J" -d "{\"agent_id\":\"travel-bot\",\"action_type\":\"booking\",\"amount\":$1,\"currency\":\"USD\",\"counterparty\":\"$2\",\"rail\":\"custom\",\"idempotency_key\":\"smoke-$3\",\"intent_id\":\"$intent\"}"; }
o1=$(dec 41000 united.com 1 | jq_ "d['outcome']");      [ "$o1" = "allow" ] || fail "expected allow, got $o1"
o2=$(dec 41000 evil.ru 2 | jq_ "d['outcome']");         [ "$o2" = "deny" ]  || fail "expected deny, got $o2"
hold=$(dec 85000 united.com 3)
o3=$(echo "$hold" | jq_ "d['outcome']");                  [ "$o3" = "hold" ]  || fail "expected hold, got $o3"
ap=$(echo "$hold" | jq_ "d['approval']['id']")
akey=$(curl -sf -X POST "$IG_URL/v1/keys" -H "$A" -H "$J" -d '{"scopes":["approve","read"],"approver_id":"amudhan@acme.com"}' | jq_ "d['api_key']")
res=$(curl -sf -X POST "$IG_URL/v1/approvals/$ap/resolve" -H "authorization: Bearer $akey" -H "$J" -d '{"resolution":"approve"}' | jq_ "d['result']")
[ "$res" = "approved" ] || fail "approve failed: $res"
pass "allow, deny, hold, approve"

# 5. export + offline verify (plain and SAFR-shaped)
curl -sf -X POST "$IG_URL/v1/workers/run?heads=true" -H "$A" >/dev/null
tmp=$(mktemp -d)
curl -sf "$IG_URL/v1/receipts/export" -H "$A" > "$tmp/export.json"
curl -sf "$IG_URL/v1/receipts/export?format=safr" -H "$A" > "$tmp/safr.json"
(cd "$HERE" && python3 -m intentguard.cli verify "$tmp/export.json" >/dev/null) || fail "offline verify of the export failed"
(cd "$HERE" && python3 -m intentguard.cli verify "$tmp/safr.json" >/dev/null) || fail "offline verify of the SAFR export failed"
n=$(jq_ "d['counts']['entries']" < "$tmp/safr.json")
[ "$n" = "3" ] || fail "expected 3 SAFR entries, got $n"
pass "export verified offline (plain and SAFR, $n entries); files in $tmp"

# 6. pages and the pinned passkey origin
for page in /dashboard /inbox /safr; do
  code=$(curl -s -o /dev/null -w '%{http_code}' "$IG_URL$page"); [ "$code" = "200" ] || fail "$page returned $code"
done
host="${IG_URL#https://}"; host="${host#http://}"; host="${host%%/*}"
rp=$(curl -sf -X POST "$IG_URL/v1/passkeys/register/options" -H "authorization: Bearer $akey" | jq_ "d['rp']['id']")
[ "$rp" = "${IG_RP_ID:-$host}" ] || fail "passkey rp id is '$rp', expected '${IG_RP_ID:-$host}' (set IG_RP_ID)"
pass "dashboard, inbox, safr pages; passkey rp id = $rp"

echo
echo "tenant      $TENANT"
echo "admin key   $KEY   (shown once; store it)"
echo "approver    amudhan@acme.com → key $akey"
echo "next        register a passkey at $IG_URL/inbox with the approver key; point Stripe at $IG_URL/stripe/$TENANT/issuing"
