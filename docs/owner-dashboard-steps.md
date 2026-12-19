# 执行步骤拆分 — 老板视图 + Mira 借鉴（S1–S4）

Origin: tan 2026-12-20 02:08 CST — 那边员工活没干完，等他干完再推设计文档；先跟 Gemini 拆成好执行的步骤，继续让那边员工干。
Inputs: dashboard-design-fusion.md（融合设计）；Gemini 第二轮拆分原文 gemini-dashboard-steps-raw.md（2026-12-20 02:10 CST，自动挡）。
Manager 校正：Gemini 的文件路径全是 [ASSUMPTION]，下表换成真实路径；步骤顺序与验收基本采纳。

## 真实落点（校正后）
- S1/S2 主管侧：巡逻 cron 在 ~/workspace/goals/agentkit-v0-2-0-testing/crons/minutely/direct-chain-patrol__interval@20m.md；状态文件 hidden_files/direct-chain-state.txt、patrol-gh-watermark.txt、agy-quota-state.txt；快照写 hidden_files/dashboard-snapshot.json；面板是 Space「老板视图原型」(lao-ban-shi-tu-yuan-xing)，二期由主管改版读快照（静态页嵌数据、巡逻后刷新），不是仓库里的 dashboard/ 目录。
- S3/S4 工具侧：仓库 ~/workspace/repos/agentkit，包 agentkit/（cli.py、dispatch.py、context.py 等真实模块；pack 组装在 context/scheduler 相关模块，动手前先 grep 定位，勿凭 Gemini 猜测路径）。

## S1 主管侧面板二期（现在可做，不碰接手工具）
- S1.1 快照写入器：巡逻每轮原子写 dashboard-snapshot.json（schema_version、generated_at、每项 verified_by=gate/receipt/proxy、脱敏）。验收：夹具含假密钥断言零泄漏、JSON 合法、每项有 verified_by。主管独立跑测试+看真快照。
- S1.2 needs-you 排序：awaiting_owner → awaiting_manager → stale 子标记（活跃片>3h、老板事项>24h）→ done；running 不进置顶；聊天记录 dispatchable=false。验收：全状态夹具断言顺序/stale/排除。
- S1.3 面板读快照+过期显示：年龄徽章+verified_by 标，>45m 暗黄、>2h 灰色过期；已落地链条带（版本增量+CI 红转绿）；无假动画、无游戏化计数。验收：10m/50m/3h 三档夹具截图核对（手机视口）。
- S1.4 真"叫主管"：点击把 item_id+verified_by+年龄+紧凑上下文发进主聊天；防重复点击、失败有提示。验收：主管真点一次确认收到。

## S2 主管侧巡逻提醒（只提醒，永不改契约）
- S2.1 重复文件检测：两活跃片 git diff --name-only 重叠 → duplicate_work 提醒进巡逻报告+快照。验收：重叠夹具恰好一条、 disjoint 零条；回放近 24h 清单。
- S2.2 危险命令扫描：命令日志静态正则（强推、递归删除、凭据转储等），提醒带规则 ID+脱敏片段。验收：历史日志回放误报 <15%，正常 git/pytest 不触发；规则触发 3 次无真事故降只记日志。

## 门（接手工具现有队列，不动）
真实模型 benchmark（v0.3.60 框架已落地）→ 任务排序代码区。S3/S4 在此之前不动契约/pack 表面，免得污染 benchmark 对照。

## S3 一行角色进工具（benchmark 后）
- S3.1 role_line 冻结字段+派单 lint：主管写、≤120 字动词+范围、绑定契约哈希。验收：改 role_line 使哈希失效；空/超长 lint 拒绝。
- S3.2 pack 头部注入：身份行渲染，不占记忆/技能区预算，紧预算下不被截。验收：最小预算夹具断言原文在头部、零区预算消耗；主管抽看一份真 pack。

## S4 status --json v1（benchmark 后）
- S4.1 导出+脱敏：信封 schema_version/generated_at/gate_verdict/staleness_sec/needs_you[]/workers[]（含 role_line）/queue[]/landed[]（含 CI 真门结果）/infra{}；每项 verified_by；禁密钥/凭据/env/私有路径/未脱敏 prompt。验收：schema 校验+密钥注入零泄漏+排序与 S1.2 一致。
- S4.2 面板切换读 status --json：过期徽章与链条带不变。验收：CLI 与面板 needs_you 顺序/staleness 一致性测试零差异。

## 明天第一步与风险（Gemini，主管认可）
第一步 S1.1：解锁 S1+S2、纯主管侧、零风险打扰接手工具、第一天就立脱敏+verified_by 纪律。
风险序：1) 过期/代理数据洗成"实时真相"（S1.1–S1.3，verified_by 必须分清）；2) 危险命令正则误报疲劳（S2.2，回放误报门先过再开通知）；3) 范围蔓延进接手工具在跑的表面（S3/S4 严守 benchmark 门）。

## 交付方式（tan 定）
那边员工当前活干完后：设计文档（dashboard-design-fusion.md）+ 本步骤表一起推上去（仓库 docs 或 HANDOVER 队列追加），员工按 S3/S4 顺序领；S1/S2 主管侧由 Muse 做或同样交员工，待 tan 定。

## 修正案（2026-12-20，owner 批准）— 面板必须可移植，不绑 Muse

1. 面板交付物是仓库里的 `dashboard/` 静态站（纯 HTML/CSS/JS、无构建、无后端、无数据库），读同目录 `dashboard-snapshot.json`（S4 后读 `status --json` 输出）。Muse Space 只是宿主之一；自建 VPS 用任意静态服务器（nginx/Caddy/`python -m http.server`）挂同一目录。
2. 快照路径可配置，默认在面板同目录。JSON 与宿主无关：不许出现 Muse 路径/chat ID/goal ID。既有规则不变：schema_version、generated_at、每项 verified_by、脱敏、年龄徽章（>45m 暗黄、>2h 灰色过期）。
3. "叫主管"是适配器，不是写死的主聊天：固定 payload（item_id+verified_by+年龄+紧凑上下文），Muse 主聊天 / webhook / 邮件 / 机器人都是适配器。S1.4 验收：本地 mock webhook 收到 payload，且 Muse 适配器真送达一次；防重复点击与失败提示不变。
4. 自建访问控制：只绑 localhost/Tailscale，或反向代理加 Basic Auth。快照已脱敏也永不公网裸奔。
5. S1.3 验收加可移植一条：`dashboard/`+夹具快照拷进干净目录，`python -m http.server` 挂载，手机视口渲染正确、过期徽章 10m/50m/3h 三档正确，全程零 Muse 运行时。S4.2 只换 JSON 来源，渲染与徽章不变。
