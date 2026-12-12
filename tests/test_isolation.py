# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP6 slice 1: real isolation probes, tier selection and the resource envelope."""
import json
import subprocess
from types import SimpleNamespace

import pytest

from agentkit import config, isolation, sandbox
from agentkit.core import Ctx


# ---------------------------------------------------------------- probe result shapes


def _shape(d):
    for key in ("tier", "status", "available", "enforced", "version", "evidence", "error"):
        assert key in d, key
    assert isinstance(d["available"], bool) and isinstance(d["enforced"], bool)


def test_probe_result_shapes():
    _shape(isolation.probe_bwrap())
    _shape(isolation.probe_docker())
    _shape(isolation.probe_policy())
    _shape(isolation.not_probed("bwrap"))
    assert isolation.not_probed("bwrap")["status"] == "not_probed"
    assert isolation.not_probed("bwrap")["available"] is False


def test_policy_tier_is_available_but_not_enforced():
    d = isolation.probe_policy()
    assert d["tier"] == "policy" and d["available"] is True and d["status"] == "available"
    assert d["enforced"] is False
    assert "not enforced" in d["note"] and "post-check" in d["note"]


# ---------------------------------------------------------------- bwrap: binary present is not enough


def test_bwrap_binary_present_but_broken_is_unavailable(tmp_path, monkeypatch):
    fake = tmp_path / "bwrap"
    fake.write_text("#!/bin/sh\necho \"bwrap: Can't mount proc: Operation not permitted\" >&2\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setattr(isolation.shutil, "which", lambda name: str(fake) if name == "bwrap" else None)
    d = isolation.probe_bwrap()
    assert d["tier"] == "bwrap" and d["available"] is False and d["status"] == "unavailable"
    assert "Can't mount proc" in d["error"]


def test_bwrap_binary_absent_is_unavailable(monkeypatch):
    monkeypatch.setattr(isolation.shutil, "which", lambda name: None)
    d = isolation.probe_bwrap()
    assert d["available"] is False and "not found" in d["error"]


def test_bwrap_working_binary_is_available(tmp_path, monkeypatch):
    fake = tmp_path / "bwrap"
    fake.write_text("#!/bin/sh\nif [ \"$1\" = \"--version\" ]; then echo 'bubblewrap 0.8.0'; exit 0; fi\nexit 0\n")
    fake.chmod(0o755)
    monkeypatch.setattr(isolation.shutil, "which", lambda name: str(fake) if name == "bwrap" else None)
    d = isolation.probe_bwrap()
    assert d["available"] is True and d["status"] == "available"
    assert d["version"].startswith("bubblewrap")
    assert d["evidence"]


def test_bwrap_timeout_is_reported_not_raised(tmp_path, monkeypatch):
    fake = tmp_path / "bwrap"
    fake.write_text("#!/bin/sh\nsleep 5\n")
    fake.chmod(0o755)
    monkeypatch.setattr(isolation.shutil, "which", lambda name: str(fake) if name == "bwrap" else None)
    d = isolation.probe_bwrap(timeout=0.2)
    assert d["available"] is False and "timed out" in d["error"]


# ---------------------------------------------------------------- docker: never pull


def _fake_docker(tmp_path, script: str):
    exe = tmp_path / "docker"
    exe.write_text("#!/bin/sh\n" + script)
    exe.chmod(0o755)
    return exe


def test_docker_no_local_image_reports_honestly(tmp_path, monkeypatch):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "version":
            return SimpleNamespace(returncode=0, stdout="29.8.2\n", stderr="")
        if argv[1:3] == ["image", "ls"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(f"unexpected docker call: {argv}")

    monkeypatch.setattr(isolation.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setattr(isolation.subprocess, "run", run)
    d = isolation.probe_docker()
    assert d["available"] is False and d["status"] == "unavailable"
    assert d["daemon"] is True and "no_local_image" in d["error"]
    assert not any(argv[:2] == ["/usr/bin/docker", "run"] for argv in calls), "must not run or pull"
    assert not any("pull" in argv and "never" not in argv for argv in calls)


def test_docker_daemon_not_answering(tmp_path, monkeypatch):
    monkeypatch.setattr(isolation.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setattr(isolation.subprocess, "run", lambda argv, **kw: SimpleNamespace(
        returncode=1, stdout="", stderr="Cannot connect to the Docker daemon"))
    d = isolation.probe_docker()
    assert d["available"] is False and d["daemon"] is False
    assert "Cannot connect" in d["error"]


def test_docker_runs_local_image_without_network(tmp_path, monkeypatch):
    seen = {}

    def run(argv, **kwargs):
        seen.setdefault("calls", []).append(argv)
        if argv[1] == "version":
            return SimpleNamespace(returncode=0, stdout="29.8.2\n", stderr="")
        if argv[1:3] == ["image", "ls"]:
            return SimpleNamespace(returncode=0, stdout="sha111\nsha222\n", stderr="")
        if argv[1:3] == ["image", "inspect"]:
            return SimpleNamespace(returncode=0, stdout="100\n50\n", stderr="")
        if argv[1] == "run":
            seen["run"] = argv
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(argv)

    monkeypatch.setattr(isolation.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setattr(isolation.subprocess, "run", run)
    d = isolation.probe_docker()
    assert d["available"] is True and d["status"] == "available"
    assert d["image"] == "sha222"  # smallest local image
    run = seen["run"]
    assert "--rm" in run and "--pull=never" in run and "--network" in run and "none" in run
    assert run[-2:] == ["sha222", "true"]


def test_docker_timeout_kills_and_removes_container(tmp_path, monkeypatch):
    removed = []

    def run(argv, **kwargs):
        if argv[1] == "version":
            return SimpleNamespace(returncode=0, stdout="29.8.2\n", stderr="")
        if argv[1:3] == ["image", "ls"]:
            return SimpleNamespace(returncode=0, stdout="sha111\n", stderr="")
        if argv[1:3] == ["image", "inspect"]:
            return SimpleNamespace(returncode=0, stdout="100\n", stderr="")
        if argv[1] == "run":
            raise subprocess.TimeoutExpired(argv, 1)
        if argv[1:3] and argv[1] == "rm":
            removed.append(argv)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(argv)

    monkeypatch.setattr(isolation.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setattr(isolation.subprocess, "run", run)
    d = isolation.probe_docker(timeout=1)
    assert d["available"] is False and "timed out" in d["error"]
    assert removed and "-f" in removed[0]


# ---------------------------------------------------------------- tier selection


def _report(monkeypatch, docker_ok, bwrap_ok, mode):
    monkeypatch.setattr(isolation, "probe_docker", lambda: {**isolation._result("docker", enforced=True),
                                                            "available": docker_ok,
                                                            "status": "available" if docker_ok else "unavailable",
                                                            "error": None if docker_ok else "no"})
    monkeypatch.setattr(isolation, "probe_bwrap", lambda: {**isolation._result("bwrap", enforced=True),
                                                           "available": bwrap_ok,
                                                           "status": "available" if bwrap_ok else "unavailable",
                                                           "error": None if bwrap_ok else "no"})
    return isolation.isolation_report({"sandbox": {"mode": mode}})


def test_tier_order_is_docker_bwrap_policy(monkeypatch):
    r = _report(monkeypatch, True, True, "auto")
    assert [t["tier"] for t in r["tiers"]] == ["docker", "bwrap", "policy"]
    assert r["selected"] == "docker" and r["enforced"] is True


def test_auto_falls_back_to_policy_when_nothing_works(monkeypatch):
    r = _report(monkeypatch, False, False, "auto")
    assert r["selected"] == "policy" and r["enforced"] is False


def test_auto_picks_strongest_working_tier(monkeypatch):
    r = _report(monkeypatch, False, True, "auto")
    assert r["selected"] == "bwrap" and r["enforced"] is True


def test_required_fails_closed_with_named_error(monkeypatch):
    r = _report(monkeypatch, False, False, "required")
    assert r["selected"] is None and r["enforced"] is False
    assert r["error"].startswith("AK-SANDBOX-UNAVAILABLE")


def test_required_selects_working_tier(monkeypatch):
    r = _report(monkeypatch, False, True, "required")
    assert r["selected"] == "bwrap" and r["error"] is None


def test_policy_and_off_modes_ignore_working_tiers(monkeypatch):
    for mode, selected in (("policy", "policy"), ("off", "off")):
        r = _report(monkeypatch, True, True, mode)
        assert r["selected"] == selected and r["enforced"] is False and r["error"] is None


def test_no_probe_reports_not_probed_for_live_tiers():
    r = isolation.isolation_report({}, probe=False)
    by = {t["tier"]: t for t in r["tiers"]}
    assert by["docker"]["status"] == "not_probed" and by["bwrap"]["status"] == "not_probed"
    assert by["policy"]["available"] is True


# ---------------------------------------------------------------- envelope math


def test_envelope_defaults_fit_a_workable_host():
    e = isolation.envelope(7964, 4)
    assert e["reserve_mib"] == 1843 and e["available_mib"] == 7964 - 1843
    assert e["write"] == 2 and e["readonly"] == 2
    assert e["limits"]["max_parallel"] == 2


def test_envelope_host_too_small_reports_zero_with_reason():
    e = isolation.envelope(1000, 2)
    assert e["write"] == 0 and e["readonly"] == 0
    assert "reserve leaves" in e["write_reason"] and "2048" in e["write_reason"]
    # never negative, even at zero or unknown hosts
    for host in (0, -5, None):
        e = isolation.envelope(host, None)
        assert e["write"] == 0 and e["readonly"] == 0 and e["available_mib"] == 0


def test_envelope_cpu_and_parallel_limits():
    assert isolation.envelope(20000, 1)["write"] == 0
    assert isolation.envelope(20000, 20)["write"] == 2  # max_parallel caps it
    e = isolation.envelope(20000, 8, {"max_parallel": 4})
    assert e["write"] == 4 and e["readonly"] == 4


def test_envelope_accepts_overrides():
    e = isolation.envelope(10000, 8, {"reserve_mib": 5000, "write_worker_mib": 1024})
    assert e["reserve_mib"] == 5000 and e["write"] >= 2


# ---------------------------------------------------------------- config: defaults and doctor


def test_config_without_groups_yields_defaults():
    assert config.group_settings({}) == config.GROUP_DEFAULTS
    assert config.group_settings({"groups": None}) == config.GROUP_DEFAULTS
    assert config.group_settings({"groups": {"write_worker_mib": 4096}})["write_worker_mib"] == 4096
    # invalid values fall back to the default and are still reported by config_problems
    assert config.group_settings({"groups": {"max_parallel": 0}})["max_parallel"] == 2
    assert config.config_problems({"groups": {"max_parallel": 0}})
    assert config.config_problems({"groups": {"write_worker_cpus": 1.5}}) == []


def test_doctor_no_probe_reports_tier_lines(tmp_path, monkeypatch):
    from agentkit import doctor

    result = doctor.cmd_doctor(Ctx(root=tmp_path, cwd=tmp_path, config={}),
                               SimpleNamespace(online=False, no_probe=True))
    checks = {c["name"]: c for c in result.data["checks"]}
    for tier in ("docker", "bwrap"):
        assert f"isolation:{tier}" in checks
        assert "not_probed" in checks[f"isolation:{tier}"]["value"]
    assert checks["isolation:policy"]["ok"] is True
    assert "enforced=false" in checks["isolation:policy"]["value"]
    assert "resources" in checks and "write=" in checks["resources"]["value"]


def test_doctor_required_mode_unhealthy_without_enforced_tier(tmp_path, monkeypatch):
    from agentkit import doctor

    monkeypatch.setattr(isolation, "probe_docker", lambda: {**isolation._result("docker", enforced=True),
                                                           "error": "no daemon"})
    monkeypatch.setattr(isolation, "probe_bwrap", lambda: {**isolation._result("bwrap", enforced=True),
                                                           "error": "not found"})
    cfg = {"sandbox": {"mode": "required"}}
    result = doctor.cmd_doctor(Ctx(root=tmp_path, cwd=tmp_path, config=cfg),
                               SimpleNamespace(online=False, no_probe=False))
    checks = {c["name"]: c for c in result.data["checks"]}
    assert checks["isolation"]["ok"] is False
    assert "AK-SANDBOX-UNAVAILABLE" in checks["isolation"]["fix"]
