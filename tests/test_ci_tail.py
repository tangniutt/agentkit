# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""CI tail after 0.3.48: overview cap and the frozen eval seed must agree with their sources.

Both failures reproduced on this box are pinned here before the fix:

* the overview JSON must stay under its hard cap and still name the C-23 language flag
  (trim wording, never raise the cap);
* the frozen corpus is the git-history seed: every entry names a real version tag, its split
  follows the frozen rule, its outcome is honest (unmeasured, landed, pass) and its id is the
  content hash; `--seed --no-verify` reproduces exactly that file.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

from eval import agate as A

ROOT = Path(__file__).resolve().parent.parent
SEED = ROOT / "eval" / "corpus_real.json"


def test_overview_stays_under_its_hard_cap():
    from agentkit import manual as M

    overview = M.overview()
    assert len(json.dumps(overview, separators=(",", ":"))) // 4 < 1900
    assert any("--goal-summary-en" in s for s in overview["safety"])


def test_frozen_corpus_is_the_git_history_seed():
    corpus = A.load_corpus(SEED)
    entries = corpus["entries"]
    assert entries, "the frozen seed must not be empty"
    for entry in entries:
        prov = entry["provenance"]
        assert prov["source"] == "git-history", (
            f"{entry['id']} is not a git-history entry: {prov['source']!r}")
        ref = prov.get("ref")
        version = A._version(ref) if isinstance(ref, str) else None
        assert version is not None, f"{entry['id']} claims a non-version tag {ref!r}"
        assert entry["split"] == A.split_for_version(version)
        assert entry["outcome"]["state"] == "landed"
        assert entry["outcome"]["verdict"] == "pass"
        assert entry["outcome"]["tokens"]["source"] == A.UNMEASURED
        assert entry["id"] == A.content_id({k: v for k, v in entry.items() if k != "id"})
    assert {e["split"] for e in entries} == {"tuning", "heldout"}


def _repo_with_tags(tmp_path):
    """A tiny repo with two release tags; the second release adds one acceptance test."""
    repo = tmp_path / "seedrepo"

    def git(*args):
        # A worker shell exports GIT_CONFIG_* pointing at the guard hooks (no commits allowed);
        # the fixture that builds the seed repo must commit.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG_")}
        return subprocess.run(["git", "-C", str(repo), *args], check=True,
                              capture_output=True, text=True, env=env).stdout

    repo.mkdir()
    git("init", "-q")
    git("config", "user.email", "ci@example.com")
    git("config", "user.name", "ci")
    (repo / "tests").mkdir()
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "release zero\n\nBaseline slice.")
    git("tag", "v0.3.3")
    (repo / "tests" / "test_added.py").write_text("def test_one():\n    assert True\n",
                                                  encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "release one\n\nAdds the first acceptance test.")
    git("tag", "v0.3.4")
    return repo


def test_seed_cli_reproduces_the_same_entries(tmp_path):
    repo = _repo_with_tags(tmp_path)
    fresh = A.seed_from_history(repo, verify=False)
    assert [e["provenance"]["ref"] for e in fresh["entries"]] == ["v0.3.4"]
    assert fresh["entries"][0]["split"] == "heldout"
    out = tmp_path / "seed.json"
    r = subprocess.run([sys.executable, "-m", "eval.agate", "--seed", "--no-verify",
                        "--repo", str(repo), "--out", str(out)],
                       capture_output=True, text=True, cwd=str(ROOT))
    assert r.returncode == 0, r.stdout + r.stderr
    emitted = json.loads(out.read_text(encoding="utf-8"))
    assert [e["id"] for e in emitted["entries"]] == [e["id"] for e in fresh["entries"]]
    again = A.seed_from_history(repo, verify=False)
    assert [e["id"] for e in again["entries"]] == [e["id"] for e in fresh["entries"]]


def test_frozen_seed_matches_the_seed_source_shape():
    """The frozen file carries only seed entries: no task-store harvest mixed into the seed."""
    corpus = json.loads(SEED.read_text(encoding="utf-8"))
    entries = corpus["entries"]
    assert len(entries) >= 5
    refs = [e["provenance"]["ref"] for e in entries]
    assert A._version(refs[0]) and A._version(refs[-1])
    assert A._version(refs[-1]) >= (0, 3, 48)
    assert len(set(refs)) == len(refs)
    assert all(e["provenance"]["source"] == "git-history" for e in entries)
    assert all(e["split"] == ("heldout" if A._version(e["provenance"]["ref"]) >= A.HOLDOUT_FROM
                              else "tuning") for e in entries)
