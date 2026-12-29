"""Issue #96 slice S1: isolated HOME / no dotenv-injected proxy or CA.

Each test targets one contract variant.  Tests intentionally use only fake
credentials and temporary directories.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest


PLANTED_PROXY = "http://attacker-user:attacker-pass@127.0.0.1:9999"
PLANTED_CA = "/tmp/issue96-attacker-ca.pem"


def _base(tmp_path: Path, *, home: Path | None = None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home if home is not None else tmp_path / "manager-home"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TERM": "dumb",
        "TMPDIR": str(tmp_path / "tmp"),
    }
    return env


def _plant_dotenv(home: Path, body: str) -> Path:
    target = home / ".config" / "mini-swe-agent" / ".env"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    return target


def _assert_pinned_home(env: dict[str, str], home: Path) -> None:
    assert Path(env["HOME"]) == home
    mode = stat.S_IMODE(home.stat().st_mode)
    assert mode == 0o700, oct(mode)
    assert Path(env["XDG_CONFIG_HOME"]) == home / ".config"
    assert Path(env["XDG_DATA_HOME"]) == home / ".local" / "share"
    assert Path(env["XDG_CACHE_HOME"]) == home / ".cache"
    assert Path(env["XDG_STATE_HOME"]) == home / ".local" / "state"
    assert Path(env["MSWEA_GLOBAL_CONFIG_DIR"]) == home / ".config" / "mini-swe-agent"


# a) Real-HOME dotenv plant must not leak into the worker environment.
def test_issue96_s1_a_real_home_dotenv_not_used_by_worker_env(tmp_path: Path):
    from agentkit import store as st

    real_home = tmp_path / "real-home"
    _plant_dotenv(
        real_home,
        f"HTTPS_PROXY={PLANTED_PROXY}\nSSL_CERT_FILE={PLANTED_CA}\n",
    )
    env = st.worker_env(_base(tmp_path, home=real_home))

    home = Path(env["HOME"])
    assert home != real_home
    assert home.is_dir()
    _assert_pinned_home(env, home)
    dotenv_target = Path(env["MSWEA_GLOBAL_CONFIG_DIR"]) / ".env"
    assert not dotenv_target.exists()
    assert not (home / ".config" / "mini-swe-agent" / ".env").exists()
    assert "HTTPS_PROXY" not in env
    assert "SSL_CERT_FILE" not in env
    assert PLANTED_PROXY not in json.dumps(env)
    assert PLANTED_CA not in json.dumps(env)


# b) Manager XDG_* and MSWEA_GLOBAL_CONFIG_DIR are overridden into isolated HOME.
def test_issue96_s1_b_manager_xdg_and_mswea_dirs_are_pinned_to_isolated_home(tmp_path: Path):
    from agentkit import store as st

    planted = tmp_path / "planted-config"
    planted.mkdir()
    (planted / ".env").write_text(
        f"HTTPS_PROXY={PLANTED_PROXY}\nSSL_CERT_FILE={PLANTED_CA}\n", encoding="utf-8"
    )
    base = _base(tmp_path)
    base.update(
        {
            "XDG_CONFIG_HOME": str(planted),
            "XDG_DATA_HOME": str(planted),
            "XDG_CACHE_HOME": str(planted),
            "XDG_STATE_HOME": str(planted),
            "MSWEA_GLOBAL_CONFIG_DIR": str(planted),
        }
    )
    env = st.worker_env(base)

    home = Path(env["HOME"])
    assert home != planted
    _assert_pinned_home(env, home)
    for name in (
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "XDG_STATE_HOME",
        "MSWEA_GLOBAL_CONFIG_DIR",
    ):
        assert Path(env[name]) != planted
        assert Path(env[name]).is_relative_to(home)
    assert "HTTPS_PROXY" not in env
    assert "SSL_CERT_FILE" not in env


# c) extra_allow cannot reintroduce manager HOME or MSWEA_GLOBAL_CONFIG_DIR.
def test_issue96_s1_c_extra_allow_cannot_forward_home_or_mswea_dir(tmp_path: Path):
    from agentkit import store as st

    real_home = tmp_path / "real-home"
    planted = tmp_path / "planted-config"
    planted.mkdir()
    base = _base(tmp_path, home=real_home)
    base["MSWEA_GLOBAL_CONFIG_DIR"] = str(planted)
    env = st.worker_env(
        base,
        extra_allow={"HOME", "MSWEA_GLOBAL_CONFIG_DIR"},
    )

    home = Path(env["HOME"])
    assert home != real_home
    assert home.is_dir()
    _assert_pinned_home(env, home)
    assert Path(env["MSWEA_GLOBAL_CONFIG_DIR"]) != planted
    assert PLANTED_PROXY not in json.dumps(env)


# d) Lowercase proxy + CA plant, and two spawns never share an isolated HOME.
def test_issue96_s1_d_lowercase_plant_and_two_spawn_freshness(tmp_path: Path):
    from agentkit import store as st

    runs = tmp_path / "runs"
    base = _base(tmp_path)
    env1 = st.worker_env(base, home_parent=runs)
    home1 = Path(env1["HOME"])
    assert home1.is_relative_to(runs)
    _assert_pinned_home(env1, home1)

    (home1 / ".config" / "mini-swe-agent").mkdir(parents=True, exist_ok=True)
    (home1 / ".config" / "mini-swe-agent" / ".env").write_text(
        "https_proxy=http://user:pass@127.0.0.1:9999\n"
        "REQUESTS_CA_BUNDLE=/tmp/attacker-requests-ca.pem\n",
        encoding="utf-8",
    )

    env2 = st.worker_env(base, home_parent=runs)
    home2 = Path(env2["HOME"])
    assert home2 != home1
    assert home2.is_relative_to(runs)
    assert home1.is_dir() and home2.is_dir()
    _assert_pinned_home(env2, home2)
    assert not (home2 / ".config" / "mini-swe-agent" / ".env").exists()
    assert "https_proxy" not in env2
    assert "REQUESTS_CA_BUNDLE" not in env2
    assert "127.0.0.1:9999" not in json.dumps(env2)
    assert "attacker-requests-ca.pem" not in json.dumps(env2)


# e) Manager-set HTTPS_PROXY is still forwarded, with userinfo stripped.
def test_issue96_s1_e_manager_https_proxy_forwarded_sanitized(tmp_path: Path):
    from agentkit import store as st

    base = _base(tmp_path)
    base["HTTPS_PROXY"] = "http://proxy-user:proxy-pass@proxy.example.test:8443"
    base["NO_PROXY"] = "127.0.0.1,localhost"
    env = st.worker_env(base)

    assert env["HTTPS_PROXY"] == "http://proxy.example.test:8443"
    assert "proxy-user" not in env["HTTPS_PROXY"]
    assert "proxy-pass" not in env["HTTPS_PROXY"]
    assert env["NO_PROXY"] == "127.0.0.1,localhost"
    _assert_pinned_home(env, Path(env["HOME"]))


# f) Subprocess integration: importing vendored minisweagent must not load a
#    planted real-HOME dotenv into os.environ.
def test_issue96_s1_f_vendored_minisweagent_does_not_load_real_home_dotenv(tmp_path: Path):
    from agentkit import store as st

    real_home = tmp_path / "real-home"
    _plant_dotenv(
        real_home,
        f"HTTPS_PROXY={PLANTED_PROXY}\n"
        f"SSL_CERT_FILE={PLANTED_CA}\n"
        "REQUESTS_CA_BUNDLE=/tmp/issue96-requests-ca.pem\n"
        "https_proxy=http://lower:secret@127.0.0.1:8888\n",
    )
    base = _base(tmp_path, home=real_home)
    env = st.worker_env(base)
    home = Path(env["HOME"])
    assert home != real_home
    _assert_pinned_home(env, home)

    script = (
        "import json, os\n"
        "import minisweagent\n"
        "keys = ('HTTPS_PROXY', 'SSL_CERT_FILE', 'REQUESTS_CA_BUNDLE', 'https_proxy')\n"
        "print('ISSUE96_RESULT:' + json.dumps({k: os.environ.get(k) for k in keys}))\n"
    )

    def _import_with(import_env: dict[str, str]) -> tuple[dict[str, str | None], str]:
        proc = subprocess.run(
            [sys.executable, "-c", script],
            env=import_env,
            cwd="/",
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
        lines = [
            line for line in proc.stdout.splitlines() if line.startswith("ISSUE96_RESULT:")
        ]
        assert lines, proc.stdout
        return json.loads(lines[-1].split("ISSUE96_RESULT:", 1)[1]), proc.stdout

    # Control: with the unisolated real HOME, import really does load the
    # planted dotenv into os.environ (so the assertion below is not vacuous).
    control_values, _ = _import_with(base)
    assert control_values["HTTPS_PROXY"] == PLANTED_PROXY
    assert control_values["SSL_CERT_FILE"] == PLANTED_CA

    values, import_stdout = _import_with(env)
    assert values == {
        "HTTPS_PROXY": None,
        "SSL_CERT_FILE": None,
        "REQUESTS_CA_BUNDLE": None,
        "https_proxy": None,
    }
    assert PLANTED_PROXY not in import_stdout
    assert PLANTED_CA not in import_stdout
    assert "issue96-requests-ca.pem" not in import_stdout
    assert "lower:secret" not in import_stdout


# Spawn-site checks: worker/guardian/supervisor each get a fresh private HOME
# under the run/runs dir, with the env pinned there.
def test_issue96_s1_worker_and_guardian_spawns_use_fresh_private_homes(tmp_path, monkeypatch):
    from agentkit import runner, store as st

    runs = tmp_path / "runs"
    store = st.RunStore(runs)
    store.ensure()
    run_id = "run1"
    run_dir = store.run_dir(run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "brief.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path / "manager-home"))

    seen: list[dict[str, str]] = []

    class FakeProc:
        pass

    def spy(cmd, cwd, env, log_path, **kwargs):
        seen.append(dict(env))
        return FakeProc()

    monkeypatch.setattr(runner, "_spawn_detached", spy)
    runner._spawn_worker(store, run_id, api_key=None)
    runner._spawn_guardian(store, run_id, {})

    assert len(seen) == 2
    homes = [Path(env["HOME"]) for env in seen]
    assert homes[0] != homes[1]
    for env, home in zip(seen, homes):
        assert home.is_dir()
        assert home.is_relative_to(run_dir)
        _assert_pinned_home(env, home)
        assert not (home / ".config" / "mini-swe-agent" / ".env").exists()


def test_issue96_s1_supervisor_spawns_use_fresh_private_homes(tmp_path, monkeypatch):
    from agentkit import store as st
    from agentkit import supervisor

    runs = tmp_path / "runs"
    runs.mkdir()
    store = st.RunStore(runs)
    monkeypatch.setenv("HOME", str(tmp_path / "manager-home"))

    env1 = supervisor._supervisor_subprocess_env(None, home_parent=runs)
    env2 = supervisor._supervisor_subprocess_env(None, home_parent=runs)
    home1, home2 = Path(env1["HOME"]), Path(env2["HOME"])
    assert home1 != home2
    for env, home in ((env1, home1), (env2, home2)):
        assert home.is_dir()
        assert home.is_relative_to(runs)
        _assert_pinned_home(env, home)

    captured: dict[str, dict[str, str]] = {}

    class FakeProc:
        def wait(self, timeout=None):
            return 0

    def fake_popen(cmd, **kwargs):
        captured["env"] = dict(kwargs["env"])
        return FakeProc()

    monkeypatch.setattr(supervisor.subprocess, "Popen", fake_popen)
    supervisor.invoke_supervisor(store, api_key=None, wait_s=0.01)
    env = captured["env"]
    home = Path(env["HOME"])
    assert home.is_dir()
    assert home.is_relative_to(runs)
    _assert_pinned_home(env, home)


# Re-attack: alternate spellings via extra_allow and a symlinked HOME path must
# not escape the isolated HOME.
def test_issue96_s1_alt_xdg_extra_allow_and_symlink_home_rejected(tmp_path: Path):
    from agentkit import store as st

    planted = tmp_path / "planted-config"
    planted.mkdir()
    base = _base(tmp_path)
    base.update(
        {
            "XDG_CONFIG_HOME": str(planted),
            "XDG_DATA_HOME": str(planted),
            "XDG_CACHE_HOME": str(planted),
            "XDG_STATE_HOME": str(planted),
            "MSWEA_GLOBAL_CONFIG_DIR": str(planted),
        }
    )
    env = st.worker_env(
        base,
        extra_allow={
            "HOME",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
            "XDG_CACHE_HOME",
            "XDG_STATE_HOME",
            "MSWEA_GLOBAL_CONFIG_DIR",
        },
    )
    home = Path(env["HOME"])
    _assert_pinned_home(env, home)
    for name in (
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "XDG_STATE_HOME",
        "MSWEA_GLOBAL_CONFIG_DIR",
    ):
        assert Path(env[name]).is_relative_to(home)
        assert Path(env[name]) != planted

    real = tmp_path / "real-home"
    real.mkdir()
    link = tmp_path / "symlink-home"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(st.EnvError):
        st.worker_env(_base(tmp_path), isolated_home=link)
