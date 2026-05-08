"""LLMProfile serializer for admin panel.

Same secret-handling pattern as the LLMConfig serializer:
api_key/auth_token are write-only; reads expose ``api_key_set`` /
``auth_token_set`` booleans.
"""
from rest_framework import serializers

from api._llm_secrets import encrypt
from api.models import LLMProfile


class AdminLLMProfileSerializer(serializers.ModelSerializer):
    api_key = serializers.CharField(
        write_only=True, required=False, allow_blank=True,
    )
    auth_token = serializers.CharField(
        write_only=True, required=False, allow_blank=True,
    )
    api_key_set = serializers.SerializerMethodField()
    auth_token_set = serializers.SerializerMethodField()
    config_count = serializers.SerializerMethodField()

    class Meta:
        model = LLMProfile
        fields = [
            "id", "name", "provider", "base_url", "default_model_id",
            "api_key", "auth_token",
            "api_key_set", "auth_token_set",
            "extra", "description",
            "config_count",
            "created_at", "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at", "config_count"]

    def get_api_key_set(self, obj):
        return bool(obj.api_key_encrypted)

    def get_auth_token_set(self, obj):
        return bool(obj.auth_token_encrypted)

    def get_config_count(self, obj):
        return obj.configs.count()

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
