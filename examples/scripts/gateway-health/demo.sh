#!/usr/bin/env bash
# End-to-end acceptance demo for script sedimentation (contract-script-sedimentation.md).
# usage: bash examples/scripts/gateway-health/demo.sh   (needs agentkit on PATH; uses port 3000)
set -u
EX="$(cd "$(dirname "$0")" && pwd)"
D="$(mktemp -d)"; cd "$D"
git init -q && git -c user.name=demo -c user.email=demo@localhost commit -q --allow-empty -m init
mkdir prop broken
cp "$EX/script.py" prop/ && cp -r "$EX/fixtures" prop/
cp "$EX/broken_no_wait.py" broken/script.py && cp -r "$EX/fixtures" broken/
P="probe local gateway /api/status; restart if down; wait until up"
IN="{\"url\":\"http://127.0.0.1:3000/api/status\",\"restart\":[\"python3\",\"$EX/stub_gateway.py\",\"3000\",\"--delay\",\"1\"],\"timeout_s\":20}"
step() { echo; echo "== $*"; }
step "1 broken variant (no wait loop) -> must be refused storage"
agentkit script store gateway-health --file broken/script.py --purpose "$P"
step "2 registry after refusal"
agentkit script list
step "3 real script -> verify fixtures, store"
agentkit script store gateway-health --file prop/script.py --purpose "$P" --input url --input restart --input timeout_s --output was_up --output restarted --output up --output status --output waited_s
step "4 gateway down (curl code below); manager runs the script directly"
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3000/api/status
agentkit script run gateway-health --input "$IN"
step "5 run again: gateway already up, no restart"
agentkit script run gateway-health --input "$IN"
step "6 kill the gateway, run again"
pkill -f "stub_gateway.py 3000"; sleep 0.5
agentkit script run gateway-health --input "$IN"
step "7 edit without re-verification -> next run blocked"
cp prop/script.py prop/edited.py && echo "# tweak" >> prop/edited.py
agentkit script edit gateway-health --file prop/edited.py
agentkit script run gateway-health --input "$IN"
step "8 track record"
agentkit script show gateway-health
pkill -f "stub_gateway.py 3000" || true
rm -rf "$D"
