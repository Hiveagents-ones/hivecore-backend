"""Serializers for the Skill Assembly API 套 4 (Roadmap §3.2)."""
from __future__ import annotations

from rest_framework import serializers


class RecommendSkillsRequestSerializer(serializers.Serializer):
    """Input for ``POST /projects/{id}/recommend-skills/``."""

    requirement = serializers.CharField()
    target_role = serializers.CharField(default='code-backend')


class PreviewAssemblyRequestSerializer(serializers.Serializer):
    """Input for ``POST /projects/{id}/preview-assembly/``."""

    skill_ids = serializers.ListField(child=serializers.CharField())
    role = serializers.CharField(default='code-backend')


class ConfirmSkillsRequestSerializer(serializers.Serializer):
    """Input for ``POST /projects/{id}/confirm-skills/``."""

    agent_runtime_id = serializers.CharField()
    skill_ids = serializers.ListField(child=serializers.CharField())
