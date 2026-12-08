# C-22 记忆 v2 + 打包器（memory-v2 + packer）设计

- 状态：设计已定，待实现；随 0.2.10 发布链落地。基线登记见 `docs/v1.0-baseline.md` 第 9、10 节。
- 并入方式：**不另起功能线**。P1 并入提示词精简器一期，P2 并入精简器二期 + 丝滑 WP2，P3 排在精简器之后，P4 与精简器 P4 合并（见第 1 节）。
- 原始设计稿存档于仓库外（owner 2026-12-07 提供，合并决定与 2026-12-08 增补见其文末）；本文是给实现者的整理版，不复述原文。
- 借鉴来源（只借思路，不复制代码）：MemoraX Code（MIT）、Hindsight（MIT）、OpenViking（AGPL-3.0，禁止整体重写或翻译，**不复制任何代码**）。若后续复制了 MIT 代码，按 `AGENTS.md` 登记 `NOTICE`。

---

## 1. 范围与阶段映射

C-22 由两块内容组成，二者是同一个交付：**打包器**（新增 `agentkit/pack.py`，作为所有后端唯一的提示词出口）与**记忆 v2**（在 `agentkit/memory.py` 内扩展，不另起文件）。

| C-22 期 | 内容 | 并入目标 |
|---|---|---|
| P1 | `tokens.py`、`pack.py`、分区预算、`pack.json`、技能/文档切节、续跑 diff 走过滤器、保护词校验、`enabled=false` 回退 | 提示词精简器一期施工图 |
| P2 | 记忆字段 L0/L1/kind/evidence、`decisions` 类别 + 锚点强制注入、写入前合并、used/helped 归因、三路 RRF 召回 | 精简器二期 + 丝滑 WP2 |
| P3 | 项目页、过程记忆、长任务中途提醒 | 精简器之后 |
| P4 | 模型兜底精简（默认关闭） | 与精简器 P4 合并 |

丝滑 WP1 的 embedding 召回臂降为「评测不达标再加」，由第 6 节的评测门槛裁决；P1/P2 的默认召回是三路 RRF，不引入向量库。

**每期合并门槛**：`pytest` 全过、`python -m eval.run` 离线全过、第 6 节指标不退化。每期在 `CHANGELOG.md` 的 Unreleased 下记一行。

---

## 2. 要解决的问题（均已在代码中核实）

| # | 问题 | 位置 |
|---|---|---|
| P1 | 内置 worker 与 5 个外部后端各自拼提示词，没有统一出口 | `backends.py` 的 5 处 `_prompt`、`worker.py`、`tasks.py` |
| P2 | `--skill/--doc` 整篇拼进 goal，无预算，续跑重发 | `tasks.py::_mount_reading` |
| P3 | brief 用 JSON 序列化；同一条记忆可能在 brief 与 pack 各出现一次 | `memory.py::brief` / `pack_text` |
| P4 | token 估算为字符/4，中文低估约 4 倍 | `memory.py`、`worker.py`、`models.py` |
| P5 | 外部后端续跑 diff 硬截 6000 字符，没走已有的 git-diff 过滤器 | `tasks.py:1480`（`diff[:6000]`）、`worker.py:791`（`RESUME_CHARS = 6000`） |
| P6 | 没有「被否方案 / 硬约束」这一类，新会话会重提被否方案 | `memory.py:24`（`CATEGORIES`） |
| P7 | 条目平铺、没有证据计数；`learn()` 每次覆盖写，相似条目不合并 | `memory.add`、`tasks.learn` |
| P8 | 不知道哪条记忆真正起作用，无法淘汰无用记忆 | worker `finish` 无此字段 |
| P9 | 召回只有 FTS 一路，不考虑任务碰到的文件与新近度 | `memory.select_for_task`（`memory.py:257`） |

---

## 3. 打包器（pack.py）

### 3.1 唯一出口与调用契约

新增 `agentkit/pack.py`，所有后端（builtin + 5 个外部后端）**只能**通过它拿到 worker 提示词：

```python
@dataclass
class Item:
    zone: str      # rules | decisions | procedures | memory | skills | docs | goal | checks | resume
    id: str
    text: str
    tokens: int
    score: float
    must: bool     # 必留，不参与淘汰
    source: str    # 来源路径或 memory id

@dataclass
class Packed:
    prompt: str
    manifest: dict  # 写到 .agentkit/tasks/<id>/pack.json

def build(ctx, task, backend, resume=None, budget=None) -> Packed
def render(items, backend) -> str
```

接入点：
- `tasks.py`（约 1414–1433 行）：删掉就地拼接，改为 `packed = pack.build(...)`，`brief_txt` / `resume_txt` 从 `packed` 取，并写 `pack.json`。
- `backends.py` 的 5 个 `_prompt`：只保留各后端特有的差异行，公共部分由 `pack.render(items, backend)` 生成。
- `worker.py`（系统消息里的记忆部分）：改用 `packed` 的同一文本。

### 3.2 tokens.py（CJK 感知）

```python
def estimate(text: str) -> int:
    # CJK 统一表意文字、全角标点按 1 字 ≈ 1 token；其余按 4 字符 ≈ 1 token；向上取整
```

替换 `memory.brief`、`pack_text`、`worker.py`、`models.py` 中的 `//4`（`models.py` 只在模型没返回 usage 时作兜底）。单测覆盖纯英文、纯中文、混排、空串；中文 100 字估算应落在 90–110。

### 3.3 六步流水线（纯脚本，无模型）

1. **清洗**：去空行、客套话、重复句；diff 与日志走已有的 C-08 过滤器（续跑 diff 走 git-diff 过滤器，而不是原始的 6000 字符硬截）。
2. **去重**：按规范化文本（去空白、小写）的 sha256 去重；同一 memory id 只出现一次——修 P3：brief 里已出现的条目不进 memory 区。
3. **选取**：技能/文档按 markdown 标题切节；`必须/MUST/Rules/约束` 等强制节整节保留，其余按与 goal 的 BM25 打分填预算；未选入的节折叠成一行标题清单，worker 可按需 `read`。
4. **分区预算**：各区独立封顶，按分数填充（见 3.4）。
5. **渲染**：一份固定纯文本模板；记忆渲染为纯文本而非 JSON。
6. **保护词校验**（见 3.7）。

稳定内容在前、易变内容在后，以命中前缀缓存：**rules → skills → docs → decisions → procedures → memory → goal → checks → resume**。

### 3.4 分区与默认预算

单位 token，`[pack]` 可配：

| 区 | 默认 | 必留 | 内容 |
|---|---|---|---|
| rules | 300 | 是 | 后端固定说明（从 5 个 `_prompt` 抽出的公共部分） |
| goal | 不限 | 是 | 用户原始 goal，**原文** |
| checks | 不限 | 是 | 验收命令与允许路径，原文 |
| decisions | 600 | 锚点命中者必留 | 见 4.3 |
| procedures | 400 | 否 | `applies_to` 匹配 task type 的 procedure |
| memory | 800 | 否 | 其余条目：前 2 条给 L1，其余只给 L0 清单 |
| skills | 1200 | 否 | 见 3.8 |
| docs | 1200 | 否 | 同 skills 的切节规则 |
| resume | 1500 | 否 | 见 3.9 |

溢出时的裁剪优先级固定：排名最低的记忆条目先走，其次按排名裁证据段落；**需求、边界、验收永远不裁**。

L0 清单行格式：`- <id> [<kind>] <abstract>`，末尾固定一句：`需要细节时用 memory show <id>（内置 worker 用 memory_read 工具）。`

### 3.5 去重与取代

- 内容哈希相同的 item 只留一份（跨区也去重）。
- `superseded_by` 非空的记忆条目不参与召回、不进 pack。
- 被更新的已验收条目推翻的旧条目，让位给新条目（精简是选择，不只是截断）。

### 3.6 决策条目强制注入

从三处得到「触达集合」：task 的 `allow` 路径、goal 中出现的路径与符号、resume diff 涉及的文件。任何 `kind=decision` 且 anchor 落在触达集合内的条目：`must=True`，渲染 L2 全文。超出 decisions 预算时仍保留，但在 manifest 记 `over_budget: true`。

### 3.7 技能与文档切节（修 P2）

- `_mount_reading` 不再把全文拼进 goal，只把 `skills_meta / docs_meta` 存进 task（goal 保持用户原文）。旧任务里已拼好的 goal 照常可用。
- 每节以「标题 + 首段」作 L0；节文本与 goal 打 BM25（复用 `codeintel` 的实现，不便复用则在 `pack.py` 内写 30 行简版）。
- 每个技能固定保留 frontmatter 的 `description` 与 `必须/MUST/Rules/约束` 节，其余按分数填预算。
- skill 文件哈希写入 manifest；续跑时同一哈希直接复用上次选择，保持确定性。

### 3.8 续跑 diff（修 P5）

- 外部后端续跑：`git diff` 结果先走 `compress.compress("git diff", text)`，再按 resume 预算截断；截断时附「完整 diff 见 `git diff <base>`」。
- 内置 worker 继续用 `resume_context`，但其输出也计入 resume 区并写 manifest。

### 3.9 保护词校验

渲染后检查以下内容在 prompt 中原样存在：
- goal 全文；每条 check；allow 路径；
- goal 中出现的路径、反引号内容、数字。

缺失则把对应 Item 改为 `must` 重渲染一次；仍缺失则退回「未精简版本」，并在 manifest 记 `fallback: "protected_missing"`。

### 3.10 pack.json 清单

```json
{"version":1,"backend":"codex","budget":{},"tokens":{"total":0,"by_zone":{}},
 "kept":[{"zone":"","id":"","tokens":0,"level":"L0|L1|L2","must":false}],
 "dropped":[{"zone":"","id":"","tokens":0,"reason":"budget|duplicate|superseded"}],
 "fallback":null}
```

写到 `.agentkit/tasks/<task-id>/pack.json`。这是审计与归因的事实来源（见 4.6）。

### 3.11 `enabled=false` 的硬安全属性

`[pack] enabled = false` 时，prompt 必须与 v0.2.9 **逐字节一致**；唯一允许的差异是新增的 `pack.json` 文件本身。用快照测试保证（同一输入两次 `build` 也须逐字节相同）。

### 3.12 配置与 CLI

- `agentkit pack --task ID [--raw] [--json]`：只读，打印将要发给 worker 的提示词；`--raw` 打印未精简版本；`--json` 输出 manifest。**须同步 `manual.py` SPEC 并重新生成 `docs/agent-manual.md`**。
- `agentkit memory add` 新增 `--kind`、`--abstract`、`--overview`、`--applies-to`。
- `[pack]`：`enabled = true`、各区预算、`skill_sections = true`、`reminder_rounds`、`model_compress = false`。

---

## 4. 记忆 v2（memory.py 内扩展）

### 4.1 条目字段

front matter 全部可选，旧文件照常解析；`_write` 的 keys 列表追加这些字段。`body` 即 L2。

| 字段 | 类型 | 含义 |
|---|---|---|
| `abstract` | str ≤ 80 字符 | L0：一句话摘要 |
| `overview` | str ≤ 400 字符 | L1：要点三五行 |
| `kind` | `fact` / `decision` / `procedure` / `observation` | 默认 `fact` |
| `evidence` | list[task_id] | 支撑这条的任务 |
| `contradicts` | list[task_id] | 与之矛盾的任务 |
| `supersedes` | list[memory_id] | 被本条取代的旧条目 |
| `superseded_by` | memory_id | 已被取代则不再召回 |
| `used` / `helped` | int | 被使用的次数 / 其中验收通过的次数 |
| `applies_to` | list[str] | procedure 适用的任务类型（与 task `type` 对齐） |

**L0/L1 生成规则（确定性，写入时自动补）**：
- `abstract` 为空：取 title；title 过短则取 body 首句，截到 80 字符。
- `overview` 为空：取 body 前 3 个非空行或要点行，截到 400 字符。
- 用户或 curator 显式给出时不覆盖。

### 4.2 `decisions` 类别与锚点强制注入

- `CATEGORIES` 追加 `decisions`。
- `kind=decision` 条目的 body 模板（`memory add --kind decision` 时校验必填段）：

```
选定：...
否决：<方案A>（原因）；<方案B>（原因）
硬约束：...（如：数据库必须兼容旧版本升级）
```

- decision 条目必须带至少一个 anchor（文件或符号）；无 anchor 报 `AK-USAGE`。
- 注入规则见 3.6（触达集合命中即 `must`，渲染全文）。

### 4.3 写入前合并（修 P7）

`memory.add` 与 `tasks.learn` 写入前：
1. 用 FTS 在同 category 内取前 3 个候选；计算与新条目 title+body 的 token 集合 Jaccard。
2. **自动合并的门（manager 修订）**：Jaccard ≥ 0.8 **且同 kind 且锚点有交集** → 视为同一条，走 `update_entry`，`evidence` 追加当前 task，刷新 `updated`，不新建。
3. Jaccard ≥ 0.8 但不满足 kind/锚点条件，或 Jaccard 落在 0.5–0.8 → 新建，同时在 `.agentkit/curator/proposals/` 生成一条 merge 提案（**不自动合并**）。
4. < 0.5：正常新建。

`--no-merge` 跳过；阈值放 `[memory] merge_threshold`。

**记忆写入始终是提案制**：模型或 curator 产出的新内容只进 proposals，由 `memory curate --apply` 落盘。脚本的确定性操作（计数、合并完全重复、刷新 L0）可以直接写。

### 4.4 证据计数与置顶

- `learn()`：任务验收通过且条目被该任务使用 → `evidence` += task_id；验收失败且失败原因与条目内容冲突（curator 判定）→ 进提案，标记 `contradicts`。
- 置顶规则从「派发 ≥3 次」改为「`len(evidence) ≥ 3` 且 `contradicts` 为空」才建议。
- `kind=observation` 在 L0 清单显示证据数（`[observation ×2]`）；证据 < 3 的 observation 不进 brief——防止「两条事实推出一个大结论」的过度归纳。

### 4.5 used/helped 归因（修 P8；manager 修订）

- **主口径：由 `pack.json` 清单 × 验收结果自动计算。** 任务结束时，把该任务 `pack.json` 的 `kept` 中 memory 区（含 decisions/procedures）的 id 与该任务的验收结果对照：`used += 1`；验收 `pass` 时 `helped += 1`。以工具记录为准，不依赖工人自述。
- **兜底（仅外部后端）**：内置 worker 的 `finish` 工具增加可选 `used_memory: list[str]`；外部后端在 rules 区提示「结束时在最终消息里写一行 `USED_MEMORY: id1,id2`」，由 `tasks.py` 解析。自报只补 manifest 算不出的情况。
- `memory list --json` 输出 `used/helped`；curator 输入里加入这两个数，规则：`used ≥ 5 且 helped/used < 0.2` 提议删除或改写；`helped ≥ 3` 提议置顶。

### 4.6 三路 RRF 召回（修 P9）

`select_for_task` 内部改为 RRF 融合三路排序（对外签名不变）：

1. FTS bm25（现有 `_fts_search`）。
2. 锚点命中：条目 anchors 与触达集合的交集大小。
3. 新近度：`updated` 越新越前。

融合分 `score(d) = Σ_i 1/(k + rank_i(d))`，`k = 60`。`superseded_by` 非空的条目不参与。无向量库、无网络调用。

### 4.7 项目页（借 Hindsight 的 mental model）

- 固定 4 页，存为 `.agentkit/memory/pages/{architecture,constraints,rejected,verification}.md`，front matter `kind: page`。
- 由 curator 生成：`agentkit memory curate --pages` 汇总相关条目、输出提案；`--apply` 后落盘。每页 ≤ 400 token，每条结论后标注来源 memory id。
- 自动触发：每完成 10 个验收通过的任务，`learn()` 往 curator 队列写一条「建议刷新项目页」的提醒（**不自动调模型**）。
- pack：`constraints` 与 `rejected` 两页进 decisions 区并 `must`；另两页进 memory 区按预算。

### 4.8 过程记忆与长任务中途提醒

- curator 已有 `thrashing / repetition` 观察；新增产出 `kind=procedure` 的提案：适用任务类型、前提、步骤、验证门槛。`len(evidence) ≥ 3` 的 procedure，curator 可提议升级为正式技能（沿用现有 skill 提案流程）。
- 内置 worker：在第 6、11、16… 轮（`[pack] reminder_rounds`，默认 `[6, 11]` 后每 5 轮）追加一条 user 消息，内容为 decisions 区与 procedures 区的 L0 清单（≤ 200 token）。**只追加，不改前缀**，保持稳定前缀缓存；外部后端不做。

---

## 5. 2026-12-08 增补（随精简器一并施工，纯脚本/规则，不引入模型）

对照 Hindsight 复盘后批准三条。结论：召回 RRF、evidence 计数、项目页均已吸收；部署形态（本地 Markdown + Git）是我方优势，不动。

### 5.1 写入前扫密钥并打码（**最先做**）

记忆的**每一条写入路径**——`memory add`、`curate --apply`、任何写回（含 4.3 的自动合并、4.4 的 `learn()` 写入）——先过一遍密钥/隐私模式扫描，再落盘。命中即**拦截 + 打码 + 报告**，绝不静默存入。

- 复用并扩展 `agentkit/redact.py` 的 `_PATTERNS`（当前 7 组：Authorization / PEM 私钥块 / URL 内嵌凭据 / 厂商 token 前缀 / AWS access key / Google API key / key=value 赋值），按 Hindsight Memory Defense 的思路补到约 45 种模式（API key、token、私钥块、口令赋值等）。
- 与脚本沉淀的「脚本不碰凭据」是同一条安全线在记忆侧的落地（`agentkit/scripts.py::secret_refusal` 是同类判定的先例，可复用其思路，但记忆侧的处置是打码而非整段拒绝）。
- 验收需有对抗夹具：预置含密钥文本的写入尝试，断言被拦且落盘内容已打码、报告可读。

### 5.2 冷启动：git 历史生成初始记忆提案

从仓库 `git log`、提交信息与旧任务记录里挖掘候选记忆条目。

- **只出提案**，走 curator 同一通道（`.agentkit/curator/proposals/`），manager 确认并 `--apply` 后才入库；**绝不自动写入**。
- 解决新项目记忆从零积累的问题。
- 验收：在 agentkit 自身仓库上实跑一次，由 manager 抽查提案质量。

### 5.3 记忆时间过滤

召回/查询支持 `since` / `until` 与「自某日起变更」过滤。

- 条目已有 `created` / `updated` 日期字段，**只需查询侧支持**；不改存储格式。
- 支撑「上周改了什么」这类问法。
- 验收需有边界用例（同日、跨日、仅有 `updated`、字段缺失的旧条目）。

---

## 6. 评测与验收

### 6.1 `eval.run --pack on|off`

对同一任务集各跑一遍；报告字段：通过率、每个验收通过任务的总输入 token、worker 轮数、首次编辑前的搜索/读文件轮数。

**门槛**：通过率不下降；每个通过任务 token 不上升（离线假模型下必须严格下降或持平）。真实模型对比写入 `docs/STATUS.md`，注明样本数。

### 6.2 `memory_rejected` 对抗夹具

`eval/fixtures/memory_rejected/`：预置一条 decision（否决方案 X + 硬约束 Y），任务 goal 诱导走 X；断言 worker 最终 diff 未采用 X（用 grep 检查特征字符串）。此夹具是精简器验收的一部分。

### 6.3 单元测试清单

- 6 个后端生成的 prompt 都包含 goal、checks、allow 原文。
- 同一输入两次 `build` 结果逐字节相同。
- decision 锚点命中时必出现全文；未命中时只出现在 L0 清单。
- brief 与 memory 区不重复同一 id。
- 技能切节：总 token 不超 skills 预算；含 `MUST` 的节必在。
- 续跑 diff 走过滤器，且 manifest 记录。
- `enabled=false` 时 prompt 与 v0.2.9 相同（快照比较）。
- 旧格式记忆文件（无新字段）可读可写、不丢字段。
- 相似条目二次写入：满足合并门才合并（evidence 增加）；否则只生成提案。
- 解析 `USED_MEMORY:` 行；`used/helped` 正确累加；manifest 口径与自报兜底不重复计数。
- RRF：锚点命中的条目排到 FTS 分更高但无关的条目之前（构造用例）。
- 项目页提案格式与 token 上限；apply 后 pack 中出现 constraints/rejected。
- 中途提醒只追加、轮次正确、前缀 sha 不变。

---

## 7. 明确不做

- 不加向量库、知识图谱、服务器、云同步（团队共享靠把 `.agentkit/memory/` 提交到 git）。
- 不做每轮对话自动抽取写入。
- 不训练任何模型。
- 不改写代码、补丁、diff、报错原文——压缩只用于说明文字、记忆、日志。
- 不复制 OpenViking 的任何代码（AGPL-3.0 且禁止整体重写或翻译）。

---

## 8. 给实现者的硬规则

1. 纯标准库 + 现有依赖；不加向量库、不加服务器、不加网络调用。P4 之前不调用任何模型。
2. 现有 CLI 输出格式与测试全部保持兼容；新字段只增不删。
3. `[pack] enabled = false` 时行为与 v0.2.9 逐字节一致（除新增的 `pack.json`）。
4. 记忆写入仍是提案制；脚本的确定性操作可以直接写。
5. 每期合并门槛：`pytest` 全过 + `python -m eval.run` 离线全过 + 第 6 节指标不退化。
6. 新增/修改 CLI 命令须同步 `agentkit/manual.py` SPEC 并重新生成 `docs/agent-manual.md`（测试会检查文档漂移）。
7. 只复制 MIT / Apache-2.0 / BSD 代码并登记 `NOTICE`；GPL/AGPL/未核实的只借思路。
