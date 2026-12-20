# HANDOVER — agentkit 状态与未完成任务（2026-12-19 交接）

> 给接手的编程工具/模型：先读本文件，再读 `AGENTS.md` 和 `README.md`，然后按「未完成队列」顺序开工。
> 仓库：https://github.com/tangniutt/agentkit （public），分支 `main`。

## 当前状态（已完成、已推送）

- 最新版本 **0.3.84**（本文件按队列进度更新，最终以 `docs/STATUS.md`、Git tag 和真实 CI 为准）。「升级队列（2026-12-21 owner 定稿）」第 0 片 + 后续 1–6 项已全部代码落地（0.3.78–0.3.84，新行为一律默认关、关闭时输出逐字节不变）；尚待：0.3.78 之后各版的真实 GitHub CI 回写，以及 owner 侧 benchmark 基础设施（网关凭据 + Docker 评测主机），真实分臂数据出来前不开任何 default-on。
- 队列第 1 片已发到 0.3.54，第 2 片 default-deny 已发到 0.3.56，第 3 片 HMAC 验收隔离已发到 0.3.59；0.3.57/0.3.58 的 CI 红已由 0.3.58/0.3.59 修复，历史 tag 保留未改写。
- 0.3.59 真实 GitHub CI（run `50518130962`）：Linux Python 3.10/3.12 均 **2171 passed / 0 failed / 3 skipped**，release success，整体 success。
- Windows direct job 仍有平台失败，但 `continue-on-error`，**明确不在当前范围内**，不要顺手修，除非 owner 另行决定。
- 第 4 片（0.3.60）已落地真实 benchmark harness 与测试；本机无真实网关凭据、Docker daemon 不可用，因此尚未产生真实运行报告，禁止用 fake-run 结果代替。
- 第 5 片（0.3.61）已把 task-ranked code zone 接入 pack，但默认预算 0 保持关闭；真实 benchmark 报告出现前不要打开新的 default-on。
- 队列第 6 项（低优先）已开始：advisory fast checks 已发到 0.3.63（CI run `50529611152` 全绿），short plan step 已发到 0.3.64（CI run `50535896401` Linux 3.10/3.12 均 2201 passed / 0 failed / 3 skipped，release success）；刹车 resume 后不重新触发已发到 0.3.76（CI run `50565230753` Linux 3.10/3.12 均 2258 passed / 0 failed / 3 skipped，全绿）；external steer 已发到 0.3.77（CI run `50566546019` Linux 3.10/3.12 均 2263 passed / 0 failed / 3 skipped，全绿）；原有队列 6 项全部完成，「新增队列」S1.1→S4.2 已全部完成。
- 新增队列 S1.1 已发到 0.3.65：宿主无关快照写入器 + 白名单脱敏 + 原子写，真实 Linux CI run `50557540158` 全绿（2212 passed / 3 skipped）。S1.2 已发到 0.3.66：needs-you 排序与双阈值 stale 标记，真实 Linux CI run `50559101315` 全绿。owner 的修正案 `b4a3e98` 已并入，面板交付物固定为仓库 `dashboard/` 静态站。
- 新增队列 S1.3–S4.1 的真实 Linux CI 依次全绿：0.3.67 `50560241277`、0.3.68 `50560410734`、0.3.69 `50560496253`、0.3.70 `50560627524`、0.3.71 `50560758548`。0.3.72 曾红（arbiter 源断言），0.3.75 `50562226343` Linux 3.10/3.12 与 release 全绿；0.3.73/0.3.74 的红是同一断言加已有竞态，0.3.75 已覆盖。

### 最近落地的关键能力（0.3.44–0.3.52）

- 0.3.44 P0-B 自验收屏障：worker 环境带 `AGENTKIT_WORKER_TASK`，worker 不能验收自己（`AK-SELF-ACCEPT`）。这是第一道屏障，HMAC 隔离是后续队列项。
- 0.3.45 P0-A `trusted_git()`：防 git fsmonitor 类注入。
- 0.3.46 CI 门：release `needs: test`、fail-fast 关、userns 放宽、checkout 拉全历史+tags。
- 0.3.47 P1 安全加固（26/26 管理员验证）。
- 0.3.48 CI 根因修复：沙箱内 repo 只读导致验收无法 `git worktree add`，改为 `_materialize_tree`/`_prepare_clean_tree` 在沙箱内铺干净树。Linux 失败 64→12。
- 0.3.49 overview 手册帽修复、eval seed 重生成。
- 0.3.50 m2 八个失败修复：explore watchdog 被 evidence-pack resume 标志误关（`changed_once` 现在要求真实 diff 指纹）、context compaction 第二遍丢 folded-stub 头预览、fake model marker 按最早出现 tie-break、4 条过期 m2 断言更新到现行契约（逐条点名，无一删除/skip）。
- 0.3.51 **per-task 轮次上限**：`task create/resume --max-rounds N`（不设 = 无上限）；到达上限时跑完当前工具轮，然后以可恢复状态 `AK-TURN-LIMIT` 停下；resume 给新的每段预算，可覆盖上限。builtin worker、claude_code backend、external brake observer 三处都强制执行；status/report 显示 `max_rounds`+`segment_rounds`。派发默认值按任务等级：简单 ~80、普通 ~200、大型 ~400。无编辑刹车 15/25 保留。
- 0.3.52 c12 feedback hint 优先级（feedback hint 压过 truncation read hint）、eval seed `max_tag`/`--up-to` 固定（修「每次发版 seed 复现就坏」的设计缺陷）、tomli fallback（py3.10）。

### 更早的结构（0.3.0–0.3.43，已完成，不要重做）

结构顺序已全部落地：安全 → 状态机 → Executor 门 → provenance/promote → context arbiter → one-pipeline 统一 → eval corpus。prompt 调度器（pack）分区预算：project 300、skills 1200、docs 1200、decisions 600、procedures 200、memory 800、resume 1500；must-first 填充。memory 召回 RRF k=60 词法；helped 只记录、boost 已测拒绝。刹车在真实派发中已生效（steer-record@15 / hard-stop@25）。已测并拒绝/关闭：floating zone caps、IDF demotion、semantic arm、helped boost——不要在没有新证据时重开。pack 健康度：must dropped 0、noise 0%、均值约 1300 tok。

## 未完成队列（按顺序做，一片一片来）

> 方括号是回写进度；正文保留原始验收要求，便于复核当时为什么这样定。

### 1. [DONE 0.3.54] `--effort` 思考强度控制 + auto_memory CI 失败

这是交接时正在做的一片。已尝试多次，全部死于基础设施（免费模型渠道额度/报错），**没有任何产品代码改动落地**；唯一残留是一个只有 placeholder 的 `tests/test_effort.py` 草稿，未提交，可弃可重写。

要做的事：

- 给任务加思考强度控制 `--effort low|medium|high`（owner 2026-12-18 提出）：Claude Code backend 透传 `--effort`；builtin worker 传 `reasoning_effort`；默认不设（unset = 现行行为）。需要实测上游是否真的认这个参数，不要只看单测。status/report 应能看到任务的 effort 设置。resume 时可覆盖。
- 同时修 `tests/test_m2_tasks.py::test_auto_memory_records_results` 的 KeyError `'verdict'`：先复现，修产品代码；除非测试编码的是旧的错误行为——若是，必须点名说明再改断言。**永远不要删除或 skip 失败的测试来变绿。**
- 验收：`python -m pytest tests/test_effort.py tests/test_m2_tasks.py -q` 全绿（test_effort.py 需新建真实测试），且全量测试无新增回归；推上去后看真实 CI，Linux 应到 0–1 个失败（duty_officer flake 可能还在）。

### 2. [DONE 0.3.56] 状态机 / provenance default-deny

外部智能模型评审 v0.3.42 的遗留项（owner 2026-12-17 转交，已验证接受）。锚点（对 0.3.48 代码核对过，行号动手前复核）：

- `agentkit/tasks.py` `decide(root, tid, accept, ..., actor="human")`：默认 actor 是 `human`，调用方忘了传 `actor=` 就静默获得验收 `needs_review` 的权力。改默认拒绝：去掉默认（必填关键字）或默认 `"system"`；审计所有调用点（cli、plans、groups/scheduler、direct）传真实 actor；CLI 人工验收仍是 human，因为确实是人跑的。
- `agentkit/plans.py` plan runner 传 `actor="human" if confirm_only else "system"`：plan 冒充人类。给 plan 独立 actor + 窄 TRANSITIONS 边（confirm-only integration：needs_review+no_diff+全检查过 → accepted），或走 `system` 并在 `decide()` 里查同样的窄条件。无论哪种，state-event 日志必须显示是 plan 不是 human。
- `agentkit/statemachine.py` `transition(..., frm=None)`：调用方传源状态可绕过 `derive_state(task)`；被拒任务传 `frm=PASSED` 不能变可验收。`frm` 只能收窄（legacy verdict 记录）不能放宽；终态/被拒状态不许被 `frm` 覆盖；能删就删。
- `agentkit/provenance.py`：无 provenance 记录被当 `promoted`（legacy）= default-allow。提供一次性 legacy 迁移（把既有输出显式标记 promoted 并写事件），迁移后无记录 = provisional，永不 promoted。
- `agentkit/pack.py` memory/procedures floor：未打分条目（`r is None`）被全量 L2 放行，弱打分条目反而被丢——floor 对未打分是反的。未打分不能压过弱打分；倾向只给 index line。must/decisions/index lines 不动；drop/admit 原因记进 manifest（像 `below-floor` 那样）。**这是行为变更，要靠 pack-audit 数据说话**：若 fixture 显示 must 内容丢失，停下来报告，不要盲发。
- Curator 路径：核查 curator 能否从未验收任务写 trusted/promoted memory（评审声称，未验证——先查 `agentkit/curator.py` + `tasks.learn` 调用点再决定修法，不要假设）。另外 curator guard 目前只是 eval 脚本、**没有接进 curator apply**，在这片里接上。
- 新建 `tests/test_default_deny.py`（baseline 不存在，验收天然 baseline-failing）：覆盖 decide 无 actor 不能验收 needs_review、plan confirm-only 验收在日志里显示 plan、frm 不能复活被拒任务、无 provenance 记录不等于 promoted、未打分条目不压弱打分。
- 手册/docs 同步 actor 默认值说明；手册 token 预算是硬基线（full <5000、overview <1900、per-command <450）——改措辞，永不抬预算。
- 不要动刹车阈值、轮次逻辑、派发路由；不要削弱 P0-B 屏障和 P0-A trusted_git。

歧义政策：legacy 记录真实状态/信任不可知时，保留访问但打标签（迁移事件），永不静默升级信任。去掉默认值弄坏内部调用方时，修调用方传真实 actor，不要把宽松默认值加回去让测试过。

### 3. [DONE 0.3.59] HMAC 验收隔离

P0-B（0.3.44）只是第一道屏障。下一步用 HMAC 做验收隔离：验收凭据与 worker 环境隔离，worker 即使读到自己的任务信息也伪造不了验收。设计时先看 0.3.44 的 `AGENTKIT_WORKER_TASK`/`AK-SELF-ACCEPT` 实现，在其上加，不要推倒。

### 4. [DONE 0.3.60 — harness only; real run still needs owner gateway/Docker] 真实模型 benchmark

外部评审结论（已接受）：现有 eval 证据太薄（heldout 5、token 未计量、16 条 brief 含答案、fake-model harness 感受不到上下文价值）。在 benchmark 存在之前，**冻结新的测量脚本/miner/curator 功能**。benchmark 形状：SWE-bench Lite 30–50 题 ×3，计量 token。default-on 类决策等 benchmark 数据，不要引现有 corpus 当定论。

### 5. [DONE 0.3.61 — opt-in only; default-on waits for benchmark] 任务排序的代码区进 pack

pack 目前不带任务相关的代码上下文，被怀疑是长任务跑很多轮的主因。`evidence.rank` 已有 recall@5 0.854（BM25 0.750），但还没接进 pack。在 benchmark 之后把 task-ranked code zone 接入，并用 benchmark 验证。

### 6. [DONE 0.3.77, low priority] 之后（低优先）

test selection / 快速反馈 — [DONE 0.3.63, advisory fast checks] `task create --fast-check CMD` 只给 worker 快速反馈，不进验收；真实 Linux CI run `50529611152` 全绿。短 plan step — [DONE 0.3.64] plan 限制为 ≤3 行、≤600 字符的编号短计划，超长 fail closed，不静默截断；真实 Linux CI run `50535896401` 全绿。刹车 resume 后不重新触发的问题（citail2/citail3 观察到）— [DONE 0.3.76，CI run `50565230753` 全绿] 刹车停止后 resume 注入显式变更指令，同一 episode 的刹车提醒只发一次；未动阈值/轮次/路由。external steer — [DONE 0.3.77，CI run `50566546019` 全绿] 外部刹车提醒可经主管 queue channel 写入任务 goal/steering 供下一分段使用，仍不注入运行中外部会话、不授予任何验收/合并/发布权限。

## 工作规矩（owner 定，不要违反）

- **一片一片做**：每片一个主题。一片里塞四类失败是派发错误（亲历：480 轮才收窄）。做完一片、验证一片、再开下一片。
- **验收看真实证据**：worker 自报计数为零；独立重跑测试；推上去后看真实 GitHub CI 说话，不看本地绿就宣布完成（亲历：CI 红了约 60 次没人看）。守卫类功能要在真实派发路径里验证真的触发，不能只信单测/接线（亲历：刹车接了线但配置默认值缺失，静默失效两个版本）。
- **永不删除/skip 失败测试变绿**；改断言必须点名说明旧断言为什么错。
- 手册 token 预算硬基线：full <5000、overview <1900、per-command <450——改措辞，永不抬预算。
- 错误码进 `events.py` + `docs/errors.md`；只用 MIT/Apache/BSD 依赖；无遥测、无密钥进仓。
- 验收 check 脚本按 cwd/worktree 解析路径，绝不硬编码主仓库绝对路径（派发时会被 `AK-CHECK-MAIN-REPO` 拦截）。
- scope 冻结在 baseline M-01..M-22，除非 owner 直接下令。
- 发版包**不含** memory 条目（owner 2026-12-17 确认是故意的）；memory 在各项目自己的 store 里，靠 export/import 搬。
- 思考强度按阶段（owner 2026-12-19）：设计/规划/流程类用最强模型 + 思考拉满，一次要最佳方案；编码类用适合长任务的编码模型 + 中等思考（想太多 = 干活慢）。
- 轮次上限按等级设（简单 ~80 / 普通 ~200 / 大型 ~400），上限是可恢复检查点不是杀进程；无编辑刹车 15/25 保留，至少攒够 5 次停止数据再谈调阈值。
- 核心哲学（owner 2026-12-12）：众多小功能都是为给模型喂最高质量上下文；多数不能简单砍，但任何一个都可能变死重/反噬/重组后更好——靠测量定，不靠推理；任何删除提议必须回答「丢什么上下文、用什么替代」。
- 单任务与组任务流程应（近乎）相同：组 = 多个单任务并发（owner 前提）。

## 发版流程（每片落地时）

1. 改代码 + 测试，本地全量 pytest（注意：本地无 bubblewrap 时 sandbox 类测试会 skip，4–8 个本地环境失败是基线假象，用 stash 对比确认不是你引入的）。
2. bump 版本：`agentkit/__init__.py` + `pyproject.toml` 同步。
3. `CHANGELOG.md` 在 `# Changelog` 标题后插入新条目（亲历：插入曾静默失败丢了 27 条，写完必须回读确认条目真的在）。
4. `git add -A && git commit -s`（Signed-off-by trailer，不是 GPG——本机无 GPG key），打 tag `vX.Y.Z`，push main + tag。
5. 看真实 CI（约 13 分钟）：`gh run list` 找 run，失败看 `gh run view <id> --log-failed`。CI 红了就修，不要带着红发下一片。
6. 推送只跟版本 bump 打包一起，不裸推半成品。

## 环境备忘

- Python 测试用仓库 venv 或系统 python3.10+；py3.10 需要 tomli fallback（0.3.52 已加）。
- eval seed 测试需要完整 git 历史 + tags（CI checkout 已配 fetch-depth 0）；在没有 tags 的浅克隆/快照里 seed 测试必挂，那是环境问题不是代码问题。
- 验收命令里不要用 `~`（verifier 会换 HOME）。
- 免费模型渠道（DeepSeek/Gemini 免费额度等）经常整片整片地死于额度/429——那是基础设施问题，不是能力结论；换渠道或等重置，不要因为渠道死就改设计。

---

交接人：Muse（2026-12-19）。owner 满意当前自修复状态（「继续推进吧」），无固定终点：measure → fix → measure 持续打磨。

---

## 新增队列（2026-12-20，owner 批准）— 老板视图 + Mira 借鉴吸收

先做完手头收尾（当前小项清完、CI 绿、STATUS 更新），再按本节开工。设计与步骤已定稿，不要重新设计：

- `docs/owner-dashboard-design.md` — 融合设计文档（Mira 借鉴取舍、needs-you 语义、数据新鲜度纪律、status --json 字段、情绪价值边界）。其中拍板清单第 1 项 owner 已定：外部员工先干完收尾再做新任务；S1/S2 主管侧步骤同样交给你做（见步骤表交付方式，owner 2026-12-20 决定全部推上来由你继续）。
- `docs/owner-dashboard-steps.md` — 10 步执行表（S1.1–S1.4 面板二期、S2.1–S2.2 巡逻提醒、S3.1–S3.2 role_line、S4.1–S4.2 status --json），每步有验收标准与独立验证方式。顺序执行，一步一片、带版本号落地（S1/S2 若纯主管侧脚本无产品代码，可不发版但要提交+测试）。
- `docs/mira-borrow-tasks.md` — 任务来源与背景（Mira 拆解结论、借什么不借什么）。

硬边界（设计文档已写，重复强调）：面板只展示+叫主管，永不授予合并/发布/验收权限；数据必须显示年龄与 verified_by，宁可显旧不可装新；接力上限已砍，不要做；role_line 主管写、工人永不自述；status --json 禁导出任何密钥/凭据/env/未脱敏 prompt。benchmark 门已过（0.3.60 框架 + 0.3.61 代码区），S3/S4 可直接按顺序做。

### 修正案（2026-12-20，owner 批准）— 面板可移植
面板不能绑死 Muse Space/主聊天：交付物为仓库 `dashboard/` 静态站 + 同目录 JSON，快照路径可配置、JSON 无 Muse 字段，"叫主管"做适配器（验收过本地 mock webhook），自建只绑 localhost/Tailscale 或 Basic Auth，S1.3 加零 Muse 运行时可移植验收。细节见 `docs/owner-dashboard-steps.md` 末尾修正案。其余设计与步骤不变。

S1.1 快照写入器 — [DONE 0.3.65，CI run `50557540158` 全绿] `agentkit.dashboard_cli` 原子写 `dashboard-snapshot/v1`，白名单字段、强制 verified_by 与年龄档位，密钥/宿主路径/chat ID/goal ID 零泄漏。
S1.2 needs-you 排序 — [DONE 0.3.66，CI run `50559101315` 全绿] `awaiting_owner → awaiting_manager → stale → done`，running 与 dispatchable=false 排除；stale 子标记用 >3h/>24h，不等于 >45m/>2h 徽章。
S1.3 静态面板 — [DONE 0.3.67，CI run `50560241277` 全绿] 仓库 `dashboard/` 纯静态站读同目录快照，`?snapshot=` 可配；年龄/verified_by 取自快照、徽章三档与已落地链条带齐备，手机视口截图与干净目录 http.server 可移植验收通过。
S1.4 叫主管适配器 — [DONE 0.3.68，CI run `50560410734` 全绿] 固定 payload 经 webhook/outbox/Muse 桥分发，桥只绑 loopback；浏览器真点击过本地 mock webhook，重复点击被拦、失败有提示。
S2.1 重复文件检测 — [DONE 0.3.69，CI run `50560496253` 全绿] 近 24h 活跃片改动路径重叠 → 一条 `duplicate_work` 提醒，proxy 标记，只提醒不改契约。
S2.2 危险命令扫描 — [DONE 0.3.70，CI run `50560627524` 全绿] 规则 ID + 脱敏片段，历史回放误报 <15%，3 次无事故降 log_only；CLI JSON 报告与全量夹具通过。
S3.1 role_line 冻结 — [DONE 0.3.71，CI run `50560758548` 全绿] 主管写 ≤120 字动词+范围，`task create --role-line` 存 `role_hash`/`contract_sha256`，改文本或契约即失效；工人不自述。
S3.2 pack 头部注入 — [DONE 0.3.75，CI run `50562226343` 全绿；0.3.72 CI 红已修] `=== ROLE (manager-set) ===` 头部输出，不进 zone、零预算消耗，无 role 时 pack 不变；头部改用列表字面量，保留单一 arbiter 渲染追加点。
S4.1 status --json v1 — [DONE 0.3.73，CI run `50561868527` 红；0.3.75 已覆盖] `agentkit status` 输出版本化信封，白名单字段 + verified_by + 年龄，密钥/env/prompt/宿主标识零泄漏；手册预算未抬高。
S4.2 面板换源 — [DONE 0.3.74，CI run `50562040167` 红；0.3.75 已覆盖] `?source=status` 读 `status --json`，徽章/链条带不变，CLI 与面板 needs_you 顺序/staleness 零差异。新增队列 10 步全部完成，真实 CI 已逐片回写。

## 升级队列（2026-12-21 owner 定稿，聪明模型接手前先读）

需求链定稿：模糊需求 → grilling 盘问（先查仓库，代码能答的不问 owner）
→ sharpen 深入理解 → reframe 对齐术语 → 复述 → **owner 确认**
→ to-spec → to-tickets 分片 → 派活。小活跳过全链直派（分级路由）。
sharpen 在确认之前：其新增需求会在复述时摊给 owner 批准；
确认后的意图不可变、版本化，下游只能引用不能改写。
来源：pstack（Lauren Tan/土豆姐）+ mattpocock/skills（均 MIT，
保留出处）；Arena GPT-6.3 评审已融合（seat 元数据、契约图预检、
五档路由、correct 长期价值最高、benchmark 算力匹配+独立 oracle）。

### [DONE 0.3.78 — 代码侧；InstaBox Docker 主机待 owner 准备] 第 0 片：benchmark 试点前置（全量 40×3 之前必须修）
- 仓库缓存预克隆+基线 checkout 校验；缓存缺失记 infra 失败不记工人失败
  （试点 5 题 2 题死于克隆/checkout）。
- token 计量对账：measured_runs>0 而 tokens=0 必须响亮失败，不许报 0。
- Docker 评测环境（试 InstaBox）；无评测则 resolved 保持 unmeasured，
  禁止用工人自报代替。试点结果永远 incomplete，不冒充正式 benchmark。

### 后续（每项默认关，benchmark 分臂证明价值才开）
1. [DONE 0.3.79 — 默认关、只记录；真实分臂数据待 owner 网关/Docker] 五档路由 Direct/Investigate/Clarify/Plan/Design + 遥测；
   benchmark 臂算力匹配，用独立 oracle 不用自家验收门自证。
2. [DONE 0.3.80 — 默认关；仲裁器 seat gate，default-on 待 benchmark] SKILL.md seat 元数据，调度器强制主管 skill 不进工人包；
   工人最多挂一个程序 skill，skills zone 实际 200-400 tok（1200 是天花板）。
3. [DONE 0.3.81 — 默认关；to-spec/驳回单条 sharpen 待后续] intake 链落地：查仓库→盘问→sharpen→术语→复述→owner 确认门
   →不可变意图记录；sharpen/spec 步走强模型，每步 token 成本入账。
4. [DONE 0.3.82 — 默认关；集成检查未进沙箱] to-spec（按复杂度条件触发）→ to-tickets 契约图规划器
   +确定性预检（依赖无环、写冲突、每票验收）+组级集成验收。
5. [DONE 0.3.83 — 默认关；脚本 30s 超时、handoff/v2 消费者未切换] 实施短板：create-verification-skill（项目验证脚本，补 pytest 单腿）、
   tdd 证据机制（旧代码红且原因对、新代码绿、记录证据）、handoff 标准化。
6. [DONE 0.3.84 — 默认关；架构扫描按原文推迟到真实 benchmark 数据之后，未实现] 复盘闭环：correct 机制化（错误类出现两次→结构性守卫任务，文档最后）、
   retro 产出假设不产出记忆、no-prose 盲测消融；架构扫描等 benchmark 后。
   落地：`agentkit/retro.py`；`[retro] correct=true` 时同一错误类（错误码@组件 / 反作弊 flag / 刹车）
   出现在 ≥2 个不同任务 → `.agentkit/corrections/cp_<hash>.json` 一份草稿（守卫/测试→修复→文档最后，
   从不派发、从不验收、同类只提一次）；`[retro] hypotheses=true` 时 `agentkit feedback --retro ID`
   把任务/组变成可证伪假设 {claim, evidence, how_to_test, status: untested}，只读，不写记忆/provenance/
   scratchpad；`eval/swebench_lite_bench.py --arm-preset no-prose --blind --blind-key K` 盲标签分臂，
   `compare --keys K` 才揭盲。**架构扫描（architecture scan）明确推迟**：等真实 benchmark 分臂数据再设计，
   不要先做。

### 纪律（不变）
- 范围冻结 M-01..M-22，owner 直接命令除外；pytest 绿才合并；
  手册预算硬顶（full <5000、overview <1900、per-command <450），
  只能删词不能涨预算；不删/不 skip 失败测试；错误码进 events.py
  + docs/errors.md；MIT/Apache/BSD only；无遥测/无密钥；
  发布包不含记忆；Windows 失败不在范围内。
