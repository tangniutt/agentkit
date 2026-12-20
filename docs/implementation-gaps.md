# Implementation gaps (upgrade queue item 5, 0.3.83)

Three small, default-off pieces. With every flag off, task records, `report.json`, receipts and
`snapshot.json` are byte-identical to 0.3.82.

## 5a. create-verification-skill — `agentkit script store NAME --detect`

`agentkit/verifyskill.py` derives the project's verification legs from the repository's own
declarations; no command runs and no network is touched during detection.

| leg | Makefile target | package.json script | Python (`pyproject.toml` / `setup.cfg` / `setup.py`) | go.mod | Cargo.toml |
|---|---|---|---|---|---|
| lint | `lint` | `lint` | `ruff check .` ([tool.ruff] / ruff.toml) else `flake8` ([flake8] / .flake8) | `go vet ./...` | – |
| typecheck | `typecheck`/`type-check`/`types`/`tsc` | same names | `mypy .` ([tool.mypy] / mypy.ini / [mypy]) | – | `cargo check --offline` |
| build | `build` | `build` | `compileall -q <packages>` | `go build ./...` | `cargo build --offline` |
| test | `test`/`check` | `test` (not the npm placeholder) | `pytest -q` (pytest config, conftest.py or tests/) | `go test ./...` | `cargo test --offline` |
| smoke | `smoke` | `smoke` | `python -c "import <pkg>"` | – | – |

Precedence is fixed: Makefile > package.json > language defaults (first source that defines a leg
wins, `source` is recorded); legs are always in the order above. `{python}` in a command is the
agentkit interpreter, substituted at run time.

The legs become an ordinary sedimented script: the generated `script.py` (input
`{"legs": [...], "dry_run": bool}`, output `{ok, legs:[{leg,cmd,exit,tail}]}`, exit 0 only when
every selected leg passes, unknown leg exits 2) plus three fixtures (dry-run plan, unknown leg,
empty selection) go through the existing verify → store path. The hash it is verified against is
recorded only in the manager-side provenance record (`scripts._trusted_put`, the P1-D fix), so an
edit of the worker-writable script dir is refused at run time (`AK-SCRIPT-UNVERIFIED`). Beside it,
`.agentkit/scripts/NAME/SKILL.md` carries `seat: worker` and says how to run it
(`agentkit script run NAME`, one leg, dry run, grant with `task create --script NAME`). `meta.json`
records `kind: verification` and the legs. Nothing detected → `AK-SCRIPT-DETECT`, nothing written.

Limit: a stored script runs under the script runner's 30 s timeout; a long suite should stay an
acceptance `--check` (the SKILL.md table lists the exact commands).

## 5b. TDD evidence — `task create --tdd` / `[tasks] tdd_evidence = true`

The flag is frozen into the acceptance criteria (`acceptance.tdd`, part of the acceptance hash and
the dedupe hash). On verify (`agentkit/tdd.py` + `tasks.verify_task`):

* red: the existing baseline run on the pristine base tree is reused when the diff touches no test
  file; when it adds/changes test files, only those files are laid over the base tree and the same
  checks run once more with the same runner, env and jail (`red_run: baseline+tests`);
* right reason: a failing red check counts only when its output names a target (a changed test
  file, or a test file / node / test dir in the check command) with an assertion marker, and none
  of the wrong-reason markers (import/collection/syntax errors, missing file, no tests collected,
  command not found, timeout, pytest exit 4/5);
* green: every acceptance check passes on the full diff.

Result `ok | no_red | wrong_reason | not_green | skipped` goes to `report.json["tdd"]` with each
red check's log id and reason; the red runs enter the evidence receipt as `phase: tdd_red` checks
with their log hashes. Anything but `ok` adds a `tdd_evidence` suspicious flag, so a `pass` becomes
`needs_review` (fail closed). TDD never relaxes an existing guard: a worker-written test under a
checked path is still flagged `check_script_modified`.

## 5c. handoff/v2 — `[tasks] handoff_v2 = true`

`agentkit/handoff.py` defines one schema (`schema, task, verdict, status, base,
acceptance_sha256, changed_files, commands_run, checks, dead_ends, open_questions, next_step,
source`), a strict validator and one normaliser that reads every existing shape: the seven-field
report, `report.json`, the resume summary, the retry snapshot and `protocol.HandoffPacket`. It never
invents a value. The existing shapes and their consumers are unchanged; the producers
(`tasks.verify_task` → `report.json`, and through it the group `handovers/` copies;
`resumepack.retry_snapshot` → `snapshot.json`) add a `handoff_v2` key only when the flag is on.

Ideas only (no code) from mattpocock/skills and pstack (MIT): verification as a reusable skill,
red-for-the-right-reason TDD, one handoff shape.
