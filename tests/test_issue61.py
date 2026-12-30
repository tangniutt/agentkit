"""Regression tests for GitHub issue #61.

Three acceptance items:
1. declare the runtime dependencies used by the vendored mini-SWE-agent
   paths that agentkit actually exercises (notably tenacity on the litellm
   model path);
2. an ImportError while setting up the litellm path must report the real
   missing module instead of falling back to the blanket litellm message;
3. version has one source of truth: installed package metadata aligned with
   pyproject.toml at 0.4.7.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import re
from pathlib import Path

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

import pytest

NEXT = Path(__file__).resolve().parents[1]


def _pyproject() -> dict:
    return tomllib.loads((NEXT / "pyproject.toml").read_text(encoding="utf-8"))


def _dep_name(requirement: str) -> str:
    # PEP 508 name prefix; normalize the common spelling separators.
    match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", requirement)
    assert match is not None, requirement
    return re.sub(r"[-_.]+", "-", match.group(1)).lower()


def test_pyproject_declares_vendor_runtime_dependencies():
    project = _pyproject()["project"]
    declared = {_dep_name(dep) for dep in project["dependencies"]}

    # Third-party imports on agentkit's vendored runtime paths: the core
    # agent/environment/config modules and the litellm model (whose vendored
    # retry utility imports tenacity).
    required = {
        "pydantic",
        "jinja2",
        "pyyaml",
        "python-dotenv",
        "platformdirs",
        "rich",
        "tenacity",
    }
    assert required <= declared, f"missing runtime deps: {sorted(required - declared)}"

    litellm_extra = project.get("optional-dependencies", {}).get("litellm", [])
    assert any(_dep_name(dep) == "litellm" for dep in litellm_extra)


@pytest.mark.parametrize("missing", ["tenacity", "alternate_missing_vendor_dep"])
def test_litellm_client_reports_actual_missing_module(monkeypatch, missing):
    import agentkit.runner as runner

    def fail_import(*args, **kwargs):
        raise ModuleNotFoundError(f"No module named '{missing}'", name=missing)

    monkeypatch.setattr(runner, "_build_litellm_model", fail_import)
    env = {"AGENTKIT_MODEL": "fake-model", "AGENTKIT_MODEL_CLIENT": "litellm"}

    with pytest.raises(runner.ModelError) as excinfo:
        runner.build_model({}, env)

    message = str(excinfo.value)
    assert missing in message
    assert "litellm is not installed" not in message


def test_import_error_without_name_still_reports_missing_module(monkeypatch):
    import agentkit.runner as runner

    missing = "yet_another_missing_dep"

    def fail_import(*args, **kwargs):
        # Older/custom import failures may omit ModuleNotFoundError.name.
        raise ImportError(f"No module named '{missing}'")

    monkeypatch.setattr(runner, "_build_litellm_model", fail_import)
    env = {"AGENTKIT_MODEL": "fake-model", "AGENTKIT_MODEL_CLIENT": "litellm"}

    with pytest.raises(runner.ModelError) as excinfo:
        runner.build_model({}, env)

    assert missing in str(excinfo.value)
    assert "litellm is not installed" not in str(excinfo.value)


def test_auto_client_does_not_mask_non_litellm_import_failure(monkeypatch):
    import agentkit.runner as runner

    missing = "tenacity"

    def fail_import(*args, **kwargs):
        raise ModuleNotFoundError(f"No module named '{missing}'", name=missing)

    monkeypatch.setattr(runner, "_build_litellm_model", fail_import)
    env = {
        "AGENTKIT_MODEL": "fake-model",
        "AGENTKIT_API_BASE": "http://127.0.0.1:9/v1",
        "AGENTKIT_MODEL_CLIENT": "auto",
    }

    with pytest.raises(runner.ModelError) as excinfo:
        runner.build_model({}, env)

    assert missing in str(excinfo.value)


def test_version_is_single_sourced_from_package_metadata():
    import agentkit

    pyproject_version = _pyproject()["project"]["version"]
    assert pyproject_version == "0.4.7"
    assert agentkit.__version__ == importlib.metadata.version("agentkit")
    assert agentkit.__version__ == pyproject_version


def test_version_reads_metadata_at_import_time(monkeypatch):
    import agentkit

    real_version = importlib.metadata.version

    def fake_version(name: str) -> str:
        if name == "agentkit":
            return "9.9.9"
        return real_version(name)

    monkeypatch.setattr(importlib.metadata, "version", fake_version)
    try:
        reloaded = importlib.reload(agentkit)
        assert reloaded.__version__ == "9.9.9"
    finally:
        monkeypatch.undo()
        importlib.reload(agentkit)
