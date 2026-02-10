"""
Admin API permissions.

All admin endpoints require is_staff=True (Django admin user).
"""

from rest_framework.permissions import BasePermission


class IsAdminUser(BasePermission):
    """Allow access only to admin users (is_staff=True).

    This permission is used for all admin_api endpoints.
    It bypasses tenant isolation since admin operates cross-tenant.
    """

    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and request.user.is_staff
        )
