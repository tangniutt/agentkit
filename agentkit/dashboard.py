"""Read-only, stdlib-only run dashboard: static snapshot and live local server.

Both the static HTML writer and the live HTTP server render from the same
``collect_state(runs_dir)`` snapshot.  Nothing in this module mutates the
runs directory (no recovery, no journal, no inbox/state writes).
"""

from __future__ import annotations

import ipaddress
import json
import socket
import sys
import time
from pathlib import Path
from typing import Any

from . import inbox as inbox_mod
from . import supervisor as duty
from .store import RunStore, read_json

# Directories under runs-dir that are never run directories.
_NON_RUN_DIRS = {
    "worktrees",
    duty.QUEUE_DIRNAME,
    duty.INBOX_DIRNAME,
    duty.GROUPS_DIRNAME,
}


def _text_or_none(value: Any) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) else str(value)


def _int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _elapsed_seconds(status: dict, now: float) -> int:
    stored = _float(status.get("elapsed_s"))
    started = _float(status.get("started_at"))
    finished = _float(status.get("finished_at"))
    if status.get("state") == "running":
        if started is not None:
            return _int(max(0.0, now - started))
        return _int(stored or 0)
    if started is not None and finished is not None:
        return _int(max(0.0, finished - started))
    return _int(stored or 0)


def _group_winner_map(runs_dir: Path) -> dict[str, str]:
    """Read immutable ``groups/<group>.json`` winner pointers read-only."""
    winners: dict[str, str] = {}
    groups_dir = runs_dir / duty.GROUPS_DIRNAME
    if not groups_dir.is_dir():
        return winners
    try:
        entries = sorted(groups_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return winners
    for path in entries:
        if not path.is_file() or path.is_symlink() or path.suffix != ".json":
            continue
        data = read_json(path)
        if not isinstance(data, dict):
            continue
        group_id = data.get("group")
        winner = data.get("winner_run_id")
        if not isinstance(group_id, str) or not group_id:
            group_id = path.stem
        if isinstance(winner, str) and winner:
            winners[group_id] = winner
    return winners


def _group_for(run_dir: Path, status: dict) -> str | None:
    gid = duty._safe_group_id(status.get("group"))
    if gid:
        return gid
    brief = read_json(run_dir / "brief.json")
    if isinstance(brief, dict):
        return duty._safe_group_id(brief.get("group"))
    return None


def _queue_length(runs_dir: Path) -> int:
    qdir = runs_dir / duty.QUEUE_DIRNAME
    if not qdir.is_dir():
        return 0
    count = 0
    try:
        for path in qdir.iterdir():
            if path.is_file() and not path.is_symlink() and path.suffix == ".json":
                count += 1
    except OSError:
        return 0
    return count


def _run_view(run_dir: Path, status: dict, winners: dict[str, str], now: float) -> dict:
    run_id = run_dir.name
    group = _group_for(run_dir, status)
    winner = winners.get(group) if group else None
    return {
        "run_id": run_id,
        "state": _text_or_none(status.get("state")) or "unknown",
        "reason": _text_or_none(status.get("reason")),
        "step": _int(status.get("step", 0)),
        "elapsed_s": _elapsed_seconds(status, now),
        "group": group,
        "winner": winner if (group and winner) else None,
    }


def collect_state(runs_dir: str | Path) -> dict:
    """Return a read-only snapshot of runs, inbox cards, and queue length.

    Missing or empty runs directories yield valid zero-count state.  Readers
    only inspect JSON files; they never call recovery or write anything.
    """
    root = Path(runs_dir).expanduser().resolve()
    store = RunStore(root)
    now = time.time()
    winners = _group_winner_map(root)

    runs: list[dict] = []
    if root.is_dir():
        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError:
            entries = []
        for entry in entries:
            if not entry.is_dir() or entry.is_symlink():
                continue
            if entry.name in _NON_RUN_DIRS or entry.name.startswith("."):
                continue
            status = read_json(entry / "status.json")
            if not isinstance(status, dict):
                continue
            runs.append(_run_view(entry, status, winners, now))

    listed, _rc = inbox_mod.list_cards(store)
    cards = listed.get("cards") if isinstance(listed, dict) else []
    if not isinstance(cards, list):
        cards = []
    # Only the contract-facing card fields are needed in the page/API.
    cards = [
        {k: card.get(k) for k in ("kind", "run_id", "reason", "recommended_next")}
        for card in cards
        if isinstance(card, dict)
    ]

    return {
        "runs": runs,
        "cards": cards,
        "queue_length": _queue_length(root),
    }


def state_json(state: dict) -> str:
    """Compact JSON for /api/state (keys sorted for deterministic polling)."""
    return json.dumps(state, separators=(",", ":"), ensure_ascii=False, sort_keys=True)


_STATIC_CSS = """
body { font-family: system-ui, -apple-system, Segoe UI, sans-serif; margin: 1.5rem; color: #222; }
h1 { font-size: 1.3rem; }
table { border-collapse: collapse; width: 100%; margin: 0.75rem 0 1.25rem; }
th, td { border: 1px solid #ccc; padding: 0.4rem 0.55rem; text-align: left; vertical-align: top; }
th { background: #f4f4f4; }
.state-done { color: #17612a; font-weight: 600; }
.state-running { color: #8a5a00; font-weight: 600; }
.state-failed { color: #a32020; font-weight: 600; }
.empty { color: #666; }
code { word-break: break-all; }
"""


def render_html(state: dict, *, live: bool = False) -> str:
    """Render one self-contained HTML page; no external requests."""
    embedded = json.dumps(state, ensure_ascii=False).replace("<", "\\u003c")
    live_flag = "true" if live else "false"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>agentkit dashboard</title>
<style>{_STATIC_CSS}</style>
</head>
<body>
<h1>agentkit dashboard</h1>
<p id="summary"></p>
<div id="runs"></div>
<div id="cards"></div>
<script>
const INITIAL_STATE = {embedded};
const LIVE = {live_flag};

function text(value) {{
  if (value === null || value === undefined) return "";
  return String(value);
}}

function el(tag, attrs, children) {{
  const node = document.createElement(tag);
  if (attrs) {{
    for (const [k, v] of Object.entries(attrs)) {{
      if (k === "className") node.className = v;
      else node.setAttribute(k, v);
    }}
  }}
  for (const child of children || []) {{
    if (child === null || child === undefined) continue;
    node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
  }}
  return node;
}}

function cell(value, className) {{
  return el("td", className ? {{className}} : null, [text(value)]);
}}

function render(state) {{
  const runs = Array.isArray(state.runs) ? state.runs : [];
  const cards = Array.isArray(state.cards) ? state.cards : [];
  const queueLength = state.queue_length ?? 0;
  document.getElementById("summary").textContent =
    "runs: " + runs.length + " | cards: " + cards.length + " | queue: " + queueLength;

  const runsHost = document.getElementById("runs");
  runsHost.textContent = "";
  runsHost.appendChild(el("h2", null, ["Runs"]));
  if (runs.length === 0) {{
    runsHost.appendChild(el("p", {{className: "empty"}}, ["No runs."]));
  }} else {{
    const table = el("table", null, []);
    table.appendChild(el("thead", null, [el("tr", null, [
      el("th", null, ["run_id"]), el("th", null, ["state"]),
      el("th", null, ["reason"]), el("th", null, ["step"]),
      el("th", null, ["elapsed (s)"]), el("th", null, ["group"]),
      el("th", null, ["winner"])
    ])]));
    const body = el("tbody", null, []);
    for (const run of runs) {{
      const stateText = text(run.state);
      body.appendChild(el("tr", null, [
        cell(text(run.run_id)),
        cell(stateText, "state-" + stateText),
        cell(text(run.reason)),
        cell(text(run.step)),
        cell(text(run.elapsed_s)),
        cell(text(run.group)),
        cell(text(run.winner))
      ]));
    }}
    table.appendChild(body);
    runsHost.appendChild(table);
  }}

  const cardsHost = document.getElementById("cards");
  cardsHost.textContent = "";
  cardsHost.appendChild(el("h2", null, ["Inbox cards"]));
  if (cards.length === 0) {{
    cardsHost.appendChild(el("p", {{className: "empty"}}, ["No cards."]));
  }} else {{
    const table = el("table", null, []);
    table.appendChild(el("thead", null, [el("tr", null, [
      el("th", null, ["kind"]), el("th", null, ["run_id"]),
      el("th", null, ["reason"]), el("th", null, ["recommended_next"])
    ])]));
    const body = el("tbody", null, []);
    for (const card of cards) {{
      body.appendChild(el("tr", null, [
        cell(text(card.kind)), cell(text(card.run_id)),
        cell(text(card.reason)), cell(text(card.recommended_next))
      ]));
    }}
    table.appendChild(body);
    cardsHost.appendChild(table);
  }}
}}

render(INITIAL_STATE);

if (LIVE) {{
  async function poll() {{
    try {{
      const response = await fetch("/api/state", {{cache: "no-store"}});
      if (response.ok) render(await response.json());
    }} catch (_err) {{
      // Keep the last rendered snapshot while the local server is unavailable.
    }}
  }}
  setInterval(poll, 2000);
}}
</script>
</body>
</html>
"""


def write_static(runs_dir: str | Path, out: str | Path) -> tuple[dict, int]:
    """Write one self-contained snapshot HTML; return the CLI summary JSON."""
    state = collect_state(runs_dir)
    out_path = Path(out).expanduser()
    try:
        if out_path.parent and not out_path.parent.exists():
            out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(render_html(state, live=False), encoding="utf-8")
    except OSError as e:
        return {"error": f"cannot write dashboard {out_path}: {e}", "reason": "env_error", "next": "agentkit dashboard --help"}, 3
    return {
        "out": str(out_path),
        "runs": len(state["runs"]),
        "cards": len(state["cards"]),
    }, 0


_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
_WILDCARD_HOSTS = {"", "0.0.0.0", "::"}


def _canonical_hostname(name: str) -> str:
    """Canonicalize a hostname/IP literal for Host-header comparisons."""
    value = str(name).strip().strip("[]").lower().rstrip(".")
    if "%" in value:
        # IPv6 zone ids never appear in a normal Host header; compare by address.
        value = value.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return value
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.compressed


def _normalize_host_header(raw: str | None) -> str | None:
    """Extract a normalized hostname from an HTTP Host header.

    Returns None for malformed authority values (userinfo, paths, bad port,
    multiple colons without IPv6 brackets).  Ports are syntactically checked
    but not compared, since DNS rebinding is a hostname-confusion attack.
    """
    if not isinstance(raw, str):
        return None
    host = raw.strip()
    if not host:
        return None
    if any(ch.isspace() for ch in host) or any(ch in host for ch in "/\\@"):
        return None
    if host.startswith("["):
        end = host.find("]")
        if end < 0:
            return None
        name = host[1:end]
        rest = host[end + 1 :]
        if rest:
            if not rest.startswith(":"):
                return None
            port = rest[1:]
            if not port.isdigit():
                return None
    else:
        if host.count(":") > 1:
            return None
        if ":" in host:
            name, port = host.split(":", 1)
            if not port.isdigit():
                return None
        else:
            name = host
    name = _canonical_hostname(name)
    return name or None


def _local_hostnames() -> set[str]:
    names: set[str] = set()
    for value in (socket.gethostname(), socket.getfqdn()):
        canonical = _canonical_hostname(value)
        if canonical:
            names.add(canonical)
    return names


def _local_machine_ips() -> set[str]:
    """Best-effort collection of this machine's actual interface addresses."""
    out: set[str] = set()

    def add(value: object) -> None:
        try:
            ip = ipaddress.ip_address(str(value).split("%", 1)[0])
        except ValueError:
            return
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        out.add(ip.compressed)

    # Hostname/FQDN resolution is portable and covers most systems.
    for host in (socket.gethostname(), socket.getfqdn()):
        try:
            for info in socket.getaddrinfo(host, None):
                add(info[4][0])
        except OSError:
            pass
    # Linux: enumerate every configured IPv4 interface (not just the primary).
    try:
        import fcntl
        import struct

        for _index, name in socket.if_nameindex():
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                packed = struct.pack("256s", name.encode("utf-8")[:15])
                raw = fcntl.ioctl(sock.fileno(), 0x8915, packed)[20:24]  # SIOCGIFADDR
                add(socket.inet_ntoa(raw))
            except OSError:
                pass
            finally:
                sock.close()
    except (ImportError, OSError, AttributeError):
        pass
    # Linux IPv6 interface table.
    try:
        with open("/proc/net/if_inet6", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if not parts or len(parts[0]) != 32:
                    continue
                try:
                    out.add(ipaddress.IPv6Address(int(parts[0], 16)).compressed)
                except ValueError:
                    pass
    except OSError:
        pass
    # Route lookup (UDP connect sends no packets) finds the primary source IP.
    for family, target in (
        (socket.AF_INET, "192.0.2.1"),
        (socket.AF_INET6, "2001:db8::1"),
    ):
        sock = None
        try:
            sock = socket.socket(family, socket.SOCK_DGRAM)
            sock.connect((target, 9))
            add(sock.getsockname()[0])
        except OSError:
            pass
        finally:
            if sock is not None:
                sock.close()
    return {value for value in out if value}


def validate_bind_host(host: str) -> str:
    """Validate an explicit --host value before any bind attempt.

    Empty/whitespace hosts and the bare ``0`` are rejected because the OS
    would silently interpret them as a wildcard bind.  Explicit wildcards
    (``0.0.0.0`` and ``::``) remain available when the operator types them.
    """
    if not isinstance(host, str):
        raise ValueError("--host must be a string")
    raw = host.strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1].strip()
    if not raw:
        raise ValueError(
            "--host must not be empty; use 127.0.0.1 for loopback "
            "or explicit 0.0.0.0/:: for a wildcard bind"
        )
    if raw == "0":
        raise ValueError(
            "--host '0' is ambiguous and would bind all interfaces; "
            "use 127.0.0.1 for loopback or explicit 0.0.0.0 / :: "
            "for a wildcard bind"
        )
    return raw


def _bind_address_family(host: str) -> int:
    """Pick AF_INET6 for IPv6 literals and AF_INET otherwise."""
    raw = host.strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    raw = raw.split("%", 1)[0]
    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        return socket.AF_INET
    return socket.AF_INET6 if address.version == 6 else socket.AF_INET


def _is_loopback_bind(raw: str) -> bool:
    if raw in _LOOPBACK_HOSTS or raw == "":
        return raw != ""
    if raw.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(raw).is_loopback
    except ValueError:
        return False


def _allowed_hostnames(
    bind_host: str,
    allow_hosts: list[str] | tuple[str, ...] | set[str] | None = None,
) -> set[str]:
    """Hostnames accepted by the live dashboard for a given bind address.

    DNS rebinding relies on a browser sending the attacker's domain as Host
    while resolving it to the loopback address.  A loopback bind therefore
    accepts only loopback names.  A non-loopback/wildcard bind additionally
    accepts the machine's actual interface IPs (and names), so accessing the
    server by IP works without disabling Host validation; explicit
    ``--allow-host`` entries are opted in by the operator.
    """
    raw = (bind_host or "").strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    raw = _canonical_hostname(raw)
    allowed = set(_LOOPBACK_HOSTS)
    if _is_loopback_bind(raw):
        # Strict loopback: no machine interface IPs, hostname or FQDN.
        if raw:
            allowed.add(raw)
    else:
        if raw and raw not in _WILDCARD_HOSTS:
            allowed.add(raw)
        allowed.update(_local_hostnames())
        allowed.update(_local_machine_ips())
    for entry in allow_hosts or []:
        normalized = _normalize_host_header(str(entry))
        if normalized:
            allowed.add(normalized)
    return {name for name in allowed if name}


def _make_handler(
    runs_dir: str | Path,
    live: bool,
    *,
    allowed_hosts: set[str] | None = None,
):
    from http.server import BaseHTTPRequestHandler

    root = str(Path(runs_dir).expanduser().resolve())
    allowed = set(allowed_hosts or _allowed_hostnames("127.0.0.1"))

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        def _host_ok(self) -> bool:
            hostname = _normalize_host_header(self.headers.get("Host"))
            if hostname is not None and hostname in allowed:
                return True
            self._send(
                403,
                "application/json; charset=utf-8",
                b'{"error":"forbidden_host"}',
            )
            return False

        def do_GET(self):  # noqa: N802
            if not self._host_ok():
                return
            path = self.path.split("?", 1)[0]
            if path == "/":
                state = collect_state(root)
                body = render_html(state, live=live).encode("utf-8")
                self._send(200, "text/html; charset=utf-8", body)
                return
            if path == "/api/state":
                state = collect_state(root)
                body = state_json(state).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
                return
            self._send(404, "application/json; charset=utf-8", b'{"error":"not_found"}')

        def do_HEAD(self):  # noqa: N802
            self.do_GET()

        def log_message(self, format, *args):  # noqa: A002
            # Keep stdout/stderr quiet; stdout is JSON-only for static mode.
            return

    return Handler


def choose_port(requested: int | None, host: str = "127.0.0.1") -> int:
    """Use the requested port, or an ephemeral port when 0/None is given."""
    if requested is not None and int(requested) != 0:
        return int(requested)
    family = _bind_address_family(host)
    bind_host = "::" if family == socket.AF_INET6 else "0.0.0.0"
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.bind((bind_host, 0))
        return int(sock.getsockname()[1])


def serve_runs(
    runs_dir: str | Path,
    *,
    host: str = "127.0.0.1",
    port: int | None = 8765,
    allow_hosts: list[str] | tuple[str, ...] | set[str] | None = None,
) -> int:
    """Run the foreground stdlib HTTP server (caller handles KeyboardInterrupt)."""
    from http.server import ThreadingHTTPServer

    # Validate here too so direct callers cannot silently widen a bind.
    host = validate_bind_host(host)
    chosen = choose_port(port, host=host)
    allowed_hosts = _allowed_hostnames(host, allow_hosts)
    family = _bind_address_family(host)
    server_cls = type(
        "_DashboardHTTPServer",
        (ThreadingHTTPServer,),
        {"address_family": family},
    )
    server = server_cls(
        (host, chosen),
        _make_handler(runs_dir, live=True, allowed_hosts=allowed_hosts),
    )
    bound_host, bound_port = server.server_address[:2]
    # The one-line JSON marker goes to stderr so stdout remains clean for the
    # installed `agentkit` console script (which wraps main() in sys.exit).
    print(
        json.dumps(
            {"serve": True, "host": str(bound_host), "port": int(bound_port)},
            separators=(",", ":"),
            ensure_ascii=False,
        ),
        file=sys.stderr,
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
