# Creator Platform Integration — Wave 1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 端到端打通"创作者平台"5 个前端页面到 backend `SkillCreatorSession`
ViewSet,让一个真实用户能从空白对话走完 chat → draft → 测试 → 报告 → 上架,
并在工作台看到刚发布的 skill。

**Architecture:** 后端加 2 字段(`SkillRelease.price_credits` + `tags`)+ 2 个
新 endpoint(materials presigned-upload / confirm-upload)+ 1 个 serializer
扩展(publish 接收新字段);前端写 `src/api/skillCreator.ts` API 模块,接入
5 个 mock 页面 + Centrifugo 订阅 preview 进度;1 个 staging probe 验证全链路。

**Tech Stack:** Django 5 + DRF + Aliyun OSS presigned URL + Celery + Centrifugo
(后端);React 18 + TypeScript + axios + Centrifugo client(前端)。

**Spec:** `backend/docs/superpowers/specs/2026-05-20-creator-platform-integration-design.md`

**Branch invariant:** 本 workspace 是 `yisui-staging`,3 repo 都在 `beta`。
所有 commit 落 `beta`;promotion to `aliyun/main` 需用户显式批准,**不在此 plan 范围**。

---

## File Structure

**Backend (`/Users/prayer/yiju/yisui-staging/backend/`)**:
- Modify: `execution/models.py:1208` — `SkillRelease` 加 `price_credits` + `tags`
- Create: `execution/migrations/00XX_skillrelease_price_tags.py`
- Modify: `api/serializers_skill_wizard.py:26` — `SkillCreatorPublishSerializer` 加字段
- Modify: `api/views_skill_wizard.py:170` — `publish` action 落字段
- Modify: `api/views_skill_wizard.py` — 加 2 个 `@action`(materials)
- Modify: `api/serializers_skills.py:11` — `SkillCatalogSerializer` 加新字段
- Create: `tests/api/test_skill_creator_materials.py`
- Modify: `tests/api/test_skill_creator_session.py`(若不存在则 create) — 加 publish 字段断言
- Create: `tests/staging/probe_creator_platform.py`

**Frontend (`/Users/prayer/yiju/yisui-staging/frontend/`)**:
- Create: `src/api/skillCreator.ts`
- Modify: `src/pages/CreatorPlatform/CreatorPlatform.tsx`
- Modify: `src/pages/CreatorPlatform/BasicConfigurationAndCode/BasicConfigurationAndCode.tsx`
- Modify: `src/pages/CreatorPlatform/Loading/Loading.tsx`(扩展支持 Centrifugo)
- Modify: `src/pages/CreatorPlatform/SkillReportPage/SkillReportPage.tsx`
- Modify: `src/pages/CreatorPlatform/SkillManagementPage/SkillManagementPage.tsx`

---

## Tasks Overview

| Phase | Task | Files | 描述 |
|---|---|---|---|
| A 后端 schema | 1 | models + migration | SkillRelease 加 2 字段 |
| A 后端 schema | 2 | publish serializer + view | publish 接收新字段 |
| B 后端 materials | 3 | views_skill_wizard | presigned-upload action |
| B 后端 materials | 4 | views_skill_wizard | confirm-upload action |
| C 后端 catalog | 5 | serializers_skills | 暴露新字段 |
| D 前端 API | 6 | api/skillCreator.ts | 全套 API 函数 |
| E 前端页面 | 7 | CreatorPlatform.tsx | 入口接入 |
| E 前端页面 | 8 | BasicConfigurationAndCode.tsx | 草稿配置 + 触发测试 |
| E 前端页面 | 9 | Loading.tsx | Centrifugo 订阅 |
| E 前端页面 | 10 | SkillReportPage.tsx | 报告 + 发布 |
| E 前端页面 | 11 | SkillManagementPage.tsx | 列表 |
| F E2E | 12 | tests/staging/probe_creator_platform.py | staging probe |

---

# Phase A — 后端 schema

## Task 1: Add `price_credits` + `tags` to SkillRelease

**Files:**
- Modify: `backend/execution/models.py` (`SkillRelease`, after line ~1397)
- Create: `backend/execution/migrations/00XX_skillrelease_price_tags.py`
- Modify (test): `backend/tests/execution/test_skill_test_models.py` (若已有 SkillRelease 测试则在那加;否则 create new file `tests/execution/test_skill_release_fields.py`)

- [ ] **Step 1.1: Write failing test for new fields**

`backend/tests/execution/test_skill_release_fields.py` (new):
```python
"""Tests for SkillRelease.price_credits + tags (波 1 Task 1)."""
import pytest
from execution.models import SkillRelease


@pytest.mark.django_db
def test_skill_release_price_credits_default_zero():
    r = SkillRelease.objects.create(
        name='t-default-price', version='v1',
        oss_key='skills/t/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
    )
    assert r.price_credits == 0


@pytest.mark.django_db
def test_skill_release_tags_default_empty_list():
    r = SkillRelease.objects.create(
        name='t-default-tags', version='v1',
        oss_key='skills/t/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
    )
    assert r.tags == []


@pytest.mark.django_db
def test_skill_release_accepts_tags_array():
    r = SkillRelease.objects.create(
        name='t-with-tags', version='v1',
        oss_key='skills/t/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        price_credits=150,
        tags=['数据清洗', 'Python', 'NodeJS'],
    )
    r.refresh_from_db()
    assert r.price_credits == 150
    assert r.tags == ['数据清洗', 'Python', 'NodeJS']
```

- [ ] **Step 1.2: Run test to verify it fails**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
pytest tests/execution/test_skill_release_fields.py -v
```
Expected: FAIL — `SkillRelease() got unexpected keyword arguments: 'price_credits'`

- [ ] **Step 1.3: Add fields to SkillRelease model**

Edit `backend/execution/models.py`, find the `SkillRelease` class (line 1208).
After the `scenarios_dump` field (~line 1392-1397) and before
`created_at = models.DateTimeField(auto_now_add=True)` (line 1398), add:

```python
    price_credits = models.IntegerField(
        default=0,
        help_text='Per-invocation sale price in tenant credits, set by '
                  'the creator at publish time. Separate from est_cost_cny '
                  '(platform cost estimate). 0 means free.',
    )
    tags = models.JSONField(
        default=list, blank=True,
        help_text='Up to 8 user-assigned tags (≤32 chars each). Length '
                  'validated by publish serializer, not at DB level.',
    )
```

- [ ] **Step 1.4: Generate migration**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
python manage.py makemigrations execution
```
Expected: creates `execution/migrations/00XX_skillrelease_price_credits_and_more.py` (auto-named).
Rename it manually to `00XX_skillrelease_price_tags.py` for clarity (optional).

- [ ] **Step 1.5: Apply migration**

```bash
python manage.py migrate execution
```

- [ ] **Step 1.6: Re-run test to verify PASS**

```bash
pytest tests/execution/test_skill_release_fields.py -v
```
Expected: 3 passed.

- [ ] **Step 1.7: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add execution/models.py execution/migrations/ tests/execution/test_skill_release_fields.py
git commit -m "feat(skill-release): add price_credits + tags fields"
```

---

## Task 2: Extend `SkillCreatorPublishSerializer` + publish action

**Files:**
- Modify: `backend/api/serializers_skill_wizard.py`
- Modify: `backend/api/views_skill_wizard.py` (`publish` action, line 170)
- Modify/Create (test): `backend/tests/api/test_skill_creator_session.py`

- [ ] **Step 2.1: Write failing tests**

Append to `backend/tests/api/test_skill_creator_session.py` (or create if missing):
```python
"""Tests for SkillCreatorSession publish flow with new fields."""
import pytest
from rest_framework.test import APIClient
from django.contrib.auth import get_user_model
from execution.models import SkillCreatorSession, SkillRelease

User = get_user_model()


@pytest.fixture
def authed_client(db):
    user = User.objects.create_user(username='creator-1', password='x')
    client = APIClient()
    client.force_authenticate(user=user)
    return client, user


@pytest.fixture
def ready_session(authed_client):
    _client, user = authed_client
    return SkillCreatorSession.objects.create(
        user=user,
        status=SkillCreatorSession.Status.TEST_DONE,
        draft_metadata={'name': 'data-cleaner', 'hivecore_type': 'knowledge'},
        draft_skill_md_body='# data-cleaner\n\nClean noisy data...',
    )


@pytest.mark.django_db
def test_publish_with_new_fields_writes_to_skill_release(authed_client, ready_session):
    client, _user = authed_client
    resp = client.post(
        f'/api/v1/skill-creator/sessions/{ready_session.id}/publish/',
        {
            'version': 'v1',
            'is_public': False,
            'price_credits': 150,
            'tags': ['数据清洗', 'Python'],
        },
        format='json',
    )
    assert resp.status_code == 201, resp.content
    rel = SkillRelease.objects.get(pk=resp.data['skill_release_id'])
    assert rel.price_credits == 150
    assert rel.tags == ['数据清洗', 'Python']
    assert rel.is_public is False


@pytest.mark.django_db
def test_publish_rejects_too_many_tags(authed_client, ready_session):
    client, _user = authed_client
    resp = client.post(
        f'/api/v1/skill-creator/sessions/{ready_session.id}/publish/',
        {
            'version': 'v1', 'is_public': False, 'price_credits': 0,
            'tags': ['t1', 't2', 't3', 't4', 't5', 't6', 't7', 't8', 't9'],
        },
        format='json',
    )
    assert resp.status_code == 400


@pytest.mark.django_db
def test_publish_rejects_negative_price(authed_client, ready_session):
    client, _user = authed_client
    resp = client.post(
        f'/api/v1/skill-creator/sessions/{ready_session.id}/publish/',
        {
            'version': 'v1', 'is_public': False, 'price_credits': -1,
            'tags': [],
        },
        format='json',
    )
    assert resp.status_code == 400


@pytest.mark.django_db
def test_publish_defaults_when_new_fields_omitted(authed_client, ready_session):
    """向后兼容:旧客户端不传新字段应仍能 publish。"""
    client, _user = authed_client
    resp = client.post(
        f'/api/v1/skill-creator/sessions/{ready_session.id}/publish/',
        {'version': 'v1', 'is_public': False},
        format='json',
    )
    assert resp.status_code == 201, resp.content
    rel = SkillRelease.objects.get(pk=resp.data['skill_release_id'])
    assert rel.price_credits == 0
    assert rel.tags == []
```

- [ ] **Step 2.2: Run tests to verify FAIL**

```bash
pytest tests/api/test_skill_creator_session.py -v -k "publish"
```
Expected: 4 failures (serializer doesn't know new fields; or publish action ignores them).

- [ ] **Step 2.3: Extend `SkillCreatorPublishSerializer`**

Edit `backend/api/serializers_skill_wizard.py`. Replace the existing
`SkillCreatorPublishSerializer` class (line 26-28) with:
```python
class SkillCreatorPublishSerializer(serializers.Serializer):
    version = serializers.CharField(max_length=64, default='v1')
    is_public = serializers.BooleanField(default=False)
    price_credits = serializers.IntegerField(
        min_value=0, max_value=100000, default=0,
    )
    tags = serializers.ListField(
        child=serializers.CharField(max_length=32),
        max_length=8,
        default=list,
    )

    def validate_tags(self, value):
        """Strip + dedupe tags, preserving order."""
        seen = set()
        out = []
        for tag in value:
            t = tag.strip()
            if t and t not in seen:
                seen.add(t)
                out.append(t)
        return out
```

- [ ] **Step 2.4: Update publish action to write new fields**

Edit `backend/api/views_skill_wizard.py`, find the `publish` method (line 170).
Locate the `SkillRelease.objects.create(...)` call (line 193) and add 2 fields:
```python
        rel = SkillRelease.objects.create(
            name=md['name'],
            version=s.validated_data['version'],
            oss_key=f"skills/{md['name']}/{s.validated_data['version']}.tar.gz",
            hivecore_type=md.get('hivecore_type', 'knowledge'),
            hivecore_tier='workshop',
            for_templates=md.get('for_templates') or [],
            description=session.draft_skill_md_body,
            description_short=md.get('description_short', ''),
            is_public=s.validated_data['is_public'],
            is_current=True,
            tier='experimental',
            author_user=request.user,
            created_by_tenant=getattr(request, 'tenant', None),
            price_credits=s.validated_data['price_credits'],
            tags=s.validated_data['tags'],
        )
```

- [ ] **Step 2.5: Re-run tests to verify PASS**

```bash
pytest tests/api/test_skill_creator_session.py -v -k "publish"
```
Expected: 4 passed.

- [ ] **Step 2.6: Commit**

```bash
git add api/serializers_skill_wizard.py api/views_skill_wizard.py tests/api/test_skill_creator_session.py
git commit -m "feat(skill-creator): publish accepts price_credits + tags"
```

---

# Phase B — 后端 materials 上传

## Task 3: presigned-upload action

**Files:**
- Modify: `backend/api/views_skill_wizard.py`
- Create: `backend/tests/api/test_skill_creator_materials.py`
- Reference: `backend/api/views.py:1920` (existing `FileViewSet.presigned_upload` pattern)

- [ ] **Step 3.1: Write failing tests**

Create `backend/tests/api/test_skill_creator_materials.py`:
```python
"""Tests for SkillCreatorSession materials presigned-upload action."""
import pytest
from unittest.mock import patch, MagicMock
from rest_framework.test import APIClient
from django.contrib.auth import get_user_model
from execution.models import SkillCreatorSession

User = get_user_model()


@pytest.fixture
def authed_client(db):
    user = User.objects.create_user(username='m1', password='x')
    client = APIClient()
    client.force_authenticate(user=user)
    return client, user


@pytest.fixture
def in_progress_session(authed_client):
    _, user = authed_client
    return SkillCreatorSession.objects.create(
        user=user, status=SkillCreatorSession.Status.IN_PROGRESS,
    )


@pytest.mark.django_db
def test_presigned_upload_returns_url_and_key(authed_client, in_progress_session):
    client, _ = authed_client
    fake_url = 'https://hive-preview-cache.oss-cn-hangzhou.aliyuncs.com/x?sig=…'
    with patch(
        'api.views_skill_wizard._sign_oss_put',
        return_value=(fake_url, '2026-05-20T10:30:00Z'),
    ):
        resp = client.post(
            f'/api/v1/skill-creator/sessions/{in_progress_session.id}/materials/presigned-upload/',
            {'filename': 'data.py', 'size_bytes': 4096, 'mime_type': 'text/x-python'},
            format='json',
        )
    assert resp.status_code == 200, resp.content
    assert resp.data['upload_url'] == fake_url
    assert 'skill-creator/' in resp.data['oss_key']
    assert resp.data['oss_key'].endswith('-data.py')


@pytest.mark.django_db
def test_presigned_upload_rejects_oversize(authed_client, in_progress_session):
    client, _ = authed_client
    resp = client.post(
        f'/api/v1/skill-creator/sessions/{in_progress_session.id}/materials/presigned-upload/',
        {'filename': 'huge.py', 'size_bytes': 10 * 1024 * 1024,
         'mime_type': 'text/x-python'},
        format='json',
    )
    assert resp.status_code == 413


@pytest.mark.django_db
def test_presigned_upload_rejects_bad_mime(authed_client, in_progress_session):
    client, _ = authed_client
    resp = client.post(
        f'/api/v1/skill-creator/sessions/{in_progress_session.id}/materials/presigned-upload/',
        {'filename': 'evil.exe', 'size_bytes': 1024,
         'mime_type': 'application/x-msdownload'},
        format='json',
    )
    assert resp.status_code == 415


@pytest.mark.django_db
def test_presigned_upload_rejects_terminal_session(authed_client):
    client, user = authed_client
    s = SkillCreatorSession.objects.create(
        user=user, status=SkillCreatorSession.Status.PUBLISHED,
    )
    with patch(
        'api.views_skill_wizard._sign_oss_put',
        return_value=('https://x', '2026-05-20T10:30:00Z'),
    ):
        resp = client.post(
            f'/api/v1/skill-creator/sessions/{s.id}/materials/presigned-upload/',
            {'filename': 'data.py', 'size_bytes': 100, 'mime_type': 'text/x-python'},
            format='json',
        )
    assert resp.status_code == 409
```

- [ ] **Step 3.2: Run tests to verify FAIL**

```bash
pytest tests/api/test_skill_creator_materials.py -v -k "presigned"
```
Expected: 4 failures (404 / endpoint missing).

- [ ] **Step 3.3: Implement presigned-upload action**

Edit `backend/api/views_skill_wizard.py`. Add at the top of file (after existing imports):
```python
import uuid as _uuid
from datetime import datetime, timedelta, timezone


_ALLOWED_MIMES = {
    'text/x-python',
    'text/javascript',
    'text/markdown',
    'text/plain',
}
_MAX_BYTES = 5 * 1024 * 1024  # 5 MB


def _sign_oss_put(oss_key: str, expires_seconds: int = 600) -> tuple[str, str]:
    """Return (signed_put_url, iso_expires_at) for an OSS PUT.

    Wraps the existing OSS signing helper used elsewhere; isolated as a
    module-level function so tests can patch it cleanly.

    Args:
        oss_key (`str`):
            OSS object key (path under bucket).
        expires_seconds (`int`, optional):
            URL validity window in seconds.

    Returns:
        `tuple[str, str]`:
            ``(url, expires_at_iso)``.
    """
    from orchestration.preview_builder.artifact_uploader import _get_oss_client

    bucket = _get_oss_client()
    url = bucket.sign_url(
        'PUT', oss_key, expires_seconds, slash_safe=True,
    )
    expires_at = (
        datetime.now(timezone.utc) + timedelta(seconds=expires_seconds)
    ).isoformat()
    return url, expires_at
```

Then inside the `SkillCreatorSessionViewSet` class, after the existing `publish`
action (line ~219), add:
```python
    @action(detail=True, methods=['post'], url_path='materials/presigned-upload')
    def materials_presigned_upload(self, request, id=None):
        """Issue an OSS presigned PUT URL for material upload.

        Returns 200 ``{upload_url, oss_key, expires_at}`` on success.
        Caller then PUTs file bytes to ``upload_url`` and calls
        ``materials/confirm-upload/`` to register the file.
        """
        session = self.get_object()
        if session.status in (
            session.Status.PUBLISHED,
            session.Status.ABANDONED,
        ):
            return Response(
                {'error': 'session is terminal', 'current_status': session.status},
                status=status.HTTP_409_CONFLICT,
            )

        filename = request.data.get('filename', '')
        size_bytes = int(request.data.get('size_bytes', 0))
        mime_type = request.data.get('mime_type', '')

        if not filename or size_bytes <= 0:
            return Response(
                {'error': 'filename + size_bytes required'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if size_bytes > _MAX_BYTES:
            return Response(
                {'error': 'too large', 'max_bytes': _MAX_BYTES},
                status=413,
            )
        if mime_type not in _ALLOWED_MIMES:
            return Response(
                {'error': 'unsupported mime', 'allowed': sorted(_ALLOWED_MIMES)},
                status=415,
            )

        safe_name = filename.replace('/', '_').replace('\\', '_')
        oss_key = (
            f'skill-creator/{session.id}/materials/'
            f'{_uuid.uuid4().hex[:12]}-{safe_name}'
        )
        url, expires_at = _sign_oss_put(oss_key)
        return Response(
            {'upload_url': url, 'oss_key': oss_key, 'expires_at': expires_at},
            status=status.HTTP_200_OK,
        )
```

- [ ] **Step 3.4: Re-run tests to verify PASS**

```bash
pytest tests/api/test_skill_creator_materials.py -v -k "presigned"
```
Expected: 4 passed.

- [ ] **Step 3.5: Commit**

```bash
git add api/views_skill_wizard.py tests/api/test_skill_creator_materials.py
git commit -m "feat(skill-creator): materials presigned-upload endpoint"
```

---

## Task 4: confirm-upload action

**Files:**
- Modify: `backend/api/views_skill_wizard.py`
- Modify (test): `backend/tests/api/test_skill_creator_materials.py`

- [ ] **Step 4.1: Append failing tests**

Append to `backend/tests/api/test_skill_creator_materials.py`:
```python
@pytest.mark.django_db
def test_confirm_upload_appends_to_materials(authed_client, in_progress_session):
    client, _ = authed_client
    with patch(
        'api.views_skill_wizard._head_oss_object',
        return_value={'size': 4096, 'exists': True},
    ):
        resp = client.post(
            f'/api/v1/skill-creator/sessions/{in_progress_session.id}/materials/confirm-upload/',
            {'filename': 'data.py', 'oss_key': 'skill-creator/x/data.py',
             'size_bytes': 4096, 'mime_type': 'text/x-python'},
            format='json',
        )
    assert resp.status_code == 200
    assert len(resp.data) == 1
    assert resp.data[0]['filename'] == 'data.py'
    assert resp.data[0]['oss_key'] == 'skill-creator/x/data.py'
    in_progress_session.refresh_from_db()
    assert len(in_progress_session.materials) == 1


@pytest.mark.django_db
def test_confirm_upload_409_when_oss_object_missing(authed_client, in_progress_session):
    client, _ = authed_client
    with patch(
        'api.views_skill_wizard._head_oss_object',
        return_value={'exists': False},
    ):
        resp = client.post(
            f'/api/v1/skill-creator/sessions/{in_progress_session.id}/materials/confirm-upload/',
            {'filename': 'data.py', 'oss_key': 'skill-creator/x/data.py',
             'size_bytes': 4096, 'mime_type': 'text/x-python'},
            format='json',
        )
    assert resp.status_code == 409
    assert 'oss object missing' in resp.data['error'].lower()


@pytest.mark.django_db
def test_confirm_upload_409_when_size_mismatch(authed_client, in_progress_session):
    client, _ = authed_client
    with patch(
        'api.views_skill_wizard._head_oss_object',
        return_value={'exists': True, 'size': 1},
    ):
        resp = client.post(
            f'/api/v1/skill-creator/sessions/{in_progress_session.id}/materials/confirm-upload/',
            {'filename': 'data.py', 'oss_key': 'skill-creator/x/data.py',
             'size_bytes': 4096, 'mime_type': 'text/x-python'},
            format='json',
        )
    assert resp.status_code == 409
    assert 'size mismatch' in resp.data['error'].lower()
```

- [ ] **Step 4.2: Run tests to verify FAIL**

```bash
pytest tests/api/test_skill_creator_materials.py -v -k "confirm"
```
Expected: 3 failures.

- [ ] **Step 4.3: Add `_head_oss_object` helper + `confirm_upload` action**

Edit `backend/api/views_skill_wizard.py`. After `_sign_oss_put` add:
```python
def _head_oss_object(oss_key: str) -> dict:
    """HEAD an OSS object; return ``{exists: bool, size: int | None}``.

    Args:
        oss_key (`str`):
            OSS object key.

    Returns:
        `dict`:
            ``{exists: True, size: int}`` or ``{exists: False}``.
    """
    from orchestration.preview_builder.artifact_uploader import _get_oss_client
    bucket = _get_oss_client()
    try:
        meta = bucket.head_object(oss_key)
        return {'exists': True, 'size': meta.content_length}
    except Exception:  # noqa: BLE001 — OSS NotFound / network errors
        return {'exists': False}
```

Inside `SkillCreatorSessionViewSet`, after `materials_presigned_upload`, add:
```python
    @action(detail=True, methods=['post'], url_path='materials/confirm-upload')
    def materials_confirm_upload(self, request, id=None):
        """Verify the OSS object exists, then append to session.materials.

        Returns 200 with the full materials JSON array (after append).
        """
        session = self.get_object()
        filename = request.data.get('filename', '')
        oss_key = request.data.get('oss_key', '')
        size_bytes = int(request.data.get('size_bytes', 0))
        mime_type = request.data.get('mime_type', '')

        if not (filename and oss_key and size_bytes > 0 and mime_type):
            return Response(
                {'error': 'filename, oss_key, size_bytes, mime_type required'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        head = _head_oss_object(oss_key)
        if not head.get('exists'):
            return Response(
                {'error': 'oss object missing'},
                status=status.HTTP_409_CONFLICT,
            )
        if head.get('size') is not None and head['size'] != size_bytes:
            return Response(
                {'error': 'size mismatch', 'actual': head['size']},
                status=status.HTTP_409_CONFLICT,
            )

        materials = list(session.materials or [])
        materials.append({
            'filename': filename,
            'oss_key': oss_key,
            'size_bytes': size_bytes,
            'mime_type': mime_type,
            'uploaded_at': datetime.now(timezone.utc).isoformat(),
        })
        session.materials = materials
        session.save(update_fields=['materials', 'updated_at'])
        return Response(materials, status=status.HTTP_200_OK)
```

- [ ] **Step 4.4: Re-run tests to verify PASS**

```bash
pytest tests/api/test_skill_creator_materials.py -v
```
Expected: 7 passed (4 presigned + 3 confirm).

- [ ] **Step 4.5: Commit**

```bash
git add api/views_skill_wizard.py tests/api/test_skill_creator_materials.py
git commit -m "feat(skill-creator): materials confirm-upload endpoint"
```

---

# Phase C — 后端 catalog 暴露新字段

## Task 5: `SkillCatalogSerializer` 加 `price_credits` + `tags` + `is_public`

**Files:**
- Modify: `backend/api/serializers_skills.py`
- Create/Modify (test): `backend/tests/api/test_skill_catalog_fields.py`

- [ ] **Step 5.1: Write failing test**

Create `backend/tests/api/test_skill_catalog_fields.py`:
```python
"""Tests for SkillCatalogSerializer exposing new fields (波 1 Task 5)."""
import pytest
from rest_framework.test import APIClient
from django.contrib.auth import get_user_model
from execution.models import SkillRelease

User = get_user_model()


@pytest.mark.django_db
def test_catalog_serializer_exposes_price_tags_is_public():
    user = User.objects.create_user(username='c1', password='x')
    rel = SkillRelease.objects.create(
        name='catalog-t', version='v1',
        oss_key='skills/catalog-t/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        tier=SkillRelease.Tier.BETA,
        is_public=True, is_current=True,
        price_credits=200,
        tags=['demo', 'test'],
    )
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.get('/api/v1/skills/')
    assert resp.status_code == 200
    items = resp.data.get('results') or resp.data
    match = next((x for x in items if x['name'] == 'catalog-t'), None)
    assert match is not None, f'catalog-t not in {items!r}'
    assert match['price_credits'] == 200
    assert match['tags'] == ['demo', 'test']
    assert match['is_public'] is True
```

- [ ] **Step 5.2: Run test to verify FAIL**

```bash
pytest tests/api/test_skill_catalog_fields.py -v
```
Expected: FAIL — `KeyError: 'price_credits'`.

- [ ] **Step 5.3: Add fields to `SkillCatalogSerializer.Meta.fields`**

Edit `backend/api/serializers_skills.py`. In the `Meta.fields` list (around
line 34-44), add 3 entries:
```python
        fields = [
            'id', 'name', 'version', 'tier',
            'hivecore_type', 'hivecore_tier',
            'description_short', 'est_cost_cny',
            'for_templates', 'is_platform',
            'quality_score', 'preview_md',
            'test_run_summary', 'scenarios_dump',
            'evaluated_at',
            'preview_html_url',
            'benchmark',
            # 波 1 Task 5
            'price_credits', 'tags', 'is_public',
        ]
        read_only_fields = fields
```

- [ ] **Step 5.4: Re-run test to verify PASS**

```bash
pytest tests/api/test_skill_catalog_fields.py -v
```
Expected: 1 passed.

- [ ] **Step 5.5: Commit**

```bash
git add api/serializers_skills.py tests/api/test_skill_catalog_fields.py
git commit -m "feat(skill-catalog): expose price_credits + tags + is_public"
```

---

# Phase D — 前端 API 模块

## Task 6: Create `src/api/skillCreator.ts`

**Files:**
- Create: `frontend/src/api/skillCreator.ts`
- Create: `frontend/src/api/skillCreator.test.ts` (Vitest + MSW or simple mock)

- [ ] **Step 6.1: Write failing tests**

Create `frontend/src/api/skillCreator.test.ts`:
```typescript
import { describe, it, expect, vi, beforeEach } from 'vitest';
import {
  createSession, getSession, listInProgress,
  submitTurn, presignedUploadMaterial, confirmUploadMaterial,
  enqueuePreview, getTestReport, publishSession,
} from './skillCreator';

vi.mock('./client', () => {
  return {
    default: {
      get: vi.fn(),
      post: vi.fn(),
      patch: vi.fn(),
    },
  };
});

import apiClient from './client';

describe('skillCreator API', () => {
  beforeEach(() => vi.clearAllMocks());

  it('createSession POSTs /skill-creator/sessions/ and returns session', async () => {
    (apiClient.post as any).mockResolvedValue({
      data: { id: 'uuid-1', status: 'in_progress', history: [], materials: [],
              draft_metadata: {}, draft_skill_md_body: '' },
    });
    const s = await createSession();
    expect(apiClient.post).toHaveBeenCalledWith('/skill-creator/sessions/', {});
    expect(s.id).toBe('uuid-1');
    expect(s.status).toBe('in_progress');
  });

  it('listInProgress returns latest in_progress session or null', async () => {
    (apiClient.get as any).mockResolvedValue({
      data: { results: [{ id: 'uuid-2', status: 'in_progress', history: [],
                          materials: [], draft_metadata: {}, draft_skill_md_body: '' }] },
    });
    const s = await listInProgress();
    expect(apiClient.get).toHaveBeenCalledWith(
      '/skill-creator/sessions/?status=in_progress'
    );
    expect(s?.id).toBe('uuid-2');
  });

  it('listInProgress returns null when no session', async () => {
    (apiClient.get as any).mockResolvedValue({ data: { results: [] } });
    const s = await listInProgress();
    expect(s).toBeNull();
  });

  it('submitTurn POSTs /turn/ with message', async () => {
    (apiClient.post as any).mockResolvedValue({
      data: { assistant_action: 'continue', assistant_message: 'ok',
              draft_metadata: {}, status: 'in_progress' },
    });
    const r = await submitTurn('uuid-1', 'hello');
    expect(apiClient.post).toHaveBeenCalledWith(
      '/skill-creator/sessions/uuid-1/turn/', { message: 'hello' }
    );
    expect(r.status).toBe('in_progress');
  });

  it('publishSession sends price_credits + tags', async () => {
    (apiClient.post as any).mockResolvedValue({
      data: { skill_release_id: 42, name: 'x', version: 'v1', tier: 'experimental' },
    });
    const r = await publishSession('uuid-1', {
      version: 'v1', isPublic: false, priceCredits: 150,
      tags: ['python', 'data'],
    });
    expect(apiClient.post).toHaveBeenCalledWith(
      '/skill-creator/sessions/uuid-1/publish/',
      { version: 'v1', is_public: false, price_credits: 150, tags: ['python', 'data'] }
    );
    expect(r.skillReleaseId).toBe(42);
  });

  it('presignedUploadMaterial returns OSS upload URL', async () => {
    (apiClient.post as any).mockResolvedValue({
      data: { upload_url: 'https://oss/x', oss_key: 'skill-creator/u1/materials/abc-data.py',
              expires_at: '2026-05-20T10:30:00Z' },
    });
    const r = await presignedUploadMaterial('uuid-1', {
      filename: 'data.py', sizeBytes: 4096, mimeType: 'text/x-python',
    });
    expect(r.uploadUrl).toBe('https://oss/x');
    expect(r.ossKey).toContain('-data.py');
  });
});
```

- [ ] **Step 6.2: Run test to verify FAIL**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
npx vitest run src/api/skillCreator.test.ts
```
Expected: FAIL — `Cannot find module './skillCreator'`.

- [ ] **Step 6.3: Write `src/api/skillCreator.ts`**

Create `frontend/src/api/skillCreator.ts`:
```typescript
/**
 * Skill Creator API — SkillCreatorSession ViewSet wrapper (波 1).
 *
 * Wraps /api/v1/skill-creator/sessions/* endpoints used by the
 * creator platform pages (CreatorPlatform → BasicConfigurationAndCode →
 * SkillReportPage → SkillManagementPage).
 */
import apiClient from './client';
import { keysToCamelCase, keysToSnakeCase } from './utils';

export type SkillCreatorStatus =
  | 'in_progress'
  | 'draft_ready'
  | 'testing'
  | 'test_done'
  | 'published'
  | 'abandoned';

export interface SkillCreatorMaterial {
  filename: string;
  ossKey: string;
  sizeBytes: number;
  mimeType: string;
  uploadedAt: string;
}

export interface SkillCreatorSession {
  id: string;
  status: SkillCreatorStatus;
  history: Array<{ role: 'user' | 'assistant'; content: string; action?: string }>;
  materials: SkillCreatorMaterial[];
  draftMetadata: Record<string, unknown>;
  draftSkillMdBody: string;
  publishedSkillRelease: number | null;
  testRunSummary: Record<string, unknown>;
  createdAt: string;
  updatedAt: string;
}

export interface TurnResponse {
  assistantAction: string;
  assistantMessage: string;
  draftMetadata: Record<string, unknown>;
  status: SkillCreatorStatus;
}

export interface PresignedUploadResponse {
  uploadUrl: string;
  ossKey: string;
  expiresAt: string;
}

export interface PreviewEnqueueResponse {
  taskId: string;
  centrifugoChannel: string;
  centrifugoToken: string;
}

export interface PublishParams {
  version: string;
  isPublic: boolean;
  priceCredits: number;
  tags: string[];
}

export interface PublishResponse {
  skillReleaseId: number;
  name: string;
  version: string;
  tier: string;
}

export async function createSession(): Promise<SkillCreatorSession> {
  const resp = await apiClient.post('/skill-creator/sessions/', {});
  return keysToCamelCase<SkillCreatorSession>(resp.data);
}

export async function getSession(id: string): Promise<SkillCreatorSession> {
  const resp = await apiClient.get(`/skill-creator/sessions/${id}/`);
  return keysToCamelCase<SkillCreatorSession>(resp.data);
}

/** Get the latest in_progress session for the current user, or null. */
export async function listInProgress(): Promise<SkillCreatorSession | null> {
  const resp = await apiClient.get('/skill-creator/sessions/?status=in_progress');
  const results = (resp.data.results || resp.data) as unknown[];
  if (!Array.isArray(results) || results.length === 0) return null;
  return keysToCamelCase<SkillCreatorSession>(results[0]);
}

export async function submitTurn(id: string, message: string): Promise<TurnResponse> {
  const resp = await apiClient.post(
    `/skill-creator/sessions/${id}/turn/`, { message },
  );
  return keysToCamelCase<TurnResponse>(resp.data);
}

export async function presignedUploadMaterial(
  id: string,
  params: { filename: string; sizeBytes: number; mimeType: string },
): Promise<PresignedUploadResponse> {
  const resp = await apiClient.post(
    `/skill-creator/sessions/${id}/materials/presigned-upload/`,
    keysToSnakeCase(params),
  );
  return keysToCamelCase<PresignedUploadResponse>(resp.data);
}

export async function confirmUploadMaterial(
  id: string,
  params: { filename: string; ossKey: string; sizeBytes: number; mimeType: string },
): Promise<SkillCreatorMaterial[]> {
  const resp = await apiClient.post(
    `/skill-creator/sessions/${id}/materials/confirm-upload/`,
    keysToSnakeCase(params),
  );
  return keysToCamelCase<SkillCreatorMaterial[]>(resp.data);
}

export async function enqueuePreview(
  id: string,
  mode: 'create' | 'evaluate' = 'create',
  reuseFeedback = false,
): Promise<PreviewEnqueueResponse> {
  const resp = await apiClient.post(
    `/skill-creator/sessions/${id}/preview/`,
    { mode, reuse_feedback: reuseFeedback },
  );
  return keysToCamelCase<PreviewEnqueueResponse>(resp.data);
}

export interface TestReport {
  passRate?: number;
  perScenario?: Array<Record<string, unknown>>;
  failureModes?: string[];
  [k: string]: unknown;
}

export async function getTestReport(id: string): Promise<TestReport> {
  const resp = await apiClient.get(`/skill-creator/sessions/${id}/test-report/`);
  return keysToCamelCase<TestReport>(resp.data);
}

export async function publishSession(
  id: string, params: PublishParams,
): Promise<PublishResponse> {
  const resp = await apiClient.post(
    `/skill-creator/sessions/${id}/publish/`,
    {
      version: params.version,
      is_public: params.isPublic,
      price_credits: params.priceCredits,
      tags: params.tags,
    },
  );
  return keysToCamelCase<PublishResponse>(resp.data);
}
```

- [ ] **Step 6.4: Re-run test to verify PASS**

```bash
npx vitest run src/api/skillCreator.test.ts
```
Expected: all passed.

- [ ] **Step 6.5: Typecheck**

```bash
npx tsc --noEmit 2>&1 | grep -E "skillCreator" | head -20
```
Expected: 0 lines.

- [ ] **Step 6.6: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
git add src/api/skillCreator.ts src/api/skillCreator.test.ts
git commit -m "feat(api): skill creator session API wrapper"
```

---

# Phase E — 前端页面接入

## Task 7: CreatorPlatform.tsx 入口接入

**Files:**
- Modify: `frontend/src/pages/CreatorPlatform/CreatorPlatform.tsx`

> **Note for the implementer:** 现状所有交互都是 local state(`useState`)
> + `setIsLoading(true)` 直接 navigate。要把 chat / 上传 / 生成草稿全接到 API。
> 保留现有的 UI(robot avatar / RainbowButton / 拖拽框等)不变,只替换数据来源。

- [ ] **Step 7.1: 阅读现状**

```bash
cat src/pages/CreatorPlatform/CreatorPlatform.tsx | head -100
```
关键现状(line 引用 `creator-platform-integration-design.md §6`):
- `handleSend` 把 message 放进 local `messages` state(line 52-60)
- `appendFiles` 只塞进 `uploadedFiles` local state(line 69-76)
- `handleGenerate` 只触发 `setIsLoading(true)`(line 96-98)
- `Loading.onComplete` 直接 `navigate("/basicConfigurationAndCode")`(line 101)

- [ ] **Step 7.2: 改写组件主体**

将 `CreatorPlatform.tsx` 整体替换为如下逻辑骨架(完整代码,保留所有 UI):

```typescript
import { useEffect, useRef, useState, type ChangeEvent, type DragEvent, type KeyboardEvent } from "react";
import { Avatar, Button, message as antdMessage } from "antd";
import { FileOutlined, UserOutlined } from "@ant-design/icons";
import { Send } from "lucide-react";
import { useNavigate } from "react-router-dom";
import { RainbowButton } from "@/components/RainbowButton/RainbowButton";
import { useDarkModeValue } from "@/hooks/useDarkMode";
import logoNight from "@/assets/logo-night.png";
import logoDay from "@/assets/logo-day.png";
import creatorPlatformMySkillsBtnIcon from "@/assets/creatorPlatform_my_skills_btn_icon.png";
import creatorPlatformMySkillsLightBtnIcon from "@/assets/creatorPlatform_my_skills_light_btn_icon.png";
import creatorPlatformRobotAvatar from "@/assets/creatorPlatform_robot_icon.png";
import roundTableBodySidebarIcon from "@/assets/roundTable_bodySidebar_icon.png";
import roundTableBodySidebarLightIcon from "@/assets/roundTable_light_bodySidebar_icon.png";
import creatorPlatformUploadIcon from "@/assets/creatorPlatform_upload_icon.png";
import Loading from "./Loading/Loading";
import styles from "./CreatorPlatform.module.css";
import {
  createSession,
  listInProgress,
  submitTurn,
  presignedUploadMaterial,
  confirmUploadMaterial,
  type SkillCreatorSession,
} from "@/api/skillCreator";

const robotQuestions = [
  "你想让 Agent 学会什么?",
  "用在什么场景?",
  "哪种 Agent 应该有这个能力?",
];

const SESSION_STORAGE_KEY = "skillCreator.sessionId";
const MIME_MAP: Record<string, string> = {
  py: "text/x-python", js: "text/javascript", md: "text/markdown", txt: "text/plain",
};

type ChatMessage = { id: string; role: "user" | "bot"; text: string };

const CreatorPlatform = () => {
  const isDarkMode = useDarkModeValue();
  const navigate = useNavigate();
  const [session, setSession] = useState<SkillCreatorSession | null>(null);
  const [inputValue, setInputValue] = useState("");
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [isLoading, setIsLoading] = useState(false);
  const [isSending, setIsSending] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);

  // Bootstrap: reuse latest in_progress session or create a new one
  useEffect(() => {
    (async () => {
      const stored = sessionStorage.getItem(SESSION_STORAGE_KEY);
      try {
        let s = stored ? await listInProgress() : await listInProgress();
        if (!s) s = await createSession();
        sessionStorage.setItem(SESSION_STORAGE_KEY, s.id);
        setSession(s);
        // Replay history into local message list
        setMessages(
          s.history
            .filter((h) => h.role === "user" || h.role === "assistant")
            .map((h, i) => ({
              id: `${s.id}-${i}`,
              role: h.role === "user" ? "user" : "bot",
              text: h.content,
            })),
        );
      } catch (err) {
        antdMessage.error(`无法初始化会话: ${(err as Error).message}`);
      }
    })();
  }, []);

  const handleSend = async () => {
    const text = inputValue.trim();
    if (!text || !session || isSending) return;
    setMessages((p) => [...p, { id: `${Date.now()}-u`, role: "user", text }]);
    setInputValue("");
    setIsSending(true);
    try {
      const r = await submitTurn(session.id, text);
      setMessages((p) => [...p, { id: `${Date.now()}-b`, role: "bot", text: r.assistantMessage }]);
      // 状态可能已转 draft_ready,刷新一次拿最新 session
      if (r.status === "draft_ready") {
        // 自动跳到基础配置页
        navigate(`/basicConfigurationAndCode?session=${session.id}`);
      }
    } catch (err) {
      antdMessage.error(`发送失败: ${(err as Error).message}`);
    } finally {
      setIsSending(false);
    }
  };

  const handleKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      handleSend();
    }
  };

  const uploadOne = async (file: File) => {
    if (!session) throw new Error("会话未就绪");
    const ext = file.name.split(".").pop()?.toLowerCase() || "txt";
    const mime = MIME_MAP[ext] || "text/plain";
    const { uploadUrl, ossKey } = await presignedUploadMaterial(session.id, {
      filename: file.name, sizeBytes: file.size, mimeType: mime,
    });
    const putResp = await fetch(uploadUrl, { method: "PUT", body: file });
    if (!putResp.ok) throw new Error(`OSS PUT failed: ${putResp.status}`);
    const materials = await confirmUploadMaterial(session.id, {
      filename: file.name, ossKey, sizeBytes: file.size, mimeType: mime,
    });
    setSession((s) => (s ? { ...s, materials } : s));
  };

  const appendFiles = async (fileList: FileList | null) => {
    if (!fileList || fileList.length === 0) return;
    for (const file of Array.from(fileList)) {
      try { await uploadOne(file); }
      catch (err) { antdMessage.error(`上传 ${file.name} 失败: ${(err as Error).message}`); }
    }
  };

  const handleClickUpload = () => fileInputRef.current?.click();
  const handleFileChange = (e: ChangeEvent<HTMLInputElement>) => {
    appendFiles(e.target.files);
    e.target.value = "";
  };
  const handleDragOver = (e: DragEvent<HTMLDivElement>) => e.preventDefault();
  const handleDrop = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    appendFiles(e.dataTransfer.files);
  };

  const handleGenerate = () => {
    if (!session) return;
    setIsLoading(true);
  };

  if (isLoading) {
    return <Loading onComplete={() => session && navigate(`/basicConfigurationAndCode?session=${session.id}`)} />;
  }

  return (
    <div className={styles.creatorPlatformcontainer}>
      {/* 头部 unchanged from current code */}
      <div className={styles.header}>
        <div className={styles.logoBody}>
          <img className={styles.logo} src={isDarkMode ? logoNight : logoDay} />
          <span className={styles.logoText}>创作者平台</span>
        </div>
        <Button className={styles.mySkillsBtn} onClick={() => navigate("/skillManagementPage")}>
          <img className={styles.mySkillsBtnIcon}
               src={isDarkMode ? creatorPlatformMySkillsBtnIcon : creatorPlatformMySkillsLightBtnIcon} />
          <span className={styles.mySkillsBtnText}>我的 Skills (数据总览)</span>
        </Button>
      </div>
      <div className={styles.content}>
        {/* chat — unchanged JSX, only data source swapped */}
        <div className={styles.chat}>
          <div className={styles.chatMessages}>
            <div className={styles.messageRowBot}>
              <Avatar className={styles.chatAvatar} shape="square" size={32} src={creatorPlatformRobotAvatar} />
              <div className={styles.botBubble}>
                <p className={styles.botBubbleLine}>你好,创作者!进入<span className={styles.highlight}>创作者平台</span>。</p>
                <p className={styles.botBubbleLine}>我是您的 ONES Skill 助手,为了帮您快速生成精准的 Skill 草稿,我们需要明确以下几个关键问题:</p>
                <ul className={styles.botList}>
                  {robotQuestions.map((t) => (
                    <li key={t} className={styles.botListItem}>
                      <img className={styles.botListIcon} src={isDarkMode ? roundTableBodySidebarIcon : roundTableBodySidebarLightIcon} />
                      <span>{t}</span>
                    </li>
                  ))}
                </ul>
                <div className={styles.botBubbleDivider} />
              </div>
            </div>
            {messages.map((m) =>
              m.role === "user" ? (
                <div key={m.id} className={styles.messageRowUser}>
                  <div className={styles.userBubble}>{m.text}</div>
                  <Avatar className={styles.chatAvatar} shape="square" size={32} icon={<UserOutlined />} />
                </div>
              ) : (
                <div key={m.id} className={styles.messageRowBot}>
                  <Avatar className={styles.chatAvatar} shape="square" size={32} src={creatorPlatformRobotAvatar} />
                  <div className={styles.botBubble}>{m.text}</div>
                </div>
              ),
            )}
          </div>
          <div className={styles.chatInputBar}>
            <input className={styles.chatInput} placeholder="描述您的 Skill 需求..."
                   value={inputValue} onChange={(e) => setInputValue(e.target.value)}
                   onKeyDown={handleKeyDown} />
            <RainbowButton className={styles.chatSendBtn} onClick={handleSend}
                           disabled={!inputValue.trim() || isSending}>
              send <Send size={16} />
            </RainbowButton>
          </div>
        </div>
        {/* upload file — JSX unchanged except using session.materials */}
        <div className={styles.uploadFile}>
          <div className={styles.uploadArea} onClick={handleClickUpload}
               onDragOver={handleDragOver} onDrop={handleDrop}>
            <div className={styles.uploadHint}>
              <img className={styles.uploadHintIcon} src={creatorPlatformUploadIcon} />
              <div className={styles.uploadHintTitle}>拖拽补充材料至此处</div>
              <div className={styles.uploadHintDesc}>支持 .py, .js, .md (可选)</div>
            </div>
            {session && session.materials.length > 0 ? (
              <div className={styles.uploadedList}>
                <div className={styles.uploadedTitle}>已上传 ({session.materials.length})</div>
                <div className={styles.uploadedItems}>
                  {session.materials.map((f) => (
                    <div key={f.ossKey} className={styles.uploadedItem}>
                      <FileOutlined className={styles.uploadedItemIcon} />
                      <span className={styles.uploadedItemName}>{f.filename}</span>
                    </div>
                  ))}
                </div>
              </div>
            ) : (<div className={styles.uploadSpacer} />)}
            <input ref={fileInputRef} type="file" multiple accept=".py,.js,.md"
                   className={styles.uploadInput} onChange={handleFileChange} />
          </div>
          <Button className={styles.generateBtn} onClick={handleGenerate}
                  disabled={!session}>
            生成草稿
          </Button>
        </div>
      </div>
    </div>
  );
};

export default CreatorPlatform;
```

- [ ] **Step 7.3: 启动 dev server 手测**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
npm run dev
```
打开 `http://localhost:5173/creatorPlatform`,验证:
- 入口能看到机器人欢迎语
- 输入消息按 Enter 能 POST `/turn/`(看 DevTools Network)
- 拖个 .py 文件能 PUT OSS + 出现在右侧 uploaded list
- "生成草稿" 跳到 `/basicConfigurationAndCode?session=<id>`

- [ ] **Step 7.4: Typecheck + lint**

```bash
npx tsc --noEmit 2>&1 | head -20
npm run lint -- src/pages/CreatorPlatform/CreatorPlatform.tsx 2>&1 | tail -10
```
Expected: 0 errors.

- [ ] **Step 7.5: Commit**

```bash
git add src/pages/CreatorPlatform/CreatorPlatform.tsx
git commit -m "feat(creator-platform): wire CreatorPlatform entry to skill-creator session API"
```

---

## Task 8: BasicConfigurationAndCode.tsx 接入

**Files:**
- Modify: `frontend/src/pages/CreatorPlatform/BasicConfigurationAndCode/BasicConfigurationAndCode.tsx`

- [ ] **Step 8.1: 阅读现状**

现有代码(127 行):写死的 `treeData`,"进行测试" 只触发 `setIsLoading(true)`。

- [ ] **Step 8.2: 改写组件**

完整替换 `BasicConfigurationAndCode.tsx`:
```typescript
import { useEffect, useState } from "react";
import { FileOutlined, SettingOutlined } from "@ant-design/icons";
import { Tree, message as antdMessage } from "antd";
import type { TreeDataNode } from "antd";
import { useNavigate, useSearchParams } from "react-router-dom";
import ConfirmButton from "@/pages/CreatorPlatform/components/ConfirmButton/ConfirmButton";
import SkillHeader from "@/pages/CreatorPlatform/components/SkillHeader/SkillHeader";
import StepBar from "@/pages/CreatorPlatform/components/StepBar/StepBar";
import Loading from "@/pages/CreatorPlatform/Loading/Loading";
import styles from "./BasicConfigurationAndCode.module.css";
import { getSession, enqueuePreview, type SkillCreatorSession } from "@/api/skillCreator";

const { DirectoryTree } = Tree;

const BasicConfigurationAndCode = () => {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const sessionId = searchParams.get("session") || "";
  const [session, setSession] = useState<SkillCreatorSession | null>(null);
  const [skillName, setSkillName] = useState("");
  const [coreDescription, setCoreDescription] = useState("");
  const [isLoading, setIsLoading] = useState(false);
  const [previewChannel, setPreviewChannel] = useState("");
  const [previewToken, setPreviewToken] = useState("");

  useEffect(() => {
    if (!sessionId) {
      antdMessage.error("缺少 session 参数");
      navigate("/creatorPlatform");
      return;
    }
    (async () => {
      try {
        const s = await getSession(sessionId);
        setSession(s);
        setSkillName((s.draftMetadata.name as string) || "");
        setCoreDescription((s.draftMetadata.description_short as string) || s.draftSkillMdBody.slice(0, 200));
      } catch (err) {
        antdMessage.error(`无法加载会话: ${(err as Error).message}`);
      }
    })();
  }, [sessionId, navigate]);

  const treeData: TreeDataNode[] = session
    ? session.materials.map((m) => ({
        title: m.filename, key: m.ossKey, icon: <FileOutlined />,
      }))
    : [];

  const handleStartTest = async () => {
    if (!session) return;
    try {
      const r = await enqueuePreview(session.id, "create");
      setPreviewChannel(r.centrifugoChannel);
      setPreviewToken(r.centrifugoToken);
      setIsLoading(true);
    } catch (err) {
      antdMessage.error(`触发测试失败: ${(err as Error).message}`);
    }
  };

  if (isLoading) {
    return (
      <Loading
        title="测试中"
        channel={previewChannel}
        token={previewToken}
        onComplete={() => navigate(`/skillReportPage?session=${session?.id}`)}
      />
    );
  }

  return (
    <div className={styles.pageContainer}>
      <SkillHeader />
      <div className={styles.pageLayout}>
        <StepBar activeStep={1} />
        <div className={styles.pageContent}>
          <div className={styles.basicConfig}>
            <div className={styles.mainHeader}>
              <div className={`${styles.mainHeaderIcon} ${styles.basicConfigIcon}`}>
                <SettingOutlined />
              </div>
              <div className={styles.mainHeaderText}>基础配置与代码草稿</div>
            </div>
            <div className={styles.basicConfigContent}>
              <div className={styles.formGroup}>
                <div className={styles.formLabel}>Skill 名称</div>
                <input
                  className={styles.formInput}
                  type="text"
                  placeholder="请输入 Skill 名称"
                  value={skillName}
                  onChange={(e) => setSkillName(e.target.value)}
                />
              </div>
              <div className={styles.formGroup}>
                <div className={styles.formLabel}>适用 Agent 角色</div>
                <input
                  className={`${styles.formInput} ${styles.formInputReadonly}`}
                  type="text" readOnly
                  value={(session?.draftMetadata.for_templates as string[] | undefined)?.join(", ") || "通用 Agent"}
                />
              </div>
              <div className={styles.formGroup}>
                <div className={styles.formLabel}>核心描述</div>
                <textarea
                  className={`${styles.formTextarea} ${styles.formInputReadonly}`}
                  readOnly rows={4} value={coreDescription}
                />
              </div>
              <div className={styles.formGroup}>
                <div className={styles.formLabel}>文件列表</div>
                <div className={styles.fileTree}>
                  {treeData.length > 0
                    ? <DirectoryTree treeData={treeData} selectable={false} defaultExpandAll showLine />
                    : <div style={{ color: "#888", padding: "16px" }}>未上传任何材料</div>
                  }
                </div>
              </div>
              <div className={styles.confirmBtn}>
                <ConfirmButton className={styles.testBtn} text="进行测试" onClick={handleStartTest} />
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
};

export default BasicConfigurationAndCode;
```

- [ ] **Step 8.3: Dev test**

URL: `http://localhost:5173/basicConfigurationAndCode?session=<id>`(用 Task 7
里跳过来的 id)。验证:
- skill 名称 / 核心描述自动填充
- 文件列表显示已上传 materials
- "进行测试" 弹 Loading 页

- [ ] **Step 8.4: Commit**

```bash
git add src/pages/CreatorPlatform/BasicConfigurationAndCode/BasicConfigurationAndCode.tsx
git commit -m "feat(creator-platform): wire BasicConfigurationAndCode to session draft"
```

---

## Task 9: Loading.tsx — Centrifugo 订阅

**Files:**
- Modify: `frontend/src/pages/CreatorPlatform/Loading/Loading.tsx`

- [ ] **Step 9.1: 阅读现状**

```bash
cat src/pages/CreatorPlatform/Loading/Loading.tsx
```
现状:纯 setTimeout 假进度。

- [ ] **Step 9.2: 改写支持 Centrifugo channel + token**

完整替换 `Loading.tsx`:
```typescript
import { useEffect, useState } from "react";
import styles from "./Loading.module.css";
import { getRealtimeClient, subscribeToChannel } from "@/api/realtime";

interface LoadingProps {
  title?: string;
  channel?: string;
  token?: string;
  onComplete: () => void;
}

const STAGE_ORDER = [
  "drafting_evals",
  "running_with_skill",
  "running_baseline",
  "grading",
  "aggregating",
  "rendering_viewer",
  "uploading",
  "done",
];

const STAGE_LABEL: Record<string, string> = {
  drafting_evals: "起草评估测试",
  running_with_skill: "运行 with-skill",
  running_baseline: "运行 baseline",
  grading: "评分中",
  aggregating: "聚合结果",
  rendering_viewer: "生成报告页",
  uploading: "上传产物",
  done: "完成",
};

const Loading: React.FC<LoadingProps> = ({ title = "处理中", channel, token, onComplete }) => {
  const [stage, setStage] = useState<string>(STAGE_ORDER[0]);
  const [percent, setPercent] = useState(0);

  useEffect(() => {
    // Fallback: 无 channel 时退化为 setTimeout 假进度(兼容 CreatorPlatform 入口跳转)
    if (!channel || !token) {
      const t = setTimeout(onComplete, 800);
      return () => clearTimeout(t);
    }

    let cleanup: (() => void) | undefined;
    (async () => {
      const client = await getRealtimeClient();
      const sub = await subscribeToChannel(
        client, channel,
        (data: Record<string, unknown>) => {
          // Centrifugo payload is whatever the wizard pipeline pubs;
          // we parse `[stage] <name>` from messages or read a `stage` field.
          const stageName = (data.stage as string) || (data.type as string);
          if (typeof stageName === "string") {
            const idx = STAGE_ORDER.indexOf(stageName);
            if (idx >= 0) {
              setStage(stageName);
              setPercent(Math.round(((idx + 1) / STAGE_ORDER.length) * 100));
            }
            if (stageName === "done") {
              setTimeout(onComplete, 300);
            }
          }
        },
        { token },
      );
      cleanup = () => sub?.cleanup?.();
    })();
    return () => cleanup?.();
  }, [channel, token, onComplete]);

  return (
    <div className={styles.loadingContainer}>
      <div className={styles.loadingTitle}>{title}</div>
      <div className={styles.loadingBar}>
        <div className={styles.loadingBarFill} style={{ width: `${percent}%` }} />
      </div>
      <div className={styles.loadingStage}>{STAGE_LABEL[stage] || stage}</div>
    </div>
  );
};

export default Loading;
```

> **Note:** 如 `Loading.module.css` 缺少 `.loadingBarFill` / `.loadingStage`
> 等 class,在该 css 文件追加(色值参考 SkillManagementPage)。本步不强制要求
> 美化,只需进度可见。

- [ ] **Step 9.3: 验证 realtime.subscribeToChannel 签名**

```bash
grep -n "export function subscribeToChannel\|subscribeToChannel:" src/api/realtime.ts
```
若签名与本 Task 调用方式不符,修正 import 或调整 wrapper(可能需要支持
`token` option;若不支持,改成在 `getRealtimeClient` 前 set token state 上)。

- [ ] **Step 9.4: Dev test (端到端)**

从 `/creatorPlatform` 输入消息直到状态转 `draft_ready` → 跳到
`basicConfigurationAndCode` → 点"进行测试" → 看到进度条移动。可去后端日志看
unified_skill_pipeline 是否被入队。

- [ ] **Step 9.5: Commit**

```bash
git add src/pages/CreatorPlatform/Loading/Loading.tsx src/pages/CreatorPlatform/Loading/Loading.module.css
git commit -m "feat(creator-platform): Loading subscribes to centrifugo preview channel"
```

---

## Task 10: SkillReportPage.tsx — test-report + publish

**Files:**
- Modify: `frontend/src/pages/CreatorPlatform/SkillReportPage/SkillReportPage.tsx`

- [ ] **Step 10.1: 阅读现状**

现状(2026-05-20 拉取后):427 行,JSX 数据写死,**已引入 `StepBar`**:
```typescript
import StepBar from "@/pages/CreatorPlatform/components/StepBar/StepBar";
// …
<StepBar activeStep={3} />
```
本 Task 替换组件时**必须保留 StepBar import + 渲染**(在 main 上方 absolutely
positioned)。

- [ ] **Step 10.2: 改写组件**

替换原文件,关键改动(完整替换):
```typescript
import { useEffect, useRef, useState } from "react";
import { Input, Button, Tag, Select, Card, Typography, Progress, message as antdMessage } from "antd";
import {
  ArrowLeftOutlined, ExclamationCircleOutlined, TagOutlined, LineChartOutlined,
  FileWordOutlined, ThunderboltOutlined, BarChartOutlined, PlayCircleOutlined,
  UsergroupDeleteOutlined, CheckCircleOutlined, HistoryOutlined,
} from "@ant-design/icons";
import { useNavigate, useSearchParams } from "react-router-dom";
import StepBar from "@/pages/CreatorPlatform/components/StepBar/StepBar";
import styles from "./SkillReportPage.module.css";
import {
  getSession, getTestReport, publishSession,
  type SkillCreatorSession, type TestReport,
} from "@/api/skillCreator";

const { Title, Text } = Typography;
const MAX_TAGS = 8;

const SkillReportPage: React.FC = () => {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const sessionId = searchParams.get("session") || "";
  const [session, setSession] = useState<SkillCreatorSession | null>(null);
  const [report, setReport] = useState<TestReport | null>(null);
  const [isEditingName, setIsEditingName] = useState(false);
  const [isEditingPrice, setIsEditingPrice] = useState(false);
  const [skillName, setSkillName] = useState("");
  const [price, setPrice] = useState(0);
  const [visibility, setVisibility] = useState<"public" | "private">("private");
  const [tags, setTags] = useState<string[]>([]);
  const [newTag, setNewTag] = useState("");
  const [publishing, setPublishing] = useState(false);
  const nameInputRef = useRef<any>(null);
  const priceInputRef = useRef<any>(null);

  useEffect(() => {
    if (!sessionId) {
      antdMessage.error("缺少 session 参数");
      navigate("/creatorPlatform");
      return;
    }
    (async () => {
      try {
        const [s, r] = await Promise.all([
          getSession(sessionId), getTestReport(sessionId).catch(() => null),
        ]);
        setSession(s);
        setSkillName((s.draftMetadata.name as string) || "");
        setReport(r);
        // 读初始 tags(从 draft_metadata 或为空)
        const dt = (s.draftMetadata.tags as string[] | undefined) || [];
        setTags(dt);
      } catch (err) {
        antdMessage.error(`加载报告失败: ${(err as Error).message}`);
      }
    })();
  }, [sessionId, navigate]);

  useEffect(() => {
    if (isEditingName && nameInputRef.current) nameInputRef.current.focus();
    if (isEditingPrice && priceInputRef.current) priceInputRef.current.focus();
  }, [isEditingName, isEditingPrice]);

  const handleAddTag = () => {
    const t = newTag.trim();
    if (t && !tags.includes(t) && tags.length < MAX_TAGS) {
      setTags([...tags, t]); setNewTag("");
    }
  };

  const handleRemoveTag = (tag: string) => setTags(tags.filter((t) => t !== tag));

  const handleConfirmPublish = async () => {
    if (!session) return;
    setPublishing(true);
    try {
      await publishSession(session.id, {
        version: "v1",
        isPublic: visibility === "public",
        priceCredits: price,
        tags,
      });
      antdMessage.success("已上架");
      navigate("/skillManagementPage");
    } catch (err) {
      antdMessage.error(`上架失败: ${(err as Error).message}`);
    } finally {
      setPublishing(false);
    }
  };

  const passRate = (report?.passRate as number | undefined) ?? 0;

  // ⚠️ 简化:核心内容产物的代码块仅从 draft_skill_md_body 截取前 500 字符。
  // 完整代码预览功能本期不做(spec §10 Out-of-scope 未列,但显然超出 MVP)。
  const codePreview = session?.draftSkillMdBody.slice(0, 500) || "";

  return (
    <div className={styles.skillReportPage}>
      <header className={styles.pageHeader}>
        <div className={styles.headerLeft}>
          <Button type="text" icon={<ArrowLeftOutlined />} className={styles.backBtn}
                  onClick={() => navigate(`/basicConfigurationAndCode?session=${session?.id}`)}>
            返回工作台
          </Button>
          <Text className={styles.pageTitle}>Skill 详情评估报告</Text>
          <Tag color="blue" className={styles.reviewTag}>
            <HistoryOutlined style={{ margin: "0 5px" }} /> 待审核 (Under Review)
          </Tag>
        </div>
      </header>

      {/* StepBar — 新版引入,activeStep=3 表示当前在"详情评估"步 */}
      <StepBar activeStep={3} />

      <main className={styles.contentGrid}>
        {/* 基础信息 */}
        <Card className={`${styles.card} ${styles.cardBaseInfo}`}>
          <Title level={4} className={styles.cardTitle}>
            <ExclamationCircleOutlined className={styles.icon} />
            <span className={styles.iconFont}>1. 基础信息</span>
          </Title>
          <div className={styles.infoRow}>
            <div className={styles.infoItem}>
              <Text className={styles.label}>名称</Text>
              <div className={styles.editableField}>
                {isEditingName ? (
                  <Input ref={nameInputRef} value={skillName}
                         onChange={(e) => setSkillName(e.target.value)}
                         onBlur={() => setIsEditingName(false)}
                         onPressEnter={() => setIsEditingName(false)}
                         className={styles.nameInput} />
                ) : (
                  <div className={styles.editableBox} onClick={() => setIsEditingName(true)}>
                    <Text className={styles.value}>{skillName || "(未命名)"}</Text>
                  </div>
                )}
              </div>
            </div>
            <div className={styles.infoItem}>
              <Text className={styles.label}>版本号 & 状态</Text>
              <Text className={styles.value}>v1 / <span>待审核</span></Text>
            </div>
          </div>
        </Card>

        {/* 定价 */}
        <Card className={`${styles.card} ${styles.cardPricing}`}>
          <Title level={4} className={styles.cardTitle}>
            <TagOutlined style={{ color: "#F0B100" }} />
            <span className={styles.iconFont}>定价策略</span>
          </Title>
          <div className={styles.pricingContent}>
            <div className={styles.editablePrice}>
              {isEditingPrice ? (
                <Input ref={priceInputRef} type="number" min={0} value={price}
                       onChange={(e) => setPrice(Number(e.target.value) || 0)}
                       onBlur={() => setIsEditingPrice(false)}
                       onPressEnter={() => setIsEditingPrice(false)}
                       className={styles.priceInputDark} />
              ) : (
                <div className={styles.editableRight} onClick={() => setIsEditingPrice(true)}>
                  <Text className={styles.priceValue}>{price}</Text>
                </div>
              )}
              <Text className={styles.priceUnit}>积分 / 次调用</Text>
            </div>
          </div>
        </Card>

        {/* 权限 */}
        <Card className={`${styles.card} ${styles.cardPermission}`}>
          <Title level={4} className={styles.cardTitle}>
            <span style={{ color: "#C27AFF" }}>◉</span>
            <span className={styles.iconFont}> 权限控制</span>
          </Title>
          <div className={styles.permissionRow}>
            <Text className={styles.label}>创建者</Text>
            <div className={styles.value}>
              <UsergroupDeleteOutlined style={{ marginRight: 10 }} />当前用户
            </div>
          </div>
          <div className={styles.permissionRow}>
            <Text className={styles.label}>可见范围</Text>
            <Select value={visibility} onChange={(v) => setVisibility(v)}>
              <Select.Option value="public">公开</Select.Option>
              <Select.Option value="private">仅个人可见</Select.Option>
            </Select>
          </div>
        </Card>

        {/* 测试得分 */}
        <Card className={`${styles.card} ${styles.cardTest}`}>
          <Title level={4} className={styles.cardTitle}>
            <LineChartOutlined style={{ color: "#05DF72" }} />
            <span className={styles.iconFont}>3. 测试评估指标</span>
          </Title>
          <div style={{ textAlign: "center", marginBottom: 20 }}>
            <Progress type="circle" percent={Math.round(passRate * 100)} size={100}
                      strokeColor="#13c2c2" trailColor="rgba(19,194,194,0.2)" strokeWidth={8} />
            <div style={{ marginTop: 10, color: "#8c8c8c", fontSize: 12 }}>LLM 综合评估得分</div>
          </div>
        </Card>

        {/* 代码片段 + 标签 */}
        <Card className={`${styles.card} ${styles.cardCode}`}>
          <Title level={4} className={styles.cardTitle}>
            <FileWordOutlined />
            <span className={styles.iconFont}>2. 核心内容产物</span>
          </Title>
          <div className={styles.codePreviewSection}>
            <div className={styles.codeBlockWrapper}>
              <div className={styles.codeLabelTitle}>SKILL.md 预览</div>
              <div className={styles.codeBlock}>
                <pre className={styles.codeText}>{codePreview}</pre>
              </div>
            </div>
            <div className={styles.tagsSection}>
              <Text className={styles.sectionLabel}>分类标签 <span style={{ color: "#62748e", fontSize: 12 }}>最多 {MAX_TAGS} 个</span></Text>
              <div className={styles.tagGroup}>
                {tags.map((tag) => (
                  <Tag key={tag} color="cyan" closable onClose={() => handleRemoveTag(tag)} style={{ margin: 4 }}>
                    {tag}
                  </Tag>
                ))}
                {tags.length < MAX_TAGS && (
                  <Input className={styles.tagInputContinuous} placeholder="+ 输入后回车"
                         value={newTag} onChange={(e) => setNewTag(e.target.value)}
                         onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); handleAddTag(); }}}
                         onBlur={handleAddTag} style={{ width: "auto", maxWidth: 110, margin: 4 }} />
                )}
              </div>
            </div>
          </div>
        </Card>
      </main>

      <div style={{ textAlign: "center", padding: "5px 0" }}>
        <Button type="primary" className={styles.publishBtn}
                loading={publishing} onClick={handleConfirmPublish}>
          立刻上架skill
        </Button>
      </div>
    </div>
  );
};

export default SkillReportPage;
```

> **Note:** spec 报告里的"优化建议历史 / 市场运营数据" 2 张卡本期保留原 JSX 但
> 走静态(0 值)展示 —— 真实数据要等波 2 dashboard。本步骤删除了那部分为简化篇幅,
> 实施时若要保留视觉,把那两个 Card 复制回组件末尾、数据写死即可。

- [ ] **Step 10.3: Dev test**

完整跑通 Task 7-10 链路,在 SkillReportPage 改名/价格/标签后点"立刻上架",
应该跳到 `/skillManagementPage` 且后端 SkillRelease 已写入。

- [ ] **Step 10.4: Commit**

```bash
git add src/pages/CreatorPlatform/SkillReportPage/SkillReportPage.tsx
git commit -m "feat(creator-platform): wire SkillReportPage to test-report + publish API"
```

---

## Task 11: SkillManagementPage.tsx — `/skills/?mine=true` 列表

**Files:**
- Modify: `frontend/src/pages/CreatorPlatform/SkillManagementPage/SkillManagementPage.tsx`

> **Note:** 波 1 dashboard 卡用 "--" placeholder,只接入 skill 列表。波 2 再接
> dashboard + metrics。

- [ ] **Step 11.1: 改写 fetchData 用真接口**

> **2026-05-20 备注**:现状 SkillManagementPage 已加 "创建新 Skill" 按钮跳转
> `navigate("/CreatorPlatform")`(注意大写 C — App.tsx 注册路径是小写
> `/creatorPlatform`,React Router v6 默认大小写不敏感所以能跑;**实施时改成
> 小写以保持一致**,顺手修 bug)。

把 `SkillManagementPage.tsx` 的 `fetchData` (line 55-117)整段替换:
```typescript
import { listSkills } from "@/api/skill"; // 或 src/api/skills.ts(看现有 catalog API 模块名)

// In component:
const fetchData = async () => {
    setLoading(true);
    try {
      // skills 列表 - 真接口
      const list = await listSkills({ mine: true });
      const items: SkillItem[] = list.map((sk, idx) => ({
        key: String(sk.id),
        name: sk.name,
        version: `${sk.name} · ${sk.version}`,
        // 本期还没 metrics,先全部当 promotion
        status: "promotion",
        callCount: 0,
        successRate: 0,
        income: 0,
        isNew: idx === 0,
      }));
      setSkills(items);
      // dashboard 卡先全 0 - 等波 2
      setStats({
        totalCalls: 0, totalCallsTrend: "",
        onlineSkills: list.length, promotionCount: list.length,
        totalUsers: 0, totalUsersTrend: "",
        totalIncome: 0, pendingIncome: 0,
      });
    } catch (error) {
      antdMessage.error(`加载失败: ${(error as Error).message}`);
    } finally {
      setLoading(false);
    }
  };
```

- [ ] **Step 11.2: 在 src/api/skill.ts 加 listSkills(mine 支持)**

如果 `src/api/skill.ts` 或 `skills.ts` 不存在 listSkills 函数,新加。先 grep:
```bash
grep -rn "GET.*skills\|listSkills\|getSkills\|fetchSkills" src/api/ 2>/dev/null
```
- 若已有 listSkills 等函数:扩展参数支持 `?mine=true`
- 若没有:create `src/api/skill.ts`:
```typescript
import apiClient from './client';
import { keysToCamelCase, buildQueryString } from './utils';

export interface SkillCatalogItem {
  id: number;
  name: string;
  version: string;
  tier: string;
  isPublic: boolean;
  priceCredits: number;
  tags: string[];
  hivecoreType: string;
  description_short?: string;
}

export async function listSkills(filters?: { mine?: boolean; search?: string })
  : Promise<SkillCatalogItem[]> {
  const qs = filters ? buildQueryString(filters as Record<string, unknown>) : '';
  const resp = await apiClient.get(`/skills/${qs}`);
  const results = resp.data.results || resp.data;
  return keysToCamelCase<SkillCatalogItem[]>(results);
}
```

- [ ] **Step 11.3: 后端实现 `?mine=true` filter**

> **Note:** 本 query parameter 在 spec §4.2 列为波 2 工作量。但 SkillManagementPage
> 波 1 也要列我的 skill,所以这 1 个 query 提到波 1 做(只支持 `mine=true`,
> `with_metrics` 留到波 2)。

Edit `backend/api/views_skills.py`, 在 `SkillCatalogViewSet.get_queryset` 后面
(line 84 附近)加:
```python
        # 波 1: ?mine=true 限定自己 tenant 创建的 skill
        if self.request.query_params.get('mine', '').lower() == 'true':
            tenant = resolve_tenant(self.request)
            if tenant is not None:
                qs = qs.filter(created_by_tenant=tenant)
            else:
                qs = qs.none()
        return qs
```
(注意:这里需要确保 `qs = qs.filter(...)` 链不被覆盖;读现有代码确认拼接位置。)

加测试 `backend/tests/api/test_skill_catalog_mine_filter.py`:
```python
import pytest
from rest_framework.test import APIClient
from django.contrib.auth import get_user_model
from execution.models import SkillRelease
from tenants.models import Tenant, TenantUser

User = get_user_model()


@pytest.mark.django_db
def test_mine_true_filters_to_own_tenant():
    tenant_a = Tenant.objects.create(name='A')
    user_a = User.objects.create_user(username='ua', password='x')
    TenantUser.objects.create(tenant=tenant_a, user=user_a)
    tenant_b = Tenant.objects.create(name='B')

    SkillRelease.objects.create(
        name='mine-1', version='v1', oss_key='skills/m1/v1.tar.gz',
        hivecore_type='knowledge', is_current=True, is_public=True,
        tier=SkillRelease.Tier.BETA, created_by_tenant=tenant_a,
    )
    SkillRelease.objects.create(
        name='not-mine', version='v1', oss_key='skills/nm/v1.tar.gz',
        hivecore_type='knowledge', is_current=True, is_public=True,
        tier=SkillRelease.Tier.BETA, created_by_tenant=tenant_b,
    )
    client = APIClient(); client.force_authenticate(user=user_a)
    resp = client.get('/api/v1/skills/?mine=true')
    assert resp.status_code == 200
    names = [x['name'] for x in (resp.data.get('results') or resp.data)]
    assert 'mine-1' in names
    assert 'not-mine' not in names
```
Run + verify pass before proceeding.

- [ ] **Step 11.4: Dev test**

跑完 Task 7-10 上架一个 skill 后,刷新 `/skillManagementPage`,应该看到刚发的 skill。

- [ ] **Step 11.5: Commit**

```bash
# backend
git add api/views_skills.py tests/api/test_skill_catalog_mine_filter.py
git commit -m "feat(skill-catalog): support ?mine=true filter"

# frontend
git add src/pages/CreatorPlatform/SkillManagementPage/SkillManagementPage.tsx src/api/skill.ts
git commit -m "feat(skill-management): wire SkillManagementPage to /skills/?mine=true"
```

---

# Phase F — Staging E2E probe

## Task 12: `tests/staging/probe_creator_platform.py`

**Files:**
- Create: `backend/tests/staging/__init__.py`
- Create: `backend/tests/staging/probe_creator_platform.py`

- [ ] **Step 12.1: 部署波 1 backend 到 staging**

```bash
bash /Users/prayer/yiju/yisui-staging/backend/../yiju/backend/scripts/staging-services.sh deploy
```
等待 deploy 完成,确认 service status 全绿。

- [ ] **Step 12.2: 部署波 1 frontend 到 staging**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
npm run build
aliyun oss sync dist/ oss://test-hives/ \
  --endpoint oss-cn-hangzhou.aliyuncs.com --exclude "*.map" --force
aliyun cdn RefreshObjectCaches \
  --ObjectPath 'https://bittest.yisuitec.com/' --ObjectType Directory
```

- [ ] **Step 12.3: 写 probe 脚本**

Create `backend/tests/staging/__init__.py` (empty).
Create `backend/tests/staging/probe_creator_platform.py`:
```python
"""Staging E2E probe — creator platform end-to-end.

Manual probe (not in CI). Requires:
  --token=<...>  staging session token for user 15312909181

Usage:
    pytest tests/staging/probe_creator_platform.py \\
        -v --staging-token=<...> --staging-base=https://testapi.yisuitec.com

Flow:
    1. POST /skill-creator/sessions/
    2. POST /sessions/<id>/turn/ (3 turns to drive status -> draft_ready)
    3. POST /materials/presigned-upload/ + PUT OSS + confirm-upload
    4. POST /sessions/<id>/preview/  (returns centrifugo channel)
    5. Poll GET /sessions/<id>/preview/ until status == 'done'
    6. POST /sessions/<id>/publish/  with new fields
    7. GET /skills/?mine=true — assert new skill appears
"""
import os
import time
import uuid

import pytest
import requests


def pytest_addoption(parser):
    parser.addoption('--staging-token', action='store', default=os.environ.get('STAGING_TOKEN'))
    parser.addoption('--staging-base', action='store', default='https://testapi.yisuitec.com')


@pytest.fixture
def base_url(pytestconfig):
    return pytestconfig.getoption('--staging-base').rstrip('/')


@pytest.fixture
def headers(pytestconfig):
    token = pytestconfig.getoption('--staging-token')
    if not token:
        pytest.skip('--staging-token required for staging probes')
    return {'Authorization': f'Bearer {token}'}


def test_probe_creator_platform_end_to_end(base_url, headers):
    # 1. Create session
    r = requests.post(f'{base_url}/api/v1/skill-creator/sessions/',
                      json={}, headers=headers)
    assert r.status_code in (200, 201), r.text
    session_id = r.json()['id']
    print(f'created session {session_id}')

    # 2. Drive a few turns
    for msg in [
        '我想做一个清洗 CSV 数据的 skill',
        '主要场景是把脏数据清成标准 schema',
        '用 Python 写,目标是数据分析师',
    ]:
        r = requests.post(
            f'{base_url}/api/v1/skill-creator/sessions/{session_id}/turn/',
            json={'message': msg}, headers=headers,
        )
        assert r.status_code == 200, r.text
        print(f'turn -> status={r.json()["status"]}, action={r.json()["assistant_action"]}')

    # 3. Upload a tiny material
    presigned = requests.post(
        f'{base_url}/api/v1/skill-creator/sessions/{session_id}/materials/presigned-upload/',
        json={'filename': 'sample.py', 'size_bytes': 9,
              'mime_type': 'text/x-python'},
        headers=headers,
    )
    assert presigned.status_code == 200, presigned.text
    info = presigned.json()
    put_resp = requests.put(info['upload_url'], data=b'print(1)\n')
    assert put_resp.status_code in (200, 204), put_resp.text
    confirm = requests.post(
        f'{base_url}/api/v1/skill-creator/sessions/{session_id}/materials/confirm-upload/',
        json={'filename': 'sample.py', 'oss_key': info['oss_key'],
              'size_bytes': 9, 'mime_type': 'text/x-python'},
        headers=headers,
    )
    assert confirm.status_code == 200, confirm.text

    # 4. Trigger preview
    prev = requests.post(
        f'{base_url}/api/v1/skill-creator/sessions/{session_id}/preview/',
        json={'mode': 'create'}, headers=headers,
    )
    assert prev.status_code == 202, prev.text
    print(f'preview enqueued; channel={prev.json()["centrifugo_channel"]}')

    # 5. Poll preview status (timeout 10 min)
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        st = requests.get(
            f'{base_url}/api/v1/skill-creator/sessions/{session_id}/preview/',
            headers=headers,
        )
        assert st.status_code == 200
        stage = st.json().get('status', 'pending')
        print(f'  preview stage: {stage}')
        if stage == 'done':
            break
        time.sleep(15)
    else:
        pytest.fail('preview did not finish in 10min')

    # 6. Publish
    pub = requests.post(
        f'{base_url}/api/v1/skill-creator/sessions/{session_id}/publish/',
        json={
            'version': f'v1-probe-{uuid.uuid4().hex[:6]}',
            'is_public': False, 'price_credits': 150,
            'tags': ['probe', 'data-cleaning'],
        },
        headers=headers,
    )
    assert pub.status_code == 201, pub.text
    skill_id = pub.json()['skill_release_id']
    print(f'published skill_release_id={skill_id}')

    # 7. Verify in /skills/?mine=true
    catalog = requests.get(f'{base_url}/api/v1/skills/?mine=true', headers=headers)
    assert catalog.status_code == 200
    names = [x['name'] for x in (catalog.json().get('results') or catalog.json())]
    assert pub.json()['name'] in names, names
    print('OK: new skill visible in /skills/?mine=true')
```

- [ ] **Step 12.4: Run staging probe**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
STAGING_TOKEN=<actual-token> pytest tests/staging/probe_creator_platform.py -v -s
```
Expected: probe PASS (~3-10 min total, mostly waiting on preview pipeline).

- [ ] **Step 12.5: Commit + report**

```bash
git add tests/staging/__init__.py tests/staging/probe_creator_platform.py
git commit -m "test(staging): creator platform end-to-end probe"
```

Report back to the user:
- probe 全绿
- staging URL `https://bittest.yisuitec.com/creatorPlatform` 手动验证
- 截图或文字描述跑通的 skill 名称 / id

---

# 收尾 / 验收

- [ ] 12 个 task 全 PASS
- [ ] `pytest tests/` 全绿(波 1 范围)
- [ ] `npx tsc --noEmit` 0 errors
- [ ] `npm run lint` 0 errors on touched files
- [ ] staging probe 跑过
- [ ] 用户在 `bittest.yisuitec.com` 手测一遍 5 个页面
- [ ] **不**自动 promote `beta` → `aliyun/main`(等用户显式签字)

---

# 风险 / 已知未做

1. **Loading.module.css 样式**:Task 9 改成进度条样式,如果原有样式缺 class
   需要补,本 plan 未给出 CSS;实施时按视觉一致原则补即可
2. **CreatorPlatform 多 session 切换**:本期 sessionStorage 只存最后一个 id;
   多 session UI 留波 2
3. **SkillReportPage 优化建议 / 市场运营数据**:Task 10 简化时删了 2 张 Card,
   实施可选保留(数据写死) — spec §10 已列入 out-of-scope
4. **realtime.subscribeToChannel `token` 参数**:Task 9.3 需要核对 wrapper
   签名,如不支持 token 注入需要小幅扩展 `realtime.ts`
5. **`/skills/?mine=true` 已被提到波 1**:原 spec §4.2 列为波 2 工作,但
   SkillManagementPage 波 1 需要,所以提前;波 2 仍负责 `with_metrics=true` 注入

---

# 执行约定

- 每个 Task 完成后 push 一次到 `origin/beta`(staging deploy 自动接管前端不会动)
- Backend 修改要走 `bash /Users/prayer/yiju/backend/scripts/staging-services.sh deploy`
  应用到 staging
- 任何阻塞或不确定 — 停下来问用户,不要自行扩张范围
- 严禁:`git push --force`、merge to aliyun/main、运行生产服务器命令
