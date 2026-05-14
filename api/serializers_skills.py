"""Serializers for the skill catalog API (P-G.4 Task 3).

Kept in a sibling module rather than a ``serializers/`` subpackage to
avoid restructuring the existing 1k-line ``api/serializers.py`` (which is
re-exported across the codebase via ``from api.serializers import ...``).
"""
from rest_framework import serializers

from execution.models import SkillRelease


class SkillCatalogSerializer(serializers.ModelSerializer):
    """Read-only serializer for the skill catalog endpoint.

    Exposes only fields safe + useful for the proposal UI. Hides OSS
    keys, sha256, and other operational fields.
    """

    is_platform = serializers.SerializerMethodField()

    class Meta:
        model = SkillRelease
        fields = [
            'id', 'name', 'version', 'tier',
            'hivecore_type', 'hivecore_tier',
            'description_short', 'est_cost_cny',
            'for_templates', 'is_platform',
        ]
        read_only_fields = fields

    def get_is_platform(self, obj: SkillRelease) -> bool:
        """True for platform-provided skills (no author, no tenant).

        Task 1 review renamed the FK to ``author_user`` so the auto-generated
        column is ``author_user_id`` (single ``_id`` suffix). Source:
        ``execution/models.py:1311`` for ``author_user`` and
        ``execution/models.py:1303`` for ``created_by_tenant``.
        """
        return obj.author_user_id is None and obj.created_by_tenant_id is None
