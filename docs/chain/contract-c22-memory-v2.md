# C-22 设计稿（owner 于 2026-12-07 提供，原文存档；合并决定见文末）

- 仓库：tangniutt/agentkit，基于 main @49666af（v0.2.9）
- 日期：2026-12-07
- 状态：设计已定，待实现。按 docs/process.md，开工前在 docs/v1.0-baseline.md 第 9 节登记变更 C-22。
- 借鉴来源（只借思路，不拷代码）：MemoraX Code（MIT）、Hindsight（MIT）、OpenViking（AGPL-3.0，且禁止整体重写或翻译，严禁复制其代码）。

## 0. 给实现者的硬规则

1. 新开分支 `feat/c22-memory-v2`，每期一个提交系列，最后开草稿 PR。不 push main，不合并，不发版。
2. 纯标准库 + 现有依赖；不加向量库、不加服务器、不加网络调用。P4 之前不调用任何模型。
3. 代码、补丁、diff、报错原文一律不改写，只做“选或不选”。压缩只用于说明文字、记忆、日志。
4. 记忆写入仍是“提案制”：模型或 curator 产出的新内容只进 `.agentkit/curator/proposals/`，由 `memory curate --apply` 落盘。脚本做的确定性操作（计数、合并完全重复、刷新 L0）可以直接写。
5. 现有 CLI 输出格式与测试全部保持兼容；新字段只增不删。`[pack] enabled = false` 时行为与 v0.2.9 逐字节一致（除新增的 pack.json 清单）。
6. 每期合并门槛：`pytest` 全过 + `python -m eval.run` 离线全过 + 第 7 节指标不退化。

## 1. 要解决的问题（已在代码里核实）

| # | 问题 | 位置 |
|---|---|---|
| P1 | 没有统一的最后一步：内置 worker 和 5 个外部后端各自拼提示词 | `backends.py` 5 处 `_prompt`（约 423/665/974/1265/1537 行），`worker.py` 约 549 行，`tasks.py` 约 1416–1433 行 |
| P2 | `--skill/--doc` 整篇拼进 goal，无预算，续跑重发；8 个内置技能约 44.5 KB | `tasks.py::_mount_reading` |
| P3 | brief 用 JSON 序列化，pack 整条写入；同一条可能在 brief 与 pack 各出现一次 | `memory.py::brief`、`pack_text` |
| P4 | token 估算为 字符/4，中文低估约 4 倍 | `memory.py`、`worker.py:319`、`models.py:392` |
| P5 | 外部后端续跑 diff 硬截 6000 字符，没走已有的 git-diff 过滤器 | `tasks.py` 约 1433 行 |
| P6 | 没有“被否方案/硬约束”这一类，新会话会重提被否方案 | `memory.CATEGORIES` |
| P7 | 条目是平铺的，没有证据计数；`learn()` 每次覆盖写，相似条目不合并 | `memory.add`、`tasks.learn` |
| P8 | 不知道哪条记忆真的起作用，无法淘汰无用记忆 | worker `finish` 无此字段 |
| P9 | 召回只有 FTS 一路，不考虑任务碰到的文件和新近度 | `memory.select_for_task` |

## 2. 总体结构

```
候选收集 → 清洗 → 去重 → 打分选取（分区预算）→ 固定模板渲染 → 保护词校验 → 输出 prompt + pack.json
```

新增模块：
- `agentkit/tokens.py`：统一 token 估算。
- `agentkit/pack.py`：打包器，唯一的提示词出口。
- `agentkit/memory.py`：扩展字段与新功能（不另起文件）。

所有后端只调用 `pack.build(ctx, task, backend, resume=...) -> Packed`，不得再自行拼接记忆、技能、文档。

## 3. P1：统一出口 + 记忆分层（纯脚本）

### 3.1 tokens.py

```python
def estimate(text: str) -> int:
    # CJK 统一表意文字、全角标点按 1 字 ≈ 1 token；其余按 4 字符 ≈ 1 token；向上取整
```
- 替换 `memory.brief`、`pack_text`、`worker.py:319`、`models.py:392` 中的 `//4`（`models.py` 只在模型没返回 usage 时用作兜底）。
- 单测：纯英文、纯中文、混排、空串；中文 100 字估算在 90–110 之间。

### 3.2 记忆条目新字段（front matter，全部可选，旧文件照常解析）

| 字段 | 类型 | 含义 |
|---|---|---|
| `abstract` | str ≤ 80 字符 | L0：一句话摘要 |
| `overview` | str ≤ 400 字符 | L1：要点三五行 |
| `kind` | `fact` / `decision` / `procedure` / `observation` | 默认 `fact` |
| `evidence` | list[task_id] | 支撑这条的任务 |
| `contradicts` | list[task_id] | 与之矛盾的任务 |
| `supersedes` | list[memory_id] | 被本条取代的旧条目 |
| `superseded_by` | memory_id | 已被取代则不再召回 |
| `used` / `helped` | int | 被 worker 声明使用的次数 / 其中验收通过的次数 |
| `applies_to` | list[str] | procedure 适用的任务类型（与 task `type` 对齐） |

`_write` 的 keys 列表追加以上字段。`body` 即 L2。

L0/L1 生成规则（确定性，写入时自动补）：
- `abstract` 为空：取 title；title 过短则取 body 首句，截到 80 字符。
- `overview` 为空：取 body 前 3 个非空行或要点行，截到 400 字符。
- 用户或 curator 显式给出时不覆盖。

### 3.3 新类别与 kind

- `CATEGORIES` 追加 `decisions`。
- `kind=decision` 条目的 body 模板（`memory add --kind decision` 时校验必填段）：

```
选定：...
否决：<方案A>（原因）；<方案B>（原因）
硬约束：...（如：数据库必须兼容旧版本升级）
```
- decision 条目必须带至少一个 anchor（文件或符号）；无 anchor 报 AK-USAGE。

### 3.4 pack.py

```python
@dataclass
class Item:
    zone: str          # rules | decisions | procedures | memory | skills | docs | goal | checks | resume
    id: str
    text: str
    tokens: int
    score: float
    must: bool         # 必留，不参与淘汰
    source: str        # 来源路径或 memory id

@dataclass
class Packed:
    prompt: str
    manifest: dict     # 写到 .agentkit/tasks/<id>/pack.json

def build(ctx, task, backend, resume=None, budget=None) -> Packed
def render(items, backend) -> str
```

分区与默认预算（`[pack]` 可配，单位 token）：

| 区 | 默认 | 必留 | 内容 |
|---|---|---|---|
| rules | 300 | 是 | 后端固定说明（从 5 个 `_prompt` 抽出公共部分） |
| goal | 不限 | 是 | 用户原始 goal，**原文** |
| checks | 不限 | 是 | 验收命令与允许路径，原文 |
| decisions | 600 | 锚点命中者必留 | 见 3.5 |
| procedures | 400 | 否 | `applies_to` 匹配 task type 的 procedure |
| memory | 800 | 否 | 其余条目：前 2 条给 L1，其余只给 L0 清单 |
| skills | 1200 | 否 | 见 3.6 |
| docs | 1200 | 否 | 同 skills 的切节规则 |
| resume | 1500 | 否 | 见 3.7 |

渲染顺序（稳定内容在前，利于前缀缓存）：rules → skills → docs → decisions → procedures → memory → goal → checks → resume。

去重：按规范化文本（去空白、小写）的 sha256 去重；同一 memory id 只出现一次（修 P3：brief 里已出现的条目不再进 memory 区）。

L0 清单行格式：`- <id> [<kind>] <abstract>`，末尾固定一句：`需要细节时用 memory show <id>（内置 worker 用 memory_read 工具）。`

### 3.5 决策条目强制注入

- 从 task 的 `allow` 路径、goal 中出现的路径和符号、resume diff 涉及的文件，得到“触达集合”。
- 任何 `kind=decision` 且 anchor 路径落在触达集合内的条目：`must=True`，渲染 L2 全文。
- 超出 decisions 预算时仍保留，但在 manifest 记 `over_budget: true`。

### 3.6 技能与文档切节（修 P2）

- `_mount_reading` 不再把全文拼进 goal，改为只把 `skills_meta / docs_meta` 存进 task（goal 保持用户原文）。旧任务里已拼好的 goal 照常可用。
- pack 时按 markdown 标题切节；每节以 `标题 + 首段` 作 L0。
- 打分：节文本与 goal 的 BM25（复用 `codeintel` 的 BM25 实现，若不便复用则在 pack.py 内写 30 行的简版）。
- 每个技能固定保留：frontmatter 的 description、名为“必须/MUST/Rules/约束”的节。其余按分数填预算，未选入的节列出标题清单。
- skill 文件哈希写入 manifest，续跑时同一哈希直接复用上次选择（确定性）。

### 3.7 续跑 diff（修 P5）

- 外部后端续跑：`git diff` 结果先走 `compress.compress("git diff", text)`（已有 git-diff 过滤器），再按 resume 预算截断；截断时附“完整 diff 见 `git diff <base>`”。
- 内置 worker 继续用 `resume_context`，但其输出也计入 resume 区并写 manifest。

### 3.8 保护词校验

渲染后检查以下内容在 prompt 中原样存在，缺失则把对应 Item 改为 must 重渲染一次，仍缺失则退回“未精简版本”并在 manifest 记 `fallback: "protected_missing"`：
- goal 全文；每条 check；allow 路径；goal 中出现的路径、反引号内容、数字。

### 3.9 manifest（pack.json）

```json
{"version":1,"backend":"codex","budget":{...},"tokens":{"total":0,"by_zone":{}},
 "kept":[{"zone":"","id":"","tokens":0,"level":"L0|L1|L2","must":false}],
 "dropped":[{"zone":"","id":"","tokens":0,"reason":"budget|duplicate|superseded"}],
 "fallback":null}
```

### 3.10 接入点

- `tasks.py` 约 1414–1433 行：删除就地拼接，改为 `packed = pack.build(...)`，`brief_txt`/`resume_txt` 从 packed 取；写 pack.json。
- `backends.py` 5 个 `_prompt`：只保留各后端特有的差异行，其余由 `pack.render(items, backend)` 生成。
- `worker.py` 约 549 行：系统消息里的记忆部分改用 packed 的同一文本。

### 3.11 CLI 与配置

- `agentkit pack --task ID [--raw] [--json]`：只读，打印将要发给 worker 的提示词；`--raw` 打印未精简版本；`--json` 输出 manifest。登记到 `manual.py`。
- `agentkit memory add` 新增 `--kind`、`--abstract`、`--overview`、`--applies-to`。
- `[pack]`：`enabled = true`，各区预算，`skill_sections = true`。

### 3.12 测试（新增 tests/test_pack_unit.py、tests/test_tokens_unit.py，扩展 test_memory_unit.py）

- 6 个后端生成的 prompt 都包含 goal、checks、allow 原文。
- 同一输入两次 build 结果逐字节相同。
- decision 锚点命中时必出现全文；未命中时只出现在 L0 清单。
- brief 与 memory 区不重复同一 id。
- 技能切节：总 token 不超过 skills 预算；含“MUST”的节必在。
- 续跑 diff 走过滤器，且 manifest 记录。
- `enabled=false` 时 prompt 与 v0.2.9 相同（用快照比较）。
- 旧格式记忆文件（无新字段）可读可写不丢字段。

## 4. P2：写入前合并 + 证据计数 + 生效归因（纯脚本）

### 4.1 写入前合并（修 P7）

`memory.add` 与 `tasks.learn` 写入前：
1. 用 FTS 在同 category 内取前 3 个候选；计算与新条目 title+body 的 token 集合 Jaccard。
2. ≥ 0.8：视为同一条，走 `update_entry`，`evidence` 追加当前 task，`updated` 刷新，不新建。
3. 0.5–0.8：新建，同时在 `.agentkit/curator/proposals/` 生成一条 merge 提案（不自动合并）。
4. < 0.5：正常新建。
- `--no-merge` 跳过此流程。阈值放 `[memory] merge_threshold`。

### 4.2 证据计数

- `learn()`：任务验收通过且条目被该任务使用 → `evidence` += task_id；验收失败且失败原因与条目内容冲突（curator 判定）→ 进提案，标记 `contradicts`。
- 置顶规则调整：现有“派发 ≥3 次建议置顶”改为“`len(evidence) ≥ 3` 且 `contradicts` 为空”才建议。
- `kind=observation` 的条目（归纳出的结论）在 L0 清单显示证据数：`[observation ×2]`；证据 < 3 的 observation 不进 brief。这是为防止“两条事实推出一个大结论”的过度归纳。

### 4.3 生效归因（修 P8）

- 内置 worker 的 `finish` 工具 schema 增加可选参数 `used_memory: list[str]`；外部后端在 rules 区提示“结束时在最终消息里写一行 `USED_MEMORY: id1,id2`”，由 tasks.py 解析。
- `learn()`：对每个 id `used += 1`，验收通过时 `helped += 1`。
- `memory list --json` 输出 `used/helped`。curator 输入里加入这两个数，规则：`used ≥ 5 且 helped/used < 0.2` 提议删除或改写；`helped ≥ 3` 提议置顶。

### 4.4 召回改为三路融合（修 P9）

`select_for_task` 内部改为 RRF（k = 60）融合三个排序：
1. FTS bm25（现有）。
2. 锚点命中：条目 anchors 与触达集合的交集大小。
3. 新近度：`updated` 越新越前。
- `superseded_by` 非空的条目不参与。
- 对外签名不变。

### 4.5 测试

- 相似条目二次写入不新建，evidence 增加。
- 中等相似生成提案文件，不改动现有条目。
- 解析 `USED_MEMORY:` 行；`used/helped` 正确累加。
- RRF：锚点命中的条目排到 FTS 分更高但无关的条目之前（构造用例）。

## 5. P3：项目页 + 过程记忆 + 长任务中途提醒

### 5.1 项目页（借 Hindsight 的 mental model）

- 固定 4 页，存为 `.agentkit/memory/pages/{architecture,constraints,rejected,verification}.md`，带 front matter `kind: page`。
- 由 curator 生成：`agentkit memory curate --pages`，汇总相关条目，输出为提案；`--apply` 后落盘。每页 ≤ 400 token，正文每条结论后标注来源 memory id。
- 自动触发：每完成 10 个验收通过的任务，`learn()` 写一个“建议刷新项目页”的提醒到 curator 队列（不自动调模型）。
- pack：`constraints` 与 `rejected` 两页进 decisions 区并 must；另两页进 memory 区按预算。

### 5.2 过程记忆

- curator 已有 `thrashing / repetition` 观察；新增产出 `kind=procedure` 的条目提案：适用任务类型、前提、步骤、验证门槛。
- `len(evidence) ≥ 3` 的 procedure，curator 可提议升级为正式技能（沿用现有 skill 提案流程）。

### 5.3 长任务中途提醒

- 内置 worker：在第 6、11、16… 轮（`[pack] reminder_rounds`，默认 `[6, 11]` 后每 5 轮）追加一条 user 消息，内容为 decisions 区与 procedures 区的 L0 清单（≤ 200 token）。只追加，不修改前缀，保持稳定前缀缓存。
- 外部后端不做（无法注入中途消息）。

### 5.4 测试

- pages 提案格式与 token 上限；apply 后 pack 中出现 constraints/rejected。
- 提醒消息只追加、轮次正确、前缀 sha 不变。

## 6. P4（可选，最后做）：模型兜底精简

- 仅对 docs/skills 节和 resume 中的非代码说明文字：超预算 2 倍以上时，调用配置的便宜模型生成摘要。按 `sha256(原文+模型id)` 缓存到 `.agentkit/cache/pack/`。
- 代码块、diff、报错行原样保留（复用 `compress.is_severe` 与 fenced code 检测）。
- 默认关闭：`[pack] model_compress = false`。
- 摘要后仍需通过 3.8 保护词校验，否则丢弃摘要用原文截断。

## 7. 评测与合并门槛

- 扩展 `eval/run.py`：新增 `--pack on|off` 开关，对同一任务集各跑一遍。
- 报告字段：通过率、每个验收通过任务的总输入 token、worker 轮数、首次编辑前的搜索/读文件轮数。
- 新增一个记忆场景夹具 `eval/fixtures/memory_rejected/`：预置一条 decision（否决方案 X，硬约束 Y），任务 goal 诱导走 X；断言 worker 最终 diff 未采用 X（用 grep 检查特征字符串）。
- 门槛：通过率不下降；每通过任务 token 不上升（离线假模型下必须严格下降或持平）；记忆场景夹具通过。真实模型对比结果写入 docs/STATUS.md，注明样本数。

## 8. 交付顺序

1. `docs/v1.0-baseline.md` 登记 C-22；本设计稿放入 `docs/c22-memory-v2-packer.md`。
2. P1 → 提交 → 跑测试与 eval → P2 → … 每期在 CHANGELOG.md 的 Unreleased 下记一行。
3. 全部完成后开草稿 PR，描述里附第 7 节的指标表和 pack.json 样例。

## 9. 明确不做

- 不加向量库、知识图谱、服务器、云同步（团队共享靠把 `.agentkit/memory/` 提交到 git）。
- 不做每轮对话自动抽取写入。
- 不训练任何模型。
- 不改写代码与补丁内容。
- 不复制 OpenViking 的任何代码。

---

## 合并决定（owner 2026-12-07 12:30 批准，按 manager 评审意见并入现有链条）

- C-22 不另起分支/PR 线；其 P1 并入提示词精简器合同（一期施工图：分区预算数值、manifest 格式、tokens.py、`enabled=false` 逐字节回退 + 快照测试、memory_rejected 对抗夹具一并纳入验收）。
- P2 并入精简器二期 + 丝滑 WP2：三路 RRF（FTS + 锚点 + 新近度，无向量）成为召回的默认实现；丝滑 WP1 的 embedding 臂降为“评测不达标再加”，由第 7 节评测门槛裁决。
- 两处 manager 修订：(1) used/helped 以 pack.json 清单与验收结果的对照自动计算为主，工人自报（finish 参数 / USED_MEMORY 行）只作外部后端兜底；(2) §4.1 自动合并（Jaccard ≥ 0.8）再加一道门：同 kind 且锚点有交集才自动并，其余一律走提案。
- P3 项目页 + 过程记忆排在精简器之后；P4 与精简器 P4 合并。
- 交付方式按 0.2.10 直派链：随第 3 步（精简器）一并实现、验收、落地；C-22 在 docs/v1.0-baseline.md 的登记与设计稿入 docs/ 作为第 3 步的第一个切片。

---

## 增补（owner 2026-12-08，对照 Hindsight 复盘后批准三条，随第 3 步一并施工）

对照结论：召回 RRF、evidence 计数、项目页均已吸收；部署形态（本地 Markdown + Git）是我方优势，不动。未吸收且值得新增三条，均为纯脚本/规则，不引入模型：

1. **写入前扫密钥并打码（先做）** — 记忆写入路径（memory add、curate --apply、任何写回）先过一遍密钥/隐私模式扫描（参考 Hindsight Memory Defense 的模式集，约 45 种：API key、token、私钥块、口令赋值等）。命中即拦截并打码 + 报告，绝不静默存入。与脚本沉淀的「脚本不碰凭据」是同一条安全线在记忆侧的落地。
2. **冷启动：git 历史生成初始记忆提案** — 从仓库 git log、提交信息与旧任务记录里挖掘候选记忆条目，只出提案（走 curator 同一通道），manager 确认后才入库；绝不自动写入。解决新项目记忆从零积累的问题。
3. **记忆时间过滤** — 召回/查询支持 since/until 与「自某日起变更」过滤，条目已有日期字段，只需查询侧支持；支撑「上周改了什么」这类问法。

三条的验收并入第 7 节门槛：扫密钥需有对抗夹具（预置含密钥文本的写入尝试，断言被拦且打码）；冷启动提案需在 agentkit 自身仓库上实跑一次并由 manager 抽查；时间过滤需有边界用例测试。
