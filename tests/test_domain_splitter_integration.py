# -*- coding: utf-8 -*-
"""Integration test: domain splitter with real LLM (Qwen3.5-plus via DashScope).

Run:
    python -m pytest tests/test_domain_splitter_integration.py -v -s
"""
from __future__ import annotations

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
            requirements,
            team_members,
            llm_client=client,
            model=_DASHSCOPE_MODEL,
        )

        assert len(result["departments"]) >= 2
        # All requirements covered
        all_req_ids: set[int] = set()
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
            requirements,
            team_members,
            llm_client=client,
            model=_DASHSCOPE_MODEL,
        )

        # Pure code project → single department
        assert len(result["departments"]) == 1
