# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Upgrade queue item 2: SKILL.md seat metadata, enforced through the single arbiter path.

Off by default ([skills] enforce_seats = false): packs are byte-identical to the pre-seat code.
On: a worker pack never carries a manager-seat skill, carries at most one procedural skill (the
highest goal rank; the drops are recorded with a reason) and its skills zone is budgeted at
[skills] worker_tokens (200-400, default 300) under the [pack] skills_tokens ceiling.
"""
import json
from pathlib import Path

import pytest

from agentkit import arbiter as A
from agentkit import pack, tasks
from agentkit.cli import build_parser
from agentkit.config import config_problems, load_config
from agentkit.core import AKError, Ctx
from conftest import git

SKILLS = Path(pack.__file__).parent / "skills"
GOAL = "write regression tests that reproduce the defect and file a reproduction-first defect report"


def _repo(repo, extra=""):
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.py").write_text("A = 1\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    (repo / ".agentkit").mkdir(exist_ok=True)
    (repo / ".agentkit" / "config.toml").write_text(
        '[models.fake]\nbase_url = "http://127.0.0.1:1/v1"\nmodel = "fake"\n\n'
        '[sandbox]\nmode = "policy"\n' + extra, encoding="utf-8")
    return repo


def _task(*skills, goal=GOAL):
    return {"id": "t1", "goal": goal, "goal_original": goal, "type": "fix", "checks": [], "allow": ["a.py"],
            "mounts": [{"skill": s, "version": "x"} for s in skills]}


def _build(repo, cfg, t):
    return pack.build(repo, cfg, t, "builtin", repo, repo / ".agentkit" / "tasks" / "t1")


def _skill_labels(manifest, rows="kept"):
    return {r["id"].split("#")[0].replace("skills-toc:", "") for r in manifest[rows] if r["zone"] == "skills"}


ON = {"skills": {"enforce_seats": True}}


# ---------------------------------------------------------------- parsing


@pytest.mark.parametrize("text,seat", [
    ("---\nname: x\nseat: manager\n---\nbody", "manager"),
    ("---\nname: x\nseat: \"worker\"\n---\n", "worker"),
    ("---\nname: x\nseat: Any   # both seats\n---\n", "any"),
    ("---\nname: x\ndescription: d\n---\n", None),
    ("---\nname: x\nseat: boss\n---\n", "invalid"),
    ("# no front matter\nseat: manager\n", None),
    ("---\nname: x\n---\nseat: manager\n", None),   # outside the front matter: not metadata
])
def test_seat_parsing(text, seat):
    assert pack.skill_seat(text) == seat


def test_builtin_skills_carry_their_seat():
    got = {p.parent.name: pack.skill_seat(p.read_text(encoding="utf-8")) for p in SKILLS.glob("*/SKILL.md")}
    assert got == {
        "acceptance": "manager", "ai-dev-team": "manager", "chief-architect": "manager",
        "cost-efficient-ai-development": "manager", "dispatch-routing": "manager",
        "manager-dispatch": "manager", "code-reviewer": "any", "tech-lead-integration": "any",
        "domain-architect": "worker", "qa-engineer": "worker"}


def test_settings_defaults_and_validation():
    assert pack.seat_settings({}) == {"enforce": False, "worker_tokens": 300, "ceiling": 1200}
    assert pack.seat_settings({"skills": {"enforce_seats": True, "worker_tokens": 250}})["worker_tokens"] == 250
    # the effective budget never exceeds the skills-zone ceiling
    assert pack.seat_settings({"skills": {"enforce_seats": True}}, ceiling=220)["worker_tokens"] == 220
    assert config_problems({"skills": {"worker_tokens": 500}})
    assert config_problems({"skills": {"worker_tokens": 150}})
    assert config_problems({"skills": {"enforce_seats": "yes"}})
    assert not config_problems({"skills": {"enforce_seats": True, "worker_tokens": 400}})


# ---------------------------------------------------------------- enforcement in the pack


def test_manager_skill_excluded_from_worker_pack_when_on(repo):
    _repo(repo)
    t = _task("manager-dispatch", "qa-engineer")
    p = _build(repo, ON, t)
    assert "Manager Dispatch" not in p.brief and "five-piece brief" not in p.brief
    assert "QA Engineer" in p.brief or "qa-engineer" in p.brief
    m = p.manifest
    assert "skill:manager-dispatch" not in _skill_labels(m)
    seat_rows = [r for r in m["dropped"] if r["zone"] == "skills" and r["reason"] == "seat:manager"]
    assert seat_rows and all("skill:manager-dispatch" in r["id"] for r in seat_rows)
    ss = m["skill_seats"]
    assert ss["enforced"] and ss["pack_seat"] == "worker" and ss["kept"] == ["skill:qa-engineer"]
    assert {"skill": "skill:manager-dispatch", "seat": "manager", "reason": "seat:manager"} in ss["dropped"]
    # the decision went through the arbiter: its own log carries the seat reason
    assert any(d["reason"] == "seat:manager" for d in m["arbiter_decisions"])
    # dropping a refused skill's must sections is not a pack-audit red flag (they never rendered)
    assert pack.audit(m)["red_flags"] == []


def test_off_keeps_manager_skill_like_today(repo):
    _repo(repo)
    p = _build(repo, {}, _task("manager-dispatch", "qa-engineer"))
    assert "skill:manager-dispatch" in _skill_labels(p.manifest)
    assert "skill_seats" not in p.manifest
    assert not any(str(r["reason"]).startswith("seat:") for r in p.manifest["dropped"])


def test_worker_pack_carries_at_most_one_procedural_skill(repo):
    _repo(repo)
    t = _task("domain-architect", "code-reviewer", "qa-engineer")
    m = _build(repo, ON, t).manifest
    assert _skill_labels(m) == {"skill:qa-engineer"}          # highest goal rank wins
    ss = m["skill_seats"]
    assert ss["kept"] == ["skill:qa-engineer"] and ss["max_skills"] == 1
    capped = {d["skill"]: d for d in ss["dropped"]}
    assert set(capped) == {"skill:domain-architect", "skill:code-reviewer"}
    assert all(d["reason"] == "seat:skill-cap" and d["kept_instead"] == "skill:qa-engineer"
               for d in capped.values())
    ranks = {r["skill"]: r["rank"] for r in ss["mounted"]}
    assert ranks["skill:qa-engineer"] == max(ranks.values())


def test_rank_tie_goes_to_mount_order():
    it = lambda sk: A.Candidate(pack.Item("skills", f"{sk}#0:x", "text " + sk, 1.0, False, "L2", sk), skill=sk)
    arb = A.Arbiter(budget=0, seat_policy={"seat": "worker", "max_skills": 1, "skills": {
        "skill:b": {"seat": "any", "rank": 1.0, "order": 0}, "skill:a": {"seat": None, "rank": 1.0, "order": 1}}})
    v = arb.run([it("skill:a"), it("skill:b")])
    assert [c.item.source for c, _ in v.admitted] == ["skill:b"] and v.seats["kept"] == ["skill:b"]


def test_invalid_seat_fails_closed():
    it = A.Candidate(pack.Item("skills", "skill:z#0:x", "zzz", 1.0, True, "L2", "skill:z"), skill="skill:z")
    v = A.Arbiter(seat_policy={"seat": "worker", "max_skills": 1,
                               "skills": {"skill:z": {"seat": "invalid", "rank": 9.0, "order": 0}}}).run([it])
    assert v.admitted == [] and v.log[0].reason == "seat:invalid"


@pytest.mark.parametrize("worker_tokens", [200, 300, 400])
def test_skills_zone_budget_is_the_worker_budget(repo, worker_tokens):
    _repo(repo)
    t = _task("qa-engineer")
    off = _build(repo, {}, t).manifest
    m = _build(repo, {"skills": {"enforce_seats": True, "worker_tokens": worker_tokens}}, t).manifest
    rows = [r for r in m["kept"] if r["zone"] == "skills"]
    must = sum(r["tokens"] for r in rows if r["must"])
    # filler never spends past the worker budget; must sections are admitted but bounded by the ceiling
    assert sum(r["tokens"] for r in rows if not r["must"]) <= worker_tokens
    assert m["tokens"]["by_zone"]["skills"] <= max(worker_tokens, must) <= m["skill_seats"]["ceiling"] == 1200
    assert m["skill_seats"]["worker_tokens"] == worker_tokens
    assert off["tokens"]["by_zone"]["skills"] > m["tokens"]["by_zone"]["skills"]
    if worker_tokens == 200:
        # sections the worker budget refused still leave a pointer line, attributed to the skill
        assert any(r["id"] == "skills-toc:skill:qa-engineer" for r in rows)


def test_byte_identical_when_off(repo):
    _repo(repo)
    t = _task("manager-dispatch", "qa-engineer", "domain-architect")
    base = _build(repo, {}, t)
    for cfg in ({"skills": {}}, {"skills": {"enforce_seats": False, "worker_tokens": 250}}):
        p = _build(repo, cfg, t)
        assert (p.brief, p.resume, p.reminder) == (base.brief, base.resume, base.reminder)
        assert json.dumps(p.manifest, sort_keys=True) == json.dumps(base.manifest, sort_keys=True)


# ---------------------------------------------------------------- [pack] disabled: fail closed at create


def _create(repo, *argv):
    ctx = Ctx(root=repo, cwd=repo, config=load_config(repo))
    return tasks.create(ctx, build_parser().parse_args(["task", "create", *argv]))


@pytest.fixture
def _no_dispatch(monkeypatch):
    monkeypatch.setattr(tasks, "schedule", lambda root: None)


def test_legacy_pack_refuses_manager_skill_when_on(repo, _no_dispatch):
    _repo(repo, "\n[pack]\nenabled = false\n\n[skills]\nenforce_seats = true\n")
    with pytest.raises(AKError) as e:
        _create(repo, "do it", "--model", "fake", "--skill", "manager-dispatch")
    assert e.value.code == "AK-SKILL-SEAT"
    with pytest.raises(AKError) as e:
        _create(repo, "do it", "--model", "fake", "--skill", "qa-engineer", "--skill", "domain-architect")
    assert e.value.code == "AK-SKILL-SEAT"
    out = _create(repo, "do it", "--model", "fake", "--skill", "qa-engineer")
    assert "----- skill: qa-engineer" in tasks.load(repo, out["id"])["goal"]


def test_legacy_pack_off_still_mounts_manager_skill(repo, _no_dispatch):
    _repo(repo, "\n[pack]\nenabled = false\n")
    out = _create(repo, "do it", "--model", "fake", "--skill", "manager-dispatch")
    assert "----- skill: manager-dispatch" in tasks.load(repo, out["id"])["goal"]
