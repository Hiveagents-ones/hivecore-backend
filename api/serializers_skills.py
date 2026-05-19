"""Serializers for the skill catalog API (P-G.4 Task 3).

Kept in a sibling module rather than a ``serializers/`` subpackage to
avoid restructuring the existing 1k-line ``api/serializers.py`` (which is
re-exported across the codebase via ``from api.serializers import ...``).
"""
from rest_framework import serializers

from execution.models import SkillRelease


class SkillCatalogSerializer(serializers.ModelSerializer):
    """Read-only serializer for the skill catalog endpoint.

    Exposes fields useful for both the proposal UI and the R4 LLM's
    catalog-vs-create decision. Hides OSS keys, sha256, and other
    operational fields.

    ``quality_score`` / ``preview_md`` / ``test_run_summary`` /
    ``scenarios_dump`` are surfaced so R4 LLM can prefer high-quality
    experimental skills over creating yet another duplicate.
    """

    is_platform = serializers.SerializerMethodField()

    class Meta:
        model = SkillRelease
        fields = [
            'id', 'name', 'version', 'tier',
            'hivecore_type', 'hivecore_tier',
            'description_short', 'est_cost_cny',
            'for_templates', 'is_platform',
            # Phase 2 stage-2 redesign: surface evaluation metadata so
            # consumers (UI, R4 LLM) can pick based on quality.
            'quality_score', 'preview_md',
            'test_run_summary', 'scenarios_dump',
            'evaluated_at',
        ]
        read_only_fields = fields

    def get_is_platform(self, obj: SkillRelease) -> bool:
        """True for platform-provided skills.

        Delegates to :attr:`SkillRelease.is_platform` so the predicate
        (no ``author_user`` AND no ``created_by_tenant``) has a single
        definition shared with the proposal builder.
        """
        return obj.is_platform
