# Fix Round + 验收端口修复计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 修复三个阻碍验收分数提升的问题：template 字段丢失、manifest 端口发现、诊断日志

**Architecture:** 在现有 container_orchestrator.py + _acceptance.py 上修补，不改架构

**Tech Stack:** Python, existing orchestration framework

---

## 已确认的问题

### P1: template 字段在 agent_configs 中缺失
- **位置**: `container_orchestrator.py:2113-2118` (`_build_graph_from_api_data` 中的 `seen_roles`)
- **影响**: fix round 调 `_run_consensus` → Round 4 `_agent_plan` 中 `config_map.get(aid, {}).get("template", "")` 返回空字符串 → PLAN_GUIDANCE 被跳过
- **另一位置**: `container_orchestrator.py:5540-5560` (work agent config 构建) — 也需要确认 template 传递

### P2: sidecar 模式下 manifest 路径风险
- **位置**: `container_orchestrator.py:10287-10370` (`_collect_agent_service_urls`)
- **影响**: agent 写 manifest 到 `/workspace/shared/`（symlink → `/shared/`），orchestrator 读 `/workspace/shared/`（直接挂载 shared-vol）。理论上同一个 volume，但需要日志确认。
- **兜底**: 如果 manifest 没找到，应该用 port-whisperer 或 `ss -tlnp` 扫描存活端口

### P3: 诊断日志不足
- **影响**: 出问题时无法确定是哪个环节断了（manifest 没写？写了但路径不对？写了但 service 没启动？）
- **需要**: 在关键节点加 logger.info

---

### Task 1: 修复 template 字段传递

**Files:**
- Modify: `orchestration/container_orchestrator.py`

- [ ] **Step 1: 找到所有构建 agent config 的位置**

搜索 `seen_roles[` 和 `"agent_id":` 在 container_orchestrator.py 中的所有出现位置，确认哪些路径构建了 agent_configs。

至少有两处：
1. `_build_graph_from_api_data` (~line 2113) — in-container planning 路径
2. `_execute_task_graph` 中 work agent config 构建 (~line 5540)

- [ ] **Step 2: 在每个位置加入 template 字段**

从 `config_map` 或 DB agent 获取 template：

```python
# 在 _build_graph_from_api_data 中
seen_roles[aid] = {
    "agent_id": aid,
    "role": role,
    "template": meta.get("template", ""),  # 新增
    "display_name": dn or meta.get("agent_name", ""),
    "system_prompt": self._get_agent_prompt(role),
}
```

注意：`meta` 来自 graph node 的 metadata，template 可能不在里面。需要从 `self.config.get("agent_configs")` 或 `self.config.get("team_members")` 中查找。

如果 meta 中没有 template，从 `_build_agent_config`（tasks.py 中已加了 `config["template"] = getattr(db_agent, "template", "")`）传入的 config 中获取。

- [ ] **Step 3: 加日志确认 template 生效**

```python
logger.info(
    "Agent config: %s role=%s template=%s",
    aid, role, config.get("template", "MISSING"),
)
```

- [ ] **Step 4: 验证**

运行 `python -c "import py_compile; py_compile.compile('orchestration/container_orchestrator.py', doraise=True)"`

- [ ] **Step 5: Commit**

```bash
git add orchestration/container_orchestrator.py
git commit -m "fix(consensus): propagate template field to all agent config paths"
```

---

### Task 2: 加强 manifest 端口发现 + port-whisperer 兜底

**Files:**
- Modify: `orchestration/container_orchestrator.py` (`_collect_agent_service_urls`)

- [ ] **Step 1: 加诊断日志**

在 `_collect_agent_service_urls` 开头加：

```python
# Log sidecar mode and shared dir state
logger.info(
    "[CollectURLs] sidecar_mode=%s shared_dir=%s exists=%s is_symlink=%s",
    self._sidecar_mode,
    self._shared_dir,
    os.path.isdir(self._shared_dir),
    os.path.islink(self._shared_dir),
)
if os.path.islink(self._shared_dir):
    logger.info(
        "[CollectURLs] symlink target: %s",
        os.path.realpath(self._shared_dir),
    )
```

- [ ] **Step 2: 在 sidecar 模式下也扫描 /shared/**

```python
# Sidecar fallback: also check /shared/ (agent mount point)
if self._sidecar_mode:
    alt_pattern = "/shared/startup_*.json"
    alt_results = sorted(_glob.glob(alt_pattern))
    if alt_results and not glob_results:
        logger.info(
            "[CollectURLs] Found manifests at /shared/ (sidecar mount): %s",
            alt_results,
        )
        manifest_files.extend(alt_results)
```

- [ ] **Step 3: 如果 manifest 没找到，用端口扫描兜底**

在 `if not all_services:` 分支中，加 port-whisperer 或 ss 扫描：

```python
if not all_services:
    logger.warning("[CollectURLs] No manifests found, scanning ports...")
    # Scan common ports
    for port in [3000, 5173, 8000, 8004, 8080]:
        try:
            proc = await asyncio.create_subprocess_exec(
                "curl", "-sf", "--max-time", "2",
                f"http://localhost:{port}/",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await asyncio.wait_for(proc.communicate(), timeout=5)
            if proc.returncode == 0:
                all_services.append({
                    "name": f"port-{port}",
                    "port": port,
                    "health": "/",
                })
                logger.info("[CollectURLs] Port scan found service at %d", port)
        except Exception:
            pass
```

- [ ] **Step 4: 验证编译**

- [ ] **Step 5: Commit**

```bash
git add orchestration/container_orchestrator.py
git commit -m "fix(acceptance): add sidecar manifest fallback + port scan"
```

---

### Task 3: 验收 prompt 中加入 port-whisperer 指令

**Files:**
- Modify: `orchestration/_acceptance.py`

- [ ] **Step 1: 在 api-validation prompt 中加 port-whisperer 兜底**

找到 api-validation prompt 构建位置 (~line 1554)，在 `## Running Services` 之后加：

```python
prompt += (
    "\n## 端口发现（如果上面没有 Running Services）\n\n"
    "如果没有已知的服务 URL，先用以下命令发现存活端口：\n"
    "```bash\n"
    "npx port-whisperer 2>/dev/null || ss -tlnp | grep LISTEN\n"
    "```\n"
    "然后对发现的端口逐个 curl 测试。\n"
)
```

- [ ] **Step 2: 在 ux-validation prompt 中加同样的兜底**

找到 ux-validation prompt 构建位置 (~line 1679)，加同样的内容。

- [ ] **Step 3: 验证编译**

- [ ] **Step 4: Commit**

```bash
git add orchestration/_acceptance.py
git commit -m "fix(acceptance): add port-whisperer fallback in validation prompts"
```

---

### Task 4: 加诊断日志到关键节点

**Files:**
- Modify: `orchestration/container_orchestrator.py`
- Modify: `orchestration/workspace_manager.py`

- [ ] **Step 1: verify skill 完成时日志**

在 agent board task 完成回调中，检查 manifest 是否已写入：

```python
# After agent completes verify-deliver task
manifest_path = os.path.join(
    self._shared_dir,
    f"startup_{agent_id}.json",
)
logger.info(
    "[BoardComplete] %s manifest exists=%s path=%s",
    agent_id, os.path.isfile(manifest_path), manifest_path,
)
```

- [ ] **Step 2: _collect_agent_service_urls 结果日志**

已有 `[CollectURLs] Found %d service(s)` 日志。补充：当返回 None 时打印完整的调试信息：

```python
if not all_services:
    logger.warning(
        "[CollectURLs] DIAGNOSTIC: shared_dir=%s, "
        "manifest_files=%s, shared_contents=%s",
        self._shared_dir,
        manifest_files,
        os.listdir(self._shared_dir) if os.path.isdir(self._shared_dir) else "NOT_A_DIR",
    )
```

- [ ] **Step 3: fix round consensus template 日志**

在 `_agent_plan` 中 template guidance 注入后加：

```python
logger.info(
    "[Plan] %s template=%s guidance_len=%d",
    aid, _agent_template or "NONE", len(_template_guidance),
)
```

- [ ] **Step 4: 验证编译**

- [ ] **Step 5: Commit**

```bash
git add orchestration/container_orchestrator.py orchestration/workspace_manager.py
git commit -m "chore: add diagnostic logging for template, manifest, and port discovery"
```

---

### Task 5: 部署 + 测试

**Files:**
- Code bundle rebuild

- [ ] **Step 1: Push 所有 commits**

```bash
git push origin aliyun
```

- [ ] **Step 2: 服务器 pull + restart**

```bash
ssh aliyun-hivecore "cd /opt/hivecore-backend && git pull && systemctl restart hivecore-celery-exec"
```

- [ ] **Step 3: 重建 code bundle v42.26**

使用和之前相同的打包流程。

- [ ] **Step 4: 触发项目 329 新轮次**

- [ ] **Step 5: 监控 — 重点检查以下日志**

使用 monitor skill 监控，重点检查：

```
# 必须出现的日志
[CollectURLs] sidecar_mode=True shared_dir=/workspace/shared exists=True
[CollectURLs] glob '...' → N file(s): [...]
[CollectURLs] Found N service(s): [(name, port), ...]
[Plan] agent-xxx template=design guidance_len=XXX  (不应为 0)
[Plan] agent-xxx template=code-backend guidance_len=XXX
[BoardComplete] agent-xxx manifest exists=True

# 不应出现的
[CollectURLs] No manifests found
[CollectURLs] DIAGNOSTIC: ...
[Plan] agent-xxx template=NONE
```

- [ ] **Step 6: 验收阶段确认端口**

检查 acceptance prep/api-validation 日志，确认 `## Running Services` 包含正确端口。

---

## 预期改善

| 指标 | v42.25 (当前) | v42.26 (预期) |
|------|-------------|-------------|
| template 生效 | 首轮 ✅ fix round ❌ | 全轮次 ✅ |
| manifest 发现 | 可能失败（无兜底） | 有 /shared/ 扫描 + port scan 兜底 |
| 端口传递 | 依赖 manifest | manifest + port-whisperer fallback |
| 诊断能力 | 出问题无法定位 | 关键节点全有日志 |
| 验收分数 | 20% (API 0%) | API 应 > 0%（端口被发现） |
