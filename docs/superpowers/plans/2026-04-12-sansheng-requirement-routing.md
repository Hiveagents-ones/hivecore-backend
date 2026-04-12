# 需求级路由 + 独立三省团队 实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 用"需求级 domain 路由 + 每个 domain 独立三省（中书/门下/尚书）+ 薄跨域协调"替换现有的单一 AssistantOrchestrator.plan_strategy() 上层，使 HiveCore 能通用处理代码/内容/设计/数据/混合项目。

**Architecture:** 每条需求独立标 domain（code/media/design/data），同 domain 需求合并后各自走完整三省流程（Planner→Reviewer→Dispatcher），最终由 CrossDomainCoordinator 生成跨域依赖边并把所有 domain 的 fragments 汇总成一个 TaskGraph。输出格式不变，下游 ExecutionLoop/sidecar 零改动。

**Tech Stack:** Python 3.12, agentscope model abstraction (`load_model_by_config_name`), 现有 `hivecore_core` dataclass 体系, pytest

**实验验证：** `/tmp/sansheng_probe/` 包含完整的 A/B/E 组原型和对比报告（`REPORT.md`, `result_*.json`），本计划的 prompt 模板和流程逻辑均已在 E 组验证通过。

---

## File Structure

| File | Responsibility | Change Type |
|------|---------------|-------------|
| `backend/src/hivecore_core/aa/_types.py` | Requirement 加 `domain` 字段 | Modify |
| `backend/src/hivecore_core/aa/_agent_registry.py` | AgentProfile 加 domain pool 过滤 | Modify |
| `backend/src/hivecore_core/ones/_domain_router.py` | 需求级 domain 标注（一次 LLM 批量） | **Create** |
| `backend/src/hivecore_core/ones/_domain_planner.py` | 中书：每 domain 一个 preset，生成 Blueprint | **Create** |
| `backend/src/hivecore_core/ones/_domain_reviewer.py` | 门下：独立审议 + 轮次感知封驳 | **Create** |
| `backend/src/hivecore_core/ones/_domain_dispatcher.py` | 尚书：从 domain pool 选 agent | **Create** |
| `backend/src/hivecore_core/ones/_cross_domain.py` | 跨域协调：依赖边识别 + manifest | **Create** |
| `backend/src/hivecore_core/ones/_sansheng.py` | 顶层编排：路由→分组→并行三省→跨域→TaskGraph | **Create** |
| `backend/src/hivecore_core/ones/_blueprint_types.py` | Blueprint / Fragment / Review dataclass | **Create** |
| `backend/src/hivecore_core/ones/__init__.py` | 导出新类 | Modify |
| `backend/execution/hivecore_runner.py` | 接入三省流程（feature flag 切换新旧路径） | Modify |
| `backend/tests/test_domain_router.py` | 路由单元测试 | **Create** |
| `backend/tests/test_domain_planner.py` | 中书单元测试 | **Create** |
| `backend/tests/test_domain_reviewer.py` | 门下单元测试 | **Create** |
| `backend/tests/test_sansheng_integration.py` | 三省集成测试（真 LLM） | **Create** |

---

## Key Constants

```python
# Domain 枚举
DOMAINS = ("code", "media", "design", "data")

# 门下最大封驳轮次
MAX_REVIEW_ROUNDS = 2

# Feature flag
SANSHENG_ENABLED = os.environ.get("SANSHENG_ENABLED", "false").lower() == "true"
```

---

## Task 1: Blueprint 类型定义

**Files:**
- Create: `backend/src/hivecore_core/ones/_blueprint_types.py`
- Test: `backend/tests/test_blueprint_types.py`

- [ ] **Step 1: Write the failing test**

```python
# backend/tests/test_blueprint_types.py
"""Blueprint type definitions test."""
import pytest
from hivecore_core.ones._blueprint_types import (
    Fragment,
    Blueprint,
    ReviewResult,
    ReviewCheck,
    DomainDispatch,
    FragmentAssignment,
    CrossDomainEdge,
)


def test_fragment_creation():
    f = Fragment(
        fragment_id="code-1",
        title="API endpoints",
        description="Build CRUD API",
        required_role="backend_dev",
        acceptance="All endpoints return 200 on valid input",
    )
    assert f.fragment_id == "code-1"
    assert f.domain is None  # default


def test_blueprint_creation():
    f = Fragment(
        fragment_id="code-1",
        title="API",
        description="CRUD",
        required_role="backend_dev",
        acceptance="passes",
    )
    bp = Blueprint(
        domain="code",
        fragments=[f],
        integration="merge via git",
        dependencies=[("code-1", "code-2")],
        cross_domain_inputs=["brand color from design"],
        cross_domain_outputs=["website URL for media"],
    )
    assert bp.domain == "code"
    assert len(bp.fragments) == 1
    assert bp.extra == {}  # default


def test_review_result_has_fails():
    r = ReviewResult(
        approved=False,
        checks={
            "completeness": ReviewCheck(status="fail", note="missing feature"),
            "role_fit": ReviewCheck(status="pass", note="ok"),
        },
        feedback="fix completeness",
    )
    assert not r.approved
    assert r.has_fails()
    assert not r.has_only_warnings()


def test_review_result_has_only_warnings():
    r = ReviewResult(
        approved=True,
        checks={
            "completeness": ReviewCheck(status="pass", note="ok"),
            "granularity": ReviewCheck(status="warn", note="could be finer"),
        },
        feedback=None,
    )
    assert r.approved
    assert not r.has_fails()
    assert r.has_only_warnings()


def test_cross_domain_edge():
    e = CrossDomainEdge(
        from_domain="design",
        to_domain="code",
        output_description="brand guideline",
        input_description="need brand colors",
    )
    assert e.from_domain == "design"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/backend && python -m pytest tests/test_blueprint_types.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'hivecore_core.ones._blueprint_types'`

- [ ] **Step 3: Write implementation**

```python
# backend/src/hivecore_core/ones/_blueprint_types.py
"""Blueprint and review dataclasses for 三省 orchestration."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Fragment:
    """A non-overlapping work unit within a Blueprint."""

    fragment_id: str
    title: str
    description: str
    required_role: str
    acceptance: str
    domain: str | None = None
    files_touched: list[str] = field(default_factory=list)
    word_count: int | None = None
    deliverable_format: str | None = None
    data_source: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class Blueprint:
    """Structured plan produced by a domain Planner (中书)."""

    domain: str
    fragments: list[Fragment]
    integration: str
    dependencies: list[tuple[str, str]] = field(default_factory=list)
    cross_domain_inputs: list[str] = field(default_factory=list)
    cross_domain_outputs: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Blueprint:
        """Parse LLM JSON output into Blueprint."""
        frags = []
        for fd in data.get("fragments", []):
            frags.append(Fragment(
                fragment_id=fd.get("fragment_id", ""),
                title=fd.get("title", ""),
                description=fd.get("description", ""),
                required_role=fd.get("required_role", ""),
                acceptance=fd.get("acceptance", ""),
                domain=data.get("domain"),
                files_touched=fd.get("files_touched", []),
                word_count=fd.get("word_count"),
                deliverable_format=fd.get("deliverable_format"),
                data_source=fd.get("data_source"),
                extra={k: v for k, v in fd.items()
                       if k not in ("fragment_id", "title", "description",
                                    "required_role", "acceptance", "files_touched",
                                    "word_count", "deliverable_format", "data_source")},
            ))
        deps = []
        for dep in data.get("dependencies", []):
            if isinstance(dep, dict):
                deps.append((dep.get("from", ""), dep.get("to", "")))
            elif isinstance(dep, (list, tuple)) and len(dep) >= 2:
                deps.append((dep[0], dep[1]))
        return cls(
            domain=data.get("domain", "code"),
            fragments=frags,
            integration=data.get("integration", ""),
            dependencies=deps,
            cross_domain_inputs=data.get("cross_domain_inputs", []),
            cross_domain_outputs=data.get("cross_domain_outputs", []),
            extra={k: v for k, v in data.items()
                   if k not in ("domain", "fragments", "integration",
                                "dependencies", "cross_domain_inputs",
                                "cross_domain_outputs")},
        )


@dataclass
class ReviewCheck:
    """Single dimension check result from 门下."""

    status: str  # "pass" | "fail" | "warn"
    note: str


@dataclass
class ReviewResult:
    """Full review from 门下."""

    approved: bool
    checks: dict[str, ReviewCheck]
    feedback: str | None

    def has_fails(self) -> bool:
        """Return True if any check has 'fail' status."""
        return any(c.status == "fail" for c in self.checks.values())

    def has_only_warnings(self) -> bool:
        """Return True if non-pass checks are all 'warn'."""
        non_pass = [c for c in self.checks.values() if c.status != "pass"]
        return bool(non_pass) and all(c.status == "warn" for c in non_pass)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReviewResult:
        """Parse LLM JSON output into ReviewResult."""
        checks = {}
        for k, v in (data.get("checks") or {}).items():
            if isinstance(v, dict):
                checks[k] = ReviewCheck(
                    status=v.get("status", "pass"),
                    note=v.get("note", ""),
                )
        return cls(
            approved=data.get("approved", False),
            checks=checks,
            feedback=data.get("feedback_to_zhongshu") or data.get("feedback"),
        )


@dataclass
class FragmentAssignment:
    """Agent assignment for one fragment, produced by 尚书."""

    fragment_id: str
    agent_id: str
    role: str
    notes: str = ""


@dataclass
class DomainDispatch:
    """Dispatch result for one domain, produced by 尚书."""

    domain: str
    assignments: list[FragmentAssignment]
    integrator_agent_id: str
    dag_edges: list[tuple[str, str]] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any], domain: str) -> DomainDispatch:
        """Parse LLM JSON output into DomainDispatch."""
        assigns = []
        for a in data.get("assignments", []):
            assigns.append(FragmentAssignment(
                fragment_id=a.get("fragment_id", ""),
                agent_id=a.get("agent_id", ""),
                role=a.get("role", ""),
                notes=a.get("notes", ""),
            ))
        edges = []
        for e in data.get("dag_edges", []):
            if isinstance(e, dict):
                edges.append((e.get("from", ""), e.get("to", "")))
        integrator = data.get("integrator", {})
        return cls(
            domain=domain,
            assignments=assigns,
            integrator_agent_id=integrator.get("agent_id", "")
                if isinstance(integrator, dict) else str(integrator),
            dag_edges=edges,
        )


@dataclass
class CrossDomainEdge:
    """Dependency between fragments in different domains."""

    from_domain: str
    to_domain: str
    output_description: str
    input_description: str
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd /Users/prayer/yiju/backend && python -m pytest tests/test_blueprint_types.py -v`
Expected: all 5 tests PASS

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/backend
git add src/hivecore_core/ones/_blueprint_types.py tests/test_blueprint_types.py
git commit -m "feat(ones): add Blueprint/Fragment/Review dataclasses for 三省 orchestration"
```

---

## Task 2: Requirement 加 domain 字段 + AgentProfile domain pool 过滤

**Files:**
- Modify: `backend/src/hivecore_core/aa/_types.py` (Requirement dataclass)
- Modify: `backend/src/hivecore_core/aa/_agent_registry.py` (SystemRegistry)
- Test: `backend/tests/test_domain_pool.py`

- [ ] **Step 1: Write the failing test**

```python
# backend/tests/test_domain_pool.py
"""Test domain field on Requirement and domain-based pool filtering."""
import pytest
from hivecore_core.aa._types import Requirement, AgentProfile, AgentCapabilities


def test_requirement_has_domain_field():
    r = Requirement(tags=["react"], domains=["frontend"], notes="build UI")
    assert r.domain is None  # default
    r.domain = "code"
    assert r.domain == "code"


def test_requirement_domain_set_on_init():
    r = Requirement(tags=["react"], domains=["frontend"], notes="build UI", domain="code")
    assert r.domain == "code"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/backend && python -m pytest tests/test_domain_pool.py::test_requirement_domain_set_on_init -v`
Expected: FAIL — `TypeError: __init__() got an unexpected keyword argument 'domain'`

- [ ] **Step 3: Add `domain` field to Requirement**

Locate `Requirement` in `backend/src/hivecore_core/aa/_types.py`. Add field:

```python
# In the Requirement dataclass, add after existing fields:
    domain: str | None = None
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd /Users/prayer/yiju/backend && python -m pytest tests/test_domain_pool.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/backend
git add src/hivecore_core/aa/_types.py tests/test_domain_pool.py
git commit -m "feat(aa): add domain field to Requirement for requirement-level routing"
```

---

## Task 3: Domain Router

**Files:**
- Create: `backend/src/hivecore_core/ones/_domain_router.py`
- Test: `backend/tests/test_domain_router.py`

- [ ] **Step 1: Write the failing test (unit, mocked LLM)**

```python
# backend/tests/test_domain_router.py
"""Domain Router unit tests."""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from hivecore_core.aa._types import Requirement
from hivecore_core.ones._domain_router import DomainRouter, VALID_DOMAINS


def _make_requirements(specs: list[tuple[str, str]]) -> dict[str, Requirement]:
    """Helper: [(id, notes), ...] → {id: Requirement}."""
    return {
        rid: Requirement(tags=[], domains=[], notes=notes)
        for rid, notes in specs
    }


def _mock_model_response(domain_map: dict[str, str]) -> MagicMock:
    """Create a mock model that returns a domain-tagging JSON response."""
    items = [{"id": k, "domain": v} for k, v in domain_map.items()]
    mock_response = MagicMock()
    mock_response.text = json.dumps(items)
    mock_model = MagicMock()
    mock_model.return_value = mock_response
    return mock_model


def test_router_tags_mixed_requirements():
    domain_map = {
        "req-1": "code",
        "req-2": "media",
        "req-3": "design",
    }
    mock_model = _mock_model_response(domain_map)

    router = DomainRouter(model=mock_model)
    reqs = _make_requirements([
        ("req-1", "Build REST API"),
        ("req-2", "Write blog post"),
        ("req-3", "Design logo"),
    ])
    result = router.tag(utterance="Build a platform", requirements=reqs)
    assert result == {"req-1": "code", "req-2": "media", "req-3": "design"}


def test_router_falls_back_to_code_on_invalid_domain():
    domain_map = {"req-1": "invalid_domain", "req-2": "code"}
    mock_model = _mock_model_response(domain_map)

    router = DomainRouter(model=mock_model)
    reqs = _make_requirements([("req-1", "something"), ("req-2", "API")])
    result = router.tag(utterance="do stuff", requirements=reqs)
    assert result["req-1"] == "code"  # fallback
    assert result["req-2"] == "code"


def test_router_single_domain_skips_llm():
    """If all requirements clearly map to one domain (heuristic), skip LLM."""
    mock_model = MagicMock()

    router = DomainRouter(model=mock_model)
    reqs = _make_requirements([
        ("req-1", "Build frontend page"),
        ("req-2", "Build backend API"),
    ])
    # All have code-related domains
    reqs["req-1"].domains = ["frontend"]
    reqs["req-2"].domains = ["backend"]

    result = router.tag(utterance="build a web app", requirements=reqs)
    # Should detect all-code via heuristic, skip LLM
    assert all(v == "code" for v in result.values())
    mock_model.assert_not_called()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/backend && python -m pytest tests/test_domain_router.py -v`
Expected: FAIL — `ModuleNotFoundError`

- [ ] **Step 3: Implement DomainRouter**

```python
# backend/src/hivecore_core/ones/_domain_router.py
"""Requirement-level domain routing.

Tags each requirement with a domain (code/media/design/data) using
a single batched LLM call. Falls back to heuristic when possible.
"""
from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from .._logging import logger

if TYPE_CHECKING:
    from ..aa._types import Requirement

VALID_DOMAINS = frozenset(("code", "media", "design", "data"))

_CODE_DOMAIN_HINTS = frozenset((
    "frontend", "backend", "fullstack", "api", "database", "devops",
    "mobile", "qa", "architecture",
))
_MEDIA_DOMAIN_HINTS = frozenset(("content", "copywriting", "editorial"))
_DESIGN_DOMAIN_HINTS = frozenset(("design", "brand", "visual", "illustration"))
_DATA_DOMAIN_HINTS = frozenset(("data", "analytics", "ml", "statistics"))

DOMAIN_TAG_PROMPT = """你是需求分拣员。逐条判断每个需求属于哪个领域。

可选领域：
- code: 需要写代码（网站、API、数据库、CLI 等）
- media: 需要写内容（文案、报告、脚本、文章等）
- design: 需要做视觉设计（logo、海报、UI 稿等）
- data: 需要做数据分析（报表、图表、建模等）

用户总体需求：{utterance}

需求列表：
{req_list}

输出严格 JSON 数组：
[{{"id": "req-x1", "domain": "code"}}]
"""


class DomainRouter:
    """Tag each requirement with a domain via heuristic or LLM."""

    def __init__(self, model: Any = None) -> None:
        self._model = model

    def tag(
        self,
        utterance: str,
        requirements: dict[str, Requirement],
    ) -> dict[str, str]:
        """Return {requirement_id: domain} for all requirements.

        Uses heuristic first; falls back to LLM for ambiguous cases.

        Args:
            utterance (`str`):
                Original user request.
            requirements (`dict[str, Requirement]`):
                Map of requirement IDs to Requirement objects.

        Returns:
            `dict[str, str]`:
                Mapping from requirement ID to domain string.
        """
        heuristic = self._heuristic_tag(requirements)
        if heuristic is not None:
            logger.debug("[DomainRouter] Heuristic resolved all to '%s'", next(iter(heuristic.values())))
            return heuristic

        return self._llm_tag(utterance, requirements)

    def _heuristic_tag(
        self,
        requirements: dict[str, Requirement],
    ) -> dict[str, str] | None:
        """Try to resolve domains without LLM.

        Returns a mapping if ALL requirements resolve to the same domain,
        otherwise None (needs LLM).
        """
        detected: set[str] = set()
        for req in requirements.values():
            req_domains = set(req.domains) if req.domains else set()
            if req_domains & _CODE_DOMAIN_HINTS:
                detected.add("code")
            elif req_domains & _MEDIA_DOMAIN_HINTS:
                detected.add("media")
            elif req_domains & _DESIGN_DOMAIN_HINTS:
                detected.add("design")
            elif req_domains & _DATA_DOMAIN_HINTS:
                detected.add("data")

        if len(detected) == 1:
            domain = detected.pop()
            return {rid: domain for rid in requirements}

        return None

    def _llm_tag(
        self,
        utterance: str,
        requirements: dict[str, Requirement],
    ) -> dict[str, str]:
        """Use LLM to tag domains."""
        if self._model is None:
            logger.warning("[DomainRouter] No model, defaulting all to 'code'")
            return {rid: "code" for rid in requirements}

        req_list = "\n".join(
            f"- {rid}: {req.notes or '(no description)'}"
            for rid, req in requirements.items()
        )
        prompt = DOMAIN_TAG_PROMPT.format(
            utterance=utterance,
            req_list=req_list,
        )
        messages = [{"role": "user", "content": prompt}]
        response = self._model(messages)
        text = response.text if hasattr(response, "text") else str(response)

        result = self._parse_response(text, set(requirements.keys()))
        logger.info("[DomainRouter] Tagged %d reqs: %s", len(result), result)
        return result

    def _parse_response(
        self,
        text: str,
        valid_ids: set[str],
    ) -> dict[str, str]:
        """Extract domain tags from LLM response."""
        # Strip markdown fences
        m = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", text, re.DOTALL)
        payload = m.group(1) if m else text

        # Find JSON array
        start = payload.find("[")
        end = payload.rfind("]")
        if start < 0 or end <= start:
            return {rid: "code" for rid in valid_ids}

        try:
            items = json.loads(payload[start : end + 1])
        except json.JSONDecodeError:
            return {rid: "code" for rid in valid_ids}

        result: dict[str, str] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            rid = item.get("id", "")
            domain = item.get("domain", "code")
            if rid in valid_ids:
                result[rid] = domain if domain in VALID_DOMAINS else "code"

        # Fill missing
        for rid in valid_ids:
            if rid not in result:
                result[rid] = "code"

        return result
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd /Users/prayer/yiju/backend && python -m pytest tests/test_domain_router.py -v`
Expected: all 3 tests PASS

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/backend
git add src/hivecore_core/ones/_domain_router.py tests/test_domain_router.py
git commit -m "feat(ones): add DomainRouter for requirement-level domain tagging"
```

---

## Task 4: Domain Planner (中书)

**Files:**
- Create: `backend/src/hivecore_core/ones/_domain_planner.py`
- Test: `backend/tests/test_domain_planner.py`

- [ ] **Step 1: Write the failing test**

```python
# backend/tests/test_domain_planner.py
"""Domain Planner (中书) unit tests."""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from hivecore_core.aa._types import Requirement
from hivecore_core.ones._blueprint_types import Blueprint
from hivecore_core.ones._domain_planner import DomainPlanner


def _mock_model(response_dict: dict) -> MagicMock:
    mock_response = MagicMock()
    mock_response.text = json.dumps(response_dict, ensure_ascii=False)
    mock_model = MagicMock(return_value=mock_response)
    return mock_model


SAMPLE_BLUEPRINT_DICT = {
    "domain": "code",
    "tech_stack": {"frontend": "React", "storage": "localStorage"},
    "fragments": [
        {
            "fragment_id": "code-1",
            "title": "API layer",
            "description": "Build REST endpoints",
            "required_role": "backend_dev",
            "acceptance": "All endpoints tested",
            "files_touched": ["api/views.py"],
        },
    ],
    "integration": "Docker compose",
    "dependencies": [{"from": "code-1", "to": "code-2", "reason": "API before UI"}],
    "cross_domain_inputs": [],
    "cross_domain_outputs": ["website URL"],
}


def test_planner_generates_blueprint():
    model = _mock_model(SAMPLE_BLUEPRINT_DICT)
    planner = DomainPlanner(model=model)

    reqs = {"req-1": Requirement(tags=["api"], domains=["backend"], notes="Build API")}
    bp = planner.plan(
        domain="code",
        utterance="build a web app",
        requirements=reqs,
    )
    assert isinstance(bp, Blueprint)
    assert bp.domain == "code"
    assert len(bp.fragments) == 1
    assert bp.fragments[0].fragment_id == "code-1"
    assert bp.integration == "Docker compose"
    model.assert_called_once()


def test_planner_includes_feedback_on_resubmit():
    model = _mock_model(SAMPLE_BLUEPRINT_DICT)
    planner = DomainPlanner(model=model)

    reqs = {"req-1": Requirement(tags=[], domains=[], notes="API")}
    planner.plan(
        domain="code",
        utterance="app",
        requirements=reqs,
        feedback="add editing feature",
    )
    # Verify the prompt includes feedback
    call_args = model.call_args[0][0]  # first positional arg = messages
    user_msg = call_args[-1]["content"] if isinstance(call_args, list) else str(call_args)
    assert "add editing feature" in str(user_msg)


def test_planner_uses_domain_specific_prompt():
    model = _mock_model({
        "domain": "media",
        "fragments": [{"fragment_id": "media-1", "title": "article",
                       "description": "write", "required_role": "content_writer",
                       "acceptance": "1000 words", "word_count": 1000}],
        "integration": "editor merges",
        "dependencies": [],
        "cross_domain_inputs": [],
        "cross_domain_outputs": [],
    })
    planner = DomainPlanner(model=model)
    reqs = {"req-1": Requirement(tags=[], domains=[], notes="Write article")}
    bp = planner.plan(domain="media", utterance="write report", requirements=reqs)
    assert bp.domain == "media"
    # Media prompt should mention tone/audience
    prompt_text = str(model.call_args)
    assert "media" in prompt_text.lower() or "内容" in prompt_text
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/backend && python -m pytest tests/test_domain_planner.py -v`
Expected: FAIL — `ModuleNotFoundError`

- [ ] **Step 3: Implement DomainPlanner**

```python
# backend/src/hivecore_core/ones/_domain_planner.py
"""Domain Planner (中书): generates Blueprint per domain.

Each domain has its own prompt preset. The planner accepts optional
feedback from 门下 for resubmission after rejection.
"""
from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from .._logging import logger
from ._blueprint_types import Blueprint

if TYPE_CHECKING:
    from ..aa._types import Requirement

# -- Prompt presets per domain --
# Ported from validated prototype: /tmp/sansheng_probe/group_e.py

_CODE_PROMPT = """你是代码领域的规划师（中书）。只负责代码相关需求的方案规划。

规划要求：
1. 把下面这些代码需求拆成不重叠的工作片段（fragments），每片段一个工程师能独立完成
2. 每片段明确：产物、角色、验收标准、预计文件
3. 明确技术栈和整合策略

需求列表：
{req_list}

项目背景（完整用户需求，仅供参考上下文）：
{utterance}

可选角色：frontend_dev, backend_dev, fullstack_dev, ui_designer, qa_engineer, devops

输出严格 JSON（不要 markdown 围栏）：
{{
  "domain": "code",
  "tech_stack": {{}},
  "fragments": [
    {{
      "fragment_id": "code-1",
      "title": "...",
      "description": "...",
      "required_role": "...",
      "acceptance": "...",
      "files_touched": []
    }}
  ],
  "integration": "如何把 fragments 组装成可运行应用",
  "dependencies": [{{"from": "code-x", "to": "code-y", "reason": "..."}}],
  "cross_domain_inputs": ["列出需要从其他领域获取的输入"],
  "cross_domain_outputs": ["列出产出的、其他领域可能需要的东西"]
}}
"""

_MEDIA_PROMPT = """你是内容/媒体领域的规划师（中书）。只负责内容相关需求的方案规划。

规划要求：
1. 把下面这些内容需求拆成不重叠的工作片段（fragments），每片段可独立撰写
2. 每片段明确：字数、要点、角色、验收标准
3. 明确文风、目标读者、整合策略

需求列表：
{req_list}

项目背景（完整用户需求，仅供参考上下文）：
{utterance}

可选角色：content_writer, copywriter, researcher, fact_checker, editor

输出严格 JSON（不要 markdown 围栏）：
{{
  "domain": "media",
  "tone_and_style": "...",
  "target_audience": "...",
  "fragments": [
    {{
      "fragment_id": "media-1",
      "title": "...",
      "description": "...",
      "word_count": 500,
      "required_role": "...",
      "acceptance": "..."
    }}
  ],
  "integration": "如何把片段拼成成品",
  "dependencies": [],
  "cross_domain_inputs": [],
  "cross_domain_outputs": []
}}
"""

_DESIGN_PROMPT = """你是视觉设计领域的规划师（中书）。只负责设计相关需求的方案规划。

规划要求：
1. 把下面这些设计需求拆成不重叠的工作片段
2. 每片段明确：交付格式、风格要求、角色、验收标准
3. 明确品牌规范输出

需求列表：
{req_list}

项目背景（完整用户需求，仅供参考上下文）：
{utterance}

可选角色：graphic_designer, ui_designer, brand_strategist

输出严格 JSON（不要 markdown 围栏）：
{{
  "domain": "design",
  "style_direction": "...",
  "fragments": [
    {{
      "fragment_id": "design-1",
      "title": "...",
      "description": "...",
      "deliverable_format": "SVG/PNG/Figma/...",
      "required_role": "...",
      "acceptance": "..."
    }}
  ],
  "integration": "如何输出品牌规范供其他领域使用",
  "dependencies": [],
  "cross_domain_inputs": [],
  "cross_domain_outputs": []
}}
"""

_DATA_PROMPT = """你是数据分析领域的规划师（中书）。只负责数据分析相关需求。

需求列表：
{req_list}

项目背景：
{utterance}

可选角色：data_analyst, researcher

输出严格 JSON（不要 markdown 围栏）：
{{
  "domain": "data",
  "fragments": [
    {{
      "fragment_id": "data-1",
      "title": "...",
      "description": "...",
      "required_role": "...",
      "acceptance": "..."
    }}
  ],
  "integration": "...",
  "dependencies": [],
  "cross_domain_inputs": [],
  "cross_domain_outputs": []
}}
"""

_DOMAIN_PROMPTS: dict[str, str] = {
    "code": _CODE_PROMPT,
    "media": _MEDIA_PROMPT,
    "design": _DESIGN_PROMPT,
    "data": _DATA_PROMPT,
}


def _extract_json(text: str) -> dict | None:
    """Extract first JSON object from model output."""
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    payload = m.group(1) if m else text
    start = payload.find("{")
    end = payload.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(payload[start : end + 1])
    except json.JSONDecodeError:
        return None


class DomainPlanner:
    """中书: generates a Blueprint for a specific domain."""

    def __init__(self, model: Any = None) -> None:
        self._model = model

    def plan(
        self,
        domain: str,
        utterance: str,
        requirements: dict[str, Requirement],
        feedback: str | None = None,
    ) -> Blueprint:
        """Generate a Blueprint for the given domain and requirements.

        Args:
            domain (`str`):
                One of code/media/design/data.
            utterance (`str`):
                Original user request for context.
            requirements (`dict[str, Requirement]`):
                Requirements assigned to this domain.
            feedback (`str | None`):
                Rejection feedback from 门下 for resubmission.

        Returns:
            `Blueprint`:
                Structured plan.
        """
        template = _DOMAIN_PROMPTS.get(domain, _DOMAIN_PROMPTS["code"])
        req_list = "\n".join(
            f"- {rid}: {req.notes or '(no description)'}"
            for rid, req in requirements.items()
        )
        prompt = template.format(req_list=req_list, utterance=utterance)

        if feedback:
            prompt += f"\n\n## 门下省的封驳意见（请改进）\n{feedback}\n"

        messages = [{"role": "user", "content": prompt}]
        response = self._model(messages)
        text = response.text if hasattr(response, "text") else str(response)

        parsed = _extract_json(text)
        if parsed is None:
            logger.warning("[Planner/%s] Failed to parse blueprint JSON", domain)
            return Blueprint(domain=domain, fragments=[], integration="")

        bp = Blueprint.from_dict(parsed)
        bp.domain = domain
        for frag in bp.fragments:
            frag.domain = domain

        logger.info(
            "[Planner/%s] Generated %d fragments",
            domain,
            len(bp.fragments),
        )
        return bp
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd /Users/prayer/yiju/backend && python -m pytest tests/test_domain_planner.py -v`
Expected: all 3 tests PASS

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/backend
git add src/hivecore_core/ones/_domain_planner.py tests/test_domain_planner.py
git commit -m "feat(ones): add DomainPlanner (中书) with per-domain prompt presets"
```

---

## Task 5: Domain Reviewer (门下)

**Files:**
- Create: `backend/src/hivecore_core/ones/_domain_reviewer.py`
- Test: `backend/tests/test_domain_reviewer.py`

- [ ] **Step 1: Write the failing test**

```python
# backend/tests/test_domain_reviewer.py
"""Domain Reviewer (门下) unit tests."""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from hivecore_core.aa._types import Requirement
from hivecore_core.ones._blueprint_types import Blueprint, Fragment, ReviewResult
from hivecore_core.ones._domain_reviewer import DomainReviewer


def _mock_model(review_dict: dict) -> MagicMock:
    mock_response = MagicMock()
    mock_response.text = json.dumps(review_dict, ensure_ascii=False)
    return MagicMock(return_value=mock_response)


APPROVED_REVIEW = {
    "approved": True,
    "checks": {
        "completeness": {"status": "pass", "note": "ok"},
        "role_fit": {"status": "pass", "note": "ok"},
    },
    "feedback_to_zhongshu": None,
}

REJECTED_REVIEW = {
    "approved": False,
    "checks": {
        "completeness": {"status": "fail", "note": "missing feature X"},
        "role_fit": {"status": "pass", "note": "ok"},
    },
    "feedback_to_zhongshu": "Add feature X",
}


def _sample_blueprint() -> Blueprint:
    return Blueprint(
        domain="code",
        fragments=[Fragment(
            fragment_id="code-1", title="API", description="build",
            required_role="backend_dev", acceptance="tests pass",
        )],
        integration="git merge",
    )


def test_reviewer_approves():
    model = _mock_model(APPROVED_REVIEW)
    reviewer = DomainReviewer(model=model)
    reqs = {"r1": Requirement(tags=[], domains=[], notes="API")}
    result = reviewer.review(
        domain="code", utterance="app", requirements=reqs,
        blueprint=_sample_blueprint(),
    )
    assert isinstance(result, ReviewResult)
    assert result.approved


def test_reviewer_rejects():
    model = _mock_model(REJECTED_REVIEW)
    reviewer = DomainReviewer(model=model)
    reqs = {"r1": Requirement(tags=[], domains=[], notes="API")}
    result = reviewer.review(
        domain="code", utterance="app", requirements=reqs,
        blueprint=_sample_blueprint(),
    )
    assert not result.approved
    assert result.feedback == "Add feature X"


def test_reviewer_v2_includes_round_context():
    model = _mock_model(APPROVED_REVIEW)
    reviewer = DomainReviewer(model=model)
    reqs = {"r1": Requirement(tags=[], domains=[], notes="API")}
    result = reviewer.review(
        domain="code", utterance="app", requirements=reqs,
        blueprint=_sample_blueprint(),
        v1_feedback="Add feature X",
    )
    # Verify round-2 context is in the prompt
    prompt_text = str(model.call_args)
    assert "第 2 轮" in prompt_text or "修订稿" in prompt_text
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/backend && python -m pytest tests/test_domain_reviewer.py -v`
Expected: FAIL — `ModuleNotFoundError`

- [ ] **Step 3: Implement DomainReviewer**

```python
# backend/src/hivecore_core/ones/_domain_reviewer.py
"""Domain Reviewer (门下): independent blueprint audit per domain.

Supports round-aware escalation: v1 uses strict fail threshold,
v2 downgrades non-critical issues to warnings.
"""
from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from .._logging import logger
from ._blueprint_types import Blueprint, ReviewResult, ReviewCheck

if TYPE_CHECKING:
    from ..aa._types import Requirement

_DOMAIN_LABELS = {
    "code": "代码",
    "media": "内容/媒体",
    "design": "视觉设计",
    "data": "数据分析",
}

_REVIEW_PROMPT = """你是{domain_label}领域的门下省——方案审议官。只审查本领域的方案。

审查维度：
1. **完整性**：fragments 覆盖了分配给本领域的所有需求吗？
2. **不重叠**：fragments 之间有没有职责重叠？
3. **粒度**：合理吗？
4. **整合策略**：明确吗？
5. **验收标准**：可执行吗？
6. **角色合理性**：required_role 适合本领域吗？
7. **跨域接口**：cross_domain_inputs/outputs 是否合理标注？

对每项评 pass/fail/warn。**有任何 fail 就封驳**。

本领域需求：
{req_list}

用户完整需求（仅供上下文）：
{utterance}

中书方案：
{blueprint}

输出严格 JSON：
{{
  "approved": true|false,
  "checks": {{
    "completeness": {{"status": "pass|fail|warn", "note": "..."}},
    "non_overlapping": {{"status": "pass|fail|warn", "note": "..."}},
    "granularity": {{"status": "pass|fail|warn", "note": "..."}},
    "integration_clear": {{"status": "pass|fail|warn", "note": "..."}},
    "executable_acceptance": {{"status": "pass|fail|warn", "note": "..."}},
    "role_fit": {{"status": "pass|fail|warn", "note": "..."}},
    "cross_domain_interface": {{"status": "pass|fail|warn", "note": "..."}}
  }},
  "feedback_to_zhongshu": "封驳理由或 null"
}}
"""

_V2_EXTRA = """
## ⚠️ 第 2 轮审查（修订稿）

你在第 1 轮封驳了以下问题：
{v1_feedback}

中书已按你的意见修改。本轮审查规则不同于第 1 轮：
- 只有「交付物完全无法使用」级别的缺陷才能 fail
- 已修复的问题标记为 pass
- 新发现的改进空间一律降为 warn，不得 fail
- 你的职责是"确认修复到位 + 标记遗留 warning"，不是从零重审
"""


def _extract_json(text: str) -> dict | None:
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    payload = m.group(1) if m else text
    start = payload.find("{")
    end = payload.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(payload[start : end + 1])
    except json.JSONDecodeError:
        return None


class DomainReviewer:
    """门下: audits a Blueprint for a specific domain."""

    def __init__(self, model: Any = None) -> None:
        self._model = model

    def review(
        self,
        domain: str,
        utterance: str,
        requirements: dict[str, Requirement],
        blueprint: Blueprint,
        v1_feedback: str | None = None,
    ) -> ReviewResult:
        """Review a blueprint and return pass/fail verdict.

        Args:
            domain (`str`):
                Domain being reviewed.
            utterance (`str`):
                Original user request.
            requirements (`dict[str, Requirement]`):
                Requirements for this domain.
            blueprint (`Blueprint`):
                Plan to review.
            v1_feedback (`str | None`):
                If set, this is a v2 review with round-aware leniency.

        Returns:
            `ReviewResult`:
                Audit result with per-check status.
        """
        domain_label = _DOMAIN_LABELS.get(domain, domain)
        req_list = "\n".join(
            f"- {rid}: {req.notes or ''}"
            for rid, req in requirements.items()
        )
        bp_json = json.dumps(
            blueprint.extra | {
                "domain": blueprint.domain,
                "fragments": [
                    {
                        "fragment_id": f.fragment_id,
                        "title": f.title,
                        "description": f.description,
                        "required_role": f.required_role,
                        "acceptance": f.acceptance,
                    }
                    for f in blueprint.fragments
                ],
                "integration": blueprint.integration,
                "cross_domain_inputs": blueprint.cross_domain_inputs,
                "cross_domain_outputs": blueprint.cross_domain_outputs,
            },
            ensure_ascii=False,
            indent=2,
        )

        prompt = _REVIEW_PROMPT.format(
            domain_label=domain_label,
            req_list=req_list,
            utterance=utterance,
            blueprint=bp_json,
        )
        if v1_feedback:
            prompt += _V2_EXTRA.format(v1_feedback=v1_feedback)

        messages = [{"role": "user", "content": prompt}]
        response = self._model(messages)
        text = response.text if hasattr(response, "text") else str(response)

        parsed = _extract_json(text)
        if parsed is None:
            logger.warning("[Reviewer/%s] Failed to parse review JSON, defaulting approved", domain)
            return ReviewResult(approved=True, checks={}, feedback=None)

        result = ReviewResult.from_dict(parsed)
        logger.info(
            "[Reviewer/%s] approved=%s, fails=%d",
            domain,
            result.approved,
            sum(1 for c in result.checks.values() if c.status == "fail"),
        )
        return result
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd /Users/prayer/yiju/backend && python -m pytest tests/test_domain_reviewer.py -v`
Expected: all 3 tests PASS

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/backend
git add src/hivecore_core/ones/_domain_reviewer.py tests/test_domain_reviewer.py
git commit -m "feat(ones): add DomainReviewer (门下) with round-aware escalation"
```

---

## Task 6: Domain Dispatcher (尚书)

**Files:**
- Create: `backend/src/hivecore_core/ones/_domain_dispatcher.py`
- Test: `backend/tests/test_domain_dispatcher.py`

- [ ] **Step 1: Write the failing test**

```python
# backend/tests/test_domain_dispatcher.py
"""Domain Dispatcher (尚书) unit tests."""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from hivecore_core.ones._blueprint_types import Blueprint, Fragment, DomainDispatch
from hivecore_core.ones._domain_dispatcher import DomainDispatcher


def _mock_model(dispatch_dict: dict) -> MagicMock:
    mock_response = MagicMock()
    mock_response.text = json.dumps(dispatch_dict, ensure_ascii=False)
    return MagicMock(return_value=mock_response)


SAMPLE_DISPATCH = {
    "assignments": [
        {"fragment_id": "code-1", "agent_id": "frontend-react", "role": "frontend_dev", "notes": ""},
    ],
    "integrator": {"agent_id": "fullstack-nextjs", "reason": "oversees merge"},
    "dag_edges": [{"from": "code-1", "to": "code-2"}],
}

SAMPLE_AGENTS = [
    {"agent_id": "frontend-react", "name": "React Dev", "tags": ["react"], "domains": ["frontend"]},
    {"agent_id": "fullstack-nextjs", "name": "Next.js", "tags": ["nextjs"], "domains": ["fullstack"]},
]


def _sample_blueprint() -> Blueprint:
    return Blueprint(
        domain="code",
        fragments=[Fragment(
            fragment_id="code-1", title="UI", description="build",
            required_role="frontend_dev", acceptance="renders",
        )],
        integration="git",
    )


def test_dispatcher_assigns_agents():
    model = _mock_model(SAMPLE_DISPATCH)
    dispatcher = DomainDispatcher(model=model)
    result = dispatcher.dispatch(
        domain="code",
        blueprint=_sample_blueprint(),
        agent_pool=SAMPLE_AGENTS,
    )
    assert isinstance(result, DomainDispatch)
    assert result.domain == "code"
    assert len(result.assignments) == 1
    assert result.assignments[0].agent_id == "frontend-react"
    assert result.integrator_agent_id == "fullstack-nextjs"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/backend && python -m pytest tests/test_domain_dispatcher.py -v`
Expected: FAIL — `ModuleNotFoundError`

- [ ] **Step 3: Implement DomainDispatcher**

```python
# backend/src/hivecore_core/ones/_domain_dispatcher.py
"""Domain Dispatcher (尚书): assigns agents from domain pool.

Each domain has its own worker sub-pool. The dispatcher matches
fragment.required_role to available agents.
"""
from __future__ import annotations

import json
import re
from typing import Any

from .._logging import logger
from ._blueprint_types import Blueprint, DomainDispatch

_DOMAIN_LABELS = {
    "code": "代码",
    "media": "内容/媒体",
    "design": "视觉设计",
    "data": "数据分析",
}

_DISPATCH_PROMPT = """你是{domain_label}领域的尚书——调度官。从员工池里为本领域的 fragments 选 agent。

方案：
{blueprint}

本领域可用员工：
{agent_list}

规则：
1. 每个 fragment 分配一个 agent，role 和 required_role 匹配
2. 没有完美匹配就选最接近的，在 notes 里说明
3. 一个 agent 可被分到多个 fragments
4. 必须指定一个 integrator 负责最终组装

输出严格 JSON：
{{
  "assignments": [
    {{"fragment_id": "...", "agent_id": "...", "role": "...", "notes": "..."}}
  ],
  "integrator": {{"agent_id": "...", "reason": "..."}},
  "dag_edges": [{{"from": "...", "to": "..."}}]
}}
"""


def _extract_json(text: str) -> dict | None:
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    payload = m.group(1) if m else text
    start = payload.find("{")
    end = payload.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(payload[start : end + 1])
    except json.JSONDecodeError:
        return None


class DomainDispatcher:
    """尚书: assigns agents to fragments within a domain."""

    def __init__(self, model: Any = None) -> None:
        self._model = model

    def dispatch(
        self,
        domain: str,
        blueprint: Blueprint,
        agent_pool: list[dict[str, Any]],
    ) -> DomainDispatch:
        """Assign agents from pool to blueprint fragments.

        Args:
            domain (`str`):
                Domain being dispatched.
            blueprint (`Blueprint`):
                Approved plan.
            agent_pool (`list[dict]`):
                Available agents for this domain, each with
                agent_id, name, tags, domains keys.

        Returns:
            `DomainDispatch`:
                Agent assignments and DAG edges.
        """
        domain_label = _DOMAIN_LABELS.get(domain, domain)
        bp_json = json.dumps(
            {
                "domain": blueprint.domain,
                "fragments": [
                    {
                        "fragment_id": f.fragment_id,
                        "title": f.title,
                        "description": f.description,
                        "required_role": f.required_role,
                        "acceptance": f.acceptance,
                    }
                    for f in blueprint.fragments
                ],
                "integration": blueprint.integration,
            },
            ensure_ascii=False,
            indent=2,
        )
        agent_list = "\n".join(
            f"- {a['agent_id']}: {a.get('name', '')} "
            f"(tags: {', '.join(a.get('tags', []))}, "
            f"domains: {', '.join(a.get('domains', []))})"
            for a in agent_pool
        )
        if not agent_list:
            agent_list = "(empty pool)"

        prompt = _DISPATCH_PROMPT.format(
            domain_label=domain_label,
            blueprint=bp_json,
            agent_list=agent_list,
        )
        messages = [{"role": "user", "content": prompt}]
        response = self._model(messages)
        text = response.text if hasattr(response, "text") else str(response)

        parsed = _extract_json(text)
        if parsed is None:
            logger.warning("[Dispatcher/%s] Failed to parse dispatch JSON", domain)
            return DomainDispatch(domain=domain, assignments=[], integrator_agent_id="")

        result = DomainDispatch.from_dict(parsed, domain)
        logger.info(
            "[Dispatcher/%s] Assigned %d fragments, integrator=%s",
            domain,
            len(result.assignments),
            result.integrator_agent_id,
        )
        return result
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd /Users/prayer/yiju/backend && python -m pytest tests/test_domain_dispatcher.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/backend
git add src/hivecore_core/ones/_domain_dispatcher.py tests/test_domain_dispatcher.py
git commit -m "feat(ones): add DomainDispatcher (尚书) for domain-scoped agent assignment"
```

---

## Task 7: Cross-Domain Coordinator

**Files:**
- Create: `backend/src/hivecore_core/ones/_cross_domain.py`
- Test: `backend/tests/test_cross_domain.py`

- [ ] **Step 1: Write the failing test**

```python
# backend/tests/test_cross_domain.py
"""Cross-domain coordinator unit tests."""
from __future__ import annotations

import pytest

from hivecore_core.ones._blueprint_types import Blueprint, Fragment, CrossDomainEdge
from hivecore_core.ones._cross_domain import CrossDomainCoordinator


def test_detects_design_to_code_dependency():
    design_bp = Blueprint(
        domain="design",
        fragments=[Fragment("d-1", "logo", "make logo", "designer", "SVG delivered")],
        integration="export",
        cross_domain_outputs=["品牌规范文档（色值、字体、logo 使用规范）"],
    )
    code_bp = Blueprint(
        domain="code",
        fragments=[Fragment("c-1", "frontend", "build", "dev", "runs")],
        integration="git",
        cross_domain_inputs=["品牌色值（来自 design）"],
    )
    coord = CrossDomainCoordinator()
    edges = coord.resolve({"design": design_bp, "code": code_bp})
    assert len(edges) >= 1
    assert any(e.from_domain == "design" and e.to_domain == "code" for e in edges)


def test_no_edges_for_single_domain():
    bp = Blueprint(
        domain="code",
        fragments=[Fragment("c-1", "api", "build", "dev", "ok")],
        integration="git",
    )
    coord = CrossDomainCoordinator()
    edges = coord.resolve({"code": bp})
    assert edges == []


def test_no_self_edges():
    bp = Blueprint(
        domain="code",
        fragments=[Fragment("c-1", "api", "build", "dev", "ok")],
        integration="git",
        cross_domain_inputs=["something from code"],
        cross_domain_outputs=["something from code"],
    )
    coord = CrossDomainCoordinator()
    edges = coord.resolve({"code": bp})
    assert all(e.from_domain != e.to_domain for e in edges)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/backend && python -m pytest tests/test_cross_domain.py -v`
Expected: FAIL — `ModuleNotFoundError`

- [ ] **Step 3: Implement CrossDomainCoordinator**

```python
# backend/src/hivecore_core/ones/_cross_domain.py
"""Cross-domain coordinator: detects dependencies between domains.

Uses keyword matching on cross_domain_inputs/outputs declared by
each domain's Blueprint. No LLM needed — pure rule-based.
"""
from __future__ import annotations

from .._logging import logger
from ._blueprint_types import Blueprint, CrossDomainEdge

_KEYWORDS = frozenset((
    "logo", "品牌", "色值", "配色", "字体", "brand",
    "截图", "screenshot", "url", "网站",
    "数据", "data", "表格", "chart",
    "规范", "guideline", "style",
    "素材", "图片", "image", "asset",
))


class CrossDomainCoordinator:
    """Resolve cross-domain dependency edges from Blueprint declarations."""

    def resolve(
        self,
        blueprints: dict[str, Blueprint],
    ) -> list[CrossDomainEdge]:
        """Match cross_domain_inputs with cross_domain_outputs.

        Args:
            blueprints (`dict[str, Blueprint]`):
                Domain → approved Blueprint.

        Returns:
            `list[CrossDomainEdge]`:
                Dependency edges between domains.
        """
        if len(blueprints) < 2:
            return []

        # Collect all outputs: (domain, description)
        outputs: list[tuple[str, str]] = []
        for domain, bp in blueprints.items():
            for desc in bp.cross_domain_outputs:
                outputs.append((domain, desc))

        edges: list[CrossDomainEdge] = []
        seen: set[tuple[str, str]] = set()

        for domain, bp in blueprints.items():
            for inp_desc in bp.cross_domain_inputs:
                for out_domain, out_desc in outputs:
                    if out_domain == domain:
                        continue
                    if self._matches(inp_desc, out_desc):
                        key = (out_domain, domain)
                        if key not in seen:
                            seen.add(key)
                            edges.append(CrossDomainEdge(
                                from_domain=out_domain,
                                to_domain=domain,
                                output_description=out_desc,
                                input_description=inp_desc,
                            ))

        logger.info(
            "[CrossDomain] Resolved %d edges across %d domains",
            len(edges),
            len(blueprints),
        )
        return edges

    @staticmethod
    def _matches(input_desc: str, output_desc: str) -> bool:
        """Check if an input matches an output via shared keywords."""
        combined = input_desc + output_desc
        matching_keywords = sum(1 for kw in _KEYWORDS if kw in combined)
        if matching_keywords >= 1:
            # Additionally check some character overlap
            input_chars = set(input_desc)
            output_chars = set(output_desc)
            overlap = len(input_chars & output_chars)
            return overlap > 4
        return False
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd /Users/prayer/yiju/backend && python -m pytest tests/test_cross_domain.py -v`
Expected: all 3 tests PASS

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/backend
git add src/hivecore_core/ones/_cross_domain.py tests/test_cross_domain.py
git commit -m "feat(ones): add CrossDomainCoordinator for inter-domain dependency detection"
```

---

## Task 8: SanshengOrchestrator (顶层编排)

**Files:**
- Create: `backend/src/hivecore_core/ones/_sansheng.py`
- Test: `backend/tests/test_sansheng_orchestrator.py`

- [ ] **Step 1: Write the failing test**

```python
# backend/tests/test_sansheng_orchestrator.py
"""SanshengOrchestrator integration test (mocked LLM)."""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from hivecore_core.aa._types import Requirement
from hivecore_core.ones._sansheng import SanshengOrchestrator, SanshengResult


def _make_mock_model(responses: list[dict]) -> MagicMock:
    """Return a model mock that yields responses in sequence."""
    side_effects = []
    for r in responses:
        mock_resp = MagicMock()
        mock_resp.text = json.dumps(r, ensure_ascii=False)
        side_effects.append(mock_resp)
    mock = MagicMock(side_effect=side_effects)
    return mock


def test_single_domain_code_flow():
    """All-code project: router skips LLM, one 三省 cycle."""
    model = _make_mock_model([
        # Planner response
        {
            "domain": "code",
            "fragments": [{"fragment_id": "code-1", "title": "API",
                           "description": "REST", "required_role": "backend_dev",
                           "acceptance": "200 OK"}],
            "integration": "docker", "dependencies": [],
            "cross_domain_inputs": [], "cross_domain_outputs": [],
        },
        # Reviewer response (approved)
        {"approved": True, "checks": {"completeness": {"status": "pass", "note": "ok"}},
         "feedback_to_zhongshu": None},
        # Dispatcher response
        {"assignments": [{"fragment_id": "code-1", "agent_id": "backend-django",
                          "role": "backend_dev", "notes": ""}],
         "integrator": {"agent_id": "backend-django", "reason": "solo"},
         "dag_edges": []},
    ])

    agent_pool = [
        {"agent_id": "backend-django", "name": "Django", "tags": ["django"], "domains": ["backend"]},
    ]

    orch = SanshengOrchestrator(model=model, agent_pool=agent_pool)
    reqs = {
        "r1": Requirement(tags=["api"], domains=["backend"], notes="Build REST API"),
    }
    result = orch.plan(utterance="build api", requirements=reqs)

    assert isinstance(result, SanshengResult)
    assert len(result.domain_blueprints) == 1
    assert "code" in result.domain_blueprints
    assert len(result.domain_dispatches) == 1
    assert result.cross_domain_edges == []


def test_mixed_domain_flow():
    """Mixed project: router uses LLM, multiple 三省 cycles."""
    model = _make_mock_model([
        # Router response
        [{"id": "r1", "domain": "code"}, {"id": "r2", "domain": "design"}],
        # Code Planner
        {"domain": "code", "fragments": [{"fragment_id": "c-1", "title": "web",
         "description": "site", "required_role": "frontend_dev", "acceptance": "runs"}],
         "integration": "git", "dependencies": [],
         "cross_domain_inputs": ["brand color"], "cross_domain_outputs": []},
        # Code Reviewer (approved)
        {"approved": True, "checks": {}, "feedback_to_zhongshu": None},
        # Code Dispatcher
        {"assignments": [{"fragment_id": "c-1", "agent_id": "frontend-react",
                          "role": "dev", "notes": ""}],
         "integrator": {"agent_id": "frontend-react"}, "dag_edges": []},
        # Design Planner
        {"domain": "design", "fragments": [{"fragment_id": "d-1", "title": "logo",
         "description": "brand", "required_role": "graphic_designer", "acceptance": "SVG"}],
         "integration": "export", "dependencies": [],
         "cross_domain_inputs": [], "cross_domain_outputs": ["品牌规范（色值）"]},
        # Design Reviewer (approved)
        {"approved": True, "checks": {}, "feedback_to_zhongshu": None},
        # Design Dispatcher
        {"assignments": [{"fragment_id": "d-1", "agent_id": "graphic-designer",
                          "role": "designer", "notes": ""}],
         "integrator": {"agent_id": "graphic-designer"}, "dag_edges": []},
    ])

    # Patch _make_mock_model returns list for router but dicts for others
    # We need the model to handle both cases. The mock side_effect handles it.
    # But router response is a list, not dict — need to adjust.
    # Actually _mock side_effect already handles this since the model just returns
    # the next item in the list regardless of type.

    agent_pool = [
        {"agent_id": "frontend-react", "tags": ["react"], "domains": ["frontend"]},
        {"agent_id": "graphic-designer", "tags": ["logo"], "domains": ["design"]},
    ]

    orch = SanshengOrchestrator(model=model, agent_pool=agent_pool)
    reqs = {
        "r1": Requirement(tags=[], domains=[], notes="Build website"),
        "r2": Requirement(tags=[], domains=[], notes="Design logo"),
    }
    result = orch.plan(utterance="platform with website and logo", requirements=reqs)

    assert len(result.domain_blueprints) == 2
    assert "code" in result.domain_blueprints
    assert "design" in result.domain_blueprints
    assert len(result.cross_domain_edges) >= 1
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/backend && python -m pytest tests/test_sansheng_orchestrator.py -v`
Expected: FAIL — `ModuleNotFoundError`

- [ ] **Step 3: Implement SanshengOrchestrator**

```python
# backend/src/hivecore_core/ones/_sansheng.py
"""SanshengOrchestrator: top-level requirement-level routing + independent 三省.

Flow:
1. DomainRouter tags each requirement
2. Group by domain
3. Per domain: Planner → Reviewer (max 2 rounds) → Dispatcher
4. CrossDomainCoordinator resolves inter-domain edges
5. Return SanshengResult (convertible to TaskGraph)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .._logging import logger
from ._blueprint_types import (
    Blueprint,
    CrossDomainEdge,
    DomainDispatch,
    ReviewResult,
)
from ._cross_domain import CrossDomainCoordinator
from ._domain_dispatcher import DomainDispatcher
from ._domain_planner import DomainPlanner
from ._domain_reviewer import DomainReviewer
from ._domain_router import DomainRouter

if TYPE_CHECKING:
    from ..aa._types import Requirement

MAX_REVIEW_ROUNDS = 2

_CODE_POOL_DOMAINS = frozenset(("frontend", "backend", "fullstack", "qa", "devops"))
_MEDIA_POOL_DOMAINS = frozenset(("content", "data", "editorial"))
_DESIGN_POOL_DOMAINS = frozenset(("design", "brand"))
_DATA_POOL_DOMAINS = frozenset(("data", "analytics"))


@dataclass
class SanshengResult:
    """Output of the full 三省 orchestration."""

    domain_map: dict[str, str]
    domain_blueprints: dict[str, Blueprint]
    domain_reviews: dict[str, ReviewResult]
    domain_dispatches: dict[str, DomainDispatch]
    cross_domain_edges: list[CrossDomainEdge]


class SanshengOrchestrator:
    """Top-level orchestrator: routes requirements → runs 三省 per domain."""

    def __init__(
        self,
        model: Any = None,
        agent_pool: list[dict[str, Any]] | None = None,
    ) -> None:
        self._model = model
        self._agent_pool = agent_pool or []
        self._router = DomainRouter(model=model)
        self._planner = DomainPlanner(model=model)
        self._reviewer = DomainReviewer(model=model)
        self._dispatcher = DomainDispatcher(model=model)
        self._coordinator = CrossDomainCoordinator()

    def plan(
        self,
        utterance: str,
        requirements: dict[str, Requirement],
    ) -> SanshengResult:
        """Run the full 三省 flow.

        Args:
            utterance (`str`):
                Original user request.
            requirements (`dict[str, Requirement]`):
                All requirements (pre-split by upstream).

        Returns:
            `SanshengResult`:
                Complete plan with blueprints, reviews, dispatches,
                and cross-domain edges.
        """
        # Step 1: Tag domains
        domain_map = self._router.tag(utterance, requirements)
        for rid, domain in domain_map.items():
            if rid in requirements:
                requirements[rid].domain = domain

        # Step 2: Group by domain
        groups: dict[str, dict[str, Requirement]] = {}
        for rid, req in requirements.items():
            d = domain_map.get(rid, "code")
            groups.setdefault(d, {})[rid] = req

        logger.info(
            "[Sansheng] Grouped %d reqs into %d domains: %s",
            len(requirements),
            len(groups),
            {d: len(rs) for d, rs in groups.items()},
        )

        # Step 3: Per-domain 三省
        blueprints: dict[str, Blueprint] = {}
        reviews: dict[str, ReviewResult] = {}
        dispatches: dict[str, DomainDispatch] = {}

        for domain, domain_reqs in groups.items():
            bp, review, dispatch = self._run_domain_sansheng(
                domain, utterance, domain_reqs,
            )
            blueprints[domain] = bp
            reviews[domain] = review
            dispatches[domain] = dispatch

        # Step 4: Cross-domain coordination
        cross_edges = self._coordinator.resolve(blueprints)

        return SanshengResult(
            domain_map=domain_map,
            domain_blueprints=blueprints,
            domain_reviews=reviews,
            domain_dispatches=dispatches,
            cross_domain_edges=cross_edges,
        )

    def _run_domain_sansheng(
        self,
        domain: str,
        utterance: str,
        requirements: dict[str, Requirement],
    ) -> tuple[Blueprint, ReviewResult, DomainDispatch]:
        """Run Planner → Reviewer → Dispatcher for one domain."""
        logger.info("[Sansheng/%s] Starting 三省 for %d reqs", domain, len(requirements))

        # 中书 v1
        blueprint = self._planner.plan(domain, utterance, requirements)

        # 门下 loop
        review = ReviewResult(approved=True, checks={}, feedback=None)
        for round_num in range(MAX_REVIEW_ROUNDS):
            v1_feedback = review.feedback if round_num > 0 else None
            review = self._reviewer.review(
                domain, utterance, requirements, blueprint,
                v1_feedback=v1_feedback,
            )

            if review.approved:
                logger.info("[Sansheng/%s] Approved at round %d", domain, round_num + 1)
                break

            if round_num < MAX_REVIEW_ROUNDS - 1:
                # Resubmit to 中书
                logger.info(
                    "[Sansheng/%s] Rejected at round %d, resubmitting",
                    domain, round_num + 1,
                )
                blueprint = self._planner.plan(
                    domain, utterance, requirements,
                    feedback=review.feedback,
                )
            else:
                logger.warning(
                    "[Sansheng/%s] Still rejected after %d rounds, proceeding",
                    domain, MAX_REVIEW_ROUNDS,
                )

        # 尚书
        pool = self._get_domain_pool(domain)
        dispatch = self._dispatcher.dispatch(domain, blueprint, pool)

        return blueprint, review, dispatch

    def _get_domain_pool(self, domain: str) -> list[dict[str, Any]]:
        """Filter agent pool to agents relevant for this domain."""
        domain_hints = {
            "code": _CODE_POOL_DOMAINS,
            "media": _MEDIA_POOL_DOMAINS,
            "design": _DESIGN_POOL_DOMAINS,
            "data": _DATA_POOL_DOMAINS,
        }.get(domain, set())

        filtered = [
            a for a in self._agent_pool
            if any(d in domain_hints for d in a.get("domains", []))
        ]

        if not filtered:
            logger.warning(
                "[Sansheng/%s] No agents in domain pool, using full pool",
                domain,
            )
            return self._agent_pool

        return filtered
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd /Users/prayer/yiju/backend && python -m pytest tests/test_sansheng_orchestrator.py -v`
Expected: all 2 tests PASS

- [ ] **Step 5: Update `ones/__init__.py` exports**

Add to `backend/src/hivecore_core/ones/__init__.py`:

```python
from ._blueprint_types import Blueprint, Fragment, ReviewResult, DomainDispatch, CrossDomainEdge
from ._sansheng import SanshengOrchestrator, SanshengResult
```

- [ ] **Step 6: Commit**

```bash
cd /Users/prayer/yiju/backend
git add src/hivecore_core/ones/_sansheng.py tests/test_sansheng_orchestrator.py src/hivecore_core/ones/__init__.py
git commit -m "feat(ones): add SanshengOrchestrator — top-level requirement routing + 三省"
```

---

## Task 9: Integration with hivecore_runner.py

**Files:**
- Modify: `backend/execution/hivecore_runner.py`

- [ ] **Step 1: Read current `build_task_graph_from_requirement` flow**

Run: `grep -n "def build_task_graph_from_requirement\|plan_strategy\|task_graph_builder.build" /Users/prayer/yiju/backend/execution/hivecore_runner.py | head -10`

Locate the function and understand the exact call chain before modifying.

- [ ] **Step 2: Add feature-flagged 三省 path**

At the top of `hivecore_runner.py`, add import:

```python
import os

SANSHENG_ENABLED = os.environ.get("SANSHENG_ENABLED", "false").lower() == "true"
```

Inside `build_task_graph_from_requirement()`, **before** the existing `orchestrator.plan_strategy()` call, add a branch:

```python
        if SANSHENG_ENABLED:
            from hivecore_core.ones._sansheng import SanshengOrchestrator

            sansheng = SanshengOrchestrator(
                model=orchestrator.team_selector._get_model(),
                agent_pool=[
                    {
                        "agent_id": p.agent_id,
                        "name": p.name,
                        "tags": sorted(p.capabilities.tags),
                        "domains": sorted(p.capabilities.domains),
                    }
                    for p in orchestrator._candidates
                ],
            )
            sansheng_result = sansheng.plan(
                utterance=intent.utterance,
                requirements=intent.requirements,
            )
            # Convert SanshengResult → TaskGraph using existing builder
            all_assignments = {}
            all_edges = []
            for domain, dispatch in sansheng_result.domain_dispatches.items():
                for fa in dispatch.assignments:
                    all_assignments.setdefault(fa.fragment_id, []).append(fa.agent_id)
                all_edges.extend(dispatch.dag_edges)
            # Cross-domain edges: design must complete before code
            for edge in sansheng_result.cross_domain_edges:
                # Find first fragment of from_domain and last of to_domain
                from_bp = sansheng_result.domain_blueprints.get(edge.from_domain)
                to_bp = sansheng_result.domain_blueprints.get(edge.to_domain)
                if from_bp and to_bp and from_bp.fragments and to_bp.fragments:
                    all_edges.append(
                        (from_bp.fragments[-1].fragment_id,
                         to_bp.fragments[0].fragment_id)
                    )

            # Build TaskGraph from sansheng fragments
            from hivecore_core.ones.task_graph import TaskGraph, TaskNode
            task_graph = TaskGraph()
            for domain, bp in sansheng_result.domain_blueprints.items():
                for frag in bp.fragments:
                    req = Requirement(
                        tags=[],
                        domains=[domain],
                        notes=f"{frag.title}: {frag.description}\n\nAcceptance: {frag.acceptance}",
                        domain=domain,
                    )
                    node = TaskNode(
                        node_id=frag.fragment_id,
                        requirement=req,
                    )
                    node.assigned_agent_ids = all_assignments.get(frag.fragment_id, [])
                    task_graph.add_node(node)
            for from_id, to_id in all_edges:
                try:
                    task_graph.add_dependency(to_id, from_id)
                except (ValueError, KeyError):
                    pass
            logger.info(
                "[Runner] Sansheng produced %d nodes, %d edges",
                len(task_graph.nodes()),
                len(all_edges),
            )
            return task_graph
```

The existing `orchestrator.plan_strategy()` path remains as the `else` branch — zero disruption when `SANSHENG_ENABLED=false`.

- [ ] **Step 3: Smoke test (no real LLM needed)**

Run: `cd /Users/prayer/yiju/backend && python -c "from execution.hivecore_runner import SANSHENG_ENABLED; print('flag:', SANSHENG_ENABLED)"`
Expected: `flag: False`

- [ ] **Step 4: Commit**

```bash
cd /Users/prayer/yiju/backend
git add execution/hivecore_runner.py
git commit -m "feat(runner): add SANSHENG_ENABLED feature flag for 三省 orchestration path"
```

---

## Task 10: Integration Test with Real LLM

**Files:**
- Create: `backend/tests/test_sansheng_integration.py`

- [ ] **Step 1: Write integration test**

```python
# backend/tests/test_sansheng_integration.py
"""Integration test: real LLM calls via DashScope Anthropic endpoint.

Run: ACCEPTANCE_LLM_API_KEY=sk-... pytest tests/test_sansheng_integration.py -v -s
Skip if no API key.
"""
from __future__ import annotations

import json
import os

import pytest

# Skip entire module if no API key
pytestmark = pytest.mark.skipif(
    not os.environ.get("ACCEPTANCE_LLM_API_KEY"),
    reason="ACCEPTANCE_LLM_API_KEY not set",
)

from hivecore_core.aa._types import Requirement
from hivecore_core.ones._sansheng import SanshengOrchestrator


BASE_URL = "https://dashscope.aliyuncs.com/apps/anthropic"
API_KEY = os.environ.get("ACCEPTANCE_LLM_API_KEY", "")
MODEL = "qwen3.5-plus"


def _make_model():
    """Create an Anthropic-compatible model callable."""
    import anthropic

    client = anthropic.Anthropic(base_url=BASE_URL, api_key=API_KEY)

    def call(messages, **kwargs):
        resp = client.messages.create(
            model=MODEL,
            max_tokens=2048,
            thinking={"type": "disabled"},
            messages=messages,
        )

        class _Resp:
            text = "".join(b.text for b in resp.content if b.type == "text")

        return _Resp()

    return call


AGENT_POOL = [
    {"agent_id": "frontend-react", "name": "React Dev", "tags": ["react", "css"], "domains": ["frontend"]},
    {"agent_id": "backend-django", "name": "Django Dev", "tags": ["django", "api"], "domains": ["backend"]},
    {"agent_id": "copywriter", "name": "文案策划", "tags": ["copywriting"], "domains": ["content"]},
    {"agent_id": "graphic-designer", "name": "设计师", "tags": ["logo", "brand"], "domains": ["design"]},
    {"agent_id": "data-analyst", "name": "数据分析", "tags": ["pandas"], "domains": ["data"]},
]


def test_mixed_project():
    """Mixed project: code + media + design."""
    model = _make_model()
    orch = SanshengOrchestrator(model=model, agent_pool=AGENT_POOL)

    reqs = {
        "r1": Requirement(tags=[], domains=[], notes="宠物领养网站首页"),
        "r2": Requirement(tags=[], domains=[], notes="小红书宣传文案 3 条"),
        "r3": Requirement(tags=[], domains=[], notes="品牌 logo 设计"),
    }
    result = orch.plan(
        utterance="做一个宠物领养平台，需要网站、宣传文案和 logo",
        requirements=reqs,
    )

    # Domain routing
    assert result.domain_map["r1"] == "code"
    assert result.domain_map["r2"] == "media"
    assert result.domain_map["r3"] == "design"

    # All domains have blueprints
    assert "code" in result.domain_blueprints
    assert "media" in result.domain_blueprints
    assert "design" in result.domain_blueprints

    # All domains dispatched
    assert len(result.domain_dispatches) == 3

    # Cross-domain edges exist (design → code at minimum)
    assert len(result.cross_domain_edges) >= 1

    # Print for manual inspection
    print("\n=== Sansheng Integration Result ===")
    for domain, bp in result.domain_blueprints.items():
        print(f"\n[{domain}] {len(bp.fragments)} fragments:")
        for f in bp.fragments:
            print(f"  {f.fragment_id}: {f.title} → {f.required_role}")
    print(f"\nCross-domain edges: {len(result.cross_domain_edges)}")
    for e in result.cross_domain_edges:
        print(f"  {e.from_domain} → {e.to_domain}")


def test_pure_code_project():
    """Single-domain project: all code."""
    model = _make_model()
    orch = SanshengOrchestrator(model=model, agent_pool=AGENT_POOL)

    reqs = {
        "r1": Requirement(tags=["react"], domains=["frontend"], notes="Todo 列表页面"),
        "r2": Requirement(tags=["css"], domains=["frontend"], notes="暗色模式切换"),
    }
    result = orch.plan(
        utterance="做一个带暗色模式的 todo app",
        requirements=reqs,
    )

    assert all(d == "code" for d in result.domain_map.values())
    assert len(result.domain_blueprints) == 1
    assert "code" in result.domain_blueprints
    assert result.cross_domain_edges == []
```

- [ ] **Step 2: Run with API key**

Run: `cd /Users/prayer/yiju/backend && ACCEPTANCE_LLM_API_KEY=YOUR_LLM_API_KEY python -m pytest tests/test_sansheng_integration.py -v -s`
Expected: Both tests PASS (may take 60-120s due to LLM calls)

- [ ] **Step 3: Commit**

```bash
cd /Users/prayer/yiju/backend
git add tests/test_sansheng_integration.py
git commit -m "test(ones): add sansheng integration tests with real LLM"
```

---

## Self-Review Checklist

| Check | Status |
|---|---|
| Spec coverage: domain routing | ✅ Task 3 |
| Spec coverage: per-domain 中书 | ✅ Task 4 |
| Spec coverage: per-domain 门下 + round-aware | ✅ Task 5 |
| Spec coverage: per-domain 尚书 | ✅ Task 6 |
| Spec coverage: cross-domain coordinator | ✅ Task 7 |
| Spec coverage: top-level orchestrator | ✅ Task 8 |
| Spec coverage: integration with runner | ✅ Task 9 |
| Spec coverage: integration test | ✅ Task 10 |
| Placeholder scan | ✅ No TBD/TODO found |
| Type consistency: Blueprint.from_dict ↔ DomainPlanner output | ✅ Both use same JSON schema |
| Type consistency: ReviewResult.from_dict ↔ DomainReviewer output | ✅ Consistent |
| Type consistency: DomainDispatch.from_dict ↔ DomainDispatcher output | ✅ Consistent |
| Type consistency: SanshengResult fields ↔ Task 8 tests | ✅ Verified |
| Existing tests unbroken (feature flag defaults to false) | ✅ Task 9 uses env flag |
