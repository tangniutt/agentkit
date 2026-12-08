# Cold-start memory proposals — real run on agentkit itself

Run on 2026-12-08 at `b890827` with `agentkit memory curate --from-git` (500-commit window; the repo has 164 commits). Nothing was written to memory: this is the proposal file for the manager's spot check. Apply with `agentkit memory curate --apply FILE`.

## Commit subjects use 'type: summary' prefixes  (conventions, id git-commit-prefixes)

118 of 152 recent commits start with a lowercase type prefix. Most used: docs (39), feat (29), fix (23), test (8), release (5), tasks (3).
Follow the same style, e.g. 'docs: <what changed>'.

_Evidence: git history: 118/152 commits; e.g. c2740e9, 415a5b1, 5b5dddc_

## Commits are signed off (DCO)  (conventions, id git-signoff)

143 of 152 recent commits carry a Signed-off-by trailer. Commit with `git commit -s`.

_Evidence: git history: 143/152; e.g. b890827, e306478, 96cdd7b_

## Changes land on the main line as merge commits  (conventions, id git-merge-style)

12 of 164 recent commits are merges (no fast-forward). Integrate branches with `git merge --no-ff`.

_Evidence: git history: 12 merges; e.g. eef49a9, 3065c47, 5a2a149_

## Files that change together  (conventions, id git-cochange)

Seen together in git history (check the partner file when you edit one):
- when docs/prd-v1.0.md changes, docs/STATUS.md changed too in 25 of 25 commits
- when agentkit/__init__.py changes, pyproject.toml changed too in 11 of 11 commits
- when agentkit/models.py changes, agentkit/worker.py changed too in 8 of 8 commits
- when AGENTS.md changes, docs/STATUS.md changed too in 7 of 7 commits
- when AGENTS.md changes, docs/v1.0-baseline.md changed too in 7 of 7 commits
- when agentkit/core.py changes, agentkit/cli.py changed too in 7 of 7 commits
- when agentkit/events.py changes, agentkit/cli.py changed too in 7 of 7 commits
- when tests/test_mcp_server.py changes, agentkit/mcp_server.py changed too in 7 of 7 commits

_Evidence: git history co-change counts; e.g. 9e5f284, d3e3e5f, cdebaef_

## Most frequently changed files  (project-info, id git-hotspots)

Where most recent work happened:
- docs/STATUS.md (62 commits)
- agentkit/tasks.py (38 commits)
- agentkit/cli.py (27 commits)
- README.md (27 commits)
- docs/prd-v1.0.md (25 commits)
- docs/agent-manual.md (24 commits)
- agentkit/manual.py (24 commits)
- agentkit/worker.py (19 commits)

_Evidence: git history: change counts over 164 commits_

## Files most often touched by fixes  (lessons, id git-fix-prone)

Fix and revert commits concentrate here; read the history (git log -p FILE) before changing them:
- agentkit/tasks.py (20 fix/revert commits)
- docs/STATUS.md (12 fix/revert commits)
- tests/test_m2_tasks.py (9 fix/revert commits)
- agentkit/config.py (8 fix/revert commits)
- agentkit/worker.py (8 fix/revert commits)
- docs/prd-v1.0.md (8 fix/revert commits)
- agentkit/cli.py (7 fix/revert commits)
- README.md (7 fix/revert commits)

_Evidence: git history: 46 fix/revert commits; e.g. 67d97a8, f3cc52f, b310e98_

## Test command  (project-info, id git-test-command)

Run the tests with:
- `python -m pytest -q` (pyproject.toml mentions pytest)

_Evidence: build files at the repository root_

