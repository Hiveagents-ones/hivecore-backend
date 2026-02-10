"""
Admin API models.
"""

from django.conf import settings
from django.db import models


class AdminUserProfile(models.Model):
    """Track admin-specific flags for users.

    Stores must_change_password flag to force password reset on first login.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='admin_profile',
    )
    must_change_password = models.BooleanField(default=False)

    class Meta:
        db_table = 'admin_user_profile'

    def __str__(self):
        return f"{self.user.username} (change_pw={self.must_change_password})"
