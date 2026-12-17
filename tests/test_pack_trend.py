# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Slice: pack audit aggregate trend.

`eval/pack_trend.py` rolls the per-task ``pack audit`` reports up across every recorded
``.agentkit/tasks/*/pack.json`` so a manager can ask "is the scheduler improving?" with numbers:
mean/median total tokens, per-zone tokens, must kept/dropped, the drop-reason histogram, the
memory zone status and the noise ratio -- split by date/version when the manifest records one.

The module is read-only over manifests: it never re-runs the packer and never changes ranking.
"""

import json

from eval import pack_trend


def _manifest(**over):
    m = {
        "version": 1,
        "created": "2026-12-01T10:00:00Z",
        "tokens": {
            "by_zone": {"brief": 260, "resume": 40, "memory": 70},
            "total": 370,
        },
        "kept": [
            {"zone": "project", "id": "AGENTS.md#0:Rules", "tokens": 60, "level": "L2", "must": True},
            {"zone": "memory", "id": "mem-a", "tokens": 40, "level": "L0", "must": False, "score": 0.02},
            {"zone": "memory", "id": "mem-b", "tokens": 30, "level": "L0", "must": False, "score": 0.004},
        ],
        "dropped": [
            {"zone": "memory", "id": "mem-c", "tokens": 50, "reason": "below_floor"},
            {"zone": "docs", "id": "guide#3:Setup", "tokens": 200, "reason": "budget"},
        ],
        "memory_zone_status": "ok",
        "memory_floor": 0.016,
        "must_inject": {"items": ["AGENTS.md#0:Rules"], "tokens": 60, "zones": {}, "over_budget": False},
    }
    m.update(over)
    return m


def _write(dirpath, task_id, manifest):
    d = dirpath / ".agentkit" / "tasks" / task_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "pack.json").write_text(json.dumps(manifest), encoding="utf-8")
    return d / "pack.json"


def _fixture_tree(tmp_path):
    """Three recorded tasks: a fat early pack, a lean later one, and one dropped must."""
    _write(tmp_path, "t000001", _manifest())
    _write(tmp_path, "t000002", _manifest(
        created="2026-12-05T10:00:00Z",
        tokens={"by_zone": {"brief": 100, "resume": 20, "memory": 20}, "total": 140},
        kept=[{"zone": "memory", "id": "mem-a", "tokens": 20, "level": "L0", "must": False, "score": 0.05}],
        dropped=[],
        must_inject={"items": [], "tokens": 0, "zones": {}, "over_budget": False},
    ))
    bad = _manifest(created="2026-12-06T10:00:00Z", memory_zone_status="degraded")
    bad["dropped"].append({"zone": "docs", "id": "hard#1:Hard rules", "tokens": 90,
                           "reason": "budget", "must": True})
    _write(tmp_path, "t000003", bad)


def test_collect_walks_the_task_tree(tmp_path):
    _fixture_tree(tmp_path)
    reports = pack_trend.collect(str(tmp_path))
    assert len(reports) == 3
    assert {r["task"] for r in reports} == {"t000001", "t000002", "t000003"}


def test_aggregate_reports_central_tokens_and_zones(tmp_path):
    _fixture_tree(tmp_path)
    agg = pack_trend.aggregate(pack_trend.collect(str(tmp_path)))
    # totals are 370, 140, 370 -> mean 293.33, median 370
    assert agg["packs"] == 3
    assert round(agg["total_tokens"]["mean"], 2) == round(880 / 3, 2)
    assert agg["total_tokens"]["median"] == 370
    assert agg["total_tokens"]["min"] == 140
    assert agg["total_tokens"]["max"] == 370
    # per-zone mean kept tokens: brief (260+100+260)/3
    assert round(agg["zones"]["brief"]["mean"], 2) == round(620 / 3, 2)
    assert round(agg["zones"]["memory"]["mean"], 2) == round(160 / 3, 2)


def test_aggregate_must_and_drop_histogram(tmp_path):
    _fixture_tree(tmp_path)
    agg = pack_trend.aggregate(pack_trend.collect(str(tmp_path)))
    assert agg["must"]["kept"] == 2
    assert agg["must"]["dropped"] == 1
    assert agg["must"]["dropped_ids"] == ["hard#1:Hard rules"]
    assert agg["drop_reasons"] == {"below_floor": 2, "budget": 3}
    assert agg["memory_zone_status"] == {"ok": 2, "degraded": 1}


def test_aggregate_noise_ratio_over_scored_rows(tmp_path):
    _fixture_tree(tmp_path)
    agg = pack_trend.aggregate(pack_trend.collect(str(tmp_path)))
    # five scored kept rows: 0.02/0.004, 0.05, 0.02/0.004 -> two sit below the 0.016 floor
    assert agg["noise"]["scored"] == 5
    assert agg["noise"]["below_floor"] == 2
    assert round(agg["noise"]["ratio"], 3) == round(2 / 5, 3)


def test_groups_split_by_date_and_version(tmp_path):
    _fixture_tree(tmp_path)
    agg = pack_trend.aggregate(pack_trend.collect(str(tmp_path)))
    # all three fixtures were recorded in 2026-12 (manifest ``created`` fallback)
    assert list(agg["by_date"]) == ["2026-12"]
    assert agg["by_date"]["2026-12"]["packs"] == 3
    assert agg["by_date"]["2026-12"]["total_tokens"]["median"] == 370
    assert list(agg["by_version"]) == ["1"]
    assert agg["by_version"]["1"]["packs"] == 3


def test_worst_packs_rank_by_total_tokens(tmp_path):
    _fixture_tree(tmp_path)
    agg = pack_trend.aggregate(pack_trend.collect(str(tmp_path)))
    worst = agg["worst"]
    assert [w["task"] for w in worst][0] in {"t000001", "t000003"}
    assert worst[-1]["task"] == "t000002"


def test_verdict_states_health_with_numbers(tmp_path):
    _fixture_tree(tmp_path)
    agg = pack_trend.aggregate(pack_trend.collect(str(tmp_path)))
    text = pack_trend.verdict(agg)
    assert "3 packs" in text
    assert "370" in text
    assert "must dropped" in text.lower()
    assert "t000003" in text  # the dropped must / degraded pack is named


def test_cli_prints_report_and_exits_zero(tmp_path, capsys):
    _fixture_tree(tmp_path)
    code = pack_trend.main([str(tmp_path)])
    out = capsys.readouterr().out
    assert code == 0
    assert "packs" in out.lower()
    assert "PACK TREND" in out
    assert "must dropped: 1" in out
