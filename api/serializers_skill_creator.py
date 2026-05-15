"""Serializer for POST /api/v1/skills/ (P-G.5).

Used by ECI orchestrator container to register a newly-created
SkillRelease via HTTP. Platform skills only (author=None).
"""

from rest_framework import serializers

from execution.models import SkillRelease


class SkillCreateSerializer(serializers.ModelSerializer):
    """Write-only serializer for skill creation by ECI container."""

    class Meta:
        model = SkillRelease
        fields = [
            'name', 'version', 'oss_key', 'sha256',
            'hivecore_type', 'hivecore_tier',
            'description_short', 'for_templates',
        ]

    def validate_name(self, value):
        """Reject duplicate names — caller should rename and retry (P1)."""
        if SkillRelease.objects.filter(name=value).exists():
            raise serializers.ValidationError(
                f"Skill name '{value}' already exists. "
                f"Propose a more specific name (consider scope, "
                f"version, or context) and retry."
            )
        return value
