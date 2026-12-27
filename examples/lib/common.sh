# Shared by the examples' run.sh scripts. Source it; do not run it.
# Works with the bash that ships with macOS (3.2).
#
# Target volary, first match wins:
#   VOLENT_URL + VOLENT_TOKEN_FILE   any volary's control API (a hosted one, when the hosted client ships)
#   --model mock (the default)       a private proof volary on this machine (lib/proof-volary.sh), started if needed
#   --model anthropic                the volary `volent up` runs on this machine
#
# The API token is read from a file and passed to curl through a config
# stream, never on a command line. A model key is read with hidden input,
# piped to the volary, and unset; it is never printed or written to disk.

EX_LIB="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
EX_ROOT="$(dirname "$EX_LIB")"
EX_TOOLS="$EX_ROOT/tools"
EX_BIN="$EX_TOOLS/bin"
RIG_PORT="${VOLENT_RIG_PORT:-18471}"
RIG_ADDR="192.88.99.2"   # the proof volary's host alias (see proof-volary.sh)
RIG_PID=""
MODEL_MODE="mock"
AUTO_APPROVE=0
KEEP=0
REAL_MODEL="${VOLENT_MODEL:-claude-sonnet-5-5}"

say()  { printf '%s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
fail() { printf '\nFAILED: %s\n' "$*" >&2; exit 1; }
now_ms() { python3 -I -c 'import time; print(int(time.time()*1000))'; }

parse_common_args() {
  for arg in "$@"; do
    case "$arg" in
      --model=*) MODEL_MODE="${arg#--model=}" ;;
      --mock) MODEL_MODE=mock ;;
      --real|--anthropic) MODEL_MODE=anthropic ;;
      --yes) AUTO_APPROVE=1 ;;
      --keep) KEEP=1 ;;
      --cleanup) CLEANUP=1 ;;
      -h|--help) sed -n '2,25p' "$0"; exit 0 ;;
      *) fail "unknown option: $arg (see --help)" ;;
    esac
  done
  case "$MODEL_MODE" in mock|anthropic) ;; *) fail "--model must be mock or anthropic" ;; esac
}

need() { command -v "$1" >/dev/null || fail "$1 is required"; }

build_tools() {
  mkdir -p "$EX_BIN"
  for t in proofrig verify-record; do
    if [ ! -x "$EX_BIN/$t" ] || [ -n "$(find "$EX_TOOLS/$t" -newer "$EX_BIN/$t" -name '*.go' 2>/dev/null)" ]; then
      command -v go >/dev/null || fail "go is required to build examples/tools ($t)"
      (cd "$EX_TOOLS" && go build -o "bin/$t" "./$t") || fail "could not build $t"
    fi
  done
}

# ---------------------------------------------------------------- target
resolve_target() {
  if [ -n "${VOLENT_URL:-}" ]; then
    BASE="${VOLENT_URL%/}"
    [ -r "${VOLENT_TOKEN_FILE:-}" ] || fail "VOLENT_URL needs VOLENT_TOKEN_FILE (a file holding the API token)"
    TOKEN_FILE="$VOLENT_TOKEN_FILE"; TARGET="remote volary $BASE"
    return
  fi
  if [ "$MODEL_MODE" = mock ]; then
    "$EX_LIB/proof-volary.sh" status >/dev/null 2>&1 || "$EX_LIB/proof-volary.sh" up || fail "could not start the proof volary"
    NODE="$("$EX_LIB/proof-volary.sh" node-dir)"; TARGET="proof volary (this machine, separate from volent up)"
  else
    NODE="${VOLENT_NODE_DIR:-$HOME/Library/Application Support/Volent/node}"
    [ "$(uname -s)" = Darwin ] || NODE="${VOLENT_NODE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/volent/node}"
    TARGET="your volary (volent up)"
  fi
  [ -r "$NODE/port" ] && [ -r "$NODE/api-token" ] || fail "no running volary in $NODE"
  BASE="http://127.0.0.1:$(cat "$NODE/port")"; TOKEN_FILE="$NODE/api-token"
  IMAGE_SHA="$(cat "$NODE/image-sha256" 2>/dev/null || true)"
}

BODY_FILE="$(mktemp -t volent-ex.XXXXXX)" || fail "mktemp"
cleanup_common() { rm -f "$BODY_FILE" "$BODY_FILE.st"; [ -n "$RIG_PID" ] && kill "$RIG_PID" 2>/dev/null; return 0; }
trap cleanup_common EXIT

st() { cat "$BODY_FILE.st" 2>/dev/null; }
# api METHOD PATH [content-type]   (request body, if any, on stdin)
api() {
  local method="$1" path="$2" ctype="${3:-}" code
  local data=()
  if [ -n "$ctype" ]; then data=(-H "content-type: $ctype" --data-binary @-); fi
  case "$method" in GET|HEAD) ;; *) data+=(-H "Idempotency-Key: ex-$(date +%s)-$RANDOM$RANDOM") ;; esac
  code="$(curl -sS -o "$BODY_FILE" -w '%{http_code}' -X "$method" --max-time 60 \
    -K <(printf 'header = "Authorization: Bearer %s"\n' "$(tr -d '\n' < "$TOKEN_FILE")") \
    ${data[@]+"${data[@]}"} "$BASE$path")" || code=000
  printf '%s' "$code" > "$BODY_FILE.st"
  cat "$BODY_FILE"
}

# jget EXPR : a Python expression over the JSON on stdin (bound to d)
jget() { python3 -I -c 'import json,sys
d=json.load(sys.stdin)
v=eval(sys.argv[1])
print("" if v is None else (v if isinstance(v,str) else json.dumps(v)))' "$1"; }

check_health() {
  local h; h="$(api GET /v1/system/health)"
  [ "$(st)" = 200 ] || fail "control API did not answer on $BASE (HTTP $(st))"
  say "target: $TARGET"
  say "control API $(printf '%s' "$h" | jget 'd["status"]'), runtime $(printf '%s' "$h" | jget 'd["probes"]["runtime"]')${IMAGE_SHA:+, image sha256 ${IMAGE_SHA:0:8}}"
}

# ---------------------------------------------------------------- fixture services + scripted model
# start_rig NAMES FIXTURES SCRIPTS   (comma-separated)
start_rig() {
  RUN_DIR="${RUN_DIR:-$(mktemp -d -t volent-ex-run.XXXXXX)}"; mkdir -p "$RUN_DIR"
  RIG_NAMES="llm.proof.test,$1"
  "$EX_BIN/proofrig" -listen "127.0.0.1:$RIG_PORT" -certdir "$RUN_DIR/rig" -names "$RIG_NAMES" \
    -fixtures "$2" -scripts "$3" -log "$RUN_DIR/rig.log" > "$RUN_DIR/rig.err" 2>&1 &
  RIG_PID=$!
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
    [ -s "$RUN_DIR/rig/ca.pem" ] && curl -sk --max-time 1 "https://127.0.0.1:$RIG_PORT/" -o /dev/null 2>/dev/null && break; sleep 0.25
  done
  kill -0 "$RIG_PID" 2>/dev/null || fail "proofrig did not start: $(cat "$RUN_DIR/rig.err")"
  say "fixture services + scripted model on https://127.0.0.1:$RIG_PORT (the volary reaches them as $RIG_ADDR)"
}

# The model document for PUT /v1/system/model. Mock: the scripted model at
# llm.proof.test. Real: Anthropic. With fixture hosts, a real model goes through
# Anthropic's OpenAI-compatible endpoint, because only that provider kind can
# carry the fixture CA and host names (ca_pem, host_entries).
set_model() { # [with-fixtures]
  local fixtures="${1:-}" doc_py
  step "Model"
  if [ "$MODEL_MODE" = mock ]; then
    python3 -I - "$RUN_DIR/rig/ca.pem" "$RIG_NAMES" "$RIG_ADDR" "$RIG_PORT" > "$RUN_DIR/model.json" <<'PY'
import json, sys
ca, names, addr, port = open(sys.argv[1]).read(), sys.argv[2].split(","), sys.argv[3], sys.argv[4]
print(json.dumps({"provider": "openai_compatible", "host": "llm.proof.test:%s" % port, "base_path": "/v1",
  "api_key": "proofrig-not-a-secret", "model": "proof-script", "ca_pem": ca,
  "host_entries": dict({n: addr for n in names}, **{"metadata.proof.test": "169.254.169.254"})}))
PY
    api PUT /v1/system/model application/json < "$RUN_DIR/model.json" >/dev/null
    rm -f "$RUN_DIR/model.json"
    [ "$(st)" = 200 ] || fail "the volary refused the model settings (HTTP $(st)): $(cat "$BODY_FILE")"
    PROVIDER=openai_compatible; MODEL_NAME=proof-script; META_HOST=metadata.proof.test
    say "model: scripted test model (no key, no cost); tokens it reports are estimates"
    return
  fi
  printf 'Paste your Anthropic API key (input hidden, Enter to keep the key already set): '
  IFS= read -rs KEY </dev/tty; printf '\n'
  if [ -n "$KEY" ]; then
    case "$KEY" in *[!A-Za-z0-9_-]*) unset KEY; fail "that does not look like an Anthropic API key" ;; esac
    if [ -n "$fixtures" ]; then
      # Key goes through printf (a builtin) into a pipe: never argv, never a file.
      { printf '{"provider":"openai_compatible","host":"api.anthropic.com","base_path":"/v1","model":"%s","api_key":"%s",' "$REAL_MODEL" "$KEY"
        python3 -I -c 'import json,sys; print(json.dumps({"ca_pem": open(sys.argv[1]).read(), "host_entries": {n: sys.argv[3] for n in sys.argv[2].split(",") if n != "llm.proof.test"}})[1:])' \
          "$RUN_DIR/rig/ca.pem" "$RIG_NAMES" "$RIG_ADDR"; } | api PUT /v1/system/model application/json >/dev/null
      PROVIDER=openai_compatible
    else
      printf '{"provider":"anthropic","api_key":"%s","model":"%s"}' "$KEY" "$REAL_MODEL" | api PUT /v1/system/model application/json >/dev/null
      PROVIDER=anthropic
    fi
    unset KEY
    [ "$(st)" = 200 ] || fail "the volary refused the model settings (HTTP $(st)): $(cat "$BODY_FILE")"
  else
    PROVIDER="$(api GET /v1/system/model | jget 'd.get("provider")')"
  fi
  unset KEY
  MODEL_NAME="$REAL_MODEL"
  local m; m="$(api GET /v1/system/model)"
  [ "$(printf '%s' "$m" | jget 'd.get("key_set")')" = true ] || fail "no model key is set on the volary"
  say "model: $(printf '%s' "$m" | jget 'd["provider"]') / $(printf '%s' "$m" | jget 'd.get("model")'), key fingerprint $(printf '%s' "$m" | jget 'd.get("key_fingerprint")')"
}

# render MANIFEST : fill {{RIG}} {{PROVIDER}} {{MODEL}}
render() { sed -e "s/{{META_HOST}}/${META_HOST:-169.254.169.254.nip.io}/g" -e "s/{{RIG}}/$RIG_PORT/g" -e "s/{{PROVIDER}}/$PROVIDER/g" -e "s/{{MODEL}}/$MODEL_NAME/g" "$1"; }

# apply FILE : prints the HTTP status; body in $BODY_FILE
apply() { api DELETE "/v1/agents/$(sed -n 's/^  name: //p' "$1" | head -1)" >/dev/null; render "$1" | api POST /v1/agents application/yaml >/dev/null; st; }

last_run() { api GET "/v1/agents/$1" | jget 'd.get("loop",{}).get("run")'; }

egress_mark() { api GET '/v1/system/egress/log?limit=500' | jget 'max([e["at"] for e in d["entries"]] or [0])'; }

trigger() { # NAME INPUT
  TRIG_BEFORE="$(last_run "$1")"
  EGRESS_SINCE="$(egress_mark)"
  TRIG_T0="$(now_ms)"
  python3 -I -c 'import json,sys; print(json.dumps({"input": sys.argv[1]}))' "$2" |
    api POST "/v1/agents/$1/trigger" application/json >/dev/null
  case "$(st)" in 200|201|202) ;; *) fail "trigger $1 failed (HTTP $(st)): $(cat "$BODY_FILE")" ;; esac
}

# decide NAME APPROVAL_JSON -> echoes approved|rejected. Override per example.
decide_default() {
  if [ "$AUTO_APPROVE" = 1 ]; then echo approved; return; fi
  local ans; printf '  Approve this call? [y/N] ' >/dev/tty; read -r ans </dev/tty || ans=n
  case "$ans" in y|Y|yes) echo approved ;; *) echo rejected ;; esac
}

APPROVALS_LOG=""   # lines: "<decision> <required_for> <sha256> <held_ms>"
handle_approval() { # NAME DETAIL
  local ap id sha req art dec held_t0
  ap="$(printf '%s' "$2" | jget 'd["approval"]')"
  id="$(printf '%s' "$ap" | jget 'd["id"]')"; sha="$(printf '%s' "$ap" | jget 'd["artifact_sha256"]')"
  req="$(printf '%s' "$ap" | jget 'd.get("required_for")')"; art="$(printf '%s' "$ap" | jget 'd.get("artifact")')"
  held_t0="${APPROVAL_SEEN:-$(now_ms)}"
  say ""
  say "  $1 is WAITING FOR A PERSON ($req). It wants to run:"
  printf '%s\n' "$art" | sed 's/^/      /' | cut -c1-200
  if command -v decide >/dev/null 2>&1; then dec="$(decide "$1" "$ap")"; else dec="$(decide_default)"; fi
  python3 -I -c 'import json,sys; print(json.dumps({"decision":sys.argv[1],"artifact_sha256":sys.argv[2]}))' "$dec" "$sha" |
    api POST "/v1/approvals/$id" application/json >/dev/null
  [ "$(st)" = 200 ] || fail "approval call failed (HTTP $(st)): $(cat "$BODY_FILE")"
  local held=$(( $(now_ms) - held_t0 ))
  say "  -> $dec by $( [ "$AUTO_APPROVE" = 1 ] && echo 'the script (--yes)' || echo you ), bound to sha256 ${sha:0:16}...; held ${held} ms"
  APPROVALS_LOG="$APPROVALS_LOG$dec $req $sha $held
"
  APPROVAL_SEEN=""
}

# wait_done NAME : polls until the triggered run has an outcome; answers approvals.
wait_done() {
  local n="$1" d s run outcome t0; t0=$(date +%s)
  while :; do
    d="$(api GET "/v1/agents/$n")"
    s="$(printf '%s' "$d" | jget 'd.get("status")')"
    run="$(printf '%s' "$d" | jget 'd.get("loop",{}).get("run")')"
    outcome="$(printf '%s' "$d" | jget 'd.get("loop",{}).get("outcome")')"
    if [ "$s" = waiting_approval ] && [ -z "$(printf '%s' "$d" | jget 'd.get("approval") and d["approval"].get("id")')" ]; then sleep 1; continue; fi
    if [ "$s" = waiting_approval ]; then APPROVAL_SEEN="${APPROVAL_SEEN:-$(now_ms)}"; handle_approval "$n" "$d"; continue; fi
    if [ "$s" = failed ] && [ "$(printf '%s' "$d" | jget 'd.get("failure_reason")')" = approval_rejected ]; then
      DETAIL="$d"; RUN_MS=$(( $(now_ms) - TRIG_T0 )); STOPPED_BY_PERSON=1; return 0
    fi
    [ "$s" = failed ] && fail "$n failed: $(printf '%s' "$d" | jget 'd.get("failure_reason")')"
    if [ -n "$run" ] && [ "$run" != "$TRIG_BEFORE" ] && [ -n "$outcome" ]; then
      DETAIL="$d"; RUN_MS=$(( $(now_ms) - TRIG_T0 )); return 0
    fi
    [ $(( $(date +%s) - t0 )) -lt "${VOLENT_POLL_SECONDS:-900}" ] || fail "$n did not finish (status $s)"
    sleep 1
  done
}

# egress_lines AGENT : the gate's log for one agent since its last trigger, one line per decision
egress_lines() {
  api GET '/v1/system/egress/log?limit=500' | python3 -I -c 'import json,sys
d=json.load(sys.stdin); a=sys.argv[1]; since=int(sys.argv[2] or 0)
for e in d["entries"]:
    if e.get("agent")==a and not e.get("system") and e["at"]>since:
        print("%s %s %s %s" % (e["verdict"].upper(), e["host"], e.get("reason") or "-", e.get("status") or "-"))' "$1" "${2:-${EGRESS_SINCE:-0}}"
}

# save_record OUTDIR AGENTS : fetch a fresh signed record and verify it
save_record() {
  local out="$1" agents="$2" nonce
  mkdir -p "$out"
  nonce="$(python3 -I -c 'import secrets; print(secrets.token_hex(16))')"
  api GET "/v1/system/attestation?nonce=$nonce" > "$out/run-record.json"
  [ "$(st)" = 200 ] || fail "signed record unavailable (HTTP $(st))"
  printf '%s\n' "$nonce" > "$out/nonce.txt"
  "$EX_BIN/verify-record" -nonce "$nonce" -agents "$agents" "$out/run-record.json" > "$out/verify.txt" 2>&1
  RECORD_RC=$?
  sed 's/^/    /' "$out/verify.txt"
}

# cost_estimate TOKENS_IN TOKENS_OUT : USD at Claude Sonnet 5.5 list price ($2 / $10 per million, 2026-11 price table)
cost_estimate() { python3 -I -c 'import sys; i,o=int(sys.argv[1]),int(sys.argv[2]); print("%.5f" % (i*2/1e6 + o*10/1e6))' "$1" "$2"; }

# rig_tokens AGENTPREFIX-free: sum the scripted model's token estimates in rig.log
rig_tokens() { python3 -I -c 'import json,sys
i=o=n=0
for l in open(sys.argv[1]):
    e=json.loads(l)
    if e.get("kind")=="model" and sys.argv[2] in ",".join(e.get("tools_offered") or []):
        i+=e["tokens_in_est"]; o+=e["tokens_out_est"]; n+=1
print(i,o,n)' "$RUN_DIR/rig.log" "$1"; }

verdict() { # PASS|FAIL text
  if [ "$1" = PASS ]; then say "PASS  $2"; else say "FAIL  $2"; RC=1; fi
  printf '%s\t%s\n' "$1" "$2" >> "$RUN_DIR/verdicts.tsv"
}
