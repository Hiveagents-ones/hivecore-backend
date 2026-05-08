"""LLMConfig admin viewset."""
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response

from api._llm_secrets import decrypt
from api.models import LLMConfig

from .serializers_llm_config import AdminLLMConfigSerializer


class LLMConfigViewSet(viewsets.ModelViewSet):
    """CRUD for LLMConfig + connectivity test."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminLLMConfigSerializer
    queryset = LLMConfig.objects.all()
    filterset_fields = ["purpose", "provider", "is_active"]
    search_fields = ["purpose", "provider", "model_id", "base_url"]
    ordering_fields = ["purpose", "updated_at"]
    ordering = ["purpose"]

    @action(detail=True, methods=["post"])
    def test(self, request, pk=None):
        """Issue a tiny request against the configured base_url to verify
        api_key + base_url + model are reachable.

        Returns ``{"ok": bool, "status": int|None, "detail": str}``.
        """
        cfg: LLMConfig = self.get_object()
        api_key = (
            decrypt(bytes(cfg.api_key_encrypted))
            if cfg.api_key_encrypted else ""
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

        try:
            if cfg.purpose == "agent_embedding":
                resp = httpx.post(
                    f"{cfg.base_url.rstrip('/')}/embeddings",
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": cfg.model_id or "BAAI/bge-large-zh-v1.5",
                        "input": "ping",
                    },
                    timeout=10,
                )
            elif cfg.purpose == "image_generation":
                # MINIMAX has no cheap "ping"; just hit base URL with auth.
                resp = httpx.get(
                    cfg.base_url.rstrip("/"),
                    headers={"Authorization": f"Bearer {api_key}"},
                    timeout=10,
                )
            elif "anthropic" in cfg.base_url.lower():
                resp = httpx.post(
                    f"{cfg.base_url.rstrip('/')}/v1/messages",
                    headers={
                        "x-api-key": api_key,
                        "anthropic-version": "2023-06-01",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": cfg.model_id,
                        "max_tokens": 1,
                        "messages": [{"role": "user", "content": "ping"}],
                    },
                    timeout=15,
                )
            else:
                resp = httpx.post(
                    f"{cfg.base_url.rstrip('/')}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": cfg.model_id,
                        "max_tokens": 1,
                        "messages": [{"role": "user", "content": "ping"}],
                    },
                    timeout=15,
                )
        except Exception as exc:
            return Response(
                {
                    "ok": False,
                    "status": None,
                    "detail": str(exc)[:300],
                },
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
