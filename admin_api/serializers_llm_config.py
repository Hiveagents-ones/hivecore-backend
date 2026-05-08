"""LLMConfig serializer for admin panel.

api_key / auth_token are write-only; reads only return ``api_key_set`` /
``auth_token_set`` booleans so the cleartext never leaves the server.

A row may bind to an ``LLMProfile`` (FK ``profile``); when bound, the
profile supplies provider / base_url / api_key / auth_token defaults.
The serializer also exposes ``profile_name`` for the list view.
"""
from rest_framework import serializers

from api._llm_secrets import encrypt
from api.models import LLMConfig, LLMProfile


class AdminLLMConfigSerializer(serializers.ModelSerializer):
    api_key = serializers.CharField(
        write_only=True, required=False, allow_blank=True,
    )
    auth_token = serializers.CharField(
        write_only=True, required=False, allow_blank=True,
    )
    api_key_set = serializers.SerializerMethodField()
    auth_token_set = serializers.SerializerMethodField()
    profile = serializers.PrimaryKeyRelatedField(
        queryset=LLMProfile.objects.all(),
        allow_null=True,
        required=False,
    )
    profile_name = serializers.SerializerMethodField()

    class Meta:
        model = LLMConfig
        fields = [
            "id", "purpose",
            "profile", "profile_name",
            "provider", "base_url", "model_id",
            "api_key", "auth_token",
            "api_key_set", "auth_token_set",
            "extra", "is_active", "description",
            "created_at", "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at", "profile_name"]

    def get_api_key_set(self, obj):
        return bool(obj.api_key_encrypted)

    def get_auth_token_set(self, obj):
        return bool(obj.auth_token_encrypted)

    def get_profile_name(self, obj):
        return obj.profile.name if obj.profile else None

    def create(self, validated):
        api_key = validated.pop("api_key", "")
        auth_token = validated.pop("auth_token", "")
        validated["api_key_encrypted"] = encrypt(api_key)
        validated["auth_token_encrypted"] = encrypt(auth_token)
        return super().create(validated)

    def update(self, instance, validated):
        api_key = validated.pop("api_key", None)
        auth_token = validated.pop("auth_token", None)
        if api_key:
            instance.api_key_encrypted = encrypt(api_key)
        if auth_token:
            instance.auth_token_encrypted = encrypt(auth_token)
        for k, v in validated.items():
            setattr(instance, k, v)
        instance.save()
        return instance
