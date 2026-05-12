"""Tier-based feature gates and quota checks for HiveCore.

Provides decorators and check functions to enforce subscription limits.
"""

import functools
import logging

from rest_framework.response import Response

logger = logging.getLogger(__name__)


def require_feature(feature_flag: str, upgrade_tier: str = "pro"):
    """DRF view method decorator that checks a tier feature flag.

    Returns 403 with upgrade info when the feature is not available
    for the tenant's current tier.

    Args:
        feature_flag (`str`):
            Attribute name on TierLimits (e.g. "has_video_generation").
        upgrade_tier (`str`):
            The minimum tier that unlocks this feature.

    Returns:
        Decorated view method.
    """
    def decorator(view_func):
        @functools.wraps(view_func)
        def wrapper(view_instance, request, *args, **kwargs):
            tenant = getattr(request, "tenant", None)
            if tenant:
                from .tier_config import get_effective_limits

                limits = get_effective_limits(tenant)
                if not getattr(limits, feature_flag, False):
                    return Response(
                        {
                            "error": f"Feature '{feature_flag}' requires "
                                     f"'{upgrade_tier}' tier or above.",
                            "feature": feature_flag,
                            "required_tier": upgrade_tier,
                            "current_tier": tenant.effective_tier,
                        },
                        status=403,
                    )
            return view_func(view_instance, request, *args, **kwargs)

        return wrapper

    return decorator


def check_project_limit(tenant) -> tuple[bool, str]:
    """Check if tenant can create another project.

    Args:
        tenant: Tenant instance.

    Returns:
        (allowed, message) tuple.
    """
    from .tier_config import get_effective_limits

    limits = get_effective_limits(tenant)
    if limits.max_projects == 0:
        return True, "Unlimited projects"

    from api.models import Project

    current = Project.objects.filter(tenant=tenant).count()
    if current >= limits.max_projects:
        return False, (
            f"Project limit reached ({current}/{limits.max_projects}). "
            f"Upgrade your plan to create more projects."
        )
    return True, f"Projects: {current}/{limits.max_projects}"


def check_concurrent_tasks(tenant) -> tuple[bool, str]:
    """Check if tenant can start another concurrent execution.

    Args:
        tenant: Tenant instance.

    Returns:
        (allowed, message) tuple.
    """
    from .tier_config import get_effective_limits

    limits = get_effective_limits(tenant)

    from execution.models import ExecutionRound

    running = ExecutionRound.objects.filter(
        tenant=tenant,
        status__in=["pending", "running"],
    ).count()

    if running >= limits.max_concurrent_tasks:
        return False, (
            f"Concurrent task limit reached ({running}/{limits.max_concurrent_tasks}). "
            f"Wait for a task to finish or upgrade your plan."
        )
    return True, f"Running tasks: {running}/{limits.max_concurrent_tasks}"


def check_storage_limit(tenant, additional_bytes: int = 0) -> tuple[bool, str]:
    """Check if tenant has enough storage quota.

    Args:
        tenant: Tenant instance.
        additional_bytes (`int`):
            Size of the file being uploaded.

    Returns:
        (allowed, message) tuple.
    """
    from .tier_config import get_effective_limits

    limits = get_effective_limits(tenant)

    from django.db.models import Sum

    from api.models import File

    used = File.objects.filter(
        project__tenant=tenant,
    ).aggregate(total=Sum("size"))["total"] or 0

    if used + additional_bytes > limits.max_storage_bytes:
        used_mb = used / (1024 * 1024)
        limit_mb = limits.max_storage_bytes / (1024 * 1024)
        return False, (
            f"Storage limit exceeded ({used_mb:.0f}MB / {limit_mb:.0f}MB). "
            f"Upgrade your plan for more storage."
        )
    return True, "Storage OK"


def check_file_size(tenant, file_size_bytes: int) -> tuple[bool, str]:
    """Check if a single file exceeds the tier's max file size.

    Args:
        tenant: Tenant instance.
        file_size_bytes (`int`):
            Size of the file in bytes.

    Returns:
        (allowed, message) tuple.
    """
    from .tier_config import get_effective_limits

    limits = get_effective_limits(tenant)
    if file_size_bytes > limits.max_file_size_bytes:
        limit_mb = limits.max_file_size_bytes / (1024 * 1024)
        file_mb = file_size_bytes / (1024 * 1024)
        return False, (
            f"File too large ({file_mb:.1f}MB). "
            f"Maximum file size for your plan is {limit_mb:.0f}MB."
        )
    return True, "File size OK"


def check_credits_balance(tenant) -> tuple[bool, str]:
    """Check if tenant has positive available balance.

    Available balance = wallet_balance + overdraft_limit. Aligns with
    ``Tenant.has_balance`` so guards and model truth match — in-flight
    rounds keep draining into the negative until they finish naturally,
    new rounds blocked once the overdraft floor is hit.

    Args:
        tenant: Tenant instance.

    Returns:
        (allowed, message) tuple.
    """
    if tenant.has_balance:
        return True, (
            f"Available: ¥{tenant.get_available_balance():.2f} "
            f"(wallet ¥{tenant.wallet_balance:.2f}, "
            f"overdraft ¥{tenant.overdraft_limit:.2f})"
        )
    return False, (
        f"Available balance ¥{tenant.get_available_balance():.2f} ≤ 0 "
        f"(wallet ¥{tenant.wallet_balance:.2f}, "
        f"overdraft ¥{tenant.overdraft_limit:.2f}). "
        f"Please recharge to start a new task."
    )
