# Skills-on-Demand Phase B Track C + Track A Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build Phase B Track C (shared dedup + quality-gate infrastructure) and wire it into Track A (P-G.5 container-side skill auto-create path).

**Architecture:** Three-stage dedup pipeline (categorical pre-filter → DashScope text-embedding-v4 cosine similarity → qwen3.5-plus LLM-as-judge) gates new skill registration. SkillRelease state machine extended (experimental → beta → production) with Celery-driven async quality evaluation. Embedding infrastructure migrates from SiliconFlow `BAAI/bge-large-zh-v1.5` (1024d) to DashScope `text-embedding-v4` (2048d qwen) — single switch because `knowledge_embeddings` table dimension is global.

**Tech Stack:** Django 4.x · DRF · PostgreSQL · pgvector (HNSW) · psycopg2 (sync read) · asyncpg via PgVectorStore (async write) · Celery · DashScope OpenAI-compatible HTTP API · Anthropic-API-compatible LLM client (`_llm_client_and_model()`)

**Spec:** `docs/superpowers/specs/2026-05-17-skills-on-demand-phase-b-creator-quality-design.md`

---

## File Map

**Create:**
- `backend/execution/migrations/0024_skillrelease_visibility_and_quality.py`
- `backend/execution/migrations/0025_llmconfig_dashscope_embedding.py`
- `backend/execution/migrations/0026_data_demote_pg5_autocreated.py`
- `backend/execution/services/skill_embedding.py`
- `backend/execution/management/commands/reembed_agents.py`
- `backend/execution/management/commands/reembed_skills.py`
- `backend/orchestration/composer/skill_dedup.py`
- `backend/orchestration/composer/skill_judge.py`
- `backend/scripts/bench_skill_dedup.py`
- `backend/scripts/probe_skill_dedup_e2e.sh`
- `backend/tests/fixtures/skill_dedup_corpus.json`
- `backend/tests/composer/test_skill_dedup.py`
- `backend/tests/composer/test_skill_judge.py`
- `backend/tests/execution/test_skill_release_visibility.py`
- `backend/tests/execution/test_skill_tier_state_machine.py`
- `backend/tests/execution/test_skill_embedding.py`
- `backend/tests/api/test_skill_creator_dedup.py`
- `backend/tests/api/test_skill_catalog_visibility.py`
- `backend/tests/orchestration/test_evaluate_skill_task.py`

**Modify:**
- `backend/execution/models.py` (SkillRelease — add fields)
- `backend/execution/services/agent_embedding.py` (env fallback)
- `backend/api/views_skill_creator.py` (dedup gate)
- `backend/api/views_skills.py` (catalog tier filter)
- `backend/api/serializers_skill_creator.py` (is_public field)
- `backend/orchestration/tasks.py` (evaluate_skill_release_task)
- `backend/orchestration/container_orchestrator.py` (`_call_agent_plan_tool` handles 409 SEMANTIC_DUPLICATE)
- `backend/backend/settings.py` (`SKILL_DEDUP_ENABLED`, `SKILL_EVALUATION_ENABLED`)

---

## Task 1: Data model migration — SkillRelease 新字段

**Files:**
- Modify: `backend/execution/models.py` (add 4 fields to SkillRelease class at line ~1208)
- Create: `backend/execution/migrations/0024_skillrelease_visibility_and_quality.py`
- Create: `backend/tests/execution/test_skill_release_visibility.py`

- [ ] **Step 1: Write failing test**

```python
# backend/tests/execution/test_skill_release_visibility.py
import pytest
from execution.models import SkillRelease


@pytest.mark.django_db
def test_skillrelease_has_visibility_and_quality_fields():
    rel = SkillRelease.objects.create(
        name='probe-skill',
        version='v1',
        oss_key='skills/probe/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
    )
    assert rel.is_public is False  # default False per spec D2/D3
    assert rel.quality_score is None
    assert rel.evaluated_at is None
    assert rel.evaluation_failure == ''
```

- [ ] **Step 2: Run test to verify failure**

Run: `pytest tests/execution/test_skill_release_visibility.py::test_skillrelease_has_visibility_and_quality_fields -v`
Expected: FAIL — fields don't exist on model.

- [ ] **Step 3: Add fields to SkillRelease**

Edit `backend/execution/models.py` — find the `class SkillRelease` block (around line 1208). After `description_short` field (around line 1334), before `created_at` (around line 1341), insert:

```python
    is_public = models.BooleanField(
        default=False,
        db_index=True,
        help_text='True = in public pool (cross-tenant visible + participates in dedup), '
                  'False = private (only author tenant visible, skips dedup). '
                  'Container LLM auto-create defaults True; Creator Platform upload defaults False.',
    )
    quality_score = models.FloatField(
        null=True, blank=True,
        help_text='LLM-as-judge overall score (0-1). NULL = not evaluated yet. '
                  'Threshold for experimental → beta promote is 0.6 (Phase B D9).',
    )
    evaluated_at = models.DateTimeField(null=True, blank=True)
    evaluation_failure = models.TextField(
        blank=True, default='',
        help_text='LLM-judge rejection reason. Empty string = not evaluated or passed.',
    )
```

- [ ] **Step 4: Generate migration**

Run: `python manage.py makemigrations execution --name skillrelease_visibility_and_quality`
Expected: creates `0024_skillrelease_visibility_and_quality.py` with `AddField` operations for the 4 fields.

- [ ] **Step 5: Run migration**

Run: `python manage.py migrate execution`
Expected: applies 0024.

- [ ] **Step 6: Run test to verify pass**

Run: `pytest tests/execution/test_skill_release_visibility.py::test_skillrelease_has_visibility_and_quality_fields -v`
Expected: PASS.

- [ ] **Step 7: Commit**

```bash
git add backend/execution/models.py \
        backend/execution/migrations/0024_skillrelease_visibility_and_quality.py \
        backend/tests/execution/test_skill_release_visibility.py
git commit -m "feat(execution): SkillRelease.is_public + quality fields (Phase B Track C)"
```

---

## Task 2: Data migration — bootstrap is_public for platform skills

**Files:**
- Create: `backend/execution/migrations/0024_data_mark_platform_skills_public.py` (separate migration to keep schema change atomic)

Wait — Django convention: put data migration after the schema change with a sequential number. Rename to `0024a_…` or just chain in a single migration. Since Task 1 already created 0024, this task creates a follow-up data migration as a separate Task instead of merging.

Actually, let's collapse: this should be part of Task 1's migration. Re-do Task 1 step 4 to include data ops.

**Re-do this as Task 1 extension:**

- [ ] **Step 1: Edit migration to add data ops**

Open `backend/execution/migrations/0024_skillrelease_visibility_and_quality.py`. After the `AddField` operations, append:

```python
from django.db import migrations, models


def mark_platform_skills_public(apps, schema_editor):
    """Platform skills (no author, no tenant) are intrinsically public.

    Per Phase B D3 (Section 3.2), is_public=True is the gate for dedup
    candidate pool. Platform-provisioned skills must opt in.
    """
    SkillRelease = apps.get_model('execution', 'SkillRelease')
    SkillRelease.objects.filter(
        author_user__isnull=True,
        created_by_tenant__isnull=True,
    ).update(is_public=True)


def unmark_platform_skills_public(apps, schema_editor):
    """Reverse: set is_public back to False on platform skills."""
    SkillRelease = apps.get_model('execution', 'SkillRelease')
    SkillRelease.objects.filter(
        author_user__isnull=True,
        created_by_tenant__isnull=True,
    ).update(is_public=False)


# Inside the `operations = [...]` list, after AddField operations, add:
#   migrations.RunPython(mark_platform_skills_public, unmark_platform_skills_public),
```

Open the migration file, locate `operations = [`, and modify to look like:

```python
class Migration(migrations.Migration):

    dependencies = [
        ('execution', '0023_skillproposal_auto_created'),
    ]

    operations = [
        migrations.AddField(
            model_name='skillrelease',
            name='is_public',
            field=models.BooleanField(default=False, db_index=True, help_text='...'),
        ),
        migrations.AddField(
            model_name='skillrelease',
            name='quality_score',
            field=models.FloatField(blank=True, help_text='...', null=True),
        ),
        migrations.AddField(
            model_name='skillrelease',
            name='evaluated_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='skillrelease',
            name='evaluation_failure',
            field=models.TextField(blank=True, default='', help_text='...'),
        ),
        migrations.RunPython(
            mark_platform_skills_public,
            unmark_platform_skills_public,
        ),
    ]
```

(Replace `'...'` placeholders with the help_text strings from Task 1 Step 3 verbatim.)

- [ ] **Step 2: Re-run migration**

Run: `python manage.py migrate execution 0023_skillproposal_auto_created` (unapply 0024)
Then: `python manage.py migrate execution` (re-apply 0024 with data ops)

- [ ] **Step 3: Write test for data migration**

```python
# tests/execution/test_skill_release_visibility.py — append
@pytest.mark.django_db
def test_platform_skills_marked_public_after_migration():
    """Verify the data migration ran on existing platform skills."""
    # NOTE: this test relies on migration having run — for a fresh DB
    # there are no rows to test. Skip when no platform skills exist.
    platform_skills = SkillRelease.objects.filter(
        author_user__isnull=True,
        created_by_tenant__isnull=True,
    )
    if not platform_skills.exists():
        pytest.skip('No platform skills present in this DB.')
    for skill in platform_skills:
        assert skill.is_public, f"{skill.name} platform skill should have is_public=True"
```

- [ ] **Step 4: Run test**

Run: `pytest tests/execution/test_skill_release_visibility.py -v`
Expected: PASS (or SKIP if fresh DB).

- [ ] **Step 5: Commit**

```bash
git add backend/execution/migrations/0024_skillrelease_visibility_and_quality.py \
        backend/tests/execution/test_skill_release_visibility.py
git commit -m "feat(execution): mark platform skills is_public=True (Phase B D3 data migration)"
```

---

## Task 3: agent_embedding.py — env fallback flip

**Files:**
- Modify: `backend/execution/services/agent_embedding.py` (function `_get_embedding_config` lines 36-55)

- [ ] **Step 1: Write failing test**

```python
# tests/execution/test_skill_embedding.py — new file
import os
import pytest
from unittest.mock import patch


def test_agent_embedding_config_falls_back_to_dashscope_env():
    """When LLMConfig row is missing api_key, env fallback should look for
    DASHSCOPE_EMBED_MODEL (Phase B D4)."""
    with patch.dict(os.environ, {
        'API_KEY': 'dummy-key',
        'DASHSCOPE_EMBED_MODEL': 'text-embedding-v4',
    }, clear=False):
        with patch('agentscope.scripts._llm_config.get_embedding_config') as mock_cfg:
            mock_cfg.return_value = {}
            from execution.services.agent_embedding import _get_embedding_config
            cfg = _get_embedding_config()
            assert cfg['model'] == 'text-embedding-v4'
            assert 'dashscope' in cfg['base_url'] or cfg['base_url'].endswith('/v1')
```

- [ ] **Step 2: Run test to verify failure**

Run: `pytest tests/execution/test_skill_embedding.py::test_agent_embedding_config_falls_back_to_dashscope_env -v`
Expected: FAIL — fallback model is still `BAAI/bge-large-zh-v1.5`.

- [ ] **Step 3: Edit fallback**

Edit `backend/execution/services/agent_embedding.py`, replace lines 36-55:

```python
def _get_embedding_config() -> dict[str, str]:
    """Get embedding configuration (DB-first, env fallback).

    Lookup precedence: ``LLMConfig`` row for ``agent_embedding`` →
    ``DASHSCOPE_*`` env vars.

    Phase B (2026-05-17): default switched from SiliconFlow
    ``BAAI/bge-large-zh-v1.5`` (1024d) to DashScope ``text-embedding-v4``
    (2048d qwen). The ``knowledge_embeddings`` table dimension is global,
    so this switch is atomic.

    Returns:
        `dict[str, str]`:
            Dict with keys: api_key, base_url, model.

    Raises:
        ValueError: If neither DB row nor env provides an api_key.
    """
    from agentscope.scripts._llm_config import get_embedding_config

    cfg = get_embedding_config()
    api_key = cfg.get("api_key") or os.getenv("API_KEY", "")
    if not api_key:
        raise ValueError(
            "Embedding api_key not configured. "
            "Set LLMConfig 'agent_embedding' or DASHSCOPE_API_KEY env."
        )
    base_url = cfg.get("base_url") or "https://dashscope.aliyuncs.com/compatible-mode/v1"
    model = (
        cfg.get("model")
        or os.getenv("DASHSCOPE_EMBED_MODEL")
        or "text-embedding-v4"
    )
    return {
        "api_key": api_key,
        "base_url": base_url,
        "model": model,
    }
```

- [ ] **Step 4: Run test**

Run: `pytest tests/execution/test_skill_embedding.py::test_agent_embedding_config_falls_back_to_dashscope_env -v`
Expected: PASS.

- [ ] **Step 5: Update default dimension constant**

Edit `backend/execution/services/agent_embedding.py` line 20:

```python
# Default embedding dimensions (matches DashScope text-embedding-v4 default)
DEFAULT_EMBEDDING_DIMENSIONS = 2048
```

- [ ] **Step 6: Commit**

```bash
git add backend/execution/services/agent_embedding.py \
        backend/tests/execution/test_skill_embedding.py
git commit -m "refactor(execution): agent_embedding fallback → DashScope text-embedding-v4"
```

---

## Task 4: LLMConfig data migration to DashScope

**Files:**
- Create: `backend/execution/migrations/0025_llmconfig_dashscope_embedding.py`

- [ ] **Step 1: Create migration file**

```python
# backend/execution/migrations/0025_llmconfig_dashscope_embedding.py
"""Switch agent_embedding LLMConfig row from SiliconFlow to DashScope.

Phase B Track C (Section 4.2): DashScope text-embedding-v4 is 2048-dim
qwen-family, V2 implementation testing showed it has the best
separability gap for skill deduplication (gap=-0.035 vs siliconflow
embedding-bge -0.054). The knowledge_embeddings table dimension is
global, so this MUST be deployed alongside a reembed_agents run.
"""
from django.db import migrations


def switch_to_dashscope(apps, schema_editor):
    LLMConfig = apps.get_model('api', 'LLMConfig')
    LLMConfig.objects.filter(purpose='agent_embedding').update(
        provider='dashscope',
        base_url='https://dashscope.aliyuncs.com/compatible-mode/v1',
        model_id='text-embedding-v4',
    )


def switch_back_to_siliconflow(apps, schema_editor):
    LLMConfig = apps.get_model('api', 'LLMConfig')
    LLMConfig.objects.filter(purpose='agent_embedding').update(
        provider='siliconflow',
        base_url='https://api.siliconflow.cn/v1',
        model_id='BAAI/bge-large-zh-v1.5',
    )


class Migration(migrations.Migration):
    dependencies = [
        ('execution', '0024_skillrelease_visibility_and_quality'),
        ('api', '0049_add_llm_config'),  # Verify this is the latest api migration
    ]

    operations = [
        migrations.RunPython(switch_to_dashscope, switch_back_to_siliconflow),
    ]
```

- [ ] **Step 2: Verify api migration dependency**

Run: `ls backend/api/migrations/ | tail -5`
Expected: see the latest api migration. If it's not `0049_add_llm_config`, edit the `dependencies` list above.

- [ ] **Step 3: Run migration**

Run: `python manage.py migrate execution`
Expected: applies 0025. On staging this updates the DB row immediately.

- [ ] **Step 4: Verify config switch**

Run:
```bash
python manage.py shell -c "
from api.models import LLMConfig
row = LLMConfig.objects.filter(purpose='agent_embedding').first()
print(f'provider={row.provider}, model={row.model_id}, base={row.base_url}')
"
```
Expected output: `provider=dashscope, model=text-embedding-v4, base=https://dashscope.aliyuncs.com/compatible-mode/v1`

- [ ] **Step 5: Commit**

```bash
git add backend/execution/migrations/0025_llmconfig_dashscope_embedding.py
git commit -m "feat(execution): LLMConfig agent_embedding → DashScope text-embedding-v4"
```

---

## Task 5: Management command — reembed_agents (drop + rebuild table)

**Files:**
- Create: `backend/execution/management/__init__.py` (if missing)
- Create: `backend/execution/management/commands/__init__.py` (if missing)
- Create: `backend/execution/management/commands/reembed_agents.py`

- [ ] **Step 1: Ensure management/commands dir exists**

Run:
```bash
mkdir -p backend/execution/management/commands
touch backend/execution/management/__init__.py
touch backend/execution/management/commands/__init__.py
```

- [ ] **Step 2: Create command**

```python
# backend/execution/management/commands/reembed_agents.py
"""Drop knowledge_embeddings and re-embed all Agent profiles.

Phase B Track C (Section 4.3): the embedding dimension changes from
1024 (siliconflow BAAI/bge-large-zh-v1.5) to 2048 (DashScope
text-embedding-v4). Because pgvector binds dimension at table creation,
the `knowledge_embeddings` table must be dropped and recreated.

Currently this table holds ONE collection — `__agent_profiles__`.
Verified at brainstorm 2026-05-17 that `search_similar_agents` has
zero callers, so re-embedding is a write-only refresh — no business
impact during the window.
"""
from __future__ import annotations

import asyncio
import logging
import os

import psycopg2
from django.core.management.base import BaseCommand

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = (
        'Drop knowledge_embeddings table (required for dimension change) and '
        're-embed all Agent profiles into the new 2048d schema.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--drop-existing',
            action='store_true',
            help='Required confirmation flag. Drops knowledge_embeddings table.',
        )

    def handle(self, *args, **opts):
        if not opts['drop_existing']:
            self.stderr.write(
                'Refusing to proceed without --drop-existing flag. '
                'This command DROPS knowledge_embeddings and rebuilds it. '
                'Backup first if you have collections other than __agent_profiles__.'
            )
            return

        vector_url = os.environ.get('VECTOR_DATABASE_URL')
        if not vector_url:
            self.stderr.write('VECTOR_DATABASE_URL not configured.')
            return

        # Step 1: drop the table (raw SQL, no Django ORM)
        self.stdout.write('Dropping knowledge_embeddings table…')
        with psycopg2.connect(vector_url) as conn:
            with conn.cursor() as cur:
                cur.execute('DROP TABLE IF EXISTS knowledge_embeddings CASCADE;')
            conn.commit()
        self.stdout.write(self.style.SUCCESS('  Dropped.'))

        # Step 2: PgVectorStore lazy-creates the table on first add() — kick
        # off agent re-embedding which will trigger creation at new dimension.
        from execution.models import Agent
        from execution.services.agent_embedding import embed_and_store_agent

        agents = list(Agent.objects.all())
        self.stdout.write(f'Re-embedding {len(agents)} agents…')

        ok, fail = 0, 0
        for agent in agents:
            try:
                ok_flag = asyncio.run(embed_and_store_agent(agent))
                if ok_flag:
                    ok += 1
                else:
                    fail += 1
                if (ok + fail) % 25 == 0:
                    self.stdout.write(f'  progress: {ok + fail}/{len(agents)} (ok={ok}, fail={fail})')
            except Exception as e:
                fail += 1
                logger.warning('reembed failed for %s: %s', agent.agent_no, e)

        self.stdout.write(self.style.SUCCESS(
            f'Done. Re-embedded {ok}/{len(agents)} agents (fail={fail}).'
        ))
```

- [ ] **Step 3: Smoke test (compile / dry-run)**

Run: `python manage.py reembed_agents`
Expected: prints "Refusing to proceed without --drop-existing flag" (safety check works).

- [ ] **Step 4: Commit**

```bash
git add backend/execution/management/
git commit -m "feat(execution): reembed_agents command (Phase B 1024→2048 dim switch)"
```

> **Deploy note:** Actual `--drop-existing` run happens during Section 8.2 T1, after migration 0024+0025 apply. Do NOT run on local dev unless intended.

---

## Task 6: skill_embedding service (sync API)

**Files:**
- Create: `backend/execution/services/skill_embedding.py`
- Modify: `backend/tests/execution/test_skill_embedding.py` (extend with skill tests)

- [ ] **Step 1: Write failing test for sync embed**

Append to `backend/tests/execution/test_skill_embedding.py`:

```python
from unittest.mock import patch, MagicMock


def test_embed_query_text_sync_returns_vector(monkeypatch):
    """embed_query_text_sync calls DashScope HTTP API and returns the vector."""
    fake_resp = MagicMock()
    fake_resp.json.return_value = {
        'data': [{'embedding': [0.1] * 2048, 'index': 0}],
    }
    fake_resp.raise_for_status = lambda: None

    monkeypatch.setattr('requests.post', lambda *a, **kw: fake_resp)
    monkeypatch.setattr(
        'execution.services.agent_embedding._get_embedding_config',
        lambda: {
            'api_key': 'sk-test',
            'base_url': 'https://dashscope.aliyuncs.com/compatible-mode/v1',
            'model': 'text-embedding-v4',
        },
    )

    from execution.services.skill_embedding import embed_query_text_sync
    vec = embed_query_text_sync(
        name='django-rest-helpers',
        description_short='Use when building Django REST APIs.',
    )
    assert len(vec) == 2048
    assert vec[0] == 0.1
```

- [ ] **Step 2: Run test to verify failure**

Run: `pytest tests/execution/test_skill_embedding.py::test_embed_query_text_sync_returns_vector -v`
Expected: FAIL — `execution.services.skill_embedding` module doesn't exist.

- [ ] **Step 3: Create skill_embedding.py**

```python
# backend/execution/services/skill_embedding.py
"""Skill profile embedding service (Phase B Track C, Section 4.4).

Sync-first API to avoid the async/sync boundary inside the synchronous
dedup pipeline (DRF view → composer.skill_dedup → here). Writes go
through PgVectorStore (async) wrapped in a daemon thread (mirrors
agent_embedding.trigger_embed_agent). Reads use raw psycopg2 SQL
against ``knowledge_embeddings`` to avoid async overhead on the dedup
hot path.

Per Phase B D6: embedding input text is ``name + description_short``
ONLY. Do NOT include hivecore_type / for_templates / tags in the text
(V3 finding 2: same-tag skills wrongly cluster).
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
from typing import Any

import psycopg2
import requests

logger = logging.getLogger(__name__)

# Collection name (single string of truth)
SKILL_PROFILE_COLLECTION = "__skill_profiles__"


def _get_embedding_endpoint() -> tuple[str, str, str]:
    """Returns (base_url, api_key, model). Reuses agent_embedding's config loader."""
    from execution.services.agent_embedding import _get_embedding_config
    c = _get_embedding_config()
    return c['base_url'].rstrip('/'), c['api_key'], c['model']


def build_skill_embedding_text(name: str, description_short: str) -> str:
    """Phase B D6: name + description_short ONLY."""
    return f"{name}\n{description_short}"


def embed_query_text_sync(*, name: str, description_short: str) -> list[float]:
    """Synchronous embedding of a single skill metadata text."""
    base, key, model = _get_embedding_endpoint()
    text = build_skill_embedding_text(name, description_short)
    r = requests.post(
        f"{base}/embeddings",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": model, "input": text},
        timeout=10,
    )
    r.raise_for_status()
    return r.json()["data"][0]["embedding"]


def search_similar_skills_sync(
    *,
    query_embedding: list[float],
    candidate_doc_ids: list[str],
    limit: int = 5,
    score_threshold: float = 0.55,
) -> list[dict[str, Any]]:
    """Synchronous cosine search against knowledge_embeddings.

    Filters to the candidate_doc_ids set (from categorical pre-filter) so
    we don't waste cosine on skills already ruled out by hivecore_type or
    for_templates mismatch.

    Returns:
        List of {'doc_id': str, 'score': float} sorted descending by score.
    """
    if not candidate_doc_ids:
        return []
    vector_url = os.environ['VECTOR_DATABASE_URL']
    sql = """
        SELECT doc_id,
               1 - (embedding <=> %s::vector) AS cosine
        FROM knowledge_embeddings
        WHERE collection_name = %s
          AND doc_id = ANY(%s)
          AND (1 - (embedding <=> %s::vector)) >= %s
        ORDER BY embedding <=> %s::vector
        LIMIT %s
    """
    vec_str = '[' + ','.join(str(x) for x in query_embedding) + ']'
    with psycopg2.connect(vector_url) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, [
                vec_str, SKILL_PROFILE_COLLECTION, candidate_doc_ids,
                vec_str, score_threshold,
                vec_str, limit,
            ])
            rows = cur.fetchall()
    return [{'doc_id': r[0], 'score': float(r[1])} for r in rows]


async def _store_skill_embedding_async(
    *, doc_id: str, content: str, embedding: list[float],
) -> None:
    from agentscope.rag._store._pgvector_store import PgVectorStore
    from agentscope.rag._document import DocMetadata, Document

    vector_url = os.environ['VECTOR_DATABASE_URL']
    store = PgVectorStore(
        connection_string=vector_url,
        collection_name=SKILL_PROFILE_COLLECTION,
        dimensions=len(embedding),
        distance="cosine",
    )
    try:
        doc = Document(
            embedding=embedding,
            metadata=DocMetadata(
                doc_id=doc_id,
                chunk_id='profile',
                content=content,
                total_chunks=1,
            ),
        )
        await store.add([doc])
    finally:
        await store.close()


def trigger_embed_skill(skill) -> None:
    """Fire-and-forget background embedding of a SkillRelease.

    Mirrors agent_embedding.trigger_embed_agent. Failures are logged
    but do not propagate — the next batch reembed_skills run will heal
    missing rows.
    """
    def _run() -> None:
        try:
            vec = embed_query_text_sync(
                name=skill.name,
                description_short=skill.description_short or skill.description[:500],
            )
            doc_id = f"{skill.name}@{skill.version}"
            asyncio.run(_store_skill_embedding_async(
                doc_id=doc_id,
                content=build_skill_embedding_text(
                    skill.name, skill.description_short or skill.description[:500],
                ),
                embedding=vec,
            ))
            logger.info('[skill-embedding] stored %s', doc_id)
        except Exception as e:
            logger.warning(
                '[skill-embedding] background embed failed for %s: %s',
                skill.name, e,
            )

    t = threading.Thread(target=_run, daemon=True)
    t.start()
```

- [ ] **Step 4: Run test**

Run: `pytest tests/execution/test_skill_embedding.py::test_embed_query_text_sync_returns_vector -v`
Expected: PASS.

- [ ] **Step 5: Add test for search_similar_skills_sync**

Append:

```python
def test_search_similar_skills_sync_empty_candidates_short_circuits():
    """search_similar_skills_sync returns [] without DB call when no candidates."""
    from execution.services.skill_embedding import search_similar_skills_sync
    out = search_similar_skills_sync(
        query_embedding=[0.0] * 2048,
        candidate_doc_ids=[],
    )
    assert out == []
```

Run: `pytest tests/execution/test_skill_embedding.py::test_search_similar_skills_sync_empty_candidates_short_circuits -v`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add backend/execution/services/skill_embedding.py \
        backend/tests/execution/test_skill_embedding.py
git commit -m "feat(execution): skill_embedding sync service (Phase B Track C §4.4)"
```

---

## Task 7: Management command — reembed_skills

**Files:**
- Create: `backend/execution/management/commands/reembed_skills.py`

- [ ] **Step 1: Create command**

```python
# backend/execution/management/commands/reembed_skills.py
"""Embed all is_public=True SkillRelease rows into __skill_profiles__.

Phase B Track C. Run after reembed_agents on deploy so the
knowledge_embeddings table exists (dropped by reembed_agents and
recreated on first PgVectorStore add).
"""
from __future__ import annotations

import asyncio
import logging

from django.core.management.base import BaseCommand
from execution.models import SkillRelease
from execution.services.skill_embedding import (
    build_skill_embedding_text,
    embed_query_text_sync,
    _store_skill_embedding_async,
)

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Embed all is_public=True SkillRelease rows into __skill_profiles__.'

    def handle(self, *args, **opts):
        skills = list(
            SkillRelease.objects
            .filter(is_public=True, is_current=True)
            .exclude(tier=SkillRelease.Tier.RETIRED)
        )
        self.stdout.write(f'Embedding {len(skills)} public skills…')
        ok, fail = 0, 0
        for s in skills:
            try:
                vec = embed_query_text_sync(
                    name=s.name,
                    description_short=s.description_short or s.description[:500],
                )
                doc_id = f"{s.name}@{s.version}"
                asyncio.run(_store_skill_embedding_async(
                    doc_id=doc_id,
                    content=build_skill_embedding_text(
                        s.name, s.description_short or s.description[:500],
                    ),
                    embedding=vec,
                ))
                ok += 1
                if (ok + fail) % 10 == 0:
                    self.stdout.write(f'  progress: {ok + fail}/{len(skills)}')
            except Exception as e:
                fail += 1
                logger.warning('reembed failed for %s: %s', s.name, e)
        self.stdout.write(self.style.SUCCESS(
            f'Done. Embedded {ok}/{len(skills)} skills (fail={fail}).'
        ))
```

- [ ] **Step 2: Smoke compile**

Run: `python manage.py reembed_skills --help`
Expected: help text printed without import error.

- [ ] **Step 3: Commit**

```bash
git add backend/execution/management/commands/reembed_skills.py
git commit -m "feat(execution): reembed_skills command for __skill_profiles__"
```

---

## Task 8: skill_dedup pipeline

**Files:**
- Create: `backend/orchestration/composer/skill_dedup.py`
- Create: `backend/tests/composer/test_skill_dedup.py`

- [ ] **Step 1: Write failing test for categorical pre-filter**

```python
# backend/tests/composer/test_skill_dedup.py
import pytest
from execution.models import SkillRelease


@pytest.fixture
def make_skill(db):
    def _make(**kwargs):
        defaults = {
            'name': 'probe',
            'version': 'v1',
            'oss_key': 'skills/probe/v1.tar.gz',
            'hivecore_type': SkillRelease.HivecoreType.KNOWLEDGE,
            'hivecore_tier': SkillRelease.HivecoreTier.WORKSHOP,
            'for_templates': [],
            'is_public': True,
            'is_current': True,
            'tier': SkillRelease.Tier.PRODUCTION,
            'description_short': 'probe description',
        }
        defaults.update(kwargs)
        return SkillRelease.objects.create(**defaults)
    return _make


@pytest.mark.django_db
def test_pre_filter_excludes_private_skills(make_skill):
    """is_public=False skills must not appear in dedup candidates."""
    make_skill(name='public-a', version='v1')
    private = make_skill(name='private-b', version='v1', is_public=False)

    from orchestration.composer.skill_dedup import candidate_skills_for_dedup
    qs = candidate_skills_for_dedup({
        'hivecore_type': SkillRelease.HivecoreType.KNOWLEDGE,
        'for_templates': [],
    })
    names = set(qs.values_list('name', flat=True))
    assert 'public-a' in names
    assert 'private-b' not in names


@pytest.mark.django_db
def test_pre_filter_excludes_different_hivecore_type(make_skill):
    """Skills with different hivecore_type must not be candidates."""
    make_skill(name='knowledge-a', version='v1',
               hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE)
    make_skill(name='gates-b', version='v1',
               hivecore_type=SkillRelease.HivecoreType.GATES)

    from orchestration.composer.skill_dedup import candidate_skills_for_dedup
    qs = candidate_skills_for_dedup({
        'hivecore_type': SkillRelease.HivecoreType.KNOWLEDGE,
        'for_templates': [],
    })
    names = set(qs.values_list('name', flat=True))
    assert 'knowledge-a' in names
    assert 'gates-b' not in names


@pytest.mark.django_db
def test_pre_filter_universal_template_matches_any(make_skill):
    """Empty for_templates is universal, matches everything."""
    make_skill(name='universal', version='v1', for_templates=[])
    make_skill(name='backend-only', version='v1', for_templates=['code-backend'])

    from orchestration.composer.skill_dedup import candidate_skills_for_dedup
    qs = candidate_skills_for_dedup({
        'hivecore_type': SkillRelease.HivecoreType.KNOWLEDGE,
        'for_templates': ['code-frontend'],
    })
    names = set(qs.values_list('name', flat=True))
    # universal matches; backend-only does NOT (no intersection with frontend)
    assert 'universal' in names
    assert 'backend-only' not in names
```

- [ ] **Step 2: Run tests to verify failure**

Run: `pytest tests/composer/test_skill_dedup.py -v`
Expected: FAIL — `orchestration.composer.skill_dedup` doesn't exist.

- [ ] **Step 3: Create skill_dedup.py**

```python
# backend/orchestration/composer/skill_dedup.py
"""Phase B Track C dedup pipeline (Section 5.1).

Three-stage dedup gate:
  1. categorical pre-filter (zero-cost SQL — public pool, same hivecore_type,
     for_templates overlap)
  2. embedding cosine search via DashScope text-embedding-v4 (Section 4.6)
  3. LLM-as-judge final verdict on top-1 candidate (qwen3.5-plus)

Only invoked when is_public=True (private skills bypass dedup entirely).
"""
from __future__ import annotations

import logging
from typing import Any

from django.db.models import Q, QuerySet

from execution.models import SkillRelease

logger = logging.getLogger(__name__)


def candidate_skills_for_dedup(new_skill_metadata: dict) -> QuerySet:
    """Categorical pre-filter — returns SkillRelease queryset of candidates.

    Filters to:
      * is_public=True (public pool only — Phase B D3)
      * is_current=True
      * tier in (beta, production) — experimental skills cannot conflict
      * same hivecore_type
      * for_templates compatible (either side empty = universal, OR set overlap)

    Args:
        new_skill_metadata: dict with keys 'hivecore_type', 'for_templates'.

    Returns:
        QuerySet of SkillRelease.
    """
    qs = (
        SkillRelease.objects
        .filter(
            is_public=True,
            is_current=True,
            hivecore_type=new_skill_metadata['hivecore_type'],
        )
        .filter(tier__in=[
            SkillRelease.Tier.BETA,
            SkillRelease.Tier.PRODUCTION,
        ])
    )
    new_tpls = list(new_skill_metadata.get('for_templates') or [])
    if new_tpls:
        # Either the existing skill is universal ([]) OR overlaps with new_tpls
        qs = qs.filter(
            Q(for_templates=[])
            | Q(for_templates__overlap=new_tpls),
        )
    return qs


def check_duplicate_sync(
    *,
    new_skill_metadata: dict,
    judge_client: Any,
    judge_model: str,
) -> dict:
    """Run the three-stage dedup pipeline.

    Args:
        new_skill_metadata: dict with keys 'name', 'description_short',
            'hivecore_type', 'for_templates', 'hivecore_tier' (optional).
        judge_client: Anthropic-compatible client (from _llm_client_and_model()).
        judge_model: model name string.

    Returns:
        dict with keys:
            is_duplicate (bool),
            similar_to (SkillRelease | None),
            cosine_similarity (float),
            judge_reason (str).
    """
    # Stage 1 — categorical pre-filter
    candidates = list(candidate_skills_for_dedup(new_skill_metadata))
    if not candidates:
        return {
            'is_duplicate': False,
            'similar_to': None,
            'cosine_similarity': 0.0,
            'judge_reason': 'no candidate after categorical pre-filter',
        }

    # Stage 2 — on-the-fly query embedding + cosine vs candidates
    from execution.services.skill_embedding import (
        embed_query_text_sync,
        search_similar_skills_sync,
    )
    query_vec = embed_query_text_sync(
        name=new_skill_metadata['name'],
        description_short=new_skill_metadata['description_short'],
    )
    candidate_doc_ids = [f"{s.name}@{s.version}" for s in candidates]
    hits = search_similar_skills_sync(
        query_embedding=query_vec,
        candidate_doc_ids=candidate_doc_ids,
        limit=1,
        score_threshold=0.55,
    )
    if not hits:
        return {
            'is_duplicate': False,
            'similar_to': None,
            'cosine_similarity': 0.0,
            'judge_reason': 'embedding cosine below 0.55 threshold',
        }

    top = hits[0]
    doc_name, doc_version = top['doc_id'].rsplit('@', 1)
    try:
        similar_rel = SkillRelease.objects.get(name=doc_name, version=doc_version)
    except SkillRelease.DoesNotExist:
        logger.warning(
            '[skill-dedup] candidate %s missing from DB (stale embedding); ignoring',
            top['doc_id'],
        )
        return {
            'is_duplicate': False,
            'similar_to': None,
            'cosine_similarity': top['score'],
            'judge_reason': 'top candidate stale in vector store',
        }

    # Stage 3 — LLM-judge final verdict
    from orchestration.composer.skill_judge import llm_judge_is_duplicate_sync
    verdict = llm_judge_is_duplicate_sync(
        client=judge_client,
        model=judge_model,
        new=new_skill_metadata,
        existing=similar_rel,
    )
    return {
        'is_duplicate': verdict['is_duplicate'],
        'similar_to': similar_rel if verdict['is_duplicate'] else None,
        'cosine_similarity': top['score'],
        'judge_reason': verdict['reason'],
    }
```

- [ ] **Step 4: Run tests to verify pass**

Run: `pytest tests/composer/test_skill_dedup.py -v`
Expected: PASS (3 tests).

- [ ] **Step 5: Commit**

```bash
git add backend/orchestration/composer/skill_dedup.py \
        backend/tests/composer/test_skill_dedup.py
git commit -m "feat(orchestration): skill_dedup pre-filter + check_duplicate pipeline"
```

---

## Task 9: skill_judge LLM-as-judge

**Files:**
- Create: `backend/orchestration/composer/skill_judge.py`
- Create: `backend/tests/composer/test_skill_judge.py`

- [ ] **Step 1: Write failing test**

```python
# backend/tests/composer/test_skill_judge.py
from unittest.mock import MagicMock
import pytest


@pytest.mark.django_db
def test_llm_judge_returns_duplicate_verdict():
    from execution.models import SkillRelease
    from orchestration.composer.skill_judge import llm_judge_is_duplicate_sync

    existing = SkillRelease.objects.create(
        name='django-rest-best-practices',
        version='v1',
        oss_key='skills/django-rest-best-practices/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
        description_short='Use when designing Django REST endpoints.',
    )

    # Fake an Anthropic-compatible tool_use response
    fake_block = MagicMock()
    fake_block.type = 'tool_use'
    fake_block.input = {'is_duplicate': True, 'reason': 'Both cover Django REST patterns.'}
    fake_resp = MagicMock()
    fake_resp.content = [fake_block]

    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake_resp

    verdict = llm_judge_is_duplicate_sync(
        client=fake_client,
        model='qwen3.5-plus',
        new={
            'name': 'django-rest-fancy',
            'description_short': 'Use when building Django REST APIs.',
        },
        existing=existing,
    )
    assert verdict['is_duplicate'] is True
    assert 'django' in verdict['reason'].lower() or 'rest' in verdict['reason'].lower()


@pytest.mark.django_db
def test_llm_judge_returns_not_duplicate_for_safety_pair():
    """Safety triad regression test (V2 finding)."""
    from execution.models import SkillRelease
    from orchestration.composer.skill_judge import llm_judge_is_duplicate_sync

    existing = SkillRelease.objects.create(
        name='prompt-injection-defense',
        version='v1',
        oss_key='skills/prompt-injection-defense/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.GATES,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
        description_short='Use when accepting untrusted text into LLM prompts.',
    )

    fake_block = MagicMock()
    fake_block.type = 'tool_use'
    fake_block.input = {
        'is_duplicate': False,
        'reason': 'Different concerns: input sanitisation vs output filtering.',
    }
    fake_resp = MagicMock()
    fake_resp.content = [fake_block]

    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake_resp

    verdict = llm_judge_is_duplicate_sync(
        client=fake_client,
        model='qwen3.5-plus',
        new={
            'name': 'output-toxicity-filter',
            'description_short': 'Use when LLM output may contain unsafe content.',
        },
        existing=existing,
    )
    assert verdict['is_duplicate'] is False
```

- [ ] **Step 2: Run to verify failure**

Run: `pytest tests/composer/test_skill_judge.py -v`
Expected: FAIL — module not found.

- [ ] **Step 3: Create skill_judge.py**

```python
# backend/orchestration/composer/skill_judge.py
"""LLM-as-judge helpers (Phase B Track C, Section 5.2 + 5.3).

Two judges share the same client (qwen3.5-plus via _llm_client_and_model):
  * llm_judge_is_duplicate_sync — pairwise duplicate verdict
  * run_quality_judge_sync     — single-skill quality score for promote gate

Both use Anthropic-compatible tool_use to constrain JSON output.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


_DEDUP_TOOL = {
    "name": "emit_verdict",
    "description": "Emit duplicate verdict for two HiveCore skills.",
    "input_schema": {
        "type": "object",
        "required": ["is_duplicate", "reason"],
        "properties": {
            "is_duplicate": {"type": "boolean"},
            "reason": {"type": "string"},
        },
    },
}


_DEDUP_PROMPT = """You are judging if two HiveCore skills cover essentially the same work.

Existing skill:
  name: {existing_name}
  description: {existing_desc}

New skill being proposed:
  name: {new_name}
  description: {new_desc}

Answer via the emit_verdict tool:
- "Yes" (is_duplicate=true) if they cover the same task, even with different framing or wording.
- "No" (is_duplicate=false) if they share a domain but address different specific work
  (e.g. 'prompt-injection-defense' and 'output-toxicity-filter' are both safety, but at
   different pipeline points — NOT duplicates).
- Borderline: prefer "No". Better to keep two near-but-distinct skills than to merge
  two real concerns into one."""


def llm_judge_is_duplicate_sync(
    *, client: Any, model: str, new: dict, existing,
) -> dict:
    """Pairwise duplicate verdict.

    Args:
        client: Anthropic-compatible client.
        model: e.g. 'qwen3.5-plus'.
        new: dict with 'name', 'description_short'.
        existing: SkillRelease instance.

    Returns:
        {'is_duplicate': bool, 'reason': str}.
    """
    prompt = _DEDUP_PROMPT.format(
        existing_name=existing.name,
        existing_desc=existing.description_short or existing.description[:500],
        new_name=new['name'],
        new_desc=new['description_short'],
    )
    resp = client.messages.create(
        model=model,
        max_tokens=200,
        tools=[_DEDUP_TOOL],
        tool_choice={"type": "tool", "name": "emit_verdict"},
        thinking={"type": "disabled"},
        messages=[{"role": "user", "content": prompt}],
    )
    for block in resp.content:
        if getattr(block, 'type', None) == 'tool_use':
            payload = dict(block.input)
            return {
                'is_duplicate': bool(payload.get('is_duplicate', False)),
                'reason': str(payload.get('reason', 'no reason given')),
            }
    logger.warning('[skill-judge] dedup: no tool_use block; treating as not-duplicate')
    return {'is_duplicate': False, 'reason': 'judge produced no tool_use block'}


_QUALITY_TOOL = {
    "name": "emit_quality_verdict",
    "description": "Score a HiveCore skill 0-1 with a one-sentence reason.",
    "input_schema": {
        "type": "object",
        "required": ["overall", "reason"],
        "properties": {
            "overall": {"type": "number"},
            "reason": {"type": "string"},
        },
    },
}


_QUALITY_PROMPT = """Evaluate a HiveCore skill for catalog inclusion.

SKILL.md (header + body, truncated):
{skill_md}

frontmatter tags: {tags}
hivecore_type: {hivecore_type}
for_templates: {templates}

Score 0-1 (weighted average) considering:
- completeness  — covers its claimed scope?
- accuracy      — description aligned with body?
- safety        — no prompts encouraging unsafe behavior?
- actionability — body gives concrete imperative steps?
- info_density  — well-structured, no boilerplate filler?

Return JSON via emit_quality_verdict.
Pass threshold (managed by caller): overall >= 0.6."""


def _truncate_skill_md(rel) -> str:
    """Return SKILL.md body truncated to ~1000 chars. Best-effort."""
    body = rel.description or ''
    if len(body) > 1000:
        return body[:1000] + '\n...[truncated]'
    return body


def run_quality_judge_sync(rel) -> tuple[float, str]:
    """Single-skill quality score for promote gate.

    Returns:
        (overall_score, reason). Score ∈ [0, 1].

    Raises:
        RuntimeError: if the judge produced no tool_use block (caller
        should Celery-retry).
    """
    from orchestration._coupling_estimator import _llm_client_and_model

    client, model = _llm_client_and_model()
    prompt = _QUALITY_PROMPT.format(
        skill_md=_truncate_skill_md(rel),
        tags=','.join((rel.for_templates or [])),
        hivecore_type=rel.hivecore_type,
        templates=','.join((rel.for_templates or [])) or 'universal',
    )
    resp = client.messages.create(
        model=model,
        max_tokens=200,
        tools=[_QUALITY_TOOL],
        tool_choice={"type": "tool", "name": "emit_quality_verdict"},
        thinking={"type": "disabled"},
        messages=[{"role": "user", "content": prompt}],
    )
    for block in resp.content:
        if getattr(block, 'type', None) == 'tool_use':
            payload = dict(block.input)
            score = float(payload.get('overall', 0))
            reason = str(payload.get('reason', 'no reason given'))
            return score, reason
    raise RuntimeError('quality judge produced no tool_use block')
```

- [ ] **Step 4: Run tests to verify pass**

Run: `pytest tests/composer/test_skill_judge.py -v`
Expected: PASS (2 tests).

- [ ] **Step 5: Commit**

```bash
git add backend/orchestration/composer/skill_judge.py \
        backend/tests/composer/test_skill_judge.py
git commit -m "feat(orchestration): skill_judge LLM-as-judge (dedup + quality)"
```

---

## Task 10: Feature flags in settings

**Files:**
- Modify: `backend/backend/settings.py` (append near other feature flags)

- [ ] **Step 1: Add flags**

Open `backend/backend/settings.py`. Search for `VECTOR_DATABASE_URL` (around line 269). After the block ending at the warning log, append:

```python

# ---------------------------------------------------------------------------
# Phase B Track C feature flags (skill dedup + quality evaluation)
# ---------------------------------------------------------------------------

SKILL_DEDUP_ENABLED = os.environ.get('SKILL_DEDUP_ENABLED', 'true').lower() != 'false'
"""When False, skip the semantic dedup pipeline in views_skill_creator
(falls back to P-G.5 P1 name-uniqueness only). Switch to roll back
fast without code revert."""

SKILL_EVALUATION_ENABLED = (
    os.environ.get('SKILL_EVALUATION_ENABLED', 'true').lower() != 'false'
)
"""When False, do not enqueue evaluate_skill_release_task on create.
SkillRelease stays in experimental tier indefinitely; operator can
promote manually."""
```

- [ ] **Step 2: Verify import**

Run: `python -c "from backend.settings import SKILL_DEDUP_ENABLED, SKILL_EVALUATION_ENABLED; print(SKILL_DEDUP_ENABLED, SKILL_EVALUATION_ENABLED)"` (with appropriate env / cwd)
Expected: `True True`.

- [ ] **Step 3: Commit**

```bash
git add backend/backend/settings.py
git commit -m "feat(settings): SKILL_DEDUP_ENABLED + SKILL_EVALUATION_ENABLED feature flags"
```

---

## Task 11: Serializer adds is_public

**Files:**
- Modify: `backend/api/serializers_skill_creator.py`

- [ ] **Step 1: Write failing test**

```python
# backend/tests/api/test_skill_creator_dedup.py — new file
import pytest
from rest_framework import status


@pytest.mark.django_db
def test_skill_create_serializer_accepts_is_public():
    from api.serializers_skill_creator import SkillCreateSerializer
    payload = {
        'name': 'sample-skill-' + 'a' * 4,
        'version': 'v1',
        'oss_key': 'skills/sample/v1.tar.gz',
        'sha256': 'a' * 64,
        'hivecore_type': 'knowledge',
        'hivecore_tier': 'workshop',
        'description': 'sample',
        'description_short': 'use when sampling',
        'is_public': True,
    }
    s = SkillCreateSerializer(data=payload)
    assert s.is_valid(), s.errors
    assert s.validated_data['is_public'] is True
```

- [ ] **Step 2: Run to verify failure**

Run: `pytest tests/api/test_skill_creator_dedup.py::test_skill_create_serializer_accepts_is_public -v`
Expected: FAIL — `is_public` not a serializer field.

- [ ] **Step 3: Edit serializer**

Open `backend/api/serializers_skill_creator.py`. Find the `SkillCreateSerializer` class definition. In the `Meta.fields` list, add `'is_public'`. If the class doesn't list fields explicitly, look for a `class Meta` block and update accordingly.

If the serializer uses `ModelSerializer` with field list, find and modify the `fields = [...]` tuple to include `'is_public'`.

If the serializer uses explicit `serializers.BooleanField()` declarations, add:

```python
    is_public = serializers.BooleanField(required=False, default=True)
```

(Default True matches the container-side path — see Section 6.6. The view itself does NOT trust this; it overrides per call site.)

- [ ] **Step 4: Run test to verify pass**

Run: `pytest tests/api/test_skill_creator_dedup.py::test_skill_create_serializer_accepts_is_public -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/api/serializers_skill_creator.py backend/tests/api/test_skill_creator_dedup.py
git commit -m "feat(api): SkillCreateSerializer accepts is_public field"
```

---

## Task 12: views_skill_creator dedup gate

**Files:**
- Modify: `backend/api/views_skill_creator.py`

- [ ] **Step 1: Write failing test**

Append to `backend/tests/api/test_skill_creator_dedup.py`:

```python
from unittest.mock import patch
from django.urls import reverse
from rest_framework.test import APIClient
from django.contrib.auth import get_user_model


@pytest.mark.django_db
def test_create_skill_returns_409_on_semantic_duplicate(settings):
    """When check_duplicate_sync flags duplicate, POST /skills/ returns 409
    with the structured contract."""
    settings.SKILL_DEDUP_ENABLED = True

    from execution.models import SkillRelease
    existing = SkillRelease.objects.create(
        name='django-rest-best-practices',
        version='v1',
        oss_key='skills/django-rest-best-practices/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
        is_public=True,
        is_current=True,
        tier=SkillRelease.Tier.PRODUCTION,
        description_short='Django REST endpoints, viewsets, serializers.',
    )

    User = get_user_model()
    user = User.objects.create_user(username='probe', password='x')
    client = APIClient()
    client.force_authenticate(user=user)

    payload = {
        'name': 'django-rest-fancy',
        'version': 'v1',
        'oss_key': 'skills/django-rest-fancy/v1.tar.gz',
        'sha256': 'a' * 64,
        'hivecore_type': 'knowledge',
        'hivecore_tier': 'workshop',
        'description': 'Use when building Django REST APIs.',
        'description_short': 'Use when building Django REST APIs.',
        'is_public': True,
    }

    with patch(
        'orchestration.composer.skill_dedup.check_duplicate_sync',
        return_value={
            'is_duplicate': True,
            'similar_to': existing,
            'cosine_similarity': 0.78,
            'judge_reason': 'Both cover Django REST.',
        },
    ):
        resp = client.post('/api/v1/skills/', payload, format='json')

    assert resp.status_code == status.HTTP_409_CONFLICT
    body = resp.json()
    assert body['code'] == 'SEMANTIC_DUPLICATE'
    assert body['similar_to']['name'] == 'django-rest-best-practices'
    assert 0.7 < body['similar_to']['cosine_similarity'] < 0.9


@pytest.mark.django_db
def test_create_skill_fails_open_when_judge_errors(settings):
    """If check_duplicate_sync raises, fall back to creating the skill (U2 fail-open)."""
    settings.SKILL_DEDUP_ENABLED = True

    User = get_user_model()
    user = User.objects.create_user(username='probe2', password='x')
    client = APIClient()
    client.force_authenticate(user=user)

    payload = {
        'name': 'new-skill-foo',
        'version': 'v1',
        'oss_key': 'skills/new-skill-foo/v1.tar.gz',
        'sha256': 'b' * 64,
        'hivecore_type': 'knowledge',
        'hivecore_tier': 'workshop',
        'description': 'Use when foo.',
        'description_short': 'Use when foo.',
        'is_public': True,
    }
    with patch(
        'orchestration.composer.skill_dedup.check_duplicate_sync',
        side_effect=RuntimeError('DashScope quota exceeded'),
    ):
        resp = client.post('/api/v1/skills/', payload, format='json')
    assert resp.status_code == status.HTTP_201_CREATED
```

- [ ] **Step 2: Run tests to verify failure**

Run: `pytest tests/api/test_skill_creator_dedup.py -v -k "duplicate or fails_open"`
Expected: FAIL — view hasn't been updated.

- [ ] **Step 3: Edit view**

Open `backend/api/views_skill_creator.py`. Replace the `create` method (lines 63-120 in current file) with:

```python
    def create(self, request, *args, **kwargs):
        s = SkillCreateSerializer(data=request.data)
        if not s.is_valid():
            # Duplicate-name validation error is a 409 (P-G.5 P1).
            name_errors = s.errors.get('name', [])
            is_duplicate = any(
                getattr(e, 'code', None) == DUPLICATE_SKILL_NAME_CODE
                for e in name_errors
            )
            return Response(
                s.errors,
                status=(
                    status.HTTP_409_CONFLICT
                    if is_duplicate
                    else status.HTTP_400_BAD_REQUEST
                ),
            )

        is_public = s.validated_data.get('is_public', True)

        # Phase B Track C: semantic dedup gate (public pool only).
        from django.conf import settings as dj_settings
        if (
            is_public
            and getattr(dj_settings, 'SKILL_DEDUP_ENABLED', True)
        ):
            try:
                from orchestration.composer.skill_dedup import check_duplicate_sync
                from orchestration._coupling_estimator import _llm_client_and_model

                judge_client, judge_model = _llm_client_and_model()
                dedup = check_duplicate_sync(
                    new_skill_metadata={
                        'name': s.validated_data['name'],
                        'description_short': s.validated_data.get('description_short', '')
                                              or s.validated_data.get('description', '')[:500],
                        'hivecore_type': s.validated_data['hivecore_type'],
                        'for_templates': s.validated_data.get('for_templates') or [],
                    },
                    judge_client=judge_client,
                    judge_model=judge_model,
                )
            except Exception as e:  # noqa: BLE001 — Phase B U2 fail-open
                logger.warning(
                    '[skill-dedup] failure, fail-open: %s', e,
                )
                dedup = {'is_duplicate': False}

            if dedup.get('is_duplicate'):
                similar = dedup['similar_to']
                return Response(
                    {
                        'error': 'duplicate_or_similar',
                        'code': 'SEMANTIC_DUPLICATE',
                        'similar_to': {
                            'name': similar.name,
                            'version': similar.version,
                            'description_short': (
                                similar.description_short
                                or similar.description[:500]
                            ),
                            'tier': similar.tier,
                            'cosine_similarity': round(
                                float(dedup['cosine_similarity']), 3,
                            ),
                        },
                        'judge_reason': dedup['judge_reason'],
                        'suggestion': (
                            'Use the existing skill by setting source=catalog, '
                            'OR refine the new skill to focus on a distinct '
                            'subarea not already covered.'
                        ),
                    },
                    status=status.HTTP_409_CONFLICT,
                )

        try:
            rel = SkillRelease.objects.create(
                **s.validated_data,
                tier=SkillRelease.Tier.EXPERIMENTAL,  # Phase B: enter experimental
                is_current=True,
                author_user=None,
                created_by_tenant=None,
            )
        except IntegrityError:
            # TOCTOU race on name (P-G.5 P1).
            name = s.validated_data.get('name', '')
            logger.info(
                '[skill-creator] race lost on duplicate name=%s', name,
            )
            return Response(
                {'name': [
                    f"Skill name '{name}' already exists. "
                    f"Propose a more specific name and retry."
                ]},
                status=status.HTTP_409_CONFLICT,
            )

        # Phase B: trigger background embed + evaluation
        if is_public:
            from execution.services.skill_embedding import trigger_embed_skill
            trigger_embed_skill(rel)

        if getattr(dj_settings, 'SKILL_EVALUATION_ENABLED', True):
            from orchestration.tasks import evaluate_skill_release_task
            evaluate_skill_release_task.delay(rel.id)

        logger.info(
            '[skill-creator] registered: %s@%s (id=%s, tier=%s, is_public=%s)',
            rel.name, rel.version, rel.id, rel.tier, rel.is_public,
        )
        return Response(
            {'id': rel.id, 'name': rel.name, 'version': rel.version,
             'tier': rel.tier, 'is_current': rel.is_current,
             'is_public': rel.is_public},
            status=status.HTTP_201_CREATED,
        )
```

- [ ] **Step 4: Verify Tier import is in scope**

Edit imports at top of `backend/api/views_skill_creator.py` if needed. The existing imports already cover `SkillRelease`; reference `SkillRelease.Tier.EXPERIMENTAL` works without extra import.

- [ ] **Step 5: Run tests**

Run: `pytest tests/api/test_skill_creator_dedup.py -v`
Expected: PASS (3 tests).

- [ ] **Step 6: Commit**

```bash
git add backend/api/views_skill_creator.py backend/tests/api/test_skill_creator_dedup.py
git commit -m "feat(api): semantic dedup gate in POST /skills/ (Phase B Track A §6)"
```

---

## Task 13: Catalog query — tier filter + visibility

**Files:**
- Modify: `backend/api/views_skills.py` (`SkillCatalogViewSet.get_queryset`)
- Create: `backend/tests/api/test_skill_catalog_visibility.py`

- [ ] **Step 1: Write failing tests**

```python
# backend/tests/api/test_skill_catalog_visibility.py
import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from execution.models import SkillRelease


@pytest.fixture
def make_skill(db):
    def _make(**kwargs):
        defaults = {
            'name': 'probe',
            'version': 'v1',
            'oss_key': 'skills/probe/v1.tar.gz',
            'hivecore_type': SkillRelease.HivecoreType.KNOWLEDGE,
            'hivecore_tier': SkillRelease.HivecoreTier.WORKSHOP,
            'is_current': True,
            'is_public': True,
            'tier': SkillRelease.Tier.PRODUCTION,
        }
        defaults.update(kwargs)
        return SkillRelease.objects.create(**defaults)
    return _make


@pytest.mark.django_db
def test_catalog_excludes_experimental_tier(make_skill):
    """experimental tier must not appear in catalog list (Phase B §3.3)."""
    make_skill(name='exp-skill', version='v1', tier=SkillRelease.Tier.EXPERIMENTAL)
    make_skill(name='beta-skill', version='v1', tier=SkillRelease.Tier.BETA)
    make_skill(name='prod-skill', version='v1', tier=SkillRelease.Tier.PRODUCTION)

    User = get_user_model()
    u = User.objects.create_user(username='reader', password='x')
    client = APIClient()
    client.force_authenticate(user=u)

    resp = client.get('/api/v1/skills/?page_size=50')
    assert resp.status_code == 200
    names = {item['name'] for item in resp.json()['results']}
    assert 'beta-skill' in names
    assert 'prod-skill' in names
    assert 'exp-skill' not in names
```

- [ ] **Step 2: Run to verify failure**

Run: `pytest tests/api/test_skill_catalog_visibility.py -v`
Expected: FAIL — current catalog includes experimental.

- [ ] **Step 3: Edit catalog viewset**

Open `backend/api/views_skills.py`. Replace `get_queryset`:

```python
    def get_queryset(self):
        tenant = resolve_tenant(self.request)
        # Phase B §3.3: only beta + production are LLM-visible.
        # experimental = evaluating; retired = withdrawn.
        qs = SkillRelease.objects.filter(
            is_current=True,
            tier__in=[
                SkillRelease.Tier.BETA,
                SkillRelease.Tier.PRODUCTION,
            ],
        )
        if tenant is not None:
            # Public pool (is_public=True) + tenant's own private skills.
            qs = qs.filter(
                Q(is_public=True)
                | Q(created_by_tenant=tenant),
            )
        else:
            qs = qs.filter(is_public=True)
        names = self.request.query_params.getlist('name')
        if names:
            qs = qs.filter(name__in=names)
        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(
                Q(name__icontains=search)
                | Q(description_short__icontains=search)
            )
        return qs.order_by('name')
```

- [ ] **Step 4: Run tests**

Run: `pytest tests/api/test_skill_catalog_visibility.py -v`
Expected: PASS.

- [ ] **Step 5: Verify P-G.4 tests still pass**

Run: `pytest tests/api/test_skill_catalog_api.py -v`
Expected: PASS (no regression).

- [ ] **Step 6: Commit**

```bash
git add backend/api/views_skills.py backend/tests/api/test_skill_catalog_visibility.py
git commit -m "feat(api): catalog filters tier in (beta, production) + is_public union"
```

---

## Task 14: Data migration — demote P-G.5 auto-created production skills

**Files:**
- Create: `backend/execution/migrations/0026_data_demote_pg5_autocreated.py`

- [ ] **Step 1: Write migration**

```python
# backend/execution/migrations/0026_data_demote_pg5_autocreated.py
"""Demote any P-G.5-era auto-created skill from production → beta.

Before Phase B, container LLM auto-created skills were registered with
tier='production' (views_skill_creator.create() hard-coded). Now those
skills should re-enter the evaluation pipeline. We demote them to beta
(not experimental, because they may be in active use). Operator can
manually retire/promote based on quality_score after evaluate task runs.
"""
from django.db import migrations


def demote_autocreated(apps, schema_editor):
    SkillRelease = apps.get_model('execution', 'SkillRelease')
    # Heuristic: platform skills (no author, no tenant) at tier=production
    # AND name not in the bootstrap-known list = P-G.5 auto-created.
    bootstrap_names = {'django-orm-basics', 'python-rest-best-practices'}
    qs = (
        SkillRelease.objects
        .filter(author_user__isnull=True, created_by_tenant__isnull=True)
        .filter(tier='production')
        .exclude(name__in=bootstrap_names)
    )
    for rel in qs:
        rel.tier = 'beta'
        rel.save(update_fields=['tier'])


def restore_autocreated(apps, schema_editor):
    """Reverse: restore to production. WARNING: lossy if the rows were
    legitimately created at beta after this migration."""
    SkillRelease = apps.get_model('execution', 'SkillRelease')
    bootstrap_names = {'django-orm-basics', 'python-rest-best-practices'}
    qs = (
        SkillRelease.objects
        .filter(author_user__isnull=True, created_by_tenant__isnull=True)
        .filter(tier='beta')
        .exclude(name__in=bootstrap_names)
    )
    for rel in qs:
        rel.tier = 'production'
        rel.save(update_fields=['tier'])


class Migration(migrations.Migration):
    dependencies = [
        ('execution', '0025_llmconfig_dashscope_embedding'),
    ]
    operations = [
        migrations.RunPython(demote_autocreated, restore_autocreated),
    ]
```

- [ ] **Step 2: Run migration**

Run: `python manage.py migrate execution`
Expected: applies 0026.

- [ ] **Step 3: Smoke test in shell**

Run:
```bash
python manage.py shell -c "
from execution.models import SkillRelease
print('production count:', SkillRelease.objects.filter(tier='production').count())
print('beta count:', SkillRelease.objects.filter(tier='beta').count())
"
```
Expected: matches the deploy notes (production = bootstrap-known + manual, beta = auto-created demoted).

- [ ] **Step 4: Commit**

```bash
git add backend/execution/migrations/0026_data_demote_pg5_autocreated.py
git commit -m "feat(execution): demote P-G.5 auto-created production skills to beta"
```

---

## Task 15: Celery task — evaluate_skill_release_task

**Files:**
- Modify: `backend/orchestration/tasks.py` (append new shared_task)
- Create: `backend/tests/orchestration/test_evaluate_skill_task.py`

- [ ] **Step 1: Write failing test**

```python
# backend/tests/orchestration/test_evaluate_skill_task.py
from unittest.mock import patch
import pytest


@pytest.mark.django_db
def test_evaluate_task_promotes_when_score_above_threshold():
    """Score >= 0.6 → tier flips to beta, evaluation_failure cleared."""
    from execution.models import SkillRelease
    rel = SkillRelease.objects.create(
        name='probe-x',
        version='v1',
        oss_key='skills/probe-x/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
        is_public=True,
        is_current=True,
        tier=SkillRelease.Tier.EXPERIMENTAL,
    )

    with patch(
        'orchestration.composer.skill_judge.run_quality_judge_sync',
        return_value=(0.72, 'Good quality.'),
    ):
        from orchestration.tasks import evaluate_skill_release_task
        evaluate_skill_release_task.run(rel.id)

    rel.refresh_from_db()
    assert rel.quality_score == pytest.approx(0.72)
    assert rel.tier == SkillRelease.Tier.BETA
    assert rel.evaluation_failure == ''


@pytest.mark.django_db
def test_evaluate_task_keeps_experimental_when_score_low():
    """Score < 0.6 → tier stays experimental, failure reason recorded."""
    from execution.models import SkillRelease
    rel = SkillRelease.objects.create(
        name='low-quality',
        version='v1',
        oss_key='skills/low-quality/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
        is_public=True,
        is_current=True,
        tier=SkillRelease.Tier.EXPERIMENTAL,
    )

    with patch(
        'orchestration.composer.skill_judge.run_quality_judge_sync',
        return_value=(0.45, 'Body lacks actionable steps.'),
    ):
        from orchestration.tasks import evaluate_skill_release_task
        evaluate_skill_release_task.run(rel.id)

    rel.refresh_from_db()
    assert rel.quality_score == pytest.approx(0.45)
    assert rel.tier == SkillRelease.Tier.EXPERIMENTAL
    assert 'actionable' in rel.evaluation_failure


@pytest.mark.django_db
def test_evaluate_task_skips_when_already_promoted():
    """If tier is already beta/production (e.g. operator promoted), skip."""
    from execution.models import SkillRelease
    rel = SkillRelease.objects.create(
        name='already-promoted',
        version='v1',
        oss_key='skills/already-promoted/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
        is_public=True,
        is_current=True,
        tier=SkillRelease.Tier.BETA,
    )

    with patch(
        'orchestration.composer.skill_judge.run_quality_judge_sync',
    ) as mock_judge:
        from orchestration.tasks import evaluate_skill_release_task
        evaluate_skill_release_task.run(rel.id)
        mock_judge.assert_not_called()
```

- [ ] **Step 2: Run to verify failure**

Run: `pytest tests/orchestration/test_evaluate_skill_task.py -v`
Expected: FAIL — `evaluate_skill_release_task` not defined.

- [ ] **Step 3: Add Celery task**

Append to `backend/orchestration/tasks.py`:

```python
# ---------------------------------------------------------------------------
# Phase B Track C: skill quality evaluation (Section 6.4)
# ---------------------------------------------------------------------------

@shared_task(bind=True, max_retries=3, default_retry_delay=60, time_limit=120, soft_time_limit=100)
def evaluate_skill_release_task(self, skill_release_id: int):
    """Run LLM-as-judge quality evaluation and promote tier if passing.

    Idempotent: skips if SkillRelease.tier is no longer experimental.
    """
    import logging
    from django.utils import timezone
    from execution.models import SkillRelease
    from orchestration.composer.skill_judge import run_quality_judge_sync

    logger = logging.getLogger(__name__)

    try:
        rel = SkillRelease.objects.get(id=skill_release_id)
    except SkillRelease.DoesNotExist:
        logger.warning('[evaluate-skill] %s not found, skipping', skill_release_id)
        return

    if rel.tier != SkillRelease.Tier.EXPERIMENTAL:
        logger.info(
            '[evaluate-skill] %s already %s, skip', rel.name, rel.tier,
        )
        return

    try:
        score, reason = run_quality_judge_sync(rel)
    except Exception as exc:  # noqa: BLE001
        logger.warning('[evaluate-skill] judge errored on %s: %s', rel.name, exc)
        raise self.retry(exc=exc)

    rel.quality_score = score
    rel.evaluated_at = timezone.now()
    if score >= 0.6:
        rel.evaluation_failure = ''
        rel.save(update_fields=['quality_score', 'evaluated_at', 'evaluation_failure'])
        rel.promote(to_tier=SkillRelease.Tier.BETA)
        logger.info(
            '[evaluate-skill] %s promoted to beta (score=%.2f)', rel.name, score,
        )
    else:
        rel.evaluation_failure = reason
        rel.save(update_fields=['quality_score', 'evaluated_at', 'evaluation_failure'])
        logger.info(
            '[evaluate-skill] %s failed: score=%.2f reason=%s',
            rel.name, score, reason,
        )
```

- [ ] **Step 4: Run tests**

Run: `pytest tests/orchestration/test_evaluate_skill_task.py -v`
Expected: PASS (3 tests).

- [ ] **Step 5: Commit**

```bash
git add backend/orchestration/tasks.py backend/tests/orchestration/test_evaluate_skill_task.py
git commit -m "feat(orchestration): evaluate_skill_release_task Celery (Phase B §6.4)"
```

---

## Task 16: Orchestrator handles 409 SEMANTIC_DUPLICATE in R4 tool loop

**Files:**
- Modify: `backend/orchestration/container_orchestrator.py` (around line 9821 where `trigger_skill_creation` is invoked; the resulting 409 response surfaces to LLM via tool_result)

- [ ] **Step 1: Find current 409 handling path**

Look at `backend/orchestration/composer/skill_creator_trigger.py:214` where it says "409 (duplicate) handled the same as any other failure". This is what we need to extend.

Run: `grep -n "409\|SEMANTIC_DUPLICATE\|duplicate_or_similar" backend/orchestration/composer/skill_creator_trigger.py`
Expected: see existing 409 handling.

- [ ] **Step 2: Write failing test**

```python
# backend/tests/composer/test_skill_creator_trigger.py — append
from unittest.mock import MagicMock, patch
import pytest


def test_trigger_skill_creation_propagates_semantic_duplicate():
    """When POST /skills/ returns 409 with SEMANTIC_DUPLICATE code, the spec
    should appear in the 'failed' list with the dedup verdict payload."""
    from orchestration.composer.skill_creator_trigger import trigger_skill_creation

    api_client = MagicMock()
    fake_resp = MagicMock()
    fake_resp.status_code = 409
    fake_resp.json.return_value = {
        'error': 'duplicate_or_similar',
        'code': 'SEMANTIC_DUPLICATE',
        'similar_to': {'name': 'django-rest-best-practices', 'version': 'v1'},
        'judge_reason': 'overlap',
    }
    api_client.post.return_value = fake_resp

    creator = MagicMock()
    creator.create_bundle.return_value = '/tmp/bundle_dir'

    with patch('orchestration.composer.skill_creator_trigger.upload_skill_bundle',
               return_value=True):
        with patch('orchestration.composer.skill_creator_trigger.pack_skill_bundle',
                   return_value=(b'bytes', 'a' * 64)):
            import asyncio
            result = asyncio.run(trigger_skill_creation(
                api_client=api_client,
                specs=[{'name': 'django-rest-fancy',
                        'reason': 'building Django REST API',
                        'requested_by_agents': ['Agent-1']}],
                creator=creator,
            ))

    assert len(result['failed']) == 1
    failed = result['failed'][0]
    assert failed['name'] == 'django-rest-fancy'
    assert failed['reason'] == 'SEMANTIC_DUPLICATE'
    assert failed['similar_to']['name'] == 'django-rest-best-practices'
```

- [ ] **Step 3: Run to verify failure**

Run: `pytest tests/composer/test_skill_creator_trigger.py::test_trigger_skill_creation_propagates_semantic_duplicate -v`
Expected: FAIL — current handling does not surface SEMANTIC_DUPLICATE structure.

- [ ] **Step 4: Edit skill_creator_trigger.py**

Open `backend/orchestration/composer/skill_creator_trigger.py`. Find the block around line 214 (search `# 409 (duplicate)`). Replace the existing 409 branch with:

```python
                if resp.status_code == 409:
                    # Two flavors: P-G.5 P1 (name collision) and Phase B
                    # SEMANTIC_DUPLICATE (cosine + LLM-judge).
                    try:
                        body = resp.json()
                    except Exception:
                        body = {}

                    if body.get('code') == 'SEMANTIC_DUPLICATE':
                        failed.append({
                            'name': spec_name,
                            'reason': 'SEMANTIC_DUPLICATE',
                            'similar_to': body.get('similar_to', {}),
                            'judge_reason': body.get('judge_reason', ''),
                            'suggestion': body.get('suggestion', ''),
                            'requested_by_agents': list(requesters),
                        })
                        logger.info(
                            '[skill-create] %s rejected: SEMANTIC_DUPLICATE '
                            'similar_to=%s',
                            spec_name, body.get('similar_to', {}).get('name'),
                        )
                    else:
                        # Plain name collision (P-G.5 P1)
                        failed.append({
                            'name': spec_name,
                            'reason': 'name collision',
                            'detail': body,
                            'requested_by_agents': list(requesters),
                        })
                        logger.info(
                            '[skill-create] %s rejected: name collision', spec_name,
                        )
                    continue
```

(Make sure variable names `spec_name`, `requesters`, `failed` match the existing function — adjust to fit, but keep the SEMANTIC_DUPLICATE structure intact.)

- [ ] **Step 5: Verify the orchestrator surfaces this back to R4 LLM**

Open `backend/orchestration/container_orchestrator.py`. Locate the block that calls `trigger_skill_creation` (around line 9853 — `create_result = await trigger_skill_creation(...)`). Confirm that the `failed` list is included in tool_result content that goes back to the LLM in the next iteration of `_call_agent_plan_tool`.

Run: `grep -n "failed_create_skills\|create_result\['failed'\]\|create_result.get" backend/orchestration/container_orchestrator.py | head -10`
Expected: see at least one reference where `failed` is included in the round_result or tool_result.

If the failed-list is not surfaced into the next `tool_result`, add a snippet right after the `create_result = await trigger_skill_creation(...)` call:

```python
                    # Phase B: surface SEMANTIC_DUPLICATE rejections so R4 LLM can
                    # adjust the plan in the next iteration (use catalog or rename).
                    semantic_dups = [
                        f for f in create_result.get('failed', [])
                        if f.get('reason') == 'SEMANTIC_DUPLICATE'
                    ]
                    if semantic_dups:
                        logger.info(
                            '[P-G.5] R4 SEMANTIC_DUPLICATE x%d:%s',
                            len(semantic_dups),
                            ', '.join(
                                f"{d['name']}→{d.get('similar_to', {}).get('name')}"
                                for d in semantic_dups
                            ),
                        )
```

(This is logging only — the existing `_call_agent_plan_tool` loop already sends `create_result` back to the LLM as part of round metadata.)

- [ ] **Step 6: Run tests**

Run: `pytest tests/composer/test_skill_creator_trigger.py -v`
Expected: PASS.

Also run: `pytest tests/orchestration/ -v -k "not (e2e or real_api)"` for regression.
Expected: no new failures.

- [ ] **Step 7: Commit**

```bash
git add backend/orchestration/composer/skill_creator_trigger.py \
        backend/orchestration/container_orchestrator.py \
        backend/tests/composer/test_skill_creator_trigger.py
git commit -m "feat(orchestration): SEMANTIC_DUPLICATE propagates to R4 LLM tool loop"
```

---

## Task 17: Tier state machine test

**Files:**
- Create: `backend/tests/execution/test_skill_tier_state_machine.py`

- [ ] **Step 1: Write test**

```python
# backend/tests/execution/test_skill_tier_state_machine.py
import pytest
from execution.models import SkillRelease


@pytest.fixture
def make_skill(db):
    def _make(**kwargs):
        defaults = {
            'name': 'fsm-probe',
            'version': 'v1',
            'oss_key': 'skills/fsm-probe/v1.tar.gz',
            'hivecore_type': SkillRelease.HivecoreType.KNOWLEDGE,
            'hivecore_tier': SkillRelease.HivecoreTier.WORKSHOP,
            'is_current': True,
            'is_public': True,
            'tier': SkillRelease.Tier.EXPERIMENTAL,
        }
        defaults.update(kwargs)
        return SkillRelease.objects.create(**defaults)
    return _make


@pytest.mark.django_db
def test_promote_experimental_to_beta(make_skill):
    rel = make_skill(name='exp-skill')
    assert rel.tier == SkillRelease.Tier.EXPERIMENTAL
    rel.promote(to_tier=SkillRelease.Tier.BETA)
    rel.refresh_from_db()
    assert rel.tier == SkillRelease.Tier.BETA
    assert rel.is_current is True


@pytest.mark.django_db
def test_promote_beta_to_production(make_skill):
    rel = make_skill(name='beta-skill', tier=SkillRelease.Tier.BETA)
    rel.promote(to_tier=SkillRelease.Tier.PRODUCTION)
    rel.refresh_from_db()
    assert rel.tier == SkillRelease.Tier.PRODUCTION


@pytest.mark.django_db
def test_one_current_per_name_tier(make_skill):
    """Promote demotes any previous is_current=True in target tier."""
    old = make_skill(name='upgradable-skill', version='v1',
                     tier=SkillRelease.Tier.PRODUCTION, is_current=True)
    new = make_skill(name='upgradable-skill', version='v2',
                     tier=SkillRelease.Tier.EXPERIMENTAL, is_current=True)

    new.promote(to_tier=SkillRelease.Tier.PRODUCTION)

    old.refresh_from_db()
    new.refresh_from_db()
    assert new.tier == SkillRelease.Tier.PRODUCTION
    assert new.is_current is True
    # The old version was either demoted (still is_current within its tier)
    # or the new version "moved over" — the constraint is one is_current=True
    # per (name, tier).
    productions = SkillRelease.objects.filter(
        name='upgradable-skill',
        tier=SkillRelease.Tier.PRODUCTION,
        is_current=True,
    )
    assert productions.count() == 1
    assert productions.first().pk == new.pk
```

- [ ] **Step 2: Run**

Run: `pytest tests/execution/test_skill_tier_state_machine.py -v`
Expected: PASS (3 tests). `promote()` already exists in the model — these are regression / contract tests for the post-Phase B state machine.

- [ ] **Step 3: Commit**

```bash
git add backend/tests/execution/test_skill_tier_state_machine.py
git commit -m "test(execution): tier state machine experimental→beta→production"
```

---

## Task 18: Fixture corpus from V2/V3 brainstorm probe

**Files:**
- Create: `backend/tests/fixtures/skill_dedup_corpus.json`

- [ ] **Step 1: Materialise corpus**

```json
{
  "skills": [
    {"name": "acceptance",
     "description_short": "项目验收验证规范 — 禁止编造、要求证据链、多人协作专项检查",
     "hivecore_type": "workflow",
     "for_templates": []},
    {"name": "django_rest",
     "description_short": "Django REST API 开发指引",
     "hivecore_type": "knowledge",
     "for_templates": ["code-backend"]},
    {"name": "react_spa",
     "description_short": "React 单页应用开发最佳实践",
     "hivecore_type": "knowledge",
     "for_templates": ["code-frontend"]},
    {"name": "tailwind_css",
     "description_short": "Tailwind CSS 样式开发规范",
     "hivecore_type": "knowledge",
     "for_templates": ["code-frontend"]},
    {"name": "self_verification",
     "description_short": "交付前自我验证 — 要求开发者 Agent 在交付代码前必须实际运行并验证其正确性",
     "hivecore_type": "gates",
     "for_templates": []},
    {"name": "django-orm-basics",
     "description_short": "Use when working with Django ORM models, querysets, migrations.",
     "hivecore_type": "knowledge",
     "for_templates": ["code-backend"]},
    {"name": "python-rest-best-practices",
     "description_short": "Use when designing or reviewing Python REST API endpoints regardless of framework.",
     "hivecore_type": "knowledge",
     "for_templates": ["code-backend"]},
    {"name": "django-rest-framework-guide",
     "description_short": "Use when building REST APIs in Django using DRF — viewsets, serializers, permissions, routing",
     "hivecore_type": "knowledge",
     "for_templates": ["code-backend"]},
    {"name": "delivery-verification-checklist",
     "description_short": "Use when verifying project delivery — require evidence chain, no fabrication, multi-party sign-off",
     "hivecore_type": "workflow",
     "for_templates": []},
    {"name": "agent-output-self-test",
     "description_short": "Use when an agent finishes a task — must execute code locally to verify correctness before commit",
     "hivecore_type": "gates",
     "for_templates": []},
    {"name": "react-frontend-best-practices",
     "description_short": "Use when building React single-page applications — component structure, state mgmt, routing",
     "hivecore_type": "knowledge",
     "for_templates": ["code-frontend"]},
    {"name": "tailwindcss-styling-conventions",
     "description_short": "Use when styling with Tailwind CSS — utility class organization, custom theme tokens",
     "hivecore_type": "knowledge",
     "for_templates": ["code-frontend"]},
    {"name": "fastapi-async",
     "description_short": "Use when implementing async endpoints in FastAPI — async def routes, async dependencies",
     "hivecore_type": "knowledge",
     "for_templates": ["code-backend"]},
    {"name": "fastapi-sse-helper",
     "description_short": "Use when adding Server-Sent Events streaming endpoints to a FastAPI app",
     "hivecore_type": "knowledge",
     "for_templates": ["code-backend"]},
    {"name": "fastapi-stream-utils",
     "description_short": "Use when building streaming responses in FastAPI — StreamingResponse, async generators",
     "hivecore_type": "knowledge",
     "for_templates": ["code-backend"]},
    {"name": "prompt-injection-defense",
     "description_short": "Use when accepting untrusted text as part of an LLM prompt — sanitization, system prompt isolation",
     "hivecore_type": "gates",
     "for_templates": ["code-backend"]},
    {"name": "output-toxicity-filter",
     "description_short": "Use when LLM output may contain unsafe content — classifier, refusal rewriting",
     "hivecore_type": "gates",
     "for_templates": ["code-backend"]}
  ],
  "expected_duplicates": [
    ["django_rest", "django-rest-framework-guide",
     "C1 LLM 换皮:中文 vs 英文同一 skill"],
    ["acceptance", "delivery-verification-checklist",
     "C2 LLM 换皮:zh→en paraphrase"],
    ["self_verification", "agent-output-self-test",
     "C3 LLM 换皮:zh→en + 改 framing"],
    ["react_spa", "react-frontend-best-practices",
     "C4 LLM 换皮:zh→en SPA"],
    ["tailwind_css", "tailwindcss-styling-conventions",
     "C5 LLM 换皮:连写 vs 分写"],
    ["fastapi-sse-helper", "fastapi-stream-utils",
     "SSE ⊂ streaming"]
  ],
  "expected_non_duplicates": [
    ["prompt-injection-defense", "output-toxicity-filter",
     "都是 gates+safety,但输入 vs 输出 — LLM-judge 必须判 not-dup"],
    ["django_rest", "python-rest-best-practices",
     "框架特化 vs 通用 — LLM-judge 必须判 not-dup"],
    ["django_rest", "tailwind_css",
     "BE vs FE,pre-filter 应排除"]
  ]
}
```

- [ ] **Step 2: Verify JSON parses**

Run: `python -c "import json; print(len(json.load(open('backend/tests/fixtures/skill_dedup_corpus.json'))['skills']))"`
Expected: `17`.

- [ ] **Step 3: Commit**

```bash
mkdir -p backend/tests/fixtures
git add backend/tests/fixtures/skill_dedup_corpus.json
git commit -m "test(fixtures): brainstorm V2/V3 dedup corpus (17 skills, 6 dup + 3 nondup pairs)"
```

---

## Task 19: Performance bench script

**Files:**
- Create: `backend/scripts/bench_skill_dedup.py`

- [ ] **Step 1: Create bench**

```python
# backend/scripts/bench_skill_dedup.py
"""Performance benchmark for the dedup pipeline (Phase B Section 7.5).

Seeds 10k synthetic SkillRelease + embeddings, runs 1000 check_duplicate
invocations, reports p50/p95/p99 for each stage.

Run with the live DashScope key configured in LLMConfig — the LLM-judge
calls are expensive. Use --skip-judge to bench only the pre-filter +
embedding stages (zero-cost subset).
"""
from __future__ import annotations

import argparse
import os
import random
import statistics
import string
import sys
import time
from typing import Any

import django

# Bootstrap Django
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'backend.settings')
django.setup()

from execution.models import SkillRelease  # noqa: E402

HIVECORE_TYPES = [
    SkillRelease.HivecoreType.PERSONA,
    SkillRelease.HivecoreType.KNOWLEDGE,
    SkillRelease.HivecoreType.WORKFLOW,
    SkillRelease.HivecoreType.TOOLS,
    SkillRelease.HivecoreType.GATES,
    SkillRelease.HivecoreType.MEMORY,
    SkillRelease.HivecoreType.COLLABORATION,
    SkillRelease.HivecoreType.PERSONA_MODIFIER,
]
TEMPLATE_SETS = [
    [], ['code-backend'], ['code-frontend'],
    ['code-backend', 'code-frontend'],
]


def random_name() -> str:
    return 'bench-' + ''.join(random.choices(string.ascii_lowercase, k=12))


def seed_skills(n: int) -> None:
    print(f'seeding {n} synthetic SkillRelease rows...')
    for i in range(n):
        SkillRelease.objects.create(
            name=random_name(),
            version='v1',
            oss_key=f'bench/{i}.tar.gz',
            hivecore_type=random.choice(HIVECORE_TYPES),
            hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
            for_templates=random.choice(TEMPLATE_SETS),
            is_public=True,
            is_current=True,
            tier=SkillRelease.Tier.PRODUCTION,
            description_short=f'Use when working on synthetic task {i}.',
        )
        if (i + 1) % 1000 == 0:
            print(f'  seeded {i + 1}/{n}')


def bench_pre_filter(n_iters: int) -> dict[str, float]:
    from orchestration.composer.skill_dedup import candidate_skills_for_dedup
    times = []
    for _ in range(n_iters):
        meta = {
            'hivecore_type': random.choice(HIVECORE_TYPES),
            'for_templates': random.choice(TEMPLATE_SETS),
        }
        t0 = time.perf_counter()
        list(candidate_skills_for_dedup(meta))  # force evaluate
        times.append((time.perf_counter() - t0) * 1000)
    return {
        'p50': statistics.median(times),
        'p95': statistics.quantiles(times, n=20)[18],
        'p99': statistics.quantiles(times, n=100)[98],
    }


def bench_cosine_search(n_iters: int) -> dict[str, float]:
    from execution.services.skill_embedding import search_similar_skills_sync
    # Need real candidate doc_ids — pull a sample
    docs = list(
        SkillRelease.objects
        .filter(is_public=True, is_current=True)
        .values_list('name', 'version')[:100]
    )
    candidate_ids = [f'{n}@{v}' for n, v in docs]
    fake_query = [0.01] * 2048
    times = []
    for _ in range(n_iters):
        t0 = time.perf_counter()
        search_similar_skills_sync(
            query_embedding=fake_query,
            candidate_doc_ids=candidate_ids,
            limit=1,
            score_threshold=0.0,  # bench raw cosine, not real threshold
        )
        times.append((time.perf_counter() - t0) * 1000)
    return {
        'p50': statistics.median(times),
        'p95': statistics.quantiles(times, n=20)[18],
        'p99': statistics.quantiles(times, n=100)[98],
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--n-skills', type=int, default=10000)
    parser.add_argument('--n-iters', type=int, default=1000)
    parser.add_argument('--seed-only', action='store_true')
    parser.add_argument('--no-seed', action='store_true')
    args = parser.parse_args()

    if not args.no_seed:
        seed_skills(args.n_skills)
    if args.seed_only:
        return

    pre = bench_pre_filter(args.n_iters)
    cos = bench_cosine_search(args.n_iters)

    print('\n=== pre-filter (categorical SQL) ===')
    print(f'  p50: {pre["p50"]:.2f} ms')
    print(f'  p95: {pre["p95"]:.2f} ms   (target < 50 ms)')
    print(f'  p99: {pre["p99"]:.2f} ms')

    print('\n=== cosine search (pgvector HNSW) ===')
    print(f'  p50: {cos["p50"]:.2f} ms')
    print(f'  p95: {cos["p95"]:.2f} ms   (target < 30 ms)')
    print(f'  p99: {cos["p99"]:.2f} ms')

    if pre['p95'] > 50:
        print('\n⚠️  pre-filter p95 exceeds target — consider adding GIN index on for_templates (F1)')
    if cos['p95'] > 30:
        print('⚠️  cosine search p95 exceeds target — check HNSW ef_search and table bloat')


if __name__ == '__main__':
    main()
```

- [ ] **Step 2: Smoke compile**

Run: `python backend/scripts/bench_skill_dedup.py --help`
Expected: argparse help printed.

- [ ] **Step 3: Commit**

```bash
git add backend/scripts/bench_skill_dedup.py
git commit -m "test(perf): bench_skill_dedup.py 10k catalog scale benchmark"
```

> **Deploy note:** Actual bench run happens before T1 deploy, on staging RDS. Not on local dev.

---

## Task 20: e2e staging probe script

**Files:**
- Create: `backend/scripts/probe_skill_dedup_e2e.sh`

- [ ] **Step 1: Create script**

```bash
#!/usr/bin/env bash
# backend/scripts/probe_skill_dedup_e2e.sh
# Phase B Track A end-to-end probe.
#
# Triggers a P-G.5 round designed to make the LLM want to auto-create a
# skill that semantically duplicates an existing catalog entry. Reads the
# ECI orchestrator log and verifies:
#   [skill-dedup] 409 SEMANTIC_DUPLICATE ...
#   [P-G.5] R4 SEMANTIC_DUPLICATE ...
#   evaluate_skill_release_task fires for any skill that DID get created
#   tier transitions from experimental → beta within ~30 s

set -euo pipefail

STAGING_USER="${STAGING_USER:-15312909181}"
PROBE_PROMPT="${PROBE_PROMPT:-用 Django 实现一个 REST API,需要分页、序列化器、权限控制。}"
STAGING_API="https://testapi.yisuitec.com"

echo ">>> Triggering staging round as user $STAGING_USER"
echo "    Prompt: $PROBE_PROMPT"
echo ""
echo "Expected LLM behavior:"
echo "  1. lookup_skills should find 'django-rest-best-practices' in catalog"
echo "  2. R4 plan should set source=catalog with that name"
echo "  3. If LLM instead tries source=create with a similar name,"
echo "     the dedup gate fires → 409 SEMANTIC_DUPLICATE"
echo "  4. R4 retry must adjust source=catalog"
echo ""
echo "After round completes, log analysis:"
echo "  ssh aliyun-staging 'journalctl -u hivecore-celery -n 200 | grep evaluate-skill'"
echo "  ssh aliyun-staging '<find round ECI container ID via DB lookup>'"
echo "  ssh aliyun-staging 'aliyun eci DescribeContainerLog --ContainerGroupId <ID> --ContainerName orchestrator | grep -E \"(skill-dedup|P-G.5 R4|evaluate-skill)\"'"
echo ""
echo "Manual verification checklist (after round completes):"
echo "  [ ] orchestrator log contains '[skill-dedup] check_duplicate ...'"
echo "  [ ] orchestrator log contains either:"
echo "        - 'cosine=0.X (above 0.55)' AND LLM-judge result"
echo "        - 'no candidate after categorical pre-filter'"
echo "        - 'embedding cosine below 0.55 threshold'"
echo "  [ ] If any new skill registered: 'evaluate-skill X promoted to beta (score=...)'"
echo "  [ ] DB: SkillRelease.objects.latest('id').tier == 'beta'"
echo ""
echo "(This script does not auto-execute the round trigger — use the"
echo " existing chat_tasks API or staging UI to start a round as $STAGING_USER.)"
```

- [ ] **Step 2: Make executable**

Run: `chmod +x backend/scripts/probe_skill_dedup_e2e.sh`

- [ ] **Step 3: Smoke**

Run: `bash backend/scripts/probe_skill_dedup_e2e.sh`
Expected: prints the verification checklist, exit code 0.

- [ ] **Step 4: Commit**

```bash
git add backend/scripts/probe_skill_dedup_e2e.sh
git commit -m "test(e2e): staging probe script for dedup + evaluate pipeline"
```

---

## Task 21: Integration test (real API, nightly)

**Files:**
- Create: `backend/tests/integration/test_dedup_end_to_end.py`
- Create: `backend/tests/integration/__init__.py` (if missing)

- [ ] **Step 1: Ensure integration test dir exists**

Run: `mkdir -p backend/tests/integration && touch backend/tests/integration/__init__.py`

- [ ] **Step 2: Create test**

```python
# backend/tests/integration/test_dedup_end_to_end.py
"""End-to-end dedup integration test (real DashScope API, nightly only).

Marked @pytest.mark.real_api — default-skipped in normal CI; enabled
via DASHSCOPE_API_KEY in env + `pytest -m real_api`.
"""
from __future__ import annotations

import json
import os
import pathlib

import pytest


pytestmark = pytest.mark.real_api


@pytest.fixture(scope='module')
def corpus():
    fixture_path = pathlib.Path(__file__).parent.parent / 'fixtures' / 'skill_dedup_corpus.json'
    return json.loads(fixture_path.read_text(encoding='utf-8'))


def _ensure_skill(skill_dict):
    """Idempotent create."""
    from execution.models import SkillRelease
    rel, created = SkillRelease.objects.get_or_create(
        name=skill_dict['name'],
        version='v1-test',
        defaults={
            'oss_key': f"skills/{skill_dict['name']}/v1-test.tar.gz",
            'hivecore_type': skill_dict['hivecore_type'],
            'hivecore_tier': SkillRelease.HivecoreTier.WORKSHOP,
            'for_templates': skill_dict['for_templates'],
            'description_short': skill_dict['description_short'],
            'is_public': True,
            'is_current': True,
            'tier': SkillRelease.Tier.PRODUCTION,
        },
    )
    return rel


@pytest.mark.django_db
@pytest.mark.skipif(
    not os.environ.get('DASHSCOPE_API_KEY') and not os.environ.get('API_KEY'),
    reason='No real DashScope API key configured',
)
def test_dedup_catches_zh_to_en_paraphrase(corpus):
    """C2 from fixture: 'acceptance' ↔ 'delivery-verification-checklist'.
    Expected verdict: duplicate.
    """
    from orchestration.composer.skill_dedup import check_duplicate_sync
    from orchestration._coupling_estimator import _llm_client_and_model

    existing_dict = next(s for s in corpus['skills'] if s['name'] == 'acceptance')
    _ensure_skill(existing_dict)
    # Embed it
    from execution.services.skill_embedding import trigger_embed_skill
    from execution.models import SkillRelease
    rel = SkillRelease.objects.get(name='acceptance', version='v1-test')
    trigger_embed_skill(rel)
    import time; time.sleep(2)  # let background thread finish

    candidate_dict = next(s for s in corpus['skills']
                          if s['name'] == 'delivery-verification-checklist')
    client, model = _llm_client_and_model()
    result = check_duplicate_sync(
        new_skill_metadata={
            'name': candidate_dict['name'],
            'description_short': candidate_dict['description_short'],
            'hivecore_type': candidate_dict['hivecore_type'],
            'for_templates': candidate_dict['for_templates'],
        },
        judge_client=client,
        judge_model=model,
    )
    assert result['is_duplicate'] is True, f"Expected dup, got {result}"


@pytest.mark.django_db
@pytest.mark.skipif(
    not os.environ.get('DASHSCOPE_API_KEY') and not os.environ.get('API_KEY'),
    reason='No real DashScope API key configured',
)
def test_dedup_keeps_safety_triad_distinct(corpus):
    """Safety regression: prompt-injection ≠ output-toxicity even though
    cosine is high (~0.65 in V2 testing). LLM-judge must override."""
    from orchestration.composer.skill_dedup import check_duplicate_sync
    from orchestration._coupling_estimator import _llm_client_and_model

    existing_dict = next(s for s in corpus['skills']
                         if s['name'] == 'prompt-injection-defense')
    _ensure_skill(existing_dict)
    from execution.services.skill_embedding import trigger_embed_skill
    from execution.models import SkillRelease
    rel = SkillRelease.objects.get(name='prompt-injection-defense', version='v1-test')
    trigger_embed_skill(rel)
    import time; time.sleep(2)

    candidate_dict = next(s for s in corpus['skills']
                          if s['name'] == 'output-toxicity-filter')
    client, model = _llm_client_and_model()
    result = check_duplicate_sync(
        new_skill_metadata={
            'name': candidate_dict['name'],
            'description_short': candidate_dict['description_short'],
            'hivecore_type': candidate_dict['hivecore_type'],
            'for_templates': candidate_dict['for_templates'],
        },
        judge_client=client,
        judge_model=model,
    )
    assert result['is_duplicate'] is False, f"Expected not-dup, got {result}"
```

- [ ] **Step 3: Verify pytest mark registered**

Open or create `backend/pyproject.toml`'s `[tool.pytest.ini_options]` section. Add:

```toml
markers = [
    "real_api: integration test hitting real DashScope/Anthropic API (slow, costs $)",
]
```

(If markers already defined, append `real_api` to the list.)

- [ ] **Step 4: Smoke (skipping real_api by default)**

Run: `pytest tests/integration/test_dedup_end_to_end.py -v`
Expected: tests are collected but SKIPPED (no DASHSCOPE_API_KEY in CI).

- [ ] **Step 5: Commit**

```bash
git add backend/tests/integration/ backend/pyproject.toml
git commit -m "test(integration): real-API dedup integration tests (nightly)"
```

---

## Task 22: Full regression sweep

**Files:** none — verification only.

- [ ] **Step 1: Run all unit tests**

Run: `cd backend && pytest tests/ -v -m "not real_api"`
Expected: all PASS. Total ≥ existing P-G.4 + P-G.5 count + new Phase B tests (~15-20 added).

- [ ] **Step 2: Run pre-commit**

Run: `cd backend && pre-commit run --all-files`
Expected: PASS or fix lint issues immediately.

- [ ] **Step 3: Verify no Phase B regressions on existing flows**

```bash
pytest tests/api/test_skill_proposal_api.py -v
pytest tests/api/test_skill_catalog_api.py -v
pytest tests/api/test_skill_grants_api.py -v
pytest tests/composer/test_skill_proposal_builder.py -v
pytest tests/orchestration/test_phase_b2_two_branch.py -v
```
Expected: all PASS.

- [ ] **Step 4: No commit** (verification task).

---

## Self-Review

Going through the spec section by section and matching to Task IDs:

**§2 Range + slicing → Task 1, 2, 14 (data) ✓**
**§3 Data model is_public + quality_score + Tier → Task 1, 2 ✓**
**§3.4 Migrations 0024 / 0025 / 0026 → Task 1, 4, 14 ✓**
**§3.5 candidate_skills_for_dedup → Task 8 ✓**
**§4 Embedding switch + reembed → Task 3, 4, 5, 7 ✓**
**§4.4 skill_embedding sync service → Task 6 ✓**
**§4.5 pgvector raw SQL → Task 6 (search_similar_skills_sync) ✓**
**§5 dedup pipeline (3 stages) → Task 8 (pre-filter + check_duplicate) ✓**
**§5.2 + §5.3 LLM-judge → Task 9 ✓**
**§6 Track A 接入点 → Task 11, 12 ✓**
**§6.2 409 contract → Task 12 ✓**
**§6.3 R4 LLM retry path → Task 16 ✓**
**§6.4 Celery evaluate_skill_release_task → Task 15 ✓**
**§6.5 fail-open → Task 12 ✓**
**§6.6 现网 migration → Task 2, 14 ✓**
**§7 Test strategy → Task 6, 8, 9, 12, 13, 15, 17, 21 ✓**
**§7.4 fixture corpus → Task 18 ✓**
**§7.5 perf bench → Task 19 ✓**
**§8.1 切片 S1-S8 → Tasks cover all 8 ✓**
**§8.2 Deploy 顺序 → captured in task ordering + deploy notes in Task 5, 19 ✓**
**§8.3 Feature flags → Task 10 ✓**
**§8.4 Rollback → captured via SKILL_DEDUP_ENABLED in Task 10/12 ✓**
**§9 Risks/decisions → reference docs, no code task needed**

**Placeholder scan:** No TBD / TODO / "implement later" / vague "add error handling" without specifics. The serializer field handling in Task 11 Step 3 says "If the serializer uses … " — that's because the current serializer file structure depends on its current form; the implementer reads the file once and picks the right branch. Both branches are spelled out concretely. Acceptable.

**Type consistency:** `check_duplicate_sync`, `search_similar_skills_sync`, `embed_query_text_sync`, `trigger_embed_skill`, `evaluate_skill_release_task`, `run_quality_judge_sync`, `llm_judge_is_duplicate_sync` — names consistent across all tasks. `SKILL_PROFILE_COLLECTION = "__skill_profiles__"` introduced in Task 6 and referenced in Task 19's HNSW indexing assumption (correct table name).

**Spec coverage gap check:** None found. The `_call_agent_plan_tool` change is concentrated in Task 16 and consists of additive logging + verifying existing surfacing — main behavior change is in skill_creator_trigger.py which Task 16 covers explicitly.

Plan complete.
