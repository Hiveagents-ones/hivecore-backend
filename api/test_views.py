# -*- coding: utf-8 -*-
"""测试端点 - 用于直接执行 HiveCore 任务"""
import logging
from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods
import asyncio

logger = logging.getLogger(__name__)


@require_http_methods(["GET", "POST"])
@csrf_exempt
def test_hivecore_execution(request):
    """测试 HiveCore 执行端点。

    GET: 返回测试表单页面
    POST: 执行 HiveCore 任务

    测试参数:
    - requirement: 需求文本
    - project_id: 项目 ID (默认 18)
    - acceptance_criteria: 验收标准 (JSON 格式)
    - max_rounds: 最大执行轮次 (默认 1)
    """
    if request.method == "GET":
        return JsonResponse({
            "status": "ok",
            "message": "HiveCore 测试端点",
            "usage": {
                "method": "POST",
                "params": {
                    "requirement": "需求描述文本",
                    "project_id": "项目 ID (可选，默认 18)",
                    "acceptance_criteria": "验收标准 JSON (可选)",
                    "max_rounds": "最大执行轮次 (可选，默认 1)",
                    "use_parallel": "是否并行执行 (可选，默认 false)",
                }
            },
            "example": {
                "requirement": "创建一个 hello.py 文件，包含打印 Hello World 的函数",
                "project_id": 18,
                "acceptance_criteria": {
                    "must_have": ["hello.py 文件", "say_hello 函数"],
                    "quality_standards": ["代码可以运行", "输出 Hello World"]
                },
                "max_rounds": 1
            }
        })

    # POST request - execute task (使用 Celery 异步任务)
    try:
        import json
        from execution.tasks import execute_project_task_v2
        from api.models import Project
        from tenants.models import Tenant
        from execution.models import ExecutionRound
        import uuid

        # Parse request body
        if request.content_type == "application/json":
            data = json.loads(request.body)
        else:
            data = request.POST.dict()

        requirement = data.get("requirement") or "创建一个 hello.py 文件"
        project_id = data.get("project_id", 18)
        max_rounds = data.get("max_rounds", 1)
        use_parallel = data.get("use_parallel", False)

        # Get tenant
        tenant = Tenant.objects.first()
        if not tenant:
            return JsonResponse({"error": "No tenant found"}, status=400)

        # Get project
        try:
            project = Project.objects.get(id=project_id)
        except Project.DoesNotExist:
            return JsonResponse({"error": f"Project {project_id} not found"}, status=404)

        # Create execution round
        round_num = ExecutionRound.objects.filter(project=project).count() + 1
        execution_round = ExecutionRound.objects.create(
            project=project,
            tenant=tenant,
            requirement_text=requirement,
            round_number=round_num,
            current_inner_round=1,
            status='pending',
        )

        execution_round_id = str(execution_round.id)

        logger.info(f"[Test API] Starting execution: round_id={execution_round_id}, requirement={requirement[:50]}...")

        # 使用 Celery 异步执行
        from celery import current_app
        task = execute_project_task_v2.apply_async(
            args=[execution_round_id],
        )

        # 返回任务信息
        return JsonResponse({
            "status": "started",
            "task_id": task.id,
            "execution_round_id": execution_round_id,
            "message": "Execution started. Check /api/v1/test/rounds/ for results.",
        })

    except Exception as e:
        logger.exception(f"[Test API] Execution failed: {e}")
        return JsonResponse({
            "error": str(e),
            "type": type(e).__name__,
            "message": "Execution failed. Check server logs for details."
        }, status=500)


@require_http_methods(["GET"])
@csrf_exempt
def test_list_projects(request):
    """列出所有项目，用于测试"""
    from api.models import Project

    projects = Project.objects.all()
    data = [
        {
            "id": str(p.id),
            "name": p.name,
            "description": getattr(p, 'description', ''),
        }
        for p in projects
    ]
    return JsonResponse({"projects": data})


@require_http_methods(["GET"])
@csrf_exempt
def test_list_rounds(request):
    """列出最近的执行轮次，用于测试"""
    from execution.models import ExecutionRound
    from django.utils import timezone
    from datetime import timedelta

    # Recent rounds from last 24 hours
    cutoff = timezone.now() - timedelta(hours=24)
    rounds = ExecutionRound.objects.filter(
        created_at__gte=cutoff
    ).order_by('-created_at')[:20]

    data = [
        {
            "id": str(r.id),
            "project_id": str(r.project_id),
            "status": r.status,
            "requirement": r.requirement_text[:100] if r.requirement_text else '',
            "round_number": r.round_number,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "total_tokens": r.total_tokens,
            "total_cost_usd": r.total_cost_usd,
        }
        for r in rounds
    ]
    return JsonResponse({"rounds": data})


@require_http_methods(["GET"])
@csrf_exempt
def test_get_round_logs(request, round_id):
    """获取执行轮次的日志"""
    from execution.models import ExecutionLog

    logs = ExecutionLog.objects.filter(
        execution_round_id=round_id.replace('-', '')
    ).order_by('timestamp')[:500]

    data = [
        {
            "timestamp": log.timestamp.isoformat() if log.timestamp else None,
            "agent_id": log.agent_id,
            "phase": log.phase,
            "message": log.message[:500] if log.message else '',
        }
        for log in logs
    ]
    return JsonResponse({"logs": data, "count": len(data)})
