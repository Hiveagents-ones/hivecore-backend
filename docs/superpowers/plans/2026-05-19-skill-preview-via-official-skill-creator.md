# Skill Preview & Evaluation via Official skill-creator — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 替换后端自写的 SkillsCreator + diff-eval 流水线为复用 Anthropic 官方 skill-creator skill 的 Claude Code agent 流程，让 wizard 创作者和 catalog 浏览者都能看到 skill 的真实运行效果（with-skill outputs + benchmark + eval-viewer HTML）。

**Architecture:** 新独立 systemd service 跑独立 Docker 镜像（含 Claude Code + 官方 skill-creator skill + Playwright + LibreOffice + pandoc + matplotlib），Celery 路由到 `preview-build` queue。一个 `unified_skill_pipeline` task 支持 mode=create（wizard 从材料创建）和 mode=evaluate（ECI auto-create 后评估），通过 SSE + DB 双写推送进度。Artifact 存独立 `hive-preview-cache` bucket，URL 24h 签名按需重生。

**Tech Stack:** Python 3.12 + Django + Celery + asyncio + Claude Code CLI + Anthropic 官方 skill-creator skill + Playwright + LibreOffice (headless) + pandoc + matplotlib + Centrifugo (SSE) + Aliyun OSS。

---

## Spec Reference

Spec: `docs/superpowers/specs/2026-05-19-skill-preview-via-official-skill-creator-design.md`

## Phase Roadmap

| Phase | Goal | Tasks |
|---|---|---|
| A | DB schema 新增字段（不动旧） | 1-3 |
| B | 镜像 + worker service | 4-7 |
| C | Celery pipeline 核心 | 8-13 |
| D | API endpoints | 14-17 |
| E | ECI orchestrator 接入 | 18 |
| F | Staging E2E 验证 | 19-20 |
| G | 删除自创代码 | 21-23 |

---

## Phase A — DB schema 新增字段

### Task 1: SkillRelease 加新字段 + migration

**Files:**
- Modify: `backend/execution/models.py:1208` (SkillRelease class)
- Create: `backend/execution/migrations/00XX_skillrelease_preview_html.py` (let Django auto-generate)
- Test: `backend/tests/execution/test_skillrelease_preview_fields.py`

- [ ] **Step 1: Write the failing test**

Create `backend/tests/execution/test_skillrelease_preview_fields.py`:

```python
"""SkillRelease 新增 preview_html_url / preview_oss_key /
preview_signed_until / benchmark 字段单测 (Phase A Task 1)."""
import pytest
from datetime import datetime, timezone, timedelta


@pytest.mark.django_db
def test_skillrelease_has_preview_html_url_default_empty():
    from execution.models import SkillRelease
    rel = SkillRelease.objects.create(
        name='test-preview-fields',
        version='2026-05-19-001',
        hivecore_type='knowledge',
        hivecore_tier='workshop',
    )
    assert rel.preview_html_url == ''
    assert rel.preview_oss_key == ''
    assert rel.preview_signed_until is None
    assert rel.benchmark == {}


@pytest.mark.django_db
def test_skillrelease_preview_html_url_persists():
    from execution.models import SkillRelease
    rel = SkillRelease.objects.create(
        name='test-preview-persist',
        version='2026-05-19-002',
        hivecore_type='knowledge',
        hivecore_tier='workshop',
        preview_html_url='https://test-hives-preview-cache.oss-cn-hangzhou.aliyuncs.com/preview.html?Signature=xxx',
        preview_oss_key='tenant-1/skill-foo/review-abc.html',
        preview_signed_until=datetime(2026, 5, 20, tzinfo=timezone.utc),
        benchmark={'pass_rate': 0.85, 'total_evals': 3},
    )
    rel.refresh_from_db()
    assert rel.preview_html_url.startswith('https://')
    assert rel.preview_oss_key == 'tenant-1/skill-foo/review-abc.html'
    assert rel.preview_signed_until == datetime(2026, 5, 20, tzinfo=timezone.utc)
    assert rel.benchmark['pass_rate'] == 0.85
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd backend && pytest tests/execution/test_skillrelease_preview_fields.py -v
```

Expected: FAIL with `AttributeError: 'SkillRelease' object has no attribute 'preview_html_url'`

- [ ] **Step 3: Add fields to SkillRelease model**

In `backend/execution/models.py`, locate `class SkillRelease(models.Model):` and add (after existing `preview_md` field):

```python
    # P-G.5 Stage 3 — official skill-creator pipeline outputs
    preview_html_url = models.TextField(
        blank=True, default='',
        help_text='Signed OSS URL to the eval-viewer HTML; '
                  'refreshed on read via serializer when '
                  'preview_signed_until < now.',
    )
    preview_oss_key = models.CharField(
        max_length=512, blank=True, default='',
        help_text='OSS key under hive-preview-cache bucket for the '
                  'eval-viewer HTML. Used to re-sign URL on demand.',
    )
    preview_signed_until = models.DateTimeField(
        null=True, blank=True,
        help_text='When the current preview_html_url signature expires.',
    )
    benchmark = models.JSONField(
        default=dict, blank=True,
        help_text='benchmark.json content from skill-creator: '
                  'pass_rate, per-eval metrics, time/tokens.',
    )
```

- [ ] **Step 4: Generate migration**

```bash
cd backend && python manage.py makemigrations execution
```

Expected: `Migrations for 'execution': 00XX_skillrelease_preview_html.py - Add field benchmark to skillrelease + 3 more`

- [ ] **Step 5: Run test to verify it passes**

```bash
cd backend && pytest tests/execution/test_skillrelease_preview_fields.py -v
```

Expected: 2 passed.

- [ ] **Step 6: Commit**

```bash
git add backend/execution/models.py backend/execution/migrations/00XX_skillrelease_preview_html.py backend/tests/execution/test_skillrelease_preview_fields.py
git commit -m "feat(skill-release): add preview_html_url + benchmark fields"
```

---

### Task 2: SkillCreatorSession 加新字段 + migration

**Files:**
- Modify: `backend/execution/models.py` (SkillCreatorSession class)
- Create: `backend/execution/migrations/00YY_skillcreator_session_preview.py` (auto-generated)
- Test: `backend/tests/execution/test_skillcreator_session_preview_fields.py`

- [ ] **Step 1: Write the failing test**

Create `backend/tests/execution/test_skillcreator_session_preview_fields.py`:

```python
"""SkillCreatorSession 新增 preview_html_url / benchmark / eval_log /
workspace_oss_prefix 字段单测 (Phase A Task 2)."""
import pytest


@pytest.mark.django_db
def test_session_has_new_fields_defaults():
    from execution.models import SkillCreatorSession
    from api.models import Tenant
    from django.contrib.auth import get_user_model
    User = get_user_model()
    user = User.objects.create(username='test-task2', password='x')
    tenant = Tenant.objects.create(name='t-task2')
    sess = SkillCreatorSession.objects.create(
        user=user, tenant=tenant,
    )
    assert sess.preview_html_url == ''
    assert sess.benchmark == {}
    assert sess.eval_log == []
    assert sess.workspace_oss_prefix == ''


@pytest.mark.django_db
def test_session_eval_log_appends():
    from execution.models import SkillCreatorSession
    from api.models import Tenant
    from django.contrib.auth import get_user_model
    User = get_user_model()
    user = User.objects.create(username='test-task2b', password='x')
    tenant = Tenant.objects.create(name='t-task2b')
    sess = SkillCreatorSession.objects.create(
        user=user, tenant=tenant,
        eval_log=[{'stage': 'drafting_evals', 'ts': '2026-05-19T10:00:00Z'}],
    )
    sess.eval_log.append({'stage': 'done', 'ts': '2026-05-19T10:05:00Z'})
    sess.save(update_fields=['eval_log'])
    sess.refresh_from_db()
    assert len(sess.eval_log) == 2
    assert sess.eval_log[1]['stage'] == 'done'
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd backend && pytest tests/execution/test_skillcreator_session_preview_fields.py -v
```

Expected: FAIL with `AttributeError: 'SkillCreatorSession' object has no attribute 'preview_html_url'`

- [ ] **Step 3: Add fields to SkillCreatorSession**

In `backend/execution/models.py`, locate `class SkillCreatorSession(models.Model):` and add (after existing `test_run_summary` field):

```python
    # P-G.5 Stage 3 — official skill-creator pipeline outputs
    preview_html_url = models.TextField(
        blank=True, default='',
        help_text='Signed OSS URL to the eval-viewer HTML for this session.',
    )
    benchmark = models.JSONField(
        default=dict, blank=True,
        help_text='benchmark.json content from skill-creator run.',
    )
    eval_log = models.JSONField(
        default=list, blank=True,
        help_text='SSE events history for audit + page-refresh recovery.',
    )
    workspace_oss_prefix = models.CharField(
        max_length=256, blank=True, default='',
        help_text='OSS prefix under hive-preview-cache for this session '
                  '(e.g., tenant-1/skill-foo/sessions/abc/).',
    )
```

- [ ] **Step 4: Generate migration**

```bash
cd backend && python manage.py makemigrations execution
```

Expected: `Migrations for 'execution': 00YY_..._add_preview_fields_to_skillcreatorsession`

- [ ] **Step 5: Run test to verify it passes**

```bash
cd backend && pytest tests/execution/test_skillcreator_session_preview_fields.py -v
```

Expected: 2 passed.

- [ ] **Step 6: Commit**

```bash
git add backend/execution/models.py backend/execution/migrations/00YY_*.py backend/tests/execution/test_skillcreator_session_preview_fields.py
git commit -m "feat(skill-creator-session): add preview/benchmark/eval_log fields"
```

---

### Task 3: Apply migrations to staging

**Files:**
- (no file changes; deployment step)

- [ ] **Step 1: Push commits to staging**

```bash
cd backend && git push origin beta
```

- [ ] **Step 2: Pull on staging and apply migrations**

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && sudo git pull origin beta && sudo -u www-data /opt/miniconda3/envs/venv-uv/bin/python manage.py migrate execution"
```

Expected:
```
Applying execution.00XX_skillrelease_preview_html... OK
Applying execution.00YY_skillcreator_session_preview... OK
```

- [ ] **Step 3: Verify schema applied**

```bash
ssh aliyun-staging "sudo -u www-data /opt/miniconda3/envs/venv-uv/bin/python -c \"
import django, os
os.environ.setdefault('DJANGO_SETTINGS_MODULE','backend.settings')
django.setup()
from execution.models import SkillRelease, SkillCreatorSession
print('SR fields:', [f.name for f in SkillRelease._meta.fields if 'preview' in f.name or f.name=='benchmark'])
print('SCS fields:', [f.name for f in SkillCreatorSession._meta.fields if 'preview' in f.name or f.name in ('benchmark','eval_log','workspace_oss_prefix')])
\""
```

Expected stdout contains:
```
SR fields: ['preview_md', 'preview_html_url', 'preview_oss_key', 'preview_signed_until']
SCS fields: ['preview_html_url', 'benchmark', 'eval_log', 'workspace_oss_prefix']
```

- [ ] **Step 4: Commit nothing (deployment step), continue**

---

## Phase B — 镜像 + worker service

### Task 4: 创建 preview-builder Dockerfile (基础层)

**Files:**
- Create: `backend/deploy/preview-builder/Dockerfile`
- Create: `backend/deploy/preview-builder/entrypoint.sh`

- [ ] **Step 1: Write Dockerfile (base + system deps)**

Create `backend/deploy/preview-builder/Dockerfile`:

```dockerfile
# preview-builder worker image
# 装 Claude Code + 官方 skill-creator + 全套 render 工具
# 镜像 ~1.5GB,一次性装好不走 runtime install

FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DEBIAN_FRONTEND=noninteractive \
    NODE_VERSION=20

# System deps: pandoc + LibreOffice headless + chromium + fonts
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates git jq sqlite3 \
    pandoc \
    libreoffice-core libreoffice-writer libreoffice-calc \
    chromium fonts-noto-cjk fonts-noto-color-emoji \
    build-essential libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# Node 20 (for Vite / npm if subagent needs)
RUN curl -fsSL https://deb.nodesource.com/setup_${NODE_VERSION}.x | bash - \
    && apt-get install -y nodejs \
    && npm install -g pnpm

# Python deps: Playwright + matplotlib + image libs + celery + django
WORKDIR /opt/hivecore-backend
COPY ../../pyproject.toml ./
RUN pip install --no-cache-dir \
    "celery[redis]>=5.3" "django>=5.0" "psycopg2-binary" \
    "anthropic>=0.30" "playwright>=1.40" \
    "matplotlib>=3.8" "numpy>=1.26" "Pillow>=10" \
    "oss2>=2.18" "httpx>=0.25" "redis>=5"

RUN playwright install chromium

# Claude Code CLI — official npm package
RUN npm install -g @anthropic-ai/claude-code

# 官方 skill-creator skill 复制到容器
# 这个目录由 backend repo deploy/preview-builder/skill-creator/ 提供
# (Task 5 把 ~/.claude/plugins/marketplaces/.../skill-creator 复制进去)
COPY deploy/preview-builder/skill-creator /opt/skills/skill-creator

# Entry point
COPY deploy/preview-builder/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
ENTRYPOINT ["/entrypoint.sh"]
```

- [ ] **Step 2: Write entrypoint script**

Create `backend/deploy/preview-builder/entrypoint.sh`:

```bash
#!/bin/bash
set -euo pipefail

# Copy backend source mounted at /opt/hivecore-backend
# Expected env vars: DATABASE_URL, REDIS_URL, SKILLS_CREATOR_LLM_*
cd /opt/hivecore-backend

# Start Celery worker on preview-build queue
exec celery -A backend worker \
    --queues=preview-build \
    --concurrency=2 \
    --loglevel=info \
    --time-limit=900 \
    --soft-time-limit=850 \
    --pool=threads
```

Notes for engineer:
- `--pool=threads` because Claude Code subprocess is blocking IO; thread pool gives us concurrency without process overhead.
- Concurrency 2 = max 2 concurrent preview builds per worker pod; tune based on CPU.

- [ ] **Step 3: Smoke build the Dockerfile locally**

```bash
cd backend && docker build -f deploy/preview-builder/Dockerfile -t hivecore-preview-builder:dev .
```

Expected: Successfully tagged hivecore-preview-builder:dev

Note: First build will be slow (~10-15 min). If you don't have Docker locally, defer this verification to Task 7 staging deploy.

- [ ] **Step 4: Commit**

```bash
git add backend/deploy/preview-builder/Dockerfile backend/deploy/preview-builder/entrypoint.sh
git commit -m "feat(preview-builder): add Dockerfile and entrypoint"
```

---

### Task 5: 把官方 skill-creator skill 复制进 repo

**Files:**
- Create: `backend/deploy/preview-builder/skill-creator/` (整个目录从 marketplace 复制)

- [ ] **Step 1: Locate the source**

```bash
ls /Users/prayer/.claude/plugins/marketplaces/claude-plugins-official/plugins/skill-creator/skills/skill-creator/
```

Expected listing includes: SKILL.md, scripts/, eval-viewer/, agents/, references/

- [ ] **Step 2: Copy whole skill into repo**

```bash
mkdir -p backend/deploy/preview-builder/skill-creator
cp -r /Users/prayer/.claude/plugins/marketplaces/claude-plugins-official/plugins/skill-creator/skills/skill-creator/* backend/deploy/preview-builder/skill-creator/
```

- [ ] **Step 3: Verify copy**

```bash
find backend/deploy/preview-builder/skill-creator -type f | head -20
```

Expected: contains SKILL.md, scripts/aggregate_benchmark.py, eval-viewer/generate_review.py, agents/grader.md, references/schemas.md

- [ ] **Step 4: Sanity check — SKILL.md frontmatter intact**

```bash
head -5 backend/deploy/preview-builder/skill-creator/SKILL.md
```

Expected:
```
---
name: skill-creator
description: Create new skills, modify and improve existing skills...
```

- [ ] **Step 5: Commit**

```bash
git add backend/deploy/preview-builder/skill-creator/
git commit -m "vendor(skill-creator): copy Anthropic official skill-creator skill v1.0"
```

---

### Task 6: 创建 systemd service unit

**Files:**
- Create: `backend/deploy/celery-preview-build.service`
- Create: `backend/deploy/celery-preview-build-staging.service`

- [ ] **Step 1: Write production unit**

Create `backend/deploy/celery-preview-build.service`:

```ini
[Unit]
Description=HiveCore Celery Preview Build Worker
After=network.target redis.service

[Service]
Type=simple
User=www-data
Group=www-data
WorkingDirectory=/opt/hivecore-backend
EnvironmentFile=/opt/hivecore-backend/.env
ExecStart=/opt/miniconda3/envs/venv-uv/bin/celery -A backend worker \
    --queues=preview-build \
    --concurrency=2 \
    --loglevel=info \
    --time-limit=900 \
    --soft-time-limit=850 \
    --pool=threads
Restart=on-failure
RestartSec=10

# Resource limits — preview build is RAM-heavy (Playwright + LibreOffice)
MemoryMax=4G
TasksMax=200

[Install]
WantedBy=multi-user.target
```

- [ ] **Step 2: Write staging unit (similar, env file may differ)**

Create `backend/deploy/celery-preview-build-staging.service`:

```ini
[Unit]
Description=HiveCore Staging Celery Preview Build Worker
After=network.target redis.service

[Service]
Type=simple
User=www-data
Group=www-data
WorkingDirectory=/opt/hivecore-backend
EnvironmentFile=/opt/hivecore-backend/.env
ExecStart=/opt/miniconda3/envs/venv-uv/bin/celery -A backend worker \
    --queues=preview-build \
    --concurrency=1 \
    --loglevel=info \
    --time-limit=900 \
    --soft-time-limit=850 \
    --pool=threads
Restart=on-failure
RestartSec=10
MemoryMax=2G
TasksMax=100

[Install]
WantedBy=multi-user.target
```

Note: staging uses concurrency=1, MemoryMax=2G — single ECS instance, leave headroom.

- [ ] **Step 3: Commit**

```bash
git add backend/deploy/celery-preview-build.service backend/deploy/celery-preview-build-staging.service
git commit -m "feat(deploy): systemd unit for celery preview-build queue"
```

---

### Task 7: 把 preview-builder 镜像/服务推到 staging

**Files:**
- (deployment only)

- [ ] **Step 1: Verify staging ECS can build the image**

```bash
ssh aliyun-staging "docker --version && cat /etc/os-release | head -3"
```

Expected: Docker version 24+ or Podman; OS Ubuntu/Debian.

If staging has no Docker, skip image route and **install Claude Code + skill-creator into the existing celery env directly** — much simpler for staging. Document below.

- [ ] **Step 2 (no Docker on staging): Install Claude Code + deps into existing env**

```bash
ssh aliyun-staging "sudo npm install -g @anthropic-ai/claude-code && claude-code --version"
```

Expected: `claude-code v1.X.X`

```bash
ssh aliyun-staging "sudo apt-get install -y pandoc libreoffice-core chromium fonts-noto-cjk"
```

Expected: install completes; verify with `which pandoc libreoffice chromium`.

```bash
ssh aliyun-staging "sudo -u www-data /opt/miniconda3/envs/venv-uv/bin/pip install 'playwright>=1.40' 'matplotlib>=3.8' 'Pillow>=10'"
ssh aliyun-staging "sudo -u www-data /opt/miniconda3/envs/venv-uv/bin/playwright install chromium"
```

- [ ] **Step 3: Deploy skill-creator skill files to staging**

```bash
scp -r backend/deploy/preview-builder/skill-creator aliyun-staging:/tmp/skill-creator
ssh aliyun-staging "sudo mv /tmp/skill-creator /opt/skills/skill-creator && sudo chown -R www-data:www-data /opt/skills/skill-creator"
```

Verify:
```bash
ssh aliyun-staging "ls /opt/skills/skill-creator/SKILL.md && head -3 /opt/skills/skill-creator/SKILL.md"
```

Expected: file exists, frontmatter shows `name: skill-creator`.

- [ ] **Step 4: Install systemd unit on staging**

```bash
scp backend/deploy/celery-preview-build-staging.service aliyun-staging:/tmp/hivecore-celery-preview-build.service
ssh aliyun-staging "sudo mv /tmp/hivecore-celery-preview-build.service /etc/systemd/system/hivecore-celery-preview-build.service && sudo systemctl daemon-reload"
```

Note: **do NOT start the service yet** — the `preview-build` queue handler doesn't exist (Task 8+). Starting now would just idle a worker.

- [ ] **Step 5: Commit nothing (deployment step), continue**

---

## Phase C — Celery pipeline 核心

### Task 8: 创建 preview_builder 包骨架 + workspace 管理

**Files:**
- Create: `backend/orchestration/preview_builder/__init__.py`
- Create: `backend/orchestration/preview_builder/workspace.py`
- Test: `backend/tests/orchestration/preview_builder/test_workspace.py`

- [ ] **Step 1: Write failing test**

Create `backend/tests/orchestration/preview_builder/__init__.py` (empty file).

Create `backend/tests/orchestration/preview_builder/test_workspace.py`:

```python
"""Workspace lifecycle tests (Phase C Task 8)."""
import os
import shutil
import pytest


def test_create_workspace_returns_unique_path(tmp_path):
    from orchestration.preview_builder.workspace import create_workspace

    p1 = create_workspace(parent=str(tmp_path))
    p2 = create_workspace(parent=str(tmp_path))

    assert p1 != p2
    assert os.path.isdir(p1)
    assert os.path.isdir(p2)
    # subdirs created
    assert os.path.isdir(os.path.join(p1, 'materials'))
    assert os.path.isdir(os.path.join(p1, 'skill'))
    assert os.path.isdir(os.path.join(p1, 'iteration-1'))


def test_write_skill_md_creates_file(tmp_path):
    from orchestration.preview_builder.workspace import (
        create_workspace, write_skill_md,
    )
    ws = create_workspace(parent=str(tmp_path))
    write_skill_md(ws, '---\nname: test\n---\n# Body')
    p = os.path.join(ws, 'skill', 'SKILL.md')
    assert os.path.isfile(p)
    with open(p) as f:
        assert f.read() == '---\nname: test\n---\n# Body'


def test_cleanup_workspace_removes_dir(tmp_path):
    from orchestration.preview_builder.workspace import (
        create_workspace, cleanup_workspace,
    )
    ws = create_workspace(parent=str(tmp_path))
    assert os.path.isdir(ws)
    cleanup_workspace(ws)
    assert not os.path.isdir(ws)


def test_cleanup_workspace_idempotent(tmp_path):
    from orchestration.preview_builder.workspace import cleanup_workspace
    # cleanup nonexistent path must not raise
    cleanup_workspace(os.path.join(str(tmp_path), 'nope'))
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd backend && pytest tests/orchestration/preview_builder/test_workspace.py -v
```

Expected: ImportError / ModuleNotFoundError on `orchestration.preview_builder.workspace`.

- [ ] **Step 3: Implement workspace.py**

Create `backend/orchestration/preview_builder/__init__.py` (empty file).

Create `backend/orchestration/preview_builder/workspace.py`:

```python
"""Workspace lifecycle for unified_skill_pipeline (P-G.5 Stage 3).

A workspace is a temp directory the Claude Code agent runs in. Layout:

    workspace/
        materials/           # mode=create: user-uploaded materials
        skill/SKILL.md       # mode=evaluate: input skill being tested
        iteration-1/         # agent writes test outputs here
            eval-N/{with_skill,without_skill}/outputs/...
        benchmark.json       # agent writes via scripts.aggregate_benchmark
        review.html          # agent writes via eval-viewer --static
"""
import os
import shutil
import tempfile
import uuid


def create_workspace(*, parent: str | None = None) -> str:
    """Create a fresh workspace directory with required subdirs.

    Args:
        parent: Optional parent dir. Defaults to system temp.

    Returns:
        Absolute path to the new workspace.
    """
    parent = parent or tempfile.gettempdir()
    ws = os.path.join(parent, f"preview-build-{uuid.uuid4().hex}")
    os.makedirs(ws, exist_ok=False)
    for sub in ("materials", "skill", "iteration-1"):
        os.makedirs(os.path.join(ws, sub), exist_ok=False)
    return ws


def write_skill_md(workspace: str, skill_md_body: str) -> str:
    """Write SKILL.md into workspace/skill/SKILL.md.

    Returns absolute path to the written file.
    """
    p = os.path.join(workspace, "skill", "SKILL.md")
    with open(p, "w", encoding="utf-8") as f:
        f.write(skill_md_body)
    return p


def cleanup_workspace(workspace: str) -> None:
    """Remove the workspace directory. Idempotent — no error if missing."""
    shutil.rmtree(workspace, ignore_errors=True)
```

- [ ] **Step 4: Run test to verify it passes**

```bash
cd backend && pytest tests/orchestration/preview_builder/test_workspace.py -v
```

Expected: 4 passed.

- [ ] **Step 5: Commit**

```bash
git add backend/orchestration/preview_builder/__init__.py backend/orchestration/preview_builder/workspace.py backend/tests/orchestration/preview_builder/__init__.py backend/tests/orchestration/preview_builder/test_workspace.py
git commit -m "feat(preview-builder): workspace lifecycle (create/write/cleanup)"
```

---

### Task 9: SSE relay + Centrifugo channel helper

**Files:**
- Create: `backend/orchestration/preview_builder/sse_relay.py`
- Test: `backend/tests/orchestration/preview_builder/test_sse_relay.py`

- [ ] **Step 1: Write failing test**

Create `backend/tests/orchestration/preview_builder/test_sse_relay.py`:

```python
"""SSE relay tests (Phase C Task 9)."""
import pytest
from unittest.mock import MagicMock, patch


def test_publish_event_calls_centrifugo():
    from orchestration.preview_builder.sse_relay import publish_event

    with patch('orchestration.preview_builder.sse_relay._centrifugo_publish') as mock_pub:
        publish_event(
            channel='wizard-preview:abc-123',
            stage='drafting_evals',
            payload={'foo': 'bar'},
        )
        mock_pub.assert_called_once()
        args, kwargs = mock_pub.call_args
        # channel name
        assert args[0] == 'wizard-preview:abc-123'
        # event body contains stage + payload + timestamp
        body = args[1]
        assert body['stage'] == 'drafting_evals'
        assert body['foo'] == 'bar'
        assert 'ts' in body


def test_publish_event_skipped_when_channel_none():
    """ECI path passes channel=None → publish_event is a no-op."""
    from orchestration.preview_builder.sse_relay import publish_event

    with patch('orchestration.preview_builder.sse_relay._centrifugo_publish') as mock_pub:
        publish_event(channel=None, stage='drafting_evals')
        mock_pub.assert_not_called()


def test_publish_event_resilient_to_centrifugo_failure(caplog):
    """A flaky Centrifugo must NOT crash the task — log warning + continue."""
    from orchestration.preview_builder.sse_relay import publish_event

    with patch(
        'orchestration.preview_builder.sse_relay._centrifugo_publish',
        side_effect=RuntimeError('connection refused'),
    ):
        # must NOT raise
        publish_event(channel='wizard-preview:x', stage='running')

    assert 'SSE publish failed' in caplog.text
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd backend && pytest tests/orchestration/preview_builder/test_sse_relay.py -v
```

Expected: ImportError.

- [ ] **Step 3: Implement sse_relay.py**

Create `backend/orchestration/preview_builder/sse_relay.py`:

```python
"""SSE event relay via Centrifugo (P-G.5 Stage 3).

Worker invokes ``publish_event(channel, stage, payload)`` at each
stage boundary. ECI path passes ``channel=None`` to skip SSE
(orchestrator polls DB instead). Centrifugo failures are swallowed
with a warning so a flaky pubsub layer cannot kill the pipeline.
"""
import datetime
import logging
import os

logger = logging.getLogger(__name__)


def _centrifugo_publish(channel: str, body: dict) -> None:
    """Send one event to Centrifugo. Raises on transport failure."""
    import httpx
    api_url = os.environ.get('CENTRIFUGO_URL', '').rstrip('/')
    api_key = os.environ.get('CENTRIFUGO_API_KEY', '')
    if not api_url or not api_key:
        raise RuntimeError('CENTRIFUGO_URL / CENTRIFUGO_API_KEY not set')

    prefix = os.environ.get('CENTRIFUGO_CHANNEL_PREFIX', '')
    full_channel = f"{prefix}{channel}" if prefix else channel

    resp = httpx.post(
        f"{api_url}/api/publish",
        headers={"X-API-Key": api_key},
        json={"channel": full_channel, "data": body},
        timeout=5.0,
    )
    resp.raise_for_status()


def publish_event(
    *,
    channel: str | None,
    stage: str,
    payload: dict | None = None,
) -> None:
    """Publish one stage event to Centrifugo channel.

    Args:
        channel: Centrifugo channel name (e.g. wizard-preview:abc).
            ``None`` means skip (ECI path, no SSE consumer).
        stage: Stage identifier (drafting_evals, running_with_skill, ...).
        payload: Extra fields to merge into the event body.

    Never raises — errors are logged as warnings.
    """
    if channel is None:
        return

    body = {"stage": stage, "ts": datetime.datetime.utcnow().isoformat() + "Z"}
    if payload:
        body.update(payload)

    try:
        _centrifugo_publish(channel, body)
    except Exception as exc:  # noqa: BLE001 — must not crash pipeline
        logger.warning(
            'SSE publish failed (channel=%s, stage=%s): %s',
            channel, stage, exc,
        )
```

- [ ] **Step 4: Run test to verify it passes**

```bash
cd backend && pytest tests/orchestration/preview_builder/test_sse_relay.py -v
```

Expected: 3 passed.

- [ ] **Step 5: Commit**

```bash
git add backend/orchestration/preview_builder/sse_relay.py backend/tests/orchestration/preview_builder/test_sse_relay.py
git commit -m "feat(preview-builder): SSE relay via Centrifugo"
```

---

### Task 10: Artifact uploader (OSS + 签名 URL)

**Files:**
- Create: `backend/orchestration/preview_builder/artifact_uploader.py`
- Test: `backend/tests/orchestration/preview_builder/test_artifact_uploader.py`

- [ ] **Step 1: Write failing test**

Create `backend/tests/orchestration/preview_builder/test_artifact_uploader.py`:

```python
"""Artifact uploader tests (Phase C Task 10)."""
import os
import tempfile
import pytest
from unittest.mock import patch, MagicMock


def test_upload_file_returns_oss_key_and_signed_url(tmp_path):
    from orchestration.preview_builder.artifact_uploader import (
        upload_file,
    )

    f = tmp_path / "review.html"
    f.write_text("<html>preview</html>")

    with patch(
        'orchestration.preview_builder.artifact_uploader._oss_put',
    ) as mock_put, patch(
        'orchestration.preview_builder.artifact_uploader._oss_sign',
    ) as mock_sign:
        mock_sign.return_value = ('https://signed.example/x', None)
        result = upload_file(
            local_path=str(f),
            tenant_id='tenant-1',
            skill_name='foo',
            artifact_kind='review',
        )

    mock_put.assert_called_once()
    put_key = mock_put.call_args[0][0]
    assert put_key.startswith('tenant-1/foo/')
    assert put_key.endswith('.html')
    assert result['oss_key'].startswith('tenant-1/foo/')
    assert result['url'] == 'https://signed.example/x'


def test_upload_file_sha1_prevents_duplicate_upload(tmp_path):
    from orchestration.preview_builder.artifact_uploader import (
        upload_file,
    )

    f = tmp_path / "x.html"
    f.write_text("same content")

    with patch(
        'orchestration.preview_builder.artifact_uploader._oss_exists',
        return_value=True,
    ) as mock_exists, patch(
        'orchestration.preview_builder.artifact_uploader._oss_put',
    ) as mock_put, patch(
        'orchestration.preview_builder.artifact_uploader._oss_sign',
        return_value=('https://signed/x', None),
    ):
        upload_file(
            local_path=str(f),
            tenant_id='t', skill_name='s', artifact_kind='review',
        )
    # exists → skip put
    mock_put.assert_not_called()


def test_sign_existing_key_with_24h_default():
    from orchestration.preview_builder.artifact_uploader import (
        sign_existing_key,
    )
    with patch(
        'orchestration.preview_builder.artifact_uploader._oss_sign',
    ) as mock_sign:
        mock_sign.return_value = ('https://signed', None)
        sign_existing_key('tenant-1/foo/review-abc.html')
        # default ttl 24 * 3600 = 86400 seconds
        assert mock_sign.call_args.kwargs['expires_seconds'] == 86400
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd backend && pytest tests/orchestration/preview_builder/test_artifact_uploader.py -v
```

Expected: ImportError.

- [ ] **Step 3: Implement artifact_uploader.py**

Create `backend/orchestration/preview_builder/artifact_uploader.py`:

```python
"""OSS upload + signed URL helpers for preview artifacts.

Bucket: env var ``PREVIEW_CACHE_BUCKET`` (staging: ``test-hives-preview-cache``,
prod: ``hive-preview-cache``). Key layout:

    {tenant_id}/{skill_name}/{artifact_kind}-{sha1[:12]}.{ext}

Content-addressed (sha1 of file bytes) — re-uploading the same content
becomes a no-op. Returned URL is signed for 24h by default.
"""
import datetime
import hashlib
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_SIGN_TTL_SECONDS = 24 * 3600


_EXTENSION_BY_KIND = {
    'review': '.html',
    'benchmark': '.json',
    'bundle': '.tar.gz',
}


def _sha1_of_file(path: str) -> str:
    h = hashlib.sha1()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(8192), b''):
            h.update(chunk)
    return h.hexdigest()


def _bucket_name() -> str:
    name = os.environ.get('PREVIEW_CACHE_BUCKET', '')
    if not name:
        raise RuntimeError('PREVIEW_CACHE_BUCKET env not set')
    return name


def _oss_put(key: str, local_path: str) -> None:
    """Upload local_path to bucket/key. Raises on failure."""
    import oss2
    auth = oss2.Auth(
        os.environ['OSS_ACCESS_KEY_ID'],
        os.environ['OSS_ACCESS_KEY_SECRET'],
    )
    bucket = oss2.Bucket(
        auth,
        os.environ.get('OSS_ENDPOINT', 'oss-cn-hangzhou.aliyuncs.com'),
        _bucket_name(),
    )
    bucket.put_object_from_file(key, local_path)


def _oss_exists(key: str) -> bool:
    """Return True if key already exists in bucket."""
    import oss2
    auth = oss2.Auth(
        os.environ['OSS_ACCESS_KEY_ID'],
        os.environ['OSS_ACCESS_KEY_SECRET'],
    )
    bucket = oss2.Bucket(
        auth,
        os.environ.get('OSS_ENDPOINT', 'oss-cn-hangzhou.aliyuncs.com'),
        _bucket_name(),
    )
    return bucket.object_exists(key)


def _oss_sign(
    key: str, *, expires_seconds: int,
) -> tuple[str, datetime.datetime]:
    """Sign a GET URL for the key. Returns (url, expires_at_utc)."""
    import oss2
    auth = oss2.Auth(
        os.environ['OSS_ACCESS_KEY_ID'],
        os.environ['OSS_ACCESS_KEY_SECRET'],
    )
    bucket = oss2.Bucket(
        auth,
        os.environ.get('OSS_ENDPOINT', 'oss-cn-hangzhou.aliyuncs.com'),
        _bucket_name(),
    )
    url = bucket.sign_url('GET', key, expires_seconds)
    expires_at = datetime.datetime.utcnow() + datetime.timedelta(
        seconds=expires_seconds,
    )
    return url, expires_at


def upload_file(
    *,
    local_path: str,
    tenant_id: str,
    skill_name: str,
    artifact_kind: str,
    sign_ttl_seconds: int = DEFAULT_SIGN_TTL_SECONDS,
) -> dict[str, Any]:
    """Upload local_path to OSS preview-cache; return signed URL + key.

    Args:
        local_path: Path on disk.
        tenant_id: Caller tenant.
        skill_name: Skill name slug.
        artifact_kind: One of "review", "benchmark", "bundle".
        sign_ttl_seconds: GET URL TTL (default 24h).

    Returns:
        { "oss_key": "...", "url": "...", "url_expires_at": datetime }
    """
    sha = _sha1_of_file(local_path)[:12]
    ext = _EXTENSION_BY_KIND.get(artifact_kind, '.bin')
    key = f"{tenant_id}/{skill_name}/{artifact_kind}-{sha}{ext}"

    # Content-addressed: same content same key → skip put if exists
    if not _oss_exists(key):
        _oss_put(key, local_path)
        logger.info('uploaded %s (%d bytes)', key, os.path.getsize(local_path))
    else:
        logger.info('skip put (content exists): %s', key)

    url, expires_at = _oss_sign(key, expires_seconds=sign_ttl_seconds)
    return {'oss_key': key, 'url': url, 'url_expires_at': expires_at}


def sign_existing_key(
    oss_key: str, *, expires_seconds: int = DEFAULT_SIGN_TTL_SECONDS,
) -> dict[str, Any]:
    """Re-sign an existing OSS key without re-uploading.

    Used by the catalog serializer when a stored signature has expired.
    """
    url, expires_at = _oss_sign(oss_key, expires_seconds=expires_seconds)
    return {'oss_key': oss_key, 'url': url, 'url_expires_at': expires_at}
```

- [ ] **Step 4: Run test to verify it passes**

```bash
cd backend && pytest tests/orchestration/preview_builder/test_artifact_uploader.py -v
```

Expected: 3 passed.

- [ ] **Step 5: Commit**

```bash
git add backend/orchestration/preview_builder/artifact_uploader.py backend/tests/orchestration/preview_builder/test_artifact_uploader.py
git commit -m "feat(preview-builder): OSS artifact upload + signed URL helpers"
```

---

### Task 11: Claude Code agent runner (subprocess + stdout parse)

**Files:**
- Create: `backend/orchestration/preview_builder/agent_runner.py`
- Test: `backend/tests/orchestration/preview_builder/test_agent_runner.py`

- [ ] **Step 1: Write failing test**

Create `backend/tests/orchestration/preview_builder/test_agent_runner.py`:

```python
"""Claude Code agent runner tests (Phase C Task 11)."""
import json
import os
import pytest
from unittest.mock import patch, MagicMock


def test_build_prompt_create_mode():
    from orchestration.preview_builder.agent_runner import build_prompt
    p = build_prompt(
        mode='create',
        reason='User wants a skill that does X',
        reuse_feedback=False,
    )
    assert 'skill-creator' in p.lower()
    assert 'materials/' in p
    # skill-creator full flow
    assert 'eval-viewer' in p.lower() or 'generate_review' in p.lower()


def test_build_prompt_evaluate_mode():
    from orchestration.preview_builder.agent_runner import build_prompt
    p = build_prompt(
        mode='evaluate',
        reason='Auto-create from R4',
        reuse_feedback=False,
    )
    assert 'skill/SKILL.md' in p
    # Skip Capture Intent + Interview
    assert 'skip' in p.lower() or 'already' in p.lower()


def test_build_prompt_reuse_feedback():
    from orchestration.preview_builder.agent_runner import build_prompt
    p = build_prompt(
        mode='create',
        reason='',
        reuse_feedback=True,
    )
    assert 'feedback.json' in p


def test_run_agent_records_stdout_stage_events(tmp_path):
    """Run agent with a fake subprocess; capture stage events parsed
    from stdout lines like '[stage] running_with_skill'."""
    from orchestration.preview_builder.agent_runner import run_agent

    events = []

    def collect(stage, payload=None):
        events.append((stage, payload or {}))

    fake_stdout_lines = [
        b'[stage] drafting_evals\n',
        b'some normal log line\n',
        b'[stage] running_with_skill eval=0 attempt=1\n',
        b'[stage] done\n',
    ]

    fake_proc = MagicMock()
    fake_proc.stdout = iter(fake_stdout_lines)
    fake_proc.wait.return_value = 0
    fake_proc.returncode = 0

    with patch(
        'orchestration.preview_builder.agent_runner.subprocess.Popen',
        return_value=fake_proc,
    ):
        exit_code = run_agent(
            workdir=str(tmp_path),
            prompt='test prompt',
            on_stage=collect,
            timeout=10,
        )

    assert exit_code == 0
    stages = [s for s, _ in events]
    assert 'drafting_evals' in stages
    assert 'running_with_skill' in stages
    assert 'done' in stages


def test_run_agent_nonzero_exit_raises(tmp_path):
    from orchestration.preview_builder.agent_runner import (
        run_agent, AgentRunError,
    )

    fake_proc = MagicMock()
    fake_proc.stdout = iter([b'something bad\n'])
    fake_proc.wait.return_value = 1
    fake_proc.returncode = 1

    with patch(
        'orchestration.preview_builder.agent_runner.subprocess.Popen',
        return_value=fake_proc,
    ):
        with pytest.raises(AgentRunError, match='exit code 1'):
            run_agent(
                workdir=str(tmp_path),
                prompt='test',
                on_stage=lambda s, p=None: None,
                timeout=10,
            )
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd backend && pytest tests/orchestration/preview_builder/test_agent_runner.py -v
```

Expected: ImportError on `orchestration.preview_builder.agent_runner`.

- [ ] **Step 3: Implement agent_runner.py**

Create `backend/orchestration/preview_builder/agent_runner.py`:

```python
"""Claude Code subprocess runner (P-G.5 Stage 3).

Spawns ``claude-code`` with the official skill-creator skill loaded,
streams stdout, and parses ``[stage] <name> [k=v]*`` lines into stage
events that the caller forwards to SSE + DB. Non-stage lines are
written to the agent log file but don't trigger events.
"""
import logging
import os
import re
import shlex
import subprocess
import time
from typing import Callable

logger = logging.getLogger(__name__)


class AgentRunError(RuntimeError):
    """Claude Code subprocess exited non-zero."""


_STAGE_LINE = re.compile(
    rb'^\[stage\]\s+(?P<name>\w+)(?P<kv>(?:\s+\w+=\S+)*)\s*$',
)


def build_prompt(
    *,
    mode: str,
    reason: str,
    reuse_feedback: bool,
) -> str:
    """Compose the agent prompt for a unified_skill_pipeline run.

    The prompt is structured so Claude Code (with the official
    skill-creator skill loaded via /opt/skills/skill-creator/SKILL.md)
    knows which phase of the official flow to execute. The
    ``[stage] <name>`` log convention is also instructed here.

    Args:
        mode: 'create' or 'evaluate'.
        reason: Free-text reason from the caller (R4 reason or wizard
            user description).
        reuse_feedback: If True, agent should read
            workspace/feedback.json from the previous iteration.

    Returns:
        Full prompt body. About 500-1000 tokens.
    """
    workflow = _WORKFLOW_CREATE if mode == 'create' else _WORKFLOW_EVALUATE
    feedback_block = _FEEDBACK_PROMPT if reuse_feedback else ''
    return _PROMPT_TEMPLATE.format(
        mode=mode,
        reason=reason or '(none)',
        workflow=workflow,
        feedback_block=feedback_block,
    )


_PROMPT_TEMPLATE = """\
You are running inside the HiveCore preview-build worker. Your task
is to use the Anthropic official `skill-creator` skill (loaded from
/opt/skills/skill-creator/SKILL.md) to {mode} a HiveCore skill.

Context — reason for this run: {reason}

{workflow}

{feedback_block}

LOGGING CONVENTION — emit one stdout line at each stage boundary:
  [stage] <name> [key=value ...]
Valid stage names (use these exact tokens):
  drafting_evals
  running_with_skill
  running_baseline
  grading
  aggregating
  rendering_viewer
  uploading
  done

Required outputs in the working directory before you exit:
  - benchmark.json    (from scripts.aggregate_benchmark)
  - review.html       (from eval-viewer/generate_review.py --static)
  - skill/SKILL.md    (mode=create only — the new skill draft)
  - skill/scripts/, skill/references/, etc. (mode=create only)

When done, print "[stage] done" and exit 0.
On any failure, print "[stage] error msg=<short>" and exit non-zero.
"""

_WORKFLOW_CREATE = """\
Phase: CREATE — the user has uploaded materials/ for inspiration. Follow
the full skill-creator flow:
  1. Capture intent from materials/ + reason
  2. Write skill/ directory with SKILL.md draft
  3. Create 3 test prompts in skill/evals/evals.json
  4. Run with_skill + without_skill subagents for each prompt (parallel)
  5. Grade outputs (use agents/grader.md)
  6. Aggregate benchmark.json
  7. Generate static eval-viewer HTML: 
     python /opt/skills/skill-creator/eval-viewer/generate_review.py \\
       . --skill-name "$(jq -r .skill_name skill/evals/evals.json)" \\
       --benchmark benchmark.json \\
       --static review.html
"""

_WORKFLOW_EVALUATE = """\
Phase: EVALUATE — skill/SKILL.md already exists (already drafted by an
earlier round). Skip Capture Intent + Interview + Write. Start from:
  1. Read skill/SKILL.md
  2. Create 3 test prompts in skill/evals/evals.json
  3. Run with_skill + without_skill subagents (parallel)
  4. Grade outputs
  5. Aggregate benchmark.json
  6. Generate static review.html (same command as CREATE phase step 7)
"""

_FEEDBACK_PROMPT = """\
This is a RE-ITERATION. The previous run wrote feedback.json with the
user's comments. Read it FIRST. Use the feedback to improve
skill/SKILL.md (or its bundled scripts/references) before running the
new evals. Save the previous workspace to iteration-N-old/ for reference.
"""


def _parse_stage_line(line: bytes) -> tuple[str, dict] | None:
    m = _STAGE_LINE.match(line.rstrip(b'\n'))
    if not m:
        return None
    name = m.group('name').decode()
    kv: dict = {}
    for tok in m.group('kv').decode().split():
        if '=' in tok:
            k, v = tok.split('=', 1)
            kv[k] = v
    return name, kv


def run_agent(
    *,
    workdir: str,
    prompt: str,
    on_stage: Callable[[str, dict | None], None],
    timeout: int,
    log_path: str | None = None,
) -> int:
    """Run Claude Code with the given prompt; stream stdout.

    Args:
        workdir: Directory the agent works in (cwd).
        prompt: System / user prompt (passed via --prompt or stdin).
        on_stage: Callable invoked for every ``[stage] <name>`` line.
        timeout: Hard timeout in seconds.
        log_path: Optional file to also tee raw stdout into.

    Returns:
        Exit code (0 on success).

    Raises:
        AgentRunError on non-zero exit (after stage events are flushed).
    """
    # Claude Code CLI: feed prompt via stdin to avoid argv length limits
    cmd = [
        'claude-code',
        '--workdir', workdir,
        '--stdin-prompt',
        '--allow', 'bash,write,read,task,playwright',
        '--timeout', str(timeout),
    ]
    logger.info('starting agent: %s', shlex.join(cmd))

    env = os.environ.copy()
    # Make Claude Code use our LLM provider/credentials (resolved at
    # service start by the celery-preview-build .env).
    for k in (
        'ANTHROPIC_API_KEY', 'ANTHROPIC_BASE_URL',
        'SKILLS_CREATOR_LLM_API_KEY', 'SKILLS_CREATOR_LLM_BASE_URL',
        'SKILLS_CREATOR_LLM_MODEL', 'SKILLS_CREATOR_LLM_PROVIDER',
    ):
        if k in os.environ:
            env[k] = os.environ[k]

    log_fh = open(log_path, 'wb') if log_path else None
    deadline = time.monotonic() + timeout

    proc = subprocess.Popen(
        cmd,
        cwd=workdir,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
    )
    try:
        # Send prompt + EOF
        if proc.stdin is not None:
            proc.stdin.write(prompt.encode('utf-8'))
            proc.stdin.close()

        # Stream stdout
        for line in proc.stdout:
            if log_fh:
                log_fh.write(line)
                log_fh.flush()
            parsed = _parse_stage_line(line)
            if parsed:
                stage, kv = parsed
                try:
                    on_stage(stage, kv)
                except Exception as exc:  # noqa: BLE001 — relay must not kill agent
                    logger.warning('on_stage callback failed: %s', exc)
            if time.monotonic() > deadline:
                proc.kill()
                raise AgentRunError(f'agent exceeded timeout {timeout}s')

        proc.wait(timeout=10)
    finally:
        if log_fh:
            log_fh.close()

    if proc.returncode != 0:
        raise AgentRunError(f'agent exited with non-zero exit code {proc.returncode}')
    return proc.returncode
```

- [ ] **Step 4: Run test to verify it passes**

```bash
cd backend && pytest tests/orchestration/preview_builder/test_agent_runner.py -v
```

Expected: 5 passed.

- [ ] **Step 5: Commit**

```bash
git add backend/orchestration/preview_builder/agent_runner.py backend/tests/orchestration/preview_builder/test_agent_runner.py
git commit -m "feat(preview-builder): Claude Code agent runner with stage event parsing"
```

---

### Task 12: pipeline.py — 串起 workspace + agent + uploader + DB 写回

**Files:**
- Create: `backend/orchestration/preview_builder/pipeline.py`
- Test: `backend/tests/orchestration/preview_builder/test_pipeline.py`

- [ ] **Step 1: Write failing test**

Create `backend/tests/orchestration/preview_builder/test_pipeline.py`:

```python
"""unified_skill_pipeline end-to-end tests (Phase C Task 12)."""
import json
import os
import pytest
from unittest.mock import patch, MagicMock


@pytest.mark.django_db
def test_pipeline_evaluate_mode_writes_skillrelease(tmp_path):
    """E2E with mocked agent: pipeline must persist preview_html_url +
    benchmark to the SkillRelease row."""
    from execution.models import SkillRelease
    from orchestration.preview_builder.pipeline import run_pipeline

    rel = SkillRelease.objects.create(
        name='unit-test-eval-skill',
        version='2026-05-19-test',
        hivecore_type='knowledge',
        hivecore_tier='workshop',
        description='# SKILL.md body for test',
    )

    # Mock the agent so it doesn't really run; have it create the
    # expected output files in workdir.
    def fake_run_agent(*, workdir, prompt, on_stage, timeout, **kw):
        on_stage('drafting_evals', {})
        # Write the artifacts the pipeline expects
        with open(os.path.join(workdir, 'benchmark.json'), 'w') as f:
            json.dump({'pass_rate': 0.85, 'total_evals': 3}, f)
        with open(os.path.join(workdir, 'review.html'), 'w') as f:
            f.write('<html>review</html>')
        on_stage('done', {})
        return 0

    with patch(
        'orchestration.preview_builder.pipeline.run_agent',
        side_effect=fake_run_agent,
    ), patch(
        'orchestration.preview_builder.pipeline.upload_file',
    ) as mock_up:
        # Make uploads return predictable URLs
        def stub_upload(*, local_path, artifact_kind, **kw):
            return {
                'oss_key': f'tenant-x/skill/y-{artifact_kind}.bin',
                'url': f'https://signed/{artifact_kind}',
                'url_expires_at': None,
            }
        mock_up.side_effect = stub_upload

        result = run_pipeline(
            mode='evaluate',
            skill_release_id=str(rel.id),
            tenant_id='tenant-x',
            reason='unit test',
            centrifugo_channel=None,
        )

    rel.refresh_from_db()
    assert rel.preview_html_url == 'https://signed/review'
    assert rel.preview_oss_key.endswith('-review.bin')
    assert rel.benchmark == {'pass_rate': 0.85, 'total_evals': 3}
    assert result['status'] == 'done'


@pytest.mark.django_db
def test_pipeline_evaluate_mode_promotes_to_beta_when_pass_rate_high(tmp_path):
    from execution.models import SkillRelease
    from orchestration.preview_builder.pipeline import run_pipeline

    rel = SkillRelease.objects.create(
        name='promote-test', version='v1',
        hivecore_type='knowledge', hivecore_tier='workshop',
        description='# x',
        tier=SkillRelease.Tier.EXPERIMENTAL,
        is_current=True,
    )

    def fake_run_agent(*, workdir, **kw):
        with open(os.path.join(workdir, 'benchmark.json'), 'w') as f:
            json.dump({'pass_rate': 0.85}, f)
        with open(os.path.join(workdir, 'review.html'), 'w') as f:
            f.write('<html>x</html>')
        return 0

    with patch(
        'orchestration.preview_builder.pipeline.run_agent',
        side_effect=fake_run_agent,
    ), patch(
        'orchestration.preview_builder.pipeline.upload_file',
        return_value={'oss_key': 'k', 'url': 'u', 'url_expires_at': None},
    ):
        run_pipeline(
            mode='evaluate',
            skill_release_id=str(rel.id),
            tenant_id='t',
            reason='',
            centrifugo_channel=None,
        )

    rel.refresh_from_db()
    assert rel.tier == SkillRelease.Tier.BETA  # promoted


@pytest.mark.django_db
def test_pipeline_evaluate_mode_low_pass_rate_no_promote(tmp_path):
    from execution.models import SkillRelease
    from orchestration.preview_builder.pipeline import run_pipeline

    rel = SkillRelease.objects.create(
        name='no-promote-test', version='v1',
        hivecore_type='knowledge', hivecore_tier='workshop',
        description='# x',
        tier=SkillRelease.Tier.EXPERIMENTAL,
        is_current=True,
    )

    def fake_run_agent(*, workdir, **kw):
        with open(os.path.join(workdir, 'benchmark.json'), 'w') as f:
            json.dump({'pass_rate': 0.4}, f)
        with open(os.path.join(workdir, 'review.html'), 'w') as f:
            f.write('<html>x</html>')
        return 0

    with patch(
        'orchestration.preview_builder.pipeline.run_agent',
        side_effect=fake_run_agent,
    ), patch(
        'orchestration.preview_builder.pipeline.upload_file',
        return_value={'oss_key': 'k', 'url': 'u', 'url_expires_at': None},
    ):
        run_pipeline(
            mode='evaluate',
            skill_release_id=str(rel.id),
            tenant_id='t',
            reason='',
            centrifugo_channel=None,
        )

    rel.refresh_from_db()
    assert rel.tier == SkillRelease.Tier.EXPERIMENTAL  # NOT promoted
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd backend && pytest tests/orchestration/preview_builder/test_pipeline.py -v
```

Expected: ImportError on `orchestration.preview_builder.pipeline`.

- [ ] **Step 3: Implement pipeline.py**

Create `backend/orchestration/preview_builder/pipeline.py`:

```python
"""unified_skill_pipeline — single entry that drives:

    workspace → agent → artifact upload → DB writeback → SSE

Both ECI (mode='evaluate', skill_release_id) and Wizard (mode='create'
or 'evaluate', session_id) flow through this function. SSE channel is
optional; ECI passes None.
"""
import json
import logging
import os
from typing import Any

from .agent_runner import build_prompt, run_agent, AgentRunError
from .artifact_uploader import upload_file
from .sse_relay import publish_event
from .workspace import (
    create_workspace, write_skill_md, cleanup_workspace,
)

logger = logging.getLogger(__name__)

PROMOTE_PASS_RATE_THRESHOLD = 0.6
AGENT_TIMEOUT_SECONDS = 600


def _load_target(
    *,
    mode: str,
    skill_release_id: str | None,
    session_id: str | None,
):
    """Resolve which DB row this pipeline writes to.

    Returns:
        Tuple of (kind, obj):
            kind == 'release' or 'session'
            obj is the model instance
    """
    if skill_release_id:
        from execution.models import SkillRelease
        return 'release', SkillRelease.objects.get(id=skill_release_id)
    if session_id:
        from execution.models import SkillCreatorSession
        return 'session', SkillCreatorSession.objects.get(id=session_id)
    raise ValueError(
        'Either skill_release_id or session_id must be provided',
    )


def _get_skill_md(kind: str, obj) -> str:
    if kind == 'release':
        return obj.description or ''
    return obj.draft_skill_md_body or ''


def _persist_stage(kind: str, obj, stage: str, payload: dict | None) -> None:
    """Append a stage event to obj.eval_log (session only)."""
    if kind != 'session':
        return
    import datetime
    entry = {
        'stage': stage,
        'ts': datetime.datetime.utcnow().isoformat() + 'Z',
    }
    if payload:
        entry.update(payload)
    obj.eval_log = (obj.eval_log or []) + [entry]
    obj.save(update_fields=['eval_log'])


def _persist_final(
    kind: str, obj,
    *,
    preview_url: str,
    preview_oss_key: str,
    preview_expires_at,
    benchmark: dict,
) -> None:
    """Write the final preview_html_url + benchmark to the target row."""
    obj.preview_html_url = preview_url
    obj.benchmark = benchmark
    if kind == 'release':
        obj.preview_oss_key = preview_oss_key
        obj.preview_signed_until = preview_expires_at
        obj.save(update_fields=[
            'preview_html_url', 'preview_oss_key',
            'preview_signed_until', 'benchmark',
        ])
        _maybe_promote(obj, benchmark)
    else:
        # session
        obj.save(update_fields=['preview_html_url', 'benchmark'])


def _maybe_promote(skill_release, benchmark: dict) -> None:
    """experimental → beta when pass_rate ≥ threshold."""
    from execution.models import SkillRelease
    if skill_release.tier != SkillRelease.Tier.EXPERIMENTAL:
        return
    pass_rate = float(benchmark.get('pass_rate') or 0.0)
    if pass_rate >= PROMOTE_PASS_RATE_THRESHOLD:
        skill_release.tier = SkillRelease.Tier.BETA
        skill_release.save(update_fields=['tier'])
        logger.info(
            'auto-promoted %s to beta (pass_rate=%.2f)',
            skill_release.name, pass_rate,
        )


def run_pipeline(
    *,
    mode: str,
    skill_release_id: str | None = None,
    session_id: str | None = None,
    tenant_id: str,
    reason: str = '',
    centrifugo_channel: str | None = None,
    reuse_feedback: bool = False,
) -> dict[str, Any]:
    """Run one full skill preview/eval pipeline.

    Returns:
        { 'status': 'done', 'preview_html_url', 'benchmark', 'tier_after' }
        or { 'status': 'error', 'error': '...' }
    """
    kind, obj = _load_target(
        mode=mode,
        skill_release_id=skill_release_id,
        session_id=session_id,
    )
    skill_md = _get_skill_md(kind, obj)
    skill_name = obj.name if kind == 'release' else (
        (obj.draft_metadata or {}).get('name', 'untitled')
    )

    ws = create_workspace()
    try:
        if skill_md:
            write_skill_md(ws, skill_md)

        prompt = build_prompt(
            mode=mode, reason=reason, reuse_feedback=reuse_feedback,
        )

        def on_stage(stage: str, kv: dict | None = None) -> None:
            publish_event(
                channel=centrifugo_channel, stage=stage, payload=kv,
            )
            _persist_stage(kind, obj, stage, kv)

        on_stage('starting', {'workspace': ws})

        run_agent(
            workdir=ws,
            prompt=prompt,
            on_stage=on_stage,
            timeout=AGENT_TIMEOUT_SECONDS,
            log_path=os.path.join(ws, 'agent.log'),
        )

        # Collect artifacts the agent wrote
        benchmark_path = os.path.join(ws, 'benchmark.json')
        review_path = os.path.join(ws, 'review.html')
        if not os.path.isfile(benchmark_path):
            raise RuntimeError('agent did not produce benchmark.json')
        if not os.path.isfile(review_path):
            raise RuntimeError('agent did not produce review.html')

        with open(benchmark_path) as f:
            benchmark = json.load(f)

        on_stage('uploading', None)

        review_artifact = upload_file(
            local_path=review_path,
            tenant_id=tenant_id,
            skill_name=skill_name,
            artifact_kind='review',
        )
        upload_file(  # benchmark — store but URL not used in DB
            local_path=benchmark_path,
            tenant_id=tenant_id,
            skill_name=skill_name,
            artifact_kind='benchmark',
        )

        _persist_final(
            kind, obj,
            preview_url=review_artifact['url'],
            preview_oss_key=review_artifact['oss_key'],
            preview_expires_at=review_artifact['url_expires_at'],
            benchmark=benchmark,
        )

        on_stage('done', {
            'preview_url': review_artifact['url'],
            'pass_rate': benchmark.get('pass_rate'),
        })

        return {
            'status': 'done',
            'preview_html_url': review_artifact['url'],
            'benchmark': benchmark,
        }
    except AgentRunError as exc:
        logger.exception('agent failed')
        publish_event(
            channel=centrifugo_channel,
            stage='error',
            payload={'msg': str(exc)},
        )
        return {'status': 'error', 'error': str(exc)}
    except Exception as exc:
        logger.exception('pipeline error')
        publish_event(
            channel=centrifugo_channel,
            stage='error',
            payload={'msg': str(exc)},
        )
        return {'status': 'error', 'error': str(exc)}
    finally:
        cleanup_workspace(ws)
```

- [ ] **Step 4: Run test to verify it passes**

```bash
cd backend && pytest tests/orchestration/preview_builder/test_pipeline.py -v
```

Expected: 3 passed.

- [ ] **Step 5: Commit**

```bash
git add backend/orchestration/preview_builder/pipeline.py backend/tests/orchestration/preview_builder/test_pipeline.py
git commit -m "feat(preview-builder): unified pipeline (workspace+agent+upload+DB)"
```

---

### Task 13: Celery task wrapper + queue 路由

**Files:**
- Modify: `backend/orchestration/tasks.py` (add unified_skill_pipeline task)
- Modify: `backend/backend/celery.py` (route preview-build queue)
- Test: `backend/tests/orchestration/test_unified_skill_pipeline_task.py`

- [ ] **Step 1: Write failing test**

Create `backend/tests/orchestration/test_unified_skill_pipeline_task.py`:

```python
"""Celery task wrapper for unified_skill_pipeline (Phase C Task 13)."""
import pytest
from unittest.mock import patch


@pytest.mark.django_db
def test_unified_skill_pipeline_task_calls_run_pipeline():
    from orchestration.tasks import unified_skill_pipeline

    with patch(
        'orchestration.tasks.run_preview_pipeline',
    ) as mock_run:
        mock_run.return_value = {'status': 'done', 'preview_html_url': 'u'}

        # call synchronously (not via .delay)
        result = unified_skill_pipeline.apply(kwargs={
            'mode': 'evaluate',
            'skill_release_id': 'abc-123',
            'tenant_id': 'tenant-1',
        }).get()

    assert result['status'] == 'done'
    mock_run.assert_called_once_with(
        mode='evaluate',
        skill_release_id='abc-123',
        session_id=None,
        tenant_id='tenant-1',
        reason='',
        centrifugo_channel=None,
        reuse_feedback=False,
    )


def test_unified_skill_pipeline_routes_to_preview_build_queue():
    """The task must be routed to preview-build queue, not default."""
    from orchestration.tasks import unified_skill_pipeline
    # task.queue or task.routing_key check
    routing = getattr(unified_skill_pipeline, 'routing', {})
    queue = getattr(unified_skill_pipeline, 'queue', None) \
        or routing.get('queue')
    assert queue == 'preview-build'
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd backend && pytest tests/orchestration/test_unified_skill_pipeline_task.py -v
```

Expected: ImportError on `unified_skill_pipeline`.

- [ ] **Step 3: Add task to tasks.py**

In `backend/orchestration/tasks.py`, add at file end:

```python
# ---------------------------------------------------------------------------
# unified_skill_pipeline (P-G.5 Stage 3) — runs the official skill-creator
# skill via a Claude Code subprocess in the preview-build worker.
# ---------------------------------------------------------------------------


@app.task(
    bind=True,
    name='orchestration.unified_skill_pipeline',
    queue='preview-build',
    autoretry_for=(),  # no auto retry — too expensive to retry blindly
    time_limit=900,
    soft_time_limit=850,
)
def unified_skill_pipeline(
    self,
    *,
    mode: str,
    skill_release_id: str | None = None,
    session_id: str | None = None,
    tenant_id: str,
    reason: str = '',
    centrifugo_channel: str | None = None,
    reuse_feedback: bool = False,
) -> dict:
    """Run one preview/eval pipeline. See preview_builder.pipeline."""
    from orchestration.preview_builder.pipeline import (
        run_pipeline as run_preview_pipeline,
    )
    return run_preview_pipeline(
        mode=mode,
        skill_release_id=skill_release_id,
        session_id=session_id,
        tenant_id=tenant_id,
        reason=reason,
        centrifugo_channel=centrifugo_channel,
        reuse_feedback=reuse_feedback,
    )
```

Note: the test imports `run_preview_pipeline` for mocking — we expose it as a top-level import inside the task body, but tests patch the resolved name. The test patches `orchestration.tasks.run_preview_pipeline` so we must also expose it at module level for patching. Add at the top of `tasks.py` (after existing imports):

```python
# Re-exported for patching from tests
def run_preview_pipeline(*args, **kwargs):
    from orchestration.preview_builder.pipeline import run_pipeline
    return run_pipeline(*args, **kwargs)
```

And change the task body to call `run_preview_pipeline` instead of importing inline:

```python
    return run_preview_pipeline(
        mode=mode,
        skill_release_id=skill_release_id,
        session_id=session_id,
        tenant_id=tenant_id,
        reason=reason,
        centrifugo_channel=centrifugo_channel,
        reuse_feedback=reuse_feedback,
    )
```

- [ ] **Step 4: Route the queue in celery config**

Locate `backend/backend/celery.py` (or whichever module configures Celery — search with `grep -n task_routes backend/`). Add to `task_routes`:

```python
app.conf.task_routes = {
    # ... existing routes
    'orchestration.unified_skill_pipeline': {'queue': 'preview-build'},
}
```

- [ ] **Step 5: Run test to verify it passes**

```bash
cd backend && pytest tests/orchestration/test_unified_skill_pipeline_task.py -v
```

Expected: 2 passed.

- [ ] **Step 6: Commit**

```bash
git add backend/orchestration/tasks.py backend/backend/celery.py backend/tests/orchestration/test_unified_skill_pipeline_task.py
git commit -m "feat(preview-builder): Celery task on preview-build queue"
```

---

## Phase D — API endpoints

### Task 14: POST `/skill-creator/sessions/{id}/preview/`

**Files:**
- Modify: `backend/api/views_skill_wizard.py` (add preview action)
- Test: `backend/tests/api/test_skill_wizard_preview_endpoint.py`

- [ ] **Step 1: Write failing test**

Create `backend/tests/api/test_skill_wizard_preview_endpoint.py`:

```python
"""POST /skill-creator/sessions/{id}/preview/ endpoint (Phase D Task 14)."""
import pytest
from unittest.mock import patch
from rest_framework.test import APIClient
from rest_framework import status


@pytest.mark.django_db
def test_preview_returns_202_with_task_id_and_centrifugo_channel():
    from django.contrib.auth import get_user_model
    from execution.models import SkillCreatorSession
    from api.models import Tenant

    User = get_user_model()
    user = User.objects.create(username='wizard-user', password='x')
    tenant = Tenant.objects.create(name='wiz')
    sess = SkillCreatorSession.objects.create(
        user=user, tenant=tenant,
        draft_skill_md_body='# Some skill\n',
        draft_metadata={'name': 'my-skill'},
    )

    client = APIClient()
    client.force_authenticate(user=user)

    with patch(
        'api.views_skill_wizard.unified_skill_pipeline.apply_async',
    ) as mock_apply:
        mock_apply.return_value.id = 'task-uuid-1'
        resp = client.post(
            f'/api/v1/skill-creator/sessions/{sess.id}/preview/',
            data={},
        )

    assert resp.status_code == status.HTTP_202_ACCEPTED
    body = resp.json()
    assert body['task_id'] == 'task-uuid-1'
    assert body['centrifugo_channel'] == f'wizard-preview:{sess.id}'
    assert 'centrifugo_token' in body
    # Task enqueued with correct kwargs
    mock_apply.assert_called_once()
    kwargs = mock_apply.call_args.kwargs['kwargs']
    assert kwargs['mode'] == 'create'  # default for wizard
    assert kwargs['session_id'] == str(sess.id)
    assert kwargs['centrifugo_channel'] == f'wizard-preview:{sess.id}'


@pytest.mark.django_db
def test_preview_rejects_when_draft_missing():
    from django.contrib.auth import get_user_model
    from execution.models import SkillCreatorSession
    from api.models import Tenant

    User = get_user_model()
    user = User.objects.create(username='wiz2', password='x')
    tenant = Tenant.objects.create(name='wiz2')
    sess = SkillCreatorSession.objects.create(
        user=user, tenant=tenant,
        draft_skill_md_body='',  # empty
    )
    client = APIClient()
    client.force_authenticate(user=user)

    resp = client.post(
        f'/api/v1/skill-creator/sessions/{sess.id}/preview/',
        data={},
    )
    assert resp.status_code == status.HTTP_409_CONFLICT


@pytest.mark.django_db
def test_preview_with_reuse_feedback_passes_flag():
    from django.contrib.auth import get_user_model
    from execution.models import SkillCreatorSession
    from api.models import Tenant
    User = get_user_model()
    user = User.objects.create(username='wiz3', password='x')
    tenant = Tenant.objects.create(name='wiz3')
    sess = SkillCreatorSession.objects.create(
        user=user, tenant=tenant,
        draft_skill_md_body='# x', draft_metadata={'name': 'n'},
    )
    client = APIClient()
    client.force_authenticate(user=user)

    with patch(
        'api.views_skill_wizard.unified_skill_pipeline.apply_async',
    ) as mock_apply:
        mock_apply.return_value.id = 'task-2'
        client.post(
            f'/api/v1/skill-creator/sessions/{sess.id}/preview/',
            data={'reuse_feedback': True},
            format='json',
        )

    kwargs = mock_apply.call_args.kwargs['kwargs']
    assert kwargs['reuse_feedback'] is True
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd backend && pytest tests/api/test_skill_wizard_preview_endpoint.py -v
```

Expected: 404 because endpoint not registered yet.

- [ ] **Step 3: Replace `trigger_test` action with `preview` action**

In `backend/api/views_skill_wizard.py`, find the `trigger_test` action (around line 88-116) and replace with:

```python
    @action(detail=True, methods=['post'], url_path='preview')
    def preview(self, request, id=None):
        """Enqueue unified_skill_pipeline for this session.

        Body:
            { "reuse_feedback": bool, "mode": "create"|"evaluate" (optional) }

        Returns 202 with:
            { task_id, centrifugo_channel, centrifugo_token }
        """
        from orchestration.tasks import unified_skill_pipeline
        from observability.centrifugo import mint_subscription_token

        session = self.get_object()
        if not session.draft_skill_md_body:
            return Response(
                {'error': 'draft not ready'},
                status=status.HTTP_409_CONFLICT,
            )

        mode = request.data.get('mode', 'create')
        reuse_feedback = bool(request.data.get('reuse_feedback', False))
        channel = f'wizard-preview:{session.id}'

        async_result = unified_skill_pipeline.apply_async(kwargs={
            'mode': mode,
            'session_id': str(session.id),
            'tenant_id': str(session.tenant_id),
            'reason': (session.draft_metadata or {}).get(
                'description_hint', '',
            ),
            'centrifugo_channel': channel,
            'reuse_feedback': reuse_feedback,
        })

        session.status = session.Status.TESTING
        session.save(update_fields=['status'])

        return Response(
            {
                'task_id': async_result.id,
                'centrifugo_channel': channel,
                'centrifugo_token': mint_subscription_token(
                    channel, user_id=str(request.user.id),
                ),
            },
            status=status.HTTP_202_ACCEPTED,
        )
```

Note: `observability.centrifugo.mint_subscription_token` may already exist; if not, this becomes a sub-task. Search first:
```bash
grep -rn 'mint_subscription_token\|centrifugo.*token' backend/observability/ 2>/dev/null | head
```

If missing, add stub:
```python
# backend/observability/centrifugo.py
def mint_subscription_token(channel: str, *, user_id: str) -> str:
    """Mint a Centrifugo JWT for the given channel."""
    import jwt, os, time
    secret = os.environ.get('CENTRIFUGO_TOKEN_SECRET', '')
    return jwt.encode(
        {
            'sub': user_id,
            'channel': channel,
            'exp': int(time.time()) + 3600,
        },
        secret,
        algorithm='HS256',
    )
```

- [ ] **Step 4: Run test to verify it passes**

```bash
cd backend && pytest tests/api/test_skill_wizard_preview_endpoint.py -v
```

Expected: 3 passed.

- [ ] **Step 5: Commit**

```bash
git add backend/api/views_skill_wizard.py backend/observability/centrifugo.py backend/tests/api/test_skill_wizard_preview_endpoint.py
git commit -m "feat(wizard): replace /test with /preview endpoint hitting unified pipeline"
```

---

### Task 15: GET `/skill-creator/sessions/{id}/preview/` — 状态轮询

**Files:**
- Modify: `backend/api/views_skill_wizard.py`
- Test: `backend/tests/api/test_skill_wizard_preview_status.py`

- [ ] **Step 1: Write failing test**

Create `backend/tests/api/test_skill_wizard_preview_status.py`:

```python
"""GET /skill-creator/sessions/{id}/preview/ — status polling endpoint."""
import pytest
from rest_framework.test import APIClient
from rest_framework import status


@pytest.mark.django_db
def test_preview_status_returns_db_state():
    from django.contrib.auth import get_user_model
    from execution.models import SkillCreatorSession
    from api.models import Tenant

    User = get_user_model()
    user = User.objects.create(username='status-u', password='x')
    tenant = Tenant.objects.create(name='t')
    sess = SkillCreatorSession.objects.create(
        user=user, tenant=tenant,
        preview_html_url='https://signed/x',
        benchmark={'pass_rate': 0.8},
        eval_log=[
            {'stage': 'drafting_evals', 'ts': '2026-05-19T10:00:00Z'},
            {'stage': 'done', 'ts': '2026-05-19T10:05:00Z'},
        ],
    )
    client = APIClient()
    client.force_authenticate(user=user)

    resp = client.get(f'/api/v1/skill-creator/sessions/{sess.id}/preview/')
    assert resp.status_code == status.HTTP_200_OK
    body = resp.json()
    assert body['preview_html_url'] == 'https://signed/x'
    assert body['benchmark']['pass_rate'] == 0.8
    assert len(body['eval_log']) == 2
    assert body['status'] == 'done'  # derived from latest eval_log stage


@pytest.mark.django_db
def test_preview_status_when_no_eval_log_yet():
    from django.contrib.auth import get_user_model
    from execution.models import SkillCreatorSession
    from api.models import Tenant
    User = get_user_model()
    user = User.objects.create(username='status-u2', password='x')
    tenant = Tenant.objects.create(name='t2')
    sess = SkillCreatorSession.objects.create(
        user=user, tenant=tenant, eval_log=[],
    )
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.get(f'/api/v1/skill-creator/sessions/{sess.id}/preview/')
    body = resp.json()
    assert body['status'] == 'pending'
    assert body['preview_html_url'] == ''
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd backend && pytest tests/api/test_skill_wizard_preview_status.py -v
```

Expected: 405 Method Not Allowed (POST exists but GET doesn't).

- [ ] **Step 3: Add GET handler**

In `backend/api/views_skill_wizard.py`, modify the `preview` action signature to handle both methods, or split. Simplest: change `methods=['post']` to `methods=['post', 'get']` and branch:

```python
    @action(detail=True, methods=['post', 'get'], url_path='preview')
    def preview(self, request, id=None):
        if request.method == 'GET':
            return self._preview_status(request)
        return self._preview_enqueue(request)

    def _preview_status(self, request):
        session = self.get_object()
        latest_stage = 'pending'
        if session.eval_log:
            latest_stage = session.eval_log[-1].get('stage', 'pending')
        return Response({
            'status': latest_stage,
            'preview_html_url': session.preview_html_url,
            'benchmark': session.benchmark or {},
            'eval_log': session.eval_log or [],
        }, status=status.HTTP_200_OK)

    def _preview_enqueue(self, request):
        # Move existing POST logic into this method body unchanged
        ...
```

- [ ] **Step 4: Run test to verify it passes**

```bash
cd backend && pytest tests/api/test_skill_wizard_preview_status.py -v
```

Expected: 2 passed.

- [ ] **Step 5: Commit**

```bash
git add backend/api/views_skill_wizard.py backend/tests/api/test_skill_wizard_preview_status.py
git commit -m "feat(wizard): GET /preview/ endpoint reads eval_log from DB"
```

---

### Task 16: POST `/skills/{name}/eval-and-preview/` (ECI 入口)

**Files:**
- Create: `backend/api/views_skills_preview.py`
- Modify: `backend/api/urls.py` (register new endpoint)
- Test: `backend/tests/api/test_skills_eval_and_preview.py`

- [ ] **Step 1: Write failing test**

Create `backend/tests/api/test_skills_eval_and_preview.py`:

```python
"""POST /skills/{name}/eval-and-preview/ — ECI fire-and-forget endpoint."""
import pytest
from unittest.mock import patch
from rest_framework.test import APIClient
from rest_framework import status


@pytest.mark.django_db
def test_eval_and_preview_enqueues_task_and_returns_202():
    from execution.models import SkillRelease
    from api.models import Tenant
    from django.contrib.auth import get_user_model

    User = get_user_model()
    user = User.objects.create(username='eci-caller', password='x')
    tenant = Tenant.objects.create(name='t')
    rel = SkillRelease.objects.create(
        name='auto-skill', version='v1',
        hivecore_type='knowledge', hivecore_tier='workshop',
        description='# x',
        created_by_tenant=tenant,
    )

    client = APIClient()
    client.force_authenticate(user=user)

    with patch(
        'api.views_skills_preview.unified_skill_pipeline.apply_async',
    ) as mock_apply:
        mock_apply.return_value.id = 'task-eci-1'
        resp = client.post(
            f'/api/v1/skills/{rel.name}/eval-and-preview/',
            data={'reason': 'R4 auto-create', 'round_id': 'r-1'},
            format='json',
        )

    assert resp.status_code == status.HTTP_202_ACCEPTED
    body = resp.json()
    assert body['task_id'] == 'task-eci-1'
    assert body['status'] == 'queued'

    kwargs = mock_apply.call_args.kwargs['kwargs']
    assert kwargs['mode'] == 'evaluate'
    assert kwargs['skill_release_id'] == str(rel.id)
    assert kwargs['centrifugo_channel'] is None  # ECI has no SSE consumer
    assert kwargs['reason'] == 'R4 auto-create'


@pytest.mark.django_db
def test_eval_and_preview_404_when_skill_missing():
    from django.contrib.auth import get_user_model
    User = get_user_model()
    user = User.objects.create(username='eci2', password='x')
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.post('/api/v1/skills/nope/eval-and-preview/', data={})
    assert resp.status_code == status.HTTP_404_NOT_FOUND
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd backend && pytest tests/api/test_skills_eval_and_preview.py -v
```

Expected: 404 because endpoint not registered.

- [ ] **Step 3: Create the view**

Create `backend/api/views_skills_preview.py`:

```python
"""POST /skills/{name}/eval-and-preview/ — ECI orchestrator entry.

Fire-and-forget: the orchestrator's R4 stage calls this after creating
an auto-skill, then continues with R5 without waiting. The pipeline
runs in the background and the SkillRelease row gets updated when done.
"""
from django.http import Http404
from rest_framework import permissions, status, views
from rest_framework.response import Response

from execution.models import SkillRelease
from orchestration.tasks import unified_skill_pipeline


class SkillEvalAndPreviewView(views.APIView):
    """ECI orchestrator entry point — enqueue eval+preview pipeline."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, name: str):
        rel = SkillRelease.objects.filter(
            name=name, is_current=True,
        ).order_by('-created_at').first()
        if rel is None:
            raise Http404(f'no current release for skill={name!r}')

        async_result = unified_skill_pipeline.apply_async(kwargs={
            'mode': 'evaluate',
            'skill_release_id': str(rel.id),
            'tenant_id': str(rel.created_by_tenant_id or ''),
            'reason': request.data.get('reason', ''),
            'centrifugo_channel': None,  # ECI doesn't subscribe
            'reuse_feedback': False,
        })

        return Response(
            {'task_id': async_result.id, 'status': 'queued'},
            status=status.HTTP_202_ACCEPTED,
        )
```

- [ ] **Step 4: Register endpoint in urls.py**

In `backend/api/urls.py`, add to imports:

```python
from .views_skills_preview import SkillEvalAndPreviewView
```

And append to `urlpatterns`:

```python
urlpatterns += [
    path(
        'skills/<str:name>/eval-and-preview/',
        SkillEvalAndPreviewView.as_view(),
        name='skill-eval-and-preview',
    ),
]
```

- [ ] **Step 5: Run test to verify it passes**

```bash
cd backend && pytest tests/api/test_skills_eval_and_preview.py -v
```

Expected: 2 passed.

- [ ] **Step 6: Commit**

```bash
git add backend/api/views_skills_preview.py backend/api/urls.py backend/tests/api/test_skills_eval_and_preview.py
git commit -m "feat(api): POST /skills/{name}/eval-and-preview/ for ECI entry"
```

---

### Task 17: Catalog serializer 暴露 preview_html_url + 按需重签

**Files:**
- Modify: `backend/api/serializers_skills.py` (SkillCatalogSerializer)
- Test: `backend/tests/api/test_catalog_preview_url_refresh.py`

- [ ] **Step 1: Write failing test**

Create `backend/tests/api/test_catalog_preview_url_refresh.py`:

```python
"""Catalog serializer must refresh expired preview_html_url URL."""
import datetime
import pytest
from unittest.mock import patch


@pytest.mark.django_db
def test_serializer_exposes_preview_html_url():
    from execution.models import SkillRelease
    from api.serializers_skills import SkillCatalogSerializer
    rel = SkillRelease.objects.create(
        name='catalog-test', version='v1',
        hivecore_type='knowledge', hivecore_tier='workshop',
        preview_html_url='https://signed.example/x',
        preview_oss_key='t/x/review-aaa.html',
        preview_signed_until=(
            datetime.datetime.utcnow() + datetime.timedelta(hours=10)
        ),
    )
    data = SkillCatalogSerializer(rel).data
    assert data['preview_html_url'] == 'https://signed.example/x'


@pytest.mark.django_db
def test_serializer_resigns_when_url_expired():
    from execution.models import SkillRelease
    from api.serializers_skills import SkillCatalogSerializer
    expired = datetime.datetime.utcnow() - datetime.timedelta(hours=1)
    rel = SkillRelease.objects.create(
        name='catalog-resign', version='v1',
        hivecore_type='knowledge', hivecore_tier='workshop',
        preview_html_url='https://OLD-stale-url.example',
        preview_oss_key='t/x/review-bbb.html',
        preview_signed_until=expired,
    )

    fresh_url = 'https://NEW-fresh-url.example'
    fresh_expires = (
        datetime.datetime.utcnow() + datetime.timedelta(hours=24)
    )
    with patch(
        'api.serializers_skills.sign_existing_key',
    ) as mock_sign:
        mock_sign.return_value = {
            'oss_key': rel.preview_oss_key,
            'url': fresh_url,
            'url_expires_at': fresh_expires,
        }
        data = SkillCatalogSerializer(rel).data

    assert data['preview_html_url'] == fresh_url
    # DB updated
    rel.refresh_from_db()
    assert rel.preview_html_url == fresh_url
    assert rel.preview_signed_until > datetime.datetime.utcnow()


@pytest.mark.django_db
def test_serializer_skips_resign_when_no_oss_key():
    """Old rows without preview_oss_key should not error."""
    from execution.models import SkillRelease
    from api.serializers_skills import SkillCatalogSerializer
    rel = SkillRelease.objects.create(
        name='old-row', version='v1',
        hivecore_type='knowledge', hivecore_tier='workshop',
    )
    data = SkillCatalogSerializer(rel).data
    assert data['preview_html_url'] == ''
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd backend && pytest tests/api/test_catalog_preview_url_refresh.py -v
```

Expected: at least `test_serializer_resigns_when_url_expired` fails because resign logic doesn't exist.

- [ ] **Step 3: Modify SkillCatalogSerializer**

In `backend/api/serializers_skills.py`, add to imports:

```python
from orchestration.preview_builder.artifact_uploader import sign_existing_key
```

Modify `SkillCatalogSerializer`:

```python
class SkillCatalogSerializer(serializers.ModelSerializer):
    """Read-only serializer for skill catalog endpoints."""

    preview_html_url = serializers.SerializerMethodField()

    class Meta:
        model = SkillRelease
        fields = [
            # ... existing fields
            'preview_html_url',
            'benchmark',
        ]

    def get_preview_html_url(self, obj):
        from django.utils import timezone
        if not obj.preview_oss_key:
            return obj.preview_html_url or ''
        # Re-sign if expired or about to expire (5 min buffer)
        if (obj.preview_signed_until is None
                or obj.preview_signed_until <= timezone.now()
                + timezone.timedelta(minutes=5)):
            signed = sign_existing_key(obj.preview_oss_key)
            obj.preview_html_url = signed['url']
            obj.preview_signed_until = signed['url_expires_at']
            obj.save(update_fields=[
                'preview_html_url', 'preview_signed_until',
            ])
        return obj.preview_html_url
```

Note: the resign-on-read trick mutates DB during serialization. This is intentional but unusual — readers in a hot path can become writers. For now this is OK at the projected QPS (catalog list page is human-driven). If it becomes a problem, move to a background refresh job.

- [ ] **Step 4: Run test to verify it passes**

```bash
cd backend && pytest tests/api/test_catalog_preview_url_refresh.py -v
```

Expected: 3 passed.

- [ ] **Step 5: Commit**

```bash
git add backend/api/serializers_skills.py backend/tests/api/test_catalog_preview_url_refresh.py
git commit -m "feat(catalog): expose preview_html_url with on-demand re-sign"
```

---

## Phase E — ECI orchestrator 接入

### Task 18: ECI orchestrator R4 改为 HTTP POST 触发

**Files:**
- Modify: `backend/orchestration/container_orchestrator.py` (~line 9882-10000)
- Test: `backend/tests/orchestration/test_container_orchestrator_r4_http.py`

- [ ] **Step 1: Write failing test**

Create `backend/tests/orchestration/test_container_orchestrator_r4_http.py`:

```python
"""R4 phase posts to /skills/{name}/eval-and-preview/ instead of
running inline pipeline (Phase E Task 18)."""
import pytest
from unittest.mock import patch, MagicMock


@pytest.mark.asyncio
async def test_r4_calls_eval_and_preview_endpoint_for_each_created_skill():
    """When trigger_skill_creation returns 'created' skills, the
    orchestrator must HTTP POST to eval-and-preview/ for each."""
    from orchestration.container_orchestrator import (
        _fire_eval_and_preview_for_created_skills,
    )

    api_client = MagicMock()
    api_client.post.return_value = {'task_id': 't1', 'status': 'queued'}

    create_result = {
        'created': [
            {'name': 'foo', 'version': 'v1',
             'requested_by_agents': ['Agent-1']},
            {'name': 'bar', 'version': 'v1',
             'requested_by_agents': ['Agent-1']},
        ],
        'failed': [],
    }

    await _fire_eval_and_preview_for_created_skills(
        api_client=api_client,
        create_result=create_result,
        round_id='round-x',
        reason='R4 auto',
    )

    # 2 POST calls, one per created skill
    assert api_client.post.call_count == 2
    paths = [c.args[0] for c in api_client.post.call_args_list]
    assert '/api/v1/skills/foo/eval-and-preview/' in paths
    assert '/api/v1/skills/bar/eval-and-preview/' in paths


@pytest.mark.asyncio
async def test_r4_skips_post_for_failed_creates():
    from orchestration.container_orchestrator import (
        _fire_eval_and_preview_for_created_skills,
    )
    api_client = MagicMock()
    api_client.post.return_value = {'task_id': 't', 'status': 'queued'}
    await _fire_eval_and_preview_for_created_skills(
        api_client=api_client,
        create_result={'created': [], 'failed': [{'name': 'x'}]},
        round_id='r',
        reason='',
    )
    api_client.post.assert_not_called()
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd backend && pytest tests/orchestration/test_container_orchestrator_r4_http.py -v
```

Expected: ImportError on `_fire_eval_and_preview_for_created_skills`.

- [ ] **Step 3: Add helper to container_orchestrator.py**

In `backend/orchestration/container_orchestrator.py`, add at file end (or near other helpers):

```python
async def _fire_eval_and_preview_for_created_skills(
    *,
    api_client,
    create_result: dict,
    round_id: str,
    reason: str,
) -> None:
    """For each newly-created skill, fire-and-forget POST to
    /skills/{name}/eval-and-preview/ to enqueue the official
    skill-creator pipeline. Errors logged but never raised — eval+preview
    is post-hoc and the round must proceed regardless."""
    for created in create_result.get('created', []):
        name = created.get('name')
        if not name:
            continue
        try:
            await asyncio.to_thread(
                api_client.post,
                f'/api/v1/skills/{name}/eval-and-preview/',
                {
                    'reason': reason,
                    'round_id': round_id,
                },
            )
            logger.info(
                '[P-G.5] enqueued eval-and-preview for %s', name,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                '[P-G.5] eval-and-preview enqueue failed for %s: %s',
                name, exc,
            )
```

- [ ] **Step 4: Wire it into the existing R4 flow**

Locate in `container_orchestrator.py` (~line 9938) the call:

```python
                    create_result = await trigger_skill_creation(
                        api_client=self.api_client,
                        specs=create_specs,
                        creator=skills_creator,
                        eval_tools=_eval_tools,
                    )
```

After the call, replace the `_eval_probe_baseline` / `_eval_probe_with_skill` closure block (the SkillsCreator + probe setup that's currently around lines 9886-9943, see `2026-05-19-skill-preview-via-official-skill-creator-design.md` for the full deletion list) with:

```python
                    create_result = await trigger_skill_creation(
                        api_client=self.api_client,
                        specs=create_specs,
                        creator=skills_creator,
                        eval_tools={},  # no longer used — kept for ABI
                    )
                    # P-G.5 Stage 3: enqueue official skill-creator pipeline
                    await _fire_eval_and_preview_for_created_skills(
                        api_client=self.api_client,
                        create_result=create_result,
                        round_id=self.execution_round_id,
                        reason='R4 auto-create',
                    )
```

Note: This step alone does not delete the SkillsCreator + probe closure code; that is deferred to Task 21-23 once staging E2E passes (Phase F). For now both paths can coexist — the new HTTP call is added but old in-process code still runs. To opt out of the in-process eval, set env `LEGACY_R4_DIFF_EVAL=0` and gate the closure:

```python
                    if os.environ.get('LEGACY_R4_DIFF_EVAL', '1') == '1':
                        # ... existing _eval_probe_baseline / _eval_probe_with_skill setup
                    else:
                        _eval_tools = {}
```

- [ ] **Step 5: Run test to verify it passes**

```bash
cd backend && pytest tests/orchestration/test_container_orchestrator_r4_http.py -v
```

Expected: 2 passed.

- [ ] **Step 6: Commit**

```bash
git add backend/orchestration/container_orchestrator.py backend/tests/orchestration/test_container_orchestrator_r4_http.py
git commit -m "feat(orchestrator): R4 fires HTTP eval-and-preview alongside legacy diff-eval"
```

---

## Phase F — Staging E2E 验证

### Task 19: Staging deploy + 启动 preview-build worker

**Files:**
- (deployment only)

- [ ] **Step 1: Push beta branch**

```bash
cd backend && git push origin beta
```

- [ ] **Step 2: Pull on staging + run migrations**

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && sudo git pull origin beta && sudo -u www-data /opt/miniconda3/envs/venv-uv/bin/python manage.py migrate"
```

Expected: all new migrations apply cleanly.

- [ ] **Step 3: Set new env vars in staging .env**

```bash
ssh aliyun-staging "sudo tee -a /opt/hivecore-backend/.env > /dev/null <<'EOF'

# Preview-build worker (P-G.5 Stage 3)
PREVIEW_CACHE_BUCKET=test-hives-preview-cache
CENTRIFUGO_TOKEN_SECRET=staging-only-secret-rotate-me
LEGACY_R4_DIFF_EVAL=0
EOF
echo 'env appended'"
```

- [ ] **Step 4: Create the OSS bucket on staging**

```bash
aliyun oss mb oss://test-hives-preview-cache --endpoint oss-cn-hangzhou.aliyuncs.com
```

If bucket already exists, this returns `BucketAlreadyOwnedByYou` which is fine. Apply lifecycle rule to auto-delete after 90 days:

```bash
cat <<'XML' > /tmp/lifecycle.xml
<?xml version="1.0" encoding="UTF-8"?>
<LifecycleConfiguration>
  <Rule>
    <ID>auto-delete-90d</ID>
    <Status>Enabled</Status>
    <Prefix></Prefix>
    <Expiration>
      <Days>90</Days>
    </Expiration>
  </Rule>
</LifecycleConfiguration>
XML
aliyun oss lifecycle put --bucket test-hives-preview-cache /tmp/lifecycle.xml \
    --endpoint oss-cn-hangzhou.aliyuncs.com
```

- [ ] **Step 5: Start the preview-build worker service**

```bash
ssh aliyun-staging "sudo systemctl enable hivecore-celery-preview-build && sudo systemctl start hivecore-celery-preview-build && sleep 5 && sudo systemctl is-active hivecore-celery-preview-build"
```

Expected: `active`.

- [ ] **Step 6: Tail worker log to verify queue listener**

```bash
ssh aliyun-staging "sudo journalctl -u hivecore-celery-preview-build --no-pager -n 30"
```

Expected: log shows `celery@hostname ready` and `[queues] preview-build`.

- [ ] **Step 7: Restart other services to pick up updated celery routes**

```bash
ssh aliyun-staging "sudo systemctl restart hivecore-backend hivecore-celery hivecore-celery-exec && sudo systemctl is-active hivecore-backend hivecore-celery hivecore-celery-exec hivecore-celery-preview-build"
```

Expected: 4 services all `active`.

- [ ] **Step 8: Commit nothing, continue**

---

### Task 20: Staging E2E — wizard mode + ECI mode

**Files:**
- Create: `backend/scripts/staging_preview_e2e.sh` (one-off staging test script)

- [ ] **Step 1: Write E2E script**

Create `backend/scripts/staging_preview_e2e.sh`:

```bash
#!/usr/bin/env bash
# Staging E2E for unified_skill_pipeline (P-G.5 Stage 3).
# Triggers wizard mode + ECI mode end-to-end and verifies preview_html_url.
set -euo pipefail

SSH=${SSH:-aliyun-staging}

echo "=== E2E 1/2: wizard mode (mode=create) ==="
TASK_ID=$(ssh "$SSH" "sudo -u www-data /opt/miniconda3/envs/venv-uv/bin/python -c \"
import django, os
os.environ.setdefault('DJANGO_SETTINGS_MODULE','backend.settings')
django.setup()
from execution.models import SkillCreatorSession
from api.models import Tenant
from django.contrib.auth import get_user_model
from orchestration.tasks import unified_skill_pipeline

User = get_user_model()
user, _ = User.objects.get_or_create(username='e2e-test', defaults={'password':'x'})
tenant, _ = Tenant.objects.get_or_create(name='e2e-test')
sess = SkillCreatorSession.objects.create(
    user=user, tenant=tenant,
    draft_skill_md_body='''---
name: e2e-test-skill
description: Use when E2E testing the preview pipeline.
---
# E2E test skill
This skill exists only to verify the unified pipeline end-to-end.
''',
    draft_metadata={'name':'e2e-test-skill'},
)
ar = unified_skill_pipeline.apply_async(kwargs={
    'mode':'create',
    'session_id':str(sess.id),
    'tenant_id':str(tenant.id),
    'reason':'staging E2E',
    'centrifugo_channel':f'wizard-preview:{sess.id}',
})
print(f'TASK_ID={ar.id}')
print(f'SESSION_ID={sess.id}')
\"")
echo "Wizard task enqueued: $TASK_ID"

echo "=== Poll wizard task until done ==="
for i in $(seq 1 60); do
  STATUS=$(ssh "$SSH" "sudo -u www-data /opt/miniconda3/envs/venv-uv/bin/python -c \"
from celery.result import AsyncResult
from orchestration.tasks import unified_skill_pipeline
print(AsyncResult('${TASK_ID#TASK_ID=}', app=unified_skill_pipeline.app).status)
\"")
  echo "  [${i}/60] status=$STATUS"
  if [ "$STATUS" = "SUCCESS" ] || [ "$STATUS" = "FAILURE" ]; then break; fi
  sleep 10
done

echo "=== Verify wizard session preview_html_url ==="
ssh "$SSH" "sudo -u www-data /opt/miniconda3/envs/venv-uv/bin/python -c \"
import django, os
os.environ.setdefault('DJANGO_SETTINGS_MODULE','backend.settings')
django.setup()
from execution.models import SkillCreatorSession
sess = SkillCreatorSession.objects.filter(user__username='e2e-test').order_by('-created_at').first()
assert sess.preview_html_url, 'preview_html_url empty'
assert 'oss-cn' in sess.preview_html_url or 'aliyuncs' in sess.preview_html_url, sess.preview_html_url
print(f'preview_html_url={sess.preview_html_url[:80]}...')
print(f'benchmark.pass_rate={(sess.benchmark or {}).get(\\\"pass_rate\\\", None)}')
print(f'eval_log stages: {[e[\\\"stage\\\"] for e in (sess.eval_log or [])]}')
\""

echo
echo "=== E2E 2/2: ECI mode (mode=evaluate via POST /eval-and-preview/) ==="
ECI_TASK=$(ssh "$SSH" "curl -s -X POST 'https://testapi.yisuitec.com/api/v1/skills/django-orm-basics/eval-and-preview/' \
    -H 'Authorization: Bearer \$(grep BACKEND_AUTH_TOKEN /opt/hivecore-backend/.env | cut -d= -f2-)' \
    -H 'Content-Type: application/json' \
    -d '{\"reason\":\"staging E2E ECI mode\"}' | jq -r .task_id")
echo "ECI task enqueued: $ECI_TASK"

# Poll same as above
for i in $(seq 1 60); do
  STATUS=$(ssh "$SSH" "sudo -u www-data /opt/miniconda3/envs/venv-uv/bin/python -c \"
from celery.result import AsyncResult
from orchestration.tasks import unified_skill_pipeline
print(AsyncResult('$ECI_TASK', app=unified_skill_pipeline.app).status)
\"")
  echo "  [${i}/60] status=$STATUS"
  if [ "$STATUS" = "SUCCESS" ] || [ "$STATUS" = "FAILURE" ]; then break; fi
  sleep 10
done

echo "=== Verify SkillRelease preview_html_url ==="
ssh "$SSH" "sudo -u www-data /opt/miniconda3/envs/venv-uv/bin/python -c \"
import django, os
os.environ.setdefault('DJANGO_SETTINGS_MODULE','backend.settings')
django.setup()
from execution.models import SkillRelease
rel = SkillRelease.objects.filter(name='django-orm-basics', is_current=True).first()
print(f'preview_html_url={rel.preview_html_url[:80] if rel.preview_html_url else \\\"(empty)\\\"}')
print(f'tier={rel.tier} pass_rate={(rel.benchmark or {}).get(\\\"pass_rate\\\", None)}')
\""

echo
echo "=== Done ==="
```

- [ ] **Step 2: Make executable + run**

```bash
chmod +x backend/scripts/staging_preview_e2e.sh
bash backend/scripts/staging_preview_e2e.sh
```

Expected: both wizard task and ECI task reach SUCCESS, both sets of DB fields populated.

- [ ] **Step 3: Verify preview HTML actually renders**

```bash
PREVIEW_URL=$(ssh aliyun-staging "sudo -u www-data /opt/miniconda3/envs/venv-uv/bin/python -c \"
import django, os
os.environ.setdefault('DJANGO_SETTINGS_MODULE','backend.settings')
django.setup()
from execution.models import SkillCreatorSession
sess = SkillCreatorSession.objects.filter(user__username='e2e-test').order_by('-created_at').first()
print(sess.preview_html_url)
\"")
curl -sI "$PREVIEW_URL" | head -3
```

Expected: `HTTP/1.1 200 OK` and `Content-Type: text/html`.

- [ ] **Step 4: Open in browser (manual)**

Open the URL from Step 3 in browser. Verify:
- Page renders (eval-viewer HTML)
- Outputs tab shows test cases with with_skill output rendered
- Benchmark tab shows pass_rate / timing / tokens

- [ ] **Step 5: Commit**

```bash
git add backend/scripts/staging_preview_e2e.sh
git commit -m "test: staging E2E script for wizard + ECI preview pipeline"
```

---

## Phase G — 删除自创代码

### Task 21: 删除 _run_post_create_evaluation + diff-eval 单测

**Files:**
- Modify: `backend/orchestration/composer/skill_creator_trigger.py` (delete `_run_post_create_evaluation`, `_PROBE_BASELINE_TOOL`, `_PROBE_WITH_SKILL_TOOL`, `_JUDGE_TOOL`, `_run_eval_probe`, `_current_eval_skill_md`, `_PROBE_BASELINE_SYSTEM`, `_build_probe_with_skill_system`, `_call_eval_tool`, `_JUDGE_SYSTEM`)
- Delete: `backend/tests/test_skill_creator_trigger.py` (the 8 diff-eval tests at the bottom; keep older 4 tests above)

- [ ] **Step 1: Identify scope**

```bash
cd backend && grep -n '_run_post_create_evaluation\|_PROBE_BASELINE_TOOL\|_PROBE_WITH_SKILL_TOOL\|_JUDGE_TOOL\|_run_eval_probe\|_current_eval_skill_md\|_PROBE_BASELINE_SYSTEM\|_build_probe_with_skill_system\|_JUDGE_SYSTEM' orchestration/composer/skill_creator_trigger.py | head
```

Note line numbers — they'll guide the deletion.

- [ ] **Step 2: Delete the symbols**

In `backend/orchestration/composer/skill_creator_trigger.py`, delete:
- `_current_eval_skill_md` ContextVar (top of file)
- `_PROBE_BASELINE_SYSTEM`, `_build_probe_with_skill_system`, `_run_eval_probe` (helpers)
- `_JUDGE_TOOL`, `_PROBE_BASELINE_TOOL`, `_PROBE_WITH_SKILL_TOOL`, `_JUDGE_SYSTEM` (schemas)
- `_call_eval_tool`, `_run_post_create_evaluation` (eval loop)
- The `asyncio.create_task(_run_post_create_evaluation(...))` block inside `trigger_skill_creation` (replace with a no-op since R4 now POSTs to `/eval-and-preview/`)
- `_PENDING_POST_EVAL_TASKS` set (no longer needed)

Search for any remaining references with:

```bash
cd backend && grep -rn '_run_post_create_evaluation\|_PROBE_BASELINE_TOOL\|_run_eval_probe\|_current_eval_skill_md' . --include='*.py'
```

Expected: 0 hits.

- [ ] **Step 3: Delete the 8 new tests**

In `backend/tests/test_skill_creator_trigger.py`, delete every test added in commit `75ebfc8f` (look for tests with names matching `_diff_verdict_full_loop`, `_weak_verdict_weight_is_negative_leaning`, `probe_with_skill_system_embeds_skill_md`, `probe_with_skill_system_handles_empty`, `run_eval_probe_baseline_no_skill_md_uses_baseline_system`, `run_eval_probe_with_skill_injects_skill_md`, `run_eval_probe_caps_long_output`, `run_eval_probe_error_returns_string`).

Keep the 4 older tests (`test_trigger_creates_skill_and_returns_metadata`, `test_trigger_skips_on_409_duplicate`, `test_trigger_skips_on_oss_failure`, `test_trigger_skips_when_creator_raises`).

- [ ] **Step 4: Run tests to verify nothing breaks**

```bash
cd backend && pytest tests/test_skill_creator_trigger.py tests/test_skill_creator.py -v
```

Expected: 4 (or so) tests, all pass.

- [ ] **Step 5: Commit**

```bash
git add backend/orchestration/composer/skill_creator_trigger.py backend/tests/test_skill_creator_trigger.py
git commit -m "refactor: remove diff-based eval (replaced by official skill-creator pipeline)"
```

---

### Task 22: 删除 ECI orchestrator 内 SkillsCreator + probe 闭包

**Files:**
- Modify: `backend/orchestration/container_orchestrator.py` (delete lines ~9882-9985 of the SkillsCreator + probe block)

- [ ] **Step 1: Locate the block**

```bash
cd backend && grep -n 'SkillsCreator\|_eval_probe_baseline\|_eval_probe_with_skill\|_current_eval_skill_md\|LEGACY_R4_DIFF_EVAL' orchestration/container_orchestrator.py
```

- [ ] **Step 2: Delete the block**

In `backend/orchestration/container_orchestrator.py`, delete:
- All lines that import or instantiate `SkillsCreator`
- The `_eval_probe_baseline` / `_eval_probe_with_skill` closures
- The `LEGACY_R4_DIFF_EVAL` gate (no longer needed — only the new HTTP path remains)
- The `_eval_tools` dict construction
- The `_creator_client, _creator_model = _llm_client_and_model()` lines for skill creator (keep if used by other code; verify with grep)

Replace `trigger_skill_creation(..., eval_tools=_eval_tools)` with `trigger_skill_creation(..., eval_tools={})`.

- [ ] **Step 3: Verify no broken imports**

```bash
cd backend && python -c "from orchestration import container_orchestrator" 2>&1 | head
```

Expected: no traceback.

- [ ] **Step 4: Run a quick smoke test**

```bash
cd backend && pytest tests/orchestration/test_container_orchestrator_r4_http.py -v
```

Expected: 2 passed.

- [ ] **Step 5: Commit**

```bash
git add backend/orchestration/container_orchestrator.py
git commit -m "refactor: remove ECI SkillsCreator + probe closures (use new HTTP path)"
```

---

### Task 23: 删除 SkillsCreator class + material_parser

**Files:**
- Delete: `backend/orchestration/composer/skill_creator/creator.py`
- Delete: `backend/orchestration/composer/skill_creator/material_parser.py`
- Delete: `backend/tests/test_skill_creator.py`
- Keep: `backend/orchestration/composer/skill_creator/publish.py` (still used by old code paths)
- Modify: `backend/orchestration/composer/skill_creator/__init__.py` (remove deleted exports)

- [ ] **Step 1: Verify nobody imports SkillsCreator or Material**

```bash
cd backend && grep -rn 'from orchestration.composer.skill_creator.creator\|SkillsCreator\|from orchestration.composer.skill_creator.material_parser\|import Material' . --include='*.py' | grep -v 'skill_creator/creator.py\|skill_creator/material_parser.py\|^tests/test_skill_creator.py'
```

Expected: 0 lines. If any caller remains, fix it first (Phase E/G should have handled all of them).

- [ ] **Step 2: Delete the files**

```bash
cd backend
git rm orchestration/composer/skill_creator/creator.py
git rm orchestration/composer/skill_creator/material_parser.py
git rm tests/test_skill_creator.py
```

- [ ] **Step 3: Clean up __init__.py exports**

In `backend/orchestration/composer/skill_creator/__init__.py`, remove any `from .creator import ...` or `from .material_parser import ...` lines.

```bash
cd backend && cat orchestration/composer/skill_creator/__init__.py
```

Expected: only `publish` imports remain (or empty file).

- [ ] **Step 4: Run full test suite to verify**

```bash
cd backend && pytest tests/ -x --ignore=tests/test_skill_creator_trigger.py 2>&1 | tail -30
```

(The `--ignore` is because we just rewrote that file in Task 21. Verify it separately:)

```bash
cd backend && pytest tests/test_skill_creator_trigger.py -v
```

Expected: all collected tests pass.

- [ ] **Step 5: Commit**

```bash
git add backend/orchestration/composer/skill_creator/
git commit -m "refactor: delete SkillsCreator + material_parser (replaced by official skill-creator)"
```

---

## Final Verification Checklist

After Task 23, run this checklist to confirm the migration is complete:

- [ ] All migrations applied: `python manage.py showmigrations execution | grep '\[X\]' | tail -3`
- [ ] `hivecore-celery-preview-build` service running on staging
- [ ] `oss://test-hives-preview-cache/` bucket exists with 90d lifecycle
- [ ] E2E script `backend/scripts/staging_preview_e2e.sh` returns 0 with both modes successful
- [ ] Browser-open the wizard preview URL — eval-viewer renders correctly
- [ ] `git grep '_run_post_create_evaluation\|SkillsCreator\|_PROBE_BASELINE_TOOL'` returns 0 hits
- [ ] Full test suite passes: `pytest tests/ --tb=short` (some flakes ok if pre-existing)
- [ ] One full P-G.5 round completes on staging using the new pipeline (look for `[stage] done` in worker logs)

---

## Open Risks

1. **Claude Code CLI** must be available with `--workdir` / `--stdin-prompt` / `--allow` / `--timeout` flags as used in `agent_runner.py`. If CLI flags differ, adjust `run_agent` accordingly. Verify on staging early:
   ```bash
   ssh aliyun-staging "claude-code --help | head -30"
   ```

2. **Official skill-creator** assumes subagent capability. Claude Code's `task` tool must be allowed (`--allow task`). If subagents are unavailable, the skill-creator falls back to Claude.ai-style serial execution (see official SKILL.md §"Claude.ai-specific instructions").

3. **benchmark.json schema** — official skill-creator's `aggregate_benchmark.py` may produce a slightly different JSON shape than the spec's `{pass_rate}` assumption. Verify on first staging E2E run:
   ```bash
   cat workspace/benchmark.json | jq .
   ```
   Adjust `_maybe_promote` if needed.

4. **Centrifugo channel prefix** in staging vs prod differs (memory: `chat_stream_silent_skip`). The SSE relay uses `CENTRIFUGO_CHANNEL_PREFIX` env which should already be set on staging.

5. **Migration order** — Phase G (delete) must come AFTER Phase F (E2E pass). Do NOT delete Task 21-23 before verifying staging works.
