# CoffeeHub ☕ 连锁咖啡店动态排班智能体

面向赛题三「连锁咖啡店突发请假与动态排班智能体」的可运行 Demo：
**提交请假 → 主管审批 → 缺口识别 → 多约束候选筛选 → 模拟协商 → 排班变更单 / 极端缺人兜底审批**。

- Web UI：FastAPI + Jinja2 + 原生 JS，单页排班指挥台；**点击「本周人力概览」任意一天可切换当天班次看板**
- 周排班总览：`/schedule` 提供「班次视角」整周矩阵与「员工视角」个人周表，可一屏查看整周排班
- 默认排班为轮转班表：全职伙伴在早/午/晚班之间轮换，早班由 2 名全职 + 2 名兼职搭班，兼职承担早班与闭店补位，不是所有人每天都上早高峰
- 请假事件中心：`/events` 提供事件列表、筛选、详情与处理；点击事件即可查看缺口、协商、变更单、应急预案和智能体轨迹，并直接模拟员工回复或店长审批
- 并发请假协调：同一候选人不会被多个请假事件重复占用；先接受的事件优先落库，其他事件自动重新评估缺口、让位并顺延下一位候选，不会出现“待回复但点不动”的僵死状态
- 智能体：DeepSeek API（OpenAI 兼容）负责自然语言解析与变更解释
- 工具层：Python 确定性代码校验技能、证书、排班冲突、周/日工时、休息间隔、成本
- 数据层：SQLite（28 表 + 6 视图，含审计、规则评估、Agent 轨迹）
- 演示：一条命令启动；员工同意或拒绝可在页面按钮模拟

![CoffeeHub 总览](docs/screenshots/overview.png)

## 快速开始

```bash
cd CoffeeHub
# Python 3.10+
.venv\Scripts\python.exe -m pip install -r requirements.txt

# 配置 DeepSeek（不提交到仓库）
copy .env.example .env
# 编辑 .env，填入 DEEPSEEK_API_KEY

.venv\Scripts\python.exe run.py --reset
# 打开 http://127.0.0.1:8000
```

Linux/macOS 使用 `source .venv/bin/activate` 或 `.venv/bin/python`。

> 没有 API Key 也能演示：系统自动降级为规则解析，工具层校验、排班与变更单完全可用；配置 Key 后，事件解析与变更说明会调用 `deepseek-chat`。

## 演示场景

页面右侧「智能体事件台」的演示按钮会重置数据库，保证可重复演示。

| 场景 | 操作 | 观察点 |
| --- | --- | --- |
| ① 首选拒绝 → 顺延 | 点击「一键演示：首选拒绝 → 顺延」 | EMP008 以课程冲突拒绝，系统按顺位自动联系 EMP009 并接受；生成变更单：总工时不变，周成本 +¥68（4h 加班倍率） |
| ② 合规红线拦截 | 点击「演示：合规红线拦截」 | 触发 EMP002 请假后，展开“被合规拦截的候选”；EMP003 本周已排 46h，+4h=50h > 48h 上限，被 `R-LABOR-WEEKLY-CAP` 拦截并保留可复算快照 |
| ③ 极端缺人转审批 | 点击「演示：极端缺人转审批」 | EMP001、EMP009 同时请假，本地无合规资深咖啡师；生成跨店借调 + 本地补位 + 简化菜单预案，店长审批后执行，变更单与成本对比落库 |
| ④ 中午收银请假 | 点击「演示：中午收银请假」 | EMP010 郑爽周六中午（MIDDAY 11:00-15:00）请假，午间收银最低配置从 1 降到 0；候选 EMP007 周杰补位，验证“非早高峰班次”的缺口识别 |
| ⑤ 小时接力补位 | 点击「演示：小时接力补位」 | 07:00–09:00 与 09:00–11:00 由不同候补接力。逐一确认后才写入两段排班。 |

![EMP010 中午请假](docs/screenshots/emp010-midday-gap.png)

周排班总览（`http://127.0.0.1:8000/schedule`）：

![整周班次视角](docs/screenshots/week-schedule.png)
![周排班员工视角](docs/screenshots/employee-schedule.png)

请假事件中心（`http://127.0.0.1:8000/events`）：

![请假事件详情](docs/screenshots/event-detail-pending.png)
![事件处理结果](docs/screenshots/event-detail-resolved.png)
![并发请假协调](docs/screenshots/events-concurrent.png)

手动流程：

1. 选择请假员工（可选）并输入员工消息；
2. 点击「触发请假事件」提交申请。主管可在指挥台或请假事件中心同意或拒绝。同意后才计算缺口、筛选候补并按需发出通知。当前界面使用演示主管身份。
3. 在待回复卡片选择「模拟：同意顶班」或「模拟：拒绝」（可带拒绝原因）；
4. 同意后自动生成《排班变更单》，展示前后成本、工时、调整依据与规则校验；拒绝则自动顺延。

日期解析支持“周二 / 星期三 / 11月24日 / 明天 / 明早”等表达；**消息里明确写出的周几/日期优先于“明天”**，不会一律落到周六。例如“周二早班”会落到 2026-11-24，若该班次仍有富余人力，则只记录请假、不做无效调班。

![场景一变更单](docs/screenshots/scenario1-change-order.png)
![场景三应急预案](docs/screenshots/scenario3-emergency-plan.png)

## 系统架构

```text
浏览器 (templates/index.html + static/app.js)
        │  JSON API
FastAPI (coffeehub/api.py)
        │
Agent 编排 (coffeehub/agent.py)
  ├─ LLM 解析/解释 (coffeehub/llm.py, DeepSeek)
  ├─ 工具层硬约束 (coffeehub/rules.py + repo.py)
  ├─ 多方案求解 (coffeehub/solver_adapter.py + solver.py + solver_ir.py)
  └─ SQLite 事务 (coffeehub/db.py)
        │
28 表 + 6 视图 (coffeehub/sql/schema.sql)
```

关键设计：

- **LLM 不做硬约束判断**：LLM 只负责把自然语言转成结构化事件、把结果解释给店长；排班是否合规由 `rules.py` 的 SQL/Python 校验，数据库写 `rule_evaluation` 证据。
- **每个候选都留证**：`candidate_option` 同时保存 `ELIGIBLE` 与 `BLOCKED`；被拦截候选带规则码、原因、工时快照，页面可展开查看。
- **变更可复核**：`schedule_change` 头部成本/工时恒等式 + `change_item` 明细增量；校验“明细之和 = 头部增量”。
- **极端缺人不硬排**：无合规解时不写违规排班，生成 `emergency_plan` + `approval` + `inter_store_loan`，审批后才执行。
- **全链路追溯**：`correlation_id` 串联事件、案件、缺口、协商、变更、审计；`agent_run/agent_step` 保存工具轨迹。

## 目录

```text
CoffeeHub/
├── run.py                       # 启动入口
├── requirements.txt
├── .env.example                 # DeepSeek 配置模板（.env 已 gitignore）
├── coffeehub/
│   ├── config.py                # 配置、时区、演示日期
│   ├── db.py                    # SQLite 连接与初始化
│   ├── repo.py                  # 只读查询 / 看板数据
│   ├── rules.py                 # 候选硬过滤、评分、边际成本
│   ├── solver_adapter.py        # 将整段替班映射到求解器并生成多方案
│   ├── solver.py / solver_ir.py  # CP-SAT 模型与受限表达式
│   ├── llm.py                   # DeepSeek 客户端（解析/解释）
│   ├── agent.py                 # 事件编排、协商、变更、兜底审批
│   ├── api.py                   # FastAPI 路由
│   └── sql/                     # schema.sql + seed.sql
├── templates/index.html
├── templates/schedule.html      # 周排班总览
├── templates/events.html        # 请假事件中心
├── static/                      # app.js / style.css / schedule.js / schedule.css / events.js / events.css / favicon
├── tests/
│   ├── test_agent_flow.py       # 无浏览器回归测试
│   └── ui_smoke.py              # Playwright 页面冒烟测试（可选）
└── docs/screenshots/
```

## 主要 API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 排班指挥台 |
| GET | `/schedule` | 周排班总览（班次视角 / 员工视角） |
| GET | `/events` | 请假事件中心（列表 + 详情 + 处理） |
| GET | `/api/events` | 事件列表（含案件/缺口/待回复/审批摘要） |
| GET | `/api/state` | 看板 + 最近案件 + LLM 状态 |
| GET | `/api/cases/{id}` | 案件详情（候选、协商、变更、预案） |
| POST | `/api/events` | 解析消息并提交请假申请 |
| POST | `/api/cases/{id}/leave/decide` | 主管审批请假，`decision` 为 `approve` 或 `reject` |
| POST | `/api/cases/{id}/reply` | 模拟员工同意 / 拒绝 |
| POST | `/api/demo/scenario1` | 场景一：先拒后接 |
| POST | `/api/demo/extreme` | 场景三：极端缺人 + 预案 |
| POST | `/api/demo/relay` | 小时接力演示，基于当前演示数据触发请假 |
| POST | `/api/approvals/{id}/decide` | 店长审批并执行预案 |
| POST | `/api/reset` | 重置演示数据库 |
| POST | `/api/llm/check` | 测试 DeepSeek 连通性 |

## DeepSeek 配置

`.env`（已被 `.gitignore` 忽略，不会提交）：

```env
DEEPSEEK_API_KEY=你的 Key
DEEPSEEK_BASE_URL=https://api.deepseek.com
DEEPSEEK_MODEL=deepseek-chat
LLM_ENABLED=true
LLM_TIMEOUT_SECONDS=40
```

- 调用失败 / 未配置 Key 时自动使用规则解析兜底，并在页面标注“规则兜底解析”。
- 请求直连 `api.deepseek.com`；如网络环境需要代理，可设置 `HTTPS_PROXY` 环境变量。
- 解析结果会写入 `change_event.payload_json`，包含来源、模型、耗时、置信度，便于审计。

## 多方案求解

请假产生一个单人缺口时，系统先按数据库里的技能、证书有效期、班次冲突、工时与休息规则筛选候补。CP-SAT 用 60 分钟时间片建模，优先联系能覆盖整段的候补。整段方案按综合分、替班边际成本、员工 ID 排序。找不到整段候补或整段候补均拒绝时，系统逐小时检查人员可用性，并生成最多三组接力方案，优先减少参加人数，其次降低补位成本。

可在 `.env` 将 `COFFEEHUB_MIN_REPLACEMENT_HOURS` 设为 `1`（默认）或 `2`，重启后生效。两种设置都从缺口起点按 60 分钟切分，接力成员只接一段连续班，且至少达到设置时长。时长无法按小时分完的缺口转店长协调。

案件详情的 `candidates[].score_detail.solver` 包含整段方案的排序来源、求解状态和预计净成本。接力详情位于 `ranking_profile.relay`，显示各段起止、候补和补位成本。成员拒绝时保留已确认的时段并重算剩余安排，全部确认后复查资格并一次性落库。班次看板按实际同时在岗人数核算覆盖。多岗位或同一时刻缺多人时由店长协调。内置跨店借调场景按审批执行。

独立 Python 接口可调用 `coffeehub.solver.solve_alternatives(request, max_plans=3)`，Agent 增量请求可调用 `solve_agent_alternatives(request, payload, max_plans=3)`。默认按新增替班人员组合区分方案，传 `distinct_by="assignments"` 可区分每个具体时段的分配。各方案共享请求时限。

## 实时查看数据库

数据库文件：`data/demo.db`（SQLite，WAL 模式，支持读写并发）。

### 方式一：内置实时查看脚本

```bash
# 每 2 秒刷新：案件、缺口、周成本、最近审计、最近 Agent 步骤
.venv\Scripts\python.exe tools\watch_db.py

# 只刷新一次
.venv\Scripts\python.exe tools\watch_db.py --once

# 盯某张表（最近 20 行）
.venv\Scripts\python.exe tools\watch_db.py --table audit_log
.venv\Scripts\python.exe tools\watch_db.py --table agent_step
```

该脚本以**只读模式**连接数据库，不会影响 Web 服务写入；在页面触发请假、答复、审批时，脚本会自动刷新显示变化。

### 方式二：GUI 工具

- **VS Code**：安装 SQLite 扩展（如 SQLite Viewer），打开 `data/demo.db`；
- **DB Browser for SQLite / DBeaver**：打开 `data/demo.db`，用刷新按钮重新读取；
- 推荐直接查看这些表：`replacement_case`、`coverage_gap`、`candidate_option`、`negotiation`、`schedule_change`、`audit_log`、`agent_step`。

> 服务运行时数据库处于 WAL 模式，GUI 工具可以同时读取；不要用 GUI 开启写事务，以免与 Web 写入互相阻塞。

## 测试

```bash
# 无浏览器回归：请假 → 拒绝 → 顺延 → 同意 → 变更单；极端场景 → 审批 → 执行
.venv\Scripts\python.exe -m pytest -q

# 页面端到端（需先启动 run.py；使用本机 Chrome）
.venv\Scripts\python.exe tests\ui_smoke.py
```

## 已知边界

- 演示周固定为 2026-11-23 ~ 2026-11-29（种子数据），单时区 `Asia/Shanghai`；
- 演示数据库为单机 SQLite，没有登录/权限系统；生产需替换为 PostgreSQL + RLS；
- 员工回复由页面按钮模拟，未接真实 IM；排班变更不接薪资系统；
- 部分请假按实际缺勤时段计算覆盖。07:00–11:00 早班的员工说「10 点左右想离开」时，按 10:00–11:00 请假，保留 07:00–10:00 排班。缺少离岗时间时要求补充信息。班中请假需要保留前后两段，或请假涉及休息时段时，转店长协调。

---

## 附：赛题原文（保留）

### 赛题三：连锁咖啡店【突发请假与动态排班】智能体

深圳河套学院秋令营实训赛题 | 出题单位：商汤科技

| 字段 | 填写内容 |
| --- | --- |
| 题目名称 | **连锁咖啡店【突发请假与动态排班】智能体设计与实现** |
| 出题目的 | 围绕多约束条件下的门店人力突发变动场景，要求学生在有限时间内产出一个具备"事件触发—约束求解—协商确认—兜底审批"能力的异常响应型智能体，具体考察三大维度：<br><br>**1. 工程思维（40%）：** 考察对门店岗位配置、工时合规红线、成本控制及极端缺人降级预案的系统性拆解与风险统筹能力。<br><br>**2. 技术能力（40%）：** 考察智能体将自然语言事件转化为多约束条件筛选/重调度逻辑、模拟协商流转及处理冲突退回的工程实现能力。<br><br>**3. 成果效果（20%）：** 考察所产出智能体生成排班方案的合规性、成本透明度、极端场景兜底质量及对小微门店的落地实用性。 |
| 课题阐述 | **业务背景与痛点：** 周五晚间，连锁咖啡店店长突发收到员工发请假消息，次日早高峰面临人手短缺。门店运营要求高峰时段至少配备 1 名持证资深咖啡师与 2 名兼职，且须遵守单人周工时上限并控制加班成本。店长人工在群里逐一私聊问顶班、翻表核对技能和工时，既耗时又极易排错班。<br><br>**落地目标（最终产出）：** 设计并产出一个可独立运行、可交互演示的【突发请假与动态排班智能体】。收到请假等变动事件后，智能体自主扫描排班表定位岗位缺口；结合员工档案（技能标签、时薪、本周已排工时、空闲时段）与《排班合规规则》，筛选最优替补顺位，模拟向候补员工发送确认通知，确认后自动更新排班表，并输出带调整依据与成本变化的《排班变更单》供店长核对。<br><br>**参考异常情形（建议任选 1-2 类实现，也可结合业务自行设计）：** ① 首选被拒（1 号候补回复"明早有课来不了"，记录原因并自动顺延联系下一位合规替补，或给出拆班接力方案）；② 合规红线拦截（某员工主动愿意顶班，但加上该班次后周工时超标，系统拒绝安排并说明合规依据）；③ 极端缺人兜底（多名核心咖啡师同时请假、现有合规人力凑不齐最低配置时，不强行违规排班，生成"跨店借调"或"暂停复杂饮品"的应急预案转交店长审批）。<br><br>**自主发挥空间：** 完成核心闭环后，鼓励团队围绕多员工拆班组合优化、可视化排班看板或更贴近真实门店的排班策略（如老带新、客流预测联动）自由发挥。 |

第 6 页

深圳河套学院秋令营实训赛题 | 出题单位：商汤科技

| 字段 | 填写内容 |
| --- | --- |
| 技术参数 | **1. 智能体交付形态：** 最终产出须为一个可运行、支持事件触发与状态更新的动态调度智能体（Web 页面或命令行 CLI 演示均可）；技能匹配与周工时上限等硬性约束建议由代码工具校验，避免违规排班。<br><br>**2. 协商流转与落盘：** 支持模拟员工"同意/拒绝"回复驱动状态更新；排班调整须写入模拟排班表（本地 JSON 或内存状态均可）并展示调整前后的成本/工时对比。<br><br>**3. 异常与兜底边界：** 在跑通正常替补流程基础上，至少实现 1-2 类异常分支（含至少 1 处合规拦截或转店长审批的兜底边界）。<br><br>**4. 可追溯与现场验证：** 留存候补排序依据与调整日志，支持现场通过切换员工回复或追加请假事件进行动态演示验证。 |
| 数据与环境 | 本题不提供企业专有数据，由参赛队借助 AI 工具自行构造业务数据与模拟环境。建议轻量构造：6-10 名全职/兼职店员档案、1 张简明基础排班表与 1 份《门店排班合规与成本规则》，员工回复可通过页面按钮或命令行输入模拟触发。 |
| 评估指标 | **1. 工程思维维度：** 多约束排班规则拆解清晰度、异常回退路径及极端缺人降级预案的统筹合理性。<br><br>**2. 技术能力维度：** 约束校验工具与大模型协同架构的合理性、状态更新规范性及现场动态验证的稳定性。<br><br>**3. 成果效果维度：** 所产出智能体的端到端运行完整度、排班变更单清晰度（含成本与依据）及在连锁零售场景下的实际落地价值。 |

第 7 页
