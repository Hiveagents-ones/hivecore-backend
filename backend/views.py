import logging
from django.http import JsonResponse
from django.db import connection, DatabaseError
from django.core.cache import cache
from django.conf import settings
import psutil
import os

logger = logging.getLogger(__name__)

def health_check(request):
    """
    综合健康检查端点
    检查项：数据库、缓存、磁盘空间、内存
    """
    status = {"status": "healthy", "checks": {}, "timestamp": None}
    http_status = 200
    
    try:
        # 1. 数据库检查
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        status["checks"]["database"] = "ok"
    except Exception as e:
        status["checks"]["database"] = f"error: {str(e)}"
        status["status"] = "unhealthy"
        http_status = 503

    # 2. Redis/缓存检查（如果使用）
    try:
        if hasattr(settings, 'CACHES'):
            cache.set('health_check', 'ok', 1)
            cache_status = cache.get('health_check')
            status["checks"]["cache"] = "ok" if cache_status == "ok" else "error"
        else:
            status["checks"]["cache"] = "disabled"
    except Exception as e:
        status["checks"]["cache"] = f"error: {str(e)}"
        status["status"] = "unhealthy"
        http_status = 503

    # 3. 磁盘空间检查（剩余 < 10% 告警）
    try:
        disk = psutil.disk_usage('/app')
        disk_free_percent = (disk.free / disk.total) * 100
        status["checks"]["disk"] = {
            "free_percent": round(disk_free_percent, 1),
            "status": "ok" if disk_free_percent > 10 else "warning"
        }
        if disk_free_percent <= 5:
            status["status"] = "unhealthy"
            http_status = 503
    except Exception as e:
        status["checks"]["disk"] = f"error: {str(e)}"

    # 4. 内存检查
    try:
        memory = psutil.virtual_memory()
        status["checks"]["memory"] = {
            "available_mb": memory.available // (1024 * 1024),
            "percent": memory.percent
        }
    except Exception as e:
        status["checks"]["memory"] = f"error: {str(e)}"

    # 5. 应用特定检查（自定义逻辑）
    # 例如：检查关键外部服务连通性
    # status["checks"]["external_api"] = check_external_service()

    return JsonResponse(status, status=http_status)

def liveness_probe(request):
    """
    Kubernetes 存活检查（轻量级，仅检查进程是否活着）
    """
    return JsonResponse({"alive": True})

def readiness_probe(request):
    """
    Kubernetes 就绪检查（检查是否准备好接收流量）
    """
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        return JsonResponse({"ready": True})
    except DatabaseError:
        return JsonResponse({"ready": False}, status=503)
