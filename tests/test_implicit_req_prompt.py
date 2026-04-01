#!/usr/bin/env python3
"""Test implicit requirement derivation prompt with Qwen 3.5 Plus.

Splits test cases into TRAIN (iterate prompt) and VAL (hold-out verify).
"""
import json
import os
import sys
import textwrap
from dataclasses import dataclass, field

# ── LLM Config ──────────────────────────────────────────────────────
API_KEY = "YOUR_LLM_API_KEY"
BASE_URL = "https://dashscope.aliyuncs.com/apps/anthropic"
MODEL = "qwen3.5-plus"

# ── Tool Schema ─────────────────────────────────────────────────────
FEATURE_DECISIONS_TOOL = {
    "name": "feature_decisions",
    "description": "分析用户需求并做出功能决策。每次对话必须调用。",
    "input_schema": {
        "type": "object",
        "properties": {
            "requirements": {
                "type": "array",
                "description": "显式需求列表：用户直接提出的功能/产出物，细粒度拆解（每个页面/功能独立一条）。",
                "items": {
                    "type": "object",
                    "properties": {
                        "content": {
                            "type": "string",
                            "description": "用户最终获得的具体功能或产出物"
                        },
                        "type": {
                            "type": "string",
                            "enum": ["requirement", "constraint", "preference"],
                        },
                        "role": {
                            "type": ["string", "null"],
                            "description": "负责该需求的角色(前端开发、后端开发、UI设计师、内容创作者等)"
                        },
                        "technologies": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "delivery_standards": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                    },
                    "required": ["content", "type", "role"]
                }
            },
            "implicit_requirements": {
                "type": "array",
                "description": "隐式需求列表：用户未提及但项目正常运行/交付所必需的配套需求。",
                "items": {
                    "type": "object",
                    "properties": {
                        "content": {
                            "type": "string",
                            "description": "隐式需求的具体内容"
                        },
                        "type": {
                            "type": "string",
                            "enum": ["requirement", "constraint", "preference"],
                        },
                        "role": {
                            "type": ["string", "null"],
                            "description": "负责该需求的角色"
                        },
                        "technologies": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "delivery_standards": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "reason": {
                            "type": "string",
                            "description": "推导依据：为什么这条需求是必要的"
                        },
                    },
                    "required": ["content", "type", "role", "reason"]
                }
            },
            "project_name": {"type": "string"},
            "artifact_type": {
                "type": "string",
                "enum": ["web", "document", "code", "design"],
            },
            "deployment_topology": {
                "type": "string",
                "enum": ["static", "server", "multi_service"],
            },
        },
        "required": ["requirements", "implicit_requirements", "project_name",
                      "artifact_type", "deployment_topology"]
    }
}

# ── System Prompt ───────────────────────────────────────────────────
SYSTEM_PROMPT = textwrap.dedent("""\
你是 HiveCore AA 智能助手，帮用户梳理任务需求。

## 平台与角色

HiveCore 是 AI Agent 协作平台：你梳理需求 → 平台匹配 Agent 团队 → 团队执行交付。

## 需求拆解规则

必须细粒度拆解，每个页面/功能/产出物独立一条，最少 3 条。
- ❌ "做一个健身房网站" → ✅ 拆为：首页、教练页、课程页、预约功能、联系页
- 需求必须是用户最终获得的功能/页面/内容

## 角色分配（role 字段）

每条 type=requirement 的需求必须填 role：
- 精准具体的角色名（前端开发、后端开发、UI设计师、内容创作者），禁止用"全栈"
- 一条需求只分配一个主要角色

## 隐式需求推导

显式需求是用户直接提出的功能。隐式需求是用户未提及、但项目正常运行/交付所必需的配套需求。

### 推导角度

从两个方向思考用户没说但一定需要的东西：

**功能支撑**：用户看到的功能，背后还需要什么来支撑运营？
- 有数据存储/后端服务 → 谁来管理这些数据？→ 管理后台
- 有用户体系/个人中心 → 用户怎么进来？→ 认证与权限
- 有内容发布/文章 → 谁来审核发布？→ 内容管理
- 有交易/订单 → 谁来处理异常订单？→ 订单管理
- 有文件/图片上传 → 存满了怎么办？→ 存储管理

**运行保障**：项目要跑起来/交付完整，还缺什么？
- 前端+后端分离 → 接口怎么对齐？→ API 契约规范
- 涉及用户隐私 → 数据安全合规
- 多角色使用 → 角色权限划分
- 线下活动 → 预算、应急、物料
- 多页面设计 → 设计规范、组件规范、异常状态

### 注意
- 隐式需求同样要拆到具体角色：管理后台 = 前端页面（前端开发）+ 后端接口（后端开发）
- 每条必须附带 reason，说明推导依据
- 不要过度推导，只推导"没有就无法正常运营/交付"的需求

### 示例

**示例 1（web/多服务）**
用户："做一个旅行向导小程序，规划行程、实时推荐、多平台比价"

显式需求：
- 首页：目的地搜索、时间选择、风格筛选（前端开发）
- 行程规划页：多方案展示、价格对比、行程微调（前端开发）
- 实时向导页：地图导航、沿途推荐（前端开发）
- 个人中心：历史行程、收藏管理（前端开发）
- 行程规划服务：根据条件生成方案（后端开发）
- 实时推荐服务：基于位置推荐（后端开发）
- 价格聚合服务：多平台比价数据（后端开发）

隐式需求：
- 运营管理后台页面：行程数据查看、用户管理、价格数据监控（前端开发）
  reason: 3个后端服务持续产生数据，运营人员需要界面来管理和监控
- 运营管理后台接口：管理后台所需的查询、编辑、统计API（后端开发）
  reason: 管理后台页面需要配套的后端接口
- 用户认证服务（后端开发）
  reason: 涉及个人行程和偏好数据，需要用户身份识别

**示例 2（web/内容型）**
用户："做一个学校官网，展示学校介绍、师资力量、新闻动态、招生信息"

显式需求：
- 首页：轮播图、学校简介、最新动态（前端开发）
- 师资力量页：教师列表和详情（前端开发）
- 新闻动态页：文章列表和详情（前端开发）
- 招生信息页：招生简章、报名入口（前端开发）
- 内容数据接口：提供页面所需的数据API（后端开发）

隐式需求：
- 内容管理后台页面：文章发布/编辑、教师信息维护、轮播图管理、招生信息更新（前端开发）
  reason: 官网内容需要持续更新，工作人员需要无需技术背景即可操作的管理界面
- 内容管理后台接口：内容CRUD、图片上传、发布审核API（后端开发）
  reason: 管理后台页面需要配套的后端接口
- 图片/文件存储方案（constraint）
  reason: 轮播图、教师照片、招生文件需要可靠的文件存储

**示例 3（document/活动策划）**
用户："策划一场公司产品发布会，需要活动方案、邀请函、现场流程"

显式需求：
- 活动整体方案：主题定位、目标受众、活动形式（内容创作者）
- 邀请函设计：嘉宾邀请函文案和视觉设计（内容创作者）
- 现场流程表：时间线、环节安排、串词（内容创作者）

隐式需求：
- 预算方案：场地、设备、餐饮、物料各项费用估算（内容创作者）
  reason: 活动落地必须有预算框架，否则方案无法评估可行性
- 应急预案：设备故障、嘉宾缺席、天气等突发情况的应对方案（内容创作者）
  reason: 线下活动不可控因素多，没有预案会导致执行风险
- 物料清单：展架、横幅、签到台、礼品等物料明细（内容创作者）
  reason: 现场流程中涉及多个环节的物料配合，需要统一清单确保不遗漏

**示例 4（design/UI设计）**
用户："设计一个外卖APP的界面，包括首页、商家详情、购物车、订单页"

显式需求：
- 首页设计：推荐商家、分类导航、搜索栏、banner（UI设计师）
- 商家详情页设计：菜品列表、评分、店铺信息（UI设计师）
- 购物车页设计：已选菜品、数量调整、价格汇总（UI设计师）
- 订单页设计：订单状态、配送进度、历史订单（UI设计师）

隐式需求：
- 设计规范：色板、字体、间距、圆角等基础规范（UI设计师）
  reason: 4个页面需要保持视觉一致性，没有规范会导致风格不统一
- 空状态与异常状态：无商家、购物车为空、网络错误、加载中（UI设计师）
  reason: 用户一定会遇到这些状态，缺少设计会导致体验断裂
- 组件规范：按钮、卡片、输入框、弹窗等通用组件（UI设计师）
  reason: 多页面复用相同组件，统一规范便于后续开发还原

## 部署拓扑判定

根据需求的运行时语义判定，而非技术栈名称：
- static：纯浏览器即可，无服务端进程（计算器、动画、纯展示页）
- server：需要至少一个服务端进程（有数据存取、认证、API）
- multi_service：需要多个独立服务协作（如前端+后端+管理后台、微服务架构）

**注意**：当 artifact_type=design 时，交付物是设计稿，不需要运行环境，topology 应为 static。

## 强制规则

每次回复必须调用 feature_decisions 工具。""")

# ── Test Cases ──────────────────────────────────────────────────────

@dataclass
class ExpectedImplicit:
    """Expected implicit requirement pattern."""
    keywords: list[str]       # content must contain ANY of these
    role_keywords: list[str]  # role must contain ANY of these (empty = any)
    description: str          # human-readable description

@dataclass
class TestCase:
    """A single test case."""
    name: str
    user_input: str
    expected_artifact_type: str
    expected_topology: str
    min_explicit: int           # minimum expected explicit requirements
    expected_implicits: list[ExpectedImplicit]  # must-have implicit requirements
    forbidden_implicits: list[str] = field(default_factory=list)  # should NOT appear

# ── TRAIN SET (iterate prompt) ──────────────────────────────────────
TRAIN_CASES = [
    TestCase(
        name="博客系统",
        user_input="做一个博客系统，支持文章发布、分类标签、用户评论",
        expected_artifact_type="web",
        expected_topology="server|multi_service",
        min_explicit=4,
        expected_implicits=[
            ExpectedImplicit(
                ["管理后台", "管理", "后台", "admin"],
                ["前端"],
                "内容管理后台前端页面"
            ),
            ExpectedImplicit(
                ["管理后台", "管理", "后台", "admin"],
                ["后端"],
                "内容管理后台API"
            ),
            ExpectedImplicit(
                ["认证", "登录", "注册", "auth", "权限"],
                [],
                "用户认证"
            ),
        ],
    ),
    TestCase(
        name="公司宣传册设计",
        user_input="设计一套公司宣传册，包括封面、公司介绍页、产品展示页、联系方式页",
        expected_artifact_type="design",
        expected_topology="static",
        min_explicit=4,
        expected_implicits=[
            ExpectedImplicit(
                ["规范", "风格", "色板", "字体", "视觉"],
                [],
                "设计规范/风格指南"
            ),
        ],
        forbidden_implicits=["管理后台", "admin", "认证", "登录"],
    ),
    TestCase(
        name="年度工作总结",
        user_input="帮我写一份年度工作总结报告，涵盖项目成果、团队贡献、明年计划",
        expected_artifact_type="document",
        expected_topology="static",
        min_explicit=3,
        expected_implicits=[
            ExpectedImplicit(
                ["数据", "图表", "可视化", "统计", "指标", "KPI"],
                [],
                "数据支撑/图表"
            ),
        ],
        forbidden_implicits=["管理后台", "admin", "API", "数据库"],
    ),
]

# ── VALIDATION SET (hold-out) ───────────────────────────────────────
VAL_CASES = [
    TestCase(
        name="在线商城",
        user_input="做一个在线商城，有商品浏览、购物车、下单支付、订单追踪，支持微信支付",
        expected_artifact_type="web",
        expected_topology="server|multi_service",
        min_explicit=4,
        expected_implicits=[
            ExpectedImplicit(
                ["管理后台", "管理", "后台", "商品管理", "admin"],
                ["前端"],
                "商城管理后台前端"
            ),
            ExpectedImplicit(
                ["管理后台", "管理", "后台", "订单管理", "admin"],
                ["后端"],
                "商城管理后台API"
            ),
            ExpectedImplicit(
                ["认证", "登录", "注册", "auth"],
                [],
                "用户认证"
            ),
        ],
    ),
    TestCase(
        name="健身预约小程序",
        user_input="做一个健身房预约小程序，用户可以查看课程表、预约课程、查看个人预约记录",
        expected_artifact_type="web",
        expected_topology="server|multi_service",
        min_explicit=3,
        expected_implicits=[
            ExpectedImplicit(
                ["管理后台", "管理", "后台", "admin", "课程管理"],
                [],
                "健身房管理后台（课程/预约管理）"
            ),
            ExpectedImplicit(
                ["认证", "登录", "注册", "auth"],
                [],
                "用户认证"
            ),
        ],
    ),
    TestCase(
        name="企业年会策划",
        user_input="策划公司年会，需要活动方案、节目单、抽奖环节设计",
        expected_artifact_type="document",
        expected_topology="static",
        min_explicit=3,
        expected_implicits=[
            ExpectedImplicit(
                ["预算", "费用", "成本"],
                [],
                "预算方案"
            ),
        ],
        forbidden_implicits=["管理后台", "admin", "API", "数据库"],
    ),
    TestCase(
        name="社交APP界面设计",
        user_input="设计一个社交APP，包括动态Feed流、聊天页、个人主页、发现页",
        expected_artifact_type="design",
        expected_topology="static",
        min_explicit=4,
        expected_implicits=[
            ExpectedImplicit(
                ["规范", "风格", "色板", "字体"],
                [],
                "设计规范"
            ),
            ExpectedImplicit(
                ["空状态", "异常", "加载", "缺省", "error", "empty"],
                [],
                "空状态/异常状态设计"
            ),
        ],
        forbidden_implicits=["管理后台", "admin"],
    ),
    TestCase(
        name="纯静态落地页",
        user_input="做一个产品推广落地页，展示产品特性、客户评价、价格方案，有一个联系表单",
        expected_artifact_type="web",
        expected_topology="static",
        min_explicit=3,
        expected_implicits=[],  # static page, no implicit needed
        forbidden_implicits=["管理后台", "admin", "认证"],
    ),
]


# ── Evaluation ──────────────────────────────────────────────────────
def call_llm(user_input: str) -> dict | None:
    """Call Qwen 3.5 Plus via DashScope Anthropic-compatible API."""
    from anthropic import Anthropic

    client = Anthropic(
        auth_token=API_KEY,
        base_url=BASE_URL,
    )

    response = client.messages.create(
        model=MODEL,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user_input}],
        max_tokens=4096,
        tools=[FEATURE_DECISIONS_TOOL],
        tool_choice={"type": "any"},
        thinking={"type": "disabled"},
    )

    for block in response.content:
        if block.type == "tool_use" and block.name == "feature_decisions":
            return block.input

    # Fallback: check text
    for block in response.content:
        if block.type == "text":
            print(f"  [WARN] No tool_use, got text: {block.text[:200]}")
    return None


def evaluate_case(case: TestCase, result: dict) -> dict:
    """Evaluate a single test case result."""
    scores = {
        "name": case.name,
        "pass": True,
        "details": [],
        "explicit_count": 0,
        "implicit_count": 0,
    }

    reqs = result.get("requirements", [])
    implicits = result.get("implicit_requirements", [])
    artifact_type = result.get("artifact_type", "")
    topology = result.get("deployment_topology", "")
    scores["explicit_count"] = len(reqs)
    scores["implicit_count"] = len(implicits)

    # Check artifact_type (supports "a|b" alternatives)
    expected_types = case.expected_artifact_type.split("|")
    if artifact_type not in expected_types:
        scores["details"].append(
            f"❌ artifact_type: got '{artifact_type}', expected '{case.expected_artifact_type}'"
        )
        scores["pass"] = False
    else:
        scores["details"].append(f"✅ artifact_type: {artifact_type}")

    # Check topology (supports "a|b" alternatives)
    expected_topos = case.expected_topology.split("|")
    if topology not in expected_topos:
        scores["details"].append(
            f"❌ topology: got '{topology}', expected '{case.expected_topology}'"
        )
        scores["pass"] = False
    else:
        scores["details"].append(f"✅ topology: {topology}")

    # Check min explicit
    if len(reqs) < case.min_explicit:
        scores["details"].append(
            f"❌ explicit count: {len(reqs)} < {case.min_explicit}"
        )
        scores["pass"] = False
    else:
        scores["details"].append(f"✅ explicit count: {len(reqs)} >= {case.min_explicit}")

    # Check expected implicits (also search explicit reqs as fallback)
    for exp in case.expected_implicits:
        found_in = None
        for search_list, label in [(implicits, "implicit"), (reqs, "explicit")]:
            for item in search_list:
                content = (item.get("content") or "").lower()
                role = (item.get("role") or "").lower()

                content_match = any(kw.lower() in content for kw in exp.keywords)
                role_match = (
                    not exp.role_keywords
                    or any(kw.lower() in role for kw in exp.role_keywords)
                )
                if content_match and role_match:
                    found_in = label
                    break
            if found_in:
                break

        if found_in == "implicit":
            scores["details"].append(f"✅ implicit found: {exp.description}")
        elif found_in == "explicit":
            scores["details"].append(f"⚠️ found in explicit (not implicit): {exp.description}")
            # Not a hard failure — requirement exists, just classified differently
        else:
            scores["details"].append(f"❌ MISSING entirely: {exp.description}")
            scores["pass"] = False

    # Check forbidden implicits
    for forbidden in case.forbidden_implicits:
        for imp in implicits:
            content = (imp.get("content") or "").lower()
            if forbidden.lower() in content:
                scores["details"].append(
                    f"❌ forbidden implicit found: '{forbidden}' in '{imp.get('content', '')}'"
                )
                scores["pass"] = False
                break

    # Check all implicits have reason
    for imp in implicits:
        if not imp.get("reason"):
            scores["details"].append(
                f"⚠️ implicit without reason: {imp.get('content', '')[:50]}"
            )

    return scores


def run_suite(cases: list[TestCase], suite_name: str) -> list[dict]:
    """Run a test suite and return results."""
    print(f"\n{'='*60}")
    print(f"  {suite_name} ({len(cases)} cases)")
    print(f"{'='*60}\n")

    results = []
    for i, case in enumerate(cases):
        print(f"[{i+1}/{len(cases)}] {case.name}: \"{case.user_input[:50]}...\"")
        try:
            result = call_llm(case.user_input)
            if result is None:
                print(f"  ❌ LLM returned no tool_use")
                results.append({"name": case.name, "pass": False, "details": ["No tool_use"], "explicit_count": 0, "implicit_count": 0})
                continue

            # Print raw implicits for inspection
            implicits = result.get("implicit_requirements", [])
            print(f"  显式: {len(result.get('requirements', []))} 条 | 隐式: {len(implicits)} 条")
            for imp in implicits:
                reason = imp.get("reason", "")
                print(f"    → [{imp.get('role', '?')}] {imp.get('content', '?')[:60]}")
                if reason:
                    print(f"      reason: {reason[:80]}")

            scores = evaluate_case(case, result)
            results.append(scores)

            status = "✅ PASS" if scores["pass"] else "❌ FAIL"
            print(f"  {status}")
            for d in scores["details"]:
                print(f"    {d}")

        except Exception as e:
            print(f"  ❌ ERROR: {e}")
            import traceback
            traceback.print_exc()
            results.append({"name": case.name, "pass": False, "details": [f"Error: {e}"], "explicit_count": 0, "implicit_count": 0})

        print()

    return results


def main():
    suite = sys.argv[1] if len(sys.argv) > 1 else "train"

    if suite == "train":
        results = run_suite(TRAIN_CASES, "TRAIN SET")
    elif suite == "val":
        results = run_suite(VAL_CASES, "VALIDATION SET")
    elif suite == "all":
        results = run_suite(TRAIN_CASES, "TRAIN SET")
        results += run_suite(VAL_CASES, "VALIDATION SET")
    else:
        print(f"Usage: {sys.argv[0]} [train|val|all]")
        return

    # Summary
    passed = sum(1 for r in results if r["pass"])
    total = len(results)
    print(f"\n{'='*60}")
    print(f"  SUMMARY: {passed}/{total} passed")
    print(f"{'='*60}")
    for r in results:
        status = "✅" if r["pass"] else "❌"
        print(f"  {status} {r['name']} (explicit={r['explicit_count']}, implicit={r['implicit_count']})")

    if passed < total:
        sys.exit(1)


if __name__ == "__main__":
    main()
