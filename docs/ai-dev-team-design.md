# AI 研发团队（AI Development Team）整合设计

- 状态：设计提案，待用户 / 维护者确认后再实施；配套基线变更登记草案见第 7 节。
- 来源：用户提供的《云端 AI 编程平台：AI 软件研发团队架构设计与整合需求》（2026-12-02，下称「团队蓝图」）、本仓库现状核查（origin/main @ dbd18c7）、四个开源 skills 仓库调研（见 `docs/ai-dev-team-research.md`）。

## 1. 结论先行

- 落地形态：**以随工具分发的内置 skills 包为主**（沿用 `agentkit/skills/` 已有先例——`cost-efficient-ai-development` 已作为 package-data 随包分发），引擎只加三个小钩子（第 5 节）；**不做团队管理界面，不另建平台**。
- 为什么是 skills 而不是引擎功能：AgentKit 的定位是「主管 AI 在引擎之外，引擎提供执行、隔离与独立验收」。团队组织、角色分工、阶段流程都是主管侧的智能与纪律，正是 Agent Skills 开放规范的适用面；塞进引擎会把执行层撑僵，也违背仓库的范围冻结规矩。
- 团队规模随项目缩放：小项目不组建全套团队（见第 3.3 节分级），避免流程比代码还重。

## 2. 现状对照（团队蓝图逐节）

| 蓝图章节 | AgentKit 现状 | 判定 |
| --- | --- | --- |
| 二、团队组织架构（总管/总架构师/专业架构师/开发/技术负责人/测试/审查/验收） | 只有「工人」一种执行角色，总管即外部主管 AI；无角色定义 | **Skill 补齐**：角色 skills 定义职责、交付物、红线 |
| 三、角色与 Skills 分离 | 已有第一份内置 skill（`agentkit/skills/cost-efficient-ai-development/`，随包分发）；无加载/注入机制 | **扩展**：补齐角色 skill 家族；注入机制见钩子 H1 |
| 四、模型分配系统 | 已有 per-project 模型/tier 配置、多后端、成本路由 skill；失败分类与升级纪律在 cost skill 里 | **Skill 补齐**：角色 × 模型等级映射表（第 4 节） |
| 五、标准研发流程（九阶段） | 无 | **Skill 补齐**：总编排 skill 定义阶段、门禁与交付物 |
| 六、任务调度系统 | 任务系统已有核心：create/run/status/verify/accept、worktree 隔离、预算、超时、失败分类、自动重试（#33 修复后）；REVIEW / INTEGRATION / TESTING 是流程状态而非引擎状态 | **已有核心 + Skill 表达**：流程状态用任务编排与知识库记录表达，不扩引擎状态机 |
| 七、项目知识库 | 有项目记忆（memory），无文档目录与版本规范 | **Skill 补齐**：知识库目录规范 + 模板（第 3.4 节） |
| 八、Git 和代码隔离 | 已有：每任务独立 worktree、审查通过才 accept 合并、完整历史 | **已有** |
| 九、权限和安全 | 已有基础：policy 沙箱、凭证以环境变量名注入、输出脱敏、审计日志 | **已有 + Skill 红线**：高风险操作（部署/删数据）只由用户批准，写进编排 skill |
| 十、团队管理界面 | 无 | **不做**：CLI 形态与范围冻结；以 `task list/status/report` + 知识库文档替代 |
| 十一、轻量化实现原则 | 与本方案一致（复用 Runtime/Worker/任务/验收，不引新框架） | **遵循** |
| 十二、实施要求（先调研与设计） | 本文档即该步骤的产物 | **遵循** |

## 3. Skills 包设计

### 3.1 位置与格式

- 位置：`agentkit/skills/<skill-name>/`，与现有 `cost-efficient-ai-development` 并列，作为 package-data 随包分发；克隆/安装即自带。
- 格式：遵循 Agent Skills 开放规范（agentskills，Apache-2.0）：目录含 `SKILL.md`（frontmatter 必备 `name` + `description`，`name` 与目录名一致），可选 `references/`、`templates/`、`scripts/`。渐进加载：主管只先读 name/description，命中再读正文。
- 借用纪律：只复制/改编 MIT / Apache-2.0 / BSD 内容，保留版权声明并登记 `NOTICE`；第三方 `scripts/` 不直接收，须自研或逐条审过。

### 3.2 Skill 清单（v1 分两批）

第一批（覆盖中型项目的完整链路）：

| Skill | 角色/用途 | 来源 |
| --- | --- | --- |
| `ai-dev-team` | 总编排：组队分级、九阶段流程与门禁、任务拆解格式、知识库规范、交付清单 | 原创；流程组织参考 superpowers（MIT）的技能编排方式 |
| `chief-architect` | 总架构师：可行性分析、技术选型、总体架构、模块/API/数据契约、测试策略、为每功能定验收标准；技术基线由其批准 | 原创；角色结构参考 wshobson/agents 的 C4 架构师模板（MIT） |
| `code-reviewer` | 代码审查员：规范/架构/逻辑/安全/性能/测试覆盖清单；严重问题阻断合并 | 改编自 superpowers `requesting/receiving-code-review` + wshobson `code-review-excellence`（均 MIT，登记 NOTICE） |
| `acceptance` | 最终验收员：依据需求 + 验收标准逐项验证；五种裁定（通过/部分通过/拒绝/补测/修复后回归）；不凭自述判过 | 改编自 superpowers `verification-before-completion`（MIT，登记 NOTICE） |

第二批（dogfood 后补齐）：

| Skill | 角色/用途 | 来源 |
| --- | --- | --- |
| `domain-architect` | 专业架构师：前端/后端/数据库/安全/DevOps/AI/移动端专项设计，向总架构师提交、无权改基线 | 原创 |
| `tech-lead-integration` | 技术负责人：接口一致性检查、集成组织、冲突处理、架构偏离上报总架构师 | 原创 |
| `qa-engineer` | 测试工程师：按测试策略执行功能/单元/API/集成/E2E/回归，产缺陷报告并回派 | 原创；测试纪律参考 superpowers `test-driven-development`（MIT） |

已有资产的关系：

- `team-orchestration`（现草案名 manager-advisor-orchestration）：「总管-智囊团-工人-审查」单项高难任务编排。保留为独立 skill，与 `ai-dev-team` 互相引用——前者管**一个高难任务**的议事与契约，后者管**整个项目**的团队与阶段；总架构师评审重大设计时即按前者的智囊团组团规则召集。
- `cost-efficient-ai-development`：已内置，继续管模型路由与成本纪律；第 4 节映射表放进 `ai-dev-team` 并引用它。

### 3.3 组队分级（总管在阶段三执行）

| 级别 | 典型规模 | 团队 |
| --- | --- | --- |
| S 小 | 单文件/小修复、边界清楚 | 总管 + 工人 + 审查（验收由审查兼任）——即现有直派流程 |
| M 中 | 多文件功能、一个模块 | + 总架构师 + 测试工程师；代码审查与验收独立 |
| L 大 | 跨模块/新系统 | 全角色：总架构师 + 专业架构师（按需）+ 技术负责人 + 多工人并行 + 测试 + 审查 + 验收 |

原则：默认从小往大升格，升格理由写进项目知识库；不允许每个项目固定拉满全团队（借鉴 crewAI skills 的「默认一个 Agent」克制原则）。

### 3.4 项目知识库规范（目标项目内）

目录 `docs/team/`（随目标项目仓库版本管理）：

```
docs/team/
requirements/ 需求规格说明书（draft / confirmed 分状态）
architecture/ 选型、总体架构、模块、数据库、API、目录规范、安全、测试策略、验收标准
tasks/ 开发任务单（契约）
reviews/ 代码审查报告
testing/ 测试报告与缺陷报告
acceptance/ 验收报告
decisions/ 技术决策记录（ADR 式）
changes/ 需求与基线变更记录
```

规则：每份文档带 `status: draft | confirmed` 与版本号；**只有 confirmed 版可作为派工与验收依据**；Agent 按任务只读相关文档，不全量加载。

### 3.5 模板（随 skills 分发，`templates/`）

需求规格说明书、技术设计包（小项目合并为一份；含选型/架构/模块/数据库/API/目录/规范/安全/测试策略/验收标准各节）、开发任务单（在现有 task-contract 上扩展：任务 ID、负责人、输入文档、输出成果、依赖任务、工作区、所需 Skills、验收标准、测试要求）、缺陷报告、验收报告。

## 4. 角色 × 模型分配（映射到现有机制）

| 角色 | 蓝图等级 | AgentKit 落法 |
| --- | --- | --- |
| 总管 | 中高 | 主管 AI 本人（宿主会话模型） |
| 总架构师 | 顶级推理 | 智囊团组团规则选出的最强可用模型（组团时核对额度/通道） |
| 专业架构师 | 高 | 高 tier 后端（如 gw-deepseek / 强模型通道） |
| 开发（普通/复杂） | 中高 / 高 | 按任务难度选 tier，cost skill 定级 |
| 技术负责人 | 高 | 高 tier |
| 测试工程师 | 中高 | 中高 tier |
| 代码审查员 | 高 | 高 tier，且**与工人不同后端**（钩子 H2） |
| 最终验收员 | 高 | 高 tier，与开发、审查均不同 |

失败处理沿用 cost skill 分类：基础设施/配置失败不算能力失败；只有能力失败才升级模型；同一任务禁止无休止重试（上限写进任务单）。

## 5. 引擎三钩子（最小原生扩展，逐个独立 issue / 独立测试）

- **H1 任务挂载**：`task create --skill <name>`（可重复）/ `--doc <path>`（可重复）。把内置 skill 正文与指定项目文档拼进工人 brief 的「必读」段，任务记录留 skill 名与版本。现状：`--attach` 只支持图片；此为文本版。新增参数须同步 `manual.py` SPEC 并重新生成 `docs/agent-manual.md`。
- **H2 审查者 ≠ 工人**：verify/accept 路径上，若审查后端与执行工人相同，默认警告、可配置为拒绝。自审是已实证过的失败模式（假通过），值得引擎兜底。
- **H3 验收冻结复核**：check 命令在 create 时已存入任务记录，verify 使用存储值；实现前先复核是否已有「中途改 check 即不一致报错」的保证，缺则补，齐则只补回归测试。

三钩子都不新增命令、不改状态机，合计预期为小改动；每个都先有失败测试再实现（仓库规矩：pytest 全绿才合并）。

## 6. 实施步骤（小步，每步验收）

1. 本设计 + 第 7 节基线登记草案 → 用户确认（维护者 triage 后落 C 编号）。
2. Skills 包 v1 第一批（`ai-dev-team`、`chief-architect`、`code-reviewer`、`acceptance` + 模板），仅新增文件，不动引擎；`NOTICE` 登记借用来源。
3. Dogfood：选一个真实 M 级任务（如 lianjing 的一个功能）走完整流程，记录问题，回改 skills。
4. 第二批角色 skills（`domain-architect`、`tech-lead-integration`、`qa-engineer`）。
5. 引擎钩子 H1 → H2 → H3，逐个 issue、实现、测试、manual 同步。
6. README / llms.txt 提及 skills 包与团队用法；`docs/STATUS.md` 更新进度。

## 7. 基线变更登记草案（供粘贴进 `docs/v1.0-baseline.md` 第 9 节）

> C-XXAI 研发团队 skills 包：在 `agentkit/skills/` 下新增团队编排与角色 skills（总编排、总架构师、代码审查、最终验收为首批），定义组队分级、九阶段流程、项目知识库规范与文档模板，随包分发；引擎侧仅加任务挂载（--skill/--doc）、审查者≠工人校验、验收冻结复核三个小钩子。不做管理界面。设计见 `docs/ai-dev-team-design.md`。

## 8. 风险与边界（诚实标注）

- Skills 是主管侧纪律，引擎不强制执行：不用这套 skills 的用户，拿到的仍是原工具；钩子只做最低限度兜底。
- 顶级模型席位受真实额度约束（例：agy 的 Claude 池曾耗尽一周），组团规则要求组团时核对可用性，凑不齐要如实记录，不假装成团。
- 借用第三方 skill 文本逐条过许可证与内容安全；不引入 GPL/AGPL，不执行未审脚本。
- 本设计不改变 #33 修复分支与其它进行中工作的状态；实施分支另开。
