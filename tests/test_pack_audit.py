# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-28: `pack audit` turns a pack.json manifest into a one-screen verdict.

The manifest already records zones/kept/dropped with reasons, but a manager auditing a task pack
had to walk the lists by hand. The audit is a pure roll-up of what the pack wrote: total tokens,
per-zone kept tokens, must kept/dropped (a dropped must is the red flag), the drop-reason
histogram, the memory zone status and the noise ratio.
"""

import json

from agentkit import cli, pack


def _manifest(**over):
    """A minimal manifest in the shape `pack.build` writes."""
    m = {
        "version": 1,
        "tokens": {"by_zone": {"brief": 260, "resume": 40}, "total": 300},
        "kept": [
            {"zone": "project", "id": "AGENTS.md#0:Project rules", "tokens": 60, "level": "L2", "must": True},
            {"zone": "memory", "id": "mem-a", "tokens": 40, "level": "L0", "must": False, "score": 0.02},
            {"zone": "memory", "id": "mem-b", "tokens": 30, "level": "L0", "must": False, "score": 0.004},
        ],
        "dropped": [
            {"zone": "memory", "id": "mem-c", "tokens": 50, "reason": "below_floor"},
            {"zone": "docs", "id": "guide#3:Setup", "tokens": 200, "reason": "budget"},
        ],
        "memory_zone_status": "ok",
        "memory_floor": 0.016,
        "must_inject": {"items": ["AGENTS.md#0:Project rules"], "tokens": 60, "zones": {}, "over_budget": False},
    }
    m.update(over)
    return m


def test_clean_manifest_has_no_red_flag():
    report = pack.audit(_manifest())
    assert report["must"]["dropped"] == []
    assert report["must"]["ok"] is True
    assert report["red_flags"] == []


def test_dropped_must_is_a_red_flag():
    m = _manifest()
    m["dropped"].append({"zone": "docs", "id": "hard#1:Hard rules", "tokens": 90,
                         "reason": "budget", "must": True})
    report = pack.audit(m)
    assert report["must"]["ok"] is False
    assert "hard#1:Hard rules" in report["must"]["dropped"]
    assert "hard#1:Hard rules" in report["red_flags"]
    # report also carries must kept, the total, the histogram and the memory status
    assert report["must"]["kept"] == ["AGENTS.md#0:Project rules"]
    assert report["total_tokens"] == 300
    assert report["drop_reasons"] == {"below_floor": 1, "budget": 2}
    assert report["memory_zone_status"] == "ok"
    assert report["zones"]["project"]["kept_tokens"] == 60


def test_noise_ratio_counts_kept_below_floor():
    report = pack.audit(_manifest())
    # one of the two scored kept memory rows (0.004) sits under the 0.016 floor
    assert report["noise"] == {"floor": 0.016, "scored": 2, "below_floor": 1, "ratio": 0.5}


def test_render_lines_name_the_verdict():
    text = pack.render_audit(pack.audit(_manifest()))
    assert "total tokens" in text.lower()
    assert "must" in text.lower()
    assert "noise" in text.lower()


def test_cli_audit_clean_exits_zero(tmp_path, capsys):
    p = tmp_path / "pack.json"
    p.write_text(json.dumps(_manifest()), encoding="utf-8")
    env, code, _ = cli.run_cli(["pack", "audit", str(p)], cwd=str(tmp_path))
    assert code == 0 and env["ok"]
    out = env["data"]["text"]
    assert "must" in out.lower() and "PACK AUDIT: OK" in out


def test_cli_audit_dropped_must_exits_nonzero(tmp_path, capsys):
    m = _manifest()
    m["dropped"].append({"zone": "docs", "id": "hard#1:Hard rules", "tokens": 90,
                         "reason": "budget", "must": True})
    p = tmp_path / "pack.json"
    p.write_text(json.dumps(m), encoding="utf-8")
    env, code, _ = cli.run_cli(["pack", "audit", str(p)], cwd=str(tmp_path))
    assert code != 0
    assert env["data"]["audit"]["must"]["ok"] is False
    assert "hard#1:Hard rules" in env["data"]["text"]
