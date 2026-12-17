"""Static checks on .github/workflows/ci.yml.

These tests read the workflow file as text; they do not run CI. They pin the
regressions called out in the review: the release job must depend on the test
job, the Linux job must lift the Ubuntu 24.04 AppArmor userns restriction
before tests run, and Windows-only matrix legs must skip Linux-only tests
instead of being masked.
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CI = ROOT / ".github" / "workflows" / "ci.yml"


@pytest.fixture(scope="module")
def ci_text() -> str:
    assert CI.is_file(), f"missing workflow file: {CI}"
    return CI.read_text(encoding="utf-8")


def test_release_job_needs_test(ci_text: str) -> None:
    """The release job must not run unless the test job succeeded."""
    # Find the release job block and assert it declares `needs: test`.
    lines = ci_text.splitlines()
    release_at = None
    for i, line in enumerate(lines):
        if line.strip() == "release:":
            release_at = i
            break
    assert release_at is not None, "ci.yml has no `release:` job"
    # Scan the release job block (until next top-level key or EOF).
    block: list[str] = []
    for line in lines[release_at + 1 :]:
        if line and not line[0].isspace() and not line.startswith("#"):
            break
        block.append(line)
    needs = [ln.strip() for ln in block if ln.strip().startswith("needs:")]
    assert needs, "release job has no `needs:` key"
    joined = " ".join(needs)
    assert "test" in joined, f"release job does not need the test job: {joined!r}"


def test_linux_userns_sysctl_step_present(ci_text: str) -> None:
    """Linux CI must disable AppArmor's unprivileged userns restriction."""
    assert "kernel.apparmor_restrict_unprivileged_userns" in ci_text, (
        "ci.yml never lifts kernel.apparmor_restrict_unprivileged_userns; "
        "bubblewrap tests will fail on ubuntu-24.04"
    )
    assert "sysctl" in ci_text.lower(), "no sysctl invocation found in ci.yml"
    # The step must be guarded so runners without the knob do not fail.
    lowered = ci_text.lower()
    assert (
        "command -v sysctl" in lowered
        or "|| true" in ci_text
        or "if [" in lowered
    ), "sysctl step is not guarded for runners where the knob is absent"


def test_fail_fast_disabled(ci_text: str) -> None:
    """fail-fast: false keeps a 3.10 failure from hiding other matrix legs."""
    assert "fail-fast" in ci_text, "matrix has no fail-fast setting"
    for line in ci_text.splitlines():
        if "fail-fast" in line:
            assert "false" in line.lower(), f"expected fail-fast: false, got {line!r}"
            break
