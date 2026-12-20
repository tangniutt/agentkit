# Changelog

## 0.3.80 — 2026-12-21
Upgrade-queue item 2: SKILL.md seat metadata, enforced through the arbiter, default off. SKILL.md front matter may carry `seat: manager | worker | any` (absent = no seat; an unknown value parses as `invalid` and fails closed); `pack.skill_seat()` parses it. The ten bundled skills now carry a seat (manager: acceptance, ai-dev-team, chief-architect, cost-efficient-ai-development, dispatch-routing, manager-dispatch; any: code-reviewer, tech-lead-integration; worker: domain-architect, qa-engineer) — one added front-matter line each, so their mount version hashes change once. New `[skills] enforce_seats = true` (default **false**) + `worker_tokens` (200–400, default 300; validated in config): the worker pack's skills zone proposes each mounted skill filled against `worker_tokens` with its own toc pointer, tagged with seat and a BM25 goal rank; the arbiter's new step 1c seat gate (`Arbiter(seat_policy=...)`, `Candidate.skill`, `Verdict.seats`) drops every candidate of a manager/invalid skill (`seat:manager`/`seat:invalid`), keeps only the highest-ranked remaining skill (ties to mount order; others `seat:skill-cap`), and caps the zone at `worker_tokens` while `[pack] skills_tokens` (1200) stays the hard ceiling and must sections are still never refused. Manifest gains `skill_seats` (mounted/kept/dropped with reasons); refused items also appear in `dropped`/`arbiter_decisions`; `pack audit` stays clean. With `[pack] enabled = false` there is no arbiter, so `task create` fails closed with new error code `AK-SKILL-SEAT` (events.py + docs/errors.md; not added to the manual SPEC to keep the full manual under 5000). Off = packs/manifests/task records byte-identical to 0.3.79 for the same SKILL.md inputs (checked against a 0.3.79 worktree). Docs: `docs/skill-seats.md`. New `tests/test_skill_seats.py` (20 tests: 17 fail on 0.3.79; the 3 off-path guards pass there by design). No existing assertion changed.

## 0.3.79 — 2026-12-21
Upgrade-queue item 1: five-tier brief routing + local telemetry + compute-matched benchmark arms. New `agentkit/tiers.py`: a deterministic, model-free router puts a brief into `direct | investigate | clarify | plan | design` by ordered rules R1–R6 (`RULES_VERSION=1`, documented in `docs/routing-tiers.md`). New read-only command `agentkit route "<brief>"` (tier, rule, reason, signals). `[routing] enabled = true` (default **false**; `[routing] profiles` goal model routing untouched) records `route = {tier, rule, reason, rules_version, model_call:false}` on `task create`, emits one `route` event (component `router`) to the task event log, adds `route` to the create output and `route = {tier, rule, tokens}` to the report (`tokens` = counted task tokens or `null`, never an estimated 0). Off = task records, events and outputs byte-identical. Record-only: no dispatch/model/budget/acceptance change. `eval/swebench_lite_bench.py`: `--arm NAME --arm-token-budget N [--arm-config TOML]` tags every record and the report with an arm, passes `--budget-tokens N` to each task, isolates the arm's work dir/usage tokens/evaluator run id, and adds a `summary.compute` block (over-budget and unmeasured runs; `matched` only when every run was measured inside the cap); `compare` subcommand / `compare_arms()` refuses arms with different selection, trials or compute or a non-official oracle, and resolves arms only via the official evaluator (`resolved_by=swebench-evaluator`). Without `--arm` the report is unchanged. Manual: `route` added within the hard caps by trimming wording and clipping compact `out` to 28 chars (no budget raised); `tiers.py` added to the release module list. No new error codes. New `tests/test_tier_routing.py` (26 tests; the CLI/config/create/bench ones fail on 0.3.78).

## 0.3.78 — 2026-12-21
Upgrade-queue slice 0 (benchmark preconditions, required before the full 40×3 run). `eval/swebench_lite_bench.py`: (1) repo cache is one mirror per *repository* (was one full clone per instance) and `prefetch_repos()` / `--prefetch` pre-clones every mirror and verifies every `base_commit` with `git cat-file -e` before any worker starts; a real run prefetches first and never starts a worker (or spends quota) on an instance whose cache or base commit is not ready. `prepare_repo()` no longer clones from the network, and verifies the checkout (HEAD == base_commit, clean tree); a missing cache, failed local clone or failed checkout raises `InfraError` and is recorded as `infra=true, infra_kind=repo_cache`, never as a worker failure (`summary.infra_by_kind`). (2) Token reconciliation: a gateway-sourced record with 0 prompt+completion tokens, or measured_runs>0 with total 0, raises `TokenReconciliationError`; a real run then writes `summary.status=invalid` and exits 2 instead of reporting 0. (3) `resolved` is only accepted with `resolved_by="swebench-evaluator"` (set by `apply_evaluation()` from a successful official evaluator run); a resolved flag from anywhere else is refused, and with no evaluation `summary.resolved` is `unmeasured`, never 0 and never the worker verdict. `--evaluate` preflights `docker info`; without a daemon every trial's evaluation is recorded as skipped and resolution stays unmeasured. Pilot summaries stay `incomplete`. Three existing summary fixtures now carry `resolved_by` (named: their un-sourced `resolved` booleans are exactly what this slice forbids); no test deleted or skipped. 9 new tests in `tests/test_swebench_lite_bench.py` (fail on 0.3.77). The InstaBox Docker host itself is an owner-side setup step and is not exercised here.

## 0.3.77 — 2026-12-20
Sixth-slice external steer upgrade: the external-brake observer's `core_edit_brake` is no longer record-only when the manager supplies a queue channel. The steer is persisted through `agentkit task steer` (goal + `steering[]`) so the next segment really receives it; the event reports `queued_for_next_segment=true` and `record_only=false` while keeping `injected=false` / `midrun_steer_supported=false` -- external CLIs still cannot take mid-run messages. With no queue channel the old honest record-only event is unchanged, and a brake steer already delivered in the episode is not queued twice. No acceptance, merge or release capability is granted. Added `tests/test_external_steer_queue.py` (failing first, then passing).

## 0.3.76 — 2026-12-20
Sixth-slice brake fix (citail2/citail3): a resumed segment after a `AK-WORKER-NO-CORE-EDIT` stop now carries the same explicit changed-state steer a budget stop gets (`resume_steer()` / `brake_resume_steer()`), so it does not replay the same survey and re-trigger the same brake. A brake steer already delivered in the episode is carried on the task record (`brake_steer_delivered`) and is not emitted a second time across manual resume or auto-retry; a later core edit opens a new episode and can steer again. External observer records follow the same rule. No threshold, round-cap or dispatch-routing change; manual budget unchanged. Added `tests/test_brake_resume_once.py` (failing first, then passing).

## 0.3.75 — 2026-12-20
CI fix for 0.3.72: the role-line pack header is now injected with a list literal instead of a second `parts.append()`. The source-level arbiter sabotage test still sees exactly one append in the render path, so every brief section continues to come from the post-verdict admitted set. No behavior change beyond the 0.3.72 header; no manual budget change.

## 0.3.74 — 2026-12-20
Owner dashboard S4.2: the static panel can switch its data source to the `status --json` envelope via `?source=status` (or `defaultSource`), with `?status=` / `statusUrl` overriding the path. Rendering, age badges and the landed-chain band are unchanged, and `needs_you` ordering/staleness from the CLI and the panel fixture match with zero differences. Added `dashboard/status.json` and `tests/test_dashboard_status_source.py`. No worker, pack or manual budget change.

## 0.3.73 — 2026-12-20
Owner dashboard S4.1: `agentkit status` emits a versioned `status/v1` envelope with `generated_at`, `gate_verdict`, `staleness_sec`, `needs_you[]`, `workers[]`, `queue[]`, `landed[]` and `infra{}`. Every row carries `verified_by` and baked age; ordering reuses the S1.2 rules. The builder exports only allowlisted fields, so goals/prompts, env, credentials, private paths and host IDs cannot leak. Added `tests/test_owner_status.py`; manual wording was trimmed so both hard token budgets stay below their caps.

## 0.3.72 — 2026-12-20
Owner dashboard S3.2: the manager-frozen `role_line` renders as a pack header (`=== ROLE (manager-set) ===`) before budgeted zones. It is not a zone item, consumes no memory/skills/doc tokens and leaves the no-role pack byte-identical; the manifest records `role_line.verified_by=manager`. Added `tests/test_role_line_pack.py` with a zero-zone-budget fixture. No worker loop or acceptance change.

## 0.3.71 — 2026-12-20
Owner dashboard S3.1: manager-written `role_line` is now frozen into every task record. `agentkit.role_line` lints a short verb + scope line (<=120 chars), rejects empty/self-describing text and binds `role_hash` + `contract_sha256` to the frozen acceptance contract; changing either side invalidates the identity. `task create --role-line` is manager-only and workers cannot self-report a role. Added `tests/test_role_line.py`; manual help was trimmed so the hard per-command token budget stays unchanged. No worker loop or acceptance change.

## 0.3.70 — 2026-12-20
Owner dashboard S2.2 acceptance: the dangerous-command scanner now has a full patrol replay fixture and a JSON CLI report (`python -m agentkit.dashboard_patrol --input ... --output ...`). The fixture replays 22 historical commands and two active slices, producing exactly one `duplicate_work`, one force-push and one recursive-delete reminder; the normal git/pytest/npm/go/cargo lines stay silent. Rules carry IDs, redacted snippets and log-only degradation after three hits without an incident. Added `tests/fixtures/dashboard-patrol.json` and the CLI replay assertion. No worker, pack or manual budget change.

## 0.3.69 — 2026-12-20
Owner dashboard S2.1: advisory duplicate-work detection. `agentkit.dashboard_patrol` compares changed paths across active slices seen in the last 24 hours and emits one `duplicate_work` alert per overlapping pair into the patrol report and snapshot. Alerts are `verified_by=proxy` reminders only; they never alter task state, acceptance or releases. Added `tests/test_dashboard_patrol.py` with overlap/disjoint fixtures and a 24h replay. No worker, pack or manual budget change.

## 0.3.68 — 2026-12-20
Owner dashboard S1.4: call-manager is now an adapter boundary with a fixed payload (`item_id`, `verified_by`, `age_sec`, `context`). `agentkit.dashboard_adapter` validates that allowlist and dispatches to a webhook, an outbox or a Muse bridge (outbox + optional webhook fan-out); the loopback bridge refuses public binds. The static site blocks duplicate clicks, reports failures, and accepts a per-host adapter URL via `?webhook=`. Added `tests/test_dashboard_adapter.py` and `tests/test_dashboard_adapter_js.py`; a real browser click delivered exactly one payload to a local mock webhook and one Muse outbox line. No worker, pack or manual budget change.

## 0.3.67 — 2026-12-20
Owner dashboard S1.3: a portable, build-free static site in `dashboard/` (HTML/CSS/JS only). It reads a same-directory `dashboard-snapshot.json` by default, with `?snapshot=` override; ages and `verified_by` are rendered from the snapshot, never invented by the browser. Badge tiers are fresh / aging (>45m) / stale (>2h), and the landed chain band shows `done` items. Call-manager actions use a fixed payload through configurable adapters. Added `tests/test_dashboard_static.py` with a clean-directory `python -m http.server` portability check, a mobile-viewport screenshot check and a host-identifier scan. No worker, pack or manual budget change.

## 0.3.66 — 2026-12-20
Owner dashboard S1.2: `needs_you()` orders items `awaiting_owner → awaiting_manager → stale → done`, excludes `running` and undispatchable chat records from the top list, and adds operational stale sub-marks distinct from the display badge (active >3h, owner >24h). `build_snapshot()` now carries the ordered `needs_you` list. Added `tests/test_owner_dashboard_needs_you.py`; no worker, pack or manual budget change.

## 0.3.65 — 2026-12-20
Owner dashboard S1.1: a host-neutral, atomically written snapshot substrate. `agentkit.owner_dashboard` builds `dashboard-snapshot/v1` from generic patrol items with an allowlist of fields, explicit `verified_by` (`gate`/`receipt`/`proxy`) and baked age/staleness tiers (fresh, aging >45m, stale >2h). Secrets, host paths, chat IDs, goal IDs and unknown fields are dropped before serialization; `agentkit.dashboard_cli` writes the file atomically so a static host never sees a partial JSON. Added `tests/test_owner_dashboard.py` and registered `AK-DASHBOARD`. No worker/pack/CLI-task surface change and no manual budget change.

## 0.3.64 — 2026-12-20
Short plan step (sixth slice, second low-priority item): the builtin `plan` tool now requires a short numbered plan of at most 3 lines and 600 characters. An overlong or unnumbered plan is refused with an actionable usage error instead of being silently truncated; the bounded plan is stored verbatim and still reaches later resume summaries. The tool schema and worker system rule state the bound explicitly. Added `tests/test_short_plan.py`. No CLI surface or manual token budget change.

## 0.3.63 — 2026-12-20
CI fix for 0.3.62: the builtin `SYSTEM.format()` call keeps its original key set; advisory fast checks are inserted into the rendered frame only when the task actually has them. Existing pack/language frame tests that render `SYSTEM` themselves no longer need a new key, and the default prompt stays byte-identical. The new tests now read the fake gateway only after `wait()` has started the worker, and the advisory-only assertion no longer treats the explanatory phrase "then ALL acceptance checks" as a claim of acceptance. No behavior beyond the 0.3.62 advisory fast checks changed.

## 0.3.62 — 2026-12-20
Advisory fast checks (sixth slice, first low-priority item): `task create --fast-check CMD` is repeatable and stores manager-selected quick feedback checks on the task record. Builtin and all external worker prompts show them as `FAST CHECKS (advisory only; run these first, then ALL acceptance checks)`; no fast checks means the old prompt bytes are unchanged. Fast checks are permission-checked like acceptance checks, capped at eight, deduplicated, and never enter the acceptance hash, receipt, or verifier run. Independent verification still executes every frozen `--check`. Added `tests/test_fast_checks.py`; manual help wording was trimmed instead of raising the hard token caps.

## 0.3.61 — 2026-12-20
Task-ranked code zone (fifth slice): `evidence.rank_with_scores()` exposes the real RRF fusion value, and `pack` can propose top-ranked code passages as a new `code` zone. The zone is explicit opt-in via `[pack] code_tokens > 0` (`code_top_k` defaults to 5); at the default zero budget the pack output, manifest and repository scan are unchanged. `config.py` and the arbiter's stable zone order know the new zone, and `tests/test_code_zone.py` pins default-off, rank ordering, top_k, manifest scoring and no must-item drift. No CLI surface or manual budget change; default-on still waits for the real-model benchmark.

## 0.3.60 — 2026-12-20
Real-model benchmark substrate (fourth slice): `eval/swebench_lite_bench.py` pre-registers a deterministic 40-instance SWE-bench Lite selection and 3 independent trials per instance. The worker goal is only `problem_statement`; gold patch, test patch, hints, fail-to-pass names and repo/base metadata are never sent to the worker. Real runs require a WP0 gateway DB, record `unmeasured` honestly, export per-trial `predictions.jsonl` and take resolved/unresolved only from the official SWE-bench evaluator. Added `tests/test_swebench_lite_bench.py` and `eval/README-swebench-lite.md`. No real benchmark result is claimed by this change (no gateway credentials or Docker daemon were available); no CLI surface or manual budget change.

## 0.3.59 — 2026-12-20
CI fix for 0.3.58: the HMAC MACs now live in `task["acceptance_mac"]`, not `task["acceptance"]`. The latter is the frozen checks/allow criteria created with every task, so the previous field collision made real tasks look already enrolled with a foreign MAC and fail closed with `AK-ACCEPT-SECRET`. Added regression coverage that acceptance criteria stay intact while MACs are bound separately. No CLI surface or manual budget change.

## 0.3.58 — 2026-12-20
CI fix for 0.3.57: the manager HMAC key is now stored as 64 hex characters and decoded without stripping raw random bytes. Random keys ending in whitespace bytes previously changed between processes, so manager accept/reject failed closed with `AK-ACCEPT-SECRET` after a legitimate task run. Added a regression test for a key ending in a newline byte. `acceptance.py` was added to the release module allowlist. No CLI surface or manual budget change.

## 0.3.57 — 2026-12-20
HMAC acceptance isolation (third slice): the manager keeps one HMAC key under `$AGENTKIT_HOME`, outside the repo and outside the worker sandbox home; each task record now carries only per-actor/per-decision MACs derived from that key. `decide()` verifies the exact MAC before any accept/reject, so a worker that can read its own task record cannot retarget a decision to another task, actor, or decision. P0-B's `AGENTKIT_WORKER_TASK` check remains first and unchanged. A wrong or tampered MAC fails closed with the registered `AK-ACCEPT-SECRET`; legacy task records are enrolled once by the manager. New tests cover manager accept, forged task records, worker env scrubbing, and the real CLI accept path. No CLI surface or manual budget change.

## 0.3.56 — 2026-12-19
CI fix for 0.3.55: project decision pages are owner-controlled rules, so `_trust_of()` no longer treats them as unrecorded worker output; this restores the must-injected `constraints`/`rejected` pages. A procedure whose `applies_to` matches the task type now counts as relevance evidence when recall never ranked it, so its body still reaches the worker while truly unscored procedures remain index-only. `curator_guard.py` was added to the release module allowlist. The dispatch-seam pack snapshot was updated with an explicit reason: the old token count pinned an unscored entry as full L2, which is the exact default-allow defect removed in 0.3.55. No CLI surface or manual budget change.

## 0.3.55 — 2026-12-19
Default-deny slice (owner chose plan-actor option A): `tasks.decide()` now requires an explicit actor; the old implicit `human` seat is gone. The plan runner uses its own `plan` actor for confirm-only no-diff integrations, with a narrow `needs_review -> accepted` edge and state-events that no longer claim a human decision; plan may not accept other suspicious flags or a clean pass. `frm` may only narrow/restore a recorded verdict, never revive rejected or terminal states. Provenance migrates discoverable legacy output once, then treats unrecorded output as provisional (`usable`, `usable_pid`, `index` default deny). Pack trust now defaults to deny with snapshot/index exemptions; the memory/procedures floor records `unscored` / `below-floor` decisions and never lets unscored entries outrank weak-scored ones. The curator recall guard moved from eval-only to a product module and is wired into `apply_proposal()`; flagged actions are skipped with reasons and memory from unaccepted tasks stays provisional. New tests in `tests/test_default_deny.py`; stale assertions updated with explicit reasons. No CLI surface added; manual token budgets unchanged.

## 0.3.54 — 2026-12-19
CI fix for 0.3.53: the builtin worker now passes `reasoning_effort` only when the task has `--effort` set (unset keeps the exact old call path, so duck-typed test clients and default requests are unchanged); MCP tool schemas/argv stay byte-identical (effort is a CLI/task-level option for this slice). No other behavior change.


## 0.3.53 — 2026-12-19
`--effort low|medium|high` thinking effort: `task create/resume/handoff --effort` (unset = backend default; resume/handoff override); stored on the task record and shown in status/report; builtin worker sends `reasoning_effort` in the chat request; Claude Code backend passes `--effort`; MCP task tools carry the option. Fixed `test_auto_memory_records_results`: the zero-change auto-resume transition (`verifying -> queued`) was refused by the state machine and the guard then tried to dispatch from the scrubbed worker process (AK-SANDBOX-UNAVAILABLE), leaving a failed task with no verdict; the guard now records `failed -> queued` and leaves dispatch to the manager-side scheduler (credential binding is kept when the key env is scrubbed). Manual help wording trimmed to keep every hard token cap (full <5000, overview <1900, per-command <450). MCP schema assertion updated for the new optional `effort` field. New tests: `tests/test_effort.py`.

## 0.3.52 — 2026-12-19
CI tail part 4 (agy direct repair + manager finish after agy quota exhaustion): compact_report budget double-subtraction fixed; C-12 feedback hint outranks truncation read hint in report next; eval seed generation gains max_tag/--up-to and the frozen-corpus test pins to the corpus's last tag (every release no longer breaks reproducibility); tomli fallback for py3.10. New tests.

## 0.3.51 — 2026-12-19
Per-task round cap as checkpoint (owner removed the no-cap rule; pi-style maxTurns, agy direct repair, manager-verified): `task create/resume --max-rounds N` (unset = no cap); the round reaching the cap finishes its tools, then the run stops resumable with AK-TURN-LIMIT; resume grants a fresh per-segment budget and may override the cap. Enforced in builtin worker, claude_code backend, and external brake observer; status/report show max_rounds + segment_rounds. No-edit brake 15/25 unchanged. New tests.

## 0.3.50 — 2026-12-19
CI tail part 3 (agy direct repair, manager-verified): explore nudge/watchdog no longer disabled by evidence-pack resume flag (changed_once requires a real diff fingerprint); context compaction second pass drops folded-stub head previews to meet the token ceiling; fake model marker tie-break by earliest occurrence (auto_memory). 4 stale m2 assertions updated to current contracts (lean-create key subset, watchdog terminal shape, retry events carry no round cap). 8 new tests.

## 0.3.49 — 2026-12-19
CI tail part 1: manual overview back under hard cap; eval corpus seed regenerated and reproducible; CI checkout fetches full history+tags so seed tests can reproduce from git history. 3 new tests.

## 0.3.48 — 2026-12-18
CI failures root cause: jailed end-of-run verify could not `git worktree add` (repo read-only in sandbox) so tasks ended done/invalid with no summary; verify now materializes clean tree via read-tree+checkout-index inside jail. Zero-change guard skips brake/error endings; readonly goal regex adds inspect; test conftest drops GIT_CONFIG_* guard env. 4 new tests.

## 0.3.47 — 2026-12-18
P1 security: accept harvest out-of-process (no target-repo import in host); stored-script hash anchored outside script dir; verify strips credential env in all modes, dead policy_check_env removed; sensitive-path gaps closed. 26 tests.

## 0.3.46 — 2026-12-17
CI: release job needs test; fail-fast false; lift Ubuntu 24.04 userns restriction for bubblewrap. Named non-bwrap failures tracked separately.

## 0.3.45 — 2026-12-17
P0-A git fsmonitor: trusted_git() for host-side worktree git (explicit git-dir, fsmonitor/hooks disabled, no global config), refuse redirected .git/commondir, sandbox binds own worktree admin dir only. 12 regression tests.

## 0.3.44 — 2026-12-17
P0-B self-acceptance barrier: worker processes carry AGENTKIT_WORKER_TASK; decide() refuses accept/reject from worker context (AK-SELF-ACCEPT). Honest limit: same-uid worker could unset env; HMAC acceptance isolation still pending. AK-ENV-INVALID registered.

## 0.3.43 — 2026-12-17
Docs/manual drift audit (t726b86): 92 CLI commands = 92 SPEC entries, no missing/orphan; budgets hold (overview 1634<1900, full 4959<5000, per-command max 444 `model add` <450, caps unchanged); 87 registered error codes all in docs/errors.md, added missing `AK-STALL` and `AK-GROUP-ENVELOPE` rows; `AK-ENV-INVALID` documented but absent from events.ERRORS — flagged for a follow-up slice (outside this edit set). tests/test_docs_drift.py (9 tests) pins budgets, coverage both ways, registry/docs consistency, and generated-manual byte equality. Also restores reconstructed 0.3.16–0.3.42 entries below (silently lost earlier).

## 0.3.42 — 2026-12-17
Curator apply guard `eval/curator_guard.py` (eval-only, not yet wired into curator apply path).

## 0.3.41 — 2026-12-17
Pack trend aggregate `eval/pack_trend.py`: 28 packs, mean 1312 tok, must dropped 0, noise 0%.

## 0.3.40 — 2026-12-17
Brake live-fire statistics `eval/brake_live_stats.py`: 5 observed tasks, 1 hard stop resumed+completed; keep 15/25.

## 0.3.39 — 2026-12-17
Noise-candidate deep dive `eval/noise_candidates.py`: body breadth drives recall; helped confounded by recall.

## 0.3.38 — 2026-12-17
Helped-boost ablation: displaces top-1 on 16/48 briefs; not shipped.

## 0.3.37 — 2026-12-17
Helped-recall analysis `eval/helped_analysis.py`: precision proxy 1.00 (see external review caveat).

## 0.3.36 — 2026-12-17
Config-defaults audit: explicit 0 in [groups] wins; [tasks] max_handoffs read.

## 0.3.35 — 2026-12-17
External brake observer config-default fix: absent keys fall back to 15/25 (was silently off).

## 0.3.34 — 2026-12-17
Corpus quality report: 44 entries, dedup not warranted.

## 0.3.33 — 2026-12-17
External-backend brake signals: supervisor observer, record@15, hard-stop@25.

## 0.3.32 — 2026-12-17
Brake report: builtin brakes never fired on claude_code backend.

## 0.3.31 — 2026-12-17
Pack audit command.

## 0.3.30 — 2026-12-17
Semantic arm ablation: not shipped.

## 0.3.29 — 2026-12-17
Memory return-merge with conflict report.

## 0.3.28 — 2026-12-17
Skill-proposal miner: none warranted.

## 0.3.27 — 2026-12-17
Procedures cap 400->200.

## 0.3.26 — 2026-12-16
Helped-recall recording.

## 0.3.25 — 2026-12-16
IDF demotion off by measurement.

## 0.3.24 — 2026-12-16
Eval shared anchor matcher.

## 0.3.23 — 2026-12-16
Anchor arm fix: derive+stem.

## 0.3.22 — 2026-12-16
Recall measurement: anchor arm zero contribution (pre-fix).

## 0.3.21 — 2026-12-16
Procedures relevance floor.

## 0.3.20 — 2026-12-16
Zone-cap ablation: floating caps rejected.

## 0.3.19 — 2026-12-16
History folding.

## 0.3.18 — 2026-12-16
Eval corpus backfill.

## 0.3.17 — 2026-12-16
Brief-contract lint.

## 0.3.16 — 2026-12-16
Pack memory portability + export/import.

## 0.3.15 — 2026-12-16

Stall brakes (found in real task t719dfb, 2026-12-16: 212 rounds / ~5 h, one 19-line test written first — which satisfied the 0.3.8 zero-edit brake forever — then 128 read-only Bash calls slicing one 1377-line file, 2 Reads and zero core edits, ending in `find /`. The token-burn stall guard never fired because exploring burns tokens, and the budget stop resumed unchanged).

- **Core-edit brake** (`agentkit/worker.py`, extends the zero-edit brake, same trigger seam). Only an edit to non-test source — or a file the goal names — resets the no-core-edit counter. A test-file write buys `test_edit_grace` rounds exactly once, never a permanent exemption. At `core_edit_steer` (15) rounds the worker gets one steering injection ("edit core source now or report the blocker"); at `core_edit_stop` (25) it is stopped with `blocked-no-core-edit`, error code `AK-WORKER-NO-CORE-EDIT` (new, documented in `docs/errors.md`). One early core edit is not an exemption either: the counter is time-since-last-core-edit.
- **Read-only loop brake.** Bash commands are classified lexically (`sed/grep/rg/cat/head/tail/find/ls/wc/nl/awk/cut/diff/stat/file`, no write token, no test runner). (a) Any absolute or `..` path outside the worktree (`find /`) is blocked before it runs, with the block returned as the call's result plus a steer back inside the repo. (b) The `bash_same_file_limit`-th (3rd) Bash read of one file is blocked and steered to `read path:START-END`. (c) `readonly_steer` (8) consecutive read-only calls (Read/Grep/read-only Bash; a read of a distinct file counts 0.5) triggers one steering injection.
- **Semantic progress.** Stall detection now also counts a test/check run whose result signature (exit code, truncation, output tails) CHANGED as progress — the diff can move only in test files and the worker is still learning something. A repeated identical result is not progress, as before.
- **Budget resume gate.** `tasks.resume` records a `budget_resume_steer` on the task (goal `STEER:` line plus `steering` entry) whenever the stop was `budget`; the builtin worker also queues the same steer on resume. A budget stop is never resumed unchanged.
- **Config.** `[worker] core_edit_steer`, `core_edit_stop`, `test_edit_grace`, `readonly_steer`, `bash_same_file_limit` — all validated as `integer >= 0`, `0` disables each brake; defaults above. No round cap is reintroduced: these key on the absence of core progress only, so a worker editing source or changing test state is never stopped by them.
- Simplifications chosen where the slice was ambiguous: the "brief-named target file" rule is a literal path-substring match of the normalized path in the goal text; `find` with an absolute path is refused before execution rather than sandboxed; the read-only streak counts blocked calls as 0 (they are answered by the brake, not the tool).
- Test `tests/test_stall_brakes.py` (13 tests): fails on pristine 0.3.14, a test-file-only worker is stopped, a core-editing worker is never stopped, `find /` is blocked, the same file read through Bash x3 is blocked, and a changing pytest result resets the no-progress counter.

- **Memory-zone relevance floor** (`agentkit/pack.py`, `[pack] memory_floor`, 0 disables): memory items whose recall RRF score is below the floor are dropped from the pack and recorded in the manifest with reason `below-floor` plus score, leaving an L0 index line; must/index items are exempt. Fixes the te44129 pack audit finding (323 tok of curator-limits noise, 30% of the pack). Test `tests/test_memory_floor.py` (10 tests).

## 0.3.14 — 2026-12-15

Zero-change self-exit guard (found in real task t9ec52f, 2026-12-15: a worker explored 59 rounds and ended its own session with zero file changes; the verdict was honestly `fail`, but the 0.3.8 zero-edit brake only steers mid-run and cannot stop a worker that simply returns). The manager had to relaunch it by hand with a harder brief.

- **Terminal brake.** When a dispatched task reaches terminal with zero changed files AND its check fails, the supervisor resumes it ONCE with a steering brief: first edit within 10 tool calls, create the check's test file first, the task ends only when the check passes. The resume is a visible, countable `zero_change_resume` task event and re-runs the normal segment boundary (retry snapshot, credential rebind, `prior` counters, `resumes`), so the next segment is a first-class retry.
- **Structural cap, never a loop.** `[tasks] zero_change_resumes` (default 1, `0` off) counts the auto-resumes on the record. A second zero-change terminal performs no resume: the `fail` verdict stands and the manager decides. The guard only fires for write-role tasks; a budget stop, a READONLY/explore/review worker, an `invalid`/`needs_review`/`pass` verdict, or any run that changed a file is untouched.
- Inventory test `tests/test_zero_change_guard.py` (11 tests) fails on pristine 0.3.13 (`agentkit.tasks.zero_change_guard` / `agentkit.supervisor.zero_change_decision` absent), fails on an unbounded resume, and fails on resume-on-pass. The requeue is applied in the same locked write as the terminal state, so a `task wait` poll never observes a `fail` that is about to be resumed.

## 0.3.13 — 2026-12-15

Prompt-scheduler must-heading recognition + dropped-item index lines. Found by auditing a real task pack (te44129): AGENTS.md "硬规矩" was dropped by the project-zone cap because _MUST_HEAD matched 硬规则 but not 硬规矩 — heading vocabulary was the defect, _fill's must-first/score-fill/degrade machinery already existed. Synonym set extended （规矩/铁律/红线/底线/纪律/准则 + English), dropped sections now leave a one-line L0 index entry so the model knows they exist, regression test reproduces the te44129 pack shape. No budget numbers changed; semantic recall stays behind the eval gate. Task t772346 (278 rounds, check pass; manager re-ran must-heading+manual 147 passed; pack audit: 572 tok, Bash-heavy 135 calls — worker verification loops, noted).

## 0.3.12 — 2026-12-15

Corpus harvest automation. Harvest was a manual command nobody ran, so the eval corpus starved at 16 entries. Now acceptance/promotion through the single promote() seam harvests the task into `eval/corpus_real.json`: idempotent by content-hash id, new entries always split="tuning" (never heldout without a recorded split decision), estimates never recorded as measurements, harvester read-only over the task store, and harvest failure never blocks acceptance but is recorded. Manual CLI path unchanged, same merge seam. Task t109f4a on InstaBox (133 rounds, check pass, needs_review only for its own test; manager re-ran harvest+manual 115 passed). Local full-body attempt (te44129) was killed 5x by VM replacement — recovery machinery held, host did not; owner moved the slice to InstaBox.

## 0.3.11 — 2026-12-15

Builtin deferred tool loading (C-26 WP1 item 5) — closes the gap recorded in the original C-26 WP1 entry. Dispatched through agentkit itself (task te862f5, 337 rounds, ~95 min, verdict needs_review for its own test + a hardcoded-return false positive on the schema builder; manager re-ran deferred+manual 124 passed).

- **The builtin worker consumes the tools zone.** `agentkit/deferred.py` (new) reads the same `pack.select_tools` selection `mcp-filter` and `tools export` already use: the worker's own core tools stay loaded, every selected MCP tool is advertised in the system prompt as `server:tool` plus its one-line description only, and no MCP JSON schema enters the initial surface. Gated by `[pack] tools_deferred` (still off by default) AND an active tools zone, so a plain task's prompt and tool surface are byte-unchanged.
- **Loading on first use.** `tool_search(query, k)` BM25-ranks the tools this task is GRANTED, loads the full schema of its hits into the model tool list for the next round, and returns compact signatures. An advertised name is also callable directly: the call loads the schema first. Loading is capped by the tools zone budget (`[pack] tools_tokens`, default 1500) and refused with a recorded reason past it; the list only grows within a run (prefix-stable).
- **Grants stay structural.** The load gate is the packer's own `pack.in_scope` — the same rule `mcp-filter` enforces — so an ungranted tool cannot be loaded, searched, or smuggled back in. Every load and every refusal is one `tool_load` task event (`status=loaded|refused`); a refusal carries `AK-TOOL-DEFERRED` (new code, documented in `docs/errors.md`). Calls forward to the real server through `mcp_stdio`, spawned lazily on the first call and closed at the end of the run.
- **Determinism.** Advertisement, initial surface and the directory text are sorted and clock-free: the same pack yields byte-identical bytes.
- Inventory test `tests/test_builtin_deferred.py` (17 tests) fails on pristine 0.3.10 (`agentkit.deferred` absent), fails on an eager up-front surface, and fails on a bypassed grant gate. Verification: box full suite numbers + manual budgets in the task record.

## 0.3.10 — 2026-12-15

Scheduler-for-direct-mode, context half (`agentkit/direct.py`, new) — owner idea 2026-12-10, tools half landed in C-26 WP1. **First slice dispatched through agentkit itself after the owner lifted the pause-dogfood order** (task tfb7bbc, 587 rounds, ~2h25m, verdict needs_review only for its own new inventory test, check pass, baseline fail as required).

- **Direct sessions eat scheduler output.** A direct-session pack command produces the same pack a dispatched task would get — prepare_single pipeline (explore rule, evidence, arbiter, files-first, tools zone, stable prefix) rendered as opening context with manifest + token estimate, instead of a manager hand-written brief.
- **One assembly path.** Reuses prepare_single/pack.build; inventory test fails a second pack assembly implementation. Determinism (same inputs, byte-identical) and must-content equality vs the dispatched pack are test-proven.
- Verification: 13 new tests in `tests/test_scheduler_direct.py`; manager re-ran targeted scheduler/one-pipeline/manual 135 passed on the box worktree; manual regenerated, budgets hold.

## 0.3.9 — 2026-12-15

Structural step 5: eval gate corpus from real tasks (`eval/agate.py` + `eval/corpus_real.json`, new) — the final step of the 2026-12-13 structural sequence. Feature changes are settled by paired measurement on real tasks, not reasoning; the corpus refuses fabrication. Built by a direct Claude Code session under manager supervision.

- **Harvester.** Read-only over task stores (tree snapshot before/after; any byte moved raises `CorpusError`): only done+pass tasks with a check and a base become entries, rejected/unverified counted with reasons; gateway usage carried as measured, everything else `unmeasured` — estimates are refused as measurements; goal text through existing redaction. New harvested entries enter `tuning`, never the gated split.
- **Honest seed.** One entry per release that added acceptance tests (check = those files, baseline = previous tag), split pre-registered (v0.3.4+ heldout), each re-verified at its tag: **16 real entries** (11 tuning, 5 heldout), 7 releases skipped for adding no test — not padded toward 100. Growth: every accepted task auto-offers an entry via `--harvest`.
- **Gate.** Paired A/B reusing WP5 `paired_bootstrap`/`EPSILON`, held-out-only bootstrap, per-entry tuning deltas; token rule needs measured totals (`unmeasured` ⇒ `unknown`). Dry run is default; a real A/B requires explicit `--real` flags (quota is a manager decision).
- Verification: 18 new tests (pristine 0.3.8 errors at collection; sabotage: check-less entry, harvester write, estimated tokens, tuning-in-bootstrap, dropped token rule each fail their test); box full suite 1662P/1F/99S (0.3.8 baseline 1644/1/99, delta exactly the 18 new); manager re-ran targeted + dry gate.

## 0.3.8 — 2026-12-15

One pipeline: single task = group of one (owner direction 2026-12-15 — a group is just multiple single tasks running concurrently). Explore pre-read, evidence, the dispatch seam and files-first were group/plan-only, so single-task workers re-read the codebase from zero; now every dispatch runs the same preparation. Built by a direct Claude Code session under manager supervision.

- **Same preparation for every dispatch.** Single-task dispatch routes through `dispatch.prepare_dispatch` like groups/plans, the `evidence.needs_explore` rule decides an explore pre-read, and the fresh staleness-stamped evidence pack is admitted through the arbiter. What remains group-only is only multi-member: dependency order, joint budget allocation, choosing which sibling's handover to route, shared scratchpad lifecycle (its feeding path is shared).
- **Explore brake.** `[worker] zero_edit_brake` (default 25, `0` off): N tool calls with no edit/create/delete/rename injects exactly one steering reminder on the next turn and records the event; resets on edit, write role only, never stops anything.
- **Mid-run steer channel.** `agentkit task steer` on a running built-in task now lands as one manager message on the next turn, delivered exactly once (external backends unchanged; finished tasks still raise `AK-TASK-STATE`).
- **Files-first default.** Seam-prepared dispatches carry a must-zone first-edit line structurally; plain packs without the flag are byte-unchanged.
- Verification: 15 new tests in `tests/test_one_pipeline.py` (11 fail on pristine 0.3.7; dummy seam bypass fails 3; brake disabled fails its test — worker sabotage, manager re-ran targeted 161 passed); box full suite 1644P/1F/99S (0.3.7 baseline 1629/1/99, delta exactly the 15 new); manual budgets hold (overview 1719, `--all` 4946).

## 0.3.7 — 2026-12-15

Structural step 4: context arbiter (`agentkit/arbiter.py`, new). Zones propose, the arbiter disposes: every context item that reaches a worker brief is admitted by one decision point, with the decision logged in the pack manifest. Built by direct Claude Code sessions under manager supervision (owner paused agentkit-dispatch dogfood for its own development on 2026-12-14).

- **Rules in order.** (a) Trust gate: provisional/revoked provenance never admitted. (b) Must items (goal, acceptance, pinned, AGENTS.md head) always admitted; a global must overrun is flagged `must-over-budget`, never silently trimmed. (c) Cross-zone near-duplicate suppression (normalized-line + word-shingle, deterministic; keep higher-trust/score/specific, drop with reason; a component's first line is its structural label and is never swallowed). (d) Index-noise cut: auto-maintained outcome/model-stats/task-failures index lines are not admitted as index (still reachable via recall). (e) Reminder carries only the delta vs the brief. (f) Global budget by score density; zone budgets become caps; stable-prefix order preserved; same inputs produce byte-identical packs.
- **Measured, not asserted.** `eval/dup_measure.py` (new, fixed fixture, no model) on the same fixture pre/post: fresh pack 316 -> 210 tokens, index noise 106 -> 0, shingle-dup share 0.183 -> 0, reminder-dup 1.0 -> 0; retry 554 -> 409; group_child 499 -> 393.
- **Inventory test is the teeth.** `tests/test_arbiter.py` (39 tests): a context source bypassing the arbiter fails (17 failures under mutation), disabling near-dup/trust-gate/index-noise each fails its counterpart; suite errors at import on pristine 0.3.6. Full suite on InstaBox 1629 passed / 1 pre-existing env failure / 99 skipped (0.3.6 baseline 1590/1/99, delta exactly the 39 new); targeted arbiter/provenance/executor/statemachine 98 passed (manager re-ran).
- Known next: single-task and group-task flows unify into one pipeline (a group is multiple single tasks, concurrent) with an explore brake — owner direction 2026-12-15.

## 0.3.6 — 2026-12-14

Structural step 3: provenance + trust (`agentkit/provenance.py`, new). Worker output is untrusted by default; only a clean pass or a human acceptance promotes it — and now that fact lives in one record for every kind of persistent output, not in per-kind "provisional" conventions. Steps 1 and 2 made task state and execution structural; this makes trust structural.

- **One record shape, one writer.** Every persistent worker output — a memory entry, a group scratchpad finding, an imported evidence entry, a sedimented script, an AGENTS.md/CLAUDE.md edit — gets a provenance record `{kind, origin_task, origin_actor, trust, created, promoted_by, promoted_at, events}`. Human/system-authored output is born `promoted`; worker-authored output is born `provisional`. A caller's `trust=` can only confirm the birth rule; a worker output born promoted (or an owner output born provisional) raises registered `AK-PROVENANCE` **before any write**, the same closed-table discipline as `statemachine.py`. Trust moves only through `provisional -> promoted | revoked` (plus `promoted -> revoked` for a human retraction); every move is appended to the record's own event log.
- **Single promote/revoke at the acceptance gate.** `tasks.decide` acceptance reaches `provenance.promote` through `tasks.learn` once, promoting every provisional output of the task (memory via the existing `memory.promote_task` internals, scratchpad entries, scripts, instruction files) and recording the seat (`system` clean-pass vs `human` force-accept). Rejection calls `revoke`: provisional memory files are removed, scratchpad/evidence/script output is marked revoked, and all of it is refused downstream. Both are idempotent and re-run-safe after a crash mid-decide.
- **Gates read trust, not per-kind flags.** `memory.recallable` (ctx-aware), scratchpad selection, evidence import (`check_corpus`) and script reuse (`check_grant` / `_check_serviceable` / `dispatch_script_grants`) all refuse provisional/revoked output through the one check. Legacy entries with no record stay usable (treated as promoted history), never silently dropped.
- **AGENTS.md / CLAUDE.md are worker output.** An accepted task whose diff touches them records provenance (origin task + promoting seat); `pack.build` notes it additively in the manifest (`agents_md_provenance`) so a reader can tell owner rules from worker-written rules. What gets injected is unchanged.
- **Inventory test is the teeth.** `tests/test_provenance.py` AST-scans `agentkit/*.py`: a store write with no path to `provenance.record` fails, and any `provenance.promote`/`revoke` call outside the `tasks.learn` seam fails (explicit allowlist with reasons, keyed by module+function, like `test_executor.py`). Manager sabotage: the suite errors on pristine 0.3.5 (no `agentkit.provenance`), a raw output writer without provenance fails the inventory, and a second promote call site fails the seam test.
- Verification: 20 new tests (9 fail on pristine 0.3.5; second promote call site fails the seam test — manager sabotage); targeted suites green; InstaBox full suite 1590 passed / 1 pre-existing env failure / 99 skipped (0.3.5 baseline 1570/1/99, delta exactly the 20 new); manual budgets hold. Dispatched through agentkit itself (task t0687fa, 479 rounds, ~2h05m, needs_review only for its own new inventory test), run untouched at owner order for evaluation.

## 0.3.5 — 2026-12-14

Structural step 2: single Executor gate (`agentkit/executor.py`, new). Execution is now a policy decision, not a per-call-site habit: every spawn that runs code influenced by a worker, a project, a configured server or a model goes through one gate with an immutable `SpawnPolicy`; illegal combinations raise registered `AK-EXEC-POLICY` before any process exists. Dispatched through agentkit itself on InstaBox (task t321fa0, 494 rounds, verdict needs_review only because the new check test file is worker-authored).

- **One gate.** Policy declares kind (worker|check|script|mcp|lsp|supervisor|trusted), cwd, env mode (inherit-scrubbed | explicit | policy temp-HOME), credential env NAMES to inject (values never in argv, registered with the redactor), sandbox prefix, network, timeout, stdio, kill-group. The gate alone spawns and enforces timeout/kill/redaction.
- **Backends never spawn.** All five backends, check commands, worker scripts, MCP/LSP servers, the task supervisor, netproxy relay, ripgrep search and the XERJ code-intel binary route through the gate. Claude Code / Qoder isolation flags (`--setting-sources user`, explicit `--settings`, `--strict-mcp-config` always) are policy outputs of the gate, so a new backend cannot forget them.
- **Inventory test is the teeth.** `tests/test_executor.py` AST-scans `agentkit/*.py` and fails on any `subprocess` spawn outside the gate and an explicit trusted-probe allowlist (git/pip/bwrap probes, one-line justification each, spawn counts pinned so a new call inside a trusted helper still fails; stale allowlist lines fail too). Manager sabotage: suite fails on pristine 0.3.4, a dummy `Popen` outside the gate fails the inventory, removing `--strict-mcp-config` from policy output fails 3 tests.
- **Dogfood fold-in.** A check command whose executable is an unexpanded `~/...` path under policy temp-HOME is classified `invalid` with a why naming the path (2026-12-14: ta6e7ac's verdict was exactly this), instead of a bare command-not-found.
- Verification: 19 new tests; targeted backend/sandbox/verify/run/script/mcp/lsp suites green modulo pre-existing local env failures (identical on pristine); full suite on InstaBox 1570 passed / 1 pre-existing env failure / 99 skipped (0.3.4 baseline 1551/1/99 — the delta is exactly the 19 new tests); manual budgets unchanged.

## 0.3.4 — 2026-12-14

Structural step 1: explicit task state machine (`agentkit/statemachine.py`, new). Worker output is untrusted by default; only a clean verification or a human decision promotes it — now as structure, not convention. First slice dispatched THROUGH agentkit itself (task ta6e7ac, migrated Sandscale -> InstaBox mid-flight when the daily cap hit).

- **Closed transition table.** `queued -> running -> verifying -> passed | needs_review | failed | timed_out | infra_failed`; `passed -> accepted` (system or human); **`needs_review -> accepted` is human-only** — no flag widens it; `needs_review -> rejected` (human); `failed`/`timed_out`/`infra_failed -> queued` (retry). Extra rows only preserve pre-existing lifecycle behaviour (pause/resume/cancel). An illegal transition raises registered `AK-TASK-STATE` before any field changes; every transition appends `{from, to, actor, ts, reason}` to the record's `state_events` log (capped 100).
- **`decide()` routes through the machine** with an explicit `actor`: the group scheduler and plan runner pass `system` (clean pass only), the CLI passes `human`. `force` survives only as the human's explicit confirmation of a flagged record whose receipt checks all passed; the old bypass is gone.
- **Timeout is its own state end-to-end**: a timed-out check or model call classifies `timed_out` (not `failed`), routes to retry on resume, and is never learned as a capability lesson. Infrastructure codes classify `infra_failed`.
- **Dogfood fix — ambient MCP servers no longer kill tasks.** The Claude Code backend passed `--strict-mcp-config` only when MCP was granted, so a hosting platform's injected user MCP server loaded and the policy check refused the task for a server nobody granted. Strict is now unconditional; asserted in the S4 argv test.
- Verification: 20 new tests in `tests/test_statemachine.py` (11 of the new/changed assertions fail on the 0.3.3 tree); full suite 1551 passed / 1 pre-existing env failure (no `python` binary on the test box, fails identically on pristine) / 99 skipped.

## 0.3.3 — 2026-12-13

Security audit slice (0.3.3 candidate). Six findings, each with a sabotage-checkable test in `tests/test_audit_security.py` (all fail on the 0.3.2 tree).

- **S1 (P0) — groups no longer force-accept `needs_review`.** `groups.step` used `tasks.decide(..., force=True)`, so a subtask the verifier flagged (tests touched, sensitive path, no diff) was accepted automatically and opened the gate for its descendants. The scheduler now accepts a CLEAN `pass` only; a `needs_review` record becomes the `awaiting_decision` manager state (`group status` shows `decision_required` with the verifier flags, `next` names `task accept --force`), blocks its descendants like the accept gate, and `group wait` returns `needs_decision` instead of spinning. Only an explicit manager `task accept --force` accepts it, and the resulting `suspicious_override` is copied to and shown on the group record.
- **S2 (P0) — lazy re-verification no longer runs unsandboxed.** `task report` after a killed run re-ran the check commands in the manager process with the full host environment. `verify_task` now re-enters the worker's bubblewrap jail when the recorded mode was `bwrap` (same network policy, host home masked, only the verify tree writable); a `bwrap` task whose jail cannot be re-entered is refused with `AK-SANDBOX-UNAVAILABLE` rather than silently widened. Under `policy` mode checks run with `HOME`/`XDG_*` pointing at a throwaway directory, so they cannot read or write the real home; `agentkit doctor` gains a `check_isolation` line stating the exposure honestly. `run_checks` grew an optional `prefix` so the same jail wraps every check command.
- **S4 (P1) — Claude Code gets explicit settings.** The adapter now passes `--setting-sources user` plus an explicit `--settings` document (credential-file denies, project MCP servers disabled) instead of inheriting a repo's project/local settings. The argv shape is asserted by a test; the Qoder adapter already did this.
- **S3 (P1) — sensitive-path changes are decided before any check runs.** `verify.sensitive_paths` flags `.claude/`, `.mcp.json`, `.cursor/`, `.qoder/`, `.vscode/`, `.envrc`, `sitecustomize.py`, `*.pth`, `AGENTS.md`, `CLAUDE.md` and `.github/` (all). Both `agentkit verify` and task verification compute the change set first; a hit yields `needs_review` with `sensitive_path` and executes no check command (the worker may have rewritten the checks themselves).
- **S5 (P1) — auto-memory is learned on acceptance only.** `learn()` is no longer called at finish, in `task report` or `task wait`; `decide(accept=True)` is the single gate. A not-yet-accepted run's entries (the per-task outcome) are written `provisional` and filtered out of recall and prompt building by `memory.recallable`; acceptance promotes them, and a rejection removes them — a rejected run can never shape a later prompt. Shared aggregates (`model-stats`, `task-failures`) are written only for accepted work.
- **S7 (P1) — MCP env values never enter an argv.** `worker_mcp_config` used to copy env VALUES into the generated config; it now writes `${NAME}` references only, and the worker process (and only for a server the task has a grant for) receives the values through its environment by name (`tasks._worker_mcp_env`, values registered with the redactor). Claude Code's `--mcp-config` and Qoder's config are mode-0600 files in the task dir; the test asserts no secret appears in the argv or the file.

## 0.3.2 — 2026-12-13

Post-0.3.1 batch 2: a rolling per-model feedback table, RECORD ONLY (owner decision 2026-12-11: the filtered borrow list's item ③ is downgraded to a ledger the manager reads — personal-scale data is too small for auto-cooling or auto-routing statistics).

- **`agentkit model-ledger`** (`agentkit/model_ledger.py`, new). Computed on read from what is already on disk — no new store, no migration, no model call, no predicted cost: per model alias over a window (`--days N`, default 30) it reports tasks dispatched, independent verified passes and their rate, infrastructure exclusions, pending (non-final) tasks, and prompt/completion/model tokens per verified pass from the WP0 gateway ledger; `data.table` is the human view and the JSON rows carry the same numbers. **Only an independently verified `pass` on a done task counts as a success** — `needs_review`, `fail` and `invalid` do not, the same rule as `task report`, groups and the officer. **Infrastructure exclusions** are exactly the fixed `INFRA` code table (429/quota, gateway 5xx, sandbox start failure, worker death/crash); they are excluded from the pass-rate denominator and reported with their counts, while capability failures stay in. A task record cannot prove box pause/cooldown spans (no per-task record; some surface as `AK-TASK-INTERRUPTED`, which is excluded) or whether a dead worker had edited before dying — the report states both limits in `notes` rather than inventing a classifier. **Unmeasured is first-class**: a task with no `--usage-token`, an unknown gateway model id or zero gateway rows is counted as unmeasured and kept out of the token math, never estimated or zero-filled (an empty ledger result is not a measured zero). `usage.task_usage` gained a `quota` field (summed from a `quota` column or `other.quota` when the ledger reports one; `None`, never 0, otherwise) so quota-per-pass is measurable where the data exists. **Read-only and inert by construction**: the gateway DB is opened `mode=ro`, no file is written anywhere, the command is classified read-only for config loading, and it has no auto-cooling, routing, threshold, acceptance or decision-seat hook — a ledger, not a controller. Manual/index regenerated; `_REQUIRED_MODULES` and `docs/agent-manual.md` updated, token caps held.

## 0.3.1

Released 2026-12-12. Post-0.3.0 batch 1: compact retry snapshots and a bounded group known-findings scratchpad.

- **Compact retry snapshot** (`agentkit/snapshot.py`, feature A). When a task is sent back, retried after an interruption (paused, box death, manager send-back) or resumed, the next session is fed one small factual snapshot instead of a transcript replay: the task record (status, stopped reason, attempt), the seven-field report when the previous attempt wrote one, the `pack.json` kept/dropped COUNTS (never the kept text), the files changed vs base (the same `resumepack._changed` the resume pack uses) and the last verifier verdict plus failing check names. No model call, no transcript dump. Cap `[tasks] snapshot_tokens` (default 600; `0` disables and restores byte-identical behaviour); truncation drops whole sections from the end and records how many in `dropped`; the text is labelled CONTEXT, never instructions, and sits in the budgeted resume zone (pack and the pack-off legacy assembly). Written at the segment boundary (`tasks.run_task`), rebuilt after verification so a sent-back/resumed attempt carries the verifier's outcome, persisted as `snapshot.json` next to `report.json` (shown by `pack --manifest` as `retry_snapshot`), and purged on a FRESH dispatch. A first dispatch never has one, so its pack output is unchanged.
- **Bounded group known-findings scratchpad** (`agentkit/scratchpad.py`, feature B). `$AGENTKIT_HOME/groups/<id>/scratchpad.json` holds `{file, line, claim}` facts with provenance (source subtask, stamp, at). Written ONLY when a subtask is ACCEPTED (explore/review/write; a running, rejected or failed subtask never contributes), deduplicated on `(file, line, claim-normalised)`, bounded by `[groups] scratchpad_tokens` (default 800; `0` disables and writes nothing) with OLDEST-first eviction recorded in `group events`. Stale entries (`evidence.is_stale` against the current tree) are refused at read time and recorded (`scratchpad_stale`), never fed. At dispatch the fresh, relevant slice (path overlap, then the existing `evidence.rank` BM25/path/symbol arms against the goal) is rendered into the same budgeted resume zone as handover/evidence, labelled context-not-instructions, truncation in `dropped_items`, never must-inject. `group status` shows the pad's size/entry count within its cap.
- **Cross-task evidence reuse** (`agentkit/evidence_cli.py`): `agentkit evidence export --group GID|--task TID [--out FILE]` writes a portable corpus (`kind: agentkit-evidence`, entries keep their stamps) and `agentkit evidence import FILE --into group:GID|task:TID [--doc FILE]` carries it in one command. Import is staleness-checked against the importing tree; any entry whose cited file changed (or carries no stamp) refuses the WHOLE import with `AK-EVIDENCE-STALE` (registered in `docs/errors.md`), so a half-fresh pack is never silently imported. New codes: `AK-EVIDENCE`, `AK-EVIDENCE-STALE`.

## 0.3.0

Released 2026-12-12. C-26 tools zone + task groups (WP0-WP6) and the decision-model seats.

- C-26 WP6 decision seats (final WP6 slice): one generic, optional decision-model client and three ADVISORY seats. `agentkit/decision.py` (`decide(text, questions)`) is stdlib `urllib` only; the reference configuration is a Gemini Decision 1 endpoint but any endpoint that speaks the same request shape works, so AgentKit stays provider-agnostic and offline by default. `[decision] enabled=false` is the default: a config with the table absent or disabled produces byte-identical output and makes no transport call (transport is injectable, so tests never open a socket). Every failure -- disabled, no key, HTTP error, timeout, malformed answer, an answer naming an option the question did not offer -- returns a labelled `unavailable` result with a reason; a seat degrades to today's behaviour, never blocks, never guesses. Config is `[decision] endpoint/model/key_env/timeout_s/confidence_threshold` (default 0.8) plus the two opt-ins `explore_recommend_insert` and `tool_rank_apply`; `key_env` is the NAME of the environment variable holding the key, never a value, and the settings a diagnostic prints carry `key_env`/`key_present` only. The free-tier data warning and the public-content-only rule live in the config comments and `docs/platform-isolation.md`. Seats: **officer pre-screen** -- when a worker completes, the officer asks `complete`/`next_step` over the seven-field report BEFORE the generative screen, records the verdict (labelled preliminary) on the state and in the handover log, and escalates in the log with the probability when confidence is below the threshold or the top choice is `send_back`; a high-confidence "complete" still gets the generative screen and the seat never declares acceptance (officer limits unchanged and re-tested). **Explore trigger** -- the deterministic `evidence.needs_explore` rule stays authoritative (a rule-triggered explore is never removed); where the rule SKIPS (1-3 pinned paths, fresh evidence) the seat may recommend an explore, recorded in group state/warnings with reason `decision-explore`, and insert only with `explore_recommend_insert=true` AND confidence at/above the threshold. **Tool selection** -- mandatory tools are kept unconditionally and BM25 stays the baseline; an enabled seat ranks the BM25 candidate set and the ranking is recorded in the pack manifest (`manifest["tools"]["decision"]`: model, top choice, confidence, applied or record-only), applied only with `tool_rank_apply=true` and only within the candidate set (never drops a mandatory tool, never adds one outside the catalog). A recorded recommendation that was not applied is a named `AK-GROUP-DECISION` warning. Manual: the `[decision]` one-liner keeps `agentkit manual` at 1706 tokens and `--all` at 4823 (caps unchanged; the index rows were trimmed to pay for it).

- C-26 WP6 slice 5 (final WP6 slice): explore auto-insertion, supplier spreading, officer group watch and the reserve budget. **Explore auto-insertion** (`AK-GROUP-EXPLORE`): at `group create` (and reflected by `group check` as *performed*, not would-be) a write subtask where the slice-4 trigger fires — no evidence and paths empty or more than `[groups] explore_path_limit` — gains an inserted `explore` parent with the deterministic id `explore-<id>`, recorded in state as `inserted_explores` with reason `explore-trigger`. The single-parent chain is preserved (the write's original parent, if any, becomes the explore's parent); evidence from the accepted inserted explore routes back to the write child by the slice-4 path unchanged. Insertions count against `budget.max_tasks` and the weights; an overflow raises the named error (split or pin paths) rather than a silent skip; `[groups] explore_auto=false` disables it. **Supplier spreading**: `[groups] supplier_aliases` is a registry whose health is MEASURED from the WP0 gateway ledger (`usage.alias_health`, success ratio over `alias_window_s`) or DECLARED when too few rows — never invented. The scheduler assigns aliases round-robin only with >=2 healthy, pins the single healthy one, and **holds** new dispatch with a recorded reason (`group status` `aliases.mode=hold`) when none are healthy — never spinning against 503s; running subtasks finish, a declared per-subtask alias is never reassigned. **Officer group watch** (`duty/officer.py`): progress is token consumption OR log growth OR repo activity (consumption alone keeps a worker alive regardless of edits); the progress clock excludes box paused/cooldown spans (a poll-cadence gap) from both no-progress and `max_runtime`; the hard stop needs zero MEASURED consumption and no log/repo activity for `progress_timeout_s`, and only then redispaches with a manager PRE-QUEUED steer brief (`state["steer"]`, distinct from feed-next `queue`); group jobs are never relaunched raw — the officer writes `RESTART_REQUESTED` (attempt+1, reason, cap) and the scheduler re-prepares through the seam; the officer watches a group read-only and reports terminal/partial and per-subtask deaths, and an unreachable box is never a death. **Reserve budget**: a budgeted group splits `budget.token_budget` into a `budget_reserve_pct` reserve (restart caps draw from it) and a pool distributed by weights (`weight_explore` 0.5 / `weight_write` 1.0 / `weight_multifile` 1.5, all configurable); measured underspend of accepted subtasks returns to the reserve (unmeasured reclaims nothing and is recorded); `budget_alarm_pct` crossing records one `budget_alarm` event and never stops; `group status`/`check` show the reserve shape. No predicted-cost queueing anywhere. New codes: `AK-GROUP-EXPLORE`, `AK-GROUP-RESTART`. Officer exit `5` = RESTART_REQUESTED.

- C-26 WP6 slice 4: readonly presets, `group check` and evidence routing. `kind` now also accepts `explore` and `review`: presets are DATA, not a new engine -- each adds a role goal template, a read/search posture, an output shape and a readonly allocation family (`[groups] evidence_tokens`, `explore_path_limit` are configurable defaults), while scheduling, verification and acceptance are the ones write subtasks already use. The readonly pin is honest: 0.3.0 does not pin a helper's worktree, so the subtask record says `readonly.enforced=false` and names the real backstop -- the post-hoc diff refusal (`readonly_violation`) now applies to `readonly`, `explore` and `review`. A review's parent must be a write subtask (`AK-GROUP-REVIEW`) and at most one review is allowed per branch (`AK-GROUP-REVIEW`); a review receives its parent's diff as pre-screen input and its findings are recorded as advisory only, never as acceptance. `agentkit group check --file g.json` validates and reports WITHOUT creating state or dispatching (<=1500 tokens): normalised subtasks, auto-serialised edges with reasons, the explore trigger's would-be insertions (slice 5 performs them), joint envelope fit on this host and the budget shape; it raises exactly the named errors `create` raises (proven by corpus parity). Evidence packs (`evidence.make_pack`) carry `{source, findings[file:line + claim], stamp{git_head_sha, paths_mtime_hash}, tokens{estimate}}`; `evidence.is_stale` expires a pack when a cited file changes, and the pure `needs_explore` implements the owner trigger (no evidence and paths empty/>3 -> explore first; 1-3 pinned files skip; fresh evidence skips; stale evidence explores again). A fresh pack from an ACCEPTED declared explore parent is routed through the slice-3 seam into the child's budgeted resume zone (cap `evidence_tokens`, truncation recorded in dropped_items, never a must-inject zone); stale packs are refused and recorded. Auto-insertion of explore subtasks at dispatch is slice 5 -- this slice ships declared explores only. New codes: `AK-GROUP-PRESET`, `AK-GROUP-REVIEW`.
- C-26 WP6 slice 3: the dispatch seam. `agentkit/dispatch.py` has ONE entry point group and plan dispatch both call, `prepare_dispatch(ctx, context)`; it only prepares context (a real task is still created through `tasks.create`). When a group subtask dispatches after an ACCEPTED parent, the parent's seven-field completion report is rendered in full -- status, changed files, `commands_run` with exit codes, `checks`, dead ends, open questions, next step -- into the child's pack resume zone. Plan dispatch calls the same seam and carries the previously accepted slice's report the same way, which closes the WP4 gap on both paths (`resumepack.render` never printed commands_run/checks). The section is capped (`[groups] handover_tokens`, default 900), every truncation is recorded in the pack record/dropped items, it is labelled as the parent's report rather than instructions, the subtask goal stays the goal, and it never enters a must-inject zone. With no handover the existing resume/pack output is byte-identical. `agentkit plan export-group PLAN [--out FILE]` converts a slice plan into a group definition (slices -> subtasks in order, serial single-parent chain, paths/checks from the slices, kind write); export only -- it creates and runs nothing, and the written file passes `groups.validate`. The seam's input-token number is a labelled estimate (chars/4, no target tokenizer) stored on the task/group record; when WP0's gateway ledger later measures the task, `report.json["usage_estimate"]` records estimate and measured side by side (reviewed at verify; unmeasured stays unmeasured and is never backfilled with the estimate).
- C-26 WP6 slice 2: task groups. `agentkit group create --file group.json|status ID|wait ID|list` runs up to 8 subtasks as ordinary tasks from a small DAG (`after` is single-parent in 0.3.0; more than one is `AK-GROUP-FANIN`). A child dispatches only after its parent's verifier returned `pass` AND the manager accepted it -- a process exiting 0 opens nothing. Concurrent write subtasks whose `paths` overlap get a recorded `paths-overlap` scheduling edge (`--allow-overlap` opts out); readonly subtasks take a concurrency slot without writing and a diff from one is a reported `readonly_violation`. Concurrency is `min(group max_parallel, envelope max_parallel)` with write and readonly drawing from ONE post-reserve memory/CPU budget, so `doctor`'s per-pool `write=2, readonly=2` can no longer be spent as if both fit together (`envelope()` itself is unchanged). The group token budget is checked at dispatch boundaries only (running subtasks finish); a failed/rejected parent blocks its descendants; terminal states are `done`, `partial`, `failed`. State lives under `$AGENTKIT_HOME/groups/<id>/` (`group.json`, atomic `state.json`, append-only `events.jsonl`, `handovers/`), so it survives a replaced manager VM; a corrupt `state.json` is `AK-GROUP-STATE` with the path. `group status` is disk-only, stays under 1500 tokens for eight subtasks, and a fresh `group wait` resumes scheduling after any interruption. New codes: `AK-GROUP`, `AK-GROUP-SCHEMA/SIZE/DUPLICATE/PARENT/CYCLE/FANIN/BUDGET/PATHS/STATE`.

- C-26 WP6 slice 1: isolation probes + resource envelope. `agentkit/isolation.py` probes real isolation tiers (docker > bwrap > policy) instead of assuming them; `[groups]` envelope budgets write+readonly from one post-reserve pool.
- C-26 WP5: eval gate harness. Frozen 10-slice corpus (half tuning, half held-out), pre-registered non-inferiority epsilon 0.05, offline harness only -- no real-model run and no default change without the owner triggering it (runbook `eval/README-c26.md`).
- C-26 WP0: gateway per-task usage accounting. Read-only aggregation of the gateway log ledger, attributed by token name + model + window; unmeasured stays unmeasured, never estimated.
- C-26 WP4: must-inject audit + seven-field completion report. `[pack] must_tokens` reserve with manifest must-inject roll-up; completion reports carry status/changed files/commands_run with exit codes/checks/dead ends/open questions/next step (`report.json`).
- C-26 WP1: pack tools zone + toolcat + mcp-filter. Tool catalog with per-tool MCP grants, a budgeted tools zone in the pack, and `tools export` for the direct claude-gw line. The builtin worker's deferred loading landed later (see Unreleased).
- C-26 WP3: manager-side MCP core profile. `mcp_server` core profile exposes 39 tools at 2,139 schema tokens vs 7,994 full; full mode byte-identical.
- C-26 WP2: script grants wired into the worker (builtin + MCP shim), closing acceptance-exam item D.

## 0.2.11 - 0.2.15

Released 2026-12-09 to 2026-12-10 (changelog entries for these point releases were not kept; see git history and tags v0.2.11-v0.2.15). Highlights: C-23 language policy (0.2.11); C-25 duty officer + worker-death port to Codex/Qoder/Cursor, C-24 local decision model built, evaluated and removed (0.2.12); curator token-budget fixes (0.2.13-0.2.14); tiered curation window mode `memory curate --since/--mode` (0.2.15).

## 0.2.10

Released 2026-12-09.

- Per-task MCP grants for workers (`task create --mcp`).
- Round-limit mechanism removed across all backends; budgets (tokens / USD / minutes) are the only stop.
- Script sedimentation: `agentkit script list|show|verify|store|edit|run|suspend|resume`. Deterministic operations are stored only after their fixtures (success, failure, edge) pass and a broken variant is shown to fail; any edit voids verification; a production failure suspends the script. Runs cost zero model tokens and use the same minimal environment as verification. Demo: `examples/scripts/gateway-health`.
- Memory write-time secret/privacy scan (C-22 addendum 1): every memory write path (add, update, curator apply, automatic learning, curator proposal files) masks credential- and identifier-shaped text with `[MASKED:<rule>]`, reports it (`masked` in the output) and appends it to `.agentkit/logs/memory-masked.jsonl`; 50+ deterministic rules with checksum validation for card and ID numbers.
- Memory time filtering (C-22 addendum 3): `memory list|search --since/--until` take YYYY-MM-DD (whole day, inclusive), an ISO time, or 7d / 2w / 12h; results report the applied `window`.
- Cold-start memory (C-22 addendum 2): `memory curate --from-git [--limit N]` mines git history (commit conventions, sign-off, merge style, co-changing files, hotspots, fix-prone files, test command) into a curator PROPOSAL with evidence per entry; nothing is written until `memory curate --apply`. No model call.
- Prompt condenser phase 1 / C-22 P1: `agentkit/pack.py` is the single funnel for worker context on all six backends (builtin, codex, opencode, qoder, claude_code, cursor). Memory renders as plain text with pinned and task-pack entries deduplicated by id and content hash; `decisions` (new memory category) whose anchors touch the task are forced in full; mounted skills/docs are split into sections, MUST/rules sections kept, the rest BM25-selected against the goal into per-zone budgets (CJK-aware token counts, `agentkit/tokens.py`); the external-backend resume diff goes through the git-diff filter instead of a 6000-character cut. Every task writes `pack.json` (kept/dropped/levels/tokens). `agentkit pack --task ID [--raw|--manifest]` shows it. `[pack] enabled = false` reproduces the 0.2.9 context byte-for-byte (snapshot test). Eval: `python -m eval.run --pack both --memory-fixture` (offline gate: pass rate 100% both ways, worker tokens per passed task 10104 -> 10043).
- Memory v2 / C-22 P2: optional entry fields `kind` (fact/decision/procedure/observation), `abstract` (L0), `overview` (L1), `evidence`, `contradicts`, `supersedes`/`superseded_by`, `used`/`helped`, `applies_to`; old files round-trip unchanged. `memory add --kind/--abstract/--overview/--applies-to/--no-merge`; a decision needs an anchor. Write-time merge: Jaccard >= 0.8 with the same kind AND a shared anchor updates the existing entry (evidence appended); otherwise >= 0.5 writes a merge proposal and changes nothing. used/helped are counted from each task's pack.json joined with the verifier's verdict (the worker's `USED_MEMORY:` line only when no manifest exists). Recall (`select_for_task`) fuses FTS bm25, anchor hits and recency with RRF (k=60); superseded entries never return; weak observations (< 3 evidence) are listed, not injected; pin suggestions for v2 entries need 3 evidence and no contradiction.
- Memory v2 / C-22 P3: four project pages (`architecture`, `constraints`, `rejected`, `verification`) drafted deterministically by `memory curate --pages` as a proposal (each line cites its source entry, <= 400 tokens a page), written by `--apply`, shown by `memory show page:<name>`; `constraints` and `rejected` are binding in every pack. A refresh note is queued for the curator every 10 verified passes. `kind=procedure` entries with `applies_to` matching the task type fill a procedures zone; the curator can propose them. The builtin worker gets an append-only reminder of the binding decisions/procedures at rounds 6, 11, then every 5 (`[pack] reminder_rounds`).
- Prompt condenser scheduler: `agentkit plan create|add|show|run`. A plan is an ordered list of manager-authored slices (survey/build/integration, each with goal, evidence pointers, boundaries, checks, binding clauses). Each slice runs as a fresh task whose goal is assembled from its own record plus the plan's one-line context, the survey evidence map and the previous slice's relay card (written by script from git); no conversation crosses slices. Slice k starts only after slice k-1 is verified pass (then merged with `--no-ff --signoff`); a failed slice is retried in a fresh session at most twice, then the plan halts. The assembled prompt is measured; over `[plans] slice_prompt_tokens` is an `AK-PLAN-BUDGET` lint, or a refusal with `refuse_over_budget = true`. `plan create --from` copies a proven plan as a template. New error code `AK-PLAN`.
- Smoothness WP3: `agentkit pack --query TEXT [--tokens N] [--out FILE]` builds a code evidence pack: Python chunked by symbol (`ast`), other files by 40-line windows, ranked by RRF over BM25, symbol hits and path hits, packed to the budget with file:line ranges; mount it with `task create --doc FILE`.
- Smoothness WP4: at every segment boundary the task records a resume state (files changed, done/current/next step from the worker's plan, open blockers, why it stopped); on resume the pack puts this RESUME PACK first.
- Smoothness WP5: dispatch lint on `task create` - named warnings `LINT-CHECK`, `LINT-BUDGET`, `LINT-BOUNDARIES`, `LINT-STEPS`, `LINT-WIDE` (brief over `[tasks] lint_goal_tokens`, default 1500) in `lint`; `[tasks] lint = "refuse"` refuses with `AK-LINT`, `"off"` disables.
- Retrieval eval (`python -m eval.retrieval_bench`, 24 memory + 24 code queries): hybrid beats BM25-only on both surfaces (memory recall@5 1.000 vs 0.958, MRR 0.854 vs 0.819; code 0.854 vs 0.833, MRR 0.746 vs 0.631) and a sabotaged hybrid is strictly worse. Memory recall weights recency as a tie-breaker (0.1).
- Manual: compact `--all` view writes str args without a type, flags as `[--x]`, error codes without the `AK-` prefix as one string, and `out` up to 52 characters (full detail stays in `agentkit manual <command>`).
- Dependency: `tree-sitter-language-pack` pinned below 2.0 (2.0.0 removed `get_parser`, breaking symbol reads and the edit syntax gate).

## 0.2.9

Released 2026-12-03.

- Declared worktree links: a project config `[worktree] link = ["node_modules"]` makes task worktrees and verify's clean copy symlink dependency directories from the main checkout. Declared links are environment, never worker changes (a real replacement at the same path is still an ordinary change). Fixes verification for JS/TS projects, where checks previously died in the clean copy with missing-dependency errors.
- Task budgets are visible: `task create` results and `task status` now show the effective budget (including the 30-minute default when no budget is given).
- Memory curator, observer half of skill evolution: curate proposals now include structured observations (correction / thrashing / repetition / skill failure / blind spot, with evidence, scope and confidence) and full skill-change proposals (add/edit/delete). Still proposal-only - the manager verifies and decides.

## 0.2.8

Released 2026-12-03.

- ai-dev-team skills pack: two structural seats adopted from the "Aligning AI Teams" findings (diffusion of responsibility in agent teams). The acceptance seat is now the designated system-level safety lead (owns integration checks, runs or demands the full suite after multi-task chains, answers Tested/Detected/Fixed at every acceptance, may block on system-level grounds); the chief-architect seat gains the coordinator duty (publishes and maintains the standing Safety & Integration Spec); new templates/safety-spec.md.

## 0.2.7

Released 2026-12-03.

- Memory curator: `agentkit memory curate` runs a proposal-only maintenance pass over the project memory store (a worker model reviews task outcomes and the entry inventory, then proposes add/update/delete/noop actions with reasons and an evidence grade). It never writes entries itself; `memory curate --apply FILE` is the manager's explicit approval step. Plus `memory.update_entry` for curator-driven updates.

## 0.2.6

Released 2026-12-02.

- Claude Code backend: agentkit can now drive Claude Code as a worker backend.
- Fix B: `accept` now accepts `--force` and the lock-file flags.
- Fix C: handoff routing fixed, and added an external supervisor process.
- Builtin worker v2: batching prompt, watchdog scaling with productive resets, plan artifact, and a self-test gate.
- Fix D: `learn` writes outcome entries, a persistent FTS memory index, and `dispatch` attaches memory packs with pin suggestions.

Install: default venv moved to `~/workspace/tools/agentkit-026-venv`; the 0.2.5 venv is kept for rollback.
