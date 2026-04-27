"""Tier configuration for HiveCore subscription plans.

Defines quota limits and feature flags for each subscription tier.
"""

from dataclasses import dataclass, replace

_GB = 1024 * 1024 * 1024
_MB = 1024 * 1024


@dataclass(frozen=True)
class TierLimits:
    """Immutable configuration for a subscription tier.

    Args:
        max_concurrent_tasks (`int`):
            Maximum simultaneous running execution rounds.
        max_projects (`int`):
            Maximum number of projects. 0 means unlimited.
        max_storage_bytes (`int`):
            Maximum total file storage in bytes.
        max_file_size_bytes (`int`):
            Maximum single file upload size in bytes.
        max_agents_per_project (`int`):
            Maximum agents assignable to a single project.
        registration_credits (`int`):
            One-time credits granted on sign-up.
        credits_per_month (`int`):
            Credits granted per subscription month at purchase time.
            Total grant = months purchased × credits_per_month, paid out
            in one transaction. Credits never expire (only the tier's
            functional benefits do, gated by pro_expires_at / max_expires_at).
        has_video_generation (`bool`):
            Access to video generation tools.
        has_music_generation (`bool`):
            Access to music generation tools.
        has_private_projects (`bool`):
            Ability to create private projects.
        has_export (`bool`):
            Ability to export project deliverables.
        has_api_access (`bool`):
            Ability to use API key authentication.
        has_priority_queue (`bool`):
            Tasks routed to priority execution queue.
        has_usage_analytics (`bool`):
            Access to detailed usage analytics.
        has_supporter_badge (`bool`):
            Supporter badge displayed on profile.
        has_early_access (`bool`):
            Early access to new features.
        has_direct_feedback (`bool`):
            Direct feedback channel access.
        has_supporter_wall (`bool`):
            Listed on supporter wall.
        support_response_hours (`int`):
            Maximum support response time in hours. 0 means no ticket support.
    """

    max_concurrent_tasks: int
    max_projects: int
    max_storage_bytes: int
    max_file_size_bytes: int
    max_agents_per_project: int
    registration_credits: int
    credits_per_month: int
    has_video_generation: bool
    has_music_generation: bool
    has_private_projects: bool
    has_export: bool
    has_api_access: bool
    has_priority_queue: bool
    has_usage_analytics: bool
    has_supporter_badge: bool
    has_early_access: bool
    has_direct_feedback: bool
    has_supporter_wall: bool
    support_response_hours: int


_TIER_MAP: dict[str, TierLimits] = {
    "free": TierLimits(
        max_concurrent_tasks=1,
        max_projects=3,
        max_storage_bytes=2 * _GB,
        max_file_size_bytes=10 * _MB,
        max_agents_per_project=5,
        registration_credits=100,
        credits_per_month=0,
        has_video_generation=False,
        has_music_generation=False,
        has_private_projects=False,
        has_export=False,
        has_api_access=False,
        has_priority_queue=False,
        has_usage_analytics=False,
        has_supporter_badge=False,
        has_early_access=False,
        has_direct_feedback=False,
        has_supporter_wall=False,
        support_response_hours=0,
    ),
    "pro": TierLimits(
        max_concurrent_tasks=3,
        max_projects=20,
        max_storage_bytes=10 * _GB,
        max_file_size_bytes=50 * _MB,
        max_agents_per_project=10,
        registration_credits=100,
        credits_per_month=500,
        has_video_generation=True,
        has_music_generation=True,
        has_private_projects=True,
        has_export=True,
        has_api_access=True,
        has_priority_queue=False,
        has_usage_analytics=False,
        has_supporter_badge=False,
        has_early_access=False,
        has_direct_feedback=False,
        has_supporter_wall=False,
        support_response_hours=48,
    ),
    "max": TierLimits(
        max_concurrent_tasks=10,
        max_projects=0,
        max_storage_bytes=50 * _GB,
        max_file_size_bytes=200 * _MB,
        max_agents_per_project=20,
        registration_credits=100,
        credits_per_month=2000,
        has_video_generation=True,
        has_music_generation=True,
        has_private_projects=True,
        has_export=True,
        has_api_access=True,
        has_priority_queue=True,
        has_usage_analytics=True,
        has_supporter_badge=False,
        has_early_access=False,
        has_direct_feedback=False,
        has_supporter_wall=False,
        support_response_hours=24,
    ),
}


# Supporter status is orthogonal to tier. These flags are merged on top of
# the base TierLimits whenever tenant.is_supporter is True.
SUPPORTER_OVERLAY = {
    'has_supporter_badge': True,
    'has_early_access': True,
    'has_direct_feedback': True,
    'has_supporter_wall': True,
}


def get_effective_limits(tenant) -> TierLimits:
    """Return effective limits for a tenant: base tier + supporter overlay.

    Args:
        tenant (`Tenant`):
            Tenant instance with effective_tier and is_supporter properties.

    Returns:
        `TierLimits`:
            Base limits derived from tenant.effective_tier, with
            SUPPORTER_OVERLAY merged when tenant.is_supporter is True.
    """
    base = get_tier_limits(tenant.effective_tier)
    if tenant.is_supporter:
        return replace(base, **SUPPORTER_OVERLAY)
    return base


def get_tier_limits(tier: str) -> TierLimits:
    """Get quota limits for a subscription tier (string-based).

    Args:
        tier (`str`):
            Tier name: 'free', 'pro', or 'max'.

    Returns:
        `TierLimits`:
            The tier's quota configuration.

    Raises:
        ValueError:
            If tier is not in _TIER_MAP.
    """
    if tier not in _TIER_MAP:
        raise ValueError(f"Unknown tier: {tier!r}. Valid: {list(_TIER_MAP)}")
    return _TIER_MAP[tier]
