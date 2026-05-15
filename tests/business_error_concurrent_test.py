"""ProjectExecuteView 4050002 params should carry real tier/current/max.

Validates that when a tenant fails the concurrent-task gate inside
``ProjectExecuteView.post``, the raised ``BusinessError`` exposes
``tier`` (resolved from ``tenant.effective_tier``), ``current``
(real count of in-flight rounds), and ``max`` (from the effective
``TierLimits.max_concurrent_tasks``) instead of the legacy hard-coded
``"N/A"`` placeholders.
"""
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIRequestFactory

from api.models import Project
from core._exceptions import BusinessError
from execution.models import ExecutionRound
from execution.views import ProjectExecuteView
from tenants.models import Tenant


@pytest.fixture
def maxed_concurrent_user(db):
    User = get_user_model()
    u = User.objects.create(username="u-conc", password="x")
    t = Tenant.objects.create(
        name="t-conc",
        slug="t-conc",
        credits_balance=100,
        wallet_balance=Decimal("10"),
        overdraft_limit=Decimal("0"),
    )
    p = Project.objects.create(tenant=t, name="p-saturate", status="draft")
    ExecutionRound.objects.create(
        tenant=t,
        project=p,
        round_number=1,
        requirement_text="x",
        status="running",
    )
    return u, t, p


def test_4050002_params_carry_real_tier_and_counts(maxed_concurrent_user):
    u, t, _p_existing = maxed_concurrent_user
    p2 = Project.objects.create(tenant=t, name="p-new", status="draft")

    factory = APIRequestFactory()
    request = factory.post(
        f"/api/v1/projects/{p2.id}/execute/",
        {"requirement": "test", "max_rounds": 1},
        format="json",
    )
    request.user = u
    request.tenant = t

    view = ProjectExecuteView()
    with pytest.raises(BusinessError) as exc_info:
        view.post(request, project_id=p2.id)

    err = exc_info.value
    assert err.code == 4050002
    # Real tenant tier (defaults to 'free' when no pro/max expires set)
    assert err.params.get("tier") == "free"
    # Real running-round count (1 from fixture; the new round hasn't been created)
    assert err.params.get("current") == "1"
    # Real free-tier cap from TierLimits.max_concurrent_tasks
    assert err.params.get("max") == "1"


@pytest.fixture
def fresh_tenant_user(db):
    """Tenant with no in-flight rounds — quota check passes."""
    User = get_user_model()
    u = User.objects.create(username="u-fresh", password="x")
    t = Tenant.objects.create(
        name="t-fresh",
        slug="t-fresh",
        credits_balance=1000,
        wallet_balance=Decimal("100"),
        overdraft_limit=Decimal("0"),
    )
    p = Project.objects.create(tenant=t, name="p-fresh", status="draft")
    return u, t, p


def test_project_execute_post_has_no_local_import_shadowing_module_name():
    """Regression: 661 实证 commit 54eef8a3 在 ``ProjectExecuteView.post``
    的 quota-fail 分支写了 ``from execution.models import ExecutionRound``,
    顶部 (line 25) 已经 import 过. Python 词法作用域让整个函数里的
    ``ExecutionRound`` 都变成 local var,quota check 通过 (走通分支)
    时 line 547 ``ExecutionRound.objects.filter(...)`` UnboundLocalError.
    661 用户 2026-05-13 08:31/08:36 两次点"确认团队"都 500.

    静态防御: AST 扫描 post() 函数,确保没有任何 import 语句把已经在
    模块顶部 import 的 model name shadow 掉.
    """
    import ast
    import inspect
    from execution import views as views_module

    # 1. 模块顶部 import 的 model 名集合
    src = inspect.getsource(views_module)
    tree = ast.parse(src)
    module_level_imports = set()
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                module_level_imports.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                module_level_imports.add(alias.asname or alias.name)

    assert "ExecutionRound" in module_level_imports, (
        "前置条件破坏: ExecutionRound 应在模块顶部 import"
    )

    # 2. 找 ProjectExecuteView.post 函数体,扫所有 import 节点
    post_func = None
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "ProjectExecuteView":
            for item in node.body:
                if (
                    isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and item.name == "post"
                ):
                    post_func = item
                    break
            break
    assert post_func is not None, "找不到 ProjectExecuteView.post"

    # 只检查 ExecutionRound 这个 661 实证名字。模块顶部 import 后,
    # 函数内任何 conditional 分支再 import 同名都会触发 661 那种
    # UnboundLocalError. (其他名字如 settings 在 try 块内 unconditional
    # import 不构成同等风险,本测试不覆盖.)
    er_shadows = []
    for inner in ast.walk(post_func):
        if isinstance(inner, ast.ImportFrom):
            for alias in inner.names:
                local_name = alias.asname or alias.name
                if local_name == "ExecutionRound":
                    er_shadows.append(
                        f"{inner.module}.{alias.name} at line {inner.lineno}"
                    )

    assert not er_shadows, (
        "ProjectExecuteView.post 内重新 import 了 ExecutionRound — 顶部"
        " (line 25) 已 import 过,Python 词法作用域会让整个函数把"
        " ExecutionRound 当 local var,quota check 走通分支时其他位置"
        f" UnboundLocalError. 661 已实证. shadows: {er_shadows}"
    )
