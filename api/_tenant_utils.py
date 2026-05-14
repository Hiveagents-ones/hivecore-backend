"""Shared tenant resolution helper for API viewsets (P-G.4).

The codebase has two paths to derive the active tenant from a request:

1. ``request.tenant`` is set by ``tenants.middleware.TenantMiddleware`` for
   browser sessions / API-key flows. Most production reads come this way.
2. For DRF ``force_authenticate`` test flows (and any future auth that
   doesn't go through that middleware), fall back to the user's
   ``tenant_profile`` reverse relation (the ``related_name`` on
   ``tenants.models.TenantUser.user`` -- see ``tenants/models.py:201``).

Returns ``None`` for un-tenanted callers (e.g. superusers, anonymous);
viewsets must handle that case explicitly.
"""

from __future__ import annotations


def resolve_tenant(request):
    """Return the active tenant for ``request``, or ``None``.

    Args:
        request:
            The DRF/Django request object.

    Returns:
        :class:`tenants.models.Tenant` or ``None`` when the caller has
        no tenant association.
    """
    tenant = getattr(request, 'tenant', None)
    if tenant is not None:
        return tenant
    user = getattr(request, 'user', None)
    if user is None or not getattr(user, 'is_authenticated', False):
        return None
    profile = getattr(user, 'tenant_profile', None)
    return getattr(profile, 'tenant', None)
