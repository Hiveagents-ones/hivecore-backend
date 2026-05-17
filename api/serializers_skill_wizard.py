"""Serializers for the Skill Wizard (G5 API 套 1)."""
from rest_framework import serializers

from execution.models import SkillCreatorSession


class SkillCreatorSessionSerializer(serializers.ModelSerializer):
    class Meta:
        model = SkillCreatorSession
        fields = [
            'id', 'status', 'history', 'materials',
            'draft_metadata', 'draft_skill_md_body',
            'published_skill_release', 'test_run_summary',
            'created_at', 'updated_at',
        ]
        read_only_fields = [
            'id', 'created_at', 'updated_at',
            'published_skill_release', 'test_run_summary',
        ]


class SkillCreatorTurnSerializer(serializers.Serializer):
    message = serializers.CharField(max_length=10000)


class SkillCreatorPublishSerializer(serializers.Serializer):
    version = serializers.CharField(max_length=64, default='v1')
    is_public = serializers.BooleanField(default=False)
