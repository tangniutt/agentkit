# Script sedimentation — acceptance demo transcript

Run: `bash examples/scripts/gateway-health/demo.sh` on 2026-12-08T16:39Z (Linux, Python 3.12). The gateway is `stub_gateway.py` on 127.0.0.1:3000 standing in for the local new-api instance (not available in this environment); the operation, fixtures and checks are the real ones.

Findings while sedimenting: (1) fixture stand-ins leaked between runs until each stub was tied to the life of the script that launched it; (2) the first production run failed (HTTP 403 via an inherited HTTP_PROXY) although all fixtures passed, because `script run` inherited the caller environment while fixtures ran in a minimal one. Fixed both ways: the script bypasses proxies for loopback, and `script run` now uses the same minimal environment as verification. The failed run suspended the script as the contract requires.

```

== 1 broken variant (no wait loop) -> must be refused storage
{"ok":true,"data":{"name":"gateway-health","purpose":"probe local gateway /api/status; restart if down; wait until up","status":"unverified","stored":false,"verification":{"fixtures":[{"name":"down-restart-up","kind":"success","ok":false,"why":"exit 1: gateway still down after restart and 10s wait (last status None)","elapsed_s":0.359,"actual":{"exit":1,"stdout":"","stderr":"gateway still down after restart and 10s wait (last status None)\n"}},{"name":"edge-slow-start","kind":"success","ok":false,"why":"exit 1: gateway still down after restart and 12s wait (last status None)","elapsed_s":0.35,"actual":{"exit":1,"stdout":"","stderr":"gateway still down after restart and 12s wait (last status None)\n"}},{"name":"failure-non-loopback-refused","kind":"failure","ok":true,"why":"","elapsed_s":0.106},{"name":"failure-restart-does-nothing","kind":"failure","ok":true,"why":"","elapsed_s":0.362}],"problems":[]}},"error":null,"truncated":true,"next":"agentkit script verify gateway-health"}

== 2 registry after refusal
{"ok":true,"data":{"total":0,"scripts":[],"hint":"agentkit script show NAME | run NAME --input JSON | verify NAME"},"error":null,"truncated":false,"next":null}

== 3 real script -> verify fixtures, store
{"ok":true,"data":{"name":"gateway-health","status":"verified","stored":true,"verified_at":"2026-12-08T16:39:55Z","fixtures":4,"path":".agentkit/scripts/gateway-health/script.py","next":"agentkit script run gateway-health --input '{}'"},"error":null,"truncated":false,"next":null}

== 4 gateway down (curl code below); manager runs the script directly
000
{"ok":true,"data":{"name":"gateway-health","exit":0,"elapsed_s":1.341,"tokens":0,"output":{"url":"http://127.0.0.1:3000/api/status","was_up":false,"restarted":true,"up":true,"status":200,"waited_s":1.3}},"error":null,"truncated":false,"next":null}

== 5 run again: gateway already up, no restart
{"ok":true,"data":{"name":"gateway-health","exit":0,"elapsed_s":0.08,"tokens":0,"output":{"url":"http://127.0.0.1:3000/api/status","was_up":true,"restarted":false,"up":true,"status":200,"waited_s":0.0}},"error":null,"truncated":false,"next":null}

== 6 kill the gateway, run again
{"ok":true,"data":{"name":"gateway-health","exit":0,"elapsed_s":1.351,"tokens":0,"output":{"url":"http://127.0.0.1:3000/api/status","was_up":false,"restarted":true,"up":true,"status":200,"waited_s":1.3}},"error":null,"truncated":false,"next":null}

== 7 edit without re-verification -> next run blocked
{"ok":true,"data":{"name":"gateway-health","status":"unverified","edited":true,"next":"agentkit script verify gateway-health --file prop/edited.py then re-store"},"error":null,"truncated":true,"next":"agentkit script verify gateway-health --file prop/edited.py"}
{"ok":false,"data":null,"error":{"what":"script gateway-health changed since verification","why":"any edit invalidates verification; run the fixtures again before use","next":"agentkit script verify gateway-health","code":"AK-SCRIPT-UNVERIFIED","run":"r1208164000e892"},"truncated":false,"next":"agentkit script verify gateway-health"}

== 8 track record
{"ok":true,"data":{"name":"gateway-health","purpose":"probe local gateway /api/status; restart if down; wait until up","inputs":["url","restart","timeout_s"],"outputs":["was_up","restarted","up","status","waited_s"],"status":"unverified","source_tasks":[],"runs":3,"failures":0,"code_sha":"a1355eefa9bc52cc","stale":true,"fixtures":4,"path":".agentkit/scripts/gateway-health/script.py"},"error":null,"truncated":false,"next":null}
```
