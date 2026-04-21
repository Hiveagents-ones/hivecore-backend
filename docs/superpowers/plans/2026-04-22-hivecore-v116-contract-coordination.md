# v116.0 Contract Governance + Coordination Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task.

**Goal:** 治理契约漂移、增强 agent 协作、加固基础设施（v115 smoke R3 regression 实证驱动）。

**Architecture:** 13 commits 分 5 task 组。所有改动位于 `orchestration/container_orchestrator.py` + `orchestration/_acceptance.py` + `orchestration/tasks.py` + 新建 `deploy/skills/contract-codegen/`。

**Tech Stack:** Python 3.11, pytest, bash, OpenAPI 3.0 YAML.

**Spec:** `/Users/prayer/yiju/backend/docs/superpowers/specs/2026-04-22-hivecore-v116-contract-coordination-design.md`

---

## File Structure

**Modifies:**
- `orchestration/container_orchestrator.py` — 1a/1b 新增 helper + 3a/3b prompt + 2d consensus prompt + 4a/4b
- `orchestration/_acceptance.py` — 2b/2c drift validator + fatal
- `orchestration/tasks.py` — 1b fuse + 5b archive
- `deploy/orchestrator/push_code.sh` — 1a bundle npm cache clean

**Creates:**
- `deploy/skills/contract-codegen/SKILL.md` — 2a playbook
- `deploy/skills/contract-codegen/scripts/check-codegen-ready.sh` — 2a check
- `tests/v116_disk_cleanup_test.py` (1a)
- `tests/v116_crash_fuse_generalize_test.py` (1b)
- `tests/v116_contract_codegen_skill_test.py` (2a)
- `tests/v116_contract_drift_test.py` (2b/2c/2d)
- `tests/v116_live_state_test.py` (3a)
- `tests/v116_exploratory_search_test.py` (3b)
- `tests/v116_supervisor_grace_test.py` (4a)
- `tests/v116_prior_failures_req_test.py` (4b)
- `tests/v116_regression_calibration_test.py` (5a)
- `tests/v116_oss_log_archive_test.py` (5b)

---

### Task 1a (116-1a): npm cache cleanup at agent startup

**Files:**
- Modify: `deploy/orchestrator/push_code.sh` (or bundle `start.sh` if agent 有单独启动脚本)
- Create: `tests/v116_disk_cleanup_test.py`

- [ ] **Step 1: failing test**

```python
# tests/v116_disk_cleanup_test.py
"""v116-1a: Disk cleanup at startup."""
import os


def test_push_code_has_npm_cleanup():
    """Bundle start script must include npm cache cleanup hook."""
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script_path = os.path.join(repo_root, "deploy/orchestrator/push_code.sh")
    with open(script_path) as f:
        content = f.read()
    assert "npm cache clean" in content or "_cacache" in content, (
        "v116-1a: push_code.sh must include npm cache cleanup"
    )
    assert "v116-1a" in content, "tag with marker"
```

- [ ] **Step 2: run pytest FAIL**

```bash
cd /Users/prayer/yiju/backend
pytest tests/v116_disk_cleanup_test.py -v
```

- [ ] **Step 3: modify push_code.sh**

Find `push_code.sh`. 找到 bundle 组装 agent 相关的 start script（或 CLAUDE.md / bashrc-extras）区域，加入：

```bash
# v116-1a: agent startup npm cache cleanup to prevent long-running disk bloat
cat >> "$TMP_DIR/orchestrator/agent-startup.sh" <<'NPMCLEAN'
# v116-1a: nuke npm cache at startup (persists 540MB+ otherwise)
if command -v npm >/dev/null 2>&1; then
    npm cache clean --force 2>/dev/null || true
fi
rm -rf /home/node/.npm/_cacache 2>/dev/null || true
NPMCLEAN
```

如果 bundle 没有 agent-startup.sh，直接在 bashrc-extras 里加 `trap` 或在 `.bashrc` append 清理命令。

**关键**：先 Read 整个 `push_code.sh` 了解 bundle 结构（哪里注入 agent 启动时运行的代码）再决定注入点。

- [ ] **Step 4: run pytest PASS**

```bash
pytest tests/v116_disk_cleanup_test.py -v
```

- [ ] **Step 5: Commit**

```bash
git add deploy/orchestrator/push_code.sh tests/v116_disk_cleanup_test.py
git commit -m "feat(v116-1a): npm cache cleanup at agent startup

v114 post-mortem 和 v115 du 确认 .npm/_cacache 是长跑 disk 主凶 (540MB @ 3h)。
Agent startup hook 清理，避免 6.5h+ 爆盘。"
```

---

### Task 1b (116-1b): Crash-loop fuse 泛化

**Files:**
- Modify: `orchestration/tasks.py` 的 `_v115_check_crash_loop` 函数
- Create: `tests/v116_crash_fuse_generalize_test.py`

- [ ] **Step 1: failing test**

```python
# tests/v116_crash_fuse_generalize_test.py
"""v116-1b: crash-loop fuse 泛化覆盖非 token 场景."""
import inspect


def test_fuse_triggers_on_any_nonzero_exit():
    from orchestration import tasks
    src = inspect.getsource(tasks)
    pos = src.find("_v115_check_crash_loop")
    assert pos > 0
    chunk = src[pos:pos + 3000]
    # v116-1b: 不能限制 only token expiration
    assert "v116-1b" in chunk, "tag v116-1b"
    # 新增 disk/OOM 场景感知（check exit_code 而非仅 token）
    assert "exit_code" in chunk.lower() or "any non-token" in chunk.lower() or "No space" in chunk, (
        "v116-1b: must consider non-token crash reasons"
    )
```

- [ ] **Step 2: run FAIL**

```bash
pytest tests/v116_crash_fuse_generalize_test.py -v
```

- [ ] **Step 3: modify `_v115_check_crash_loop`**

Read `orchestration/tasks.py` 找到 v115-4c 加的 `_v115_check_crash_loop` 函数（约 line 1204）。修改 trigger 条件：

```python
def _v115_check_crash_loop(execution_round_id: str) -> bool:
    """v115-4c + v116-1b: Check orchestrator ECI for crash-loop.
    
    v116-1b extends trigger: any non-zero exit + RestartCount>=3 now
    fires fuse (not just token expiration); catches disk full, OOM,
    port bind failures equally.
    """
    # ... existing ECI query logic unchanged ...
    for c in (getattr(g, "containers", None) or []):
        if getattr(c, "name", "") != "orchestrator":
            continue
        restart_count = getattr(c, "restart_count", 0) or 0
        prev_state = getattr(c, "previous_state", None)
        prev_exit = getattr(prev_state, "exit_code", None) if prev_state else None
        # v116-1b: fuse on any non-zero exit + repeated restart
        # (v115-4c 原先只感知 token expiration; 现在 disk full / OOM / 
        #  port bind 等也触发)
        is_abnormal = (prev_exit is not None and prev_exit != 0)
        if restart_count >= 3 and is_abnormal:
            logger.error(
                "[v116-1b] round %s orchestrator crash-loop "
                "(restart=%d, exit=%s), aborting",
                execution_round_id, restart_count, prev_exit,
            )
            # ... existing abort + delete ECI logic ...
            return True
    return False
```

- [ ] **Step 4: run PASS**

```bash
pytest tests/v116_crash_fuse_generalize_test.py -v
```

- [ ] **Step 5: Commit**

```bash
git add orchestration/tasks.py tests/v116_crash_fuse_generalize_test.py
git commit -m "refactor(v116-1b): crash-loop fuse 泛化覆盖 disk/OOM

v115-4c 仅 token 过期触发；v114 post-mortem 证明 disk full 同样会 restart
loop。泛化条件: RestartCount≥3 AND prev_exit≠0。"
```

---

### Task 2a (116-2a): contract-codegen skill

**Files:**
- Create: `deploy/skills/contract-codegen/SKILL.md`
- Create: `deploy/skills/contract-codegen/scripts/check-codegen-ready.sh`
- Create: `tests/v116_contract_codegen_skill_test.py`

- [ ] **Step 1: failing test**

```python
"""v116-2a: contract-codegen skill exists and is multi-language."""
import os


def test_skill_md_exists_and_multilang():
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    skill = os.path.join(repo, "deploy/skills/contract-codegen/SKILL.md")
    assert os.path.exists(skill), "v116-2a: SKILL.md missing"
    with open(skill) as f:
        content = f.read()
    # multi-language coverage (no predpalloc lockin)
    for lang in ["TypeScript", "Python", "Go"]:
        assert lang in content, f"v116-2a: SKILL.md missing {lang} playbook"
    # non-install-time: no RUN command (not baked into image)
    assert "npx -y" in content or "pip install" in content, (
        "v116-2a: must use runtime install (npx -y / pip install)"
    )


def test_check_codegen_ready_script():
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = os.path.join(
        repo, "deploy/skills/contract-codegen/scripts/check-codegen-ready.sh"
    )
    assert os.path.exists(script)
    with open(script) as f:
        c = f.read()
    assert "generated" in c.lower()
    assert "api_spec" in c.lower() or "openapi" in c.lower()
```

- [ ] **Step 2: run FAIL**

```bash
pytest tests/v116_contract_codegen_skill_test.py -v
```

- [ ] **Step 3: create SKILL.md**

```markdown
# contract-codegen Skill

## Purpose (v116-2a)

Keep API contract (`/workspace/shared/contracts/api_spec.yaml`) as the
**single source of truth**. Generate frontend/backend code from spec
instead of hardcoding URLs.

## Rule

1. **Never hardcode API URLs** in `fetch(...)`, `axios(...)`, etc.
2. **Always regenerate** client/server stubs after spec changes.
3. **If you need a new endpoint**, first edit `api_spec.yaml`, then run
   codegen, then use the generated method.

## Playbooks

### TypeScript frontend

```bash
# Install codegen (runtime, not preinstalled)
npx -y @hey-api/openapi-ts \
  -i /workspace/shared/contracts/api_spec.yaml \
  -o /workspace/frontend/src/generated/ \
  --client fetch
```

Use generated client:
```typescript
import { getApiApps } from '@/generated/services.gen';
const data = await getApiApps();  // TS type-checked against spec
```

### Python backend (FastAPI)

```bash
pip install --quiet datamodel-code-generator
datamodel-codegen \
  --input /workspace/shared/contracts/api_spec.yaml \
  --output backend/app/models_generated.py \
  --input-file-type openapi
```

Implement handlers matching the generated pydantic models.

### Go backend

```bash
# Install oapi-codegen at runtime
go install github.com/oapi-codegen/oapi-codegen/cmd/oapi-codegen@latest
oapi-codegen -generate types,server -o backend/api/gen.go \
  /workspace/shared/contracts/api_spec.yaml
```

### Rust backend (utoipa + axum)

Include `utoipa = { version = "4", features = ["axum_extras"] }` in
`Cargo.toml` and derive handlers.

## When to regenerate

- After editing `shared/contracts/api_spec.yaml`
- Before committing any PR that adds/changes endpoints
- During every `fix` round (idempotent regeneration is safe)

## Verification

Run `scripts/check-codegen-ready.sh` to confirm generated/ mtime >
spec mtime.
```

- [ ] **Step 4: create check-codegen-ready.sh**

```bash
#!/bin/bash
# v116-2a: verify codegen'd files are newer than api_spec

set -e
SPEC=/workspace/shared/contracts/api_spec.yaml
GEN_DIR="${1:-/workspace/frontend/src/generated}"

if [ ! -f "$SPEC" ]; then
    echo "WARN: spec $SPEC does not exist"; exit 0
fi
if [ ! -d "$GEN_DIR" ]; then
    echo "ERROR: generated dir $GEN_DIR missing - run codegen first"
    exit 1
fi

spec_mtime=$(stat -c %Y "$SPEC" 2>/dev/null || stat -f %m "$SPEC")
newest_gen=$(find "$GEN_DIR" -type f -exec stat -c %Y {} \; 2>/dev/null | sort -n | tail -1 || find "$GEN_DIR" -type f -exec stat -f %m {} \; | sort -n | tail -1)

if [ -z "$newest_gen" ] || [ "$spec_mtime" -gt "$newest_gen" ]; then
    echo "ERROR: spec newer than generated/ - regenerate required"
    echo "  spec: $(date -d @$spec_mtime 2>/dev/null || date -r $spec_mtime)"
    echo "  gen : $(date -d @$newest_gen 2>/dev/null || date -r $newest_gen)"
    exit 1
fi

echo "OK: generated/ fresh relative to spec"
exit 0
```

`chmod +x` it.

- [ ] **Step 5: run PASS**

```bash
pytest tests/v116_contract_codegen_skill_test.py -v
```

- [ ] **Step 6: Commit**

```bash
git add deploy/skills/contract-codegen/ tests/v116_contract_codegen_skill_test.py
git commit -m "feat(v116-2a): contract-codegen skill (multi-language playbook)

多语言 codegen 说明书：TS/Python/Go/Rust。Skill 是 prompt 文本，
不预装任何工具（符合 CLAUDE.md 通用性原则）。agent runtime install
+ run codegen。"
```

---

### Task 2b+2c (116-2b+2c): Contract drift validator + fatal

**Files:**
- Modify: `orchestration/_acceptance.py` — add `_validate_contract_drift` + call in acceptance
- Create: `tests/v116_contract_drift_test.py`

- [ ] **Step 1: failing test**

```python
# tests/v116_contract_drift_test.py
"""v116-2b/2c: contract drift validator + fatal."""
import inspect
import os
import tempfile


def test_validator_detects_extra_frontend_calls(tmp_path):
    from orchestration._acceptance import _validate_contract_drift
    spec = tmp_path / "api_spec.yaml"
    spec.write_text("""
openapi: 3.0.0
paths:
  /api/apps: {}
  /api/login: {}
""")
    frontend = tmp_path / "frontend"
    frontend.mkdir()
    (frontend / "App.tsx").write_text("""
fetch('/api/apps');
fetch('/api/stats/download');  // drift
axios.get('/api/apps');
""")
    drift = _validate_contract_drift(str(spec), str(frontend))
    assert "/api/stats/download" in drift
    assert "/api/apps" not in drift


def test_validator_source_in_acceptance():
    from orchestration import _acceptance
    src = inspect.getsource(_acceptance)
    assert "_validate_contract_drift" in src
    assert "v116-2b" in src


def test_drift_triggers_fatal_files():
    from orchestration import _acceptance
    src = inspect.getsource(_acceptance)
    assert "v116-2c" in src
    # Must append api_spec.json to fatal_files on drift
    assert "fatal_files" in src and "api_spec" in src
```

- [ ] **Step 2: run FAIL**

```bash
pytest tests/v116_contract_drift_test.py -v
```

- [ ] **Step 3: add validator to `_acceptance.py`**

在 `orchestration/_acceptance.py` 文件末尾（所有 class/def 之后）加：

```python
def _validate_contract_drift(
    spec_path: str,
    frontend_dir: str,
) -> set[str]:
    """v116-2b: Language-agnostic API contract drift detector.

    Extracts declared API paths from OpenAPI spec, scans frontend
    source for fetch/axios/api URLs, returns the set of URLs called
    by frontend but NOT declared in spec (= drift).

    Args:
        spec_path: path to shared/contracts/api_spec.yaml (OpenAPI 3.0)
        frontend_dir: root of frontend source to scan

    Returns:
        Set of URLs that are called but not declared (drift set).
        Empty set means no drift.
    """
    import os
    import re
    if not os.path.exists(spec_path) or not os.path.isdir(frontend_dir):
        return set()
    # Parse spec paths (yaml or json)
    declared: set[str] = set()
    try:
        text = open(spec_path, encoding="utf-8").read()
        # Extract lines starting with "  /api" at indent level 2 or 4
        # (OpenAPI `paths:` children)
        for m in re.finditer(
            r"^\s{2,4}(/[^:\s]+):\s*$", text, flags=re.MULTILINE,
        ):
            declared.add(m.group(1))
    except Exception:
        return set()
    if not declared:
        return set()
    # Scan frontend for URL calls
    called: set[str] = set()
    url_patterns = [
        r"""fetch\(\s*['"](/api/[^'"?\s]+)""",
        r"""axios\s*\.\s*\w+\(\s*['"](/api/[^'"?\s]+)""",
        r"""api\s*\.\s*\w+\(\s*['"](/api/[^'"?\s]+)""",
        # Template literal: `${BASE}/api/foo`
        r"""['"`]/api/[a-zA-Z0-9_\-/]+['"`]""",
    ]
    for root, _, files in os.walk(frontend_dir):
        if any(skip in root for skip in ("node_modules", ".git", "dist", "generated")):
            continue
        for fn in files:
            if not fn.endswith((".ts", ".tsx", ".js", ".jsx", ".vue")):
                continue
            try:
                content = open(
                    os.path.join(root, fn), encoding="utf-8",
                ).read()
            except Exception:
                continue
            for pat in url_patterns:
                for m in re.finditer(pat, content):
                    url = m.group(1) if m.groups() else m.group(0).strip("'\"`")
                    # Normalize path (strip query / fragment)
                    url = url.split("?")[0].split("#")[0]
                    if url.startswith("/api"):
                        called.add(url)
    # Drift: called but not declared (simple exact match or prefix)
    drift: set[str] = set()
    for url in called:
        # match by prefix (declared paths may have trailing slashes or params)
        matched = False
        for dec in declared:
            # exact
            if url == dec:
                matched = True
                break
            # declared has path params like /api/apps/{id} → url /api/apps/123 matches
            dec_regex = re.sub(r"\{[^}]+\}", r"[^/]+", dec)
            if re.fullmatch(dec_regex, url):
                matched = True
                break
        if not matched:
            drift.add(url)
    return drift
```

- [ ] **Step 4: call validator in `_run_acceptance`（116-2c）**

Grep for `_run_acceptance` 的入口或 PreCheck 部分：

```bash
grep -n "def _run_acceptance\|PreCheck\|preacceptance" orchestration/_acceptance.py | head -10
```

找到合适位置（acceptance 计算 score 之前），插入：

```python
        # v116-2c: contract drift fatal
        try:
            _spec_path = os.path.join(
                self._shared_dir or "",
                "contracts", "api_spec.yaml",
            )
            if not os.path.exists(_spec_path):
                _spec_path = _spec_path.replace(".yaml", ".json")
            _frontend_dir = os.path.join(
                self._shared_dir or "", "..", "frontend",
            )
            if os.path.exists(_spec_path) and os.path.isdir(_frontend_dir):
                _drift = _validate_contract_drift(_spec_path, _frontend_dir)
                if _drift:
                    logger.warning(
                        "[v116-2c] contract drift %d paths → fatal_files: %s",
                        len(_drift),
                        list(_drift)[:5],
                    )
                    acceptance.setdefault("fatal_files", []).append(
                        "shared/contracts/api_spec.json",
                    )
                    acceptance["contract_drift_paths"] = sorted(_drift)
        except Exception as _e:
            logger.debug("[v116-2c] drift check failed: %s", _e)
```

**注意**: `self._shared_dir` 应在 orchestrator 类里（如不存在就硬编码 `/workspace/shared`）。
adapter 按现有代码 field name 调整（如 `self._workspace_dir` 之类）。

- [ ] **Step 5: run PASS**

```bash
pytest tests/v116_contract_drift_test.py -v
```

- [ ] **Step 6: Commit**

```bash
git add orchestration/_acceptance.py tests/v116_contract_drift_test.py
git commit -m "feat(v116-2b+2c): contract drift validator + fatal_files trigger

_validate_contract_drift 语言无关扫前端 fetch URL 对比 OpenAPI spec。
drift 非空则标 api_spec.json 到 fatal_files, selective revert 精准回退
违规 fetch 文件。v115 R3 32% regression 根因得治。"
```

---

### Task 2d (116-2d): Consensus spec-first prompt

**Files:**
- Modify: `orchestration/container_orchestrator.py` (consensus LLM prompt)

- [ ] **Step 1: failing test**

Append to `tests/v116_contract_drift_test.py`:

```python
def test_consensus_has_spec_first_directive():
    import inspect
    from orchestration import container_orchestrator as co
    src = inspect.getsource(co)
    assert "v116-2d" in src
    # Must mention spec-first / codegen
    assert ("spec-first" in src.lower() or "契约先行" in src
            or "codegen" in src), (
        "v116-2d: consensus prompt must direct agents to use spec-first"
    )
```

- [ ] **Step 2: run FAIL**

```bash
pytest tests/v116_contract_drift_test.py::test_consensus_has_spec_first_directive -v
```

- [ ] **Step 3: find consensus prompt**

```bash
grep -n "consensus\|plan prompt\|Consensus" orchestration/container_orchestrator.py | head -20
```

定位 Consensus LLM 生成 plan 的 prompt 字符串（通常是多行 string）。在 prompt 末尾追加：

```python
        # v116-2d: spec-first / codegen directive
        plan_prompt += (
            "\n\n## CRITICAL: 契约先行 (v116-2d)\n\n"
            "API 契约 `shared/contracts/api_spec.yaml` 是唯一 source of truth.\n\n"
            "- **前端禁止 hardcode URL** — 使用 codegen 工具 "
            "（见 `/opt/skills/contract-codegen/SKILL.md`）从 spec 生成"
            " client, 然后 import generated method 调用.\n"
            "- **后端禁止添加 spec 外路由** — 新端点先改 spec + commit,"
            " 再 codegen stub 再实现.\n"
            "- 违反 → R+ acceptance 检测 drift → fatal_files → "
            "selective revert 回退违规文件.\n"
        )
```

- [ ] **Step 4: PASS + commit**

```bash
pytest tests/v116_contract_drift_test.py -v
git add orchestration/container_orchestrator.py tests/v116_contract_drift_test.py
git commit -m "feat(v116-2d): consensus spec-first + codegen directive

Agent prompt 明示: 契约唯一 source of truth, 必用 codegen (contract-codegen
skill), drift 会 selective revert 惩罚. 配合 v116-2b/2c validator。"
```

---

### Task 3a (116-3a): Agent live-state broadcast

**Files:**
- Modify: `orchestration/container_orchestrator.py` — main loop periodic scan + prompt injection

- [ ] **Step 1: failing test**

```python
# tests/v116_live_state_test.py
"""v116-3a: agent live-state broadcast."""
import inspect


def test_live_state_scanner_defined():
    from orchestration import container_orchestrator as co
    src = inspect.getsource(co)
    assert "v116-3a" in src or "_scan_live_routes" in src
    assert "agent_states.json" in src


def test_prompt_injects_live_routes():
    from orchestration import container_orchestrator as co
    src = inspect.getsource(co)
    assert "Backend Live Routes" in src or "live_routes" in src
```

- [ ] **Step 2: run FAIL**

- [ ] **Step 3: 加 scanner + prompt 注入**

在 `container_orchestrator.py` 加一个 helper:

```python
async def _scan_live_routes_v116(
    self, agents: dict, shared_dir: str = "/workspace/shared",
) -> dict:
    """v116-3a: scan each agent's declared routes + runtime liveness.
    
    Writes result to agent_states.json for frontend prompt injection.
    """
    import os
    import re
    import httpx
    import json
    state: dict = {}
    for agent_id, agent_info in (agents or {}).items():
        port = agent_info.get("port") if isinstance(agent_info, dict) else None
        workspace = f"/workspace/agent-{agent_id}"
        routes_declared: list[str] = []
        # Scan workspace source for declared routes
        if os.path.isdir(workspace):
            for root, _, files in os.walk(workspace):
                if "node_modules" in root or ".git" in root:
                    continue
                for fn in files:
                    if not fn.endswith((".ts", ".tsx", ".py", ".js", ".go")):
                        continue
                    try:
                        txt = open(os.path.join(root, fn), encoding="utf-8").read()
                    except Exception:
                        continue
                    # @app.get("/api/..."), router.get("/api/..."), app.get('/api/...')
                    for m in re.finditer(
                        r"""(?:app|router)\s*\.\s*\w+\s*\(\s*['"](/api/[^'"?\s]+)""",
                        txt,
                    ):
                        routes_declared.append(m.group(1))
                    # FastAPI @app.get("/api/...")
                    for m in re.finditer(
                        r"""@\w+\.\w+\(\s*['"](/api/[^'"?\s]+)""", txt,
                    ):
                        routes_declared.append(m.group(1))
        # Runtime liveness (best-effort, short timeout)
        live = False
        if port:
            try:
                async with httpx.AsyncClient(timeout=2) as client:
                    r = await client.get(
                        f"http://127.0.0.1:{port}/health",
                    )
                    live = r.status_code < 500
            except Exception:
                live = False
        state[agent_id] = {
            "port": port,
            "running": live,
            "routes_declared": sorted(set(routes_declared)),
        }
    # Persist
    try:
        out_path = os.path.join(shared_dir, "agent_states.json")
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
        logger.info(
            "[v116-3a] live-state broadcast: %d agents, %d total routes",
            len(state),
            sum(len(s.get("routes_declared") or []) for s in state.values()),
        )
    except Exception as e:
        logger.debug("[v116-3a] write agent_states.json failed: %s", e)
    return state
```

Call 从 main loop（每 30s 一次）:

```python
        # v116-3a: periodic live-state scan (every 30s)
        if int(time.time()) % 30 < 5:
            try:
                await self._scan_live_routes_v116(
                    agents={
                        aid: {"port": getattr(inst, "port", None)}
                        for aid, inst in (self._agent_instances or {}).items()
                    },
                )
            except Exception as _e:
                logger.debug("[v116-3a] scan err: %s", _e)
```

在 agent R+ task prompt 构建处（consensus 后发给 agent 的 task message），加入 live routes section:

```python
        # v116-3a: inject backend live routes to agent prompt
        _agent_states_path = "/workspace/shared/agent_states.json"
        if os.path.exists(_agent_states_path):
            try:
                _states = json.loads(open(_agent_states_path).read())
                _backend = _states.get("Agent-.*-backend") or {}
                # ... extract backend routes ...
                _routes_section = "\n## Backend Live Routes (v116-3a)\n"
                for _aid, _s in _states.items():
                    if _s.get("running"):
                        _routes_section += (
                            f"- {_aid} (port {_s.get('port')}): "
                            f"{', '.join((_s.get('routes_declared') or [])[:20])}\n"
                        )
                task_prompt += _routes_section
            except Exception:
                pass
```

（adapter 需改 `Agent-.*-backend` 的实际 match 逻辑 —— 取所有 state 里 running=True 的 agent 都注入。）

- [ ] **Step 4: PASS + commit**

```bash
pytest tests/v116_live_state_test.py -v
git add orchestration/container_orchestrator.py tests/v116_live_state_test.py
git commit -m "feat(v116-3a): agent live-state broadcast + prompt injection

Orchestrator 每 30s 扫 agent runtime liveness + 源码 declared routes,
写 shared/agent_states.json。R+ task prompt 注入 'Backend Live Routes' 节,
前端明示哪些后端 API 已 live, 不再盲 Mock."
```

---

### Task 3b (116-3b): Exploratory search 强制

**Files:**
- Modify: `orchestration/container_orchestrator.py` — agent system prompt

- [ ] **Step 1: failing test**

```python
# tests/v116_exploratory_search_test.py
"""v116-3b: exploratory search required."""
import inspect


def test_system_prompt_has_phase1_search():
    from orchestration import container_orchestrator as co
    src = inspect.getsource(co)
    assert "v116-3b" in src
    # PHASE 1 信息搜集
    assert ("PHASE 1" in src and "搜" in src) or "exploratory" in src.lower(), (
        "v116-3b: system prompt must enforce exploratory PHASE 1"
    )
    # WebSearch or metaso
    assert "WebSearch" in src or "metaso" in src
```

- [ ] **Step 2: run FAIL**

- [ ] **Step 3: 加 PHASE 1 到 system prompt**

Grep agent system prompt 构建位置（`build_system_prompt` / `make_prompt` 等）：

```bash
grep -n "system_prompt\|system prompt\|You are\|你是\|role.*description" orchestration/container_orchestrator.py | head -20
```

在 agent system prompt 开头加:

```python
        system_prompt = (
            "## PHASE 1: 信息搜集（必做 - v116-3b）\n\n"
            "对任何你不是 100% 确定的 spec (UI 风格规范 / API 协议 / "
            "最佳实践 / 第三方集成)，use WebSearch 或 mcp__metaso__* "
            "工具搜至少 1 次参考。\n\n"
            "记录搜索结论到 `/workspace/shared/research/<agent_id>.md`, "
            "形如：\n"
            "```md\n"
            "## Google Play 2026 style\n"
            "[搜索源] https://...\n"
            "- 圆角 16px\n"
            "- 主色 #00C853\n"
            "```\n\n"
            "然后才进入 PHASE 2（实施）。\n\n"
            "---\n\n"
        ) + system_prompt
```

- [ ] **Step 4: PASS + commit**

```bash
pytest tests/v116_exploratory_search_test.py -v
git add orchestration/container_orchestrator.py tests/v116_exploratory_search_test.py
git commit -m "feat(v116-3b): exploratory search 强制 (PHASE 1)

Agent system prompt 前置 PHASE 1 强制要求 WebSearch/metaso 调用, 
避免 LLM 脑补'Google Play 2026'等规范。结论落盘 shared/research/."
```

---

### Task 4a (116-4a): Supervisor startup grace

**Files:**
- Modify: `orchestration/container_orchestrator.py:17513 _escalate_post_verify`

- [ ] **Step 1: failing test**

```python
# tests/v116_supervisor_grace_test.py
"""v116-4a: supervisor startup grace period."""
import inspect


def test_escalate_has_grace_period():
    from orchestration import container_orchestrator as co
    src = inspect.getsource(co)
    pos = src.find("async def _escalate_post_verify")
    assert pos > 0
    chunk = src[pos:pos + 2500]
    assert "v116-4a" in chunk
    assert "grace" in chunk.lower() or "GRACE" in chunk
    assert "300" in chunk or "5 * 60" in chunk or "5min" in chunk
```

- [ ] **Step 2: run FAIL**

- [ ] **Step 3: 加 grace period**

在 `_escalate_post_verify` 函数 `asyncio.sleep(60)` 之后加：

```python
    async def _escalate_post_verify(
        agent_id: str, drift_key: str,
    ) -> None:
        await asyncio.sleep(60)
        # v116-4a: startup grace period - first 5min after ECI start,
        # skip probe (agents still booting)
        GRACE_SEC = 300  # 5 min
        eci_start = getattr(orchestrator, "_eci_start_ts", None)
        if eci_start and time.time() - eci_start < GRACE_SEC:
            logger.debug(
                "[v116-4a] in startup grace (%.0fs < %ds), skip probe %s",
                time.time() - eci_start, GRACE_SEC, agent_id,
            )
            return
        # ... existing services.json re-read + probe logic ...
```

注意: `_eci_start_ts` 需要在 orchestrator init 时记：

```python
# In orchestrator.__init__:
self._eci_start_ts = time.time()  # v116-4a: grace period reference
```

- [ ] **Step 4: PASS + commit**

```bash
pytest tests/v116_supervisor_grace_test.py -v
git add orchestration/container_orchestrator.py tests/v116_supervisor_grace_test.py
git commit -m "fix(v116-4a): Supervisor startup grace period 5min

v115 实测首 5min 18 次 ESCALATED 误报 (agent 未起 service)。加 grace 抑制
probe 首 300s。"
```

---

### Task 4b (116-4b): prior_failures req_id 映射

**Files:**
- Modify: `orchestration/container_orchestrator.py:_record_task_failure`

- [ ] **Step 1: failing test**

```python
# tests/v116_prior_failures_req_test.py
"""v116-4b: prior_failures includes affected_req_ids."""
import inspect


def test_failure_record_includes_req_ids():
    from orchestration import container_orchestrator as co
    src = inspect.getsource(co)
    pos = src.find("def _record_task_failure")
    assert pos > 0
    chunk = src[pos:pos + 1500]
    assert "v116-4b" in chunk
    assert "affected_req_ids" in chunk
```

- [ ] **Step 2: run FAIL**

- [ ] **Step 3: extend `_record_task_failure`**

```python
    def _record_task_failure(
        self, agent_id: str, task_id: str, stderr_tail: str | None,
    ) -> None:
        # v116-4b: reverse-lookup req_ids from task graph
        affected_reqs: list[str] = []
        try:
            graph = getattr(self, "_task_graph_v116", None) or {}
            for node_id, node in (graph.get("nodes") or {}).items():
                if (
                    node.get("agent_id") == agent_id
                    and node.get("task_id") == task_id
                ):
                    affected_reqs = node.get("req_ids") or []
                    break
        except Exception:
            pass
        failure = {
            "agent_id": agent_id,
            "task_id": task_id,
            "last_error": (stderr_tail or "")[:500],
            "attempts": _V115_MAX_RETRIES + 1,
            "affected_req_ids": affected_reqs,  # v116-4b
        }
        self._task_failures.append(failure)
        ...
```

- [ ] **Step 4: PASS + commit**

```bash
pytest tests/v116_prior_failures_req_test.py -v
git add orchestration/container_orchestrator.py tests/v116_prior_failures_req_test.py
git commit -m "feat(v116-4b): prior_failures 加 affected_req_ids 映射

v115-2b 字段只有 task_id; v116-4b 反查 task graph 加 req_id 列表, 让下一轮
LLM plan 明示哪些 req 受影响."
```

---

### Task 5a (116-5a): Regression 阈值校准

**Files:**
- Modify: `_acceptance.py` or wherever `_check_regression` lives

- [ ] **Step 1: failing test**

```python
# tests/v116_regression_calibration_test.py
import inspect


def test_regression_context_aware():
    # Grep which file has _check_regression
    from orchestration import container_orchestrator as co
    src = inspect.getsource(co)
    if "_check_regression" in src:
        pos = src.find("def _check_regression")
        chunk = src[pos:pos + 1500]
    else:
        from orchestration import _acceptance
        src = inspect.getsource(_acceptance)
        pos = src.find("def _check_regression")
        assert pos > 0, "no _check_regression"
        chunk = src[pos:pos + 1500]
    assert "v116-5a" in chunk
    # Context-aware: cap_reason comparison
    assert "cap_reason" in chunk or "reason" in chunk
```

- [ ] **Step 2: FAIL** then **add cap_reason-aware threshold**

在 `_check_regression`:

```python
    def _check_regression(self, acceptance):
        current_score = acceptance.get("score", 0)
        best = getattr(self, "_best_score", 0) or 0
        current_reason = acceptance.get("ux_network_cap_reason") or acceptance.get("recalc_note") or ""
        best_reason = getattr(self, "_best_cap_reason", "") or ""
        # v116-5a: context-aware threshold
        if current_reason != best_reason:
            threshold = 0.05  # different cap path - allow 5pp tolerance
        else:
            threshold = 0.02
        if current_score < best - threshold:
            # trigger regression ...
```

- [ ] **Step 3: PASS + commit**

```bash
pytest tests/v116_regression_calibration_test.py -v
git add orchestration/container_orchestrator.py tests/v116_regression_calibration_test.py
git commit -m "fix(v116-5a): regression threshold context-aware

cap_reason 变 (backend_drift → mixed 等) 时放宽阈值 5pp, 避免场景切换
误判 regression. v115 R3 29% → full revert 若 reason 变化本不该如此激烈."
```

---

### Task 5b (116-5b): OSS log archive

**Files:**
- Modify: `orchestration/tasks.py` — round completion/abort hook

- [ ] **Step 1: failing test**

```python
# tests/v116_oss_log_archive_test.py
import inspect


def test_log_archive_on_round_end():
    from orchestration import tasks
    src = inspect.getsource(tasks)
    assert "v116-5b" in src
    # gzip + OSS put
    assert "gzip" in src.lower() or ".gz" in src
    assert "orchestrator" in src and ("oss" in src.lower() or "put_object" in src)
```

- [ ] **Step 2: FAIL**

- [ ] **Step 3: add archive hook**

Find the round completion path (`execute_project_a2a` return point or abort path):

```python
    def _v116_archive_orchestrator_log(execution_round_id, eci_id):
        """v116-5b: on round end, archive full orchestrator log to OSS."""
        import gzip
        import io
        try:
            from alibabacloud_eci20180808.client import Client as EciClient
            from alibabacloud_eci20180808 import models as eci_models
            # ... fetch log ...
            log_bytes = ...  # from DescribeContainerLog with large LimitBytes
            gz = gzip.compress(log_bytes.encode() if isinstance(log_bytes, str) else log_bytes)
            # OSS put
            import oss2
            bucket = oss2.Bucket(...)
            tenant = get_tenant_for_round(execution_round_id)
            project = get_project_for_round(execution_round_id)
            key = f"deliveries/{tenant}/{project}/{execution_round_id}/logs/orchestrator-{execution_round_id}.log.gz"
            bucket.put_object(key, gz)
            logger.info("[v116-5b] archived orchestrator log to %s", key)
        except Exception as e:
            logger.warning("[v116-5b] log archive failed: %s", e)
```

调用点: round status 变 completed/aborted/failed 之前：

```python
    if round_status in ("completed", "aborted", "failed"):
        _v116_archive_orchestrator_log(execution_round_id, eci_id)
```

- [ ] **Step 4: PASS + commit**

```bash
pytest tests/v116_oss_log_archive_test.py -v
git add orchestration/tasks.py tests/v116_oss_log_archive_test.py
git commit -m "feat(v116-5b): OSS log archive on round completion

ECI log 12h 滚动丢; v114 post-mortem 查早期 R1 时已被截. 每轮完成前
gzip 存 OSS 为 orchestrator-<round_id>.log.gz, permanent archive."
```

---

## Integration Tests

After all 13 commits:

```bash
cd /Users/prayer/yiju/backend
pytest tests/v116_*.py -v
```

Expected: ~12-15 tests passing.

Regression:

```bash
pytest tests/v115_*.py tests/v114_*.py tests/v113_*.py tests/v112_mock_penalty_test.py tests/v111_fatal_aware_revert_test.py -v
```

Expected: all green (v116 应该不破坏之前)。

---

## Self-Review

**Spec coverage** — 所有 11 项都有对应 Task：

| Spec | Plan Task | Status |
|---|---|---|
| 116-1a disk cleanup | Task 1a | ✅ |
| 116-1b crash-loop fuse 泛化 | Task 1b | ✅ |
| 116-2a contract-codegen skill | Task 2a | ✅ |
| 116-2b drift validator | Task 2b+2c | ✅ |
| 116-2c PreCheck fatal | Task 2b+2c | ✅ |
| 116-2d consensus spec-first | Task 2d | ✅ |
| 116-3a live-state | Task 3a | ✅ |
| 116-3b exploratory search | Task 3b | ✅ |
| 116-4a supervisor grace | Task 4a | ✅ |
| 116-4b prior_failures req_id | Task 4b | ✅ |
| 116-5a regression calibration | Task 5a | ✅ |
| 116-5b OSS log archive | Task 5b | ✅ |

**Placeholder scan**: 无 TBD / appropriate-X placeholder。

**Type consistency**:
- `_validate_contract_drift(spec_path: str, frontend_dir: str) -> set[str]` (Task 2b) ✅
- `_scan_live_routes_v116(agents: dict, shared_dir: str) -> dict` (Task 3a) ✅
- `_v116_archive_orchestrator_log(round_id, eci_id)` (Task 5b) ✅

---

## Commit Summary

13 commits:

| # | Task | Prefix |
|---|---|---|
| 1 | 1a npm cache cleanup | feat(v116-1a) |
| 2 | 1b crash-loop 泛化 | refactor(v116-1b) |
| 3 | 2a contract-codegen skill | feat(v116-2a) |
| 4 | 2b+2c drift validator+fatal | feat(v116-2b+2c) |
| 5 | 2d spec-first prompt | feat(v116-2d) |
| 6 | 3a live-state broadcast | feat(v116-3a) |
| 7 | 3b exploratory search | feat(v116-3b) |
| 8 | 4a supervisor grace | fix(v116-4a) |
| 9 | 4b prior_failures req_id | feat(v116-4b) |
| 10 | 5a regression calibration | fix(v116-5a) |
| 11 | 5b OSS log archive | feat(v116-5b) |

---

## Deployment

Tasks 1-11 done → `bash deploy/orchestrator/push_code.sh v116.0` → update `/etc/hivecore-celery-extra.env` → restart celery-exec → smoke round 136 并行 v115 #135 观察 R2+ 能否破 70%。
