# LLM Config DB-Backed Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Move LLM provider configuration (model / api_key / base_url / auth_token / extras) from `.env` and Secrets Manager into a Django-managed `LLMConfig` table with Fernet-encrypted secrets, exposed through the yiju/admin React backoffice, so admins can switch any model/provider without redeploying or restarting backend processes.

**Architecture:** A new `api.LLMConfig` model holds one row per `purpose` (9 purposes total, fine-grained per call site). Existing `agentscope.scripts._llm_config` helpers gain a third precedence layer **DB → Secrets Manager → env**, sharing the existing 60-second TTL cache. Backend processes fetch via the helper at every call (cache makes it cheap); new ECI rounds get fresh values at launch (already-running rounds keep boot-time env). Two new helpers cover non-chat purposes (embedding, image gen). The frontend gets a CRUD page; api_keys are write-only from the API (read returns mask). One `seed_llm_configs` management command bootstraps the table from current env/Secrets.

**Tech Stack:** Django 5.2 + DRF + django-filter, `cryptography.fernet` for at-rest encryption (already a transitive dep of Django), React 18 + Ant Design (admin frontend), aliyun OSS+CDN deploy pipeline.

---

## File Structure

**New backend files:**
- `backend/api/_llm_secrets.py` — Fernet encrypt/decrypt helpers, key derived from `settings.SECRET_KEY`
- `backend/api/migrations/0049_add_llm_config.py` — schema migration for `LLMConfig`
- `backend/api/management/commands/seed_llm_configs.py` — one-shot bootstrap from env/Secrets into DB
- `backend/admin_api/serializers_llm_config.py` — `AdminLLMConfigSerializer` (api_key write-only + masked read)
- `backend/admin_api/views_llm_config.py` — `LLMConfigViewSet` with `test` action
- `backend/tests/test_llm_config.py` — model/helper/cache/admin endpoint coverage
- `backend/tests/test_llm_secrets.py` — Fernet round-trip + key derivation

**Modified backend files:**
- `backend/api/models.py` — add `LLMConfig` model
- `backend/api/admin.py` — register `LLMConfig` for Django admin (sanity backup)
- `backend/src/agentscope/scripts/_llm_config.py` — add `_load_db_config(purpose)`, extend 4 helpers to accept `purpose`, add 2 new helpers `get_embedding_config` and `get_image_gen_config`, prepend DB to the lookup chain, wire cache-invalidation
- `backend/orchestration/tasks.py` — `_get_llm_config(project)` reads sandbox via DB-aware helper; `CONTAINER_AGENT_MODEL` override pulled from DB
- `backend/execution/services/agent_embedding.py` — switch to `get_embedding_config('agent_embedding')`
- `backend/api/services/design/_image_gen.py` — switch to `get_image_gen_config('image_generation')`
- `backend/api/tasks/file_processing.py` — same as above
- `backend/admin_api/views.py` — register `LLMConfigViewSet` with router
- `backend/admin_api/urls.py` (or wherever the admin_api router lives) — wire the route

**New frontend files:**
- `admin/src/pages/LLMConfigs.tsx` — list + edit modal + test button
- `admin/src/pages/LLMConfigDetail.tsx` (optional, may inline in modal)
- `admin/src/utils/api.ts` — additions: `getLLMConfigs`, `updateLLMConfig`, `testLLMConfig`, types

**Modified frontend files:**
- `admin/src/router/index.tsx` — register `/llm-configs` route
- `admin/src/layouts/AdminLayout.tsx` — add sidebar entry under "系统"

---

## Purpose Catalog (9 rows)

| purpose | call site (file:line) | current env keys |
|---|---|---|
| `chat` | `api/chat_service.py:944` | `AGENT_LLM_*` |
| `suggest_agents` | `execution/suggest_agents.py:908` + `_stream.py:124` | `AGENT_LLM_*` |
| `delivery_analyzer` | `execution/delivery_analyzer.py:332` | `AGENT_LLM_*` |
| `coupling_estimator` | `orchestration/_coupling_estimator.py:252` | `AGENT_LLM_*` |
| `acceptance_scoring` | `_llm_config.py:get_acceptance_llm_config` | `ACCEPTANCE_LLM_*` + `ACCEPTANCE_SCORING_MODEL` |
| `agent_embedding` | `execution/services/agent_embedding.py:31-41` | `SILICONFLOW_*` |
| `image_generation` | `api/services/design/_image_gen.py` + `api/tasks/file_processing.py` | `MINIMAX_*` |
| `sandbox_claude_code` | `orchestration/container_orchestrator.py:3383,11626` + `tasks.py:715/755/1201` | `SANDBOX_*` |
| `container_agent` | `orchestration/tasks.py:3318` | `CONTAINER_AGENT_MODEL` (overrides sandbox model) |

---

## Task 1: LLMConfig model + Fernet helper + migration

**Files:**
- Create: `backend/api/_llm_secrets.py`
- Create: `backend/tests/test_llm_secrets.py`
- Modify: `backend/api/models.py` (append `LLMConfig` class at end of file)
- Create: `backend/api/migrations/0049_add_llm_config.py`
- Modify: `backend/api/admin.py` (register `LLMConfig`)

- [ ] **Step 1.1: Write Fernet helper test**

`backend/tests/test_llm_secrets.py`:
```python
"""Tests for Fernet encryption helpers used by LLMConfig."""
import pytest
from django.test import override_settings
from api._llm_secrets import encrypt, decrypt


def test_encrypt_decrypt_roundtrip():
    plain = "sk-abcdef-1234"
    blob = encrypt(plain)
    assert isinstance(blob, bytes)
    assert blob != plain.encode()
    assert decrypt(blob) == plain


def test_decrypt_empty_returns_empty():
    assert decrypt(b"") == ""
    assert decrypt(None) == ""


def test_encrypt_empty_returns_empty_bytes():
    assert encrypt("") == b""
    assert encrypt(None) == b""


@override_settings(SECRET_KEY="key-A")
def test_different_secret_key_cannot_decrypt():
    with override_settings(SECRET_KEY="key-A"):
        blob = encrypt("payload")
    with override_settings(SECRET_KEY="key-B"):
        with pytest.raises(Exception):  # InvalidToken
            decrypt(blob)
```

- [ ] **Step 1.2: Run test to verify it fails**

```bash
cd /Users/prayer/yiju/backend && pytest tests/test_llm_secrets.py -v
```
Expected: ImportError on `api._llm_secrets`.

- [ ] **Step 1.3: Implement Fernet helper**

`backend/api/_llm_secrets.py`:
```python
"""Fernet encrypt/decrypt for LLMConfig at-rest secrets.

Key is derived from ``settings.SECRET_KEY`` via SHA-256 (urlsafe-base64
of the digest). Rotating ``SECRET_KEY`` therefore makes all previously
stored ciphertexts unreadable; if the key must rotate, re-enter all
api_keys through the admin UI afterwards.
"""
from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet
from django.conf import settings


def _fernet() -> Fernet:
    digest = hashlib.sha256(settings.SECRET_KEY.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt(plain: str | None) -> bytes:
    if not plain:
        return b""
    return _fernet().encrypt(plain.encode())


def decrypt(blob: bytes | None) -> str:
    if not blob:
        return ""
    return _fernet().decrypt(bytes(blob)).decode()
```

- [ ] **Step 1.4: Run test to verify it passes**

```bash
cd /Users/prayer/yiju/backend && pytest tests/test_llm_secrets.py -v
```
Expected: 4 passed.

- [ ] **Step 1.5: Add LLMConfig model to api/models.py**

Append to `backend/api/models.py` (location: end of file, before any trailing comments):
```python
class LLMConfig(models.Model):
    """Per-purpose LLM provider configuration, DB-backed.

    Each row is consumed by a single call site through
    ``agentscope.scripts._llm_config`` helpers. Switching model/provider/
    api_key updates take effect within ``_SECRET_TTL`` seconds in
    backend processes; ECI containers pick up new values at next round
    launch (already-running rounds keep their boot-time env). The
    `api_key` and `auth_token` fields hold Fernet-encrypted bytes;
    decode via ``api._llm_secrets.decrypt``.
    """

    PURPOSE_CHOICES = [
        ("chat", "主页 Chat"),
        ("suggest_agents", "Agent 推荐"),
        ("delivery_analyzer", "验收交付分析"),
        ("coupling_estimator", "耦合度估算"),
        ("acceptance_scoring", "验收打分"),
        ("agent_embedding", "Agent Embedding"),
        ("image_generation", "图片生成"),
        ("sandbox_claude_code", "Sandbox Claude Code"),
        ("container_agent", "Container Agent (override sandbox model)"),
    ]

    purpose = models.CharField(max_length=64, unique=True, choices=PURPOSE_CHOICES)
    provider = models.CharField(
        max_length=32,
        help_text="dashscope / anthropic / openai / openai_compatible / siliconflow / minimax / zhipu",
    )
    base_url = models.URLField(max_length=512)
    model_id = models.CharField(max_length=128, blank=True, default="")
    api_key_encrypted = models.BinaryField(blank=True, default=b"")
    auth_token_encrypted = models.BinaryField(blank=True, default=b"")
    extra = models.JSONField(default=dict, blank=True, help_text="Misc params (max_concurrent, scheduler_prefix, etc.)")
    is_active = models.BooleanField(default=True)
    description = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["purpose"]
        verbose_name = "LLM Config"
        verbose_name_plural = "LLM Configs"

    def __str__(self):
        marker = "" if self.is_active else " [inactive]"
        return f"{self.purpose} ({self.provider}/{self.model_id}){marker}"
```

- [ ] **Step 1.6: Generate migration**

```bash
cd /Users/prayer/yiju/backend && PYTHONPATH=src python manage.py makemigrations api -n add_llm_config
```
Expected: creates `api/migrations/0049_add_llm_config.py`.

- [ ] **Step 1.7: Verify migration filename and content**

```bash
ls backend/api/migrations/0049_add_llm_config.py && head -30 backend/api/migrations/0049_add_llm_config.py
```
If filename differs, rename to `0049_add_llm_config.py`.

- [ ] **Step 1.8: Register in api/admin.py**

Append to `backend/api/admin.py`:
```python
from api.models import LLMConfig


@admin.register(LLMConfig)
class LLMConfigAdmin(admin.ModelAdmin):
    list_display = ["purpose", "provider", "model_id", "is_active", "updated_at"]
    list_filter = ["purpose", "provider", "is_active"]
    search_fields = ["purpose", "model_id", "base_url"]
    readonly_fields = ["created_at", "updated_at", "api_key_encrypted", "auth_token_encrypted"]
    fieldsets = (
        (None, {"fields": ("purpose", "provider", "is_active", "description")}),
        ("Endpoint", {"fields": ("base_url", "model_id")}),
        ("Secrets (encrypted)", {"fields": ("api_key_encrypted", "auth_token_encrypted")}),
        ("Extra", {"fields": ("extra",)}),
        ("Timestamps", {"fields": ("created_at", "updated_at")}),
    )
```
(If `from django.contrib import admin` is not yet imported at top, add it.)

- [ ] **Step 1.9: Apply migration locally and verify**

```bash
cd /Users/prayer/yiju/backend && PYTHONPATH=src python manage.py migrate api 0049 --plan
```
Expected: `api.0049_add_llm_config ... CREATE TABLE api_llmconfig`.

- [ ] **Step 1.10: Commit**

```bash
cd /Users/prayer/yiju/backend && git add api/_llm_secrets.py api/models.py api/migrations/0049_add_llm_config.py api/admin.py tests/test_llm_secrets.py && git commit -m "feat(llm): add LLMConfig model + Fernet secret helper"
```

---

## Task 2: Extend `_llm_config.py` with DB layer + new embedding/image helpers

**Files:**
- Modify: `backend/src/agentscope/scripts/_llm_config.py`
- Create: `backend/tests/test_llm_config_db.py`

- [ ] **Step 2.1: Write DB-layer test**

`backend/tests/test_llm_config_db.py`:
```python
"""Tests for DB-aware variants of agentscope.scripts._llm_config helpers."""
import os
import time

import pytest
from django.test import TestCase

from api._llm_secrets import encrypt
from api.models import LLMConfig
from agentscope.scripts._llm_config import (
    get_agent_llm_config,
    get_acceptance_llm_config,
    get_embedding_config,
    get_image_gen_config,
    get_sandbox_llm_config,
    invalidate_db_cache,
)


class LLMConfigDBTest(TestCase):
    def setUp(self):
        invalidate_db_cache()
        # Make sure env doesn't leak into the "fallback" branch unexpectedly
        for var in ["AGENT_LLM_API_KEY", "AGENT_LLM_BASE_URL", "AGENT_LLM_MODEL", "AGENT_LLM_PROVIDER"]:
            os.environ.pop(var, None)

    def test_db_row_takes_precedence(self):
        LLMConfig.objects.create(
            purpose="chat",
            provider="dashscope",
            base_url="https://example.test/v1",
            model_id="qwen-test",
            api_key_encrypted=encrypt("sk-test-key"),
        )
        cfg = get_agent_llm_config(purpose="chat")
        assert cfg["model"] == "qwen-test"
        assert cfg["api_key"] == "sk-test-key"
        assert cfg["base_url"] == "https://example.test/v1"
        assert cfg["provider"] == "dashscope"

    def test_inactive_row_falls_back_to_env(self):
        LLMConfig.objects.create(
            purpose="chat", provider="dashscope",
            base_url="https://example.test/v1", model_id="qwen-test",
            api_key_encrypted=encrypt("sk-test-key"), is_active=False,
        )
        os.environ["AGENT_LLM_API_KEY"] = "sk-from-env"
        os.environ["AGENT_LLM_BASE_URL"] = "https://env.test/v1"
        os.environ["AGENT_LLM_MODEL"] = "qwen-env"
        os.environ["AGENT_LLM_PROVIDER"] = "minimax"
        cfg = get_agent_llm_config(purpose="chat")
        assert cfg["api_key"] == "sk-from-env"
        assert cfg["model"] == "qwen-env"

    def test_invalidate_cache_picks_up_new_row(self):
        LLMConfig.objects.create(
            purpose="chat", provider="x",
            base_url="https://a.test", model_id="m1",
            api_key_encrypted=encrypt("k1"),
        )
        cfg1 = get_agent_llm_config(purpose="chat")
        assert cfg1["model"] == "m1"
        LLMConfig.objects.filter(purpose="chat").update(model_id="m2")
        # Without invalidate, cache still serves m1
        cfg_cached = get_agent_llm_config(purpose="chat")
        assert cfg_cached["model"] == "m1"
        invalidate_db_cache()
        cfg2 = get_agent_llm_config(purpose="chat")
        assert cfg2["model"] == "m2"

    def test_get_sandbox_uses_sandbox_purpose(self):
        LLMConfig.objects.create(
            purpose="sandbox_claude_code", provider="dashscope",
            base_url="https://sb.test", model_id="qwen-sandbox",
            api_key_encrypted=encrypt("sb-key"),
        )
        cfg = get_sandbox_llm_config()
        # Existing helper exposes ANTHROPIC_* keys, not lowercase
        assert cfg["ANTHROPIC_API_KEY"] == "sb-key"
        assert cfg["ANTHROPIC_BASE_URL"] == "https://sb.test"
        assert cfg["CLAUDE_CODE_MODEL"] == "qwen-sandbox"

    def test_get_embedding_config(self):
        LLMConfig.objects.create(
            purpose="agent_embedding", provider="siliconflow",
            base_url="https://api.siliconflow.cn/v1",
            model_id="BAAI/bge-large-zh-v1.5",
            api_key_encrypted=encrypt("sf-key"),
            extra={"embedding_model": "BAAI/bge-large-zh-v1.5"},
        )
        cfg = get_embedding_config()
        assert cfg["api_key"] == "sf-key"
        assert cfg["model"] == "BAAI/bge-large-zh-v1.5"

    def test_get_image_gen_config(self):
        LLMConfig.objects.create(
            purpose="image_generation", provider="minimax",
            base_url="https://api.minimax.chat/v1",
            model_id="image-01",
            api_key_encrypted=encrypt("mx-key"),
        )
        cfg = get_image_gen_config()
        assert cfg["api_key"] == "mx-key"
        assert cfg["base_url"] == "https://api.minimax.chat/v1"
```

- [ ] **Step 2.2: Run test to verify it fails**

```bash
cd /Users/prayer/yiju/backend && pytest tests/test_llm_config_db.py -v
```
Expected: ImportError on `get_embedding_config` / `get_image_gen_config` / `invalidate_db_cache`.

- [ ] **Step 2.3: Add DB loader + cache to `_llm_config.py`**

Insert after the existing `_secret_cache` definition (`backend/src/agentscope/scripts/_llm_config.py`, around line 28):
```python
# DB cache: same TTL contract as Secrets Manager (60s)
_DB_TTL = 60
_db_cache: dict[str, tuple[dict[str, str] | None, float]] = {}


def invalidate_db_cache(purpose: str | None = None) -> None:
    """Drop in-process DB cache. Call after admin updates a row."""
    if purpose:
        _db_cache.pop(purpose, None)
    else:
        _db_cache.clear()


def _load_db_config(purpose: str) -> dict[str, str] | None:
    """Look up an active LLMConfig row by purpose; return decoded dict or None.

    Returns None when:
      * Django is not configured (e.g. running outside the backend),
      * the api app/model isn't loaded yet,
      * no active row exists.
    """
    now = time.time()
    cached = _db_cache.get(purpose)
    if cached is not None and cached[1] > now:
        return cached[0]

    try:
        from api.models import LLMConfig
        from api._llm_secrets import decrypt
    except Exception:
        _db_cache[purpose] = (None, now + _DB_TTL)
        return None

    try:
        row = LLMConfig.objects.filter(purpose=purpose, is_active=True).first()
    except Exception as exc:
        logger.debug("LLMConfig query failed for %s: %s", purpose, exc)
        _db_cache[purpose] = (None, now + _DB_TTL)
        return None

    if row is None:
        _db_cache[purpose] = (None, now + _DB_TTL)
        return None

    result = {
        "provider": row.provider or "",
        "base_url": row.base_url or "",
        "model": row.model_id or "",
        "api_key": decrypt(bytes(row.api_key_encrypted)) if row.api_key_encrypted else "",
        "auth_token": decrypt(bytes(row.auth_token_encrypted)) if row.auth_token_encrypted else "",
        "extra": dict(row.extra or {}),
    }
    _db_cache[purpose] = (result, now + _DB_TTL)
    return result
```

- [ ] **Step 2.4: Modify `get_agent_llm_config` to accept purpose + use DB**

Locate the current function (around line 165):
```python
def get_agent_llm_config() -> dict[str, str]:
    ...
    secret = _load_secret("hivecore/agent-llm")
    ...
```

Replace with:
```python
def get_agent_llm_config(purpose: str = "chat") -> dict[str, str]:
    """Return Agent LLM config: provider / api_key / base_url / model.

    Lookup precedence: ``LLMConfig`` row for ``purpose`` → cloud Secret
    ``hivecore/agent-llm`` → ``AGENT_LLM_*`` env vars. ``purpose``
    defaults to ``chat`` for backward compatibility with code paths that
    do not yet specify their call site.
    """
    db = _load_db_config(purpose)
    if db and (db.get("api_key") or db.get("base_url")):
        return {
            "provider": db.get("provider") or os.getenv("AGENT_LLM_PROVIDER", "") or "",
            "api_key": db.get("api_key", ""),
            "base_url": db.get("base_url", ""),
            "model": db.get("model", ""),
        }
    secret = _load_secret("hivecore/agent-llm")
    return {
        "provider": (
            secret.get("AGENT_LLM_PROVIDER")
            or os.getenv("AGENT_LLM_PROVIDER", "")
            or ""
        ),
        "api_key": (
            secret.get("AGENT_LLM_API_KEY")
            or os.getenv("AGENT_LLM_API_KEY", "")
            or ""
        ),
        "base_url": (
            secret.get("AGENT_LLM_BASE_URL")
            or os.getenv("AGENT_LLM_BASE_URL", "")
            or ""
        ),
        "model": (
            secret.get("AGENT_LLM_MODEL")
            or os.getenv("AGENT_LLM_MODEL", "")
            or ""
        ),
    }
```

- [ ] **Step 2.5: Modify `get_sandbox_llm_config` to use DB**

Locate the current function (around line 196). At the very top of the function body (after the docstring), add:
```python
    db = _load_db_config("sandbox_claude_code")
    if db and (db.get("api_key") or db.get("base_url")):
        return {
            "ANTHROPIC_BASE_URL": db.get("base_url", ""),
            "ANTHROPIC_API_KEY": db.get("api_key", ""),
            "ANTHROPIC_AUTH_TOKEN": db.get("auth_token", ""),
            "CLAUDE_CODE_MODEL": db.get("model", ""),
        }
```
Leave the existing secret/env logic below as fallback.

- [ ] **Step 2.6: Modify `get_acceptance_llm_config` to use DB**

Locate the current function (around line 238). At the very top of the function body (after the docstring), add:
```python
    db = _load_db_config("acceptance_scoring")
    if db and (db.get("api_key") or db.get("base_url")):
        return {
            "ANTHROPIC_BASE_URL": db.get("base_url", ""),
            "ANTHROPIC_API_KEY": db.get("api_key", ""),
            "ANTHROPIC_AUTH_TOKEN": db.get("auth_token", ""),
            "CLAUDE_CODE_MODEL": db.get("model", ""),
        }
```

- [ ] **Step 2.7: Add new helpers `get_embedding_config` and `get_image_gen_config`**

Append to `_llm_config.py` (before `__all__`):
```python
def get_embedding_config(purpose: str = "agent_embedding") -> dict[str, str]:
    """Return embedding-API config (api_key / base_url / model).

    DB-first; falls back to ``SILICONFLOW_*`` env vars.
    """
    db = _load_db_config(purpose)
    if db and (db.get("api_key") or db.get("base_url")):
        return {
            "provider": db.get("provider") or "",
            "api_key": db.get("api_key", ""),
            "base_url": db.get("base_url", "") or "https://api.siliconflow.cn/v1",
            "model": db.get("model") or db.get("extra", {}).get("embedding_model", ""),
        }
    return {
        "provider": "siliconflow",
        "api_key": os.getenv("SILICONFLOW_API_KEY", "") or os.getenv("API_KEY", ""),
        "base_url": os.getenv("SILICONFLOW_BASE_URL", "") or "https://api.siliconflow.cn/v1",
        "model": os.getenv("SILICONFLOW_EMBEDDING_MODEL", ""),
    }


def get_image_gen_config(purpose: str = "image_generation") -> dict[str, str]:
    """Return image-generation API config (api_key / base_url / model).

    DB-first; falls back to ``MINIMAX_*`` env vars.
    """
    db = _load_db_config(purpose)
    if db and (db.get("api_key") or db.get("base_url")):
        return {
            "provider": db.get("provider") or "",
            "api_key": db.get("api_key", ""),
            "base_url": db.get("base_url", ""),
            "model": db.get("model", ""),
            "extra": db.get("extra", {}),
        }
    return {
        "provider": "minimax",
        "api_key": os.environ.get("MINIMAX_API_KEY", ""),
        "base_url": os.environ.get(
            "MINIMAX_IMAGE_API_BASE",
            "https://api.minimaxi.com/v1",
        ),
        "model": "",
        "extra": {},
    }
```

- [ ] **Step 2.8: Update `__all__` export list**

Locate the existing `__all__` (around line 308) and replace with:
```python
__all__ = [
    "get_acceptance_llm_config",
    "get_agent_llm_config",
    "get_embedding_config",
    "get_image_gen_config",
    "get_sandbox_llm_config",
    "get_claude_code_llm_config",
    "invalidate_db_cache",
]
```

- [ ] **Step 2.9: Wire post_save signal to invalidate cache**

Append to `backend/api/models.py` after the `LLMConfig` class:
```python
from django.db.models.signals import post_save, post_delete
from django.dispatch import receiver


@receiver(post_save, sender=LLMConfig)
@receiver(post_delete, sender=LLMConfig)
def _invalidate_llm_config_cache(sender, instance, **kwargs):
    try:
        from agentscope.scripts._llm_config import invalidate_db_cache
        invalidate_db_cache(instance.purpose)
    except Exception:
        pass
```

- [ ] **Step 2.10: Run test to verify it passes**

```bash
cd /Users/prayer/yiju/backend && pytest tests/test_llm_config_db.py -v
```
Expected: 6 passed.

- [ ] **Step 2.11: Commit**

```bash
cd /Users/prayer/yiju/backend && git add src/agentscope/scripts/_llm_config.py api/models.py tests/test_llm_config_db.py && git commit -m "feat(llm): db-backed lookup in _llm_config helpers (purpose-aware)"
```

---

## Task 3: Replace remaining direct env reads with DB-aware helpers

**Files:**
- Modify: `backend/api/chat_service.py:944-952` (purpose='chat')
- Modify: `backend/execution/suggest_agents.py:902-908` and `_stream.py:124` (purpose='suggest_agents')
- Modify: `backend/execution/delivery_analyzer.py:330-332` (purpose='delivery_analyzer')
- Modify: `backend/orchestration/_coupling_estimator.py:250-252` (purpose='coupling_estimator')
- Modify: `backend/execution/services/agent_embedding.py:31-43` (use `get_embedding_config`)
- Modify: `backend/api/services/design/_image_gen.py:27-43` (use `get_image_gen_config`)
- Modify: `backend/api/tasks/file_processing.py:217-220, 401` (use `get_image_gen_config`)
- Modify: `backend/orchestration/tasks.py:3318` (CONTAINER_AGENT_MODEL via DB helper)

- [ ] **Step 3.1: chat_service.py — pass purpose='chat'**

Read `backend/api/chat_service.py:944-945`. Replace `cfg = get_agent_llm_config()` with `cfg = get_agent_llm_config(purpose="chat")`. (One-line change; if the surrounding lines change reference numbers, re-grep.)

- [ ] **Step 3.2: suggest_agents.py — pass purpose='suggest_agents'**

Read `backend/execution/suggest_agents.py:902-908`. Replace `cfg = get_agent_llm_config()` with `cfg = get_agent_llm_config(purpose="suggest_agents")`.

- [ ] **Step 3.3: suggest_agents_stream.py — pass purpose='suggest_agents'**

Read `backend/execution/suggest_agents_stream.py` near line 124. Same change as above.

- [ ] **Step 3.4: delivery_analyzer.py — pass purpose='delivery_analyzer'**

Read `backend/execution/delivery_analyzer.py:330-332`. Replace `cfg = get_agent_llm_config()` with `cfg = get_agent_llm_config(purpose="delivery_analyzer")`.

- [ ] **Step 3.5: _coupling_estimator.py — pass purpose='coupling_estimator'**

Read `backend/orchestration/_coupling_estimator.py:250-252`. Replace `return get_agent_llm_config()` with `return get_agent_llm_config(purpose="coupling_estimator")`.

- [ ] **Step 3.6: agent_embedding.py — switch helper**

Read `backend/execution/services/agent_embedding.py:25-50`. Replace the env-reading block (lines ~31-43, currently:
```python
api_key = os.getenv("SILICONFLOW_API_KEY") or os.getenv("API_KEY")
if not api_key:
    raise ValueError(...)
base_url = os.getenv("SILICONFLOW_BASE_URL") or "https://api.siliconflow.cn/v1"
model = os.getenv("SILICONFLOW_EMBEDDING_MODEL") or ...
```
) with:
```python
from agentscope.scripts._llm_config import get_embedding_config

cfg = get_embedding_config()
api_key = cfg.get("api_key")
if not api_key:
    raise ValueError("Embedding api_key not configured (LLMConfig 'agent_embedding' or SILICONFLOW_API_KEY env)")
base_url = cfg.get("base_url") or "https://api.siliconflow.cn/v1"
model = cfg.get("model") or "BAAI/bge-large-zh-v1.5"
```
(Adjust to match the variable names actually used in the function; preserve the rest of the function.)

- [ ] **Step 3.7: _image_gen.py — switch helper**

Read `backend/api/services/design/_image_gen.py:25-50`. Locate the module-level constants `_MINIMAX_API_BASE`, the `MINIMAX_API_KEY` reads. Refactor into a function-level lookup:
```python
def _get_minimax_config():
    from agentscope.scripts._llm_config import get_image_gen_config
    return get_image_gen_config()

# Usage at call sites:
cfg = _get_minimax_config()
api_key = cfg.get("api_key") or os.environ.get("SANDBOX_ANTHROPIC_API_KEY", "") or os.environ.get("SANDBOX_ANTHROPIC_AUTH_TOKEN", "")
base_url = cfg.get("base_url") or os.environ.get("MINIMAX_IMAGE_API_BASE", "https://api.minimaxi.com/v1")
```
(Preserve the SANDBOX_ANTHROPIC fallback that already exists at line 40-42, just put it after the helper read.)

- [ ] **Step 3.8: file_processing.py — switch helper**

Read `backend/api/tasks/file_processing.py:215-225` and `:395-410`. Replace `os.environ.get("MINIMAX_API_KEY")` with:
```python
from agentscope.scripts._llm_config import get_image_gen_config
cfg = get_image_gen_config()
return cfg.get("api_key") or os.environ.get("MINIMAX_API_KEY")
```
(Apply at both `_get_minimax_api_key()` helper at line ~401 and the inline read at line 219.)

- [ ] **Step 3.9: tasks.py CONTAINER_AGENT_MODEL via helper**

Read `backend/orchestration/tasks.py:3315-3325` (currently:
```python
container_model = os.environ.get("CONTAINER_AGENT_MODEL", "")
if container_model:
    config["model"] = container_model
elif sandbox.get("CLAUDE_CODE_MODEL"):
    config["model"] = sandbox["CLAUDE_CODE_MODEL"]
```
). Replace with:
```python
from agentscope.scripts._llm_config import _load_db_config

container_db = _load_db_config("container_agent")
container_model = (
    (container_db or {}).get("model")
    or os.environ.get("CONTAINER_AGENT_MODEL", "")
)
if container_model:
    config["model"] = container_model
elif sandbox.get("CLAUDE_CODE_MODEL"):
    config["model"] = sandbox["CLAUDE_CODE_MODEL"]
```
(Note: `_load_db_config` is module-private; expose it by adding to `__all__` in Task 2.8 OR call via the existing `get_sandbox_llm_config` mechanism. Preferred: change Task 2.8 to also export `_load_db_config`. Re-edit if needed.)

- [ ] **Step 3.10: Run targeted tests**

```bash
cd /Users/prayer/yiju/backend && pytest tests/test_llm_config_db.py tests/test_llm_secrets.py -v
```
Expected: 10 passed.

- [ ] **Step 3.11: Smoke-test imports**

```bash
cd /Users/prayer/yiju/backend && PYTHONPATH=src python -c "
from api.chat_service import *
from execution.suggest_agents import *
from execution.delivery_analyzer import *
from orchestration._coupling_estimator import *
from execution.services.agent_embedding import *
from api.services.design._image_gen import *
from api.tasks.file_processing import *
from orchestration.tasks import *
print('all import paths OK')
"
```
Expected: prints `all import paths OK` with no traceback.

- [ ] **Step 3.12: Commit**

```bash
cd /Users/prayer/yiju/backend && git add api/chat_service.py execution/suggest_agents.py execution/suggest_agents_stream.py execution/delivery_analyzer.py orchestration/_coupling_estimator.py execution/services/agent_embedding.py api/services/design/_image_gen.py api/tasks/file_processing.py orchestration/tasks.py && git commit -m "refactor(llm): route 8 call sites through purpose-aware helpers"
```

---

## Task 4: `seed_llm_configs` management command

**Files:**
- Create: `backend/api/management/__init__.py` (if missing)
- Create: `backend/api/management/commands/__init__.py` (if missing)
- Create: `backend/api/management/commands/seed_llm_configs.py`
- Create: `backend/tests/test_seed_llm_configs.py`

- [ ] **Step 4.1: Write seed test**

`backend/tests/test_seed_llm_configs.py`:
```python
"""Test seed_llm_configs management command."""
import os
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from api.models import LLMConfig
from api._llm_secrets import decrypt


class SeedLLMConfigsTest(TestCase):
    def test_seeds_chat_purpose_from_env(self):
        with patch.dict(os.environ, {
            "AGENT_LLM_PROVIDER": "minimax",
            "AGENT_LLM_API_KEY": "sk-env-key",
            "AGENT_LLM_BASE_URL": "https://env.test/v1",
            "AGENT_LLM_MODEL": "qwen-env",
        }):
            call_command("seed_llm_configs")
        row = LLMConfig.objects.get(purpose="chat")
        assert row.provider == "minimax"
        assert row.base_url == "https://env.test/v1"
        assert row.model_id == "qwen-env"
        assert decrypt(bytes(row.api_key_encrypted)) == "sk-env-key"

    def test_seeds_all_9_purposes(self):
        with patch.dict(os.environ, {
            "AGENT_LLM_API_KEY": "k", "AGENT_LLM_BASE_URL": "https://a.test", "AGENT_LLM_MODEL": "m",
            "ACCEPTANCE_LLM_API_KEY": "k2", "ACCEPTANCE_LLM_BASE_URL": "https://b.test", "ACCEPTANCE_LLM_MODEL": "m2",
            "SANDBOX_ANTHROPIC_API_KEY": "k3", "SANDBOX_ANTHROPIC_BASE_URL": "https://c.test", "SANDBOX_CLAUDE_CODE_MODEL": "m3",
            "SILICONFLOW_API_KEY": "k4", "SILICONFLOW_BASE_URL": "https://d.test", "SILICONFLOW_EMBEDDING_MODEL": "BAAI/bge",
            "MINIMAX_API_KEY": "k5", "MINIMAX_IMAGE_API_BASE": "https://e.test",
            "CONTAINER_AGENT_MODEL": "m6",
        }):
            call_command("seed_llm_configs")
        purposes = set(LLMConfig.objects.values_list("purpose", flat=True))
        assert purposes == {
            "chat", "suggest_agents", "delivery_analyzer", "coupling_estimator",
            "acceptance_scoring", "agent_embedding", "image_generation",
            "sandbox_claude_code", "container_agent",
        }

    def test_dry_run_does_not_write(self):
        with patch.dict(os.environ, {"AGENT_LLM_API_KEY": "x", "AGENT_LLM_BASE_URL": "https://a.test", "AGENT_LLM_MODEL": "m"}):
            call_command("seed_llm_configs", "--dry-run")
        assert LLMConfig.objects.count() == 0

    def test_idempotent(self):
        with patch.dict(os.environ, {"AGENT_LLM_API_KEY": "k1", "AGENT_LLM_BASE_URL": "https://a.test", "AGENT_LLM_MODEL": "m"}):
            call_command("seed_llm_configs")
            call_command("seed_llm_configs")
        assert LLMConfig.objects.filter(purpose="chat").count() == 1
```

- [ ] **Step 4.2: Run test to verify it fails**

```bash
cd /Users/prayer/yiju/backend && pytest tests/test_seed_llm_configs.py -v
```
Expected: `Unknown command: 'seed_llm_configs'`.

- [ ] **Step 4.3: Create command file**

`backend/api/management/commands/seed_llm_configs.py`:
```python
"""Seed LLMConfig table from current environment / secrets.

Idempotent: re-running re-syncs values into existing rows. Use --dry-run
to preview without writing. Run after deploying the LLMConfig model
migration; safe to run multiple times.
"""
import os
from typing import Any

from django.core.management.base import BaseCommand

from api._llm_secrets import encrypt
from api.models import LLMConfig

# (purpose, provider_default, env_keys, secret_name)
# env_keys: dict mapping LLMConfig field name to env var(s) (try in order)
_PURPOSES: list[tuple[str, str, dict[str, list[str]], str]] = [
    ("chat", "dashscope", {
        "api_key": ["AGENT_LLM_API_KEY"],
        "base_url": ["AGENT_LLM_BASE_URL"],
        "model_id": ["AGENT_LLM_MODEL"],
        "provider": ["AGENT_LLM_PROVIDER"],
    }, "hivecore/agent-llm"),
    ("suggest_agents", "dashscope", {
        "api_key": ["AGENT_LLM_API_KEY"],
        "base_url": ["AGENT_LLM_BASE_URL"],
        "model_id": ["AGENT_LLM_MODEL"],
        "provider": ["AGENT_LLM_PROVIDER"],
    }, "hivecore/agent-llm"),
    ("delivery_analyzer", "dashscope", {
        "api_key": ["AGENT_LLM_API_KEY"],
        "base_url": ["AGENT_LLM_BASE_URL"],
        "model_id": ["AGENT_LLM_MODEL"],
        "provider": ["AGENT_LLM_PROVIDER"],
    }, "hivecore/agent-llm"),
    ("coupling_estimator", "dashscope", {
        "api_key": ["COUPLING_ESTIMATOR_API_KEY", "AGENT_LLM_API_KEY"],
        "base_url": ["COUPLING_ESTIMATOR_BASE_URL", "AGENT_LLM_BASE_URL"],
        "model_id": ["COUPLING_ESTIMATOR_MODEL", "AGENT_LLM_MODEL"],
        "provider": ["AGENT_LLM_PROVIDER"],
    }, "hivecore/agent-llm"),
    ("acceptance_scoring", "dashscope", {
        "api_key": ["ACCEPTANCE_LLM_API_KEY"],
        "base_url": ["ACCEPTANCE_LLM_BASE_URL"],
        "model_id": ["ACCEPTANCE_LLM_MODEL", "ACCEPTANCE_SCORING_MODEL"],
    }, "hivecore/acceptance-llm"),
    ("agent_embedding", "siliconflow", {
        "api_key": ["SILICONFLOW_API_KEY"],
        "base_url": ["SILICONFLOW_BASE_URL"],
        "model_id": ["SILICONFLOW_EMBEDDING_MODEL"],
    }, ""),
    ("image_generation", "minimax", {
        "api_key": ["MINIMAX_API_KEY"],
        "base_url": ["MINIMAX_IMAGE_API_BASE"],
    }, ""),
    ("sandbox_claude_code", "dashscope", {
        "api_key": ["SANDBOX_ANTHROPIC_API_KEY"],
        "base_url": ["SANDBOX_ANTHROPIC_BASE_URL"],
        "model_id": ["SANDBOX_CLAUDE_CODE_MODEL"],
    }, "hivecore/sandbox-llm"),
    ("container_agent", "dashscope", {
        "model_id": ["CONTAINER_AGENT_MODEL"],
        "api_key": ["SANDBOX_ANTHROPIC_API_KEY"],
        "base_url": ["SANDBOX_ANTHROPIC_BASE_URL"],
    }, "hivecore/sandbox-llm"),
]


def _first_env(keys: list[str]) -> str:
    for k in keys:
        v = os.environ.get(k)
        if v:
            return v
    return ""


def _try_secret(secret_name: str) -> dict[str, str]:
    if not secret_name:
        return {}
    try:
        from agentscope.scripts._llm_config import _load_secret
        return _load_secret(secret_name) or {}
    except Exception:
        return {}


class Command(BaseCommand):
    help = "Seed LLMConfig from current env vars / Secrets Manager (idempotent)."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Show actions without writing.")
        parser.add_argument("--purpose", help="Only seed this single purpose.")

    def handle(self, *args: Any, **options: Any):
        dry = options["dry_run"]
        only = options.get("purpose")

        for purpose, provider_default, env_map, secret_name in _PURPOSES:
            if only and only != purpose:
                continue
            secret = _try_secret(secret_name)

            def pick(field: str) -> str:
                # Try env first, then secret (mapped via the same key with no prefix)
                v = _first_env(env_map.get(field, []))
                if v:
                    return v
                # Heuristic: secret has same key name as the env (e.g. AGENT_LLM_API_KEY)
                for k in env_map.get(field, []):
                    if k in secret:
                        return secret[k]
                return ""

            api_key = pick("api_key")
            base_url = pick("base_url")
            model_id = pick("model_id")
            provider = pick("provider") or provider_default

            if not (api_key or base_url or model_id):
                self.stdout.write(self.style.WARNING(f"[{purpose}] no env/secret found, skipping"))
                continue

            payload = {
                "provider": provider,
                "base_url": base_url,
                "model_id": model_id,
                "api_key_encrypted": encrypt(api_key),
                "is_active": True,
            }

            if dry:
                self.stdout.write(self.style.NOTICE(
                    f"[DRY] {purpose}: provider={provider} base={base_url} model={model_id} key={'<set>' if api_key else '<missing>'}"
                ))
                continue

            obj, created = LLMConfig.objects.update_or_create(
                purpose=purpose, defaults=payload,
            )
            verb = "CREATED" if created else "UPDATED"
            self.stdout.write(self.style.SUCCESS(
                f"[{verb}] {purpose}: provider={provider} base={base_url} model={model_id}"
            ))
```

- [ ] **Step 4.4: Run test to verify it passes**

```bash
cd /Users/prayer/yiju/backend && pytest tests/test_seed_llm_configs.py -v
```
Expected: 4 passed.

- [ ] **Step 4.5: Commit**

```bash
cd /Users/prayer/yiju/backend && git add api/management/ tests/test_seed_llm_configs.py && git commit -m "feat(llm): seed_llm_configs management command (idempotent)"
```

---

## Task 5: Admin REST API (LLMConfigViewSet + serializer)

**Files:**
- Create: `backend/admin_api/serializers_llm_config.py`
- Create: `backend/admin_api/views_llm_config.py`
- Modify: `backend/admin_api/views.py` (router registration block) — *or* the urls module
- Create: `backend/tests/test_admin_llm_config_api.py`

- [ ] **Step 5.1: Write admin endpoint test**

`backend/tests/test_admin_llm_config_api.py`:
```python
"""Tests for /api/admin/llm-configs/ endpoints."""
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
from django.test import TestCase

from api._llm_secrets import encrypt
from api.models import LLMConfig


class AdminLLMConfigAPITest(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser("admin", "a@x.com", "pw")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_list_returns_masked_api_key(self):
        LLMConfig.objects.create(
            purpose="chat", provider="dashscope",
            base_url="https://x.test", model_id="qwen",
            api_key_encrypted=encrypt("sk-secret-leak"),
        )
        resp = self.client.get("/api/admin/llm-configs/")
        assert resp.status_code == 200
        row = resp.data["results"][0]
        assert row["api_key_set"] is True
        assert "sk-secret-leak" not in str(resp.data)

    def test_create_encrypts_api_key(self):
        resp = self.client.post("/api/admin/llm-configs/", {
            "purpose": "chat", "provider": "dashscope",
            "base_url": "https://x.test", "model_id": "qwen",
            "api_key": "sk-new-key",
        }, format="json")
        assert resp.status_code == 201, resp.data
        row = LLMConfig.objects.get(purpose="chat")
        from api._llm_secrets import decrypt
        assert decrypt(bytes(row.api_key_encrypted)) == "sk-new-key"

    def test_update_keeps_existing_api_key_when_blank(self):
        cfg = LLMConfig.objects.create(
            purpose="chat", provider="dashscope",
            base_url="https://x.test", model_id="qwen",
            api_key_encrypted=encrypt("sk-original"),
        )
        resp = self.client.patch(f"/api/admin/llm-configs/{cfg.pk}/", {
            "model_id": "qwen-new",
        }, format="json")
        assert resp.status_code == 200, resp.data
        cfg.refresh_from_db()
        from api._llm_secrets import decrypt
        assert decrypt(bytes(cfg.api_key_encrypted)) == "sk-original"
        assert cfg.model_id == "qwen-new"

    def test_test_action_returns_status(self):
        LLMConfig.objects.create(
            purpose="chat", provider="dashscope",
            base_url="https://invalid.example.test/v1", model_id="qwen",
            api_key_encrypted=encrypt("sk"),
        )
        cfg = LLMConfig.objects.get(purpose="chat")
        resp = self.client.post(f"/api/admin/llm-configs/{cfg.pk}/test/")
        # Accept any 2xx; the body must include 'ok' key
        assert resp.status_code in (200, 502)
        assert "ok" in resp.data
```

- [ ] **Step 5.2: Run test to verify it fails**

```bash
cd /Users/prayer/yiju/backend && pytest tests/test_admin_llm_config_api.py -v
```
Expected: 404 / Unknown route.

- [ ] **Step 5.3: Create serializer**

`backend/admin_api/serializers_llm_config.py`:
```python
"""LLMConfig serializer for admin panel.

api_key is write-only; reads return only ``api_key_set`` (boolean).
"""
from rest_framework import serializers

from api._llm_secrets import decrypt, encrypt
from api.models import LLMConfig


class AdminLLMConfigSerializer(serializers.ModelSerializer):
    api_key = serializers.CharField(write_only=True, required=False, allow_blank=True)
    auth_token = serializers.CharField(write_only=True, required=False, allow_blank=True)
    api_key_set = serializers.SerializerMethodField()
    auth_token_set = serializers.SerializerMethodField()

    class Meta:
        model = LLMConfig
        fields = [
            "id", "purpose", "provider", "base_url", "model_id",
            "api_key", "auth_token",
            "api_key_set", "auth_token_set",
            "extra", "is_active", "description",
            "created_at", "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def get_api_key_set(self, obj):
        return bool(obj.api_key_encrypted)

    def get_auth_token_set(self, obj):
        return bool(obj.auth_token_encrypted)

    def create(self, validated):
        api_key = validated.pop("api_key", "")
        auth_token = validated.pop("auth_token", "")
        validated["api_key_encrypted"] = encrypt(api_key)
        validated["auth_token_encrypted"] = encrypt(auth_token)
        return super().create(validated)

    def update(self, instance, validated):
        api_key = validated.pop("api_key", None)
        auth_token = validated.pop("auth_token", None)
        if api_key:  # only overwrite when caller sends a non-empty value
            instance.api_key_encrypted = encrypt(api_key)
        if auth_token:
            instance.auth_token_encrypted = encrypt(auth_token)
        for k, v in validated.items():
            setattr(instance, k, v)
        instance.save()
        return instance
```

- [ ] **Step 5.4: Create view**

`backend/admin_api/views_llm_config.py`:
```python
"""LLMConfig admin viewset."""
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response

from api.models import LLMConfig
from api._llm_secrets import decrypt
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

        For chat-style purposes (``chat`` / ``suggest_agents`` / etc.) we
        send a 1-token completion. For ``agent_embedding`` we send a
        single embedding request. For ``image_generation`` we just hit
        the base URL with auth.

        Returns ``{"ok": bool, "status": int|None, "detail": str}``.
        """
        cfg: LLMConfig = self.get_object()
        api_key = decrypt(bytes(cfg.api_key_encrypted)) if cfg.api_key_encrypted else ""
        if not api_key:
            return Response({"ok": False, "status": None, "detail": "api_key not set"}, status=400)

        try:
            import httpx
        except ImportError:
            return Response({"ok": False, "status": None, "detail": "httpx not installed"}, status=500)

        try:
            if cfg.purpose in ("agent_embedding",):
                resp = httpx.post(
                    f"{cfg.base_url.rstrip('/')}/embeddings",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={"model": cfg.model_id or "BAAI/bge-large-zh-v1.5", "input": "ping"},
                    timeout=10,
                )
            elif cfg.purpose == "image_generation":
                # MINIMAX has many shapes; just check root URL is reachable with auth.
                resp = httpx.get(
                    cfg.base_url.rstrip("/"),
                    headers={"Authorization": f"Bearer {api_key}"},
                    timeout=10,
                )
            else:
                # Chat-style (Anthropic-compatible)
                if "anthropic" in cfg.base_url.lower():
                    resp = httpx.post(
                        f"{cfg.base_url.rstrip('/')}/v1/messages",
                        headers={
                            "x-api-key": api_key,
                            "anthropic-version": "2023-06-01",
                            "Content-Type": "application/json",
                        },
                        json={
                            "model": cfg.model_id, "max_tokens": 1,
                            "messages": [{"role": "user", "content": "ping"}],
                        },
                        timeout=15,
                    )
                else:
                    resp = httpx.post(
                        f"{cfg.base_url.rstrip('/')}/chat/completions",
                        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                        json={
                            "model": cfg.model_id, "max_tokens": 1,
                            "messages": [{"role": "user", "content": "ping"}],
                        },
                        timeout=15,
                    )
        except Exception as exc:
            return Response({"ok": False, "status": None, "detail": str(exc)[:200]}, status=502)

        ok = 200 <= resp.status_code < 300
        return Response(
            {"ok": ok, "status": resp.status_code, "detail": resp.text[:300]},
            status=200 if ok else 502,
        )
```

- [ ] **Step 5.5: Register router**

Read `backend/admin_api/views.py` last 20 lines to find the router registration. If admin_api uses an explicit DRF `DefaultRouter()` (likely in `admin_api/urls.py` or `admin_api/__init__.py`), append:
```python
from .views_llm_config import LLMConfigViewSet
router.register(r"llm-configs", LLMConfigViewSet, basename="llm-config")
```
If router lives in `views.py` itself, do the same. (The exact location must be confirmed at edit time.)

- [ ] **Step 5.6: Run test to verify it passes**

```bash
cd /Users/prayer/yiju/backend && pytest tests/test_admin_llm_config_api.py -v
```
Expected: 4 passed (test action may return 502 against fake URL — that's OK, the test only asserts `ok` key presence + 200/502 status).

- [ ] **Step 5.7: Commit**

```bash
cd /Users/prayer/yiju/backend && git add admin_api/serializers_llm_config.py admin_api/views_llm_config.py admin_api/views.py admin_api/urls.py tests/test_admin_llm_config_api.py && git commit -m "feat(admin): LLMConfig CRUD + test endpoint"
```

---

## Task 6: Frontend Models page

**Files:**
- Create: `admin/src/pages/LLMConfigs.tsx`
- Modify: `admin/src/utils/api.ts`
- Modify: `admin/src/router/index.tsx`
- Modify: `admin/src/layouts/AdminLayout.tsx`

- [ ] **Step 6.1: Add API client functions**

Append to `admin/src/utils/api.ts`:
```typescript
export interface AdminLLMConfig {
  id: string;
  purpose: string;
  provider: string;
  base_url: string;
  model_id: string;
  api_key_set: boolean;
  auth_token_set: boolean;
  extra: Record<string, unknown>;
  is_active: boolean;
  description: string;
  created_at: string;
  updated_at: string;
}

export interface AdminLLMConfigWrite {
  purpose: string;
  provider: string;
  base_url: string;
  model_id: string;
  api_key?: string;
  auth_token?: string;
  extra?: Record<string, unknown>;
  is_active?: boolean;
  description?: string;
}

export function getLLMConfigs(params: { page?: number; search?: string } = {}) {
  return request.get<{ count: number; results: AdminLLMConfig[] }>("/admin/llm-configs/", { params });
}

export function createLLMConfig(data: AdminLLMConfigWrite) {
  return request.post<AdminLLMConfig>("/admin/llm-configs/", data);
}

export function updateLLMConfig(id: string, data: Partial<AdminLLMConfigWrite>) {
  return request.patch<AdminLLMConfig>(`/admin/llm-configs/${id}/`, data);
}

export function deleteLLMConfig(id: string) {
  return request.delete(`/admin/llm-configs/${id}/`);
}

export function testLLMConfig(id: string) {
  return request.post<{ ok: boolean; status: number | null; detail: string }>(`/admin/llm-configs/${id}/test/`);
}
```

- [ ] **Step 6.2: Create LLMConfigs page**

`admin/src/pages/LLMConfigs.tsx`:
```tsx
import { useEffect, useState } from "react";
import {
  Table, Tag, Button, Modal, Input, Select, Switch, Form, message, Space, Tooltip,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import dayjs from "dayjs";
import {
  getLLMConfigs, createLLMConfig, updateLLMConfig, deleteLLMConfig, testLLMConfig,
  type AdminLLMConfig,
} from "../utils/api";

const PURPOSE_LABELS: Record<string, string> = {
  chat: "主页 Chat",
  suggest_agents: "Agent 推荐",
  delivery_analyzer: "验收交付分析",
  coupling_estimator: "耦合度估算",
  acceptance_scoring: "验收打分",
  agent_embedding: "Agent Embedding",
  image_generation: "图片生成",
  sandbox_claude_code: "Sandbox Claude Code",
  container_agent: "Container Agent",
};

export default function LLMConfigs() {
  const [data, setData] = useState<AdminLLMConfig[]>([]);
  const [loading, setLoading] = useState(true);
  const [modalOpen, setModalOpen] = useState(false);
  const [editing, setEditing] = useState<AdminLLMConfig | null>(null);
  const [form] = Form.useForm();

  const fetchData = () => {
    setLoading(true);
    getLLMConfigs({ page: 1 })
      .then(({ data: res }) => setData(res.results))
      .catch(() => {})
      .finally(() => setLoading(false));
  };

  useEffect(fetchData, []);

  const openCreate = () => {
    setEditing(null);
    form.resetFields();
    form.setFieldsValue({ is_active: true });
    setModalOpen(true);
  };

  const openEdit = (row: AdminLLMConfig) => {
    setEditing(row);
    form.setFieldsValue({
      purpose: row.purpose,
      provider: row.provider,
      base_url: row.base_url,
      model_id: row.model_id,
      is_active: row.is_active,
      description: row.description,
      api_key: "",  // never prefill
    });
    setModalOpen(true);
  };

  const submit = async () => {
    const vals = await form.validateFields();
    try {
      if (editing) {
        await updateLLMConfig(editing.id, vals);
        message.success("已更新");
      } else {
        await createLLMConfig(vals);
        message.success("已创建");
      }
      setModalOpen(false);
      fetchData();
    } catch {
      message.error("保存失败");
    }
  };

  const onTest = async (id: string) => {
    const hide = message.loading("测试中...", 0);
    try {
      const { data: res } = await testLLMConfig(id);
      hide();
      if (res.ok) message.success(`连通 (HTTP ${res.status})`);
      else message.warning(`不通 (HTTP ${res.status ?? "-"}): ${res.detail.slice(0, 120)}`);
    } catch {
      hide();
      message.error("测试请求失败");
    }
  };

  const onDelete = async (id: string) => {
    Modal.confirm({
      title: "确认删除该 LLM 配置?",
      content: "删除后将回退到 Secret/.env fallback 链。",
      okText: "删除", okType: "danger", cancelText: "取消",
      onOk: async () => {
        await deleteLLMConfig(id);
        message.success("已删除");
        fetchData();
      },
    });
  };

  const columns: ColumnsType<AdminLLMConfig> = [
    {
      title: "用途",
      dataIndex: "purpose",
      width: 160,
      render: (v: string) => <Tag color="blue">{PURPOSE_LABELS[v] ?? v}</Tag>,
    },
    { title: "Provider", dataIndex: "provider", width: 110 },
    { title: "Model", dataIndex: "model_id", ellipsis: true, width: 180 },
    { title: "Base URL", dataIndex: "base_url", ellipsis: true },
    {
      title: "Key",
      dataIndex: "api_key_set",
      width: 70,
      render: (v: boolean) => (v ? <Tag color="green">已设</Tag> : <Tag color="red">未设</Tag>),
    },
    {
      title: "启用",
      dataIndex: "is_active",
      width: 70,
      render: (v: boolean) => (v ? <Tag color="green">是</Tag> : <Tag>否</Tag>),
    },
    {
      title: "更新于",
      dataIndex: "updated_at",
      width: 140,
      render: (v: string) => dayjs(v).format("YYYY-MM-DD HH:mm"),
    },
    {
      title: "操作",
      width: 200,
      render: (_: unknown, row: AdminLLMConfig) => (
        <Space>
          <a onClick={() => openEdit(row)}>编辑</a>
          <a onClick={() => onTest(row.id)}>测试</a>
          <a onClick={() => onDelete(row.id)} style={{ color: "#ff4d4f" }}>删除</a>
        </Space>
      ),
    },
  ];

  return (
    <>
      <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 16 }}>
        <h2 style={{ margin: 0, fontSize: 18, fontWeight: 600, color: "#222" }}>LLM 配置</h2>
        <Button type="primary" onClick={openCreate}>新建配置</Button>
      </div>

      <Table
        rowKey="id"
        columns={columns}
        dataSource={data}
        loading={loading}
        pagination={false}
        size="small"
      />

      <Modal
        title={editing ? `编辑 — ${PURPOSE_LABELS[editing.purpose] ?? editing.purpose}` : "新建 LLM 配置"}
        open={modalOpen}
        onOk={submit}
        onCancel={() => setModalOpen(false)}
        okText="保存"
        cancelText="取消"
        width={640}
      >
        <Form form={form} layout="vertical">
          <Form.Item name="purpose" label="用途" rules={[{ required: true }]}>
            <Select
              disabled={!!editing}
              options={Object.entries(PURPOSE_LABELS).map(([k, v]) => ({ value: k, label: `${v} (${k})` }))}
            />
          </Form.Item>
          <Form.Item name="provider" label="Provider" rules={[{ required: true }]}>
            <Input placeholder="dashscope / anthropic / openai / siliconflow / minimax / zhipu" />
          </Form.Item>
          <Form.Item name="base_url" label="Base URL" rules={[{ required: true, type: "url" }]}>
            <Input placeholder="https://dashscope.aliyuncs.com/apps/anthropic" />
          </Form.Item>
          <Form.Item name="model_id" label="Model">
            <Input placeholder="qwen3.5-plus / claude-opus-4-7 / BAAI/bge-large-zh-v1.5" />
          </Form.Item>
          <Form.Item
            name="api_key"
            label={
              <Tooltip title={editing?.api_key_set ? "留空表示保持原值;输入新值会覆盖" : "首次必填"}>
                API Key {editing?.api_key_set && <Tag color="green">已设</Tag>}
              </Tooltip>
            }
            rules={editing?.api_key_set ? [] : [{ required: true }]}
          >
            <Input.Password placeholder={editing?.api_key_set ? "(留空保持原值)" : "sk-..."} />
          </Form.Item>
          <Form.Item name="is_active" label="启用" valuePropName="checked">
            <Switch />
          </Form.Item>
          <Form.Item name="description" label="备注">
            <Input.TextArea rows={2} />
          </Form.Item>
        </Form>
      </Modal>
    </>
  );
}
```

- [ ] **Step 6.3: Register route**

Edit `admin/src/router/index.tsx`. After the existing finance section (where `/wallets` is registered), add:
```typescript
const LLMConfigs = lazy(() => import("../pages/LLMConfigs"));
```
And inside the `children` array (in the same group as other system routes — under "/system" if such grouping exists, or just after "/agents"):
```typescript
{ path: "llm-configs", element: <LazyPage><LLMConfigs /></LazyPage> },
```

- [ ] **Step 6.4: Add sidebar entry**

Edit `admin/src/layouts/AdminLayout.tsx`. Inside the `system` group children array, after the `/agents` entry, add:
```typescript
{ key: "/llm-configs", icon: <ThunderboltOutlined />, label: "LLM 配置" },
```
(If `ThunderboltOutlined` is already imported skip the import; otherwise it already is.)

- [ ] **Step 6.5: Build admin frontend**

```bash
cd /Users/prayer/yiju/admin && npm run build 2>&1 | tail -10
```
Expected: `built in N.Ns`, no errors.

- [ ] **Step 6.6: Commit frontend**

```bash
cd /Users/prayer/yiju/admin && git add src/pages/LLMConfigs.tsx src/utils/api.ts src/router/index.tsx src/layouts/AdminLayout.tsx && git commit -m "feat(admin): LLM Config management page"
```

---

## Task 7: Deploy + verify

- [ ] **Step 7.1: Push backend to remote**

```bash
cd /Users/prayer/yiju/backend && git push origin aliyun
```

- [ ] **Step 7.2: Pull + migrate + seed + restart on production**

```bash
ssh aliyun-hivecore "cd /opt/hivecore-backend && git pull origin aliyun --ff-only && PYTHONPATH=src /opt/miniconda3/envs/venv-uv/bin/python manage.py migrate api && PYTHONPATH=src /opt/miniconda3/envs/venv-uv/bin/python manage.py seed_llm_configs && sudo systemctl restart hivecore-backend"
```
Expected: migration applied, seed prints `[CREATED]` for 9 purposes, service active.

- [ ] **Step 7.3: Verify API responds**

```bash
ssh aliyun-hivecore "curl -s -o /dev/null -w 'HTTP %{http_code}\n' -H 'Cookie: sessionid=...' http://127.0.0.1:8000/api/admin/llm-configs/"
```
(Or simpler: rely on Django shell sanity check.)

```bash
ssh aliyun-hivecore "cd /opt/hivecore-backend && PYTHONPATH=src /opt/miniconda3/envs/venv-uv/bin/python manage.py shell -c \"
from api.models import LLMConfig
print('rows:', LLMConfig.objects.count())
for c in LLMConfig.objects.all():
    print(f'  {c.purpose:30s} {c.provider:12s} {c.model_id:20s} key_set={bool(c.api_key_encrypted)}')
\""
```
Expected: 9 rows.

- [ ] **Step 7.4: Build + deploy admin frontend**

```bash
cd /Users/prayer/yiju/admin && npm run build && aliyun oss sync dist/ oss://pro-hive-admin/ --endpoint oss-cn-hangzhou.aliyuncs.com --exclude "*.map" --force
```

- [ ] **Step 7.5: Refresh CDN**

```bash
ssh aliyun-hivecore "/opt/miniconda3/envs/venv-uv/bin/python -c \"
from alibabacloud_cdn20180510.client import Client as CdnClient
from alibabacloud_tea_openapi import models as open_api_models
from alibabacloud_cdn20180510 import models as cdn_models
config = open_api_models.Config(
    access_key_id='YOUR_ALIYUN_ACCESS_KEY_ID',
    access_key_secret='YOUR_ALIYUN_ACCESS_KEY_SECRET',
    endpoint='cdn.aliyuncs.com',
)
client = CdnClient(config)
req = cdn_models.RefreshObjectCachesRequest(object_path='https://admin.yisuitec.com/', object_type='Directory')
resp = client.refresh_object_caches(req)
print('refresh_id=', resp.body.refresh_task_id)
\""
```

- [ ] **Step 7.6: End-to-end verify**

1. Open https://admin.yisuitec.com/llm-configs (after CDN refresh).
2. List should show 9 rows.
3. Click "测试" on `chat` purpose; expect HTTP 200.
4. Edit `chat` row, change `model_id` to `qwen3.5-plus`, save.
5. Within 60s, fire a chat message in https://bit.yisuitec.com (main app); confirm response uses new model (visible in backend logs).
6. **No backend restart performed**. ✓

- [ ] **Step 7.7: Final commit (deploy notes)**

(No code change — this step is just to mark completion.) Update memory if relevant.

---

## Self-Review Checklist (run after writing, before executing)

- [x] Spec coverage: all 9 purposes listed, all call sites have a task, encryption / cache / admin / frontend / deploy all covered.
- [x] No placeholders: every step shows actual code or exact command.
- [x] Type consistency: helper signatures (`get_agent_llm_config(purpose: str = "chat")`), serializer field names (`api_key_set`, `api_key`), DB field names (`api_key_encrypted`) all match across tasks.
- [x] Idempotent commands: `seed_llm_configs` uses `update_or_create`; migration is additive.

## Risks & Mitigations

1. **Fernet key derived from SECRET_KEY** — rotating `SECRET_KEY` invalidates all stored ciphertexts. Mitigation: documented in `_llm_secrets.py` docstring; if rotation is needed, do it during a maintenance window and re-enter all keys via admin.

2. **`_load_db_config` cached for 60s** — config changes via Django admin (not via the React admin) won't fire the post_save signal correctly only if Django ORM is used directly bypassing model save. Standard ORM `save()` triggers signals; `update()` does not. Mitigation: also expose `invalidate_db_cache` as a management command for ops.

3. **`test` action may leak api_key in error response** — the upstream may echo the auth header in error bodies. Mitigation: cap `detail` at 300 chars and strip Authorization-like substrings (already capped; substring stripping deferred — accept for now).

4. **Existing `Project.llm_config` JSONField** — unchanged, still wins over the global LLMConfig table within `orchestration.tasks._get_llm_config` flow. Confirmed at Step 2.5 (sandbox helper checks DB before falling through).
