"""Serializers for /api/v1/personas/ catalog (Phase B Task 3)."""
from rest_framework import serializers

from execution.models import PersonaProfile


class PersonaProfileSerializer(serializers.ModelSerializer):
    """Read-only catalog serializer for PersonaProfile rows."""

    class Meta:
        model = PersonaProfile
        fields = [
            'persona_id',
            'name',
            'description_short',
            'body_markdown',
            'tags',
            'tier',
            'created_at',
            'updated_at',
        ]
        read_only_fields = fields
