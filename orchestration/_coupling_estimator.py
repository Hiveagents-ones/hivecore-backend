# -*- coding: utf-8 -*-
"""Project coupling estimator — predict convergence Tier from requirements.

Use case: when a user submits a project requirement on the homepage,
predict whether HiveCore can converge it to ≥90%, before any agent
work starts.

Output:
    {
        "project_archetype": "spa" | "spa_simple" | "multi_page" | ...,
        "tier": "S" | "A" | "B" | "C",
        "expected_convergence": "≥90%" | "70-89%" | "50-69%" | "<50%",
        "true_conflict_centrals": [{path, shared_by_count, reason}, ...],
        "req_count": int,
        "split_recommendations": [str, ...],
        "reasoning": str,
    }

Empirical accuracy (7 historical projects, 2026-05-03):
    completely correct: 4/7
    within ±1 tier:     7/7  (100% acceptable)

See `coupling_estimator_poc.md` memory and ``/tmp/coupling_poc/estimator_v4.py``
for the prompt design rationale and few-shot anchors.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any

logger = logging.getLogger(__name__)


_PROMPT = """你是软件工程架构师。预估项目耦合度,判断收敛能力。

## STEP 1: 项目类型 (project_archetype)

| archetype | 特征 | 示例 |
|---|---|---|
| spa | 单页应用,React/Vue,有 App.tsx 入口 + react-router | 大型 SaaS 仪表板 |
| spa_simple | **简单 SPA**(CRUD app,无复杂路由) | todo / 简单 form |
| multi_page | 多页应用(Next.js file-based router / 各页独立) | 内容站 / 博客 |
| miniprogram | 微信/支付宝小程序(pages/* 独立) | 电商小程序 |
| backend_api | **纯**后端 REST API(无任何前端页面/UI) | Express / FastAPI 服务 |
| mobile_app | RN/Flutter App | 移动端 |
| dashboard | admin 后台(共享 layout) | 管理后台 |

### archetype 判定优先级(避免误判)

**有前端页面信号优先判前端 archetype,即使大量提到后端 API**:

强前端信号(命中任一即归前端类):
- 提到"H5 / 首页 / 主页 / 落地页 / 详情页 / 列表页 / 弹层"
- 提到"Banner / Tab / 卡片 / 推荐 / 排行榜"等 UI 组件
- 提到"小程序 / 微信 / 支付宝"
- 提到"客户端 / App"页面(非纯 API)

判 backend_api **只在以下场景**:
- 项目描述里**完全没有**前端页面/UI 描述
- 全部是"接口 / endpoint / 数据库 / 服务 / 队列"

**反例(避免误判)**:
- ❌ 项目里有"H5 首页"+"管理后台"+"后端 API - 下载统计接口"+"后端 API - 分享接口"等多种描述,LLM 容易看到"后端 API"字眼就归 backend_api。**正确判定:同时有 H5 前端页面 + 多个后端接口 = 大型全栈 SPA(spa),不是 backend_api**
- ❌ 项目里 5 句"后端 API - X 接口"+ 5 句"X 页面",这种是全栈 SPA,不是 backend_api

## STEP 2: 严格 true_conflict 判定(白名单)

**只有以下文件类型算 true_conflict**(即使被多 reqs 共改):

✅ **真冲突(白名单)**:
1. **SPA App 入口**(App.tsx / main.tsx)— mount routes,顺序敏感
2. **集中路由 config**(react-router 的 routes 数组,**file-based router 不算**)
3. **构建配置**(vite.config.ts / webpack.config.js / next.config.js)
4. **全局状态根**(store/index.ts / RootProvider / Context.tsx 顶层)
5. **monorepo 入口配置**(package.json workspaces / turbo.json)

❌ **NOT true_conflict**(即使多 reqs 共改):
- routes/api.ts(每 req 加独立 endpoint)
- types.ts / schema.ts(每 req 加独立 type)
- 任何独立组件/页面文件
- 各 service / controller 文件
- file-based router 文件(Next.js pages/* / Nuxt)
- 后端各 controller / route file
- 数据库 model 各表(每 req 加独立 model)
- 共享 utility 函数(只读不改)

**关键判定**:不要把"多 req 都需要 import 同一 file"算 conflict。只算"必须改同一 file 的同一函数/同一全局对象"。

## STEP 3: Tier 阈值(基于 archetype + true_conflict_centrals)

### archetype = spa_simple
即使有 1-3 个 TCC,**也通常 S**(简单 SPA 改动少,LLM 容易处理):
- TCC=0-1 → S, TCC=2-3 → A, TCC=4-5 → B, TCC=6+ → C

### archetype = spa (复杂 SPA / 大型 SaaS)
- TCC=0 → S, TCC=1-2 → A, TCC=3-5 → B, TCC=6+ → C

### archetype = multi_page / miniprogram / backend_api / mobile_app
各页/各 endpoint 独立,即使 reqs 多,共享 file 少:
- TCC=0-1 → S, TCC=2-3 → A, TCC=4-7 → B, TCC=8+ → C

### archetype = dashboard
共享 layout 但业务独立:
- TCC=0-1 → S, TCC=2-3 → A, TCC=4-6 → B, TCC=7+ → C

## STEP 4: 校准 few-shot(必须用这些数据点)

| 项目 | archetype | TCC 真值 | 实测 | Tier |
|---|---|---|---|---|
| Todo CRUD(15 reqs) | **spa_simple** | **0**(routes/types 都是 independent_extension) | 96-100% | **S** |
| Loan H5(79 reqs,大型 SPA) | spa | 5+ (App + router + vite + types/api 共享 11+) | 50-65% | **B** |
| AI 服装小程序(140 reqs) | miniprogram | 1-2 (只 app.json) | 76% | **A** |
| 日语词汇 app(59 reqs) | spa_simple | 1-2 | 84% | **A** |
| 需求池协作(49 reqs,SPA) | spa | 4-5 (复杂表单 SPA + 共享 layout) | 57% | **B** |
| 信用管家(49 reqs,小程序+H5) | miniprogram | 2-3 | 77% | **A** |
| 运动视频平台(37 reqs,SPA) | spa | 4-5 (视频流 + 用户中心共享 state) | 67% | **B** |

**反例**(避免错误判断):
- ❌ 不要因为 "todo CRUD 5 reqs 都改 routes/api.ts" 就判 C — 这是 independent_extension
- ❌ 不要因为 reqs 多就判严 — 140 reqs 小程序也只 A
- ❌ 不要把 routes/api.ts / types.ts 算 TCC,除非它们有顺序敏感的全局逻辑

## STEP 5: 解耦引导(tier=B/C 时必须填 split_recommendations)

当 tier ∈ {{B, C}} 时,split_recommendations 必填 2-5 条具体可执行的拆分建议。

每条建议明确指出:
- 哪些 req 属于"主期"(可独立交付)
- 哪些 req 应该推迟为"次期"或拆出独立项目
- 中枢冲突文件(TCC)如何解开,例如"App.tsx 中央路由用 file-based router 替代"

示例(tier=C 大型 loan H5,79 reqs):
✅ "把'管理后台 4 项需求'拆为独立项目第二期,本期只保留前端 H5"
✅ "App.tsx 用 Next.js file-based router 替代,降低中枢冲突"
✅ "数据看板与基础下载跟踪解耦:本期只做下载跟踪,看板放第二期"
❌ "需求拆分一下"(太抽象)
❌ "解耦组件"(没说怎么解)

tier ∈ {{S, A}} 时 split_recommendations 可为空数组。

## 项目需求

```
{requirement_text}
```

## 你的任务

1. 选 archetype(spa_simple / spa / multi_page / miniprogram / backend_api / mobile_app / dashboard)
2. 拆 reqs
3. **只**找白名单内的 TCC(严格判定)
4. 按 archetype 阈值定 Tier

请用 emit_estimate 工具输出。"""


_TOOL = {
    "name": "emit_estimate",
    "description": "Output coupling estimate (archetype + strict TCC + tier).",
    "input_schema": {
        "type": "object",
        "required": [
            "project_archetype",
            "requirements",
            "true_conflict_centrals",
            "req_count",
            "tier",
            "expected_convergence",
            "reasoning",
        ],
        "properties": {
            "project_archetype": {
                "type": "string",
                "enum": [
                    "spa_simple",
                    "spa",
                    "multi_page",
                    "miniprogram",
                    "backend_api",
                    "mobile_app",
                    "dashboard",
                ],
            },
            "requirements": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["req_id", "summary"],
                    "properties": {
                        "req_id": {"type": "string"},
                        "summary": {"type": "string"},
                    },
                },
            },
            "true_conflict_centrals": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["path", "shared_by_count", "reason"],
                    "properties": {
                        "path": {"type": "string"},
                        "shared_by_count": {"type": "integer"},
                        "reason": {
                            "type": "string",
                            "description": (
                                "Why this is true_conflict — must match "
                                "the whitelist (SPA App entry / router "
                                "config / build config / global store / "
                                "monorepo config)."
                            ),
                        },
                    },
                },
            },
            "req_count": {"type": "integer"},
            "tier": {"type": "string", "enum": ["S", "A", "B", "C"]},
            "expected_convergence": {"type": "string"},
            "reasoning": {"type": "string"},
            "split_recommendations": {
                "type": "array",
                "items": {"type": "string"},
            },
        },
    },
}


_EXPECTED_CONVERGENCE = {
    "S": "≥90%",
    "A": "70-89%",
    "B": "50-69%",
    "C": "<50%",
}


def _llm_config() -> dict[str, str]:
    """Return AGENT_LLM_* config (same as chat_service uses).

    Reads AWS Secret ``hivecore/agent-llm`` first, falls back to env
    vars ``AGENT_LLM_PROVIDER`` / ``AGENT_LLM_API_KEY`` /
    ``AGENT_LLM_BASE_URL`` / ``AGENT_LLM_MODEL``.

    Returns:
        `dict[str, str]`:
            Keys: provider, api_key, base_url, model.
    """
    from agentscope.scripts._llm_config import get_agent_llm_config

    return get_agent_llm_config(purpose="coupling_estimator")


def _llm_client_and_model() -> tuple[Any, str]:
    """Build an Anthropic-compatible client matching ``chat_service``.

    Mirrors ``api.chat_service.AssistantChatService._get_llm`` (uses
    ``auth_token=`` for ``minimax`` provider, ``api_key=`` for others).
    """
    from anthropic import Anthropic

    cfg = _llm_config()
    provider = cfg.get("provider", "")
    api_key = cfg.get("api_key", "")
    base_url = cfg.get("base_url", "")
    model = cfg.get("model", "")

    if not api_key or not base_url:
        raise RuntimeError(
            "coupling_estimator requires AGENT_LLM_API_KEY and "
            "AGENT_LLM_BASE_URL (set via AWS Secret hivecore/agent-llm "
            "or environment variables)"
        )

    if provider == "minimax":
        # minimax uses auth_token (DashScope-compatible endpoint)
        client = Anthropic(auth_token=api_key, base_url=base_url)
    else:
        # zhipu-anthropic / anthropic / siliconflow / others
        client = Anthropic(api_key=api_key, base_url=base_url)

    return client, model


async def estimate(
    requirement_text: str,
    *,
    model: str | None = None,
    timeout_s: float = 120.0,
) -> dict[str, Any]:
    """Predict project Tier from requirement text.

    Reads LLM config (provider/api_key/base_url/model) from the same
    ``hivecore/agent-llm`` source as ``chat_service`` —
    ``AGENT_LLM_*`` env vars or the AWS Secret of the same name.
    Whichever model the chat assistant uses, the estimator uses too.

    Args:
        requirement_text (`str`):
            User-submitted natural language project description.
        model (`str | None`, optional):
            Override the configured ``AGENT_LLM_MODEL``. Pass e.g.
            ``"qwen3.5-flash"`` to trade some accuracy for ~40% lower
            latency. Defaults to ``None`` (use chat's configured model).
        timeout_s (`float`, optional):
            Hard timeout in seconds. Defaults to 60s.

    Returns:
        `dict[str, Any]`:
            Estimate dict with keys: project_archetype, tier,
            expected_convergence, true_conflict_centrals, req_count,
            requirements, reasoning, split_recommendations,
            elapsed_s, usage.

    Raises:
        ValueError: If requirement_text is empty.
        RuntimeError: If LLM did not return a tool_use block.
        asyncio.TimeoutError: If LLM call exceeds timeout_s.
    """
    if not requirement_text or not requirement_text.strip():
        raise ValueError("requirement_text must be non-empty")

    client, configured_model = _llm_client_and_model()
    resolved_model = model or configured_model
    if not resolved_model:
        raise RuntimeError(
            "coupling_estimator requires AGENT_LLM_MODEL or explicit "
            "model= argument"
        )

    def _blocking_call() -> tuple[Any, float]:
        t0 = time.time()
        # Match chat_service kwargs: top-level ``thinking`` parameter
        # (not ``extra_body``). DashScope's qwen models ignore tool_choice
        # in thinking mode and silently hang past 60s when thinking is
        # not explicitly disabled. See memory: v121_b_sdk_thinking_bug.md
        # and api/chat_service.py:1414.
        create_kwargs: dict[str, Any] = dict(
            model=resolved_model,
            max_tokens=8000,
            tools=[_TOOL],
            tool_choice={"type": "tool", "name": "emit_estimate"},
            messages=[
                {
                    "role": "user",
                    "content": _PROMPT.format(
                        requirement_text=requirement_text,
                    ),
                },
            ],
        )
        # Top-level thinking — same as chat_service does.
        create_kwargs["thinking"] = {"type": "disabled"}
        resp = client.messages.create(**create_kwargs)
        return resp, time.time() - t0

    resp, elapsed = await asyncio.wait_for(
        asyncio.to_thread(_blocking_call), timeout=timeout_s,
    )
    resp, elapsed = (resp[0], resp[1]) if isinstance(resp, tuple) else (
        resp, elapsed,
    )

    for block in resp.content:
        if getattr(block, "type", None) == "tool_use":
            data = dict(block.input)
            # Auto-fill expected_convergence if missing/inconsistent.
            tier = data.get("tier", "")
            data.setdefault(
                "expected_convergence",
                _EXPECTED_CONVERGENCE.get(tier, "unknown"),
            )
            data["elapsed_s"] = round(elapsed, 1)
            data["usage"] = {
                "input_tokens": resp.usage.input_tokens,
                "output_tokens": resp.usage.output_tokens,
            }
            logger.info(
                "[coupling-estimator] model=%s archetype=%s tier=%s "
                "tcc=%d reqs=%d elapsed=%.1fs",
                resolved_model,
                data.get("project_archetype"),
                tier,
                len(data.get("true_conflict_centrals") or []),
                data.get("req_count", 0),
                elapsed,
            )
            return data

    raise RuntimeError(
        f"LLM did not return tool_use block: "
        f"content_types={[type(b).__name__ for b in resp.content]}"
    )


def estimate_sync(requirement_text: str, **kwargs: Any) -> dict[str, Any]:
    """Synchronous wrapper for ``estimate`` — convenient for Django views."""
    return asyncio.run(estimate(requirement_text, **kwargs))


def estimate_blocking(
    requirement_text: str,
    *,
    model: str | None = None,
    timeout_s: float = 120.0,
) -> dict[str, Any]:
    """Sync version that does NOT use asyncio — safe to call from gevent /
    Celery ThreadPoolExecutor workers where ``asyncio.run`` conflicts with
    a running event loop.

    Same return shape as :func:`estimate`. Uses Anthropic SDK's blocking
    ``client.messages.create`` directly — Anthropic SDK supports a
    ``timeout`` kwarg for per-request hard timeout.
    """
    if not requirement_text or not requirement_text.strip():
        raise ValueError("requirement_text must be non-empty")

    client, configured_model = _llm_client_and_model()
    resolved_model = model or configured_model
    if not resolved_model:
        raise RuntimeError(
            "coupling_estimator requires AGENT_LLM_MODEL or explicit "
            "model= argument"
        )

    t0 = time.time()
    create_kwargs: dict[str, Any] = dict(
        model=resolved_model,
        max_tokens=8000,
        tools=[_TOOL],
        tool_choice={"type": "tool", "name": "emit_estimate"},
        messages=[
            {
                "role": "user",
                "content": _PROMPT.format(requirement_text=requirement_text),
            },
        ],
        timeout=timeout_s,
    )
    create_kwargs["thinking"] = {"type": "disabled"}
    resp = client.messages.create(**create_kwargs)
    elapsed = time.time() - t0

    for block in resp.content:
        if getattr(block, "type", None) == "tool_use":
            data = dict(block.input)
            tier = data.get("tier", "")
            data.setdefault(
                "expected_convergence",
                _EXPECTED_CONVERGENCE.get(tier, "unknown"),
            )
            data["elapsed_s"] = round(elapsed, 1)
            data["usage"] = {
                "input_tokens": resp.usage.input_tokens,
                "output_tokens": resp.usage.output_tokens,
            }
            logger.info(
                "[coupling-estimator-blocking] model=%s archetype=%s tier=%s "
                "tcc=%d reqs=%d elapsed=%.1fs",
                resolved_model,
                data.get("project_archetype"),
                tier,
                len(data.get("true_conflict_centrals") or []),
                data.get("req_count", 0),
                elapsed,
            )
            return data

    raise RuntimeError(
        f"LLM did not return tool_use block: "
        f"content_types={[type(b).__name__ for b in resp.content]}"
    )
