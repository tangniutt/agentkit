# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Upgrade queue item 5a: create-verification-skill (`agentkit script store NAME --detect`).

Detection is deterministic (file reads only, fixed precedence and leg order, no network); the
generated script goes through the existing verify -> store machinery, its trusted hash lives in the
manager-only provenance record (P1-D), and a SKILL.md with ``seat: worker`` says how to run it.
"""
import json

from agentkit import pack, provenance, verifyskill as VS


def _w(root, rel, text=""):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _py(root):
    _w(root, "pyproject.toml", '[project]\nname = "pkg"\n[tool.ruff]\nline-length = 100\n[tool.mypy]\n')
    _w(root, "pkg/__init__.py", "VALUE = 1\n")
    _w(root, "tests/test_pkg.py", "def test_ok():\n    assert True\n")


def test_detect_python_legs_in_fixed_order(tmp_path):
    _py(tmp_path)
    legs = VS.detect(tmp_path)
    assert [x["leg"] for x in legs] == ["lint", "typecheck", "build", "test", "smoke"]
    by = {x["leg"]: x for x in legs}
    assert by["lint"]["cmd"] == "{python} -m ruff check ."
    assert by["build"]["cmd"] == "{python} -m compileall -q pkg"
    assert by["smoke"]["cmd"] == '{python} -c "import pkg"'
    assert all(x["source"] == "pyproject.toml" for x in legs)
    assert VS.detect(tmp_path) == legs                       # deterministic


def test_detect_precedence_makefile_then_npm_then_language(tmp_path):
    _w(tmp_path, "Makefile", "lint:\n\techo lint\nbuild: deps\n\techo b\nX := 1\n")
    _w(tmp_path, "package.json", json.dumps({"scripts": {"lint": "eslint .", "test": "jest",
                                                         "typecheck": "tsc --noEmit"}}))
    _w(tmp_path, "go.mod", "module x\n")
    legs = {x["leg"]: (x["cmd"], x["source"]) for x in VS.detect(tmp_path)}
    assert legs == {"lint": ("make lint", "Makefile"), "build": ("make build", "Makefile"),
                    "typecheck": ("npm run typecheck --silent", "package.json"),
                    "test": ("npm test --silent", "package.json")}


def test_detect_go_cargo_and_npm_default_test(tmp_path):
    (tmp_path / "go").mkdir()
    _w(tmp_path / "go", "go.mod", "module x\n")
    assert [x["cmd"] for x in VS.detect(tmp_path / "go")] == ["go vet ./...", "go build ./...", "go test ./..."]
    _w(tmp_path / "rs", "Cargo.toml", "[package]\nname='x'\n")
    assert [x["leg"] for x in VS.detect(tmp_path / "rs")] == ["typecheck", "build", "test"]
    _w(tmp_path / "js", "package.json", json.dumps({"scripts": {"test": 'echo "Error: no test specified" && exit 1'}}))
    assert VS.detect(tmp_path / "js") == []
    (tmp_path / "empty").mkdir()
    assert VS.detect(tmp_path / "empty") == []


def test_generated_fixtures_verify_and_skill_doc_has_worker_seat(tmp_path):
    from agentkit.scripts import verify_script

    _py(tmp_path)
    legs = VS.detect(tmp_path)
    rep = verify_script(VS.render_script(legs), VS.fixtures(legs), tmp_path / "work")
    assert rep["ok"], rep
    assert pack.skill_seat(VS.skill_doc("verify", legs)) == "worker"


def test_store_detect_verifies_stores_and_runs(gitrepo, ak):
    repo = gitrepo
    _w(repo, "pkg/__init__.py", "VALUE = 1\n")
    _w(repo, "setup.cfg", "[metadata]\nname = pkg\n")
    r = ak("script", "store", "verify", "--detect")
    assert r["ok"], r
    assert r["data"]["status"] == "verified" and r["data"]["legs"] == ["build", "smoke"]
    sd = repo / ".agentkit" / "scripts" / "verify"
    doc = (sd / "SKILL.md").read_text()
    assert pack.skill_seat(doc) == "worker" and "agentkit script run verify" in doc
    meta = json.loads((sd / "meta.json").read_text())
    assert meta["kind"] == "verification" and [x["leg"] for x in meta["legs"]] == ["build", "smoke"]
    # P1-D: the hash it is verified against lives in manager-only provenance state
    trusted = provenance.get(repo, "script", "verify")["verified_sha"]
    assert trusted and ak("script", "show", "verify")["data"]["verified_sha"] == trusted
    run = ak("script", "run", "verify")
    assert run["ok"], run
    assert run["data"]["output"]["ok"] is True and [x["exit"] for x in run["data"]["output"]["legs"]] == [0, 0]
    # tampering with the stored source is refused (trusted hash is outside the script dir)
    (sd / "script.py").write_text((sd / "script.py").read_text() + "\n# x\n")
    bad = ak("script", "run", "verify")
    assert not bad["ok"] and bad["error"]["code"] == "AK-SCRIPT-UNVERIFIED"


def test_store_detect_nothing_found_and_missing_source(gitrepo, ak):
    r = ak("script", "store", "verify", "--detect")
    assert not r["ok"] and r["error"]["code"] == "AK-SCRIPT-DETECT"
    assert not (gitrepo / ".agentkit" / "scripts" / "verify").exists()
    r = ak("script", "store", "x", "--purpose", "p")
    assert not r["ok"] and r["error"]["code"] == "AK-USAGE"
