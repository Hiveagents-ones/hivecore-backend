# Skills 一等公民迁移设计：从 Agent 个体到模板 + Skill 装配

> **状态**：设计稿，待评审实施
> **范围**：从"需求确认 → 团队组建"链路，把一等公民从 Agent 切到 Skills；Agent 由特别个体退化为模板（躯壳）
> **硬约束**：现有工作框架必须**全程零生产影响**；任何阶段失败都能立即回滚
> **配套**：`docs/skill-factory-design-v1.md`（终态技术设计）、`docs/roadmap-internal-v1.md`（产品路线图）
> **更新日期**：2026-04-28

---

## 1. 背景与目标

### 1.1 问题

当前 HiveCore 的"团队组建"链路里，**Agent 是一等公民**：

- `AgentRegistry / AgentRegistryEntry` 维护 agent 身份、领域、标签
- `TeamSelector` 由 LLM 选 `agent_id`，命中失败时产 `AgentSpec(system_prompt, ...)` → `_spawn_agent_with_spec` 创建新 agent 实例
- `agent_template ∈ {code-frontend, code-backend, design, research}` 决定 CLAUDE.md 工作模式
- `_build_agent_skills` 在容器启动时由 LLM enrich + AI search 即兴生成 SKILL.md 写到 `/home/node/.claude/skills/{agent_id}/`

这套机制下：

- Agent 的"个性"嵌在 `system_prompt` 里，每次重造，无法跨项目沉淀
- 模板按职业分类（前端/后端/设计/研究），新增领域就要新增模板，不可控
- Skills 只是"运行时即兴产物"，不是可发布、可演化、可共享的一等对象
- 创作者无路径介入

### 1.2 目标终态

把差异化从"模板"层下沉到"skills"层（详见 `docs/skill-factory-design-v1.md`）：

- **躯壳 / 模板**按权限档位（5 档），不按职业，平台维护、几乎永不膨胀
- **Skills 七类**（persona / persona_modifier / knowledge / workflow / tools / gates / memory / collaboration）作为可发布、可叠加的一等对象
- **Composer** 负责装配：`(body, skill_ids[]) → CLAUDE.md + skills/* + mcp.json + hooks.json`
- 用户主交互 = 挑/编 skills；档位由系统从 skills 推导，不强迫用户理解
- AA 推荐 "creator preset"，不再 LLM 即兴造 agent_id
- 创作者通过 Skill Factory 0 门槛创作，跑冷启动 D4 真实数据
- 沉淀链路：`SkillRegistry`（带 usage / success / 失败模式）→ 创作者仪表盘 → Skill Wizard 自调

### 1.3 本 spec 的范围

本 spec 仅覆盖**底层迁移路径**：从现状到"内部已是 Composer + Skills 在跑"的阶段 1-3，并定义阶段 4-5 的清理路径（与配套 Sprint 协调）。

**不在本 spec 范围**：

- Skill Factory 创作流水线细节（见 `docs/skill-factory-design-v1.md`§7）
- Skill 七类各自的 schema 完整定义（见 `docs/skill-factory-design-v1.md`§4）
- 前端改造（TeamFormTree / MonitoringPage / Skill 库 UI / Skill Wizard UI）（见 `docs/roadmap-internal-v1.md` Part 3）
- 冷启动 D4 评估算法（见 `docs/skill-factory-design-v1.md`§8）
- Manager Agent / 嵌套 Round / 多部门（路线图阶段 3+）

---

## 2. 总体策略：旁路 + 等价适配

三条核心原则：

### 2.1 旁路先行

新数据结构（`AgentBody / Skill / Preset`）和新 `Composer` 先存在于独立模块（`orchestration/composer/`），**不被运行时关键路径 import**。新代码任何 bug 都不可能影响现有产线。

### 2.2 等价校验是切换闸门

把现有 4 个 `agent_template` + `_build_agent_skills` + `system_prompt` 链路产出的 `CLAUDE.md / SKILL.md / mcp.json / hooks.json` 全部 snapshot，新 Composer 必须能产出 byte-equivalent 或 semantic-equivalent 的产物，否则 feature flag 不许打开。

Snapshot 取自：

- `agent_templates/{code-backend,code-frontend,design,research}/__init__.py` 中 `CLAUDE_MD / PLAN_GUIDANCE / REPO_GUIDANCE` 三个常量
- 在线跑 5 个真实项目（不同档位、不同 spawn 路径），录下 `_build_agent_skills` 实际产物
- `container_orchestrator.py:5394+` 的 `_build_agent_skills` 路径产出的 `SKILL.md` + `references/*.md`

### 2.3 替换是"内部实现"，不是"新概念"

阶段 1-3 全程：

- LLM prompt（`TEAM_ANALYSIS_PROMPT_WITH_TOOLS / TEAM_ANALYSIS_PROMPT`）不变
- `AgentSpec` schema、`TeamSelection / RoleAssignment` 数据结构不变
- 前端 TeamFormTree、MonitoringPage 不变
- `container_orchestrator` 公共调用接口不变
- 用户感知不到任何变化

新概念面向用户的暴露时机统一推迟到阶段 4，配套前端改造和 Skill Factory 一起上。

---

## 3. 当前流程剖析（基线）

### 3.1 关键代码地标

| 模块 | 关键文件 | 关键符号 |
|---|---|---|
| 需求拆解 | `src/agentscope/scripts/_spec.py:76-264` | `collect_spec` |
| 选团（单选） | `src/hivecore_core/aa/_selector.py` | `AssistantAgentSelector` |
| 选团（多选） | `src/hivecore_core/aa/_team_selector.py:120+` | `TeamSelector / TeamSelection / AgentSpec` |
| Spawn agent | `src/hivecore_core/ones/intent.py:240-326` | `_spawn_agent_with_spec` |
| 注册表 | `src/hivecore_core/aa/_agent_registry.py` | `AgentRegistry / AgentRegistryEntry / CORE_DOMAINS` |
| 注册表服务 | `execution/services/agent_registry.py` | `AgentRegistryService.initialize_registry` |
| 启动器入口 | `execution/hivecore_runner.py:141-170` | 调 `initialize_registry` |
| Manifest | `src/hivecore_core/ones/manifest.py` | `AgentManifest`（含 `skill_ids` 字段） |
| 模板 | `orchestration/agent_templates/__init__.py` | `get_template / get_plan_guidance / get_repo_guidance` |
| Skill 注入 | `orchestration/container_orchestrator.py:5394+` | `_build_agent_skills` |
| 工作目录构建 | `orchestration/workspace_manager.py:1207` | `create_agent_clone(template=...)` |

### 3.2 现状的几个关键事实（迁移必须基于这些事实）

**事实 1：AgentRegistry 实际承载比命名暗示的轻**

- `register_builtin_agents()` 已经返回 0（`execution/services/agent_registry.py:181-190`，注释说 "Built-in expert agents have been removed"）
- `_spawn_agent_with_spec()` spawn 出的 agent **只放内存 `_runtime_agents` dict，不显式调用 `registry.register_agent()`**（`intent.py:240-326`）
- `registry.json` 实际持续写入的内容主要是 8 个 core domain（每次启动都被 `initialize_registry` 重写）

**事实 2：TeamFormTree 的"角色显示"和 AgentRegistry 关系不大**

`agent_role_labels` 来自 LLM 在 `TEAM_ANALYSIS_PROMPT` 里每次自由命名（"backend_dev" / "member-crud-expert"），不是从 `AgentRegistryEntry.name` 读出。所以 AgentRegistry 改动**不影响前端显示**。

**事实 3：`AgentManifest.skill_ids` 字段已经存在**

`src/hivecore_core/ones/manifest.py:330` 已经有 `skill_ids: list[str]`，但当前只用于"从 Claude Code skill 仓库装 owner/repo@skill-name"，不是真正的"装配输入"。可以复用为新装配输入的字段。

**事实 4：4 个 agent_template 是字符串拼接**

`orchestration/agent_templates/__init__.py` 是纯 Python 字符串模板，`get_template(name, role=...)` 仅做 `{role}` 替换。Composer 等价产出非常容易做到 byte-equivalent。

---

## 4. 阶段切片

### 阶段 0 — 观察 + 锚点（0 风险，1 周）

**目标**：建立 parity 测试基线。

**做什么**：

1. 录制 snapshot：4 个 `agent_template` 的 `CLAUDE_MD / PLAN_GUIDANCE / REPO_GUIDANCE` 字符串，按 `(template_name, role)` 笛卡尔积全部展开（约 4 × 6 个 role = 24 个 fixture），写入 `tests/composer_parity_fixtures/templates/*.md`。
2. 跑 5 个真实项目（覆盖：单 agent / 多 agent / 含 spawn / 不同档位需求），用 `tee` 拦截 `_build_agent_skills` 写文件的内容，存为 `tests/composer_parity_fixtures/build_skills/{project_id}/{agent_id}/*.md`。
3. 写 `tests/composer_parity_test.py`：目前只读 fixture，不和 Composer 比对（Composer 还没建）；测试本身只断言 fixture 文件存在 + 非空，作为占位。

**交付物**：snapshot fixture + 占位测试通过。

**回滚成本**：删 fixture 目录即可，0 影响。

---

### 阶段 1 — 旁路 Composer + SkillRegistry（0 影响，2-3 周）

**目标**：新基础设施在旁路完整跑通；Parity 测试上线并通过。

**做什么**：

1. 新增模块 `orchestration/composer/`：
   - `models.py`：`AgentBody`（permission_ceiling / skill_slots / lifecycle_hooks）、`SkillBase` + 7 个子类、`Preset(body, skill_ids[])`
   - `composer.py`：`Composer.assemble(preset) → AssemblyOutput { claude_md, skill_files, mcp_json, hooks_json, system_prompt }`
   - `skill_registry.py`：`SkillRegistry`（独立 JSON 路径 `deliverables/skills/registry.json`），字段 `skill_id, name, type, slot_class, tags, category_tags, compatible_templates, usage_count, success_rate, is_active, ephemeral`
   - `parity.py`：把现有 4 个 template + `_build_agent_skills` 的产出格式翻译为"内置 skill 包"（仅旁路，不入库）
2. 把现有 4 个 template **拆解成首批内置 skill 包**（旁路 Python dataclass 实例，不持久化）：
   - `code-frontend` → `[persona_dev_neutral, workflow_round5stage, knowledge_frontend_react, knowledge_network_china_vpc, gates_frontend_default]`
   - `code-backend` → 类似
   - `design` → 类似
   - `research` → 类似
3. 完善 `tests/composer_parity_test.py`：对每个 fixture 调 `Composer.assemble()`，断言产物 byte-equivalent 或 semantic-equivalent（详见 §6.2 等价校验规则）。
4. `SkillRegistry` 此阶段**不被运行时 import**；只能通过单测访问。
5. **不动**：`AgentRegistry / TeamSelector / agent_templates / container_orchestrator / workspace_manager / hivecore_runner`，全部一行不改。

**交付物**：

- 新模块代码
- Parity 测试 100% 通过
- `SkillRegistry` 独立 JSON 文件可读写（仅测试用）

**回滚成本**：把 `orchestration/composer/` 整个目录删掉，运行时无影响。

---

### 阶段 2 — Composer 接管装配（feature flag 默认 off，2-3 周）

**目标**：在 `workspace_manager.create_agent_clone(template=...)` 这一步把"产 CLAUDE.md / SKILL.md / mcp.json"的内部实现切到 Composer，外部行为不变。

**做什么**：

1. 给 `workspace_manager.py:1207` 加 feature flag `COMPOSER_BACKED_TEMPLATE`：
   ```python
   if settings.COMPOSER_BACKED_TEMPLATE:
       output = composer.assemble(preset_for(template, role))
       claude_content = output.claude_md
   else:
       claude_content = get_template(template, role=role)  # 旧路径
   ```
2. `_build_agent_skills`（`container_orchestrator.py:5394+`）同样加 flag：
   - flag=off：保持原 LLM enrich + AI search 路径
   - flag=on：先查 `SkillRegistry`，命中即用；不命中 fallback 到旧路径（保证不破坏）
3. **旁路双写**：在 `_spawn_agent_with_spec`（`intent.py:240+`）末尾追加一段（默认开启，但只写 SkillRegistry，不影响主路径）：
   - 拆 `AgentSpec.system_prompt` → inline `persona_skill + knowledge_skill`，标记 `ephemeral=True`
   - 写入 `SkillRegistry`（项目级临时 skill，带 `project_id`，项目结束清理）
   - 异常被 try/except 完全吞掉，不传播到主路径
4. **不动**：`AgentRegistry / TeamSelector LLM prompt / TeamSelection schema / 前端 / container 启动接口`。
5. 上线流程：
   - 先在 staging 开 flag，跑现有 e2e 测试套件，必须全绿
   - 跑 5 个真实项目对照（产物 diff、ECI 行为日志、acceptance 分数）
   - 灰度生产：10% → 50% → 100%
   - 任何阶段发现偏差 → 关 flag → 回到旧路径

**关键设计**：parity 测试覆盖的范围有限（只覆盖 4 个静态 template），`_spawn_agent_with_spec` 产生的"非静态"产物没法 snapshot。所以阶段 2 对 spawn 路径仍然走旧产物——只是**额外**把 spec 转成 ephemeral skill 写入 SkillRegistry 备用。spawn 产物本身不改。

**交付物**：

- Flag 默认 off，代码合并到主分支
- 在 staging 开 flag 跑通
- 灰度计划文档

**回滚成本**：关 flag，立即回到旧路径。

---

### 阶段 3 — Spawn 路径产 PresetRef（feature flag 默认 off，2-3 周）

**目标**：把 `TeamSelector` 命中老 agent / 新 spawn 这两条路径的内部产物，统一到 `Preset(body, skill_ids[])`，但外部接口完全不变。

**做什么**：

1. 加 feature flag `COMPOSER_BACKED_TEAMSELECT`。
2. flag=on 时，`TeamSelector.select_team()` 返回 `TeamSelection` 后，加一个**纯计算映射层**：
   - 命中老 `AgentRegistryEntry { domains, tags }`
     → `Preset { body=infer_body(domains), skill_ids=domain_to_skills(domains, tags) }`
   - 命中新 `AgentSpec { system_prompt, domains, tags }`
     → `Preset { body=infer_body(domains), skill_ids=ephemeral_skills_from_spec(spec) }`
3. 映射规则 deterministic、可单测：
   ```
   domain "frontend" → body=workshop, skills=[persona_dev_neutral, workflow_round5stage,
                                              knowledge_frontend_react, gates_frontend_default]
   domain "backend"  → body=workshop, skills=[..., knowledge_backend_django, ...]
   ...
   ```
4. `container_orchestrator` 收到 PresetRef 后走 `Composer.assemble()` 产物路径（已在阶段 2 跑通）。
5. **AgentRegistry 进入只读模式**：
   - `load_all_agent_profiles(registry)` 仍然加载（不变）
   - `register_agent()` 调用点保留但日志告警 "deprecated path"
   - spawn 路径不再有任何写 registry 的语义（实际 spawn 现在也没写，所以是 noop）
6. **不动**：LLM prompt、`AgentSpec / TeamSelection` schema、前端、ECI Round 五段式。
7. 上线流程同阶段 2：staging → 5 项目对照 → 灰度。

**关键设计**：映射规则必须有 fallback。如果某个 domain/tag 组合查不到对应 skill，回退到"纯 system_prompt 注入"模式（即把老 `system_prompt` 当作 inline skill 装），保证能继续跑。fallback 命中率作为监控指标。

**交付物**：

- Flag 默认 off
- 映射规则单测覆盖率 ≥ 95%
- staging 灰度通过

**回滚成本**：关 flag，回到阶段 2 状态（即仍走 Composer 但 input 是 template 名而非 PresetRef）。

---

### 阶段 4 — 标 deprecated + 配套前端改造发布（与 Skill Factory 同步，6-8 周）

**目标**：开放新交互给用户；老 API 进入 deprecation 窗口。

**做什么**（这阶段大部分内容由配套 spec 覆盖，本 spec 仅列接口契约）：

1. 阶段 2/3 的 flag 在生产 100% 打开后，作为默认开。
2. 把 `AgentRegistry` 类、`AgentRegistryEntry`、`get_global_registry`、`load_all_agent_profiles` 加 `@deprecated` 注释 + warning log；功能完全保留。
3. 一次性数据迁移工具：扫 `registry.json` 里所有 `AgentRegistryEntry`，跑阶段 3 的映射规则，在 `SkillRegistry` 里产生对应的 "历史 preset" 条目。脚本是离线的，不影响运行时。
4. 前端 TeamFormTree skills-first 重构上线（不在本 spec 范围）。
5. Skill Factory MVP 2 上线（不在本 spec 范围）。
6. 4 个老 `agent_template` 字符串保留作为"历史 preset"的映射目标，用户/AA 都不再看到这些名字，但 Composer 仍可解释。

**交付物**：deprecation 公告 + 数据迁移工具 + 配套前端 / Skill Factory 上线。

**回滚成本**：关阶段 2/3 的 flag 即可回到阶段 1 末状态。

---

### 阶段 5 — 清理（远期，6-12 个月观察后）

**目标**：物理删除老 API。

**门槛**（必须全部满足）：

- 阶段 4 上线后 ≥ 6 个月
- AgentRegistry 映射 fallback 命中率 < 1% 持续 3 个月
- `registry.json` 在生产环境基本为空（只剩 8 个 core domain）
- 已发公告并经过 deprecation 窗口

**做什么**：

1. 删除 `src/hivecore_core/aa/_agent_registry.py`、`execution/services/agent_registry.py`、`hivecore_runner.py:141` 的 `initialize_registry` 调用
2. 删除 `orchestration/agent_templates/{code-frontend,code-backend,design,research}/`（保留 `_base.py` 中通用片段供 skill 复用）
3. 删除 `_build_agent_skills` 的运行时即兴生成路径
4. `CORE_DOMAINS` 8 项永久迁移为 `SkillRegistry` 的内置 `category_tags`（migration 脚本一次性运行）
5. 关闭 feature flag，把 `COMPOSER_BACKED_*` 路径变成默认且唯一路径
6. 清理 `AgentManifest` 中只为兼容老 agent 而存在的字段（如内嵌 `system_prompt`，迁移到 persona skill）

**回滚成本**：删除是不可逆的，所以门槛严格，且必须经过 staging 长期验证。

---

## 5. AgentRegistry 处理细则

按阶段对照（同 §4 的阶段编号）：

| 阶段 | AgentRegistry 状态 | 写入语义 | 读取语义 |
|---|---|---|---|
| 0 | 不变 | 不变（实际只写 8 个 core domain） | 不变 |
| 1 | 不变 | 不变 | 不变 |
| 2 | 不变 | 不变 | 不变；spawn 旁路双写到 SkillRegistry（不写 AgentRegistry） |
| 3 | 只读 | `register_agent` 调用点保留但日志告警；spawn 不写（实际现状已经不写） | 不变；选中后经映射层转 `Preset` |
| 4 | `@deprecated` | 同 3 | 一次性迁移到 SkillRegistry 后保留双源 |
| 5 | 删除 | — | — |

**保护点**：

- 阶段 1-3 全程不修改 `_agent_registry.py` 任何代码
- `initialize_registry()` 在阶段 4-5 之前一直跑，避免老部署文件结构破坏
- `registry.json` 文件路径不变，新 SkillRegistry 用独立路径，互不抢
- 8 个 `CORE_DOMAINS` 在阶段 1 起以 `category_tag` 形式镜像到 SkillRegistry（仅作为 lookup 数据，不影响 AgentRegistry）

---

## 6. 关键风险点与回滚

### 6.1 风险点表

| 风险 | 影响面 | 缓解 |
|---|---|---|
| Composer 产物和老路径不等价 | 装出的 Agent 行为偏差 → ECI Round 失败 | Parity 测试 + staging 5 项目对照 + 灰度 |
| 映射规则 fallback 未覆盖某种 domain/tag 组合 | 阶段 3 spawn 失败 | fallback 到 inline persona skill；监控 fallback 命中率 |
| `_build_agent_skills` 旁路双写副作用 | SkillRegistry 写入失败 | try/except 吞掉；不传播主路径 |
| `AgentManifest.skill_ids` 现有语义复用冲突 | 老 owner/repo@skill-name 装载逻辑被破坏 | 字段加双语义识别（前缀 `claude-code:` / `composer:`）或新增 `composer_skill_ids` 字段独立 |
| 老客户脚本依赖某 `agent_id` | 阶段 5 删除时破坏 | deprecation 窗口 6-12 个月 + 公告 |
| 监控页 / SSE 事件中 `agent_id` 字段语义变 | 前端崩溃 | `agent_id` 在阶段 1-4 全程保留作为运行实例 ID（非身份载体），前端读法不变 |
| 阶段 2/3 flag 灰度过程中 a 部分流量出错 | 单租户用户报错 | flag 必须支持按租户/项目灰度，不仅按全局百分比 |

### 6.2 等价校验规则

**byte-equivalent**（强）：

- 4 个静态 `agent_template` 的 CLAUDE.md（`{role}` 替换后）必须 byte-equivalent
- `mcp.json`（按 key 字典序排序后）必须 byte-equivalent

**semantic-equivalent**（弱）：

- `_build_agent_skills` 产出的 SKILL.md：允许字段顺序、空白、引用顺序差异，但必须满足：
  - 标题、frontmatter `name/description/tags` 一致
  - 关键 prompt 片段命中（按预定义关键词列表）
  - reference 文件数量 ≥ 原产物
- `hooks.json` / `system_prompt`：Diff 行数 ≤ 5%；语义关键词全覆盖

允许 semantic-equivalent 的原因是 `_build_agent_skills` 本身依赖 LLM enrich + AI search，产出有内在随机性；要求 byte-equivalent 反而不合理。

### 6.3 回滚路径

| 阶段 | 回滚方法 | 回滚后状态 |
|---|---|---|
| 0 | 删 fixture 目录 | 完全无影响 |
| 1 | 删 `orchestration/composer/` | 完全无影响 |
| 2 | 关 `COMPOSER_BACKED_TEMPLATE` flag | 旧路径，外部行为不变 |
| 3 | 关 `COMPOSER_BACKED_TEAMSELECT` flag | 阶段 2 状态 |
| 4 | 撤回前端改造，关 flag | 阶段 3 状态 |
| 5 | **不可回滚** —— 严格门槛保护 | — |

---

## 7. 子边界决策

### 7.1 `usage_count / success_rate` 字段启用时机

**决策**：阶段 1 起在 SkillRegistry 启用并写入；AgentRegistry 中的同名字段保持默认值不更新。

**理由**：
- 这两个字段是为冷启动 D4（`docs/skill-factory-design-v1.md`§8）准备的核心数据
- 阶段 1 的旁路双写已经在采集；让数据从一开始就在 SkillRegistry 里积累，不浪费
- AgentRegistry 在阶段 5 删除，往里写就丢；分流 SkillRegistry 是最安全的设计
- 如果未来需要"老 agent 历史成绩"，可以从 ECI 日志归档反算，不依赖 AgentRegistry 字段

### 7.2 `_spawn_agent_with_spec` 临时 skill 是否持久化

**决策**：仅放内存 + SkillRegistry 标记 `ephemeral=True`；项目结束自动清理。

**理由**：
- 路线图未提"用户从 LLM-spawn 提升为正式 skill"的需求
- 如果将来需要"创作者发现 LLM-spawn 出来的 skill 不错想发布"，可以单独设计 promote 流程，但目前 YAGNI
- 持久化所有 ephemeral skill 会让 SkillRegistry 快速膨胀污染（每次项目都产几个新 skill）
- 现状 `_spawn_agent_with_spec` 也没持久化（spawn 不写 AgentRegistry），保持现状语义最稳

**清理机制**：项目结束时根据 `project_id` 删除对应 ephemeral skill 条目；定期任务（每周一次）清理超过 7 天未关联活跃项目的 orphan ephemeral skill。

### 7.3 `CORE_DOMAINS` 8 个分类的归宿

**决策**：阶段 1 起作为 SkillRegistry 的内置 `category_tag` 镜像存在；阶段 5 永久迁移、删除 AgentRegistry 中的 `CORE_DOMAINS`。

**理由**：
- `backend / frontend / design / qa / devops / architecture / product / specialist` 这套职业分类在新架构里仍有价值——用于浏览/筛选/AA 推荐 preset 时的语义锚点
- 不是核心结构（核心是权限档位），而是 tag 体系的一部分
- `_vocabulary.py` 里的同义词归一化逻辑（`normalize_skill / normalize_domain / DOMAIN_SYNONYMS`）直接复用到 SkillRegistry 上，不需要重写
- 这 8 个分类对应 5 个权限档位会有多对一关系（如 backend / frontend / qa 都映射到 workshop），由 SkillRegistry 的 `compatible_templates` 字段记录

---

## 8. 与现有路线图的关系

| 路线图阶段 | 本 spec 对应阶段 |
|---|---|
| 阶段 1（扁平编程交付，已达成） | 阶段 0-1（基线 + 旁路） |
| 阶段 2（通用 Skill 平台）核心装配链路 | 阶段 2-3（feature flag 切换） |
| 阶段 2 前端 / Skill Factory | 阶段 4（不在本 spec 详述） |
| 阶段 2 完成 | 阶段 4 末 |
| 阶段 3+（Manager / 部门） | 在本 spec 完成后做，不耦合 |

本 spec 是路线图阶段 2 的"底层装配"切片；前端改造和 Skill Factory 是平行的两条 spec。

---

## 9. 实施前待办

实施前需要把以下事项落实，本 spec 不强制规定：

1. **`AgentManifest.skill_ids` 字段双语义处理**：现有用法是 Claude Code skill 仓库引用（`owner/repo@skill-name`），新装配也要读这个字段。决定方式：
   - 选项 A：字段拆分为 `claude_code_skill_ids + composer_skill_ids` 两列
   - 选项 B：单列加前缀识别（`claude-code:` / `composer:`）
   - 选项 C：新加 `composer_preset` 字段，老字段不动
   - 倾向 C，因为对老逻辑零侵入。
2. **Feature flag 实现机制**：用 Django settings、环境变量、还是租户级 feature flag 表？建议租户级，方便灰度。
3. **Parity 测试在 CI 跑还是 nightly**：建议每个 PR 跑（快测，纯 Python）；`_build_agent_skills` 的 semantic 测试 nightly 跑（涉及 LLM 调用，慢）。
4. **5 个对照真实项目的选取**：需要覆盖 single-agent / multi-agent / spawn / 不同档位需求。建议从历史成功项目里挑。
5. **SkillRegistry 路径**：默认 `deliverables/skills/registry.json`；与现有 `deliverables/agents/registry.json` 同级、独立。需确认目录位置不和 deploy 产线冲突。
6. **监控指标定义**：阶段 3 的"映射 fallback 命中率"需要打点；阶段 5 的删除门槛依赖此指标。

---

## 10. 参考

- `docs/skill-factory-design-v1.md` —— 终态技术设计（躯壳 + 七类 skills + Skill Factory + 冷启动 D4）
- `docs/roadmap-internal-v1.md` —— 产品路线图（5 阶段、前端改造清单、KPI）
- `docs/hivecore-full-flow.md` —— 当前流程全景图
- `src/hivecore_core/aa/_team_selector.py` —— 当前 LLM 选团逻辑
- `src/hivecore_core/aa/_agent_registry.py` —— 当前注册表实现
- `orchestration/agent_templates/__init__.py` —— 当前 4 个模板
- `orchestration/container_orchestrator.py:5394+` —— `_build_agent_skills` 当前实现

---

**文档结束**

下一步：评审通过后调用 `superpowers:writing-plans` 写实施计划。
