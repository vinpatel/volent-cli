#!/usr/bin/env bash
# AEOrank on VOLENT, end to end: a scheduled scan agent scores three public
# sites through AEOrank's scan endpoint, a scheduled fix agent opens AEOrank's
# drafted fix as a pull request on a FAKE GitHub after a person approves it,
# a $0 budget refuses a run, the daily digest reaches AEOrank with score
# changes, and the signed record is verified.
#
#   VOLENT_PROOF_IMAGE=/path/to/company-fleet.raw AEORANK_DIR=/path/to/aeorank ./e2e.sh
#
# Needs: a Company Fleet image, an AEOrank checkout on branch feat/volent with
# packages/volent/dist/serve.js and packages/cli/dist built (and the CLI's
# runtime deps installed), node, git, Go (or prebuilt tools/bin), curl, python3.
#
# What is real and what is not:
#   - The sites scanned are real and public: https://aeorank.dev,
#     https://volent.dev and https://sumhealth.org (the daily demo target).
#     AEOrank's endpoint fetches them, as `aeorank-cli scan` does.
#   - GitHub is fake: fake_github.py on this machine, backed by throwaway bare
#     repos in the run directory. The tokens are random strings made for the
#     run. No real pull request, no real token, nothing sent to github.com.
#   - The model is the scripted test model by default (no key, no cost): token
#     counts are bytes/4 estimates. --model=anthropic uses the aeorank-haiku
#     configuration already on the volary (the founder sets the key himself).
#
# How the volary reaches the services: tools/proofrig is the TLS + HTTP/2 front
# at names the volary resolves to the QEMU host alias 192.88.99.2 (a public-
# range address, so the egress gate accepts it): api.aeorank.proof.test ->
# AEOrank's standalone server, github.proof.test -> the fake GitHub,
# llm.proof.test -> the scripted model. Every call goes through the gate.
#
# Options: --model=mock|anthropic, --keep (leave the proof volary running).
set -u
set -o pipefail
: "${VOLENT_RIG_PORT:=18473}"; export VOLENT_RIG_PORT
HERE="$(cd "$(dirname "$0")" && pwd)"
. "$HERE/../lib/common.sh"
parse_common_args "$@"
need curl; need python3; need node; need git
[ -d "${AEORANK_DIR:-}" ] || fail "set AEORANK_DIR to the AEOrank checkout (branch feat/volent)"
SERVE="$AEORANK_DIR/packages/volent/dist/serve.js"; CLI="$AEORANK_DIR/packages/cli/dist/index.js"
[ -r "$SERVE" ] || fail "build AEOrank's VOLENT endpoints first: pnpm --filter @aeorank/volent build ($SERVE)"
[ -r "$CLI" ] || fail "build aeorank-cli first: pnpm --filter aeorank-cli build ($CLI)"
build_tools

APP_PORT="${AEORANK_PORT:-4078}"; GH_PORT="${FAKE_GITHUB_PORT:-4079}"
API=api.aeorank.proof.test; GH=github.proof.test
SITES='[{"url":"https://aeorank.dev","repo":"test/aeorank-site","base":"main","root":"public/"},{"url":"https://volent.dev","repo":"test/volent-site","base":"main","root":"site/"},{"url":"https://sumhealth.org","repo":"test/sumhealth-site","base":"main","root":"public/"}]'

if [ -z "${VOLENT_URL:-}" ]; then
  [ -r "${VOLENT_PROOF_IMAGE:-}" ] || fail "set VOLENT_PROOF_IMAGE to the Company Fleet image (.raw)"
  "$EX_LIB/proof-volary.sh" status >/dev/null 2>&1 || "$EX_LIB/proof-volary.sh" up || fail "could not boot the proof volary"
  NODE="$("$EX_LIB/proof-volary.sh" node-dir)"; BASE="http://127.0.0.1:$(cat "$NODE/port")"; TOKEN_FILE="$NODE/api-token"
  TARGET="proof volary (Company Fleet image)"; IMAGE_SHA="$(cat "$NODE/image-sha256" 2>/dev/null)"
else resolve_target; fi
RUN_DIR="$HERE/runs/$(date -u +%Y%m%dT%H%M%SZ)"; mkdir -p "$RUN_DIR"
PIDS=""
cleanup_aeorank() { for p in $PIDS; do kill "$p" 2>/dev/null; done; cleanup_common; }
trap cleanup_aeorank EXIT
step "Volary"; check_health

step "Throwaway tokens and repos (nothing real)"
mkdir -p "$RUN_DIR/secrets" "$RUN_DIR/repos"; chmod 700 "$RUN_DIR/secrets"
for t in agent digest github; do head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$RUN_DIR/secrets/$t"; chmod 600 "$RUN_DIR/secrets/$t"; done
for r in aeorank-site:public volent-site:site sumhealth-site:public; do
  name="${r%%:*}"; root="${r#*:}"; bare="$RUN_DIR/repos/test/$name.git"; work="$RUN_DIR/repos/work-$name"
  git init -q --bare "$bare"; git init -q "$work"; mkdir -p "$work/$root"
  printf '<!doctype html><title>%s</title>\n' "$name" > "$work/$root/index.html"
  printf 'User-agent: *\nAllow: /\n' > "$work/$root/robots.txt"
  git -C "$work" add -A; git -C "$work" -c user.name=test -c user.email=test@example.invalid commit -qm "initial site"
  git -C "$work" push -q "$bare" HEAD:refs/heads/main; rm -rf "$work"
  say "  test/$name (bare repo in the run directory, branch main)"
done

step "AEOrank's VOLENT endpoints (standalone server, same handler as the Next.js route) and the fake GitHub"
AEORANK_VOLENT_ENABLED=1 AEORANK_VOLENT_TOKEN="$(cat "$RUN_DIR/secrets/agent")" \
AEORANK_VOLENT_DIGEST_TOKEN="$(cat "$RUN_DIR/secrets/digest")" AEORANK_VOLENT_SITES="$SITES" \
AEORANK_VOLENT_STORE="$RUN_DIR/aeorank-state.json" node "$SERVE" --port "$APP_PORT" > "$RUN_DIR/aeorank.log" 2>&1 &
PIDS="$PIDS $!"
python3 -I "$HERE/fake_github.py" --port "$GH_PORT" --repos "$RUN_DIR/repos" --token-file "$RUN_DIR/secrets/github" \
  --log "$RUN_DIR/fake-github.jsonl" > "$RUN_DIR/fake-github.err" 2>&1 &
PIDS="$PIDS $!"
for _ in $(seq 1 40); do curl -s -o /dev/null "http://127.0.0.1:$APP_PORT/" && curl -s -o /dev/null "http://127.0.0.1:$GH_PORT/" && break; sleep 0.25; done
printf '%s' "$SITES" > "$RUN_DIR/sites.json"

step "Rig: TLS + HTTP/2 front for AEOrank and the fake GitHub, and the scripted model"
RIG_NAMES="llm.proof.test,$API,$GH"
"$EX_BIN/proofrig" -listen "127.0.0.1:$RIG_PORT" -certdir "$RUN_DIR/rig" -names "$RIG_NAMES" \
  -proxy "$API=http://127.0.0.1:$APP_PORT,$GH=http://127.0.0.1:$GH_PORT" \
  -scripts "$HERE/script.json" -log "$RUN_DIR/rig.log" > "$RUN_DIR/rig.err" 2>&1 &
RIG_PID=$!
for _ in $(seq 1 40); do [ -s "$RUN_DIR/rig/ca.pem" ] && break; sleep 0.25; done
kill -0 "$RIG_PID" 2>/dev/null || fail "proofrig did not start: $(cat "$RUN_DIR/rig.err")"
set_model with-fixtures   # node model: carries the rig CA and host names for every destination

step "AEOrank on VOLENT: provision, schedules, scores vs the CLI, approval + PR, budget, digest"
python3 -I "$HERE/e2e.py" --volary "$BASE" --token-file "$TOKEN_FILE" --run-dir "$RUN_DIR" \
  --rig-port "$RIG_PORT" --rig-addr "$RIG_ADDR" --ca "$RUN_DIR/rig/ca.pem" --api-host "$API" --github-host "$GH" \
  --aeorank-url "http://127.0.0.1:$APP_PORT" --agent-token-file "$RUN_DIR/secrets/agent" \
  --digest-token-file "$RUN_DIR/secrets/digest" --github-token-file "$RUN_DIR/secrets/github" \
  --sites-json "$RUN_DIR/sites.json" --fake-github-log "$RUN_DIR/fake-github.jsonl" --repos "$RUN_DIR/repos" \
  --cli "node $CLI" --model "$MODEL_MODE" 2>&1 | tee "$RUN_DIR/e2e.log"
RC=${PIPESTATUS[0]}

step "Signed run record, verified independently"
save_record "$RUN_DIR" "aeorank-scan,aeorank-fix"
api GET '/v1/system/egress/log?limit=1000' > "$RUN_DIR/egress.json"
rm -rf "$RUN_DIR/secrets"
say "evidence: $RUN_DIR (results.json, e2e.log, aeorank.log, fake-github.jsonl, rig.log, egress.json, run-record.json, verify.txt)"
if [ -z "${VOLENT_URL:-}" ] && [ "$KEEP" != 1 ]; then "$EX_LIB/proof-volary.sh" down >/dev/null; fi
[ "$RC" = 0 ] && [ "${RECORD_RC:-1}" = 0 ] && say "PASS" || { say "FAIL (e2e rc=$RC, record rc=${RECORD_RC:-?})"; exit 1; }
