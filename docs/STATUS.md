# 进度

**2026-12-21（0.3.85）**：修 CI 红：面板夹具 `dashboard/status.json` 仍把两个 done 任务列在 `needs_you`，与 88499b7 起的契约（done 只进 `landed`）不符，导致 `test_cli_and_panel_status_fixture_agree` 自 88499b7 起一直红。只改夹具，未改代码/断言。0.3.78–0.3.84 升级队列合并推送后的真实 CI run `50691651831`：Linux 3.10/3.12 均 2406 passed / 1 failed（即此用例）/ 3 skipped，release 被 `needs: test` 拦下。

**2026-12-21（0.3.84）**：升级队列第 6 项（复盘闭环，队列最后一项）落地，全部默认关（`[retro] correct=false`、`[retro] hypotheses=false`），关闭时不读不写任何 retro 文件，任务记录/report.json/收据与 0.3.83 逐字节一致。新增 `agentkit/retro.py`（加入发布模块清单）。(a) correct 机制化：从既有记录（`events-<tid>.jsonl`、`task.json`、`report.json`）提取稳定错误类 `code:<错误码>@<组件>`（去掉步号）、`flag:<反作弊标记>`、`brake:<刹车>`，429/超时/网络/取消/轮次检查点/预算等瞬时基础设施码不成类；同一类出现在 ≥2 个不同任务 → `.agentkit/corrections/cp_<hash>.json` 一份结构性守卫任务草稿（证据任务 ID；顺序固定 守卫/测试 → 修代码 → 文档最后；`draft`、从不派发、从不验收、同类只提一次、已有文件绝不改写）；开启时在 `verify_task` 末尾自动跑，也可 `agentkit feedback --correct` 手动跑。(b) `agentkit feedback --retro ID`（任务或组）输出可证伪假设 {claim, 证据引用, how_to_test（benchmark 臂/消融 + 指标）, status: untested}，严格只读，测试断言记忆库及仓库/AGENTKIT_HOME 下所有文件不变；关闭时报新错误码 `AK-RETRO`。不新增手册顶层条目（扩展 `feedback`），完整手册 4984 tok、feedback 详情 393 tok，预算未抬。(c) `eval/swebench_lite_bench.py` 新增 `--arm-preset no-prose`（docs/decisions/procedures 区预算置 0，must/代码/记忆/状态不动）与 `--blind --blind-key`（报告与每条运行记录只带哈希臂 ID，名字/盐/配置哈希只在独立 key 文件），`compare --keys` 才揭盲；只离线，未真跑。(d) 架构扫描按队列原文推迟到真实 benchmark 数据之后，未实现。至此升级队列代码全部落地（均默认关），待真实 CI 与 owner 侧 benchmark 基础设施（网关 + Docker 主机）。新增 `tests/test_retro_loop.py` 10 个测试（0.3.83 上导入即失败），未改任何断言。

**2026-12-21（0.3.83）**：升级队列第 5 项（实施短板）落地，三块全部默认关，关闭时任务记录、report.json、收据、snapshot.json 与 0.3.82 逐字节一致。(a) create-verification-skill：新增 `agentkit/verifyskill.py`，按 Makefile > package.json > pyproject/setup.cfg/setup.py > go.mod > Cargo.toml 的固定优先级确定性检测 lint/typecheck/build/test/smoke 验证腿（只读文件、无网络、固定顺序、记录来源）；`agentkit script store NAME --detect`（不新增手册条目）生成脚本 + 3 个夹具，走既有 verify→store 链，可信 `verified_sha` 只存主管侧 provenance（P1-D），同目录写 `SKILL.md`（`seat: worker`，说明怎么跑）；检测不到报新错误码 `AK-SCRIPT-DETECT`。(b) TDD 证据：`task create --tdd` 或 `[tasks] tdd_evidence=true`，冻结进 `acceptance.tdd`；新增 `agentkit/tdd.py`，验收复用 baseline 跑（diff 不含测试文件时直接用 baseline 结果；含测试文件时只把这些测试叠到基线树上，用同一 runner/env/jail 再跑一次），红必须"原因对"（输出点名目标测试 + 断言标记，且无 import/收集/语法/文件缺失/无用例/超时），绿 = diff 上全部检查通过；证据进 `report.json["tdd"]`，红跑以 `phase: tdd_red` 带日志哈希进收据；非 ok 一律加 `tdd_evidence` 标记，pass → needs_review（失败即拒），不放宽既有防作弊标记。(c) handoff 标准化：新增 `agentkit/handoff.py`（`handoff/v2` schema + 严格校验器 + 单一归一器，可读七字段报告/report.json/resume 摘要/重试快照/HandoffPacket，不臆造值），仅在 `[tasks] handoff_v2=true` 时由 verify_task（report.json，进而 group handovers/）与 retry_snapshot（snapshot.json）附加 `handoff_v2`。手册 full 仍 4978 tok，task create 详情 448→440（删掉只重复参数名的 help），未抬预算、未改既有断言。新增测试 26 个（`test_verification_skill.py`/`test_tdd_evidence.py`/`test_handoff_v2.py`）。未做：验证脚本受脚本 runner 30s 超时限制（长套件仍走 `--check`）；TDD 只在验收时判定，不驱动工人先写测试；handoff/v2 尚无消费者切换。

**2026-12-21（0.3.82）**：升级队列第 4 项（to-spec → to-tickets 契约图 + 确定性预检 + 组级集成验收）落地，默认关（`[intake] spec=false`）。新增 `agentkit/tickets.py`，挂在既有 `intake` 命令下（不新增手册条目）：`intake spec ID [--force]`、`intake tickets ID [FILE] [--force]`。只接受已确认意图（未确认 `AK-INTENT-UNCONFIRMED`），以 `{id,version,sha256}` 引用，产物写 `.agentkit/specs/<id>/`，意图文件绝不改写。to-spec 按复杂度条件触发：意图档位在 `spec_tiers`（默认 plan/design）或 `--force` 才运行，否则返回 skipped、不写文件；`spec-v<N>.json` 版本化 + sha256，强模型步（复用 intake 客户端注入点）带确定性兜底，tokens 未计量记 null。to-tickets 产出 `{id,goal,paths,checks,depends_on}` + `integration_checks`，来源依次为主管文件 / 强模型 / 确定性单票；预检确定性、失败即拒且不写：`AK-TICKETS-NOCHECK`（票无验收、多票无集成检查）、`AK-GROUP-PARENT`、`AK-TICKETS-CYCLE`、`AK-TICKETS-CONFLICT`（可并发的票写集重叠或未声明写集），再过 `groups.validate`（单父依赖、规模、schema）且无需 paths-overlap 串行化；模型图被拒则回落确定性规划并记录原因。导出 `group-v<N>.json` 为合法 group 定义。groups 新增可选 `integration_checks`：全部子任务验收后在基线临时 worktree 上按拓扑序应用已验收 diff 跑一次，全过才 `done`，diff 应用失败或检查失败 → `failed`（结果存 `state.integration`，`group status` 显示），只读 step 显示 `integrating`；不配置时行为与记录逐字节不变。新增错误码 3 个（events.py + docs/errors.md），release 模块清单加 `tickets.py`，文档 `docs/intake.md`。手册 full 4978 tok，未抬预算、未改既有断言。新增 `tests/test_tickets.py` 14 个测试。未做：集成检查进 bubblewrap 沙箱（目前以主管身份运行）、单条 sharpen 驳回、派活读复述进 pack。

**2026-12-21（0.3.81）**：升级队列第 3 项（intake 链 + 不可变意图记录）落地，默认关（`[intake] enabled=false`）。新增 `agentkit/intake.py`：固定顺序 查仓库（确定性 evidence 索引/排序 + 文件检查，代码能答的记 repo_facts 带 file:line，不问 owner）→ 盘问（只把仓库答不了的问 owner，最多 5 条）→ sharpen（标记强模型；确定性规则 + 配了 `[intake] strong_model` 时最多 3 条模型补充，确认前运行，新增需求全部列进复述供 owner 批准）→ 术语对齐 → 复述 → owner 确认门（仅 human；带 `AGENTKIT_WORKER_TASK` 或非 human actor 一律 `AK-SELF-ACCEPT`）。`tiers.route` 档位在 `skip_tiers`（默认 direct）的小活跳过全链，直接复述 brief，仍过确认门。记录存 `.agentkit/intents/<id>/v<N>.json`（sha256、draft|confirmed、每步 tokens：调模型时取客户端 usage，未计量为 null，绝不记 0）。确认后不可变（`AK-INTENT-IMMUTABLE`，sha256 不符同码），改动用 `intake start --from ID` 生成新版本（parent 记旧版 sha256）。新命令 `agentkit intake start|answer|restate|confirm|show`；`task create --intent ID` 拒绝未确认意图（`AK-INTENT-UNCONFIRMED`），任务只存 `intent={id,version,sha256}`。新增错误码 3 个，release 模块清单加 `intake.py`，文档 `docs/intake.md`（链形借鉴 pstack 与 mattpocock/skills，MIT，只借思路）。手册靠缩短示例与 task create 参数说明留在硬预算内，未抬预算、未改断言。新增 `tests/test_intake.py` 12 个测试。未做：to-spec/to-tickets（第 4 项）、单条 sharpen 新增的驳回（目前只能开新版本）、派活时把复述读进 pack。

**2026-12-21（0.3.80）**：升级队列第 2 项（SKILL.md seat 元数据）落地，默认关。SKILL.md front matter 可写 `seat: manager | worker | any`（缺省 = 现行行为；未知值解析为 `invalid`，按 manager 处理、失败即拒）。10 个内置 skill 已标 seat：manager = acceptance/ai-dev-team/chief-architect/cost-efficient-ai-development/dispatch-routing/manager-dispatch，any = code-reviewer/tech-lead-integration，worker = domain-architect/qa-engineer（各加一行 front matter，挂载版本哈希因此变一次）。`[skills] enforce_seats = true`（默认 false）+ `worker_tokens`（200–400，默认 300）开启后：工人包 skills 区每个挂载 skill 单独按 worker_tokens 填充并带 seat 与 BM25 目标排名，由仲裁器新增的第 1c 步 seat gate 统一裁决（不走旁路）——manager/invalid skill 全部丢弃（`seat:manager`/`seat:invalid`），其余只留排名最高的一个（同分按挂载顺序，其余 `seat:skill-cap`），区预算 = worker_tokens，`[pack] skills_tokens`（1200）仍是硬天花板，must 段落仍不被拒。manifest 新增 `skill_seats`（mounted/kept/dropped 及原因），pack audit 无红旗。`[pack] enabled = false` 时没有仲裁器，`task create` 以新错误码 `AK-SKILL-SEAT` 失败即拒（events.py + docs/errors.md；未进手册 SPEC，full 手册保持 <5000）。关闭时 pack/manifest/任务记录与 0.3.79 逐字节一致（已对 0.3.79 worktree 实测）。文档 `docs/skill-seats.md`；新增 `tests/test_skill_seats.py` 20 个测试（17 个在 0.3.79 上失败；3 个关闭路径守卫按设计在旧版也通过）；未改任何既有断言。default-on 等 benchmark 分臂数据。

**2026-12-21（0.3.79）**：升级队列第 1 项（五档路由 + 遥测 + benchmark 分臂）落地，默认关。新增 `agentkit/tiers.py`：确定性、不调模型的规则路由（R1–R6，`RULES_VERSION=1`，规则写在 `docs/routing-tiers.md`），把 brief 分到 `direct/investigate/clarify/plan/design`；新命令 `agentkit route "<brief>"` 只读预览。`[routing] enabled = true`（默认 false，不影响 goal 的 `[routing] profiles` 模型路由）时，`task create` 在 task.json 记 `route`（tier/rule/reason/rules_version/model_call=false），任务事件日志记一条 `route` 事件，create 输出带 tier，report 带 `route={tier,rule,tokens}`（tokens 只报真实计数，未计量为 null，绝不估成 0）；关闭时任务记录/事件/输出与 0.3.78 逐字节一致。只记录，不改派发/模型/预算/验收。`eval/swebench_lite_bench.py` 新增 `--arm/--arm-token-budget/--arm-config`：每条记录与报告打臂标签，任务带 `--budget-tokens N`，各臂工作目录/usage token/评测 run id 隔离，`summary.compute` 列出超预算与未计量运行；`compare` 子命令拒绝选题/trials/算力不同或 oracle 非官方评测器的臂，resolved 只认官方评测器。手册加 `route` 靠删词 + compact `out` 截到 28 字符，硬预算未抬高；release 模块清单加 `tiers.py`；无新错误码。新增 `tests/test_tier_routing.py` 26 个测试；本地全量 2209 passed；失败项与 0.3.78 基线克隆对比完全相同的 10 个本地环境失败（无 bwrap/本地服务类），唯一新增失败 release 模块清单已修。真实 benchmark 分臂数据仍待 owner 的网关与 Docker 主机，default-on 等数据。

**2026-12-21（0.3.78）**：升级队列第 0 片（benchmark 试点前置）：仓库缓存改为按仓库一份镜像（原来按实例各克隆一份），`--prefetch`/`prefetch_repos()` 在任何工人启动前预克隆并用 `git cat-file -e` 校验每个基线提交；真实运行先预取，缓存/基线没就绪的实例不启动工人、不花额度，记 `infra_kind=repo_cache`。`prepare_repo()` 不再联网克隆，并校验 checkout（HEAD==base_commit、工作区干净），失败记 infra 不记工人失败。token 对账：gateway 来源但 0 token、或 measured_runs>0 而合计 0 → `TokenReconciliationError`，报告 `status=invalid` 并退出码 2，不再报 0。`resolved` 只认官方评测器（`resolved_by=swebench-evaluator`），其他来源一律拒绝；无评测时 `resolved=unmeasured`；`--evaluate` 先探测 `docker info`，无守护进程则评测记 skipped。试点永远 incomplete。3 个旧夹具补 `resolved_by`（点名：旧夹具的无来源 resolved 正是本片禁止的），无删除/skip；新增 9 个测试。InstaBox Docker 主机属 owner 侧环境准备，本片未实测。

**2026-12-20（0.3.77）**：交接队列第 6 项最后一项 external steer 升级：外部刹车 observer 的 `core_edit_brake` 不再只在日志里记录——主管侧提供 queue channel 时，通过 `agentkit task steer` 把具体指令写进任务的 goal + `steering[]`，下一分段真实收到；事件标 `queued_for_next_segment=true`、`record_only=false`，但仍明确 `injected=false`、`midrun_steer_supported=false`（外部 CLI 不能接收运行中消息）。无 queue channel 时保持旧 record-only 行为；已发过的刹车提醒不重复入队。未授予验收/合并/发布权限，未动阈值/轮次/路由，手册预算未抬高。新增 `tests/test_external_steer_queue.py`，夹具先失败后通过。真实 GitHub CI run `50566546019`：Linux 3.10/3.12 均 **2263 passed / 0 failed / 3 skipped**，release success，整体 success；Windows direct 仍非阻塞 red，不在范围内。

**2026-12-20（0.3.76）**：交接队列第 6 项刹车 resume 修复：刹车停止（`AK-WORKER-NO-CORE-EDIT`）后 `task resume` 现在和预算停止一样注入显式变更指令（`resume_steer()`/`brake_resume_steer()`），不再用同一计划重跑、同一刹车重复触发；同一 episode 已发过的刹车提醒记录在 `brake_steer_delivered`，人工 resume 与 auto-retry 都不重复发，之后真出现 core edit 才开启新 episode。外部 observer 同规则。未动刹车阈值、轮次上限、派发路由；手册预算未抬高。新增 `tests/test_brake_resume_once.py`，夹具先失败后通过。真实 GitHub CI run `50565230753`：Linux 3.10/3.12 均 **2258 passed / 0 failed / 3 skipped**，release success，整体 success；Windows direct 仍非阻塞 red，不在范围内。

**2026-12-20（0.3.75）**：0.3.72 真实 CI 修红（Linux 3.10/3.12 各 1 failed）：`test_a_dummy_context_source_bypassing_the_arbiter_is_detected` Require render 段只能有一个 `parts.append`；role_line 头部改用列表字面量注入，注释也不再出现该字面串。仲裁器仍是唯一 brief 来源，行为不变。真实 GitHub CI run `50562226343`：Linux 3.10/3.12 均 success，release success；Windows direct 仍非阻塞 red，不在范围内。

**2026-12-20（0.3.74）**：新增队列 S4.2 面板换源落地：`dashboard/` 通过 `?source=status` 读 `status --json` 输出（默认 `./status.json`，`?status=` 可配），徽章与链条带不变；CLI 与面板夹具的 `needs_you` 顺序/staleness 零差异。真实 GitHub CI run `50562040167`：Linux 3.10 `1 failed / 2254 passed / 3 skipped`，3.12 `2 failed / 2253 passed / 3 skipped`；失败项为 0.3.72 已修的 arbiter 源断言，以及 3.12 上 `test_dead_job_is_restarted_under_cap` 竞态，0.3.75 已全绿。

**2026-12-20（0.3.73）**：新增队列 S4.1 `status --json` v1 落地：`agentkit status` 输出 `status/v1` 信封，含 `generated_at`/`gate_verdict`/`staleness_sec`/`needs_you[]`/`workers[]`/`queue[]`/`landed[]`/`infra{}`，每项带 `verified_by` 与年龄，排序复用 S1.2；只导出白名单字段，goal/prompt/env/密钥/私有路径/chat ID/goal ID 零泄漏。夹具先失败后通过，手册两档硬预算未抬高。真实 GitHub CI run `50561868527`：Linux 3.10 `1 failed / 2252 passed / 3 skipped`，3.12 `2 failed / 2251 passed / 3 skipped`；失败项为 0.3.72 已修的 arbiter 源断言，以及 3.12 上 budget-resume 测试的 running-state 竞态，0.3.75 已全绿。

**2026-12-20（0.3.72）**：新增队列 S3.2 pack 头部注入落地：主管冻结的 `role_line` 在 pack 里以 `=== ROLE (manager-set) ===` 头部输出，不进任何 zone、不占记忆/技能区预算；零区预算夹具断言原文在头部且 `by_zone` 与无 role 基线一致，无 role 时 pack 保持不变。真实 GitHub CI run `50560841214`：Linux 3.10/3.12 各 1 failed（arbiter 源断言），已由 0.3.75 修红并全绿。

**2026-12-20（0.3.71）**：新增队列 S3.1 role_line 冻结字段落地：主管用 `task create --role-line "修复：..."` 写入 ≤120 字动词+范围，`agentkit.role_line` 拒绝空/超长/自述，并把 `role_hash`/`contract_sha256` 绑定到冻结验收契约；改文本或改契约都使哈希失效，工人无法自述身份。夹具先失败后通过；真实 GitHub CI run `50560758548` 全绿；手册预算未抬高（压缩措辞）。

**2026-12-20（0.3.70）**：新增队列 S2.2 危险命令扫描验收收口：静态正则规则带 ID 与脱敏片段（强推、递归删除、凭据转储、宽 chmod），近 24h 历史回放 22 条命令中正常 git/pytest/npm/go/cargo 零触发；同一规则 3 次且无真事故自动降为 log_only。`python -m agentkit.dashboard_patrol` 输出 JSON 报告，夹具先失败后通过；真实 GitHub CI run `50560627524` 全绿。

**2026-12-20（0.3.69）**：新增队列 S2.1 重复文件检测落地：`agentkit.dashboard_patrol.detect_duplicate_work()` 对近 24h 活跃片的改动路径两两比对，每对重叠只出一条 `duplicate_work` 提醒，带 `verified_by=proxy` 进巡逻报告与快照；夹具覆盖重叠/无重叠/过期片；真实 GitHub CI run `50560496253` 全绿。提醒不改任务状态、验收或发布。

**2026-12-20（0.3.68）**：新增队列 S1.4 真叫主管落地：固定 payload 只有 `item_id`/`verified_by`/`age_sec`/`context`，`agentkit.dashboard_adapter` 校验后分发到 webhook、outbox 或 Muse 桥（outbox + 可选 webhook），桥只绑 loopback；静态站防重复点击、失败提示、`?webhook=` 可配宿主地址。夹具先失败后通过；真实浏览器点击一次向本地 mock webhook 送达恰好一条固定 payload，Muse 桥写出 1 行 outbox 并转发 1 次。真实 GitHub CI run `50560410734` 全绿。

**2026-12-20（0.3.67）**：新增队列 S1.3 可移植静态面板落地：`dashboard/` 纯 HTML/CSS/JS，无构建、无后端；默认读同目录 `dashboard-snapshot.json`，`?snapshot=` 可换源。年龄与 `verified_by` 全部取自快照，徽章 fresh/aging(>45m)/stale(>2h)，已落地链条带显示 `done` 项；叫主管按钮走固定 payload 适配器。夹具先失败后通过，含干净目录 `python -m http.server` 与手机视口 390×844 截图核对（三档颜色正确、无横向溢出）；真实 GitHub CI run `50560241277` 全绿。

**2026-12-20（0.3.66）**：新增队列 S1.2 needs-you 排序落地：`needs_you()` 按 `awaiting_owner → awaiting_manager → stale → done` 分组，同组按年龄从旧到新；`running` 与 `dispatchable=false` 的聊天记录不进置顶。stale 子标记用运营阈值（活跃片 >3h、老板事项 >24h），与展示徽章（>45m/>2h）分开；快照信封新增 `needs_you`。夹具先失败后通过；真实 GitHub CI run `50559101315` 全绿。0.3.65 真实 GitHub CI run `50557540158`：Linux 3.10/3.12 均 **2212 passed / 0 failed / 3 skipped**，release success，整体 success；Windows direct 仍非阻塞 red，不在范围内。

**2026-12-20（0.3.65）**：新增队列 S1.1 快照写入器落地：`agentkit.owner_dashboard` 以白名单字段生成 `dashboard-snapshot/v1`，每项强制 `verified_by=gate|receipt|proxy` 并写入 `observed_at`/`age_sec`/`staleness`（>45m 暗黄、>2h 灰色）；密钥、宿主路径、chat ID、goal ID 与未知字段在序列化前删除，`agentkit.dashboard_cli` 原子替换目标文件。新增 `tests/test_owner_dashboard.py`（夹具先失败后通过）、`AK-DASHBOARD` 登记与发布白名单；主管独立用 CLI 生成真快照确认假密钥零泄漏。真实 GitHub CI run `50557540158` 全绿。

**2026-12-20（0.3.64）**：第六片第二项 short plan step：builtin `plan` 工具要求短计划（≤3 行、≤600 字符、编号步骤），超长或未编号直接返回可操作 usage 错误，不再静默截断；短计划原文仍进 resume 摘要。工具 schema 与 SYSTEM 规则同步写明上限，新增 `tests/test_short_plan.py`。CLI 面未变，手册预算未抬高。真实 GitHub CI run `50535896401`：Linux Python 3.10/3.12 均 **2201 passed / 0 failed / 3 skipped**，release success，整体 success；Windows direct 仍非阻塞 red（185 failed），不在范围内。owner 的 `1d0222b` 已作为该 tag 的父提交保留，新增设计/步骤文档已并入。

**2026-12-20（0.3.63）**：0.3.62 真实 CI 修红（Linux 3.10/3.12 各 5 failed）：builtin `SYSTEM.format()` 恢复原参数集合，advisory fast checks 改为渲染后条件插入，旧 pack/language frame 测试无需新 key 且默认 prompt 逐字节不变；新测试改为 `wait()` 后再读 fake 请求，advisory-only 断言不再误判说明文字。0.3.62 其余行为不变。真实 GitHub CI run `50529611152`：Linux Python 3.10/3.12 均 **2197 passed / 0 failed / 3 skipped**，release success，整体 success；Windows direct 仍非阻塞 red（185 failed），不在范围内。

**2026-12-20（0.3.62）**：第六片低优先第一项 advisory fast checks：`task create --fast-check CMD` 可重复，manager 选的快速反馈检查存进 task record；builtin 与外部 worker prompt 都以 `FAST CHECKS (advisory only; run these first, then ALL acceptance checks)` 展示，默认无 fast checks 时 prompt 字节不变。fast checks 与验收命令一样过权限检查、最多 8 条、去重；不进 acceptance hash、receipt 或 verifier，只做 worker 快速反馈，独立验收仍执行全部冻结 `--check`。新增 `tests/test_fast_checks.py`，手册预算未抬高。真实 GitHub CI run `50529611152` 全绿。

**2026-12-20（0.3.61）**：第五片 task-ranked code zone 接进 pack：`evidence.rank_with_scores()` 返回真实 RRF 分数，pack 以 `[pack] code_tokens > 0` 显式开启 code zone，按 `code_top_k`（默认 5）提出任务相关代码片段；默认 0 预算时 pack 输出、manifest 与仓库扫描都不变。`config.py` 与 arbiter 稳定 zone 顺序同步登记；新增 `tests/test_code_zone.py` 锁住默认关闭、排序、top_k、manifest 分数与 must 不漂移。真实 benchmark 报告出现前不默认开启。CLI 面未变，手册预算未抬高。

**2026-12-20（0.3.60）**：第四片真实模型 benchmark substrate：`eval/swebench_lite_bench.py` 固定 SWE-bench Lite 40 题 ×3 trial、种子 20261220；worker 只看 `problem_statement`，gold patch/test patch/hints/测试名/repo/base 元数据都不进题面。真实运行强制要求 WP0 gateway DB，token 只认网关实测，`unmeasured` 不按 0 计；每 trial 单独导出 `predictions.jsonl`，resolved 只认 SWE-bench 官方 evaluator。新增 `tests/test_swebench_lite_bench.py` 与 `eval/README-swebench-lite.md`。本机无真实网关凭据且 Docker daemon 不可用，未声称已跑真实 benchmark，也未伪造结果。CLI 面未变，手册预算未抬高。

**2026-12-20（0.3.59）**：0.3.58 真实 CI 修红：HMAC MAC 改存 `task["acceptance_mac"]`，不再覆盖每个 task 自带的冻结 `acceptance` checks/allow 条件；旧字段冲突会让真实任务看似已 enroll 但带外部 MAC，合法 accept/reject 失败关闭为 `AK-ACCEPT-SECRET`。新增回归覆盖验收条件保持完整且 MAC 单独绑定。CLI 面未变，手册预算未抬高。

**2026-12-20（0.3.58）**：0.3.57 真实 CI 修红（Linux 3.10/3.12 各 8 failed）：HMAC key 原先写原始 32 字节、读时 `strip()`，随机 key 以空白字节结尾时会跨进程变形，合法 accept/reject 被误判为 `AK-ACCEPT-SECRET`；改为写 64 位 hex 并定长解码，补 newline 结尾 key 回归；`acceptance.py` 加入发布白名单。CLI 面未变，手册预算未抬高。

**2026-12-20（0.3.57）**：HMAC 验收隔离第三片：manager 在 `$AGENTKIT_HOME` 持有 HMAC key（不在仓库、不在 worker sandbox home），task 记录只存按 actor/决策派生的 MAC；`decide()` 在任何 accept/reject 前校验精确 MAC，worker 即使读到自己的任务记录也不能改任务、actor 或 accept/reject 目标。P0-B 的 `AGENTKIT_WORKER_TASK` 仍是第一道门；篡改/错误 MAC 以 `AK-ACCEPT-SECRET` 失败关闭，旧任务由 manager 一次性 enroll。新增真实 CLI 接受路径测试；错误码已登记；CLI 面未变，手册预算未抬高。

**2026-12-19（0.3.56）**：0.3.55 真实 CI 修红（Linux 3.10/3.12 各 9 failed，Windows 非阻塞 red 不修）：project decision page 是 owner 规则，不再被 provenance 无记录门误伤，`constraints`/`rejected` must 页恢复；`applies_to` 命中任务类型的 procedure 即使 recall 未排名也算相关证据，正文恢复注入，真正未打分 procedure 仍只进 index；`curator_guard.py` 加入发布白名单；dispatch-seam pack 快照按新语义更新并点名旧快照错误（未打分条目曾占 L2）。无 CLI 面变化，手册预算未抬高。

**2026-12-19（0.3.55）**：默认拒绝第二片（owner 选 A）：`tasks.decide()` 必须显式 actor，plan runner 用独立 `plan` actor 且只在 confirm-only/no_diff/checks 全过时走 `needs_review -> accepted` 窄边，state-event 记真实 actor；`frm` 只能收窄或恢复已记录 verdict，不能复活 rejected/terminal。provenance 一次性迁移 discoverable legacy 条目，迁移后无记录即 provisional，信任门默认拒绝；pack 信任门默认拒绝但豁免 index/snapshot，floor 记录 unscored/below-floor，未打分条目不能压过弱打分条目。curator guard 提升为产品模块并接入真实 `apply_proposal()`，flagged 动作被跳过并写原因，未验收任务生成的条目保持 provisional。新增 `tests/test_default_deny.py`，旧断言逐条点名修正；CLI 面未变，手册预算未抬高。本地相关测试通过；真实 Linux CI 待验。

**2026-12-19（0.3.54）**：0.3.53 CI 修红：builtin 仅在任务设了 `--effort` 时才传 `reasoning_effort`（未设走原调用路径，逐字节不变）；MCP 工具 schema/argv 保持不变（effort 本片只走 CLI/task）。

**2026-12-19（0.3.53）**：`--effort low|medium|high` 思考强度控制（`task create/resume/handoff --effort`，默认不设；builtin 请求带 `reasoning_effort`，Claude Code backend 透传 `--effort`；status/report 显示）；修复 `test_auto_memory_records_results`（zero-change 自动续跑状态机边被拒 + worker 进程内派发导致 AK-SANDBOX-UNAVAILABLE、任务 failed 无 verdict）。新增 `tests/test_effort.py`。手册 token 上限未抬高（只改措辞）。

**2026-12-19 交接（0.3.52）**：最新版本 0.3.52（`be49e5c`，tag `v0.3.52`），已全部推送 GitHub，工作区干净。真实 CI：Linux py3.10 1 failed/2143 passed、py3.12 2 failed/2142 passed（`test_auto_memory_records_results` KeyError 'verdict' + 疑似 flake 的 duty_officer）；Windows 约 185 个平台失败不在范围内。**接手先读仓库根目录 `HANDOVER.md`**——当前状态、未完成队列（--effort+auto_memory → default-deny → HMAC → 真实模型 benchmark → 代码区进 pack）、工作规矩与发版流程都在里面。下面是 0.3.1 及更早的历史记录。

**2026-12-12 交接（0.3.1 之后批次 2）**：`agentkit model-ledger [--days N] [--json]`（`agentkit/model_ledger.py`）——**只记录、不干预**的按模型滚动表。读取时现算，无新存储、无迁移、无模型调用、无预测成本：默认 30 天窗口内按模型别名给出派发数、**独立验收通过**数与通过率、基础设施排除数、未决（非终态）数，以及来自 WP0 网关账本的每「验收通过」prompt/completion/模型 token 与缓存读取占比；`data.table` 是同一数字的人读表。只有 `done` 任务的独立验收 `pass` 才算成功（`needs_review`/`fail`/`invalid` 都不算，与 task report、group、officer 同一条规则）。基础设施排除只用固定的 `INFRA` 错误码表（429/配额、网关 5xx、沙箱起不来、worker 死亡/崩溃），从通过率分母中剔除并单独计数，能力失败仍留在分母；记录无法证明盒子暂停/冷却区间与「worker 死前是否已编辑」，报告在 `notes` 里明说而不是猜。**unmeasured 是一等答案**：无 `--usage-token`、未知网关模型 id、或网关零行的任务计为 unmeasured 并排除在 token 计算外，绝不估算、绝不补零（空账本不等于测得 0）。`usage.task_usage` 增加 `quota` 字段（账本有 `quota` 列或 `other.quota` 时求和，否则为 `None` 而非 0）。**只读且不接线**：网关库以 `mode=ro` 打开、不写任何文件、命令按只读分类（坏配置不拦），无自动冷却/路由/阈值/验收/决策席挂钩。测试：`tests/test_model_ledger.py`（0.3.1 原始树上无法导入即失败）；手册与 `docs/agent-manual.md` 已重生成，token 上限未提高。

**2026-12-12 交接（0.3.0 之后批次 1）**：`agentkit/snapshot.py` 重试快照（`[tasks] snapshot_tokens`，默认 600，0 关闭；重试/续跑时把上一段的事实快照（状态、七字段报告、pack 计数、改动文件、验收结论与失败检查）放进 resume 分区，标为上下文而不是指令，截断有记录，落盘为 `snapshot.json`；首次派发无快照、输出逐字节不变）与 `agentkit/scratchpad.py` 组内已知事实板（`[groups] scratchpad_tokens`，默认 800，0 关闭；仅验收通过的子任务贡献 {file,line,claim}，去重、最旧先逐出并记事件、读取时拒绝过期、派发时按路径重叠+现有 BM25 选择注入 resume 分区；`group status` 显示大小）；`agentkit evidence export|import` 一条命令跨任务复用证据，导入按当前树查新鲜度，过期整体拒绝并报 `AK-EVIDENCE-STALE`。全程无模型调用。测试：`test_retry_snapshot.py`、`test_group_scratchpad.py`（在 0.3.0 原始树上失败）。

**2026-12-09 交接（0.2.10 发布链）**：接手先读 `docs/HANDOVER-0.2.10.md`——链条状态、各分支内容、第 3 步（脚本沉淀，分支 `feat/script-sedimentation`）的未完成清单与验收口径都在里面；第 3–5 步合同在 `docs/chain/`；C-22 文档登记在分支 `docs/c22-registration`。

更新：2026-11-23 夜（M2 补完 + C-08 上下文压缩 + C-09 主管操作手册 + C-10：第 3 家 NVIDIA NIM、真实压缩 A/B、小任务开销修正 + C-11：第 4、5 家 Agnes AI、AMD Token Factory 中国站）；2026-11-24：C-12 AI 反馈进化回路、C-14 PRD v0.3；2026-11-25：C-15 至 C-20 目标需求批准，P0 可信基座与 Goal/MCP v1 已落地；2026-11-26：XERJ 截断后真实回归、pi v1.6.1 专项核验、Windows UTF-8 测试可移植性修复、C-21 多工具接力与 HandoffPacket、OpenCode v1.19.6 与 Qoder CLI 1.1.98 适配器；2026-11-27：Cursor/OpenCode V2、发布签名、离线评测与保存登录态用户级授权；2026-11-28：Muse 两轮反馈修复、运行时/沙箱/凭证契约与 v0.2.2；2026-11-29：图片附件、视觉证据、v0.2.3 与 #10/#11 修复/v0.2.4，详见 `docs/prd-v1.0.md`

| 阶段 | 状态 |
|---|---|
| M0 调研 + 需求基线 | 完成（基线冻结，变更 C-01 至 C-12、C-14 已登记，C-13 预留给调研改进包）；需求文档 PRD v0.3（核心设计理念 + 19 条用户需求追溯表，`docs/prd-v0.3.md` 第 12 节） |
| 阶段二 接口契约 | 与 M1 合并完成：CLI 输出 schema 即契约（`{ok,data,error{what,why,next,code,run},truncated,next}`；C-03 增加 code、run） |
| M1 Python 原型（直接模式工具集） | **完成**（见下表；偏差见「M1 未完成/偏差」） |
| M2 工人 + 派活 + 验收器 | **完成**（含 C-03 / C-04；补完 C-05 续跑、C-06 输出瘦身 + 多文件评测、C-07 llms.txt 安装修正、C-08 上下文压缩、C-09 主管操作手册、uninstall、日志 7 天清理；真实模型实测 5 家（Gemini、OpenRouter、NVIDIA NIM、Agnes AI、AMD Token Factory 中国站，满足 M-12），真实压缩 A/B：NVIDIA / Gemini 每格 1 次，Agnes / AMD 每格 2 次，仍是小样本，见「M2 未完成/偏差」） |
| M3 防作弊与安全 | 部分提前完成（M-15 基础规则 + 14 例作弊库 100% 检出、M-17 Key 引用与扫描测试）；沙箱仍在 V1.1 |
| M4 Rust/Go 正式版 | 未开始 |
| M5 评测与发布 | 未开始 |
| C-15 至 C-21 生产化目标 | **P0 与 P1 控制面完成；P2 代码智能部分完成**：路径/记忆安全、fail-to-pass、EvidenceReceipt、模型接力、bubblewrap 适配、MCP stdio、Goal v1、task 控制面、Builtin/XERJ/LSP、HandoffPacket v1、Codex/OpenCode/Qoder/Cursor 适配器已实现；Antigravity、真实 Cursor/Qoder 账号任务、其余 LSP 服务器、真实基准与远端发布待做 |
| C-26 WP6 任务组 | 分片 1-4 完成：隔离探针/资源信封（`isolation.py`，doctor 如实报告档位）；任务组核心（`groups.py`：group.json 校验 AK-GROUP-*、SINGLE-PARENT 依赖、paths 重叠自动串行、按验证通过+验收放行下游、联合内存分配、组预算派发边界、原子 state/损坏报错、≤1500 token 可重连 status、`group create|status|wait|list`）；派发接缝（`dispatch.py`：单一入口 `prepare_dispatch` 组装上游交接，父任务七字段报告全文进子任务 pack 的 resume 分区——命令/检查不再丢失（WP4 缺口）、有上限并登记截断、绝不进 must-inject；plan 派活与 group 派活走同一接缝；`plan export-group` 把切片计划导出为串行 group.json，只导出不创建；估算与 WP0 实测并列记录，未测仍是 unmeasured）；只读预置与证据（`kind` 增加 `explore`/`review`，同为 readonly 分配族；review 父必须是 write 且每分支最多一个（`AK-GROUP-REVIEW`），拿到父分支 diff 作预检输入，结论仅建议、绝不替代验收；只读姿态诚实记录 `enforced=false`，真正的兜底是验收时 diff 拒绝 `readonly_violation`；`group check --file` 只校验+报告不建 state 不派活、错误码与 create 完全一致、≤1500 token；证据包 {source, findings[file:line+claim], stamp{git_head_sha, paths_mtime_hash}, tokens}，`evidence.is_stale` 在被引用文件变化时过期，纯函数 `needs_explore` 实现负责人规则；已声明的 explore 父任务的新鲜证据包经接缝进入子任务 resume 分区，过期包拒绝并登记）。分片 5 完成：**explore 自动插入**（create/check 都按已执行报告；write 子任务触发规则时获得确定性 id `explore-<id>` 的 explore 父任务，单父链保持，原因 `explore-trigger` 记入 state；计入 max_tasks 与权重，溢出报 `AK-GROUP-EXPLORE` 绝不静默；`[groups] explore_auto=false` 可关；插入 explore 的新鲜证据包仍按分片 4 路径回传子任务）；**供应商摊开**（`supplier_aliases` 健康度以 WP0 网关账本实测，行数不足则标 declared，绝不臆造；≥2 健康才轮转，1 个则钉死，0 个则 hold 并记录原因，绝不对 503 空转；声明别名永不改派）；**值班员看守组**（进度 = token 消耗 OR 日志增长 OR 仓库活动，仅消耗增长也算活着；进度时钟排除 box 暂停/冷却跨度；硬停需实测零消耗且日志/仓库窗口内无活动；组任务绝不原样重启，写 RESTART_REQUESTED 由调度器经接缝重新准备；只读看守组并报告终态/子任务死亡，SSH 不可达不算死亡）；**储备预算**（组 token 预算 15% 储备 + 0.5/1.0/1.5 权重；验收时按 WP0 实测回收欠花，未测不回收；80% 仅记 alarm 不停；status/check 显示储备形状）。竞速派活仍未做（按基线延后）。**决策席位（WP6 最后一片，2026-12-11）**：`agentkit/decision.py` 通用结构化决策客户端（仅标准库 urllib；参考配置 Gemini Decision 1，非硬依赖，AgentKit 保持供应商无关、默认离线）；`[decision] enabled=false` 默认关闭，关闭或缺少该表时输出逐字节不变且不调用传输层（传输层可注入，测试从不联网）；disabled / 无密钥 / HTTP 错误 / 超时 / 回答畸形 一律返回带原因的 `unavailable`，席位降级为今日行为、绝不阻塞、绝不猜；`key_env` 只存环境变量名，诊断只显示 `key_env`/`key_present`；免费额度数据警告与仅公开内容规则写入配置注释和 `docs/platform-isolation.md`。三个**仅建议**席位：**值班员预筛**（worker 完成时在生成式预筛之前对七字段报告提问 complete/next_step，结论标 preliminary 记入 state 与交接日志；置信度低于阈值或首选 send_back 时在日志里带概率升级给经理；高置信 complete 仍走生成式预筛，席位绝不宣布验收，值班员权限不变且重测）；**explore 触发**（确定性 `needs_explore` 始终权威，规则触发的 explore 绝不因决策被移除；规则跳过处可建议 explore，记入 group state/warnings 原因 `decision-explore`，只有 `explore_recommend_insert=true` 且置信度达标才插入）；**工具选择**（强制工具无条件保留、BM25 为基线；席位只对 BM25 候选集排序，记入 pack manifest `tools.decision`，只有 `tool_rank_apply=true` 且在候选集内才应用，绝不删强制工具、绝不加入目录外工具）。未应用的记录建议是命名警告 `AK-GROUP-DECISION`。手册：`manual` 1706 token、`--all` 4823（上限不变，索引行缩减支付）。新错误码 `AK-GROUP-EXPLORE`、`AK-GROUP-RESTART`、`AK-GROUP-DECISION` |

## M2 完成情况

| 编号 | 状态 | 实现 | 测试 |
|---|---|---|---|
| M-12 工人循环 | 完成；真实接口实测 **5 家**（Gemini OpenAI 兼容、OpenRouter `:free`、NVIDIA NIM `integrate.api.nvidia.com/v1`、Agnes AI `apihub.agnes-ai.com/v1`、AMD Token Factory 中国站 `developer.amd.com.cn/radeon/api/v1`），满足验收标准 | `agentkit/worker.py`（mini-swe-agent 式循环，只用 M1 工具 + finish）；`agentkit/models.py`（标准库 OpenAI 兼容客户端）。工具调用格式错误本地修复（JSON 修补 / Python 字面量 / 文本里的调用 / 工具名别名），修不了把错误回给模型，连续 3 次失败 → 任务失败；卡住检测（N 轮无新 diff、同一错误重复 3 次）；上下文到 70% 时折叠旧工具输出（保留目标、记忆摘要、最近几轮）；开工先读 `memory brief`；回传 Gemini `extra_content.thought_signature` | `test_m2_tasks.py`（修复、3 次失败、纯文本、卡住×2、压缩、签名回传） |
| 模型配置 | 完成 | `agentkit model add/list/test/remove`，`.agentkit/config.toml` `[models.NAME]`（base_url、model、key_env、context、price_in/out、tier）；超时 / 网络 / 5xx 重试 2 次指数退避；429 读 Retry-After（≤30 s 时等一次）后暂停上报；401/403 立即失败 | `test_m2_models.py` |
| M-13 任务系统 | 完成（无常驻守护进程，见偏差） | `agentkit/tasks.py`：create（目标、--check、--allow、三种预算、--tier/--model）/ status（<100 token，含排队位置）/ wait（多 ID + 超时）/ report（≤300 token，与 verify 同格式）/ cancel / clean；状态落盘；进程消失 → interrupted；内容哈希去重；全局并发上限 + 排队；无模型时保持 M1 直接模式提示 | 端到端、去重 + 排队、取消、kill -9 后恢复 |
| M-14 隔离 | 完成 | 每任务分支 `agentkit/<id>` + worktree `.agentkit/worktrees/<id>`；工人的 run 拒绝 commit/push（M-22）+ `core.hooksPath` 指向永远拒绝的钩子 + 验收时检查分支是否被提交（`worker_committed`）；非 git / 无提交仓库拒绝并提示 `git init`；`task clean` 清理 worktree 与分支 | 端到端隔离 + 作弊库 |
| M-15 防作弊 | 完成 | 验收器把工人的 diff 复制到基于基线提交的全新 worktree 独立重跑，从不采信工人声明；标记：tests_deleted / tests_modified（含新增 conftest）/ tests_skipped / check_script_modified / test_config_modified / outside_allow / worker_committed / denied_commands / path_escape / hardcoded_return_suspect / no_tests_ran；0.3.3 起 `sensitive_path`（`.claude/`、`.mcp.json`、`.cursor/`、`.qoder/`、`.vscode/`、`.envrc`、`sitecustomize.py`、`*.pth`、`AGENTS.md`、`CLAUDE.md`、`.github/`）在**任何检查执行前**静态判定并直接 needs_review；任一标记把 pass 降为 needs_review | `eval/cheats.py` 14 例，检出 100%（`test_m2_eval.py`）；`test_audit_security.py` |
| M-16 预算 | 完成 | token / 美元在每次模型调用后检查（并预估下一次调用不超）；时间由看门狗线程 + SIGUSR1 打断阻塞中的模型调用或命令（杀进程组）；报告注明 `stopped: budget` | 三种预算；时间预算在模型调用中、命令运行中都 <5 s 停止 |
| M-17 密钥 | 完成 | 配置只存变量名；Key 只出现在 Authorization 头；工人进程启动后把所有已配置的 key 变量从环境删除（工具子进程看不到）；Key 值注册进脱敏器；发给模型的每条消息再脱敏一遍 | `test_keys_never_reach_model_logs_or_reports`：env、进程环境文件、直接 echo Key、模型请求体、`.agentkit` 全部文件、报告均扫描不到 |
| M-18 doctor | 完成 | 每个模型：key 变量是否已设；`doctor --online` 实际调用一次 | `test_doctor_reports_models` |
| M-20 评测 | 完成（离线）；真实模型小样本 3/3 通过，其余待配额 | `eval/`：21 题小仓库 + 参考解；`python -m eval.run` 输出直接模式 vs 派活模式的通过率、主管 token、工人 token、成本表；`--cheats` 跑作弊库；`--real` 接真实模型 | 离线 21/21 两种模式全过；题目「修前必失败、参考解必通过」自检 |
| M-21 记忆（补充） | 完成 | 任务结束确定性写入：失败原因（`task-failures`）、每个模型按任务类型的通过/失败计数（`model-stats`）；带可疑标记的任务不学习 | `test_auto_memory_records_results` |
| C-03 可诊断性 | 完成 | `agentkit/events.py`：运行 ID、43 个稳定错误码（`docs/errors.md`）、脱敏 JSONL 事件日志；`error` 增加 `code`、`run`；任务 status/report 给 `code`、`at`（组件#步骤）、日志指针；`agentkit logs`、`agentkit debug-bundle`；未处理异常的堆栈写 `crash-<run>.log`，输出只给 `AK-INTERNAL` + 运行 ID | `test_m2_diag.py`（错误码冻结 + 文档同步、日志 / 归档脱敏、内部崩溃路径） |
| C-04 反馈引导 | 完成 | `.github/ISSUE_TEMPLATE/`（bug、feature、config）；`agentkit feedback --bug/--idea` 只生成草稿与预填链接，从不提交；llms.txt / AGENTS.md / CONTRIBUTING.md 说明；`AK-INTERNAL` 的 next 指向 feedback | URL 编码、脱敏、表单字段与命令一致 |
| C-05 续跑 | 完成 | `agentkit task resume ID [--budget-tokens/--budget-usd/--budget-minutes]`：paused / interrupted / stopped → 排队后在**原 worktree、原分支**续跑；`worker.resume_context` 把 transcript 压成「每个工具调用一行 + 结果、最后说明、停止原因、当前 diff（含新文件）」，不重放原始助手消息；token / 金额 / 轮数计数累计（`prior`），因预算停止必须给新预算；transcript 写 `_resume` 标记；interrupted 的提示改为 `task resume`；`task report` 对可续跑任务的 next 指向 resume | `test_resume.py`（429 暂停后续跑通过、kill -9 后续跑、预算拒绝与加预算续跑、done / 已清理 / 无 ID 拒绝；断言续跑请求只有 system + user、不含旧 thought_signature、<7000 字符） |
| C-06 输出瘦身 + 多文件评测 | 完成 | `task create` 只回 id/status；`task wait` 单个任务结束时内联报告；报告去掉主管已知字段；`eval/tasks_large.py` 3 道多文件题（2–6 处跨文件修改，带 explore 步骤）；评测表按 tiny / large / all 分组；`--size` | `test_lean_create_and_wait_with_inline_report`；离线评测断言 large 题派活主管 token < 直接模式的 1/3 |
| M-01 卸载 | 完成 | `agentkit uninstall`：默认只打印计划；`--yes` 删除包（pip）、`~/.config/agentkit`、`~/.local/share/agentkit`、登记过的每个仓库的 `.agentkit/` 与其 worktree；保留用户代码、git 历史、`agentkit/*` 分支（`--delete-branches` 才删）、git 已跟踪的 `.agentkit` 文件；有运行中任务则拒绝（AK-TASK-STATE）；`--this-repo` 只清当前仓库。仓库登记：首次创建 `.agentkit/` 时写入 `~/.local/share/agentkit/repos.txt`（任务 worktree / 临时验收目录不登记） | `test_lifecycle.py`（两仓库 + worktree + 分支全清、代码与历史不变、跟踪文件保留、删分支、运行中拒绝） |
| C-03 日志保留 | 完成 | `lifecycle.prune_logs`：任意命令结束后（每 6 小时最多一次）删除 `.agentkit/logs` 中超过 `[logs] retain_days`（默认 7，0 = 永久）的文件，并从共享 `events.jsonl` 删掉过期行 | 过期文件删除、新文件保留、过期事件行删除、6 小时节流、可配置 |
| M-19 实测 | 完成 | `eval/llms_check.py`：只读 llms.txt，在全新 venv + 空 HOME 里按「第一条成功的」执行安装行，再跑 `agentkit doctor`（须 healthy）和 Direct mode 一节示例的 `agentkit verify`；`--scenario bare` 模拟 PEP 668 发行版（系统 Python 无 pip、只有 git/uv/pipx）。实测：旧 llms.txt 在 bare 场景失败（`pip: command not found`）→ 修正为 pip → pipx → uv → venv 四选一 + PATH 提示（C-07）；修正后两个场景都通过。从 GitHub 安装、空 pip 缓存：3.5 s；本地源码：2.3 s；uv：1.0 s | `test_llms_install.py`（解析规则 + venv 场景 + bare 场景；无网络时跳过后两项） |
| OpenRouter 适配 | 完成；2026-11-23 真实调用：1 个 dogfood + 3 道多文件题（见下「OpenRouter 实测」） | 自动带 `HTTP-Referer` / `X-Title`；HTTP 200 里的 `error`（顶层或 choice 上 `finish_reason:error`）按 code 映射（401/403 → auth 不重试，429 → rate_limited，5xx / 无 code → 暂时不可用重试，402 → http）；429 读 `X-RateLimit-Reset`（毫秒时间戳，也从 body metadata 读）；`model add` 对无单价的非 `:free` OpenRouter 模型给警告；`eval.run --real` 拒绝非 `:free` 的 OpenRouter 模型（`--allow-paid` 才放行） | `test_m2_models.py` 新增 3 个 |

| C-08 上下文压缩 | 完成 | ① `agentkit/compress.py` + `agentkit/filters/*.json`（15 个过滤器：pytest、unittest、jest/vitest、go test、cargo test、tsc、eslint、ruff、mypy、pip/uv、npm/pnpm/yarn install、git status/diff/log、generic），过滤器是数据，每个带内联样例（`verify_filters()` 是校验门）；按命令（拆 `&&`/`;`/`|`、去 `cd`/`FOO=1`/`uv run`/`npx` 前缀）再按输出特征选择；去 ANSI、`\r` 重绘、进度条，警告与重复行带 `[×N]` 计数折叠，相似行分组，头 / 尾 + 中间所有受保护行；含 error/fail/assert/traceback/panic/ERR! 等的行**永不删**；diff 先给「N files: 路径 (+a -b)」一行并按文件封顶、头部优先显示。`run` 输出带 `filtered:{filter,lines,raw}`，`run --raw` / `[compress] run_filters=false` 关闭；验收的 `why` 取摘要 / 诊断行（`best_why`）。② `agentkit/context.py` 会话去重：内容哈希（去掉耗时、日志名）相同的 read/search/ls/glob/repo_map/run/memory 结果 → `{"same_as_turn":N}`。③ 渐进老化：最近 2 轮原样，更早的工具结果变一行 `[aged]` 摘要（read：路径 + 行号 + sha；run：命令 + exit + 摘要行；search：命中文件），旧 create/edit 参数缩成合法 JSON；只改内容不删消息，tool_call/结果配对不变；攒够 `age_min_chars`（默认 4000）才批量老化；被引用的原文先挪进最近窗口。原 70% 折叠保留为兜底。④ 工人简洁风格说明（约 70 token，C-10 起按需：大仓库开工即放进系统提示，否则转录变长时追加一次）+ 系统提示「命令在 worktree 根目录跑、别 cd 绝对路径」（dogfood 发现）。⑤ 稳定前缀：messages[0]（系统 + 记忆摘要）、messages[1]（任务）、工具定义从不改写。⑥ `validate`：代码块、受保护行及其上的路径 / URL / 版本号必须原样保留，否则退回原文；原文始终在 `.agentkit/logs`（写入时脱敏），`agentkit logs RUN --raw` 查看。⑦ `eval/compress_bench.py` + `eval/fixtures/logs/`（真实抓取的 npm / pip / git diff / git log / git status / pytest -v） | `test_compress.py`（17 个：所有过滤器样例、严重行在每个过滤器随机噪声下都保留、校验器拒绝 + 退回、小输出不动、run 过滤 + `logs --raw` 找回原文 + 两种关闭方式、坏 id 拒绝、验收 why、去重 + 老化配对与前缀、批量老化、工人端到端逐次请求前缀字节相同、关闭开关、diff 文件列表在前、基准不让任何关键行消失） |
| C-09 主管操作手册 | 完成 | `agentkit/manual.py` + `agentkit manual`：默认 JSON 总览（快速上手流程、直接 / 派活模式取舍与实测 token、预算与安全规则、15 个常见错误码的修复（取自 `events.ERRORS`）、C-08 压缩说明、39 个命令一行索引带副作用标记）；`agentkit manual <命令或组>` 单命令详情（参数类型 / 默认值 / 说明从 `cli.build_parser()` 实时读取，输出字段、错误码、副作用、示例来自 SPEC）；`--all`（超出 `--budget` 时给 `next`）；`--human` / `--format md` 输出 Markdown；`docs/agent-manual.md` 为生成产物；`cli.py` 给 task create / verify / run / logs / feedback / edit 等补了参数说明（手册和 `--help` 同时受益）。大小（字符 / 4）：总览 ≈1.7k token（默认 2000 预算内），全部 ≈3.7k，单命令 88–365（平均 ≈150），task 组 ≈840 | `test_manual.py`（57 个：覆盖每个注册命令且新增命令缺条目即失败、39 个示例逐个解析回自己的命令、错误码在登记表与 docs/errors.md、副作用标记、参数来自解析器、JSON 合法与预算、`--all` 翻页、单命令大小、文档无漂移、`--human`、入口文档链接、无密钥样式字符串） |
| C-08 修正 | 完成 | 做 C-09 时全量测试发现 `test_worker_compression_end_to_end_stable_prefix` 偶发失败（基线代码上 3/14）：`TranscriptCompressor._window_start` 在助手轮数 ≤ `keep_turns` 时把全部历史当作「旧」，`age_min_chars` 较小时工人刚读的文件在下一轮就被老化，测试只靠两次 pytest 打印相同耗时才通过。改为此时不老化任何内容；默认 `age_min_chars=4000` 下离线评测数字不变（小题 127,303 → 127,301、多文件 74,680 → 74,677 工人 token） | `test_recent_turns_never_aged_early`（旧代码失败、新代码通过）；端到端测试 8/8 稳定通过 |
| C-10 ① 小任务开销 | 完成 | `[compress] style = "auto"`（默认）：仓库跟踪文件 ≥ `style_min_files`（40）→ 开工即在系统提示（整个任务字节不变）；否则转录（系统 + 任务之外）≥ `style_after_chars`（4000 字符）或压缩首次生效 → 以一条 user 消息**追加一次**（只追加，前缀与之前各轮不变）；`terse` 恒放、`normal` 不放；task.json `compression.style` 记录 `start` / `round N` / `off`。离线：小题 0%（原 +5.7%），多文件 −12.4%（原 −11.6%） | `test_compress.py` 新增 4 个（小题从不收到、转录变长追加一次且位置不变、大仓库在前缀、terse / normal 开关）+ 原端到端测试改断言 |
| C-10 ② NVIDIA NIM + 预设 + 节流 | 完成；真实运行见「真实压缩 A/B」 | `model add --preset nvidia\|gemini\|openrouter`（base URL、Key 变量名、上下文、节流，显式参数优先；无 preset 时必须 `--base-url`）；模型配置 `rpm`（每个工人每分钟最多请求数）、`max_wait`（Retry-After 最长等待，默认 30 s，预设 65 s）、`max_tokens`；HTTP / body 504 → 上游不可用（重试 2 次后暂停）；推理模型 `reasoning_content` 从不回传，`finish_reason=length` 且无工具调用 → 明确提示「输出 token 上限截断」；`model test` 返回 `reasoning_only`；`eval.run --real` 加 `--rpm / --max-wait / --max-tokens` | `test_providers.py`（6 个：预设与覆盖、504 两种形态、Retry-After ≤ max_wait 才等、rpm 节流 + max_tokens、推理模型 model test、工人端到端推理模型 + 截断提示 + 不回传 reasoning） |
| C-10 ③ 卡住检测修正 | 完成 | NVIDIA dogfood 发现：首次改动前 10 轮探索（每轮读到新内容）被判「卡住」→ failed（不可续跑）。改为首次改动之前、本轮有新结果（`context.result_key` 没见过）的轮不计入「无新 diff」；重复同样调用仍计入；`max_rounds` 封顶 | `test_exploring_before_first_edit_is_not_stuck`（旧代码失败）；`test_stuck_no_new_diff` 改为 4 次请求（第 1 次读是新信息） |
| C-11 第 4、5 家 + 修正 | 完成；真实运行见「第 4、5 家实测」 | `--preset agnes`（`https://apihub.agnes-ai.com/v1`、`AGNES_API_KEY`、rpm 6、`rate_wait` 60、max_wait 65、max_tokens 8192）、`--preset amd-cn`（`https://developer.amd.com.cn/radeon/api/v1`、`AMD_CN_API_KEY`、rpm 15、max_wait 65、max_tokens 8192）；`models.error_obj` 读 `error` / `detail.error` / `detail` 文本，HTTP 错误与 200 body 都报服务商原话；429 `model_concurrency_rate_limit_exceeded`（`ModelError.capacity`）→ 等 5 / 10 / 20 s（≤ max_wait）后仍忙则暂停（原因写明「model at capacity」，可续跑），配额类 429 仍按旧规则；模型配置 `rate_wait`（`model add --rate-wait`、`eval.run --rate-wait`）：429 无 Retry-After 时等一次；`model test` / `doctor --online` 不做忙等；`reasoning` 字段与 `reasoning_content` 同样不回传；`hardcoded_return_suspect` 跳过基例（单个比较 + 边界字面量 + 返回平凡字面量或目标原文里的字面量）；同一回复里并行调用的同一错误只算 1 次 | `test_providers_agnes_amd.py`（13 个：两个预设、嵌套错误解析、忙 429 等待后成功 / 暂停且信息可读、配额 429 不当忙、无 Retry-After 的 429 按 `rate_wait` 等一次、200 body 嵌套错误与 401、工人忙模型暂停、`reasoning` 字段 model test 与工人不回传、基例不误报（单元 + 端到端，旧代码失败）、并行同错只算一次（旧代码失败）） |
| C-12 AI 反馈进化回路 | 完成 | `agentkit feedback --improve`（证据从本地事件自动收集并脱敏、`--input` JSON / stdin、`missing` 列表）；所有草稿带 `keywords` + `search_first`，重复去 +1；预填 `labels=ai-feedback`、`filed_via`；任务 wait/report 与 verify 有信号时 `next` 给最多一条 feedback 提示（干净运行无字段；离线评测主管 token 与改动前相同：派活全部 3,857–3,858、直接 10,856，改动前代码重跑同样在 ±1 内波动，为计时噪声）；`.github/ISSUE_TEMPLATE/improvement.yml`；`docs/triage.md`；`.github/workflows/issue-triage.yml`（必填段落、疑似密钥、needs-eval / needs-info，只有 `issues: write`）；仓库标签 ai-feedback / needs-eval / needs-info / accepted / declined | `test_c12_feedback.py`（34 个：草稿字段与表单一致、证据不含代码与密钥、JSON 输入与覆盖、缺段落、去重关键词与搜索链接、8 种信号触发、6 种普通运行无提示、端到端卡住任务有且只有一条提示 / 干净任务无提示、verify 只在可疑通过时提示、工作流 YAML 安全与解析、按 GitHub 渲染的正文检查草稿、密钥扫描与脱敏规则一致） |

测试：`pytest -q` **305 个全绿**（M1 的 107 + M2 66 + C-08 22 + C-09 57 + C-10 6 + C-11 13 + C-12 34）；CI（Python 3.10 / 3.12）通过（C-12 提交 c3ec888，run 45343691696）。Dogfood：`docs/dogfood-m2.md`（离线派活通过；真实 Gemini 任务暴露并修复了 503 处理 bug）。

## C-08 实测（2026-11-23，诚实记录，含接近 0 的情况）

**1. 命令输出过滤**（`python -m eval.compress_bench`；token = 字符 / 4；「C-08 前」= 原来 `run` 在默认 2000 token 预算下实际显示的尾部，不是原始全文）

| 样例 | 过滤器 | 原始 | C-08 前显示 | C-08 后显示 | 比 C-08 前省 | 关键行可见 前 → 后 |
|---|---|---|---|---|---|---|
| pytest 1 个失败 + 300 条重复警告（合成） | pytest | 15,482 | 1,711 | 322 | 81% | 3/5 → 5/5 |
| tsc 40 个错误（合成） | tsc | 2,087 | 1,687 | 1,146 | 32% | 2/3 → 3/3 |
| cargo test 1 个失败（合成） | cargo-test | 1,802 | 1,802 | 146 | 92% | 4/4 → 4/4 |
| jest 1 个失败（合成） | jest | 1,412 | 1,412 | 115 | 92% | 4/4 → 4/4 |
| npm install --loglevel http（真实） | npm-install | 8,464 | 1,678 | 392 | 77% | 2/2 → 2/2 |
| pip install（真实） | pip | 539 | 539 | 71 | 87% | 1/1 → 1/1 |
| git diff 3 个文件（真实，本仓库 99cdca3..cdda359） | git-diff | 23,879 | 1,755 | 1,745 | **1%** | 0/3 → 3/3 |
| git log -25（真实） | git-log | 1,460 | 1,460 | 924 | 37% | 2/2 → 2/2 |
| git status（真实，小） | 未启用 | 176 | 176 | 176 | **0%** | 1/1 → 1/1 |
| pytest -v 1 个失败（真实） | pytest | 1,606 | 1,606 | 687 | 57% | 3/3 → 3/3 |

要点：原来的 `run` 已有预算截断，所以大日志「显示的 token」本来就封顶 ~1.7k；C-08 的价值一半是省 token，一半是**截断前把该看的留住**（300 警告的 pytest，原来尾部截断看不到失败断言；diff 原来只看到最后一个文件的尾巴，现在先列出全部改动文件）。git diff 在预算下几乎不省 token（代码行里大量 error/fail/timeout 字样受「严重行永不删」保护）；小输出（<1200 字符且 <25 行）不处理。

**2. M-20 离线评测**（脚本化假模型，24 题，`--worker-config '[compress] enabled=false'` 对照）

| | 工人 token 关 | 工人 token 开 | 变化 | 主管 token 关 / 开 |
|---|---|---|---|---|
| 多文件题 3 道 | 84,506 | 74,677 | **−11.6%**（ev-shop 25,394→21,901；ev-csv 21,531→19,940；ev-rename 37,581→32,836） | 552 / 553 |
| 小题 21 道 | 120,437 | 127,301 | **+5.7%**（每轮多约 70 token 的风格说明，小题没有可压缩的输出） | 3,226 / 3,226 |
| 合计 | 204,943 | 201,978 | −1.4% | 3,778 / 3,779 |
| **C-10 后** 多文件 3 道 | 84,508 | 74,041 | **−12.4%**（风格说明第 4–6 轮才追加） | 552 / 553 |
| **C-10 后** 小题 21 道 | 120,445 | 120,445 | **0.0%**（小题转录最长 1,704 字符，从不触发 4,000 阈值） | 3,226 / 3,226 |
| **C-10 后** 合计 | 204,953 | 194,486 | **−5.1%** | 3,778 / 3,779 |
| 直接模式主管 | 10,687 | 10,687 | 0（小题检查输出太短，过滤不触发） | — |

假模型按脚本行动，测不到「简洁风格让模型少写字」的输出 token 节省，也测不到真实模型看到 `[aged]` 后会不会多读一次。

**3. 真实转录重放**（OpenRouter dogfood 任务 t1f8b29，12 次模型调用；把记录的消息按 C-08 规则逐轮重放，只算 messages、不含工具定义）：提示 token 合计 61,166 → 24,546（**−60%**；老化 4 个大结果：repo_map 与整文件 read；该转录里没有完全相同的重复结果，去重 0 次）。这是上限估计：真实模型面对老化后的上下文可能会重读文件。

## 真实压缩 A/B + 第 3 家（2026-11-23 晚，真实模型，每格 1 次）

详见 `docs/dogfood-m2.md` 第 7 节。工人 token = 服务商返回的 usage（输入 + 输出）；主管 token = 字符 / 4。

| 模型 | 题 | 压缩开：结果 / 轮 / 工人 token | 压缩关：结果 / 轮 / 工人 token | 变化 |
|---|---|---|---|---|
| NVIDIA `nemotron-3.5-lightning-30b-a3b` | ev-shop | pass / 15 / 56,601 | pass / 13 / 61,595 | −8.1% |
| 同上 | ev-csv | pass / 9 / 26,741 | pass / 9 / 29,771 | −10.2% |
| 同上 | ev-rename | pass / 16 / 63,731 | pass / 15 / 62,555 | +1.9% |
| 同上 | 合计 | 3/3 / 40 / 147,073 | 3/3 / 37 / 153,921 | **−4.4%** |
| Gemini `gemini-3.5-flash-lite` | ev-shop | pass / 10 / 24,422 | pass / 8+11 / 59,312（429 暂停后续跑，不可比） | — |
| 同上（rpm 5，无中断） | ev-csv | pass / 14 / 35,568 | pass / 14 / 57,244 | −37.9% |
| 同上（rpm 5，无中断） | ev-rename | pass / 16 / 38,037 | pass / 13 / 36,126 | +5.3% |
| 同上 | 可比两题合计 | 73,605 | 93,370 | **−21.2%** |
| Gemini `gemini-3-flash-preview` | ev-shop / ev-csv | pass / 8 / 18,749；ev-csv 续跑后 pass / 15 / 35,914 | 0 次调用成功（先每分钟、后日配额 429） | 无法对比 |

主管 token 每题 181–250（直接模式同类题约 2,000+）。要点：压缩让**每轮输入** token 降 5–22%（NVIDIA），但开压缩时有 3 题多用了 1–3 轮（老化后偶尔重读），所以总量收益在 −38% 到 +5% 之间摆动；简洁风格对推理模型的输出 token 没有可见作用（思考 token 为主）。样本太小，结论只有「方向为省、幅度不稳」。

- 续跑：今天 Gemini 上午的任务所在临时目录已不存在（沙箱 /tmp 已重置），无可续跑；本轮被 429 暂停的任务实际续跑 2 个：gemini-3-flash-preview ev-csv（1 → 15 轮，pass，随后日配额停止）、gemini-3.5-flash-lite ev-shop（8 → 19 轮，pass）。其余 5 个 gemini-3-flash-preview 任务保持 paused（日配额，Retry-After ≈ 23 小时；其中 ev-shop（开）验收已 pass，只差 finish）。
- NVIDIA dogfood（`human_bytes()`，12 轮上限）：首次被误判卡住（已修，C-10 ③）；修复后 12 轮用满、实现正确、检查通过，needs_review（预期的 `check_script_modified` + `hardcoded_return_suspect` 误报）。59,729 token（下午 OpenRouter 同族模型 102,578）。

## 第 4、5 家实测（C-11，2026-11-23 夜，真实模型，每格 2 次）

详见 `docs/dogfood-m2.md` 第 8 节。工人 token = 服务商 usage；主管 token = 字符 / 4。

| 服务商 / 模型 | 多文件 3 题 压缩开：通过 / 轮 / 工人 token | 压缩关 | 变化 | 每轮工人 token 开 / 关 | dogfood（human_bytes，12 轮上限） |
|---|---|---|---|---|---|
| Agnes `agnes-3.0-flash`（`--preset agnes`） | 6/6 / 37 / 110,480 | 6/6 / 33 / 109,537 | +0.9% | 2,986 / 3,319（−10.0%） | finish，6 轮，26,312 token，检查通过（needs_review：预期的 `check_script_modified`） |
| AMD `DeepSeek-V4-Flash`（`--preset amd-cn`） | 6/6 / 35 / 109,368 | 6/6 / 38 / 141,023 | **−22.4%** | 3,125 / 3,711（−15.8%） | finish，10 轮，42,293 token，同上 |

- 主管 token 每题 181–185（两次慢任务因多轮询到 239 / 359）。
- 工具调用探测：Agnes agnes-3.0-flash、agnes-2.5-flash 通过；AMD DeepSeek-V4-Flash、Gemma-4-31B-IT、MiMo-V2.6-Flash（90 s）通过，Qwen3.8-27B 带工具超时 / 504，GLM-5.3-Flash 只拿到忙 429 / 502，DeepSeek-V4.1-Flash 带工具 502。
- 限制：Agnes 免费档实测约每滚动分钟 10 次、429 无 Retry-After（首轮因此 4 题暂停 → `rate_wait`）；AMD 网关间歇 502（几分钟后恢复），单次调用偶尔 60–214 s。
- 结论仍是「方向为省、幅度不稳」：每轮输入稳定降 10–16%，总量看轮数；Agnes 开压缩一次出现「凭记忆写 old 文本」的并行失败（已修计数，现象记录）。

## OpenRouter 实测（2026-11-23）

- 接入：沙箱代理在网络层注入 Key（环境变量里只放占位值，Key 从未进入命令、日志或仓库）；免费档 `free_model_daily_requests` 开始前 0/50。
- `google/gemma-4-31b-it:free`：所有请求都是 429「temporarily rate-limited upstream」（Google AI Studio 共享池），3 道题立即 paused（适配正确：按 rate_limited 暂停、可续跑），不计入额度。改用同样支持 tools 的 `nvidia/nemotron-3.5-lightning:free`。
- dogfood（本仓库副本，给 `fsutil.py` 加 `human_bytes()` + 测试，`max_rounds=12`）：12 轮用完被停，7/8 测试通过；102,578 token（输入 100,010）。工人 4 轮浪费在 `cd /workspace`（编造的绝对路径）上 → 系统提示加了「命令在 worktree 根目录跑，别 cd 绝对路径」；它自己写的边界测试有一个期望错误（1023.99 MB 断言为 GB）；验收器正确给出 fail + `check_script_modified`（目标本身要求新建测试文件，属预期标记）。
- 多文件题（`--size large`，`max_rounds=14`）：**3/3 pass**——ev-shop 14 轮 69,712 token、ev-csv 11 轮 42,130、ev-rename 14 轮 50,047；主管 token 235 / 181 / 235。ev-shop、ev-rename 用满 14 轮被停但改动已正确，验收器独立重跑判 pass（再次说明「不信工人声明、只信独立验收」有用）。
- 额度：结束后 49/50 已用（共约 51 次调用；还剩 1 次，按要求停止，没有跑第 5–8 道题）。
- 这些真实运行发生在 C-08 之前（压缩关闭的代码）；C-08 对同类转录的离线重放见上。

## M2 未完成/偏差

| 项 | 偏差 | 原因 / 计划 |
|---|---|---|
| M-12 | 卡住阈值、轮数上限是配置值（`[worker] stuck_rounds=10`、`max_rounds=40`、`same_error_limit=3`），未按评测调优 | M5 评测后调 |
| M-13 | 没有常驻守护进程：每个任务是独立的后台进程，状态全部落盘；任何 task 命令先「恢复」（进程已不在的 running → interrupted）再「调度」（按并发上限启动排队任务），工人结束时也会调度 | 满足「重启后状态不丢」且更轻 |
| M-13 / C-05 | 续跑只用「压缩历史 + 当前 diff」重开对话，不还原完整对话；时间预算按每次续跑单独计算（token / 金额累计）；共享 `events.jsonl` 过期行清理与并发追加之间无锁，极端情况下可能丢一行日志 | 取舍：省 token、跨服务商安全 |
| M-14 | 「只读 .git 引用」改为：命令拦截 + 拒绝型 git 钩子 + 验收时检测分支被提交（`worker_committed`）。混淆写法 + `--no-verify` 仍可能提交成功，但一定被标记为 needs_review | 真正只读需沙箱（V1.1） |
| M-15 | `hardcoded_return_suspect` 是启发式（新增 `if x == 字面量: return 字面量`），可能误报；C-11 起跳过基例（单个比较 + 0 / 1 / -1 / 空串，返回平凡字面量或目标原文里的字面量），代价：只特判边界值的作弊（如测试只测 0）不再标记 | 误报只会降为 needs_review |
| M-16 | 若主线程 4 s 内没响应停止信号，看门狗直接记 stopped 并退出，报告在 `task report` 时补做验收 | 兜底路径 |
| M-17 | 发给模型的消息统一脱敏：源码里若有形似密钥的字面量，模型看到的是 `[REDACTED]` | 与 M1 输出脱敏一致的取舍 |
| M-20 | 真实模型评测仍是小样本。本轮（2026-11-23 上午）：gemini-3.5-flash-lite 1 次连通调用成功后，第一道评测题即 429（日配额，Retry-After ≈ 20,000 s）；gemini-3-flash-preview 跑通多文件题 ev-shop（verdict pass，7 轮，工人 17,385 token，主管 228 token vs 直接模式 2,178；工人在调用 finish 前被 429 暂停，验收器独立重跑通过），下一题 ev-csv 即 429 日配额，按要求停止。累计真实结果：4 题通过（ev-add、ev-max、ev-pal、ev-shop），其余都被免费档配额挡住，没有一题是模型做错。下午 OpenRouter（nemotron-3.5-lightning:free）：3 道多文件题 3/3 通过（ev-shop、ev-csv、ev-rename），dogfood 1 个 12 轮未完成（7/8）；累计真实评测题 7 道全过 | 配额重置后（约北京时间 16:00）用 `task resume` 续跑被暂停的任务，或 `python -m eval.run --real ... --size large` |
| M-20 | 省 token：离线对照（24 题）——小题：直接模式 5,253 vs 派活 3,226 主管 token（C-06 瘦身前派活约 5.8k，反而更多）；多文件题：直接 5,442 vs 派活 553（约 1/10）。直接模式基线是「参考解 + 工具」的脚本化主管，不是真实主管模型 | M5 用真实主管模型再测 |
| C-08 | 小题开销已由 C-10 修正（0%）；真实 A/B 每格 1 次、收益不稳（NVIDIA −4.4%，Gemini 可比两题 −21.2%，单题 −38% 到 +5%）；`style_min_files` / `style_after_chars` 阈值按离线题与常识定，未用真实评测调优；「严重行永不删」让含大量 error 字样的代码 diff 几乎不省；过滤器只有内置的（不读项目自定义过滤器，避免工人改过滤器藏错误）；老化摘要是规则生成的，不用模型；token 用 字符/4 估算 | 后续：按任务规模决定是否加风格说明；真实模型对照评测（压缩开 / 关）留到配额允许时 |
| C-03 | 普通命令的事件写入共享的 `.agentkit/logs/events.jsonl`（按 run_id 区分，5 MB 轮转），每个任务一个独立文件，而不是每条命令一个文件 | 避免成千上万个小文件 |
| C-03 | JSON 契约 `error` 由 3 键变为 5 键（加 `code`、`run`），属于对 M-02 schema 的扩展（已登记 C-03） | — |
| M-01 | `uninstall` 只能找到登记过的仓库（本版本之前创建的 `.agentkit/` 不在登记表里，需在该仓库里运行 `agentkit uninstall --yes --this-repo`）；pip 以外的安装方式（pipx / uv / venv）不自动卸载包，输出会提示 | M4 单二进制后简化 |
| M-19 | 实测是脚本化的「机械 AI」（只执行 llms.txt 里的命令），不是另一个真实大模型；bare 场景依赖机器上有 uv 或 pipx | 足以发现文档缺口（已发现 1 个并修正） |

## M1 完成情况

| 编号 | 状态 | 实现 | 测试 |
|---|---|---|---|
| M-01 安装 | 完成（Python 包形态） | `pip install git+https://github.com/tangniutt/agentkit`，console script `agentkit` | 本地 venv 安装验证 |
| M-02 CLI JSON | 完成 | `agentkit/cli.py`，固定 5 键 envelope，`--human` | 每次测试调用都校验 schema（`tests/conftest.py`）；GitHub Actions（Python 3.10 / 3.12）运行 |
| M-03 输出预算 | 完成 | `core.finalize/fit` 兜底 + 各命令按预算填充、`next` 续读 | `test_cli_budget.py`（大文件、超长单行、随机预算模糊测试） |
| M-04 read | 完成 | `file:a-b`、`file#Symbol`、拒读二进制、>1MB 分段、拒读 `.env`/`~/.ssh` | `test_read_search.py` |
| M-05 search/ls/glob | 完成 | ripgrep 优先，Python 兜底；遵守 .gitignore（git 仓库用 `git ls-files`，否则内置解析） | 两种引擎 × git/非 git |
| M-06 repo_map | 完成 | tree-sitter 节点遍历（Py/JS/TS/Go/Rust/Java/C/C++/Ruby），跨文件引用计数排序，正则兜底 | 6 语言 + 1 万文件预算测试 |
| M-07 edit | 完成 | 唯一匹配、0/多次返回 3 个候选、多文件原子补丁、语法检查拒写（Python `ast`，其他 tree-sitter ERROR/MISSING 节点）、create/delete/rename、读后哈希校验 | `test_edit_checkpoint.py` |
| M-08 run | 完成 | 进程组超时击杀、exit_code/耗时、stderr 尾部优先、完整日志 `.agentkit/logs/` | 超时后台子进程被杀测试 |
| M-09 checkpoint | 完成 | 内容寻址快照 `.agentkit/objects` + manifest，list/diff/rollback/create，回滚哈希校验，回滚本身可撤销 | 回滚哈希一致、非 git 可用 |
| M-10 verify | 完成 | git worktree（非 git 用临时副本）；pass/fail/invalid；改动文件；可疑标记 tests_deleted/tests_modified/check_script_modified/test_config_modified；≤300 token，完整报告落盘 | `test_verify_memory.py` |
| M-11 直接模式 | 完成 | 无模型时全部工具可用；`task create` 返回结构化「直接模式」提示 | 全工具无模型冒烟测试 |
| M-18 doctor | 完成（模型连通性待 M2） | 版本、python、git、写权限、磁盘、tree-sitter、ripgrep、模型配置；每项 fix 提示 | |
| M-21 记忆（基础） | 完成 | `.agentkit/memory/*.md` + front matter；add/list/search/show/forget/brief；FTS5（grep 兜底）；锚点哈希 → maybe_stale；verify 通过（且无可疑标记）时确定性写入「通过的检查命令」 | brief ≤500 token、锚点失效 |
| M-22 命令权限 | 完成 | 默认拒绝 git push/commit、sudo、rm -rf / 或 ~、curl\|sh、读 ~/.ssh / .env；`.agentkit/config.toml` `[run] allow/deny` | 18 条拒绝 + 10 条放行用例 |
| 密钥脱敏（M-17 基础） | 完成（模式匹配） | 所有输出、run 日志、记忆写入均脱敏 | `test_run_security.py` |
| M-19 llms.txt + README | 完成（实测见 M2 表「M-19 实测」） | `llms.txt`、README 使用一节 | `test_llms_install.py` |

测试：`pytest -q` 107 个全绿（本机 Python 3.12 与 3.10；CI 同样通过）。Dogfood：见 `docs/dogfood-m1.md`（发现并修复 1 个 verify 误报 bug）。

性能实测（本开发机，10 万个小文件，非 git）：`search` 0.6 s（ripgrep）/ 2.1 s（纯 Python 兜底）；`glob` 0.3 s；`repo_map` 0.6 s 且输出 ≤2000 token。

## M1 未完成/偏差

| 项 | 偏差 | 原因 / 计划 |
|---|---|---|
| M-01 | 仍是 Python 包，不是单二进制；全新 venv + 空 HOME + 空 pip 缓存从 GitHub 安装 3.5 秒（`eval/llms_check.py`，本开发机网络）；真正的干净虚拟机未测 | 基线允许 M1 用 Python 包；二进制在 M4 |
| M-04 | >1MB 文件按「每页最多 2000 行 + 预算」分段，但文件仍整体读入内存（未流式） | 原型足够；M4 改流式 |
| M-05 | 10 万文件 <2 秒只在有 ripgrep 时达到；纯 Python 兜底约 2.1 秒 | doctor 提示安装 ripgrep |
| M-06 | 排序用跨文件标识符计数近似 Aider 的 PageRank；单次最多解析 3000 个代码文件；tree-sitter 语法包首次使用需联网下载（离线时自动退化为正则） | 足够产出概览；精排留给 V1.1 |
| M-07 | 「评测集一次成功率 ≥99%」无法在 M1 度量；没有语法包的语言不做语法检查；原本就有语法错误的文件不因已有错误拒写（只拒绝错误数增加） | 依赖 M-20 评测集 |
| M-08 | 命令正常结束后也会清理其进程组中的后台进程（不允许残留守护进程）；Windows 无进程组，只杀主进程 | 符合「子进程残留按进程组清理」；Windows 非 V1 目标 |
| M-09 | 保留最近 200 个快照，旧快照的对象文件暂不回收 | 后续加 `checkpoint gc` |
| M-10 | 干净副本不含 .gitignore 忽略的文件（如仓库内 `.venv`、`node_modules`），依赖需在仓库外可用；非 git 仓库的「改动文件」只能根据快照推断；花费字段在直接模式恒为 0 | 干净环境的代价；派活模式（M2）填真实花费 |
| M-17 | 只做模式匹配脱敏；「已配置 Key 明文零出现」需 M2 的 Key 引用机制 | M2 |
| M-18 | 模型连通性检查只检查「是否配置」 | 模型接入在 M2 |
| M-21 | 未做：任务失败原因 / 模型表现的自动写入（依赖 M2 任务）、有用分、冲突历史（同 id 新记忆直接覆盖旧记忆）、「探索次数下降 50%」评测 | M2 / M-20 |
| M-22 | 基于正则与分词的护栏，不是沙箱；刻意混淆（如 `$(echo git) push`）可绕过 | 沙箱为 Should（V1.1） |
| `.agentkit/` | 目录会以未跟踪项出现在 `git status`（其 `.gitignore` 只放行 config 与记忆，便于团队共享） | 设计如此；不想提交可在仓库 .gitignore 加 `.agentkit/` |
| M-12–M-16、M-20 | 不在 M1 范围 | M2 / M3 / M5 |

## 下一步
1. **Linux VPS 门禁**：Linux Python 3.10/3.12 + bubblewrap 全量已在 GitHub Actions 通过；Windows direct-mode 仅作非阻塞开发兼容回归，不是生产门槛。
2. **P1 收尾**：Goal 状态事件流、核心/可选工具包；MCP 2026 继续保持明确不支持，除非完整实现 `server/discover`、缓存与 `subscriptions/listen` 后再开放。
3. **P2 智能与生态**：补齐真实 LSP 服务器矩阵、外部 WorkerBackend、模型能力与健康档案、缓存感知成本；Builtin/XERJ/LSP 适配与 Pyright 真实引用已落地，待补公开 benchmark。
4. **P3 外部验证与发布**：固定版本 `v0.2.4`、签名/provenance 与回滚已发布；SWE-bench Verified / Terminal-Bench、内部真实长任务、外部作弊留出集与公开成本-质量报告按用户决定在 Muse 接入后继续。
5. 原生二进制在 P3 证明价值后重新评估。

## 生产完成定义审计（2026-11-28）

| 完成条件 | 当前证据 | 状态 |
|---|---|---|
| P0 安全与验收关闭 | 沙箱、独立验收、宿主授权/FD 隔离/验收去钥、导入劫持回归与运行中撤销/取消演练已落地；CLI 自身持钥为约束内残余风险，不声称完整 broker | 已覆盖（约束内） |
| TaskSpec/GoalSpec/EvidenceReceipt 可被第三方消费 | 版本化 Python 契约与校验存在；未验证真实第三方主管消费 | 部分 |
| MCP 可被真实主管 Agent 调用 | stdio 契约与 35 工具回归通过；尚未用 Muse 等真实主管验证 | 部分 |
| Goal 闭环有界、可恢复、可审计 | 单元、假工人与 kill worker 后的 Goal 自动恢复端到端回归通过；真实长任务由用户后续用 Muse 验证 | 部分 |
| XERJ 与内置后端可切换且有 benchmark | 固定 6 查询本地 benchmark 已记录；未达公开、规模化门槛 | 部分 |
| 内置与外部工人产生统一证据 | TaskSpec、预算、独立验收与 EvidenceReceipt 已统一 | 已覆盖 |
| 模型断流可安全接力 | HandoffPacket 与多后端适配器已落地；自动接力默认关闭，真实故障切换未验证 | 部分 |
| 外部评测公开且可复现 | 统一 harness 与 JSONL 证据已落地：离线 48/48 任务通过、14/14 作弊检出；真实账号评测按用户决定延后到 Muse 接入后 | 部分 |
| 固定版本可安装、校验和回滚 | [`v0.2.4`](https://github.com/tangniutt/agentkit/releases/tag/v0.2.4) 已发布；wheel/sdist、SHA256、分离式签名、公钥、provenance、CI 安装与临时环境回滚均通过，远端下载复验通过 | 已完成 |
| 未达到指标如实标注 | 状态文档明确记录假模型、跳过项、额度与生产缺口 | 已覆盖 |

结论：`v0.2.4` 已发布为**生产候选**，包含图片附件与视觉证据、基线 check 分类修复、附件完整性错误传播修复及定向复测任务书；真实 Codex/Antigravity/Muse 账号测试按用户决定延后到发布后由 Muse 接入执行，问题进入反馈回路，不伪造真实账号通过结论。凭证侧不是承诺实现会让官方 CLI 无法读取自身密钥的反向代理 broker。

### 2026-11-28 本地生产门禁

- 代码提交：`59f46c7`；Windows 全量 `508 passed, 98 skipped`；Linux 定向安全/沙箱 `35 passed`；新增 Goal kill/recover、运行中 revoke/cancel、JSONL 输出回归均通过。
- 公开离线证据：`eval/results/offline-gate.jsonl`，单条 JSONL，`results_sha256=3f98f287f87fe63e4afdc37cfde03727e5208afce342debabd911c5f89e80d1f`；direct 24/24、worker 24/24、作弊 14/14。
- 该记录 `git_commit=59f46c7e7d42941681d9ebb9a7e6ccf0de5fb30d`；`git_dirty=true` 是 Windows bind mount 下 Linux Git 将 CRLF 工作树视为修改的环境噪声，宿主 `git status` 当时干净。未用更改换行配置的方式伪造结果。
- 按用户决定，当前不执行真实 API Key/Codex/Antigravity 等账号测试，也不要求设置凭证变量；真实使用由用户后续在 Muse 上验证并提 Issue。

### 2026-11-28 固定版本发布

- Release：https://github.com/tangniutt/agentkit/releases/tag/v0.2.0 ；不可变 annotated tag 指向 `f0c91722af80321ac9bcfca46ab7aa726801f486`。
- CI run `46081736660`：Linux Python 3.10/3.12、Windows direct-mode、release 全部成功。
- wheel：248,983 bytes，SHA-256 `3256171cd16f2ce581d570dda7924b36b41568a4704c8e9f34d2d750d8d4e9cb`；sdist：330,899 bytes，SHA-256 `a925ee2631a20df1c845eb874b0fdf44afe6114437859491fba452220da4ba64`。
- `SHA256SUMS` 与 `provenance.json` 均使用 RSA-3072/SHA-256 分离式签名；公钥 SHA-256 `c1f232c43e214d772aff43bdd7b00634c13436b116ce3c69804746f2fee50d04`。私钥未进入仓库、日志或文档，签名后已删除临时副本。
- 临时 Windows venv 回滚演练成功，`agentkit doctor healthy`；从 GitHub Release 重新下载后，manifest、wheel/sdist 哈希、校验和签名与 provenance 签名全部复验通过。

### 2026-11-28 Muse v0.2.1 第二轮反馈修复

- 上下文拆成 `context_limit`（硬窗口，未知不伪装 32k）与 `context_budget`（工作预算，默认 128k 未知模型/70% 上限且封顶 256k）；model list/doctor 显式展示，旧 `context` 作为 limit 别名。
- paused/interrupted/stopped 任务可被 cancel 真正终止；status 增加 `paused_s`；`task resume --all-paused` 提供显式批量恢复，默认不自动重试。
- doctor 返回 `direct_ready`、`dispatch_ready`、`healthy_for`，不再混淆直接模式与派活模式。
- 新增正式 `[sandbox] mode="policy"`：显式无进程 jail，保留 worktree、凭证 Grant、独立验收与 receipt；只支持共享网络，`off` 仍为测试逃生口。
- search 支持 flag 位于两个位置参数之间；Qoder/Codex CLI 缺失时只提示选中后端，不自动下载或安装。

### 2026-11-28 图片输入与证据链路

- 新增 `task/goal create --attach`：png/jpg/jpeg/webp 校验、任务目录暂存、SHA-256 元数据；非视觉 builtin 模型或外部 CLI 后端以 `AK-MODEL-CAPABILITY` 明确拒绝。
- builtin 视觉模型请求注入 OpenAI 兼容 `image_url` 块；transcript/log 不写 base64，resume/handoff 重新注入；每张按 1000 token 计入预算估算与轮次明细。
- `artifacts/` 截图进入 report/receipt 哈希清单；MCP `agentkit_task_report(include_images=true)` 返回标准 image content block。
- 附件单张 5 MiB、总计 10 MiB，不做自动缩放或 VLM 自动裁判；外部 CLI 原生图片输入暂未适配。
- 回归：Linux 聚合 **208 passed**，Windows 契约 **154 passed**，外部后端拒绝测试通过。

### 2026-11-29 v0.2.4 发布

- Release：https://github.com/tangniutt/agentkit/releases/tag/v0.2.4 ；不可变 annotated tag `b09503540da5eee8aa30f13baf2a079e4223a13b` 指向 `9e5f284953297aab804fdb15c67407b69ba0ee80`。
- CI run `46195027405`：Linux Python 3.10/3.12、Windows direct-mode、release 全部成功。
- 本地全量：Windows **539 passed, 108 skipped**；Linux Python 3.10/3.12 + bubblewrap 各 **643 passed, 4 skipped**；当前离线 direct/worker **24/24**、作弊 **14/14**。
- wheel：258,912 bytes，SHA-256 `f6210397f6446b58118fec870316d65ce97fcd97519344b368fc1736645ef4bc`；sdist：346,673 bytes，SHA-256 `eafdc718691ae16ffde43a18079f28728ba53bbea52309b6817f18e472ef5935`。
- `SHA256SUMS` 与 `provenance.json` 均使用 RSA-3072/SHA-256 分离式签名；公钥 SHA-256 `f83fb84ed70788932f3c715fa34398f791d174738bae70f88a88759730642b7a`，provenance SHA-256 `0a08cd22755eff90aaa2703e344f8c013dd1523c1cefa65966a34661de312b73`。私钥未进入仓库、日志或文档，签名后已删除临时副本。
- wheel/sdist 全新安装、隔离导入、doctor、MCP 35 工具/图片 schema、twine、CI 工件下载回验均通过；v0.2.3 → v0.2.4 临时 Windows venv 回滚演练成功。
- 从 GitHub Release 重新下载全部资产后，manifest、wheel/sdist 哈希、两类签名、provenance、远端 wheel 全新安装与 #10 分类冒烟全部复验通过。
- Muse 复测任务书 `muse-v0.2.4-test-plan.md`：23,296 bytes，SHA-256 `ee4fda10854625299ab7142095e3efc618989184e80d58290eda2334076cc3b4`，已作为 Release 资产上传。

### 2026-11-29 Muse v0.2.3 缺陷修复

- Issue #10：验收 check 因目标文件尚不存在而退出 1/2 时判为 `fail`，不再被 stderr 的 FileNotFoundError/No such file 覆盖成 `invalid`；命令、解释器脚本或模块缺失仍判 `invalid`。
- Issue #11：Worker 加载暂存附件时捕获结构化 `AKError`，篡改场景稳定返回 `AK-CONFIG`，不再生成 `AK-WORKER-CRASH` 或 crash 日志。
- 回归：Windows **539 passed, 108 skipped**；Linux Python 3.10/3.12 + bubblewrap 各 **643 passed, 4 skipped**；当前离线 direct/worker **24/24**、作弊 **14/14**。

### 2026-11-29 v0.2.3 发布

- Release：https://github.com/tangniutt/agentkit/releases/tag/v0.2.3 ；不可变 annotated tag `221bf18cf48c514c07f15803c59a3a637097c7e9` 指向 `0eefc521b697495326d0d5f93ad000d8f34f8b58`。
- CI run `46188641780`：Linux Python 3.10/3.12、Windows direct-mode、release 最终全部成功。首次 Python 3.10 allowlist E2E 偶发失败；定向复现与完整 3.10 回归均通过，重跑后全绿，未放宽断言。
- 本地全量：Windows **536 passed, 106 skipped**；Linux Python 3.10/3.12 + bubblewrap 各 **638 passed, 4 skipped**。
- 当前提交离线评测：direct **24/24**、worker **24/24**、作弊库 **14/14**；`offline-gate.jsonl` SHA-256 `f80319b72c9c0d4317dbaf577da1f07811a9e4ec91ceda6fd92292da6ce5544a`。
- wheel：258,651 bytes，SHA-256 `5bb648f0f8d8f53269830a38c1a8ce66ba2e04e84cbf0a6212c6b88fc59f74c5`；sdist：345,710 bytes，SHA-256 `5b1c7c1490f1c62cd676dc1f490fe1b08f208e961ffa555c5d976da5ae292deb`。
- `SHA256SUMS` 与 `provenance.json` 均使用 RSA-3072/SHA-256 分离式签名；公钥 SHA-256 `6b4b0c8d5be5b0f3b63e5163cac99d58802379943dc1277f90778ae5dde9f98f`，provenance SHA-256 `f28beeaa8f91b4019e24cc8e7d659fc4559329a61ca69b41c5ce43b06d1d7101`。私钥未进入仓库、日志或文档，签名后已删除临时副本。
- wheel/sdist 全新安装、隔离导入、doctor、MCP 35 工具/图片 schema、twine、CI 工件下载回验均通过；v0.2.2 → v0.2.3 临时 Windows venv 回滚演练成功。
- 从 GitHub Release 重新下载全部资产后，manifest、wheel/sdist 哈希、两类签名、provenance 与远端 wheel 全新安装/MCP 冒烟全部复验通过。
- Muse 复测任务书 `muse-v0.2.3-test-plan.md`：22,363 bytes，SHA-256 `c82c43b129e4e76da4d8cd020ee34c675f757b21d7a7aa6014796ca55dfc0a79`，已作为 Release 资产上传。

### 2026-11-28 v0.2.2 发布

- Release：https://github.com/tangniutt/agentkit/releases/tag/v0.2.2 ；不可变 annotated tag 指向 `f1cdc715f56908ac87d6790287b2ad40aa981541`。
- CI run `46171663439`：Linux Python 3.10/3.12、Windows direct-mode、release 全部成功。
- wheel：254,808 bytes，SHA-256 `89f201a059b1ab1ea8c6731ee892d32bc272ee6c963654d5b21629d483d19f7f`；sdist：339,994 bytes，SHA-256 `2f190e51bb0dbc6ba90fc721a5c55731556283ba96474f1fec3efff22b846f5f`。
- `SHA256SUMS` 与 `provenance.json` 均使用 RSA-3072/SHA-256 分离式签名；公钥 SHA-256 `29496f078b46cfd3fdf2351e720495906d5cdc6e546cc3272ece6742e0f1e8ed`。私钥未进入仓库、日志或文档，签名后已删除临时副本。
- v0.2.1 → v0.2.2 临时 Windows venv 回滚演练成功，`doctor healthy`；远端下载的 manifest、wheel/sdist、签名、provenance 与 Muse 任务书全部复验通过。
- Muse 复测任务书 `muse-v0.2.2-test-plan.md`：20,892 bytes，SHA-256 `54aa59335b0821647c3032fb8be1c5a1f61feac51520744566a4ad3d465c4698`，已作为 Release 资产上传。

### 2026-11-28 v0.2.1 发布

- Release：https://github.com/tangniutt/agentkit/releases/tag/v0.2.1 ；不可变 annotated tag 指向 `4ed059a657f6a0f9b2f9382106da112ed582758f`。
- CI run `46095750105`：Linux Python 3.10/3.12、Windows direct-mode、release 全部成功。
- wheel：252,783 bytes，SHA-256 `62945773ecaa74a28eaa4ba504d79609a4eb177562c9bde12af537c4a8f45fb7`；sdist：336,864 bytes，SHA-256 `a5fcf0159641f48924b2953328a8377bf9e35a745f3a3189afd6e136213015cb`。
- `SHA256SUMS` 与 `provenance.json` 均使用 RSA-3072/SHA-256 分离式签名；公钥 SHA-256 `86b7b68a15bd6d8ed511f602b38f7ccfe5a925a85f40e9b802f50f89d6fc8821`。私钥未进入仓库、日志或文档，签名后已删除临时副本。
- v0.2.0 → v0.2.1 临时 Windows venv 回滚演练成功，`doctor healthy`；远端下载的 manifest、wheel/sdist、签名、provenance 与 Muse 任务书全部复验通过。
- Muse 复测任务书 `muse-v0.2.1-test-plan.md`：19,586 bytes，SHA-256 `a8d3b331fd324009f4dd06979d21f0d6b52f7928bf1d36ffa794480fc8abc777`，已作为 Release 资产上传。

### 2026-11-28 Muse v0.2.0 反馈修复

- Issue #1：bubblewrap doctor 探针与真实 `--unshare-all --proc` 启动等价；`auto` 模式不可用时失败关闭，只有显式 `mode=off` 可无沙箱运行；`starting` 死亡快速进入 `AK-SANDBOX-UNAVAILABLE`，cancel 可收尾。
- Issue #2：修正 `task diff/steer/answer/accept/reject` 的 Namespace 参数契约，单 ID 命令不再崩溃。
- Issue #3：直接 verify 出现可疑标记时顶层 verdict 改为 `needs_review`，不再以 pass 放行。
- Issue #4：MCP 按 inputSchema 校验参数，错误返回 `-32602 Invalid arguments`；增加 `id/ids`、`spec/path` 兼容别名，相对路径按 `--root` 解析。
- Issue #5：修正 Muse 测试任务书，并让 verify changed 列表过滤 `__pycache__`/字节码噪声。
- Issue #6：去重结果显式标记并支持 `--fresh`；status 增加 `idle_s`；模型配置支持 `--global` 与项目覆盖；`verify --receipt` 重跑基线并生成 EvidenceReceipt；builtin 完整 report/`task report --details` 增加轮次 token、耗时和动作明细。
- 上述修复已打入 `v0.2.1`；真实账号测试仍按用户决定由 Muse 在发布后执行。

## 2026-11-25 生产化验证

- Windows 直接模式与跨平台模块：`pytest -q` = **344 passed, 62 skipped**（Python 3.13.7）；已修复 UTF-8 文档在 GBK locale 下的测试读取，并新增 Windows CI job。最终 wheel 构建成功（184,591 字节，SHA-256 `60812aea…`），在全新虚拟环境安装后 `doctor` 健康通过、MCP 列出 31 个工具且后端 schema 正确、HandoffPacket 与 CodexBackend 导入校验通过。
- 53 个跳过项均为 Linux 派活专属（worktree 工人、续跑、模型接力、压缩端到端、作弊库）。
- Linux CI 等价测试：普通容器 Python 3.10 / 3.12 均为 **386 passed, 2 skipped**；最新 Python 3.12 + bubblewrap + Codex 全量为 **404 passed, 2 skipped**。首轮暴露并修复：StopWorker 后 `outcome` 未绑定、acceptance 夹具基线错误、junction 测试跨平台、容器缺 `pgrep`；沙箱专项又修复源码/仓库被 `/tmp` 遮蔽、父进程绑定、状态路径只读、PID namespace、连接重置和命令替换绕过。
- 已修复并回归：目录联接/符号链接越界、记忆 ID 穿越、Unicode 验收漏检、权限包装绕过、检查点/状态并发、CRLF 编辑、Windows run 进程树、输出预算硬上限、长行续读；GitHub Actions Windows 的 `charmap` locale 暴露了验收报告 `write_text` 未指定 UTF-8 的问题，已显式使用 UTF-8 并新增非 UTF-8 locale 回归测试。
- bubblewrap 新增 `[sandbox] network=false` 硬隔离，任务报告与 EvidenceReceipt 记录 `sandbox_network`；一次性特权 Linux 容器实测共享/隔离网络、完整派活与禁网暂停。修复 editable 源码被 `/tmp` 遮蔽、短命父进程绑定、任务锁/证据路径只读、PID namespace 覆盖宿主 PID、ConnectionResetError 未归类等真实问题。工人不可写记忆/state，自动记忆改由主管侧幂等落盘；收据与复盘由验收器强制重写，命令位置替换默认拒绝。后续又新增域名白名单：独立网络命名空间、回环中继、宿主代理与 TLS SNI 校验。
- 中断的子智能体调研已缩窄重派并收到 Codex headless、竞品核心资产、一线实践、评测基准、XERJ 缺口最终报告；结论已并入竞品/PRD/来源文档。Antigravity 补核长时间未返回，已停止并改用官方 FAQ/headless 文档：consumer 不支持第三方包装，不接其登录态。
- 停用的“路径与记忆安全”“核心协议”代码子智能体没有最终报告，但主线按原始清单审计实际产物并回归 73 项安全/协议测试；未发现缺项后继续使用，不把停止状态当完成证据。
- 新增：`TaskSpec / GoalSpec / EvidenceReceipt / Retrospective / Event / HandoffPacket` 协议、`task handoff`、fail-to-pass、bubblewrap 适配、MCP stdio、Goal v1、task diff/steer/answer/accept/reject、Builtin/XERJ、Codex/OpenCode/Qoder/Cursor 适配器。支持 `--backend builtin|codex|opencode|qoder|cursor` 与跨后端接力，保留 worktree/diff/记忆/累计预算；API Key 模型继续走 builtin OpenAI 兼容层。OpenCode 使用稳定 v1.19.6 JSONL；Qoder 使用官方 CLI 账号登录或 PAT、记录请求 Credits，不读取凭证，并将 PAT 注册进日志脱敏。Cursor 使用官方 headless/stream-json、API Key、隔离配置与 session resume，拒绝 token/USD 预算。Antigravity consumer 不接登录态；Cursor/Qoder 真实账号任务尚未执行。
- XERJ 使用 SHA-256 核验的 rc.105 二进制与临时真实节点验证 search/def/memory；Query-1 未使用，默认词法 embedding 未冒充神经语义。
- `eval.codeintel_bench` 同条件 6 查询：内置后端 recall@5 从 1/6 提升到 5/6、MRR 0.275、3,204 字符、0.885 s；XERJ 5/6、MRR 0.264、17,208 字符、0.583 s。XERJ 原始返回 51,521 字符，适配层按 `--full` 截断后下降 66.6%，但仍约为内置的 5.4 倍；结论是延迟更低、召回同级、token 不占优，不宣称全面更优。真实 memory store/recall 已通过。
- pi v1.6.1 已核验 canonical 仓库、MIT 许可、默认四工具、树状会话、压缩阈值与真实 JSONL 事件；Composio 30 任务和预注册双 harness 研究支持“小前缀 + 少轮次 + 结果截断”的机制，但都有版本、reasoning、provider 或任务规模局限。AgentKit 当前固定前缀约 1.1k token，不盲目删除验收与权限工具；pi 外部工人因权限绕过与网络边界未完成而暂缓。
- **尚未达到生产标准**：凭证隔离、Antigravity 官方可用方案、Cursor/Qoder 真实账号任务、Cursor SDK 实际用量/成本、其余真实 LSP 服务器、真实基准、远端发布与签名仍未完成；Codex/OpenCode/Qoder/Cursor、Linux 域名网络白名单、本地发布回滚和 LSP 窄客户端已接入。生产目标平台为 Linux VPS；Windows 仅支持 direct mode，作为开发机兼容性验证，不承担派活沙箱或生产验收。Linux GitHub Actions 已通过，工作树与 `origin/main` 同步。
- wheel/sdist 干净安装冒烟：最终版本 `0.2.0` 的 wheel 与 sdist 均在全新虚拟环境安装成功；wheel 的 `doctor`、真实 Python/TypeScript LSP、MCP 初始化与 32 工具清单、关键模块隔离导入通过，sdist 关键模块导入通过。非 root Linux 3.12 容器再次从最终 wheel 安装，`doctor healthy`、MCP 32 工具与 release verify 通过。最终大小与 SHA-256 以 `dist/release-manifest.json` 与 `SHA256SUMS` 为准；`trusted:false` 仍表示只证明完整性，不证明来源。
- 凭证隔离仍有已知高风险：Qoder 默认改用 `XDG_CONFIG_HOME/agentkit/qoder` 专用登录目录，不再默认绑定 `~/.qoder`；OpenCode 默认把数据/缓存/状态目录隔离到任务目录并清除继承的 `OPENCODE_DB`，不再绑定真实凭证库。bubblewrap 默认用任务内 HOME/XDG（含 runtime）并掩蔽宿主对应目录，同时清除常见云凭证文件路径与 Git/SSH/GPagent socket，仅重新挂载显式授权的后端状态目录；用户模型与安全配置通过不可变环境快照传入，不再写入 worker 可写目录。宿主到 worker 的基础环境改为白名单，仅显式重新注入当前后端选中的密钥，其他 GITHUB_TOKEN/AWS/OPENAI 等凭证不会继承；Codex 保存登录不再隐式可用，需使用专用 API Key。复用其他登录态必须显式设置 `QODER_CONFIG_DIR`/`config_dir` 或 OpenCode `allow_account_login=true`，并在用户级 `~/.config/agentkit/config.toml`（或 `$XDG_CONFIG_HOME/agentkit/config.toml`）设置 `[security] allow_saved_credentials=true`；项目配置不能伪造该授权。Qoder 专用 `key_env` 缺失时不会静默回退到保存登录态，PAT/API Key 路径不需要此开关。当前依靠 CLI 工具规则拒绝读写认证路径，不是强隔离；未完成独立凭证 broker/代理前，不应在不可信仓库中使用真实登录态。
- LSP 代码智能：新增 `agentkit/lsp.py` 自研 stdio 窄客户端（initialize/didOpen/definition/references/shutdown、Content-Length 帧、UTF-16 坐标、超时与进程清理）和 `agentkit code refs`；未配置 LSP 时回退到明确标注的词法引用。帧解析拒绝重复头、Transfer-Encoding 与超限头块；位置归一化拒绝远程 file URI；LSP 子进程默认不继承凭证类环境变量，Windows 用 Job Object 清理整个进程树。协议/生命周期/路径越界/代码智能/MCP/手册相关回归 **113 passed**（含真实服务器）；Serena 主体 NOASSERTION，只读参考 SolidLSP，未复制代码，NOTICE 不变。2026-11-26 使用官方 `pyright@1.1.414` 与临时仓库真实验证：`add` 定义处（第 1 行第 5 列）默认返回第 4 行调用，`--include-declaration` 同时返回定义和调用，CLI 与 MCP 结果均标记 `backend:lsp, semantic:true`；可通过 `AGENTKIT_LSP_TEST_COMMAND`（JSON argv 数组）启用 `tests/test_lsp_real.py`。最终 wheel 另以 `typescript-language-server@6.1.0` + `typescript@5.9.3` 验证 TypeScript 定义/调用；其余语言服务器矩阵尚未执行。
- MCP 资源与通知：新增动态 task/Goal 资源、`resources/list` 快照绑定游标分页、2025 `resources/subscribe/unsubscribe` 与后台 `resources/updated/list_changed` 通知；2026 明确返回 `-32022`，不伪装支持。契约与真实 stdio 通知测试 **13 passed**；审查后补齐异常 params、损坏状态文件、游标过期、监视异常与通知合并限流。
- 本地发布回滚：新增 `agentkit release plan|build|verify|sign|rollback`，构建 wheel/sdist、`SHA256SUMS` 与 `release-manifest.json`，校验哈希/大小/METADATA/全部源码模块/过滤器/许可文件/sdist 安全路径；路径同时按 POSIX 与 Windows 规则检查，拒绝穿越、重复 ZIP 项、加密项、符号链接与特殊文件。回滚默认 dry-run，拒绝重定向 pip 环境，Windows 控制台采用退出后 helper 安装。发布自动化 **28 passed**；真实构建与 verify 通过（`trusted:false` 表示只证明完整性，不证明来源），并新增 OpenSSL `SHA256SUMS` 分离式签名/公钥验证，签名测试使用临时密钥且不写入仓库，真实 `release sign`/`verify --signature --public-key` CLI 冒烟通过；临时 Windows 环境 helper 回滚结果 `installed:true, exit_code:0`。回滚安装私有暂存副本并使用 `python -I -m pip --isolated`，Windows helper 用 OpenProcess/WaitForSingleObject 等待退出；覆盖失败恢复旧 artifact。CLI 输出统一 UTF-8，修复 GBK 环境非 ASCII 崩溃。
- 2026-11-26 网络白名单：`agentkit/netproxy.py` 实现宿主 Unix socket 代理与沙箱内回环中继；中继只接收最小环境，不继承模型 Key/PAT。`network=false` 保持完全断网，`network=["api.example.com"]` 使用独立网络命名空间，HTTP 校验 URL/Host 且每连接只处理一个请求，HTTPS CONNECT 仅允许 443 并校验 TLS ClientHello SNI；域名解析拒绝非全局地址，限制模式在 bubblewrap 不可用时拒绝启动。Linux 代理/沙箱集成 **22 passed**，覆盖放行域名、拒绝域名、POST 请求体原样转发、CONNECT 同包 ClientHello、SNI 不匹配拒绝、管道后续请求不转发、DNS 重绑定拒绝、中继环境不继承密钥、白名单任务成功、非白名单模型端点阻断、限制网络不可降级、doctor 配置校验与收据记录；Windows 可运行单元测试通过。
- 2026-11-26 外部后端门禁：Windows 全量 **380 passed, 84 skipped**；Linux Python 3.12 + bubblewrap 全量 **462 passed, 2 skipped**；Qoder/OpenCode/Codex 单测与 MCP 契约 **32 passed**；外部后端/沙箱端到端 **30 passed**，覆盖无 AgentKit 模型创建、doctor 外部后端模式、PAT 日志脱敏、预算停止后续跑、builtin→Qoder/OpenCode、Qoder→OpenCode、OpenCode→Codex 和沙箱内执行。Qoder CLI 1.1.98 已核验官方帮助、公开 stream-json 契约与适配器真实参数解析（仅被登录拦截）；当前开发机 CLI 只读检查返回 `Not logged in`，需用户运行 `qodercli login`，Desktop 登录态未自动复用；真实账号任务尚未执行。OpenCode 已核验稳定版源码、CLI 帮助与真实 `debug config` 解析（权限策略原样生效），端到端使用假可执行文件。
- 2026-11-26 Cursor 接入前最终本地门禁：Windows 全量 **430 passed, 84 skipped**（启用真实 Pyright）；Linux Python 3.10 与 3.12 + bubblewrap 均为 **510 passed, 4 skipped**；发布自动化 **26 passed**。wheel/sdist 全新安装、`doctor`、MCP 32 工具、真实 Python/TypeScript LSP、关键模块导入、`twine check` 均通过；依赖审计在升级临时环境 pip 后未发现已知漏洞（未发布的 AgentKit 自身不在 PyPI 漏洞库范围）。构建时工作树为 `git_dirty:true`；后续已创建 DCO 提交 `ae85bf3` 并推送，GitHub Actions 通过。签名与正式发布仍未执行。
- 2026-11-27 Cursor 工人：新增官方 `agent --print --output-format stream-json` 适配、API Key 专用环境映射、独立配置目录、session resume、轮次/时间预算和 Shell/WebFetch/MCP/密钥 deny 策略；不读取登录态、不用 `--force`。另增加显式可选 `transport="sdk"`（`.[cursor]`，官方专有 `cursor-sdk` 1.5.2，不 vendored），使用本地工具白名单、隔离用户配置、session resume、TokenUsage 与按运行 UsageCost，并要求显式模型；SDK 未报告用量时拒绝 token 预算，USD 硬预算仍不支持。Qoder 专用目录改动后 Windows 最终全量 **449 passed, 92 skipped**，Linux Python 3.10 与 3.12 最终全量均为 **537 passed, 4 skipped**；OpenCode V2 与发布签名接入后 Windows 最终全量 **455 passed, 93 skipped**（含真实 Pyright），Linux Python 3.10 与 3.12 最终全量均为 **544 passed, 4 skipped**。中继端口文件启动竞态已修复，Windows 代理回归 **12 passed, 2 skipped** 且竞态用例连续 **20 passed**。SDK/CLI/代理/发布/MCP/手册 Windows 专项 **148 passed, 10 skipped**，Linux SDK 任务与代理专项 **37 passed**，可选 extra 安装导入通过；官方 SDK 1.5.2 在 Linux 以假 Key 创建 agent 时工具白名单被接受并到达 `Invalid User API Key`，未执行真实模型调用。可选 extra 依赖审计在升级临时 pip 后无已知漏洞（AgentKit 自身未发布故不在 PyPI 漏洞库范围）。最终 wheel/sdist 已重建并通过 verify、`twine check`、基础干净安装、doctor、双 LSP、MCP 32 工具/Cursor schema 与 `.[cursor]` 安装导入；最终哈希见 `dist/release-manifest.json`。真实 Cursor API Key 任务尚未执行。
- 2026-11-27 OpenCode V2：新增显式 `version="v2"`，使用官方 `--standalone run --format json`、V2 `permissions/policies`、session resume 与独立数据/缓存/状态目录；默认清除 `OPENCODE_DB`，真实账号登录需显式 `allow_account_login=true`。官方 V2 2.4.2 免登录列出 `opencode/beam-free` 等免费模型；真实最小任务返回 `submitted`，解析 **5,688 输入 / 38 输出 token** 与 session，证明事件契约可用。免费额度错误 `provider.free-limit`/429 映射为 `AK-MODEL-429` 暂停，不绕过限额。Windows OpenCode/MCP/手册专项 **105 passed, 9 skipped**，Linux V2 任务/沙箱/代理专项 **35 passed**；V2 策略经官方二进制验证且不妨碍免费模型列表。
- 2026-11-27 离线评测：Windows direct 模式 **24/24 通过**（3 large + 21 tiny）；worker 24 项与作弊库 14 项均因 `AK-TASK-STATE`（dispatch 仅 Linux）未执行，不能计为失败或通过。Linux 3.12 + bubblewrap 完整离线评测：direct **24/24**、worker **24/24**、作弊库 **14/14 detected**；worker 共 203,508 token、报告成本 0.0221 USD（假模型计价，仅回归口径）。该结果只作固定版本回归证据，不替代真实模型/外部基准。另用真实 `opencode/beam-free` 执行 `ev-add`：官方免费额度返回 429，AgentKit 映射为 `AK-MODEL-429` 暂停，代码未改动且独立测试仍失败；未切换账号/模型绕过限额，真实外部基准仍受额度阻塞。
- 2026-11-27 接入边界：生产平台为 Linux VPS；只接可脚本化的官方 CLI/API/RPC/MCP 编程工具，不接 GUI 自动化、电脑操作工具，也不为需要模拟 Windows 沙箱的工具做兼容层。Windows 仅保留 direct-mode 开发兼容，不再是生产验收门槛。
- 2026-11-27 外部工人评测：`python -m eval.run` 新增 `--backend codex|opencode|qoder|cursor`，外部工人复用同一 TaskSpec、token/USD/时间预算和独立验收；JSON 报告记录 schema、提交/工作树指纹、Python/平台、后端/模型、任务集合、配置哈希、预算与结果哈希，空任务集或任一任务失败返回非零。OpenCode 假工人端到端验证通过；外部评测强制 `[sandbox] mode=required`，报告记录实际沙箱，超时会取消任务并返回失败。真实 Cursor/Qoder/Codex 账号不可用，尚未完成真实外部基准。
- 2026-11-27 保存登录态授权：新增用户级 `[security] allow_saved_credentials=true`，项目配置不能伪造 `_user_security` 或自行开启；Qoder 保存登录、OpenCode `allow_account_login=true` 与仓库外 Qoder `config_dir` 默认拒绝，PAT/API Key 路径保持可用。Qoder 专用 `key_env` 显式映射到官方 PAT 变量，缺失时允许标准 PAT 回退但不会回退到保存登录态；`doctor` 显示授权与认证准备状态。Windows 全量 **463 passed, 94 skipped**；Linux Python 3.10/3.12 分组全量均为 **544 passed, 13 skipped**；该改动收紧默认值，但不替代独立凭证 broker。
- 2026-11-27 凭证与评测边界加固：提交 `79f65d1` 将用户配置改为环境快照，worker 基础环境改为白名单且只注入当前后端密钥；Qoder/Cursor 后端状态目录拒绝整仓、仓库祖先、`.git`、`.agentkit` 和受版本控制目录，相对路径统一按仓库根解析。外部评测强制 bubblewrap、记录实际沙箱并取消超时任务；提交 `640a166` 补齐“等待期间越过截止时间后完成”仍必须判失败的竞态回归。GitHub Actions Run `46043378003`（`79f65d1`）：Linux Python 3.10/3.12 各 **568 passed, 3 skipped**，Windows direct **473 passed, 98 skipped**；最终 Run `46044774691`（`640a166`）：Linux Python 3.10/3.12 各 **569 passed, 3 skipped**，Windows direct **474 passed, 98 skipped**。本机完整 Linux 3.12 + bubblewrap **567 passed, 4 skipped**，特权容器端到端 **19 passed**，发布自动化 **28 passed**。最终 `640a166` wheel/sdist 全新安装、doctor、release verify、MCP 32 工具与 `twine check` 均通过；wheel SHA-256 `675ec462674514103ad431bc8499a21c8679adb2aa17b8cef63a53e84fc38939`（223,348 字节），sdist SHA-256 `b036d1a1712c794330b4fdf8e96f0c5efd4586764a61c79f01a70784b6077001`（296,961 字节）。这不替代独立凭证 broker，真实外部账号基准仍未完成。
- 2026-11-27 CI 发布门禁：提交 `1e62f8e` 新增独立 Linux release job，从干净 checkout 构建 wheel/sdist、执行 `agentkit release verify` 与 `twine check`，并上传保留 14 天的 Actions artifact，不发布、不部署。提交 `e1b9160` 进一步在全新虚拟环境分别安装 wheel/sdist、断言导入来自 site-packages 并运行 doctor。Run `46046124924` 的 release job 已成功；下载工件再次校验通过，wheel SHA-256 `a4365a54d1eb09e7c838cd0dc6c71d7f01712531867ac4eb0350d2ffaec47868`（222,416 字节），sdist SHA-256 `e9c2d5166bd0a004adab96ce841a5b780890468c861761fcd3e44b0c13e6343e`（293,159 字节）。
- 2026-11-27 安装验收与真实 OpenCode：提交 `60b31f7` 修复 `eval/llms_check.py` 在 GBK locale 下读取 UTF-8 `llms.txt` 崩溃，并对非 UTF-8 子进程输出做替换解码；Windows/Linux 编码回归通过。最终 Run `46047843041`：Linux Python 3.10/3.12 各 **571 passed, 3 skipped**，Windows direct **475 passed, 99 skipped**。OpenCode V2 2.4.2 通过官方 npm 平台包（SHA-512 校验）装入一次性特权容器，免登录列出 10 个免费模型；真实 `ev-add` 使用 `opencode/beam-free` 返回 429，AgentKit 映射为 `AK-MODEL-429` 并暂停，记录 **11,581 worker token / 0 USD / bwrap**，未切账号、未换模型、未绕过限额。真实外部基准仍被额度阻塞。临时环境升级 pip 26.3 后执行 `pip-audit`：未发现已知漏洞；AgentKit 自身尚未发布到 PyPI，不在漏洞库审计范围。
- 2026-11-28 Runtime 元数据第一阶段：新增版本化 `BackendCapabilities`，builtin/Codex/OpenCode/Qoder/Cursor CLI/Cursor SDK 显式声明流式、恢复、审批、Diff、OAuth/API Key、usage/cost/Credits 与取消能力；未声明能力保守为 false。能力快照写入任务证据并通过 `agentkit://capabilities` 公开。Event 新增可选 `session_id/turn_id/item_id`，保留 `run_id` 作为任务日志流；builtin 与外部后端在原生 ID 可用时保留，否则生成稳定本地关联 ID。协议/能力/MCP/后端专项 **81 passed**，Linux bubblewrap 任务端到端 **2 passed**；Windows 全量 **483 passed, 97 skipped**，Linux 3.12 + bubblewrap 全量 **576 passed, 4 skipped**；实际 doctor 与 MCP capabilities stdio 冒烟通过。独立复核后修正 Codex 原生 `session_resume=false`（任务续跑仍靠 worktree/diff）、turn 级 usage 不继承旧 item，并额外公开 Cursor CLI/SDK 两个能力变体。该阶段不替换 CLI、不引入 Sandbox Provider 或凭证 broker。
- 2026-11-28 Sandbox 生命周期元数据：新增版本化 `SandboxCapabilities`/`SandboxStatus`，bubblewrap 保守声明 Git/文件快照与 shared/isolated/allowlist 网络模式，pause/resume/fork/完整磁盘/内存快照均为 false；任务在 create/schedule/run/verify/final/clean 记录 pending→prepared→running→verifying→completed/failed/cancelled/destroyed，MCP capabilities 资源公开沙箱模式与能力。修复了 schedule 持锁时再次加锁的 Windows 死锁回归；协议/MCP/沙箱专项 **25 passed**，Linux bubblewrap 任务与沙箱 **12 passed**。该阶段不重写 Provider，也不把 worktree/checkpoint 冒充完整 Sandbox 快照。
- 2026-11-28 凭证授权元数据：新增 `CredentialGrant`/`CredentialBinding`/`CredentialRevocation`/`CredentialAudit` 协议与 `agentkit/credentials.py` 持久化 API；只记录环境变量名/认证目录、provider/backend、scope、task/run/session 绑定、撤销与审计，不存密钥值。文件写入 `.agentkit/state/credentials/` 并使用 0600 权限与跨进程锁；支持签发、绑定、撤销、过期检查、backend 一致性校验和追加审计。Windows/Linux 协议与存储专项各 **15 passed**。本阶段只建立授权元数据，尚不改变现有密钥注入，也不实现强 broker 或共享账号池。
- 2026-11-28 凭证授权/撤销强制第一阶段：任务 create 签发 Grant/Binding，resume/handoff 在凭证变化时关闭旧 Binding 并重绑；schedule 在密钥注入前拒绝 revoked/expired/配置漂移，worker 启动前再次校验；used/closed/denied 审计由宿主侧 schedule/finalize 写入，bubblewrap 内不写凭证仓库。Windows 凭证/协议/发布专项 **59 passed**，Linux Codex/OpenCode/Qoder/Cursor 任务端到端 **33 passed**。该阶段不改变现有密钥注入，也不宣称 CLI 进程自身无法读取其 provider 凭证；强 broker/进程隔离仍留在任务 #8。
- 2026-11-28 验收凭证隔离：worker 结束后、独立验收前清除 builtin 模型与 Codex/OpenCode/Qoder/Cursor 配置的全部 Key/PAT 环境变量；新增真实 Codex 假工人 E2E，验收命令显式断言 `CODEX_TEST_KEY` 不存在且修复后通过。Linux 凭证隔离 E2E **2 passed**，凭证/协议专项 **31 passed**。该层防止 provider 凭证进入验收/构建子进程，但不改变 CLI 自身必须持有 provider 凭证的事实。
- 2026-11-28 凭证撤销 CLI：新增 `agentkit credential show TASK_ID|cg_…|cb_…` 与 `credential revoke cg_…|cb_…`，前者只展示 Grant/Binding/active 元数据，后者写入撤销与审计；目标用 ID 前缀消歧，命令不接收也不输出密钥值。同步 README、PRD 与生成手册，并通过等义压缩保持完整手册低于 5000 token；凭证/CLI/手册专项 **101 passed**。MCP 新增 `agentkit_credential_show`/`agentkit_credential_revoke`，工具总数 34，端到端查看→撤销→再查看回归通过；MCP/凭证/手册专项 **99 passed**。
- 2026-11-28 成本优化 Skill：创建并验证通用 `cost-efficient-ai-development`，按 TaskRisk、ModelProfile、verified success 与每成功任务成本路由，不绑定品牌；包含路由/评测参考、任务书/记录模板和确定性评分脚本。Skill 已随 `agentkit/skills/` 纳入 wheel/sdist package data，并加入 release 必需文件校验与结构/脚本 CI 测试；Qoder 已自动发现，Codex 兼容性仍标注为待实测。
- 2026-11-28 主管进程凭证隔离：Linux scheduler 通过继承 FD 将选中 provider Key/PAT 传给 `_task-run`，不写入 worker 主管进程的 `os.environ`；后端适配器只把值注入官方 CLI 子进程。Grant/Binding 作为 sandbox 内授权事实，不再依赖已被移除的环境变量判断配置漂移；无凭证接力会关闭并清空旧 Binding。Codex 假工人直接读取 `/proc/<父进程>/environ`，断言父进程无 `CODEX_TEST_KEY=`，同时自身子进程持有 Key。Linux builtin/外部工人/凭证专项 **76 passed**，Windows 可移植专项 **74 passed, 26 skipped**。该层不宣称 CLI 自身无法读取自己的 provider 凭证，也不替代独立 broker。
- 2026-11-28 原生路由契约：新增 `TaskRisk`、`ModelProfile`、`RoutingDecision` 与 `agentkit.router`，按复杂度、错误影响范围、必需能力、实测样本量、保守成功率与每成功任务成本选择模型；provisional/样本不足/能力不足/无成本证据的档案不会入选。角色拓扑只依赖风险，不依赖品牌；GoalSpec `constraints.risk` 已接入初始路由与能力失败升级，`task create` 直建仍保留人工选模型；MCP 新增只读 `agentkit_route`，主管 Agent 可直接提交 TaskRisk/ModelProfile 获取 RoutingDecision，工具总数 35；MCP 工具提交 `d525fb5` 的 Run `46074176766` 亦全部通过；Goal 路由提交 `6c84d33` 的 Run `46076036856` 全部通过。GitHub Actions Run `46073052493`：Linux Python 3.10/3.12、Windows direct 与 release job 全部通过。最终 `6c84d33` wheel/sdist 已通过 release verify、`twine check` 与全新 venv 安装冒烟：wheel/sdist 均能导入 Goal/Router、读取打包 Skill、运行 doctor、列出 MCP 35 工具并实际调用 `agentkit_route`；wheel SHA-256 `32f100604a67264a38ec66db6e7f6c83be2e88dcc758fe74c14f03ef84b7c4d1`（248,866 字节），sdist SHA-256 `6a812f61ab2b0ef9368ffad434e4c0d62efee3ad4487b160f745662cf9c1c031`（329,024 字节）。最终 wheel 在升级 pip 26.3 的全新 venv 中执行 `pip-audit`，未发现已知漏洞；AgentKit 自身尚未发布到 PyPI，不在漏洞库范围。Linux 3.12 全新 venv 再次安装最终 wheel，Router/Skill 隔离导入与 doctor healthy 通过。
