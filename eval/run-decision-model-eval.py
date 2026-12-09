# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-24 eval gate: run the three advisory seats WITH and WITHOUT a real local decision model.

  python eval/run-decision-model-eval.py [--endpoint http://127.0.0.1:8089/v1] [--model NAME]
                                         [--timeout 2.0] [--min-confidence 0.7]
                                         [--set eval/decision-model-eval-set.json]
                                         [--out eval/decision-model-eval-results.md]

The set is FROZEN before the first model run (eval/decision-model-eval-set.json); this script only
compares against its recorded expectations and never re-labels. Each seat is driven through the
production entry point (curator, memory.select_for_task, tasks.dispatch_lint) so the numbers are the
numbers the seats would produce, not a re-implementation:

  curator_triage  WITH   curator.propose(client=stub)      -> proposal JSON, triage block, order
                  WITHOUT the same with cfg {}             -> the pre-feature document
  pack_prefilter  WITH   memory.select_for_task(cfg=ON)    -> the pack's top-5
                  WITHOUT memory.select_for_task(cfg={})   -> the RRF-only top-5
  dispatch_lint   WITH   tasks.dispatch_lint(cfg, a, goal, ctx=ON)
                  WITHOUT tasks.dispatch_lint(cfg, a, goal) (the pre-feature call shape)

Engagement and fallback come from the `decision` events the seats write to the run log: the
per-call latency recorded there is the client's own wall time, so it is measured inside the same
code path that an acceptance exam would read back with `agentkit logs`.

Model: Qwen2.5-1.5B-Instruct GGUF Q4_K_M on llama.cpp server (see scripts/decision-model.sh).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import resource
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from agentkit import curator, decision, memory, tasks  # noqa: E402
from agentkit.core import Ctx  # noqa: E402
from agentkit.events import read_events  # noqa: E402

DEFAULT_SET = HERE / "decision-model-eval-set.json"
DEFAULT_OUT = HERE / "decision-model-eval-results.md"
DEFAULT_ENDPOINT = "http://127.0.0.1:8089/v1"
DEFAULT_MODEL = "qwen2.5-1.5b"
SEATS = ("curator_triage", "pack_prefilter", "dispatch_lint")
# No warmup call per case on purpose: every real seat call carries a distinct prompt, and
# llama.cpp's prompt cache only helps when the prefix repeats. A warmup with the identical prompt
# would reuse the KV prefix and report a latency no user would ever see.


# ---------------------------------------------------------------- helpers


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def on_cfg(endpoint: str, model: str, timeout: float, min_confidence: float) -> dict:
    return {"decision_model": {"enabled": True, "endpoint": endpoint, "model": model,
                               "timeout_seconds": timeout, "min_confidence": min_confidence}}


def off_cfg() -> dict:
    # The shipped state, spelled out: unset is what the eval compares against.
    return {}


def pct(values: list, q: float):
    if not values:
        return None
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    k = (len(s) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def stats(values: list) -> dict:
    if not values:
        return {"n": 0}
    return {"n": len(values), "median": round(statistics.median(values), 3),
            "p95": round(pct(values, 0.95), 3), "min": round(min(values), 3), "max": round(max(values), 3)}


class RssSampler:
    """Sample the server process RSS (and this process's) while calls run; report peak MiB."""

    def __init__(self, pid: int | None):
        self.pid, self.peak = pid, 0
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _rss_mib(self, pid: int) -> int:
        try:
            # /proc/<pid>/status VmRSS is the resident set in kB (kernel-provided, not a tool run).
            for line in Path(f"/proc/{pid}/status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024
        except (OSError, ValueError, IndexError):
            pass
        return 0

    def _run(self):
        while not self.stop.is_set():
            if self.pid:
                self.peak = max(self.peak, self._rss_mib(self.pid))
            time.sleep(0.1)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *a):
        self.stop.set()
        self.thread.join(timeout=1)


def server_pid(port: int) -> int | None:
    pidfile = Path(f"/data/workspace/llama.cpp/llama-server-{port}.pid")
    try:
        pid = int(pidfile.read_text().strip())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def meminfo() -> dict:
    out = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith(("MemTotal:", "MemAvailable:", "SwapTotal:", "SwapFree:")):
                k, v = line.split(":", 1)
                out[k] = int(v.split()[0]) // 1024
    except OSError:
        pass
    return out


def endpoint_up(endpoint: str) -> bool:
    import urllib.request

    try:
        with urllib.request.urlopen(endpoint.rstrip("/") + "/models", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def box_cold_start(port: int) -> int | None:
    """Restart the server once through the shipped script and report its cold-start ms.

    This is the number a user pays when the box wakes and an advisory call needs the model; it is
    measured, not estimated. The eval calls ran against the same process, so the restart changes
    nothing in the measurements already taken.
    """
    script = HERE.parent / "scripts" / "decision-model.sh"
    if not script.is_file():
        return None
    try:
        subprocess.run(["bash", str(script), "stop"], capture_output=True, timeout=30)
        out = subprocess.run(["bash", str(script), "start"], capture_output=True, text=True, timeout=60)
        for tok in (out.stdout or "").split():
            if tok.endswith("ms"):
                return int(tok[:-2])
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    return None


# ---------------------------------------------------------------- the three seats


class StubCurator:
    """Curator model stand-in: returns the fixture's actions, so only the TRIAGE seat varies."""

    def __init__(self, payload: dict):
        self.payload = json.dumps(payload)

    def chat(self, messages, timeout=None, max_tokens=None):
        return {"choices": [{"message": {"content": self.payload}}]}


CURATOR_SEED = [
    ("Watchdog lessons", "The watchdog fires when a task sits in stuck rounds.", "lessons", "watchdog-lessons"),
    ("Release checklist", "Run the accept tests and rebuild the manual.", "conventions", "release-checklist"),
    ("Old style", "Use tabs for indentation.", "conventions", "old-style"),
    ("Stale trips", "An old tripwire that a newer entry supersedes.", "lessons", "stale-trip"),
    ("Manual cap", "The manual must stay under 5000 tokens.", "conventions", "manual-cap"),
    ("Used helped", "used and helped come from pack manifests.", "decisions", "used-helped"),
    ("Pack disabled identical", "pack disabled is 0.2.9 byte for byte.", "decisions", "pack-disabled-identical"),
    ("No requests dependency", "requests was rejected; standard library only.", "decisions", "no-requests-dependency"),
    ("Keys env only", "Keys only by env var name.", "conventions", "keys-env-only"),
    ("Curator proposals", "Curator only proposes, never applies.", "conventions", "curator-proposals"),
]


def seed_curator(root: Path) -> Ctx:
    (root / ".git").mkdir(parents=True, exist_ok=True)
    ctx = Ctx(root=root, cwd=root)
    for title, body, cat, mid in CURATOR_SEED:
        memory._write(ctx, {"id": mid, "title": title, "category": cat, "pinned": False, "related": [],
                            "anchors": [], "source": "host", "created": "2026-11-01T10:00:00",
                            "updated": "2026-11-01T10:00:00", "body": body})
    return ctx


def run_curator(root: Path, actions: list, cfg: dict, run_id: str) -> dict:
    ctx = seed_curator(root)
    ctx.config = cfg
    ctx.run_id = run_id
    t0 = time.monotonic()
    out = curator.propose(ctx, client=StubCurator({"actions": [dict(a) for a in actions]}))
    wall = time.monotonic() - t0
    doc = json.loads((ctx.root / out["proposal"]).read_text(encoding="utf-8"))
    order = [a.get("id") or memory.slugify(a.get("title") or "") for a in doc["actions"]]
    return {"wall": wall, "doc": doc, "order": order, "out": out}


def seed_pack(root: Path, entries: list) -> Ctx:
    (root / ".git").mkdir(parents=True, exist_ok=True)
    ctx = Ctx(root=root, cwd=root)
    for e in entries:
        memory._write(ctx, {"id": e["id"], "title": e["title"], "category": e["category"], "pinned": False,
                            "related": [], "anchors": e.get("anchors", []), "source": "host",
                            "created": e["updated"], "updated": e["updated"], "body": e["body"]})
    return ctx


def run_pack(ctx: Ctx, query: str, cfg: dict) -> dict:
    ctx.config = cfg
    t0 = time.monotonic()
    picked = [m["id"] for m in memory.select_for_task(ctx, query, limit=5, cfg=cfg)]
    return {"wall": time.monotonic() - t0, "ids": picked}


def run_lint(case: dict, cfg: dict, root: Path, run_id: str) -> dict:
    a = SimpleNamespace(goal=case["goal"], check=case["check"], allow=case["allow"],
                        budget_tokens=case["budget_tokens"], budget_usd=None, budget_minutes=None)
    ctx = None
    if cfg:
        ctx = Ctx(root=root, cwd=root)
        ctx.config = cfg
        ctx.run_id = run_id
    t0 = time.monotonic()
    lines = tasks.dispatch_lint(cfg, a, case["goal"], ctx)
    wall = time.monotonic() - t0
    return {"wall": wall, "lines": lines,
            "verdicts": [x.split(":", 1)[0] for x in lines if not x.startswith("HINT:")],
            "hints": [x for x in lines if x.startswith("HINT:")]}


def events_for(root: Path, run_id: str, seat: str) -> list:
    return [e for e in read_events(root, run_id) if e.get("event") == "decision" and e.get("seat") == seat]


# ---------------------------------------------------------------- main


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="C-24 decision-model eval (real local endpoint)")
    ap.add_argument("--endpoint", default=os.environ.get("DECISION_MODEL_ENDPOINT", DEFAULT_ENDPOINT))
    ap.add_argument("--model", default=os.environ.get("DECISION_MODEL_NAME", DEFAULT_MODEL))
    ap.add_argument("--timeout", type=float, default=2.0)
    ap.add_argument("--min-confidence", type=float, default=0.7)
    ap.add_argument("--set", default=str(DEFAULT_SET))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--appendix", default=str(HERE / "decision-model-eval-appendix.md"),
                    help="markdown appended after the generated tables (analysis prose, not measurements)")
    a = ap.parse_args(argv)

    spec = json.loads(Path(a.set).read_text(encoding="utf-8"))
    if not endpoint_up(a.endpoint):
        print(f"decision model endpoint is not up: {a.endpoint}\n"
              f"start it with: scripts/decision-model.sh start", file=sys.stderr)
        return 2
    port = int(a.endpoint.rsplit(":", 1)[1].split("/")[0]) if ":" in a.endpoint else 0
    pid = server_pid(port)

    cfg_on = on_cfg(a.endpoint, a.model, a.timeout, a.min_confidence)
    started = now()
    mem_start = meminfo()
    results = {"box": {"host": platform.node(), "cpus": os.cpu_count(), "python": platform.python_version(),
                       "mem_start": mem_start, "endpoint": a.endpoint, "model": a.model,
                       "timeout": a.timeout, "min_confidence": a.min_confidence, "started": started,
                       "server_pid": pid},
               "seats": {}}

    tmp = Path(tempfile.mkdtemp(prefix="c24-eval-"))
    try:
        with RssSampler(pid) as rss:
            # ---- seat a: curator triage
            cases = spec["seats"]["curator_triage"]["cases"]
            rows, lat_on, lat_off, eng, fb, fb_reasons = [], [], [], 0, 0, {}
            agree, considered, controls_ok, skipped = 0, 0, True, 0
            for c in cases:
                root_off = tmp / f"cur-{c['id']}-off"
                root_on = tmp / f"cur-{c['id']}-on"
                root_off.mkdir(parents=True)
                root_on.mkdir(parents=True)
                off = run_curator(root_off, c["actions"], off_cfg(), f"{c['id']}-off")
                on = run_curator(root_on, c["actions"], cfg_on, f"{c['id']}-on")
                lat_off.append(off["wall"])
                lat_on.append(on["wall"])
                ev = events_for(root_on, f"{c['id']}-on", "curator_triage")
                if c["id"] == "cur-20":
                    # control: fewer than 2 actions -> no call, no event, no latency beyond the stub
                    controls_ok &= (not ev) and ("triage" not in on["doc"])
                    rows.append({"id": c["id"], "engaged": False, "control": True, "dropped": False,
                                 "order": on["order"], "same_as_off": on["order"] == off["order"]})
                    continue
                if ev:
                    engaged = ev[0]["outcome"] == "engaged"
                    if not engaged:
                        fb += 1
                        reason = ev[0].get("reason", "unknown")
                        fb_reasons[reason] = fb_reasons.get(reason, 0) + 1
                else:
                    # No event is NOT a fallback: the client only runs when the seat decides a call is
                    # worth making (here: the normalized action list is too short). Count it as skipped.
                    skipped += 1
                    engaged = False
                eng += 1 if engaged else 0
                considered += 1
                ok = engaged and on["order"] and on["order"][0] == c["rank1"]
                agree += 1 if ok else 0
                rows.append({"id": c["id"], "engaged": engaged, "rank1_expected": c["rank1"],
                             "rank1_got": on["order"][0] if on["order"] else None, "agree": ok,
                             "dropped": len(on["order"]) != len(off["order"]),
                             "same_as_off": on["order"] == off["order"],
                             "latency_on": round(on["wall"], 3), "latency_off": round(off["wall"], 3),
                             "confidence": (ev[0].get("confidence") if ev else None)})
            results["seats"]["curator_triage"] = {
                "n": len(cases), "memory_candidates": sum(1 for c in cases if len(c["actions"]) >= 2),
                "considered": considered, "engaged": eng, "fallback": fb, "fallback_reasons": fb_reasons,
                "skipped_no_call": skipped,
                "rank1_agreement": f"{agree}/{considered}" if considered else "0/0",
                "agreement_rate": round(agree / considered, 3) if considered else None,
                "dropped_any": any(r["dropped"] for r in rows),
                "control_ok": controls_ok,
                "latency_on": stats(lat_on), "latency_off": stats(lat_off),
                "rows": rows}
            peak_after_curator = rss.peak

            # ---- seat b: pack pre-filter
            entries = json.loads((HERE / "fixtures" / "retrieval" / "memory.json").read_text())["entries"] \
                + spec["seats"]["pack_prefilter"].get("seed_extra", [])
            cases = spec["seats"]["pack_prefilter"]["cases"]
            rows, lat_on, lat_off, eng, fb, fb_reasons = [], [], [], 0, 0, {}
            same, rec_off, rec_on, skipped = 0, 0, 0, 0
            for c in cases:
                root_off = tmp / f"{c['id']}-off"
                root_on = tmp / f"{c['id']}-on"
                off = run_pack(seed_pack(root_off, entries), c["query"], off_cfg())
                ctx_on = seed_pack(root_on, entries)
                ctx_on.run_id = f"{c['id']}-on"
                on = run_pack(ctx_on, c["query"], cfg_on)
                lat_off.append(off["wall"])
                lat_on.append(on["wall"])
                # the frozen file's RRF baseline must match the code's: a drift is a broken set
                set_ok = off["ids"] == c["expected_selection"]
                ev = events_for(root_on, f"{c['id']}-on", "pack_prefilter")
                engaged = bool(ev) and ev[0]["outcome"] == "engaged"
                if ev and ev[0]["outcome"] == "fallback":
                    fb += 1
                    reason = ev[0].get("reason", "unknown")
                    fb_reasons[reason] = fb_reasons.get(reason, 0) + 1
                elif not ev:
                    skipped += 1          # fewer than 3 candidates: the seat never calls the model
                eng += 1 if engaged else 0
                same += 1 if on["ids"] == c["expected_selection"] else 0
                rel_off = set(c.get("relevant_expected", [])) & set(off["ids"])
                rel_on = set(c.get("relevant_expected", [])) & set(on["ids"])
                rec_off += len(rel_off)
                rec_on += len(rel_on)
                rows.append({"id": c["id"], "engaged": engaged, "set_baseline_ok": set_ok,
                             "same_as_rrf": on["ids"] == off["ids"],
                             "n_off": len(off["ids"]), "n_on": len(on["ids"]),
                             "relevant_kept": len(rel_on), "relevant_off": len(rel_off),
                             "latency_on": round(on["wall"], 3), "latency_off": round(off["wall"], 3)})
            results["seats"]["pack_prefilter"] = {
                "n": len(cases), "engaged": eng, "fallback": fb, "fallback_reasons": fb_reasons,
                "skipped_no_call": skipped,
                "selection_identical_to_rrf": f"{same}/{len(cases)}",
                "set_baselines_matching": f"{sum(1 for r in rows if r['set_baseline_ok'])}/{len(cases)}",
                "relevant_kept_off": rec_off, "relevant_kept_on": rec_on,
                "latency_on": stats(lat_on), "latency_off": stats(lat_off), "rows": rows}
            peak_after_pack = rss.peak

            # ---- seat c: dispatch-lint hints
            cases = spec["seats"]["dispatch_lint"]["cases"]
            rows, lat_on, lat_off, eng, fb, fb_reasons = [], [], [], 0, 0, {}
            verdicts_ok, hints, skipped = 0, 0, 0
            for c in cases:
                root = tmp / f"{c['id']}-on"
                root.mkdir(parents=True)
                off = run_lint(c, off_cfg(), root, f"{c['id']}-off")
                on = run_lint(c, cfg_on, root, f"{c['id']}-on")
                lat_off.append(off["wall"])
                lat_on.append(on["wall"])
                set_ok = off["verdicts"] == c["expected_verdicts"]
                ev = events_for(root, f"{c['id']}-on", "dispatch_lint")
                engaged = bool(ev) and ev[0]["outcome"] == "engaged"
                if ev and ev[0]["outcome"] == "fallback":
                    fb += 1
                    reason = ev[0].get("reason", "unknown")
                    fb_reasons[reason] = fb_reasons.get(reason, 0) + 1
                elif not ev:
                    skipped += 1          # lint rules off, or a goal with nothing to review
                eng += 1 if engaged else 0
                unchanged = on["verdicts"] == c["expected_verdicts"]
                verdicts_ok += 1 if unchanged else 0
                hints += len(on["hints"])
                rows.append({"id": c["id"], "engaged": engaged, "set_baseline_ok": set_ok,
                             "verdicts_unchanged": unchanged, "verdicts": on["verdicts"],
                             "hints": on["hints"], "latency_on": round(on["wall"], 3),
                             "latency_off": round(off["wall"], 3)})
            results["seats"]["dispatch_lint"] = {
                "n": len(cases), "engaged": eng, "fallback": fb, "fallback_reasons": fb_reasons,
                "skipped_no_call": skipped,
                "verdicts_unchanged": f"{verdicts_ok}/{len(cases)}", "hints_emitted": hints,
                "set_baselines_matching": f"{sum(1 for r in rows if r['set_baseline_ok'])}/{len(cases)}",
                "latency_on": stats(lat_on), "latency_off": stats(lat_off), "rows": rows}
            peak_after_lint = rss.peak

        results["box"].update({"mem_end": meminfo(), "model_peak_rss_mib": peak_after_lint,
                               "peak_rss_by_seat_mib": {"curator_triage": peak_after_curator,
                                                        "pack_prefilter": peak_after_pack,
                                                        "dispatch_lint": peak_after_lint},
                               "self_peak_rss_mib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    results["finished"] = now()
    results["stats_in_process"] = decision.STATS.summary()
    cold_start_ms = box_cold_start(port)
    if cold_start_ms is not None:
        results["box"]["cold_start_ms"] = cold_start_ms
    write_results(Path(a.out), results, a)
    print(f"wrote {a.out}")
    print(json.dumps({s: {k: v for k, v in results["seats"][s].items() if k != "rows"} for s in SEATS}, indent=1))
    return 0


# ---------------------------------------------------------------- results file


def _fmt_stats(s: dict) -> str:
    if not s.get("n"):
        return "n/a"
    return f"median {s['median']}s / p95 {s['p95']}s / min {s['min']}s / max {s['max']}s (n={s['n']})"


def _recommendation(r: dict, set_spec: dict) -> dict:
    """Mechanical inputs to the contract's gate (§5: a REAL gain — faster and no worse verified pass).

    The gate is decided by numbers, not by this function's opinion: a seat earns default-on only if
    its p95 is inside the 2 s per-call budget AND it does not regress (never drops/reorders beyond
    the labels' agreement, pack selection identical, lint verdicts unchanged). Faster-than-no-model
    is impossible for an advisory call, so "faster" is read as "inside the timeout with a useful
    hit rate"; the caller's latency saving would come from the advice, which only curator/lint
    could plausibly deliver.
    """
    cur, pack, lint = (r["seats"][s] for s in SEATS)
    latencies = {s: r["seats"][s]["latency_on"].get("p95") for s in SEATS}
    engaged = cur["engaged"] + pack["engaged"] + lint["engaged"]
    total = cur["n"] + pack["n"] + lint["n"]
    no_regression = (cur["dropped_any"] is False and cur["control_ok"]
                     and pack["selection_identical_to_rrf"].split("/")[0]
                     == pack["selection_identical_to_rrf"].split("/")[1]
                     and lint["verdicts_unchanged"].split("/")[0] == lint["verdicts_unchanged"].split("/")[1])
    within = {s: bool(latencies[s] is not None and latencies[s] <= 2.0) for s in SEATS}
    # A seat is recommended ON only when it both engages usefully and stays inside the budget.
    useful = {"curator_triage": (cur["agreement_rate"] or 0) >= 0.7,
              "pack_prefilter": pack["engaged"] > 0 and pack["selection_identical_to_rrf"].split("/")[0]
              == pack["selection_identical_to_rrf"].split("/")[1],
              "dispatch_lint": lint["engaged"] > 0 and lint["verdicts_unchanged"].split("/")[0]
              == lint["verdicts_unchanged"].split("/")[1]}
    on = [s for s in SEATS if within[s] and useful[s]]
    return {"p95": latencies, "within_2s_p95": within, "useful": useful, "on": on,
            "default_on": bool(on), "engagement": f"{engaged}/{total}", "no_regression": no_regression,
            "rank1_agreement": cur["agreement_rate"]}


def write_results(path: Path, r: dict, args) -> None:
    seats = r["seats"]
    cur, pack, lint = (seats[s] for s in SEATS)
    box = r["box"]
    rec = _recommendation(r, None)
    L = []
    L.append("# C-24 decision-model eval — with vs without a real local model\n")
    L.append(f"Generated {r['finished']} by `python eval/run-decision-model-eval.py`. "
             f"Set: `eval/decision-model-eval-set.json` (frozen 2026-12-09). "
             f"Endpoint `{box['endpoint']}`, model `{box['model']}`, timeout {box['timeout']}s, "
             f"min_confidence {box['min_confidence']}.\n")
    L.append("The set was written before the first run against a model and was not tuned afterwards. "
             "Every seat is driven through its production entry point; engagement/fallback come from the "
             "`decision` events in the run log (what `agentkit logs RUN` replays).\n")

    L.append("## Box and model\n")
    L.append(f"- host `{box['host']}`, {box['cpus']} vCPU, Python {box['python']}\n"
             f"- RAM at start: {box['mem_start'].get('MemAvailable')} MiB available of "
             f"{box['mem_start'].get('MemTotal')} MiB; at end: {box['mem_end'].get('MemAvailable')} MiB available\n"
             f"- llama.cpp server pid {box['server_pid']}, model peak RSS {box['model_peak_rss_mib']} MiB\n"
             f"- eval process peak RSS {box['self_peak_rss_mib']} MiB\n")
    L.append(f"- cold start via `scripts/decision-model.sh` (stop + start, measured after the calls): "
             f"**{box.get('cold_start_ms', 'n/a')} ms**; the server loads the 1.1 GiB GGUF and answers "
             f"`/health` inside that time.\n")

    def table(seat_name, rows, cols):
        L.append(f"\n### {seat_name}\n")
        L.append("| case | " + " | ".join(cols) + " |")
        L.append("|" + "---|" * (len(cols) + 1))
        for row in rows:
            vals = []
            for c in cols:
                v = row.get(c)
                vals.append("" if v is None else str(v))
            L.append(f"| {row['id']} | " + " | ".join(vals) + " |")

    L.append("## Seat a — curator pre-triage\n")
    L.append(f"- cases: {cur['n']} ({cur['considered']} reached the seat; {cur['skipped_no_call']} skipped the "
             f"call because the normalized action list was under 2; 1 control)\n"
             f"- **engagement**: {cur['engaged']} engaged, {cur['fallback']} fallback"
             + (f" ({cur['fallback_reasons']})" if cur['fallback_reasons'] else "") + "\n"
             f"- **correctness vs fixed labels**: rank1 agreement **{cur['rank1_agreement']}**"
             + (f" ({cur['agreement_rate']:.0%})" if cur['agreement_rate'] is not None else "") + "\n"
             f"- dropped any action: **{cur['dropped_any']}**; single-action control skipped the call: **{cur['control_ok']}**\n"
             f"- latency WITH model: {_fmt_stats(cur['latency_on'])}\n"
             f"- latency WITHOUT model: {_fmt_stats(cur['latency_off'])}\n")
    table("curator per-case", cur["rows"],
          ["engaged", "rank1_expected", "rank1_got", "agree", "dropped", "same_as_off", "latency_on", "confidence"])

    L.append("\n## Seat b — pack memory pre-filter\n")
    L.append(f"- cases: {pack['n']}; **engagement**: {pack['engaged']} engaged, {pack['fallback']} fallback"
             + (f" ({pack['fallback_reasons']})" if pack['fallback_reasons'] else "") + "\n"
             f"- **selection identical to RRF-only**: **{pack['selection_identical_to_rrf']}**\n"
             f"- frozen baselines matching current code: {pack['set_baselines_matching']}\n"
             f"- reference-relevant entries kept: without {pack['relevant_kept_off']}, with {pack['relevant_kept_on']}\n"
             f"- latency WITH model: {_fmt_stats(pack['latency_on'])}\n"
             f"- latency WITHOUT model: {_fmt_stats(pack['latency_off'])}\n")
    table("pack per-case", pack["rows"],
          ["engaged", "same_as_rrf", "n_off", "n_on", "relevant_kept", "relevant_off", "latency_on"])

    L.append("\n## Seat c — dispatch-lint hints\n")
    L.append(f"- cases: {lint['n']}; **engagement**: {lint['engaged']} engaged, {lint['fallback']} fallback"
             + (f" ({lint['fallback_reasons']})" if lint['fallback_reasons'] else "") + "\n"
             f"- **verdicts unchanged vs the deterministic linter**: **{lint['verdicts_unchanged']}**\n"
             f"- hints emitted: {lint['hints_emitted']}; frozen baselines matching current code: {lint['set_baselines_matching']}\n"
             f"- latency WITH model: {_fmt_stats(lint['latency_on'])}\n"
             f"- latency WITHOUT model: {_fmt_stats(lint['latency_off'])}\n")
    table("lint per-case", lint["rows"], ["engaged", "verdicts_unchanged", "verdicts", "hints", "latency_on"])

    L.append("\n## Recommendation\n")
    L.append(_recommend_text(rec, cur, pack, lint))
    L.append("\n_This is a recommendation only. The default stays `enabled = false` until the manager decides._\n")
    if args.appendix:
        ap = Path(args.appendix)
        if ap.is_file():
            L.append("\n---\n\n" + ap.read_text(encoding="utf-8").rstrip() + "\n")
    path.write_text("\n".join(L), encoding="utf-8")


def _recommend_text(rec, cur, pack, lint) -> str:
    lines = []
    lines.append("Recommendation: **" + ("default ON for " + ", ".join(rec["on"])
                                        if rec["default_on"] else "stay OFF (enabled = false)") + "**.\n")
    lines.append("Inputs to the gate (contract §5: a REAL gain — faster and no worse verified-pass rate):\n")
    lines.append(f"- per-seat p95 latency vs the 2.0 s per-call budget: "
                 + "; ".join(f"{s} {rec['p95'][s]}s ({'inside' if rec['within_2s_p95'][s] else 'OVER'})"
                             for s in SEATS) + "\n")
    lines.append(f"- engagement: **{rec['engagement']}** seat calls\n")
    lines.append(f"- no-regression components: curator never drops an action **{cur['dropped_any'] is False}**; "
                 f"pack selection identical to RRF-only **{pack['selection_identical_to_rrf']}**; "
                 f"lint verdicts unchanged **{lint['verdicts_unchanged']}**\n")
    lines.append(f"- overall no regression: **{rec['no_regression']}**\n")
    lines.append(f"- a seat is useful only if it engages and is correct by the labels: "
                 + "; ".join(f"{s} {'yes' if rec['useful'][s] else 'no'}" for s in SEATS) + "\n")
    lines.append(f"- curator rank1 agreement with the frozen labels: **{rec['rank1_agreement']}**\n")
    if rec["default_on"]:
        lines.append("\nA seat above is inside the budget and useful; the ones that are not stay off. "
                     "Per-seat default-on is the contract's shape: the model is optional per seat.\n")
    else:
        lines.append("\nNo seat clears both the latency budget and the correctness gate, so the feature stays "
                     "off by default. The server and the flags are staged (`scripts/decision-model.sh`), so a "
                     "later, faster runtime can be re-measured with the same frozen set without code changes.\n")
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
