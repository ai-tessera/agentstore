#!/usr/bin/env bash
# AgentStore E2E (end-to-end automation, scripted distillation of the libos manual verification)
# Full chain: start service → memory write/search → knowledge import idempotency → sync backup → restore round-trip
# Self-contained: isolated HOME (opencode/agentstore state in a temp dir) + dedicated ports (9541/4417) + local storage
# Usage: tests/e2e/run_e2e.sh (exit code is the result); requires the opencode CLI and a fastembed model cache on this machine
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
REAL_HOME="${HOME}"
E2E_HOME=$(mktemp -d)
PORT_API=9541
PORT_OC=4417
PASS=0
FAIL=0

ok()   { PASS=$((PASS+1)); echo "  ✅ $1"; }
bad()  { FAIL=$((FAIL+1)); echo "  ❌ $1"; }
step() { echo; echo "=== $1 ==="; }

cleanup() {
  set +e
  curl -s -X POST "http://127.0.0.1:${PORT_API}/shutdown" >/dev/null 2>&1
  kill "$(cat "${E2E_HOME}/api.pid" 2>/dev/null)" 2>/dev/null
  kill "$(cat "${E2E_HOME}/oc.pid" 2>/dev/null)" 2>/dev/null
  sleep 1
  rm -rf "${E2E_HOME}"
  echo; echo "E2E result: PASS=${PASS} FAIL=${FAIL}"
}
trap cleanup EXIT

export HOME="${E2E_HOME}"
export AGENTSTORE_CONFIG="${E2E_HOME}/config.yaml"
export AGENTSTORE_PORT="${PORT_API}"
export HF_HUB_OFFLINE=1
export FASTEMBED_CACHE_PATH="${REAL_HOME}/.cache/agentstore-fastembed"
export PATH="${ROOT}/.venv/bin:${PATH}"

step "0. Prerequisites"
command -v opencode >/dev/null && ok "opencode available" || { bad "opencode missing"; exit 1; }
[[ -d "${FASTEMBED_CACHE_PATH}" ]] && ok "fastembed model cache" || { bad "model cache missing (${FASTEMBED_CACHE_PATH})"; exit 1; }

step "1. Start opencode serve (${PORT_OC}) and inject a synthetic session"
mkdir -p "${E2E_HOME}/proj"
cd "${E2E_HOME}/proj" && git init -q
python3 - << 'PYEOF'
import json, time, hashlib
now = int(time.time()*1000)
wd = "/tmp"  # placeholder, replaced at runtime
PYEOF
WD="${E2E_HOME}/proj"
python3 - "$WD" << 'PYEOF'
import json, time, hashlib, sys
wd = sys.argv[1]
now = int(time.time()*1000)
pid = hashlib.sha1(wd.encode()).hexdigest()
export = {
  "info": {"id": "session-e2e-001", "slug": "e2e-test", "projectID": pid, "directory": wd,
           "path": "", "title": "E2E synthetic session", "agent": "build",
           "model": {"id": "unknown", "providerID": "unknown"}, "version": "1.19.4",
           "time": {"created": now-60000, "updated": now}},
  "messages": [
    {"info": {"id": "msg-e2e-u", "sessionID": "session-e2e-001", "role": "user",
              "time": {"created": now-60000}, "agent": "build",
              "model": {"providerID": "unknown", "modelID": "unknown"}, "summary": {"diffs": []}},
     "parts": [{"id": "prt-e2e-1", "sessionID": "session-e2e-001", "messageID": "msg-e2e-u",
                "type": "text", "text": "E2E verification: restore this session cross-device"}]},
    {"info": {"id": "msg-e2e-a", "sessionID": "session-e2e-001", "role": "assistant",
              "time": {"created": now-50000}, "agent": "build", "mode": "build",
              "parentID": "msg-e2e-u", "providerID": "unknown", "modelID": "unknown",
              "path": {"cwd": wd, "root": wd}, "cost": 0, "finish": "stop",
              "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}}},
     "parts": [{"id": "prt-e2e-2", "sessionID": "session-e2e-001", "messageID": "msg-e2e-a",
                "type": "text", "text": "Acknowledged, recorded"}]}
  ]}
open(f"{wd}/export.json", "w").write(json.dumps(export, ensure_ascii=False))
PYEOF
opencode import "${WD}/export.json" >/dev/null 2>&1 && ok "synthetic session injected"
opencode serve --hostname 127.0.0.1 --port "${PORT_OC}" >/dev/null 2>&1 &
echo $! > "${E2E_HOME}/oc.pid"
for _ in $(seq 1 20); do curl -sf "http://127.0.0.1:${PORT_OC}/global/health" >/dev/null 2>&1 && break; sleep 0.5; done
curl -sf "http://127.0.0.1:${PORT_OC}/global/health" >/dev/null && ok "opencode serve ready"

step "2. Start AgentStore (${PORT_API}, local storage + sync pointing at opencode serve)"
cat > "${AGENTSTORE_CONFIG}" << EOF
storage:
  backend: local
  path: ${E2E_HOME}/data
vector_store:
  provider: qdrant
  qdrant: {path: ${E2E_HOME}/qdrant, collection_name: e2e, embedding_model_dims: 1024}
llm:
  provider: openai
  config: {model: dummy, openai_base_url: http://127.0.0.1:9, api_key: dummy}
embedder:
  provider: fastembed
  config: {model: thenlper/gte-large}
sync:
  enabled: true
  opencode_url: http://127.0.0.1:${PORT_OC}
  directory: auto
  interval_seconds: 2
EOF
"${ROOT}/.venv/bin/python" -m agentstore_cli.main serve > "${E2E_HOME}/api.log" 2>&1 &
echo $! > "${E2E_HOME}/api.pid"
for _ in $(seq 1 40); do curl -sf "http://127.0.0.1:${PORT_API}/health" >/dev/null 2>&1 && break; sleep 0.5; done
curl -sf "http://127.0.0.1:${PORT_API}/health" >/dev/null && ok "AgentStore ready"

step "3. Knowledge import (verbatim, idempotent double-run)"
DOC_CONTENT="E2E knowledge doc: portable runtime verification points"
curl -sf -X POST "http://127.0.0.1:${PORT_API}/knowledge/docs" \
  -H "Content-Type: application/json" \
  -d "{\"source\": \"e2e.md\", \"user_id\": \"default\", \"content\": \"${DOC_CONTENT}\"}" >/dev/null \
  && ok "knowledge import" || bad "knowledge import"
curl -sf -X POST "http://127.0.0.1:${PORT_API}/knowledge/docs" \
  -H "Content-Type: application/json" \
  -d "{\"source\": \"e2e.md\", \"user_id\": \"default\", \"content\": \"${DOC_CONTENT}\"}" >/dev/null \
  && ok "re-import idempotent without error" || bad "re-import errored"
FOUND=$(curl -s -X POST "http://127.0.0.1:${PORT_API}/v3/memories/" \
  -H "Content-Type: application/json" -d '{"user_id": "default"}' \
  | python3 -c "import json,sys; d=json.load(sys.stdin); ms=d.get('results', d if isinstance(d, list) else []); print(any('portable runtime verification points' in (m.get('memory') or '') for m in ms))")
[[ "${FOUND}" == "True" ]] && ok "knowledge retrievable" || bad "knowledge not retrievable (FOUND=${FOUND})"

step "4. sync backup (auto discovery → export.json lands in storage)"
sleep 4  # wait for the interval poll
SYNCED=$(curl -s "http://127.0.0.1:${PORT_API}/sync/sessions" | python3 -c "import json,sys; print(json.load(sys.stdin).get('total', 0))")
[[ "${SYNCED}" -ge 1 ]] && ok "sync backed up ${SYNCED} sessions" || bad "sync backed up no sessions"
[[ -f "${E2E_HOME}/data/sessions/default/session-e2e-001/export.json" ]] && ok "export.json landed in storage" || bad "export.json missing"

step "5. restore round-trip (export.json → opencode import recovers)"
EXPORT_OK=$(curl -s "http://127.0.0.1:${PORT_API}/sync/export/session-e2e-001" | python3 -c "import json,sys; d=json.load(sys.stdin); print(len(d.get('messages', [])))")
[[ "${EXPORT_OK}" == "2" ]] && ok "sync/export read back 2 messages" || bad "sync/export read-back abnormal (${EXPORT_OK})"
RESTORE_OUT=$(cd "${E2E_HOME}/proj" && opencode import <(curl -s "http://127.0.0.1:${PORT_API}/sync/export/session-e2e-001") 2>&1)
echo "${RESTORE_OUT}" | grep -q "Imported session" && ok "restore round-trip succeeded" || bad "restore failed: ${RESTORE_OUT}"

exit $((FAIL > 0 ? 1 : 0))
