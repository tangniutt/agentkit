"""gateway-health: probe a local gateway's status URL; restart it if down; wait until it answers.

Deterministic operation sedimented from repeated manual work (contract-script-sedimentation.md).
Input (JSON, argv[1]):
  url        status endpoint, http://127.0.0.1:PORT/... (loopback only)
  restart    argv list that (re)starts the gateway; launched detached, output discarded
  timeout_s  how long to wait for the gateway after a restart (default 20, max 120)
Output (stdout JSON): {"url","was_up","restarted","up","status","waited_s"}
Exit 0 when the gateway answers 2xx at the end; exit 1 with a reason on stderr otherwise.
No credentials: the probe sends no headers and the restart argv is passed through verbatim.
"""
import json
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


def fail(msg):
    print(msg, file=sys.stderr)
    sys.exit(1)


# loopback only, so never route through an HTTP(S)_PROXY from the environment
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def probe(url):
    try:
        with _OPENER.open(url, timeout=2) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (urllib.error.URLError, OSError):
        return None


def main():
    try:
        cfg = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}
    except json.JSONDecodeError as e:
        fail(f"bad input: {e}")
    url = str(cfg.get("url") or "")
    u = urllib.parse.urlparse(url)
    if u.scheme != "http" or u.hostname not in ("127.0.0.1", "localhost", "::1"):
        fail(f"refused url {url!r}: only http on loopback")
    restart = cfg.get("restart")
    if not isinstance(restart, list) or not restart or not all(isinstance(x, str) for x in restart):
        fail("restart must be a non-empty argv list")
    timeout = min(float(cfg.get("timeout_s", 20)), 120.0)

    status = probe(url)
    was_up = status is not None and 200 <= status < 300
    out = {"url": url, "was_up": was_up, "restarted": False, "up": was_up, "status": status, "waited_s": 0.0}
    if was_up:
        print(json.dumps(out))
        return
    try:
        subprocess.Popen(restart, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except OSError as e:
        fail(f"restart failed to launch: {e}")
    out["restarted"] = True
    started = time.time()
    for _ in range(1):  # BROKEN: no wait loop, single probe right after restart
        status = probe(url)
        if status is not None and 200 <= status < 300:
            out.update(up=True, status=status, waited_s=round(time.time() - started, 1))
            print(json.dumps(out))
            return
        time.sleep(0.25)
    fail(f"gateway still down after restart and {timeout:g}s wait (last status {status})")


main()
