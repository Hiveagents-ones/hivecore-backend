"""Serializer for POST /api/v1/skills/ (P-G.5).

Used by ECI orchestrator container to register a newly-created
SkillRelease via HTTP. Platform skills only (author=None).
"""

import re

from rest_framework import serializers

from execution.models import SkillRelease

# Error code attached to duplicate-name ValidationError. The view layer
# keys off this code (not the human-readable message) to decide 409 vs
# 400, so the message text can be edited without silently degrading the
# status-code contract used by the LLM rename-and-retry loop (P-G.5 P1).
DUPLICATE_SKILL_NAME_CODE = 'duplicate_skill_name'

# 64 lowercase/uppercase hex chars — same invariant as
# ``register_skill_release`` in
# ``orchestration/composer/skill_registry.py`` (line ~299). Centralising
# the regex here keeps the HTTP path and ORM helper in sync.
_SHA256_RE = re.compile(r'[0-9a-fA-F]{64}')


class SkillCreateSerializer(serializers.ModelSerializer):
    """Write-only serializer for skill creation by ECI container."""

    class Meta:
        model = SkillRelease
        fields = [
            'name', 'version', 'oss_key', 'sha256',
            'hivecore_type', 'hivecore_tier',
            'description_short', 'for_templates',
            'is_public',
        ]

    def validate_name(self, value):
        """Reject duplicate names — caller should rename and retry (P1).

        Raises with ``code=DUPLICATE_SKILL_NAME_CODE`` so the view can
        return 409 without relying on the message text.
        """
        if SkillRelease.objects.filter(name=value).exists():
            raise serializers.ValidationError(
                f"Skill name '{value}' already exists. "
                f"Propose a more specific name (consider scope, "
                f"version, or context) and retry.",
                code=DUPLICATE_SKILL_NAME_CODE,
            )
        return value

    def validate_sha256(self, value):
        """Require exactly 64 hex chars; normalise to lowercase.

        Mirrors the invariant enforced by ``register_skill_release``
        (the ORM-backed helper) — without this validator the HTTP path
        would silently accept garbage and downstream fetch-time
        integrity checks would be useless.
        """
        if not _SHA256_RE.fullmatch(value or ''):
            raise serializers.ValidationError(
                'sha256 must be exactly 64 hex characters'
            )
        return (value or '').lower()
