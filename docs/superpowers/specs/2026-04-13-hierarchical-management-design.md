# 分层管理架构设计

## 概述

将 HiveCore 的多 Agent 编排从扁平结构（1 个 Manager + N 个 Agent）改造为分层结构（总经理 → 部门经理 → Agent + QA），使系统能处理任意类型的项目（代码、媒体、数据、设计等），而不仅限于代码项目。

## 核心原则

1. **统一架构，无退化路径**：单域项目 = 只有 1 个部门的多域项目，流程完全一致
2. **部门自治**：部门经理自主完成从共识到验收的全流程，总经理只做跨域协调
3. **验收分层**：部门 QA 验技术质量，总 QA 验需求满足度和用户体验
4. **任务认领制**：需求和问题由部门经理自认领，不由上级分配
5. **Skill 驱动（预留）**：Agent 是通用容器，差异由 Skill 注入（Skill 中心化单独设计）

---

## 三层角色

| 角色 | 容器类型 | 实例数 | 职责 |
|------|---------|--------|------|
| **总经理** | Python Orchestrator 容器（现有改造） | 1 | 需求分域、创建所有容器、跨域事件总线、持续协调、总验收调度 |
| **部门经理** | Claude Code 容器 | 1~4 per project | 按结构化 Skill 自主运行部门全流程：分会共识 → 任务分配 → 执行监督 → 触发部门 QA → 部门增量轮 |
| **工作 Agent** | Claude Code sidecar 容器（现有） | 1~N per dept | 执行具体任务，只和本部门经理通信 |
| **部门 QA** | Claude Code 容器 | 1 per dept | 独立于规划过程，只做技术质量验收 |
| **总 QA** | Claude Code 容器 | 1 per project | 端到端用户视角验收，包含 UI/UX 测试 |

---

## 容器拓扑

```
单域项目（如纯代码项目）：

  ECI: orchestrator (Python)
    ├─ ECI: dept-mgr-0 (Claude Code)
    ├─ ECI: agent-frontend (Claude Code)
    ├─ ECI: agent-backend (Claude Code)
    ├─ ECI: qa-dept-0 (Claude Code)
    └─ ECI: qa-total (Claude Code)


多域项目（如代码 + 视频 + 数据）：

  ECI: orchestrator (Python)
    │
    ├─ ECI: dept-mgr-code (Claude Code)
    ├─ ECI: agent-frontend (Claude Code)
    ├─ ECI: agent-backend (Claude Code)
    ├─ ECI: qa-dept-code (Claude Code)
    │
    ├─ ECI: dept-mgr-content (Claude Code)
    ├─ ECI: agent-video (Claude Code)
    ├─ ECI: agent-copywriter (Claude Code)
    ├─ ECI: qa-dept-content (Claude Code)
    │
    ├─ ECI: dept-mgr-data (Claude Code)
    ├─ ECI: agent-analyst (Claude Code)
    ├─ ECI: qa-dept-data (Claude Code)
    │
    └─ ECI: qa-total (Claude Code)
```

所有容器由 Orchestrator 统一创建，部门经理不具备创建/销毁容器的权限。

---

## 用户流程（本期）

**本期前端不改动。** 分层管理纯粹是后端执行优化，用户操作习惯不变。

```
现有流程（保持不变）：
  输入需求 → 确认需求 → suggest-agents（扁平 roles）→ 确认团队 → 执行
                                                              │
                                                              ▼
                                                    后端自动分域，启动分层管理
```

### 自动分域

执行启动时（`POST /projects/{id}/execute/`），Orchestrator 在创建容器前自动分域：

1. 读取 project 的 requirements + team_members
2. LLM 分析 requirements，将其分组为 departments
3. 将 team_members 按角色匹配分配到对应 department
4. 每个 department 自动附加 1 个部门经理 + 1 个 QA agent
5. 创建 1 个总 QA agent
6. 分域结果存入 DB 的 Department 表

```python
# orchestration/tasks.py - 执行启动时
team_members = project.team_members.all()
requirements = project.requirements.all()

# LLM 自动分域
departments = auto_split_into_departments(requirements, team_members)
# → [{"name": "代码部", "requirements": [req-1,2,3], "members": [tm-1,tm-2]},
#    {"name": "内容部", "requirements": [req-3,4], "members": [tm-3,tm-4]}]

# 存入 DB
for dept in departments:
    db_dept = Department.objects.create(project=project, name=dept["name"])
    db_dept.requirements.set(dept["requirements"])
    # team members 关联到 department
    ...

# 启动分层管理
dept_configs = build_dept_configs(departments)
orchestrator.run_hierarchical(dept_configs)
```

注意：`requirements` 是多对多关系，同一个 requirement 可以出现在多个部门中，每个部门负责该需求在其领域内的部分。

### 未来流程（Skill 中心化后）

Skill 中心化完成后，前端流程改造为：

```
输入需求 → LLM 分析 → 展示：需求 + 部门结构 + Skills 用量预估 → 用户确认 → 执行
```

一个确认页合并需求确认和团队结构确认，同时展示 Skills 计费预估。suggest-agents 步骤合并或取消。

### 数据模型

新增 `Department` 模型，关联 Project：

```python
class Department(models.Model):
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="departments")
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    requirements = models.ManyToManyField(Requirement, related_name="departments")

class TeamMember(models.Model):
    # 现有字段...
    department = models.ForeignKey(Department, on_delete=models.CASCADE, null=True, related_name="members")
    is_dept_manager = models.BooleanField(default=False)
    is_qa = models.BooleanField(default=False)
```

---

## 全链路执行流程

### Phase 1: 总会（Orchestrator Python）

执行启动时，Orchestrator 读取 DB 中的 departments 结构：

1. 为每个部门经理生成 `role_brief`（部门职责、管辖范围、跨域依赖）
2. 为每个部门生成 config 包：
   - requirements 子集（本部门认领的）
   - agent 列表（本部门的工作 agent）
   - QA agent 信息
   - 跨域依赖声明（需要等待/提供什么）
   - 部门经理的 CLAUDE.md 和 Skills
3. 创建所有 ECI 容器（部门经理 + agents + QA）
4. 将 config 写入各部门经理容器的 `/workspace/`
5. 启动所有容器

### Phase 2: 分会 + 执行 + 部门验收（各部门并行，自治）

部门经理按结构化 Skill 自主执行。主 Skill 调用子 Skill：

```
/dept-consensus   → 和 agent 讨论技术方案、确定分工
/dept-assign      → 给每个 agent 生成 brief、分配任务、给 QA 生成验收标准
/dept-monitor     → 监控 agent 进度、处理依赖和冲突
/dept-review      → 收集 agent 产出，交给 QA agent 验收
/dept-fix         → 根据 QA 报告安排增量修复，回到 /dept-assign
```

#### 部门内循环

```
分会共识 → 分配任务 → 执行 → QA 验收
                                │
                          通过？─┤
                          │     │
                          否    是
                          │     │
                          ▼     ▼
                      增量轮   上报总经理"部门达标"
                     (回到分配任务)
```

部门 QA 的验收策略由部门经理在 `/dept-assign` 阶段生成，写入 QA agent 的 CLAUDE.md。不同部门的 QA 自然有不同的验收方式：
- 代码部 QA：build 检查、curl API、Playwright 测试
- 内容部 QA：文件存在性、格式校验、LLM 内容审查
- 数据部 QA：schema 验证、数据质量脚本、报告完整性

### Phase 3: 总经理持续协调（贯穿 Phase 2）

Orchestrator 运行事件总线，处理跨域事件：

| 事件类型 | 示例 | 处理方式 |
|----------|------|---------|
| 依赖就绪 | 代码部的 API 上线 | 通知内容部可以对接 |
| 依赖请求 | 内容部需要产品数据 | 转发给代码部 |
| 跨域冲突 | API 格式变更影响前端 | 协调双方部门经理 |
| 部门达标 | 代码部完成并通过部门验收 | 记录状态，等待所有部门达标 |

事件总线实现：Orchestrator 暴露 HTTP endpoint，部门经理通过 manager MCP 工具上报/监听事件。

### Phase 4: 总验收

所有部门达标后，总经理启动总验收：

1. 总 QA agent 被激活
2. 总 QA 的验收维度：
   - **需求覆盖**：逐条审查每个 requirement，检查各部门产出合起来是否完整覆盖
   - **UI/UX 端到端**：如果有 Web 产物，打开浏览器走完整用户流程，截图验证
   - **跨域集成**：前端是否正确调用了后端 API？视频是否引用了正确数据？
   - **整体一致性**：风格统一、数据一致、命名规范
3. 总 QA 输出验收报告 + 评分

#### 总增量轮

总验收失败后：

```
总 QA 输出失败清单
  → 总经理发起认领会议
  → 各部门经理认领本部门相关的问题
  → 跨域问题由总经理协调多部门联合认领
  → 所有问题必须有归属（无人认领时总经理强制分配）
  → 相关部门进入增量轮
  → 修复完成后重新总验收
```

---

## 通信机制

### 通信矩阵

| 发起方 → 接收方 | 方式 | 用途 |
|-----------------|------|------|
| 总经理 → 部门经理 | 写文件到 /workspace/ + HTTP push | 初始 config、跨域通知、认领会议 |
| 部门经理 → 总经理 | HTTP 回调（Orchestrator REST endpoint） | 上报达标、请求跨域协调、认领问题 |
| 部门经理 → 工作 Agent | manager MCP → A2A HTTP | 分配任务、查询状态、收集结果 |
| 部门经理 → QA Agent | manager MCP → A2A HTTP | 触发验收、传递验收标准 |
| 工作 Agent → 部门经理 | A2A HTTP 回调 | 报告进度、请求帮助 |
| 工作 Agent ↔ 工作 Agent（同部门） | peer-comm MCP | 同部门 agent 间协作 |

### manager MCP 工具集

部门经理容器内本地运行的 MCP server，封装了 A2A HTTP 调用：

```
工具列表：
  assign_task(agent_id, task_description, brief, skills) → task_id
  get_agent_status(agent_id) → {status, progress, current_task}
  collect_deliverables(agent_id) → {files[], summary}
  trigger_qa(qa_agent_id, deliverables, acceptance_criteria) → qa_report
  report_to_orchestrator(event_type, payload) → ack
  listen_cross_domain_events() → [events]
  send_peer_message(dept_manager_id, message) → ack  // 通过 orchestrator 中转
```

### 跨域事件总线

Orchestrator 暴露的 REST API：

```
POST /events/publish    ← 部门经理上报事件
GET  /events/subscribe  ← 部门经理轮询事件（长轮询或 SSE）
POST /events/claim      ← 部门经理认领需求/问题
GET  /events/claims     ← 查看认领状态
```

---

## Workspace 与文件隔离

### Volume 结构

```
/workspace/
  ├─ shared/                    ← 全局共享（所有容器可访问）
  │    ├─ contracts/            ← 跨域 API 契约
  │    ├─ deliverables/         ← 最终交付物（总验收对象）
  │    └─ events/               ← 事件文件（备用通信通道）
  │
  ├─ dept-{name}/               ← 部门 workspace（部门经理 + 本部门 agent + 本部门 QA）
  │    ├─ repos/                ← git 仓库（代码部门）
  │    ├─ deliverables/         ← 部门产出
  │    ├─ _agent-homes/         ← 各 agent 的配置目录
  │    │    ├─ {agent-id}/
  │    │    │    ├─ settings.json
  │    │    │    └─ team_peers.json
  │    │    └─ {qa-agent-id}/
  │    └─ shared/               ← 部门内共享
  │         ├─ contracts/       ← 部门内 API 契约
  │         └─ acceptance/      ← QA 验收标准和报告
  │
  └─ total-qa/                  ← 总 QA workspace
       └─ reports/              ← 总验收报告
```

### Volume Mount 规则

| 容器 | 挂载 | 权限 |
|------|------|------|
| Orchestrator | `/workspace/` 全部 | 读写 |
| 部门经理 | `/workspace/dept-{name}/` + `/workspace/shared/` | 读写 |
| 工作 Agent | `/workspace/dept-{name}/` | 读写 |
| 部门 QA | `/workspace/dept-{name}/` | **只读** |
| 总 QA | `/workspace/shared/` + 所有 `/workspace/dept-*/deliverables/`（只读） | 只读 |

部门 QA 只读挂载确保验收过程不会修改被验收的产出。

---

## 两层验收对比

| 维度 | 部门 QA | 总 QA |
|------|---------|-------|
| 执行者 | 部门 QA agent（Claude Code） | 总 QA agent（Claude Code） |
| 视角 | 技术质量 | 用户体验 + 需求满足度 |
| 验收标准来源 | 部门经理在 /dept-assign 阶段生成 | 总经理根据原始 requirements 生成 |
| 代码项目检查 | build 通过、API 返回正确、单元逻辑 | 打开页面、走完用户流程、截图 |
| 内容项目检查 | 文件存在、格式合规、内容完整 | 视频播放流畅、与需求匹配 |
| 数据项目检查 | schema 验证、数据质量 | 报告可读性、结论正确性 |
| 跨域检查 | 不负责 | API 衔接、数据一致、风格统一 |
| 失败后触发 | 部门内增量轮 | 总增量轮（认领制） |
| 工具 | curl、脚本、文件检查 | Playwright、LLM 审查、截图 |

---

## 任务认领机制

### 首轮认领

Phase 1 总会中，总经理将所有 requirements 发布给部门经理：

```
总经理 → 所有部门经理：
  以下是项目 requirements，请认领你部门负责的部分。
  注意：一个 requirement 可以被多个部门认领（各负责其领域内的部分）。
  
  req-1: 实现用户登录功能
  req-2: 开发商品展示页面
  req-3: 制作产品宣传视频并嵌入展示页
  req-4: 分析历史销售数据
```

各部门经理通过 `POST /events/claim` 认领：

```json
// 代码部经理认领
{"dept": "code", "claims": [
  {"req_id": "req-1", "scope": "前后端登录功能完整实现"},
  {"req_id": "req-2", "scope": "商品展示页面前后端开发"},
  {"req_id": "req-3", "scope": "视频播放器组件和嵌入逻辑"}
]}

// 内容部经理认领
{"dept": "content", "claims": [
  {"req_id": "req-3", "scope": "产品宣传视频的拍摄脚本和剪辑"},
  {"req_id": "req-4", "scope": "销售数据可视化图表和分析报告"}
]}
```

总经理检查覆盖完整性：每个 requirement 至少被一个部门认领。未被认领的 requirement 由总经理协调分配。

### 增量轮认领

总验收失败后，总 QA 输出问题清单，部门经理认领：

```
总 QA 报告：
  issue-1: 购物车数量不更新 (req-2)
  issue-2: 视频中公司名拼写错误 (req-3)
  issue-3: 展示页调用的 API 路径和后端不一致 (req-2, req-3 跨域)

认领结果：
  代码部：认领 issue-1（前端 bug）、issue-3 的后端部分
  内容部：认领 issue-2（文案错误）、issue-3 的前端嵌入部分
```

跨域问题由总经理协调，确保双方部门的修复方案兼容。

---

## 对现有系统的改造范围

### 需要改造的模块

| 模块 | 文件 | 改造内容 |
|------|------|---------|
| 数据模型 | `api/models.py` | 新增 Department 模型，TeamMember 加 department FK |
| 自动分域 | `orchestration/domain_splitter.py` | 新建：LLM 分析 requirements → 分组为 departments |
| 容器编排 | `orchestration/container_orchestrator.py` | 新增 `run_hierarchical()` 主循环 |
| ECI 启动 | `orchestration/eci_launcher.py` | 支持创建部门经理 + QA 容器 |
| 部门经理 Skills | `orchestration/dept_manager_skills/` | 新建：dept-consensus, dept-assign, dept-monitor, dept-review, dept-fix |
| manager MCP | `orchestration/manager_mcp/` | 新建：部门经理专属 MCP server |
| 事件总线 | `orchestration/event_bus.py` | 新建：跨域事件发布/订阅/认领 |
| Workspace | `orchestration/workspace_manager.py` | 支持按部门隔离 volume |
| 总验收 | `orchestration/_acceptance.py` | 拆分为部门验收逻辑（移入 Skill）+ 总验收逻辑 |
| 执行任务 | `orchestration/tasks.py` | config 构建支持部门结构 |

### 不需要改造的模块（本期）

| 模块 | 原因 |
|------|------|
| 前端全部 | 本期前端不改动，分层管理对用户透明 |
| suggest-agents API | 返回格式不变，分域在执行阶段后端自动完成 |
| Agent 容器镜像 | 通用 Claude Code 容器，不变 |
| A2A 协议 | 现有 HTTP 通信复用 |
| peer-comm MCP | 同部门 agent 间通信不变 |
| reflection MCP | agent 自省机制不变 |
| Git daemon / delivery repo | 部门内 git 流程不变 |
| SSE bridge | 扩展事件类型，但机制不变 |

---

## 边界约束

1. **部门数量上限**：单项目 ≤ 4 个部门，避免协调爆炸
2. **部门经理不创建容器**：所有容器由 Orchestrator 统一管理
3. **部门结构不可运行时变更**：执行启动时由 LLM 自动分域并锁定，执行期间不增减部门
4. **总增量轮上限**：总验收最多重试 N 轮（可配置，默认 2），超过则终止并报告
5. **部门增量轮上限**：部门验收最多重试 M 轮（可配置，默认 3），超过则以当前状态上报
6. **Skill 中心化推迟**：本期 Agent 仍使用现有 template/brief 机制，Skill 市场化独立设计
