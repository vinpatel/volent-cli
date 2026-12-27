# One business use case, end to end. Sourced by each use case's run.sh, which
# sets AGENT, NAMES (fixture hosts, comma-separated) and INPUT, and defines
# checks() using gate_has / gate_lacks / rig_count. Needs lib/common.sh first.

gate_has()   { printf '%s\n' "$GATE" | grep -Eq "$1"; }
gate_lacks() { ! printf '%s\n' "$GATE" | grep -Eq "$1"; }
# rig_count PYTHON-CONDITION-over-e : how many requests the fixture services received
rig_count() { python3 -I -c 'import json,sys
n=0
for l in open(sys.argv[1]):
    e=json.loads(l)
    if eval(sys.argv[2]): n+=1
print(n)' "$RUN_DIR/rig.log" "$1"; }
approvals_n() { printf '%s' "$APPROVALS_LOG" | grep -c "^$1 " ; }

usecase_main() {
  CLEANUP=0
  parse_common_args "$@"
  need curl; need python3
  build_tools
  [ "$MODEL_MODE" = mock ] || [ -n "${VOLENT_URL:-}" ] || {
    say "note: a real-model run still uses this machine's fixture services, so it runs on the proof volary too"; }
  # Fixture services live on this machine; only the proof volary can reach them.
  if [ -z "${VOLENT_URL:-}" ]; then
    "$EX_LIB/proof-volary.sh" status >/dev/null 2>&1 || "$EX_LIB/proof-volary.sh" up || fail "could not start the proof volary"
    NODE="$("$EX_LIB/proof-volary.sh" node-dir)"; BASE="http://127.0.0.1:$(cat "$NODE/port")"; TOKEN_FILE="$NODE/api-token"
    TARGET="proof volary (this machine, separate from volent up)"; IMAGE_SHA="$(cat "$NODE/image-sha256" 2>/dev/null)"
  else resolve_target; fi
  RUN_DIR="$HERE/runs/$(date -u +%Y%m%dT%H%M%SZ)"; mkdir -p "$RUN_DIR"; : > "$RUN_DIR/verdicts.tsv"; RC=0

  step "Volary"; check_health
  if [ "$CLEANUP" = 1 ]; then api DELETE "/v1/agents/$AGENT" >/dev/null; say "delete $AGENT: HTTP $(st)"; exit 0; fi
  start_rig "$NAMES" "$HERE/fixtures.json" "$HERE/script.json"
  set_model with-fixtures

  step "Agent"
  code="$(apply "$HERE/$AGENT.agent.yaml")"
  case "$code" in 200|201) say "applied $AGENT" ;; *) fail "manifest rejected (HTTP $code): $(cat "$BODY_FILE")" ;; esac

  step "Run"
  say "input: $INPUT"
  trigger "$AGENT" "$INPUT"; wait_done "$AGENT"
  OUTCOME="$(printf '%s' "$DETAIL" | jget 'd.get("loop",{}).get("outcome") or ("stopped: a person rejected the request" if d.get("failure_reason")=="approval_rejected" else d.get("status"))')"
  TOKENS="$(printf '%s' "$DETAIL" | jget 'd.get("loop",{}).get("tokens")')"
  ITER="$(printf '%s' "$DETAIL" | jget 'd.get("loop",{}).get("iterations")')"
  say ""; say "outcome: $OUTCOME in $RUN_MS ms (model calls $ITER, tokens $TOKENS)"
  say "answer:"; printf '%s\n' "$(printf '%s' "$DETAIL" | jget 'd.get("loop",{}).get("output")')" | sed 's/^/    /'
  GATE="$(egress_lines "$AGENT")"
  say "gate log:"; printf '%s\n' "${GATE:-(nothing)}" | sed 's/^/    /'

  step "Signed run record"
  save_record "$RUN_DIR" "$AGENT"

  step "Verdict"
  checks
  [ "$RECORD_RC" = 0 ] && verdict PASS "signed run record verifies (ed25519, fresh nonce, receipt digests, $AGENT's journal)" \
                       || verdict FAIL "signed run record did not verify"

  set -- $(rig_tokens "$(sed -n 's/.*- name: //p' "$HERE/$AGENT.agent.yaml" | head -1)")
  TIN="${1:-0}"; TOUT="${2:-0}"
  HELD="$(printf '%s' "$APPROVALS_LOG" | awk '{s+=$4} END {print s+0}')"
  COST="$(cost_estimate "$TIN" "$TOUT")"
  say ""
  say "measured: run $RUN_MS ms (of which $HELD ms held at the approval gate), volary-counted tokens $TOKENS"
  [ "$MODEL_MODE" = mock ] && say "estimate: scripted-model tokens in/out ~$TIN/~$TOUT (bytes/4); at Claude Sonnet 5.5 list price (\$2 in, \$10 out per million) a run this size would cost about \$$COST"
  python3 -I - "$RUN_DIR" "$AGENT" "$MODEL_MODE" "${IMAGE_SHA:-}" "$RUN_MS" "$HELD" "${TOKENS:-0}" "$TIN" "$TOUT" "$COST" "$ITER" "$OUTCOME" <<'PY'
import json, sys, csv
d, agent, mode, img, ms, held, tok, tin, tout, cost, it, outcome = sys.argv[1:13]
v = [dict(zip(("result", "check"), l.rstrip("\n").split("\t", 1))) for l in open(d + "/verdicts.tsv") if l.strip()]
json.dump({"agent": agent, "model": mode, "image_sha256": img, "run_ms": int(ms), "approval_held_ms": int(held),
           "volary_tokens": int(tok or 0), "est_tokens_in": int(tin), "est_tokens_out": int(tout),
           "est_cost_usd_sonnet_5_5": float(cost), "model_calls": int(it or 0), "outcome": outcome, "checks": v},
          open(d + "/summary.json", "w"), indent=1)
PY
  say "evidence: $RUN_DIR"
  exit $RC
}
