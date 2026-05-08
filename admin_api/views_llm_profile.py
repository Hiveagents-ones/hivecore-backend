"""LLMProfile admin viewset."""
from django.db.models import ProtectedError
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response

from api._llm_secrets import decrypt
from api.models import LLMProfile

from .serializers_llm_profile import AdminLLMProfileSerializer


class LLMProfileViewSet(viewsets.ModelViewSet):
    """CRUD for LLMProfile + connectivity test."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminLLMProfileSerializer
    queryset = LLMProfile.objects.all()
    filterset_fields = ["provider"]
    search_fields = ["name", "provider", "base_url"]
    ordering_fields = ["name", "updated_at"]
    ordering = ["name"]

    def perform_destroy(self, instance):
        try:
            instance.delete()
        except ProtectedError:
            raise ValidationError(
                {
                    "detail": (
                        f"该 Profile 仍被 {instance.configs.count()} 条 "
                        "LLMConfig 引用,请先把它们改绑其他 profile 或解绑。"
                    ),
                },
            )

    @action(detail=True, methods=["post"])
    def test(self, request, pk=None):
        """Ping the configured base_url with the profile's key.

        Uses the same shape detection as ``LLMConfigViewSet.test`` —
        chat-completions / Anthropic messages / embeddings.
        """
        prof: LLMProfile = self.get_object()
        api_key = (
            decrypt(bytes(prof.api_key_encrypted))
            if prof.api_key_encrypted else ""
        )
        if not api_key:
            return Response(
                {"ok": False, "status": None, "detail": "api_key not set"},
                status=400,
            )

        try:
            import httpx
        except ImportError:
            return Response(
                {"ok": False, "status": None, "detail": "httpx not installed"},
                status=500,
            )

        model = prof.default_model_id or "qwen3.5-plus"
        try:
            if "embedding" in (prof.provider or "").lower() or "siliconflow" in (prof.base_url or "").lower():
                resp = httpx.post(
                    f"{prof.base_url.rstrip('/')}/embeddings",
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json={"model": model, "input": "ping"},
                    timeout=10,
                )
            elif "anthropic" in (prof.base_url or "").lower():
                resp = httpx.post(
                    f"{prof.base_url.rstrip('/')}/v1/messages",
                    headers={
                        "x-api-key": api_key,
                        "anthropic-version": "2023-06-01",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": model, "max_tokens": 1,
                        "messages": [{"role": "user", "content": "ping"}],
                    },
                    timeout=15,
                )
            else:
                resp = httpx.post(
                    f"{prof.base_url.rstrip('/')}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": model, "max_tokens": 1,
                        "messages": [{"role": "user", "content": "ping"}],
                    },
                    timeout=15,
                )
        except Exception as exc:
            return Response(
                {"ok": False, "status": None, "detail": str(exc)[:300]},
                status=502,
            )

        ok = 200 <= resp.status_code < 300
        return Response(
            {
                "ok": ok,
                "status": resp.status_code,
                "detail": resp.text[:300],
            },
            status=200 if ok else 502,
        )
