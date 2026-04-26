# Hierarchical Management — Sub-plan 1: Foundation

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the data model, automatic domain splitting, and event bus — the foundation layer that all subsequent hierarchical management work depends on.

**Architecture:** New `Department` model links Project ↔ Requirements (M2M) ↔ TeamMembers. A `domain_splitter` module uses LLM to analyze requirements and group them into departments at execution time. An `event_bus` module provides HTTP-based publish/subscribe/claim for cross-department coordination. All three are independently testable with no frontend changes.

**Tech Stack:** Python 3, Django ORM, Anthropic SDK (via zhipu), asyncio, pytest

**Spec:** `docs/superpowers/specs/2026-04-13-hierarchical-management-design.md`

---

## File Structure

| File | Action | Responsibility |
|------|--------|---------------|
| `api/models.py` | Modify (lines 566-591) | Add Department model, extend TeamMember |
| `api/migrations/NNNN_add_department.py` | Create (auto) | DB migration |
| `orchestration/domain_splitter.py` | Create | LLM-based requirement → department grouping |
| `orchestration/event_bus.py` | Create | Cross-department event publish/subscribe/claim |
| `tests/test_department_model.py` | Create | Department model unit tests |
| `tests/test_domain_splitter.py` | Create | Domain splitter unit tests |
| `tests/test_event_bus.py` | Create | Event bus unit tests |

---

### Task 1: Department Data Model

**Files:**
- Modify: `api/models.py:566-591`
- Create: `tests/test_department_model.py`

- [ ] **Step 1: Write the failing test**

```python
# tests/test_department_model.py
"""Tests for Department model."""
import pytest
from django.test import TestCase


class DepartmentModelTest(TestCase):
    """Test Department model CRUD and relationships."""

    def test_create_department(self):
        from api.models import Department, Project
        project = Project.objects.create(name="test-project")
        dept = Department.objects.create(
            project=project,
            name="代码部",
            description="负责前后端开发",
        )
        assert dept.id is not None
        assert dept.name == "代码部"
        assert dept.project == project

    def test_department_requirements_m2m(self):
        from api.models import Department, Project, Conversation, Requirement
        project = Project.objects.create(name="test-project")
        conv = Conversation.objects.create()
        req1 = Requirement.objects.create(conversation=conv, content="实现登录功能")
        req2 = Requirement.objects.create(conversation=conv, content="开发商品页面")
        dept = Department.objects.create(project=project, name="代码部")
        dept.requirements.add(req1, req2)
        assert dept.requirements.count() == 2

    def test_requirement_in_multiple_departments(self):
        """Same requirement can belong to multiple departments (M2M)."""
        from api.models import Department, Project, Conversation, Requirement
        project = Project.objects.create(name="test-project")
        conv = Conversation.objects.create()
        req = Requirement.objects.create(conversation=conv, content="制作宣传视频并嵌入展示页")
        dept_code = Department.objects.create(project=project, name="代码部")
        dept_content = Department.objects.create(project=project, name="内容部")
        dept_code.requirements.add(req)
        dept_content.requirements.add(req)
        assert req.departments.count() == 2

    def test_team_member_department_fk(self):
        from api.models import Department, Project, TeamMember, Agent
        project = Project.objects.create(name="test-project")
        dept = Department.objects.create(project=project, name="代码部")
        agent = Agent.objects.create(name="test-agent")
        tm = TeamMember.objects.create(
            project=project, agent=agent, role="前端工程师",
            department=dept,
        )
        assert tm.department == dept
        assert dept.members.count() == 1

    def test_team_member_dept_manager_flag(self):
        from api.models import Department, Project, TeamMember, Agent
        project = Project.objects.create(name="test-project")
        dept = Department.objects.create(project=project, name="代码部")
        agent = Agent.objects.create(name="dept-mgr")
        tm = TeamMember.objects.create(
            project=project, agent=agent, role="部门经理",
            department=dept, is_dept_manager=True,
        )
        assert tm.is_dept_manager is True
        assert dept.members.filter(is_dept_manager=True).count() == 1

    def test_team_member_qa_flag(self):
        from api.models import Department, Project, TeamMember, Agent
        project = Project.objects.create(name="test-project")
        dept = Department.objects.create(project=project, name="代码部")
        agent = Agent.objects.create(name="qa-agent")
        tm = TeamMember.objects.create(
            project=project, agent=agent, role="QA",
            department=dept, is_qa=True,
        )
        assert tm.is_qa is True

    def test_department_cascade_delete(self):
        from api.models import Department, Project
        project = Project.objects.create(name="test-project")
        Department.objects.create(project=project, name="代码部")
        assert Department.objects.count() == 1
        project.delete()
        assert Department.objects.count() == 0
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd backend && python -m pytest tests/test_department_model.py -v`
Expected: FAIL — Department model does not exist.

- [ ] **Step 3: Add Department model and extend TeamMember**

In `api/models.py`, add the Department model BEFORE the TeamMember class (before line 566):

```python
class Department(models.Model):
    """Department within a project for hierarchical management.

    Groups requirements and team members by domain (e.g. code, content,
    data). A single requirement can belong to multiple departments
    (many-to-many) when it spans domains.
    """

    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="departments",
    )
    name = models.CharField(
        max_length=100,
        verbose_name="Department name",
        help_text="e.g. 代码部, 内容部, 数据部",
    )
    description = models.TextField(
        blank=True,
        default="",
        verbose_name="Department description",
    )
    requirements = models.ManyToManyField(
        "Requirement",
        blank=True,
        related_name="departments",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("project", "name")]

    def __str__(self) -> str:
        return f"{self.project_id}:{self.name}"
```

Then add three fields to the existing `TeamMember` model (after line 591 `joined_at`):

```python
    department = models.ForeignKey(
        "Department",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="members",
        verbose_name="Assigned department",
    )
    is_dept_manager = models.BooleanField(
        default=False,
        verbose_name="Is department manager",
    )
    is_qa = models.BooleanField(
        default=False,
        verbose_name="Is QA agent",
    )
```

- [ ] **Step 4: Generate migration**

Run: `cd backend && python manage.py makemigrations api -n add_department`
Expected: Migration file created.

- [ ] **Step 5: Run migration**

Run: `cd backend && python manage.py migrate`
Expected: Migration applied successfully.

- [ ] **Step 6: Run tests to verify they pass**

Run: `cd backend && python -m pytest tests/test_department_model.py -v`
Expected: All PASS.

- [ ] **Step 7: Commit**

```bash
git add api/models.py api/migrations/ tests/test_department_model.py
git commit -m "feat(models): add Department model with M2M requirements and TeamMember extensions"
```

---

### Task 2: Domain Splitter — Core Logic

**Files:**
- Create: `orchestration/domain_splitter.py`
- Create: `tests/test_domain_splitter.py`

- [ ] **Step 1: Write the failing test**

```python
# tests/test_domain_splitter.py
"""Tests for automatic domain splitting."""
import json
import pytest


def test_parse_split_result_valid():
    """Parse a well-formed LLM response into department groups."""
    from orchestration.domain_splitter import _parse_split_result

    raw = json.dumps({
        "departments": [
            {
                "name": "代码部",
                "description": "前后端开发",
                "requirement_ids": [1, 2, 3],
                "member_roles": ["前端工程师", "后端工程师"],
            },
            {
                "name": "内容部",
                "description": "视频和文案",
                "requirement_ids": [3, 4],
                "member_roles": ["视频剪辑师"],
            },
        ],
        "cross_domain_deps": [
            {
                "from_dept": "内容部",
                "to_dept": "代码部",
                "description": "视频需要后端 API 数据",
            }
        ],
    })
    result = _parse_split_result(raw)
    assert len(result["departments"]) == 2
    assert result["departments"][0]["name"] == "代码部"
    assert 3 in result["departments"][0]["requirement_ids"]
    assert 3 in result["departments"][1]["requirement_ids"]  # M2M
    assert len(result["cross_domain_deps"]) == 1


def test_parse_split_result_single_domain():
    """Single-domain project produces one department."""
    from orchestration.domain_splitter import _parse_split_result

    raw = json.dumps({
        "departments": [
            {
                "name": "代码部",
                "description": "全栈开发",
                "requirement_ids": [1, 2],
                "member_roles": ["前端工程师", "后端工程师"],
            },
        ],
        "cross_domain_deps": [],
    })
    result = _parse_split_result(raw)
    assert len(result["departments"]) == 1
    assert result["cross_domain_deps"] == []


def test_parse_split_result_malformed_json():
    """Gracefully handle malformed LLM output."""
    from orchestration.domain_splitter import _parse_split_result

    result = _parse_split_result("this is not json at all")
    assert result is None


def test_parse_split_result_json_in_markdown():
    """Extract JSON from markdown code block."""
    from orchestration.domain_splitter import _parse_split_result

    raw = '```json\n{"departments": [{"name": "代码部", "description": "dev", "requirement_ids": [1], "member_roles": ["dev"]}], "cross_domain_deps": []}\n```'
    result = _parse_split_result(raw)
    assert result is not None
    assert len(result["departments"]) == 1


def test_build_split_prompt():
    """Build the LLM prompt from requirements and team members."""
    from orchestration.domain_splitter import _build_split_prompt

    requirements = [
        {"id": 1, "content": "实现用户登录功能", "type": "requirement"},
        {"id": 2, "content": "制作产品宣传视频", "type": "requirement"},
    ]
    team_members = [
        {"role": "前端工程师", "name": "agent-1"},
        {"role": "视频剪辑师", "name": "agent-2"},
    ]
    prompt = _build_split_prompt(requirements, team_members)
    assert "实现用户登录功能" in prompt
    assert "视频剪辑师" in prompt
    assert "departments" in prompt  # instructs JSON output format


def test_assign_members_to_departments():
    """Match team members to departments by role."""
    from orchestration.domain_splitter import _assign_members_to_departments

    departments = [
        {"name": "代码部", "member_roles": ["前端工程师", "后端工程师"]},
        {"name": "内容部", "member_roles": ["视频剪辑师"]},
    ]
    team_members = [
        {"agent_id": "a1", "role": "前端工程师"},
        {"agent_id": "a2", "role": "后端工程师"},
        {"agent_id": "a3", "role": "视频剪辑师"},
    ]
    result = _assign_members_to_departments(departments, team_members)
    assert set(result["代码部"]) == {"a1", "a2"}
    assert set(result["内容部"]) == {"a3"}


def test_assign_members_unmatched_fallback():
    """Unmatched members go to the first department."""
    from orchestration.domain_splitter import _assign_members_to_departments

    departments = [
        {"name": "代码部", "member_roles": ["前端工程师"]},
    ]
    team_members = [
        {"agent_id": "a1", "role": "前端工程师"},
        {"agent_id": "a2", "role": "神秘角色"},  # no match
    ]
    result = _assign_members_to_departments(departments, team_members)
    assert "a1" in result["代码部"]
    assert "a2" in result["代码部"]  # fallback to first dept
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd backend && python -m pytest tests/test_domain_splitter.py -v`
Expected: FAIL — module does not exist.

- [ ] **Step 3: Implement domain_splitter.py**

```python
# orchestration/domain_splitter.py
# -*- coding: utf-8 -*-
"""Automatic domain splitting — groups requirements into departments.

Called at execution time to analyze requirements and team members,
producing a department structure for hierarchical management.
No frontend changes needed; this is backend-only.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)


def _build_split_prompt(
    requirements: list[dict],
    team_members: list[dict],
) -> str:
    """Build the LLM prompt for domain splitting.

    Args:
        requirements: List of ``{id, content, type}`` dicts.
        team_members: List of ``{role, name, agent_id}`` dicts.

    Returns:
        Prompt string for the LLM.
    """
    req_lines = "\n".join(
        f"  req-{r['id']}: [{r.get('type', 'requirement')}] {r['content']}"
        for r in requirements
    )
    member_lines = "\n".join(
        f"  {m.get('name', m.get('agent_id', '?'))}: {m.get('role', '?')}"
        for m in team_members
    )

    return f"""\
你是一个项目管理专家。请分析以下需求和团队成员，将它们分组为部门。

## 需求列表
{req_lines}

## 团队成员
{member_lines}

## 规则
1. 按工作领域分组（如代码开发、内容制作、数据分析等）
2. 一个需求可以属于多个部门（各负责其领域内的部分）
3. 每个团队成员只属于一个部门
4. 如果所有需求都属于同一个领域，只输出一个部门
5. 部门数量不超过 4 个

## 输出格式（纯 JSON）
{{
  "departments": [
    {{
      "name": "部门名称",
      "description": "部门职责描述",
      "requirement_ids": [需求 ID 列表],
      "member_roles": ["角色名称列表"]
    }}
  ],
  "cross_domain_deps": [
    {{
      "from_dept": "依赖方部门",
      "to_dept": "被依赖部门",
      "description": "依赖原因"
    }}
  ]
}}"""


def _parse_split_result(raw: str) -> dict[str, Any] | None:
    """Parse LLM output into structured department data.

    Handles JSON in markdown code blocks and bare JSON.

    Args:
        raw: Raw LLM response text.

    Returns:
        Parsed dict with ``departments`` and ``cross_domain_deps``,
        or ``None`` if parsing fails.
    """
    # Strip markdown code block if present
    text = raw.strip()
    md_match = re.search(r"```(?:json)?\s*\n?(.*?)```", text, re.DOTALL)
    if md_match:
        text = md_match.group(1).strip()

    # Try to find JSON object
    start = text.find("{")
    end = text.rfind("}") + 1
    if start < 0 or end <= start:
        logger.warning("domain_splitter: no JSON object in LLM output")
        return None

    try:
        data = json.loads(text[start:end])
    except json.JSONDecodeError as exc:
        logger.warning("domain_splitter: JSON parse error: %s", exc)
        return None

    if "departments" not in data or not isinstance(data["departments"], list):
        logger.warning("domain_splitter: missing 'departments' key")
        return None

    # Ensure cross_domain_deps exists
    if "cross_domain_deps" not in data:
        data["cross_domain_deps"] = []

    return data


def _assign_members_to_departments(
    departments: list[dict],
    team_members: list[dict],
) -> dict[str, set[str]]:
    """Match team members to departments by role name.

    Args:
        departments: List of ``{name, member_roles}`` dicts from LLM.
        team_members: List of ``{agent_id, role}`` dicts.

    Returns:
        Dict mapping department name → set of agent_ids.
    """
    result: dict[str, set[str]] = {d["name"]: set() for d in departments}
    assigned: set[str] = set()

    for tm in team_members:
        aid = tm.get("agent_id", "")
        role = tm.get("role", "")
        matched = False
        for dept in departments:
            dept_roles = dept.get("member_roles", [])
            if role in dept_roles or any(
                role in dr or dr in role for dr in dept_roles
            ):
                result[dept["name"]].add(aid)
                assigned.add(aid)
                matched = True
                break
        if not matched:
            # Fallback: assign to first department
            first_dept = departments[0]["name"]
            result[first_dept].add(aid)
            assigned.add(aid)
            logger.info(
                "domain_splitter: member %s (role=%s) unmatched, "
                "assigned to %s",
                aid, role, first_dept,
            )

    return result


async def split_into_departments(
    requirements: list[dict],
    team_members: list[dict],
    *,
    llm_client: Any,
    model: str,
) -> dict[str, Any]:
    """Run LLM-based domain splitting.

    Args:
        requirements: List of ``{id, content, type}`` requirement dicts.
        team_members: List of ``{agent_id, role, name}`` member dicts.
        llm_client: Anthropic-compatible async client.
        model: Model name (e.g. ``"GLM-4.7"``).

    Returns:
        Dict with keys:
        - ``departments``: List of department dicts with
          ``name``, ``description``, ``requirement_ids``,
          ``member_roles``, ``agent_ids``.
        - ``cross_domain_deps``: List of dependency dicts.

    Raises:
        ValueError: If LLM output cannot be parsed after retries.
    """
    prompt = _build_split_prompt(requirements, team_members)

    # Call LLM with retry
    for attempt in range(3):
        try:
            resp = await llm_client.messages.create(
                model=model,
                max_tokens=2000,
                system="你是项目管理专家，根据需求和团队成员进行部门划分。输出纯 JSON。",
                messages=[{"role": "user", "content": prompt}],
            )
            raw = resp.content[0].text
            result = _parse_split_result(raw)
            if result:
                # Attach member assignments
                assignments = _assign_members_to_departments(
                    result["departments"], team_members,
                )
                for dept in result["departments"]:
                    dept["agent_ids"] = list(
                        assignments.get(dept["name"], set())
                    )
                logger.info(
                    "domain_splitter: split into %d departments",
                    len(result["departments"]),
                )
                return result
        except Exception as exc:
            logger.warning(
                "domain_splitter: attempt %d failed: %s",
                attempt + 1, exc,
            )

    raise ValueError("domain_splitter: failed to split after 3 attempts")
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd backend && python -m pytest tests/test_domain_splitter.py -v`
Expected: All PASS (the sync helper tests don't need LLM).

- [ ] **Step 5: Commit**

```bash
git add orchestration/domain_splitter.py tests/test_domain_splitter.py
git commit -m "feat(domain-splitter): LLM-based requirement → department grouping"
```

---

### Task 3: Domain Splitter — DB Integration

**Files:**
- Modify: `orchestration/domain_splitter.py`
- Modify: `tests/test_domain_splitter.py`

- [ ] **Step 1: Write the failing test**

Add to `tests/test_domain_splitter.py`:

```python
from django.test import TestCase


class DomainSplitterDBTest(TestCase):
    """Test persisting split results to Department model."""

    def test_persist_departments_to_db(self):
        from api.models import Department, Project, Conversation, Requirement, TeamMember, Agent
        from orchestration.domain_splitter import persist_departments

        project = Project.objects.create(name="test-project")
        conv = Conversation.objects.create()
        project.main_conversation = conv
        project.save()

        req1 = Requirement.objects.create(conversation=conv, content="登录功能")
        req2 = Requirement.objects.create(conversation=conv, content="制作视频")

        agent1 = Agent.objects.create(name="frontend-dev")
        agent2 = Agent.objects.create(name="video-editor")
        tm1 = TeamMember.objects.create(project=project, agent=agent1, role="前端工程师")
        tm2 = TeamMember.objects.create(project=project, agent=agent2, role="视频剪辑师")

        split_result = {
            "departments": [
                {
                    "name": "代码部",
                    "description": "前后端开发",
                    "requirement_ids": [req1.id],
                    "member_roles": ["前端工程师"],
                    "agent_ids": [agent1.agent_no or str(agent1.id)],
                },
                {
                    "name": "内容部",
                    "description": "视频制作",
                    "requirement_ids": [req2.id],
                    "member_roles": ["视频剪辑师"],
                    "agent_ids": [agent2.agent_no or str(agent2.id)],
                },
            ],
            "cross_domain_deps": [],
        }

        persist_departments(project, split_result)

        assert Department.objects.filter(project=project).count() == 2
        code_dept = Department.objects.get(project=project, name="代码部")
        assert code_dept.requirements.count() == 1
        assert code_dept.members.count() == 1
        assert code_dept.members.first().role == "前端工程师"

    def test_persist_clears_existing_departments(self):
        """Re-running persist replaces old departments."""
        from api.models import Department, Project
        from orchestration.domain_splitter import persist_departments

        project = Project.objects.create(name="test-project")
        Department.objects.create(project=project, name="旧部门")

        split_result = {
            "departments": [
                {"name": "新部门", "description": "", "requirement_ids": [], "member_roles": [], "agent_ids": []},
            ],
            "cross_domain_deps": [],
        }
        persist_departments(project, split_result)

        assert Department.objects.filter(project=project).count() == 1
        assert Department.objects.filter(project=project).first().name == "新部门"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd backend && python -m pytest tests/test_domain_splitter.py::DomainSplitterDBTest -v`
Expected: FAIL — `persist_departments` not found.

- [ ] **Step 3: Implement persist_departments**

Add to `orchestration/domain_splitter.py`:

```python
def persist_departments(project: Any, split_result: dict) -> list:
    """Persist department split result to database.

    Clears any existing departments for the project, then creates
    new ones from the split result.

    Args:
        project: Django Project model instance.
        split_result: Dict from ``split_into_departments()`` with
            ``departments`` and ``cross_domain_deps``.

    Returns:
        List of created Department model instances.
    """
    from api.models import Department, TeamMember

    # Clear existing departments
    Department.objects.filter(project=project).delete()

    created = []
    for dept_data in split_result.get("departments", []):
        dept = Department.objects.create(
            project=project,
            name=dept_data["name"],
            description=dept_data.get("description", ""),
        )

        # Link requirements (M2M)
        req_ids = dept_data.get("requirement_ids", [])
        if req_ids:
            from api.models import Requirement
            reqs = Requirement.objects.filter(id__in=req_ids)
            dept.requirements.set(reqs)

        # Link team members by matching agent_id
        agent_ids = dept_data.get("agent_ids", [])
        if agent_ids:
            for tm in TeamMember.objects.filter(project=project):
                agent_no = tm.agent.agent_no or str(tm.agent.id)
                if agent_no in agent_ids or str(tm.agent.id) in agent_ids:
                    tm.department = dept
                    tm.save(update_fields=["department"])

        created.append(dept)
        logger.info(
            "persist_departments: created dept '%s' with %d reqs, %d members",
            dept.name, len(req_ids), len(agent_ids),
        )

    return created
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd backend && python -m pytest tests/test_domain_splitter.py -v`
Expected: All PASS.

- [ ] **Step 5: Commit**

```bash
git add orchestration/domain_splitter.py tests/test_domain_splitter.py
git commit -m "feat(domain-splitter): persist department structure to database"
```

---

### Task 4: Event Bus

**Files:**
- Create: `orchestration/event_bus.py`
- Create: `tests/test_event_bus.py`

- [ ] **Step 1: Write the failing test**

```python
# tests/test_event_bus.py
"""Tests for cross-department event bus."""
import asyncio
import pytest


def test_publish_and_get_events():
    """Publish events and retrieve them."""
    from orchestration.event_bus import EventBus

    bus = EventBus()
    bus.publish("dept-code", "dependency_ready", {"api": "/api/products"})
    bus.publish("dept-content", "help_needed", {"what": "需要产品数据"})

    events = bus.get_events()
    assert len(events) == 2
    assert events[0]["source"] == "dept-code"
    assert events[0]["event_type"] == "dependency_ready"


def test_get_events_for_target():
    """Filter events by target department."""
    from orchestration.event_bus import EventBus

    bus = EventBus()
    bus.publish("dept-code", "dependency_ready", {"api": "/products"}, target="dept-content")
    bus.publish("dept-code", "dept_complete", {})

    content_events = bus.get_events(target="dept-content")
    assert len(content_events) == 1
    assert content_events[0]["event_type"] == "dependency_ready"


def test_claim_requirement():
    """Department claims a requirement with scope."""
    from orchestration.event_bus import EventBus

    bus = EventBus()
    bus.claim("dept-code", "req-1", "前后端登录功能完整实现")
    bus.claim("dept-content", "req-3", "产品宣传视频的剪辑")
    bus.claim("dept-code", "req-3", "视频播放器组件开发")

    claims = bus.get_claims()
    assert len(claims) == 3
    # req-3 claimed by two departments
    req3_claims = [c for c in claims if c["req_id"] == "req-3"]
    assert len(req3_claims) == 2


def test_get_claims_by_dept():
    """Filter claims by department."""
    from orchestration.event_bus import EventBus

    bus = EventBus()
    bus.claim("dept-code", "req-1", "登录")
    bus.claim("dept-content", "req-2", "视频")

    code_claims = bus.get_claims(dept="dept-code")
    assert len(code_claims) == 1
    assert code_claims[0]["req_id"] == "req-1"


def test_unclaimed_requirements():
    """Find requirements that nobody claimed."""
    from orchestration.event_bus import EventBus

    bus = EventBus()
    all_req_ids = {"req-1", "req-2", "req-3"}
    bus.claim("dept-code", "req-1", "登录")

    unclaimed = bus.get_unclaimed(all_req_ids)
    assert unclaimed == {"req-2", "req-3"}


def test_publish_dept_complete():
    """Track department completion status."""
    from orchestration.event_bus import EventBus

    bus = EventBus()
    bus.publish("dept-code", "dept_complete", {"score": 0.95})
    bus.publish("dept-content", "dept_complete", {"score": 0.88})

    assert bus.all_departments_complete({"dept-code", "dept-content"}) is True
    assert bus.all_departments_complete({"dept-code", "dept-content", "dept-data"}) is False


def test_publish_fix_request():
    """Orchestrator publishes fix requests to specific departments."""
    from orchestration.event_bus import EventBus

    bus = EventBus()
    bus.publish(
        "orchestrator", "fix_request",
        {"issues": ["购物车数量不更新"]},
        target="dept-code",
    )

    code_events = bus.get_events(target="dept-code")
    assert len(code_events) == 1
    assert code_events[0]["event_type"] == "fix_request"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd backend && python -m pytest tests/test_event_bus.py -v`
Expected: FAIL — module does not exist.

- [ ] **Step 3: Implement event_bus.py**

```python
# orchestration/event_bus.py
# -*- coding: utf-8 -*-
"""Cross-department event bus for hierarchical management.

In-process implementation using lists. The Orchestrator holds
a single ``EventBus`` instance shared across the hierarchical
execution flow. Department managers interact with it via
manager MCP tools that call Orchestrator HTTP endpoints.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class _Event:
    """Internal event representation."""

    source: str
    event_type: str
    payload: dict[str, Any]
    target: str  # empty = broadcast
    timestamp: float


@dataclass
class _Claim:
    """Requirement claim by a department."""

    dept: str
    req_id: str
    scope: str
    timestamp: float


class EventBus:
    """In-process event bus for cross-department coordination.

    Thread-safe for use with asyncio (single-threaded concurrent).
    Not designed for multi-process; the Orchestrator is the sole
    owner.
    """

    def __init__(self) -> None:
        self._events: list[_Event] = []
        self._claims: list[_Claim] = []
        self._completed_depts: set[str] = set()

    # ── Publish / Subscribe ──────────────────────────────────

    def publish(
        self,
        source: str,
        event_type: str,
        payload: dict[str, Any],
        target: str = "",
    ) -> None:
        """Publish an event.

        Args:
            source: Source department or ``"orchestrator"``.
            event_type: Event type string (e.g.
                ``"dependency_ready"``, ``"dept_complete"``,
                ``"fix_request"``).
            payload: Arbitrary event data.
            target: Target department (empty = broadcast).
        """
        evt = _Event(
            source=source,
            event_type=event_type,
            payload=payload,
            target=target,
            timestamp=time.time(),
        )
        self._events.append(evt)

        if event_type == "dept_complete":
            self._completed_depts.add(source)

        logger.info(
            "EventBus: %s → %s [%s]",
            source, target or "*", event_type,
        )

    def get_events(
        self,
        *,
        target: str = "",
        since: float = 0,
    ) -> list[dict[str, Any]]:
        """Get events, optionally filtered by target and time.

        Args:
            target: If set, only events targeting this dept
                or broadcast events.
            since: Only events after this timestamp.

        Returns:
            List of event dicts.
        """
        result = []
        for evt in self._events:
            if evt.timestamp <= since:
                continue
            if target and evt.target and evt.target != target:
                continue
            result.append({
                "source": evt.source,
                "event_type": evt.event_type,
                "payload": evt.payload,
                "target": evt.target,
                "timestamp": evt.timestamp,
            })
        return result

    # ── Claims ───────────────────────────────────────────────

    def claim(self, dept: str, req_id: str, scope: str) -> None:
        """Claim a requirement (or part of it) for a department.

        Args:
            dept: Department identifier.
            req_id: Requirement ID.
            scope: Description of what this dept handles for the req.
        """
        self._claims.append(_Claim(
            dept=dept,
            req_id=req_id,
            scope=scope,
            timestamp=time.time(),
        ))
        logger.info("EventBus: %s claims %s (%s)", dept, req_id, scope)

    def get_claims(
        self,
        *,
        dept: str = "",
        req_id: str = "",
    ) -> list[dict[str, Any]]:
        """Get claims, optionally filtered.

        Args:
            dept: Filter by department.
            req_id: Filter by requirement ID.

        Returns:
            List of claim dicts.
        """
        result = []
        for c in self._claims:
            if dept and c.dept != dept:
                continue
            if req_id and c.req_id != req_id:
                continue
            result.append({
                "dept": c.dept,
                "req_id": c.req_id,
                "scope": c.scope,
                "timestamp": c.timestamp,
            })
        return result

    def get_unclaimed(self, all_req_ids: set[str]) -> set[str]:
        """Find requirements that no department has claimed.

        Args:
            all_req_ids: Complete set of requirement IDs.

        Returns:
            Set of unclaimed requirement IDs.
        """
        claimed = {c.req_id for c in self._claims}
        return all_req_ids - claimed

    # ── Completion Tracking ──────────────────────────────────

    def all_departments_complete(self, dept_ids: set[str]) -> bool:
        """Check if all departments have reported completion.

        Args:
            dept_ids: Set of all expected department identifiers.

        Returns:
            True if every department has published a
            ``dept_complete`` event.
        """
        return dept_ids.issubset(self._completed_depts)

    def reset_completion(self, dept_id: str = "") -> None:
        """Reset completion status (for fix rounds).

        Args:
            dept_id: Specific department to reset. Empty = reset all.
        """
        if dept_id:
            self._completed_depts.discard(dept_id)
        else:
            self._completed_depts.clear()
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd backend && python -m pytest tests/test_event_bus.py -v`
Expected: All PASS.

- [ ] **Step 5: Commit**

```bash
git add orchestration/event_bus.py tests/test_event_bus.py
git commit -m "feat(event-bus): cross-department publish/subscribe/claim mechanism"
```

---

### Task 5: Integration — Wire Domain Splitter into Execution

**Files:**
- Modify: `orchestration/tasks.py:618-634`
- Create: `tests/test_domain_splitter_integration.py`

- [ ] **Step 1: Write the failing integration test**

```python
# tests/test_domain_splitter_integration.py
"""Integration test: domain splitter with real LLM (Qwen3.5-plus via DashScope).

Run:
    python -m pytest tests/test_domain_splitter_integration.py -v -s
"""
import json
import os
import pytest

# DashScope Qwen3.5-plus (Anthropic-compatible endpoint)
_DASHSCOPE_API_KEY = "YOUR_LLM_API_KEY"
_DASHSCOPE_BASE_URL = "https://dashscope.aliyuncs.com/apps/anthropic"
_DASHSCOPE_MODEL = "qwen3.5-plus"


class TestDomainSplitterLLM:
    """Test actual LLM-based domain splitting with Qwen."""

    @pytest.fixture
    def client(self):
        from anthropic import AsyncAnthropic
        return AsyncAnthropic(
            api_key=_DASHSCOPE_API_KEY,
            base_url=_DASHSCOPE_BASE_URL,
        )

    @pytest.mark.asyncio
    async def test_split_mixed_project(self, client):
        from orchestration.domain_splitter import split_into_departments

        requirements = [
            {"id": 1, "content": "实现用户登录功能，支持邮箱和手机号", "type": "requirement"},
            {"id": 2, "content": "开发商品展示页面，支持搜索和筛选", "type": "requirement"},
            {"id": 3, "content": "制作 3 分钟产品宣传视频", "type": "requirement"},
            {"id": 4, "content": "分析过去 12 个月的销售数据，产出 PDF 报告", "type": "requirement"},
        ]
        team_members = [
            {"agent_id": "a1", "role": "前端工程师", "name": "frontend"},
            {"agent_id": "a2", "role": "后端工程师", "name": "backend"},
            {"agent_id": "a3", "role": "视频剪辑师", "name": "video"},
            {"agent_id": "a4", "role": "数据分析师", "name": "analyst"},
        ]

        result = await split_into_departments(
            requirements, team_members,
            llm_client=client, model=_DASHSCOPE_MODEL,
        )

        assert len(result["departments"]) >= 2
        # All requirements covered
        all_req_ids = set()
        for dept in result["departments"]:
            all_req_ids.update(dept["requirement_ids"])
        assert {1, 2, 3, 4}.issubset(all_req_ids)

    @pytest.mark.asyncio
    async def test_split_single_domain(self, client):
        from orchestration.domain_splitter import split_into_departments

        requirements = [
            {"id": 1, "content": "实现用户登录功能", "type": "requirement"},
            {"id": 2, "content": "开发商品列表页面", "type": "requirement"},
        ]
        team_members = [
            {"agent_id": "a1", "role": "前端工程师", "name": "frontend"},
            {"agent_id": "a2", "role": "后端工程师", "name": "backend"},
        ]

        result = await split_into_departments(
            requirements, team_members,
            llm_client=client, model=_DASHSCOPE_MODEL,
        )

        # Pure code project → single department
        assert len(result["departments"]) == 1
```

- [ ] **Step 2: Run integration test**

Run: `cd backend && python -m pytest tests/test_domain_splitter_integration.py -v`
Expected: All PASS (requires ZHIPU_API_KEY in .env).

- [ ] **Step 3: Commit**

```bash
git add tests/test_domain_splitter_integration.py
git commit -m "test: add LLM integration tests for domain splitter"
```

---

### Task 6: End-to-End Verification

- [ ] **Step 1: Run all foundation tests**

Run: `cd backend && python -m pytest tests/test_department_model.py tests/test_domain_splitter.py tests/test_event_bus.py -v`
Expected: All PASS.

- [ ] **Step 2: Verify imports**

Run: `cd backend && python -c "
from api.models import Department
from orchestration.domain_splitter import split_into_departments, persist_departments, _parse_split_result, _build_split_prompt, _assign_members_to_departments
from orchestration.event_bus import EventBus
print('All foundation imports OK')
"`
Expected: `All foundation imports OK`

- [ ] **Step 3: Final commit**

```bash
git add -A
git commit -m "feat(foundation): complete hierarchical management foundation layer"
```
