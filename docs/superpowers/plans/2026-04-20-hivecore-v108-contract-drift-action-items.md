# HiveCore v108 Implementation Plan — Contract Drift + Action-Items Routing

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal**: 根治 v107.0 smoke 暴露的 contract-drift 死循环 + action-items 全部塞 fullstack bucket 两个结构性 bug。

**Architecture**: 7 项改动分两类 —
- **Drift 类**（T1-T4）: 让 contract drift 不阻塞 acceptance + 自动修复 + 提前在 subtask 内发现
- **Routing 类**（T5-T7）: action items 强制带 owner + affected_files；消灭 fullstack fallback；跨 agent item 交 Manager 分解

**Tech Stack**: Python 3.12, pytest, orchestrator/container_orchestrator.py + orchestration/_acceptance.py + deploy/orchestrator/agent-config/CLAUDE.md

---

## Task 1: PreCheck contract drift 降级为 feedback（**先做 — 立救 R1 死循环**）

**Files:**
- Modify: `orchestration/container_orchestrator.py` `_pre_acceptance_check` (grep `env_failed early exit` 定位)
- Test: `tests/precheck_drift_nonblocking_test.py`

- [ ] **Step 1.1: 读当前 `_pre_acceptance_check` 找 contract drift env_failed 分支**

```bash
grep -n "env_failed\|contract drift\|micro-fix outcome" orchestration/container_orchestrator.py
```
Expected: 找到 `ERROR [PreCheck] env_failed early exit: micro-fix could not resolve ...` 行与其控制流。

- [ ] **Step 1.2: 写 failing test**

`tests/precheck_drift_nonblocking_test.py`:
```python
"""v108 T3 — contract drift no longer triggers env_failed."""
import asyncio
from unittest.mock import MagicMock, AsyncMock, patch

def test_contract_drift_becomes_feedback_not_env_failed():
    """Given 7 contract drift issues after micro-fix, PreCheck should
    return precheck_passed=True with drift appended to feedback_items,
    not env_failed=True with skip_acceptance."""
    from orchestration.container_orchestrator import ContainerOrchestrator
    # Construct scenario: services reachable + contract_drift=7 + micro_fix 0 progress
    # assert env_failed == False
    # assert len(feedback_items) >= 7
    # assert any("contract_drift" in f.get("type","") for f in feedback_items)
    pass  # Fill in with actual orchestrator fixture
```
Run: `pytest tests/precheck_drift_nonblocking_test.py -v` → Expected FAIL.

- [ ] **Step 1.3: 改 `_pre_acceptance_check`**

把 "contract_drift + micro_fix_failed → env_failed" 分支改成：
```python
if contract_drift_issues:
    logger.warning(
        "contract drift: %d undeclared URL(s) — deferred to acceptance feedback",
        len(contract_drift_issues),
    )
    feedback_items.extend([
        {"type": "contract_drift", "detail": issue, "owner": "contract"}
        for issue in contract_drift_issues
    ])
    # Continue to acceptance instead of env_failed
# Only truly blocking issues (service unreachable, compile total failure) still env_failed
```

- [ ] **Step 1.4: Run test pass + run full suite**

```bash
pytest tests/precheck_drift_nonblocking_test.py tests/ -v
```
Expected: PASS + no regression.

- [ ] **Step 1.5: Commit**

```bash
git add orchestration/container_orchestrator.py tests/precheck_drift_nonblocking_test.py
git commit -m "fix(v108 T3): PreCheck contract drift → feedback, not env_failed

v107.0 R1/R2 all got stuck on 'env_failed: micro-fix 7→7 / 6→6 unresolved'
and never reached LLM acceptance.  Contract drift is now demoted to
feedback items; acceptance scoring runs on real code and lets LLM judge
the actual delivery.  Only truly blocking issues (service unreachable)
still trigger env_failed."
```

---

## Task 2: submit_requirements 强制 owner enum + affected_files

**Files:**
- Modify: `orchestration/_acceptance.py` (grep `submit_requirements`)
- Test: `tests/owner_enum_required_test.py`

- [ ] **Step 2.1: 定位 submit_requirements tool schema**

```bash
grep -n "submit_requirements\|input_schema" orchestration/_acceptance.py | head -20
```

- [ ] **Step 2.2: 写 failing test**

`tests/owner_enum_required_test.py`:
```python
"""v108 T5 — submit_requirements schema requires owner enum + affected_files."""

def test_owner_enum_excludes_fullstack():
    from orchestration._acceptance import AcceptanceValidator
    # Locate submit_requirements tool def
    # assert owner.enum == ["backend", "frontend", "ui", "contract"]
    # assert "fullstack" not in owner.enum
    pass

def test_affected_files_required_minitems_1():
    # assert affected_files has minItems=1 and in required list
    pass

def test_required_fields_include_owner_and_affected_files():
    # assert "owner" in required and "affected_files" in required
    pass
```
Run: `pytest tests/owner_enum_required_test.py -v` → FAIL.

- [ ] **Step 2.3: 改 tool schema**

替换 per_requirement item 的 `properties.owner` 和 `properties.affected_files`:
```python
"owner": {
    "type": "string",
    "enum": ["backend", "frontend", "ui", "contract"],
    "description": "必须给具体角色。'跨角色' 不是有效选项：如果真跨角色，拆分成多个 per_requirement 条目或让 affected_files 跨仓库。",
},
"affected_files": {
    "type": "array",
    "items": {"type": "string"},
    "description": "相对 workspace 的受影响文件路径列表（至少 1 个）",
    "minItems": 1,
},
```
在 required 列表加 `"owner"`, `"affected_files"`.

- [ ] **Step 2.4: 加 LLM retry-on-missing-fields 逻辑**

找到 submit_requirements 被 parse 的代码点，若任一 per_requirement 缺 owner 或 affected_files → retry LLM call 最多 3 次。

- [ ] **Step 2.5: Test pass + commit**

```bash
pytest tests/owner_enum_required_test.py -v
git add orchestration/_acceptance.py tests/owner_enum_required_test.py
git commit -m "feat(v108 T5): submit_requirements schema — enum owner + required affected_files

Remove 'fullstack' from owner enum so LLM cannot route everything to
a meaningless bucket.  Require affected_files (minItems=1) so downstream
owner resolution has file-level data to work with.  Missing fields → 3
retries then fail acceptance; don't silently default to fullstack."
```

---

## Task 3: Owner resolution chain 消灭 fullstack fallback

**Files:**
- Modify: `orchestration/_acceptance.py` `_resolve_owner_for_req_data` (v104 T2 加的 helper)
- Test: `tests/owner_resolution_v108_test.py`

- [ ] **Step 3.1: 读当前 resolver**

```bash
grep -n "_resolve_owner\|_OWNER_ROLE_TO_REPO" orchestration/_acceptance.py
```

- [ ] **Step 3.2: Failing test**

```python
"""v108 T6 — owner resolution never falls through to fullstack."""

def test_single_owner_from_affected_files():
    ownership = {"frontend/src/App.tsx": "agent-1"}
    active = ["agent-1", "agent-2"]
    rdata = {"affected_files": ["frontend/src/App.tsx"]}
    assert _resolve_owners(rdata, ownership, active) == ["agent-1"]

def test_multi_owner_from_files():
    ownership = {"fe/a.ts": "agent-1", "be/b.py": "agent-2"}
    rdata = {"affected_files": ["fe/a.ts", "be/b.py"]}
    result = set(_resolve_owners(rdata, ownership, {}, ["agent-1", "agent-2"]))
    assert result == {"agent-1", "agent-2"}

def test_role_fallback_when_no_files():
    active = [{"agent_id": "a1", "role": "frontend"}, {"agent_id": "a2", "role": "backend"}]
    rdata = {"owner": "backend"}
    assert _resolve_owners(rdata, {}, active) == ["a2"]

def test_round_robin_last_resort():
    # No files, no role, no nothing → pick first active agent (round-robin)
    rdata = {}
    result = _resolve_owners(rdata, {}, ["a1", "a2"])
    assert result in (["a1"], ["a2"])

def test_never_returns_fullstack():
    for rdata in [{}, {"owner": "fullstack"}, {"affected_files": []}]:
        result = _resolve_owners(rdata, {}, ["a1"])
        assert "fullstack" not in result
```

- [ ] **Step 3.3: 重写 `_resolve_owner_for_req_data` → `_resolve_owners`**

Returns `list[str]` (1 or more agent_ids, never empty, never "fullstack"):
```python
def _resolve_owners(
    rdata: dict,
    ownership_map: dict[str, str],
    active_agents: list[dict | str],
) -> list[str]:
    """Resolve action-item owners. Always returns ≥1 agent_id, never 'fullstack'."""
    owners: set[str] = set()
    for f in rdata.get("affected_files", []):
        aid = ownership_map.get(f) or _match_by_pattern(f, ownership_map)
        if aid:
            owners.add(aid)
    if owners:
        return sorted(owners)

    role = rdata.get("owner")
    if role and role != "fullstack":
        aid = _role_to_agent(role, active_agents)
        if aid:
            return [aid]

    # Last resort — round-robin across active agents
    return [_next_round_robin(active_agents)]
```

Add `_match_by_pattern`, `_role_to_agent`, `_next_round_robin` helpers if not present.

- [ ] **Step 3.4: Test pass + commit**

```bash
pytest tests/owner_resolution_v108_test.py -v
git add orchestration/_acceptance.py tests/owner_resolution_v108_test.py
git commit -m "feat(v108 T6): owner resolution chain — never fallback to fullstack

Return list[agent_id] instead of role name.  4-tier priority: files→role→round-robin.
fullstack path removed entirely; even lost items get assigned to some agent
via round-robin, so nothing falls through."
```

---

## Task 4: Cross-agent 协作打标 + Manager R2 prompt

**Files:**
- Modify: `orchestration/_acceptance.py` `_acceptance_roundtable` + `_build_action_items`
- Modify: `orchestration/container_orchestrator.py` Manager R2 synthesis prompt
- Test: `tests/cross_agent_collaborative_test.py`

- [ ] **Step 4.1: 定位 action-items 路由点 + Manager synthesis prompt**

```bash
grep -n "_build_action_items\|_acceptance_roundtable\|Manager\|synthesis" orchestration/_acceptance.py orchestration/container_orchestrator.py | head -20
```

- [ ] **Step 4.2: Failing test**

```python
"""v108 T7 — cross-agent items get collaborative=true, not split."""

def test_single_owner_no_collaborative_flag():
    item = _route_action_item({...}, {"fe/a.ts": "a1"}, ["a1", "a2"])
    assert item.get("collaborative") is not True
    assert item["owner_agent"] == "a1"

def test_multi_owner_marked_collaborative():
    item = _route_action_item(
        {"affected_files": ["fe/a.ts", "be/b.py"]},
        {"fe/a.ts": "a1", "be/b.py": "a2"},
        ["a1", "a2"],
    )
    assert item["collaborative"] is True
    assert set(item["involved_agents"]) == {"a1", "a2"}
    # NOT split into 2 sub-items
    assert isinstance(item, dict)  # single item, not list

def test_manager_prompt_mentions_collaborative():
    from orchestration.container_orchestrator import _build_manager_synthesis_prompt
    prompt = _build_manager_synthesis_prompt(...)
    assert "collaborative" in prompt
    assert "leader" in prompt.lower()
    assert "fine_dep" in prompt or "fine dep" in prompt
```

- [ ] **Step 4.3: 实现 `_route_action_item` + 更新 `_build_action_items`**

```python
def _route_action_item(rdata, ownership_map, active_agents):
    owners = _resolve_owners(rdata, ownership_map, active_agents)
    if len(owners) == 1:
        return {**rdata, "owner_agent": owners[0]}
    return {
        **rdata,
        "collaborative": True,
        "involved_agents": sorted(owners),
    }
```

`_build_action_items` 用 `_route_action_item` 代替原 fullstack-bucket 逻辑。

- [ ] **Step 4.4: 更新 Manager R2 prompt**

在 `_run_consensus` Round 2 Manager synthesis prompt 末尾追加：
```
### Collaborative action items

收到的 action_items 里，标 `collaborative: true` 的条目涉及多个 agent 协作。
对每一条这类 item，你必须在 per-agent plan 里：
1. 选一个 **leader agent**（通常是 contract owner / change 源头），由它先改
2. 为其他 involved_agents 产出 **follower 子任务**
3. 在 R5 fine_dep 阶段声明 follower → leader 的依赖
4. leader 完成后 `ask_peer` 通知 followers
```

- [ ] **Step 4.5: Test pass + commit**

```bash
pytest tests/cross_agent_collaborative_test.py -v
git add orchestration/_acceptance.py orchestration/container_orchestrator.py tests/cross_agent_collaborative_test.py
git commit -m "feat(v108 T7): cross-agent action items → collaborative tag + Manager decompose

Items with multiple owners (from affected_files mapping) are no longer
split into N independent sub-items (risk of half-done state).  Instead
they carry collaborative=true + involved_agents list, and the R2 Manager
synthesis prompt tells Manager to decompose them into leader/follower
subtasks with fine_dep dependency ordering."
```

---

## Task 5: Integration verify subtask 注入

**Files:**
- Modify: `orchestration/container_orchestrator.py` (grep `_run_consensus` / `_expand_graph_with_subtasks`)
- Test: `tests/integration_verify_inject_test.py`

- [ ] **Step 5.1: 定位 plan 生成后、subtask 展开前的位置**

```bash
grep -n "plans\[.*\]\[.subtasks.\]\|_expand_graph_with_subtasks" orchestration/container_orchestrator.py
```

- [ ] **Step 5.2: Failing test**

```python
"""v108 T1 — integration verify subtask is injected at end of code agent plans."""

def test_frontend_plan_gets_integration_verify_last():
    plan = {"template": "code-frontend", "subtasks": [{"id": "s1"}, {"id": "s2"}]}
    result = _inject_integration_verify_subtask(plan, "Agent-1")
    assert result["subtasks"][-1]["id"].startswith("integration-verify")
    assert "svc-start" in result["subtasks"][-1]["description"]
    assert "curl" in result["subtasks"][-1]["description"]

def test_backend_plan_gets_integration_verify():
    plan = {"template": "code-backend", "subtasks": [{"id": "s1"}]}
    result = _inject_integration_verify_subtask(plan, "Agent-2")
    assert result["subtasks"][-1]["id"].startswith("integration-verify")

def test_design_plan_no_integration_verify():
    plan = {"template": "design", "subtasks": [{"id": "s1"}]}
    result = _inject_integration_verify_subtask(plan, "Agent-3")
    assert not any("integration-verify" in s.get("id", "") for s in result["subtasks"])

def test_idempotent_already_has_verify():
    plan = {"template": "code-frontend", "subtasks": [{"id": "integration-verify-frontend"}]}
    result = _inject_integration_verify_subtask(plan, "Agent-1")
    # count doesn't double
    verify_count = sum(1 for s in result["subtasks"] if "integration-verify" in s.get("id", ""))
    assert verify_count == 1
```

- [ ] **Step 5.3: 实现 `_inject_integration_verify_subtask`**

Module-level helper in container_orchestrator.py:
```python
_INTEGRATION_VERIFY_TEMPLATES = {
    "code-frontend": """集成验证（必做，最后一步）:
1. svc-start frontend $MY_SERVICE_PORT /workspace/frontend npm run dev -- --port $MY_SERVICE_PORT --host 0.0.0.0
2. 按 api_contracts.json 扫自己要 fetch 的 endpoint：
   for p in $(jq -r '.paths[].path' /workspace/shared/contracts/api_spec.json); do
     rc=$(curl -s -o /dev/null -w '%{http_code}' http://localhost:$MY_SERVICE_PORT$p)
     [ "$rc" = "404" ] && echo "ROUTE 404 (add to api_spec.json or fix URL): $p"
   done
3. 读 /workspace/shared/services.json 其他 service 的 port，curl 对方关键 endpoint
4. 任何 404 / 连不上 → 标记 subtask 失败并在 reflection 写出原因
""",
    "code-backend": """集成验证（必做，最后一步）:
1. svc-start backend $MY_SERVICE_PORT /workspace/backend <start_cmd> --port $MY_SERVICE_PORT
2. 按 api_contracts.json 扫自己的 route 是否都实现了：
   for p in $(jq -r '.paths[].path' /workspace/shared/contracts/api_spec.json); do
     rc=$(curl -s -o /dev/null -w '%{http_code}' http://localhost:$MY_SERVICE_PORT$p)
     [ "$rc" = "404" ] && echo "ROUTE NOT REGISTERED: $p"
   done
3. 任何 404 → grep app.use / router.get 查路由注册
""",
}


def _inject_integration_verify_subtask(plan: dict, agent_id: str) -> dict:
    template = plan.get("template", "")
    if template not in _INTEGRATION_VERIFY_TEMPLATES:
        return plan
    subtasks = list(plan.get("subtasks") or [])
    verify_id = f"integration-verify-{template.replace('code-', '')}"
    if any(s.get("id") == verify_id for s in subtasks):
        return plan  # idempotent
    subtasks.append({
        "id": verify_id,
        "description": _INTEGRATION_VERIFY_TEMPLATES[template],
    })
    return {**plan, "subtasks": subtasks}
```

- [ ] **Step 5.4: 插入调用点**

在 `_run_consensus` plan 生成后（about line 11600 area，R5 fine dep 前）：
```python
for aid, plan in agent_plans_data.items():
    agent_plans_data[aid] = _inject_integration_verify_subtask(plan, aid)
```

- [ ] **Step 5.5: Test pass + commit**

```bash
pytest tests/integration_verify_inject_test.py -v
git add orchestration/container_orchestrator.py tests/integration_verify_inject_test.py
git commit -m "feat(v108 T1): inject integration-verify as last subtask for code agents

Every code-frontend/code-backend agent plan now ends with an
'integration-verify' subtask that starts the service via svc-start,
curls every endpoint in api_spec.json, and flags 404s.  Contract
drift is thus caught inside the subtask (agent sees failure
immediately) instead of only at end-of-round PreCheck."
```

---

## Task 6: CLAUDE.md "先 edit contract 再 fetch" + task recap

**Files:**
- Modify: `deploy/orchestrator/agent-config/CLAUDE.md`
- Modify: `orchestration/container_orchestrator.py` `_TASK_RULES_RECAP`

- [ ] **Step 6.1: 改 CLAUDE.md BLOCKING RULES**

在 BLOCKING RULES 加第 6 条（在现有 5 条之后）:
```markdown
6. **写任何 `fetch('/api/xxx')` / `axios.get('/api/xxx')` 前，必须已经在 `/workspace/shared/contracts/api_spec.json` 的 `paths` 列表里声明该路径。**
   未声明就 fetch → PreCheck scanner 会 flag，下轮 feedback 要求修复。
   要加新 endpoint：先 edit api_spec.json 声明 → 再写代码。
```

- [ ] **Step 6.2: 改 `_TASK_RULES_RECAP`**

在 recap 末尾加一段:
```python
_TASK_RULES_RECAP = (
    "\n\n---\n"
    "⛔ **BLOCKING（再次提醒）**：\n"
    ...(原内容)...
    "- 写 `fetch('/api/xxx')` 前先 edit `/workspace/shared/contracts/api_spec.json` 声明该 path。"
    "未声明的 URL 会被 PreCheck flag 进下轮 feedback。\n"
)
```

- [ ] **Step 6.3: 更新现有 `task_rules_recap_test.py` 检查新规则**

```python
def test_recap_mentions_contract_first():
    from orchestration.container_orchestrator import _TASK_RULES_RECAP
    assert "api_spec.json" in _TASK_RULES_RECAP
    assert "先 edit" in _TASK_RULES_RECAP or "先声明" in _TASK_RULES_RECAP
```

- [ ] **Step 6.4: Test + commit deploy + backend**

```bash
pytest tests/task_rules_recap_test.py -v
git -C /Users/prayer/yiju/deploy add orchestrator/agent-config/CLAUDE.md
git -C /Users/prayer/yiju/deploy commit -m "docs(v108 T2): BLOCKING rule 6 — edit api_spec.json before fetch"
git -C /Users/prayer/yiju/backend add orchestration/container_orchestrator.py tests/task_rules_recap_test.py
git -C /Users/prayer/yiju/backend commit -m "feat(v108 T2): task recap adds contract-first-fetch reminder"
```

---

## Task 7: Micro-fix 真修 api_spec.json (debug + fix)

**Files:**
- Modify: `orchestration/container_orchestrator.py` `_pre_acceptance_check` 里 micro-fix 调用
- Test: `tests/micro_fix_contract_test.py`

- [ ] **Step 7.1: 定位当前 micro-fix LLM 调用代码**

```bash
grep -n "micro-fix\|micro_fix" orchestration/container_orchestrator.py
```
读当前 prompt 和调用逻辑，记下可能 0 进展的原因：
- prompt 要求 LLM 输出什么格式？
- 是否真的写回 api_spec.json？
- 文件路径 / 权限是否正确？

- [ ] **Step 7.2: Failing test**

```python
"""v108 T4 — micro-fix actually patches api_spec.json."""

def test_micro_fix_appends_missing_paths_to_api_spec(tmp_path):
    # Setup: api_spec.json with 2 paths, frontend code uses 4 URLs
    # Call micro-fix with 2 missing URLs
    # Assert: api_spec.json now has 4 paths
    pass
```
Run: FAIL (micro-fix 无效).

- [ ] **Step 7.3: 修 micro-fix**

Possible fixes (exact depends on Step 7.1 finding):
- Prompt 明确让 LLM 输出完整 JSON patch 而非 description
- 代码 apply patch: `json.loads(llm_output) → merge into api_spec → write back`
- 确保 file path 是 `/workspace/shared/contracts/api_spec.json` 而非 relative
- 确保容器有写权限 (chmod a+w 或 chown)

- [ ] **Step 7.4: Test + commit**

```bash
pytest tests/micro_fix_contract_test.py -v
git add orchestration/container_orchestrator.py tests/micro_fix_contract_test.py
git commit -m "fix(v108 T4): micro-fix really patches api_spec.json

v107.0 R1/R2 both showed micro-fix outcome 7→7 / 6→6 (zero progress).
Root cause was <TBD after debug>.  Now micro-fix correctly appends
the undeclared URLs to api_spec.json so PreCheck re-scan passes."
```

---

## 验证阶段 — Bundle & smoke

- [ ] **Step V.1: Push + rebuild bundle**

```bash
git -C /Users/prayer/yiju/backend push origin aliyun
git -C /Users/prayer/yiju/deploy push origin main
cd /Users/prayer/yiju/backend && bash deploy/orchestrator/push_code.sh v108.0
```

- [ ] **Step V.2: Deploy aliyun**

```bash
ssh aliyun-hivecore '
cd /opt/hivecore-backend && git pull origin aliyun
sudo sed -i "s|orchestrator-v107\.1\.tar\.gz|orchestrator-v108.0.tar.gz|g" /etc/hivecore-celery-extra.env
sudo systemctl restart hivecore-celery-exec
'
```

- [ ] **Step V.3: Launch smoke on 335 (multi-agent)**

通过 Django shell 起 new round on project 335.

- [ ] **Step V.4: 验证指标（monitor smoke）**

| 指标 | 目标 |
|------|------|
| T3 PreCheck drift → feedback | R1 能看到 `Acceptance result`（不 env_failed） |
| T4 micro-fix 真修 | drift 从 N → ≤ N/2 |
| T5 tool schema required | acceptance log 里每条 per_req 有 owner ∈ {be, fe, ui, contract} + affected_files ≥1 |
| T6 无 fullstack fallback | `Action items generated` 里 fullstack = 0 |
| T7 collaborative split | collaborative=true 占比 ≥ 10%，每个 agent 承担 action items ≤ 60% |
| T1 integration verify | code agent plan 最后一个 subtask 是 `integration-verify-*` |
| T2 CLAUDE.md 规则 | recap 里含 "api_spec.json" |

---

## 实施顺序

1. **Task 1** (T3, 半天): 立救 death loop
2. **Task 2** (T5, 半天): tool schema
3. **Task 3** (T6, 半天): owner resolution
4. **Task 4** (T7, 0.5-1 天): collaborative routing
5. **Task 5** (T1, 1 天): integration verify
6. **Task 6** (T2, 0.5 天): CLAUDE.md
7. **Task 7** (T4, 1-2 天 unknown): micro-fix debug

**Tasks 1-4 必须按顺序做**（schema → resolution → routing 依赖 schema）。5-7 可在 4 完成后并行。
