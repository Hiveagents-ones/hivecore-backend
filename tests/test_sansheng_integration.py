# backend/tests/test_sansheng_integration.py
"""Integration test: real LLM calls via DashScope Anthropic endpoint.

Run: ACCEPTANCE_LLM_API_KEY=sk-... pytest tests/test_sansheng_integration.py -v -s
Skip if no API key.
"""
from __future__ import annotations

import os

import pytest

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


@pytest.mark.slow
def test_mixed_project():
    """Mixed project: code + media + design."""
    model = _make_model()
    orch = SanshengOrchestrator(model=model, agent_pool=AGENT_POOL)
    reqs = {
        "r1": Requirement(tags=set(), domains=set(), notes="宠物领养网站首页"),
        "r2": Requirement(tags=set(), domains=set(), notes="小红书宣传文案 3 条"),
        "r3": Requirement(tags=set(), domains=set(), notes="品牌 logo 设计"),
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
    # Cross-domain edges exist
    assert len(result.cross_domain_edges) >= 1

    # Print for manual inspection
    print("\n=== Mixed Project Result ===")
    for domain, bp in result.domain_blueprints.items():
        print(f"\n[{domain}] {len(bp.fragments)} fragments:")
        for f in bp.fragments:
            print(f"  {f.fragment_id}: {f.title} → {f.required_role}")
    print(f"\nCross-domain edges: {len(result.cross_domain_edges)}")
    for e in result.cross_domain_edges:
        print(f"  {e.from_domain} → {e.to_domain}")


@pytest.mark.slow
def test_pure_code_project():
    """Single-domain project: all code."""
    model = _make_model()
    orch = SanshengOrchestrator(model=model, agent_pool=AGENT_POOL)
    reqs = {
        "r1": Requirement(tags={"react"}, domains={"frontend"}, notes="Todo 列表页面"),
        "r2": Requirement(tags={"css"}, domains={"frontend"}, notes="暗色模式切换"),
    }
    result = orch.plan(
        utterance="做一个带暗色模式的 todo app",
        requirements=reqs,
    )
    assert all(d == "code" for d in result.domain_map.values())
    assert len(result.domain_blueprints) == 1
    assert "code" in result.domain_blueprints
    assert result.cross_domain_edges == []

    print("\n=== Pure Code Project Result ===")
    bp = result.domain_blueprints["code"]
    print(f"{len(bp.fragments)} fragments:")
    for f in bp.fragments:
        print(f"  {f.fragment_id}: {f.title} → {f.required_role}")
