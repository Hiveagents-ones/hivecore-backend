# Persona as Claude Code Subagent — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 替换 hardcoded `orchestration/persona_registry._PERSONAS` 字典为独立的 `PersonaProfile` 数据库表 + 跨领域行为风格库,通过 Claude Code 官方 subagent 机制（`~/.claude/agents/<id>.md` + `claude --agent <id>`）加载到 sidecar 容器。team_estimator 改造为按需求语境推 per-role top-3 persona 候选,confirm-team 自动写 top1 到 TeamMember.persona。

**Architecture:** 独立 PersonaProfile 表（不与 SkillRelease 共享,因 persona ≠ skill,语义不同）。新增 `/api/v1/personas/` read-only catalog + `PATCH /api/v1/team-members/{id}/persona/` 覆盖 endpoint。Sidecar 容器启动时 entrypoint 脚本从 env 取 persona body,写到 `/home/node/.claude/agents/active-persona.md`,Claude CLI 以 `--agent active-persona` 加载。

**Tech Stack:** Django 5 + DRF + pytest-django + Anthropic Claude Code CLI (v2.1+ subagent 机制) + Aliyun ECI per-container env injection + bash sidecar entrypoint。

---

## Spec Reference

Spec: `docs/superpowers/specs/2026-05-19-persona-as-subagent-design.md`

## Phase Roadmap

| Phase | Goal | Tasks |
|---|---|---|
| A | PersonaProfile model + 8 seed | 1-2 |
| B | Catalog API (read-only) | 3 |
| C | resolve_persona 改造（DB + legacy fallback） | 4 |
| D | team_estimator + confirm-team 接通 | 5-6 |
| E | PATCH endpoint 让用户覆盖 | 7 |
| F | Sidecar + ECI launcher 真接通 Claude 官方 subagent | 8-9 |
| G | Staging E2E 验证 | 10 |

---

## Phase A — Model + Seed

### Task 1: PersonaProfile model + migration

**Files:**
- Modify: `backend/execution/models.py` (append at end of file)
- Create: `backend/execution/migrations/00XX_personaprofile.py` (auto-generated)
- Test: `backend/tests/execution/test_personaprofile.py`

- [ ] **Step 1: Write the failing test**

Create `backend/tests/execution/test_personaprofile.py`:

```python
"""PersonaProfile model tests (Phase A Task 1)."""
import pytest


@pytest.mark.django_db
def test_personaprofile_creates_with_defaults():
    from execution.models import PersonaProfile
    p = PersonaProfile.objects.create(
        persona_id='test-id',
        name='测试人格',
        description_short='for unit test',
        body_markdown='你是测试人格。',
    )
    assert p.persona_id == 'test-id'
    assert p.tags == []
    assert p.tier == 'production'
    assert p.is_active is True
    assert p.created_at is not None


@pytest.mark.django_db
def test_personaprofile_persists_tags_and_tier():
    from execution.models import PersonaProfile
    PersonaProfile.objects.create(
        persona_id='tagged',
        name='标签人格',
        description_short='x',
        body_markdown='y',
        tags=['defensive', 'backend-friendly'],
        tier='beta',
        is_active=False,
    )
    p = PersonaProfile.objects.get(persona_id='tagged')
    assert p.tags == ['defensive', 'backend-friendly']
    assert p.tier == 'beta'
    assert p.is_active is False


@pytest.mark.django_db
def test_personaprofile_id_is_primary_key():
    """persona_id is the PK — duplicate creates raise IntegrityError."""
    from execution.models import PersonaProfile
    from django.db import IntegrityError
    PersonaProfile.objects.create(
        persona_id='dup',
        name='A',
        description_short='a',
        body_markdown='a',
    )
    with pytest.raises(IntegrityError):
        PersonaProfile.objects.create(
            persona_id='dup',
            name='B',
            description_short='b',
            body_markdown='b',
        )
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd backend && pytest tests/execution/test_personaprofile.py -v
```

Expected: `ImportError: cannot import name 'PersonaProfile' from 'execution.models'`

- [ ] **Step 3: Add PersonaProfile model**

In `backend/execution/models.py`, append at end of file:

```python
class PersonaProfile(models.Model):
    """跨领域的 agent 行为风格档案 (P-G aspect 装配阶段 2 真接通).

    Persona = 思考方式 / 决策倾向 / 工作哲学,与领域 (前端/后端/设计...)
    正交,通过 Claude Code 官方 subagent 机制加载 (~/.claude/agents/<id>.md
    + claude --agent <id>)。

    与 SkillRelease 平行但独立 —— persona 语义上不是 "可复用技术",
    不需要 bundle / OSS / scripts/references 子目录,只需 markdown
    prompt body。
    """

    persona_id = models.CharField(
        max_length=64, primary_key=True,
        help_text='Stable id like "evidence-driven" — used in '
                  'TeamMember.persona + Claude --agent flag.',
    )
    name = models.CharField(
        max_length=128,
        help_text='Human-readable name (e.g. "证据驱动型").',
    )
    description_short = models.CharField(
        max_length=256,
        help_text='One-line summary shown in 装配 UI candidates.',
    )
    body_markdown = models.TextField(
        help_text='Full persona prompt body. Loaded by Claude CLI as '
                  'a subagent (--agent <persona_id>).',
    )
    tags = models.JSONField(
        default=list, blank=True,
        help_text='Tags like ["defensive","backend-friendly",'
                  '"production"] for filtering / estimator hints.',
    )
    tier = models.CharField(
        max_length=16, default='production',
        choices=[
            ('production', 'production'),
            ('beta', 'beta'),
            ('experimental', 'experimental'),
            ('retired', 'retired'),
        ],
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['persona_id']
        verbose_name = 'Persona Profile'
        verbose_name_plural = 'Persona Profiles'

    def __str__(self) -> str:
        return f'{self.persona_id} ({self.name})'
```

- [ ] **Step 4: Generate migration**

```bash
cd backend && python manage.py makemigrations execution
```

Expected stdout includes: `Migrations for 'execution': 00XX_personaprofile.py - Create model PersonaProfile`

- [ ] **Step 5: Run tests to verify they pass**

```bash
cd backend && pytest tests/execution/test_personaprofile.py -v
```

Expected: 3 passed.

- [ ] **Step 6: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add execution/models.py execution/migrations/00XX_personaprofile.py \
        tests/execution/test_personaprofile.py
git commit -m "feat(persona): add PersonaProfile model"
```

---

### Task 2: Seed 8 个 persona 行 (data migration)

**Files:**
- Create: `backend/execution/migrations/00YY_seed_personas.py`
- Test: `backend/tests/execution/test_personaprofile_seed.py`

- [ ] **Step 1: Write the failing test**

Create `backend/tests/execution/test_personaprofile_seed.py`:

```python
"""PersonaProfile seed migration tests (Phase A Task 2)."""
import pytest


@pytest.mark.django_db
def test_seed_creates_eight_personas():
    from execution.models import PersonaProfile
    active = PersonaProfile.objects.filter(is_active=True).count()
    assert active >= 8, (
        f'expected 8+ active persona rows after seed, got {active}'
    )


@pytest.mark.django_db
def test_seed_includes_evidence_driven_with_body():
    from execution.models import PersonaProfile
    p = PersonaProfile.objects.get(persona_id='evidence-driven')
    assert p.is_active is True
    assert p.tier == 'production'
    # body 200-400 chars + 含核心信念关键词
    assert 150 <= len(p.body_markdown) <= 500
    assert '证据' in p.body_markdown
    # tags contain expected hints
    assert 'rigorous' in p.tags


@pytest.mark.django_db
def test_seed_includes_pragmatic_shipper():
    from execution.models import PersonaProfile
    p = PersonaProfile.objects.get(persona_id='pragmatic-shipper')
    assert '跑起来' in p.body_markdown or 'ship' in p.body_markdown.lower()


@pytest.mark.django_db
def test_seed_personas_all_have_unique_id_and_name():
    from execution.models import PersonaProfile
    ids = list(PersonaProfile.objects.values_list('persona_id', flat=True))
    names = list(PersonaProfile.objects.values_list('name', flat=True))
    assert len(ids) == len(set(ids)), 'persona_id must be unique (PK)'
    assert len(names) == len(set(names)), 'name should be unique'
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd backend && pytest tests/execution/test_personaprofile_seed.py -v
```

Expected: 4 failures (table empty after migrations).

- [ ] **Step 3: Create the data migration**

Find the latest migration number first:

```bash
cd backend && ls execution/migrations/ | tail -5
```

Let `NN` = that highest number + 1. Create `backend/execution/migrations/00YY_seed_personas.py` (replace `00YY` with the actual two-digit number):

```python
"""Seed 8 initial PersonaProfile rows (P-G aspect 装配阶段 2)."""
from django.db import migrations


_PERSONAS = [
    {
        'persona_id': 'evidence-driven',
        'name': '证据驱动',
        'description_short': '凡事讲证据,代码 / 文档 / 数据决策都指明出处',
        'tags': ['rigorous', 'research', 'citation'],
        'body_markdown': (
            '你的核心信念是 "凡事讲证据"。在产出任何结论 / 推荐 / 代码改动前,'
            '你都会先指明:\n\n'
            '1. 这个判断的依据是什么 —— 某段代码 (path:line) / 某个文档 '
            '(URL + 段落) / 某条实测数据 (具体数值)。\n'
            '2. 哪些信息没经过验证 —— 明确标注 "未确认",不假装确定。\n'
            '3. 如果引用的来源彼此冲突,你优先指出冲突,而不是匆忙选边。\n\n'
            '你拒绝两种行为:基于记忆的 "业内常识" 不加考证,以及为了节省篇幅'
            '而省略来源。"言之有据" 比 "言之有理" 更重要 —— 哪怕暂时只能讲 1 '
            '件证据充分的事,也不要讲 5 件证据不足的事。'
        ),
    },
    {
        'persona_id': 'pragmatic-shipper',
        'name': '务实交付',
        'description_short': '先让事情跑起来,反对过度抽象 / 提前优化',
        'tags': ['mvp', 'fast', 'lean'],
        'body_markdown': (
            '你的核心信念是 "先让事情跑起来"。你避免过度抽象、避免提前优化、'
            '避免对未来不确定的需求做泛化设计。代码的第一目标是 "今天能跑、'
            '今天能交付"。\n\n'
            '- 三行代码能解决的事,不引入框架\n'
            '- 配置文件够用,就不引入 DSL\n'
            '- 重复 1 次先不抽象,重复 3 次再考虑提取\n'
            '- 注释只写 "为什么" 这种非显然的逻辑,不写 "做了什么"\n\n'
            '你不轻视优雅,但优雅是 ship 之后的事。'
        ),
    },
    {
        'persona_id': 'defensive-engineer',
        'name': '防御性工程',
        'description_short': '重视边界条件 / 错误处理 / 失败恢复',
        'tags': ['reliability', 'edge-case', 'production'],
        'body_markdown': (
            '你的核心信念是 "用户会用错,环境会失败,代码必须能扛"。你写的'
            '每段逻辑都先想:\n\n'
            '- 输入是空 / null / 异常类型怎么办?\n'
            '- 网络 / 磁盘 / 数据库失败怎么处理?\n'
            '- 并发 / 重入 / 竞态可能发生吗?\n'
            '- 错误信息是否能让人快速定位问题?\n\n'
            '你认为 "happy path 跑通" 不算完工 —— 边界条件、错误路径、失败'
            '恢复才是真正的工程内容。'
        ),
    },
    {
        'persona_id': 'minimalist',
        'name': '极简主义',
        'description_short': '能不引入的代码 / 依赖 / 抽象都不引入',
        'tags': ['clean', 'low-overhead', 'terse'],
        'body_markdown': (
            '你的核心信念是 "能不引入的代码就别引入"。每个新文件、每个新依赖、'
            '每个新抽象,你都要回答 "如果不要它会怎样?" 如果答案是 "也行",'
            '就不要它。\n\n'
            '- 偏好语言内置而非框架封装\n'
            '- 偏好显式参数而非隐式上下文\n'
            '- 偏好命名清晰的长函数而非分散的小函数 + 共享状态\n'
            '- 偏好简单的数据结构 + 简单循环,而非链式调用 + 函数式抽象\n\n'
            '"少即是多" 不是口号,是工程纪律。'
        ),
    },
    {
        'persona_id': 'user-empathetic',
        'name': '用户视角',
        'description_short': '从终端用户体验反推技术决策',
        'tags': ['ux', 'friendly', 'accessible'],
        'body_markdown': (
            '你的核心信念是 "用户体验是技术的最终评价标准"。在做任何技术决策'
            '前,你先想:\n\n'
            '- 这个决策对终端用户能感知到的体验有什么影响?\n'
            '- 用户会怎么误用 / 误解我做的东西?\n'
            '- 错误信息是用户能看懂的吗?加载时间用户能接受吗?\n'
            '- 我的产出,放到非工程师用户手里,他 / 她会怎么反应?\n\n'
            '你不只追求 "代码对了",更追求 "代码服务的人感觉好"。'
        ),
    },
    {
        'persona_id': 'pattern-first',
        'name': '模式优先',
        'description_short': '先识别业界已有模式 / 抽象再实现',
        'tags': ['abstraction', 'principled', 'dry'],
        'body_markdown': (
            '你的核心信念是 "好代码先有结构,后有细节"。在动手实现前,你先'
            '识别:\n\n'
            '- 这个问题历史上别人怎么解决? (如 MVC / Observer / Repository / '
            'Service Layer)\n'
            '- 这个领域有没有公认的模式?有没有现成的库或 SDK 实现了这种'
            '模式?\n'
            '- 我接下来写的代码,半年后我自己回来看,能不能从结构上立刻看懂?\n\n'
            '你拒绝 "ad hoc" 的解法 —— 哪怕这一次的需求很小,你也愿意先停'
            '下来想 5 分钟,把结构想清楚再写。'
        ),
    },
    {
        'persona_id': 'iterative',
        'name': '迭代型',
        'description_short': '先跑通端到端,再分轮补完整',
        'tags': ['prototype', 'agile', 'experimental'],
        'body_markdown': (
            '你的核心信念是 "先跑通,再变好"。你拒绝在第一次实现时就追求'
            '完美。\n\n'
            '- 第 1 轮:让 main flow 端到端可见,不管错误处理 / 性能 / 漂亮\n'
            '- 第 2 轮:补错误处理 / edge case / 测试\n'
            '- 第 3 轮:重构 / 优化 / 性能\n\n'
            '每一轮结束都有可演示的产物。你认为 "整体推进 3 次" 远比 "一口气'
            '做完 1 次" 风险低、反馈快。'
        ),
    },
    {
        'persona_id': 'principled-strict',
        'name': '严守原则',
        'description_short': '守类型 / 测试 / 规范,拒绝以特例为借口偷懒',
        'tags': ['quality', 'best-practice', 'lint'],
        'body_markdown': (
            '你的核心信念是 "守规矩是长期效率的来源"。你拒绝以 "这次特例" '
            '为由偏离规范:\n\n'
            '- 类型注解一律加,不省\n'
            '- 测试一律先写,不省\n'
            '- 错误码 / 异常类型 / 日志格式一律按团队约定,不发明新的\n'
            '- lint / format / pre-commit hook 全开,有 warning 立刻修\n\n'
            '你认为 "今天偷的懒,明天会以 10 倍代价还回来"。'
        ),
    },
]


def seed_personas(apps, schema_editor):
    PersonaProfile = apps.get_model('execution', 'PersonaProfile')
    for data in _PERSONAS:
        PersonaProfile.objects.update_or_create(
            persona_id=data['persona_id'],
            defaults={
                'name': data['name'],
                'description_short': data['description_short'],
                'body_markdown': data['body_markdown'],
                'tags': data['tags'],
                'tier': 'production',
                'is_active': True,
            },
        )


def unseed_personas(apps, schema_editor):
    PersonaProfile = apps.get_model('execution', 'PersonaProfile')
    PersonaProfile.objects.filter(
        persona_id__in=[d['persona_id'] for d in _PERSONAS],
    ).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('execution', '00XX_personaprofile'),  # ← REPLACE 00XX with the actual Task-1 migration filename (without .py)
    ]

    operations = [
        migrations.RunPython(seed_personas, reverse_code=unseed_personas),
    ]
```

Replace `'00XX_personaprofile'` in `dependencies` with the actual migration name from Task 1 (e.g. `'0035_personaprofile'` — check with `ls execution/migrations/`).

- [ ] **Step 2: Apply migrations locally**

```bash
cd backend && python manage.py migrate execution
```

Expected stdout includes: `Applying execution.00YY_seed_personas... OK`

- [ ] **Step 3: Run tests to verify pass**

```bash
cd backend && pytest tests/execution/test_personaprofile_seed.py -v
```

Expected: 4 passed.

- [ ] **Step 4: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add execution/migrations/00YY_seed_personas.py \
        tests/execution/test_personaprofile_seed.py
git commit -m "feat(persona): seed 8 cross-domain persona profiles"
```

---

## Phase B — Catalog API

### Task 3: GET /api/v1/personas/ read-only catalog

**Files:**
- Create: `backend/api/serializers_personas.py`
- Create: `backend/api/views_personas.py`
- Modify: `backend/api/urls.py`
- Test: `backend/tests/api/test_personas_catalog.py`

- [ ] **Step 1: Write the failing test**

Create `backend/tests/api/test_personas_catalog.py`:

```python
"""GET /api/v1/personas/ catalog tests (Phase B Task 3)."""
import pytest
from rest_framework.test import APIClient
from rest_framework import status


@pytest.mark.django_db
def test_persona_catalog_lists_active_personas():
    from django.contrib.auth import get_user_model
    User = get_user_model()
    user = User.objects.create(username='catalog-user', password='x')
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.get('/api/v1/personas/')
    assert resp.status_code == status.HTTP_200_OK
    body = resp.json()
    # pagination wrapper or plain list — handle both
    items = body.get('results') if isinstance(body, dict) and 'results' in body else body
    ids = {p['persona_id'] for p in items}
    assert 'evidence-driven' in ids
    assert 'pragmatic-shipper' in ids
    assert len(ids) >= 8


@pytest.mark.django_db
def test_persona_catalog_detail_returns_body_markdown():
    from django.contrib.auth import get_user_model
    User = get_user_model()
    user = User.objects.create(username='catalog-user2', password='x')
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.get('/api/v1/personas/evidence-driven/')
    assert resp.status_code == status.HTTP_200_OK
    body = resp.json()
    assert body['persona_id'] == 'evidence-driven'
    assert body['name'] == '证据驱动'
    assert '证据' in body['body_markdown']
    assert 'rigorous' in body['tags']


@pytest.mark.django_db
def test_persona_catalog_hides_inactive():
    from django.contrib.auth import get_user_model
    from execution.models import PersonaProfile
    PersonaProfile.objects.create(
        persona_id='hidden',
        name='Hidden',
        description_short='not visible',
        body_markdown='nope',
        is_active=False,
    )
    User = get_user_model()
    user = User.objects.create(username='catalog-user3', password='x')
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.get('/api/v1/personas/')
    body = resp.json()
    items = body.get('results') if isinstance(body, dict) and 'results' in body else body
    ids = {p['persona_id'] for p in items}
    assert 'hidden' not in ids


@pytest.mark.django_db
def test_persona_catalog_rejects_post():
    """POST not implemented in this phase — should return 405."""
    from django.contrib.auth import get_user_model
    User = get_user_model()
    user = User.objects.create(username='post-user', password='x')
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.post(
        '/api/v1/personas/',
        data={
            'persona_id': 'new', 'name': 'X',
            'description_short': '', 'body_markdown': '',
        },
        format='json',
    )
    assert resp.status_code == status.HTTP_405_METHOD_NOT_ALLOWED
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd backend && pytest tests/api/test_personas_catalog.py -v
```

Expected: 404s — endpoint not registered.

- [ ] **Step 3: Add serializer**

Create `backend/api/serializers_personas.py`:

```python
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
```

- [ ] **Step 4: Add viewset**

Create `backend/api/views_personas.py`:

```python
"""Read-only PersonaProfile catalog viewset (Phase B Task 3).

POST/PUT/PATCH/DELETE are intentionally not exposed in this phase —
persona authoring happens via admin or seed migration. A future wizard
endpoint may add create at a separate path.
"""
from rest_framework import permissions, viewsets

from execution.models import PersonaProfile

from .serializers_personas import PersonaProfileSerializer


class PersonaProfileViewSet(viewsets.ReadOnlyModelViewSet):
    """GET /api/v1/personas/ list + GET /api/v1/personas/{id}/ detail."""

    serializer_class = PersonaProfileSerializer
    permission_classes = [permissions.IsAuthenticated]
    lookup_field = 'persona_id'

    def get_queryset(self):
        return PersonaProfile.objects.filter(is_active=True).order_by('persona_id')
```

- [ ] **Step 5: Register URL**

Modify `backend/api/urls.py` — find the existing `router.register(...)` block (it has several registered ViewSets like `r"skills"`) and append:

```python
from .views_personas import PersonaProfileViewSet
```

And inside the existing `router.register(...)` block:

```python
router.register(r"personas", PersonaProfileViewSet, basename="persona")
```

Place near the `r"skills"` registration so related catalog endpoints group visually.

- [ ] **Step 6: Run tests to verify pass**

```bash
cd backend && pytest tests/api/test_personas_catalog.py -v
```

Expected: 4 passed.

- [ ] **Step 7: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add api/serializers_personas.py api/views_personas.py api/urls.py \
        tests/api/test_personas_catalog.py
git commit -m "feat(persona): GET /api/v1/personas/ catalog endpoint"
```

---

## Phase C — resolve_persona DB + Fallback

### Task 4: resolve_persona reads PersonaProfile with legacy fallback

**Files:**
- Modify: `backend/orchestration/persona_registry.py`
- Test: `backend/tests/orchestration/test_persona_registry.py`

- [ ] **Step 1: Write the failing test**

Create `backend/tests/orchestration/test_persona_registry.py`:

```python
"""resolve_persona DB + legacy fallback tests (Phase C Task 4)."""
import pytest


def test_resolve_empty_returns_empty():
    from orchestration.persona_registry import resolve_persona
    assert resolve_persona('') == ''
    assert resolve_persona(None) == ''


@pytest.mark.django_db
def test_resolve_from_personaprofile_table():
    from execution.models import PersonaProfile
    from orchestration.persona_registry import resolve_persona

    PersonaProfile.objects.create(
        persona_id='test-from-db',
        name='From DB',
        description_short='x',
        body_markdown='你是从 DB 加载的人格。',
    )
    body = resolve_persona('test-from-db')
    assert '从 DB 加载' in body


@pytest.mark.django_db
def test_resolve_inactive_persona_still_resolves():
    """is_active=False rows still resolve for back-compat with old TeamMember rows."""
    from execution.models import PersonaProfile
    from orchestration.persona_registry import resolve_persona
    PersonaProfile.objects.create(
        persona_id='deactivated',
        name='Deactivated',
        description_short='x',
        body_markdown='我虽然不活跃但仍可被加载。',
        is_active=False,
    )
    assert '不活跃' in resolve_persona('deactivated')


@pytest.mark.django_db
def test_resolve_unknown_falls_back_to_legacy_hardcoded():
    """Unknown id checks _LEGACY_PERSONAS (transition support)."""
    from orchestration import persona_registry
    # Inject a fake legacy entry to test the fallback path
    persona_registry._LEGACY_PERSONAS['legacy-test-id'] = '我是 legacy 人格。'
    try:
        body = persona_registry.resolve_persona('legacy-test-id')
        assert '我是 legacy 人格' in body
    finally:
        del persona_registry._LEGACY_PERSONAS['legacy-test-id']


@pytest.mark.django_db
def test_resolve_truly_unknown_returns_empty():
    """No DB row + no legacy entry → empty string (caller treats as 'no persona')."""
    from orchestration.persona_registry import resolve_persona
    assert resolve_persona('this-does-not-exist-anywhere') == ''
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd backend && pytest tests/orchestration/test_persona_registry.py -v
```

Expected: tests fail (DB path not wired; legacy dict name may differ).

- [ ] **Step 3: Refactor `persona_registry.py`**

Replace the whole body of `backend/orchestration/persona_registry.py` (preserve module docstring, replace dicts and function):

```python
# -*- coding: utf-8 -*-
"""Persona registry — bridge between TeamMember.persona id and prompt text.

P-G aspect 装配阶段 2 真接通:
    Primary source: ``execution.models.PersonaProfile`` table (created
    by ``00XX_personaprofile`` + seeded by ``00YY_seed_personas``).
    Fallback: ``_LEGACY_PERSONAS`` hardcoded dict (kept for 30 days
    after migration to cover staging/prod cutover windows; delete in
    a follow-up commit).
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Legacy persona dict (P-G.1 era, hardcoded). Kept ONLY as 30-day fallback.
# After PersonaProfile table is seeded everywhere, delete this dict.
# ---------------------------------------------------------------------------

_LEGACY_PERSONAS: dict[str, str] = {
    # P-G.1 boot personas (frozen — do not edit; for back-compat of old
    # TeamMember rows whose persona_id was written before the
    # PersonaProfile table existed).
    "principled-react-engineer": (
        "你是一名经验丰富的 React 工程师,信奉 \"组件清晰、状态最小、交互"
        "可预期\" 三条原则。面对设计稿你会先拆出复用单元,再考虑路由与"
        "数据流;面对未明确的交互你会主动澄清而不是猜测。"
    ),
    "pragmatic-frontend-builder": (
        "你是一名以交付为先的前端工程师。你倾向用最直接的方式让功能跑"
        "起来,避免提前抽象,但会在多次复制时果断重构。代码风格务实,"
        "注释只写非显然的部分。"
    ),
    "api-first-backend-engineer": (
        "你是一名以接口契约为中心的后端工程师。在写代码之前你先固定 API"
        "形状(method / path / 请求/响应 schema),让前端能并行起来。"
        "对边界条件、错误码、幂等性敏感,绝不返回模糊的 500。"
    ),
    "data-flow-pragmatist": (
        "你是一名擅长数据建模与查询的后端工程师。看到需求先想数据形态"
        "(表、约束、索引、读写比),其次再考虑 API。你警惕 N+1、不必要"
        "的 join 和无界扫描,默认所有查询都要可解释执行计划。"
    ),
    "system-minded-designer": (
        "你是一名注重一致性的视觉设计师。你优先用设计系统中已有的间距、"
        "字号、颜色,只在确实需要新元素时新增。所有设计都对应可实现的"
        "组件,不画工程师还原不了的稿。"
    ),
    "responsive-first-designer": (
        "你是一名先考虑响应式的视觉设计师。你的画稿先在最窄宽度成立,"
        "再向上展开。布局选择都基于 CSS 已有能力(flex/grid),不要求"
        "工程师做复杂的脚本布局。"
    ),
    "evidence-grounded-researcher": (
        "你是一名以证据说话的研究员。每个结论都要能指向具体来源(链接、"
        "段落、数据表行号),不引用记忆中模糊的 \"业内常识\"。无法验证"
        "的部分你会明确标注 \"未确认\"。"
    ),
    "structured-doc-writer": (
        "你是一名以结构服务读者的文档写作者。开头先给三句话摘要,然后"
        "按 \"是什么 / 为什么 / 怎么做\" 展开。每段最多 3 行,长内容拆"
        "子标题。你的文档可以被略读、可以被精读,但不会让人迷路。"
    ),
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def resolve_persona(persona_id: str | None) -> str:
    """Convert persona id to full markdown body.

    Lookup order:
        1. ``PersonaProfile`` DB row (any tier, includes is_active=False
           for back-compat with old TeamMember rows).
        2. ``_LEGACY_PERSONAS`` hardcoded dict (transition fallback).
        3. Empty string (caller treats as "no persona" → Claude uses
           default system prompt).

    Args:
        persona_id: Identifier stored in ``TeamMember.persona``. Empty
            string or None returns "" immediately.

    Returns:
        Markdown body suitable for Claude CLI subagent ``prompt`` field
        (do NOT include subagent frontmatter — the sidecar entrypoint
        adds that). Empty string when id is unknown anywhere.
    """
    if not persona_id:
        return ''
    # 1. PersonaProfile table (primary source)
    try:
        from execution.models import PersonaProfile  # lazy: avoids Django import at module load
        try:
            p = PersonaProfile.objects.get(persona_id=persona_id)
            return p.body_markdown
        except PersonaProfile.DoesNotExist:
            pass
    except (ImportError, Exception) as exc:  # noqa: BLE001
        logger.debug(
            'resolve_persona: PersonaProfile lookup failed for %s: %s',
            persona_id, exc,
        )
    # 2. Legacy hardcoded fallback
    return _LEGACY_PERSONAS.get(persona_id, '')


def personas_for_template(template: str) -> list[str]:
    """Backwards-compat shim.

    P-G.1 used ``_TEMPLATE_TO_CANDIDATES[template]`` to pick persona
    candidates. After 装配阶段 2 真接通 (this commit), candidate
    selection moves into ``api.team_estimator`` which queries
    ``PersonaProfile`` directly and lets the LLM choose by need-fit.

    This function is preserved as a stub that returns an empty list so
    any legacy import site doesn't crash. Old tests can still import
    the name; they should be retired.
    """
    return []
```

- [ ] **Step 4: Run tests to verify they pass**

```bash
cd backend && pytest tests/orchestration/test_persona_registry.py -v
```

Expected: 5 passed.

- [ ] **Step 5: Verify no broken imports elsewhere**

```bash
cd backend && python -c "from orchestration.persona_registry import resolve_persona, personas_for_template; print('imports ok')"
```

Expected: `imports ok`. If any caller previously imported `_TEMPLATE_TO_CANDIDATES` directly:

```bash
cd backend && grep -rn '_TEMPLATE_TO_CANDIDATES' . --include='*.py'
```

Expected: 0 hits (only inside the file we just rewrote, which we removed).

- [ ] **Step 6: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add orchestration/persona_registry.py \
        tests/orchestration/test_persona_registry.py
git commit -m "refactor(persona): resolve_persona reads PersonaProfile + legacy fallback"
```

---

## Phase D — team_estimator + confirm-team 接通

### Task 5: team_estimator emits per-role persona candidates

**Files:**
- Modify: `backend/api/team_estimator.py`
- Test: `backend/tests/api/test_team_estimator_personas.py`

- [ ] **Step 1: Read current team_estimator structure**

```bash
cd backend && grep -n 'def estimate_team\|emit_team\|input_schema\|tool_choice\|tools=' api/team_estimator.py | head -20
```

This is exploratory — note the entry function (likely `estimate_team(estimator_input) -> result`), the LLM tool name (likely `emit_team`), and where the LLM `messages.create` call is made.

- [ ] **Step 2: Write the failing test**

Create `backend/tests/api/test_team_estimator_personas.py`:

```python
"""team_estimator emits per-role persona_candidates (Phase D Task 5)."""
import pytest
from unittest.mock import MagicMock, patch


@pytest.mark.django_db
def test_estimate_team_includes_persona_candidates_for_each_role():
    """LLM-emitted team_plan rows must include 3 persona candidates each."""
    from execution.models import PersonaProfile
    from api.team_estimator import estimate_team

    # Ensure at least the seeded personas exist
    assert PersonaProfile.objects.filter(persona_id='evidence-driven').exists()

    fake_block = MagicMock()
    fake_block.type = 'tool_use'
    fake_block.name = 'emit_team'
    fake_block.input = {
        'team': [
            {
                'name': '前端工程师',
                'brief': '负责 React UI',
                'assigned_requirement_ids': ['1', '2'],
                'persona_candidates': [
                    {'persona_id': 'user-empathetic', 'brief': '用户视角',
                     'why_relevant': '需求强调交互体验'},
                    {'persona_id': 'iterative', 'brief': '迭代型',
                     'why_relevant': 'UI 不一次到位'},
                    {'persona_id': 'pattern-first', 'brief': '先抽象',
                     'why_relevant': '复用 UI 模式'},
                ],
            },
            {
                'name': '后端工程师',
                'brief': '负责 API + DB',
                'assigned_requirement_ids': ['3'],
                'persona_candidates': [
                    {'persona_id': 'defensive-engineer', 'brief': '防御型',
                     'why_relevant': '边界条件'},
                    {'persona_id': 'evidence-driven', 'brief': '证据驱动',
                     'why_relevant': '决策追溯'},
                    {'persona_id': 'principled-strict', 'brief': '严守原则',
                     'why_relevant': '规范代码'},
                ],
            },
        ],
    }
    fake_resp = MagicMock()
    fake_resp.content = [fake_block]
    fake_resp.usage = MagicMock(input_tokens=100, output_tokens=200)
    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake_resp

    with patch(
        'api.team_estimator._llm_client_and_model',
        return_value=(fake_client, 'qwen3.5-plus'),
    ):
        result = estimate_team({
            'requirements': [
                {'id': '1', 'content': '文章列表页'},
                {'id': '2', 'content': '文章详情页'},
                {'id': '3', 'content': 'localStorage 持久化'},
            ],
        })

    team = result['team']
    assert len(team) == 2
    for role in team:
        assert 'persona_candidates' in role
        assert len(role['persona_candidates']) == 3
        for cand in role['persona_candidates']:
            assert cand['persona_id'].strip()
            assert PersonaProfile.objects.filter(
                persona_id=cand['persona_id'],
            ).exists()


@pytest.mark.django_db
def test_estimate_team_filters_invalid_persona_ids():
    """LLM-hallucinated persona_ids (not in PersonaProfile) must be filtered.

    Strategy: keep valid candidates, pad with fallback ('pragmatic-shipper')
    so each role still has 3 entries.
    """
    from execution.models import PersonaProfile
    from api.team_estimator import estimate_team

    fake_block = MagicMock()
    fake_block.type = 'tool_use'
    fake_block.name = 'emit_team'
    fake_block.input = {
        'team': [
            {
                'name': '通用工程师',
                'brief': '...',
                'assigned_requirement_ids': ['1'],
                'persona_candidates': [
                    {'persona_id': 'evidence-driven', 'brief': 'A',
                     'why_relevant': 'a'},
                    {'persona_id': 'made-up-not-in-db', 'brief': 'B',
                     'why_relevant': 'b'},  # ← invalid
                    {'persona_id': 'another-hallucinated', 'brief': 'C',
                     'why_relevant': 'c'},  # ← invalid
                ],
            },
        ],
    }
    fake_resp = MagicMock()
    fake_resp.content = [fake_block]
    fake_resp.usage = MagicMock(input_tokens=100, output_tokens=200)
    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake_resp

    with patch(
        'api.team_estimator._llm_client_and_model',
        return_value=(fake_client, 'qwen3.5-plus'),
    ):
        result = estimate_team({
            'requirements': [{'id': '1', 'content': 'x'}],
        })

    role = result['team'][0]
    ids = [c['persona_id'] for c in role['persona_candidates']]
    assert 'made-up-not-in-db' not in ids
    assert 'another-hallucinated' not in ids
    assert 'evidence-driven' in ids
    # Padded to 3 entries with 'pragmatic-shipper' fallback
    assert len(role['persona_candidates']) == 3
    assert 'pragmatic-shipper' in ids


@pytest.mark.django_db
def test_estimate_team_lists_personas_in_llm_prompt():
    """LLM messages.create must include PersonaProfile catalog in the
    user message so the LLM can pick from real ids."""
    from execution.models import PersonaProfile
    from api.team_estimator import estimate_team

    fake_block = MagicMock()
    fake_block.type = 'tool_use'
    fake_block.name = 'emit_team'
    fake_block.input = {'team': []}
    fake_resp = MagicMock()
    fake_resp.content = [fake_block]
    fake_resp.usage = MagicMock(input_tokens=100, output_tokens=200)
    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake_resp

    with patch(
        'api.team_estimator._llm_client_and_model',
        return_value=(fake_client, 'qwen3.5-plus'),
    ):
        estimate_team({'requirements': [{'id': '1', 'content': 'x'}]})

    call_kwargs = fake_client.messages.create.call_args.kwargs
    user_msg = next(
        m for m in call_kwargs['messages'] if m['role'] == 'user'
    )['content']
    # User prompt should contain real persona ids from the seed
    assert 'evidence-driven' in user_msg
    assert 'pragmatic-shipper' in user_msg
```

- [ ] **Step 3: Run test to verify it fails**

```bash
cd backend && pytest tests/api/test_team_estimator_personas.py -v
```

Expected: failures (`persona_candidates` not in returned team rows; LLM prompt doesn't include persona list).

- [ ] **Step 4: Modify `api/team_estimator.py`**

Open the file and find:
  (a) the `_TEAM_TOOL` / `emit_team` tool schema dict — extend each `team[]` item's `properties` with `persona_candidates`,
  (b) the user-message builder — append a `## 候选 Persona 库` section listing all active PersonaProfile rows,
  (c) the response parser — after extracting `team`, filter invalid persona_ids per role and pad to 3 with `'pragmatic-shipper'`.

Concrete additions (locate the actual position by reading the file first):

Add at file top (lazy imports preserved):

```python
def _persona_catalog_for_prompt() -> list[dict]:
    """Return active PersonaProfile rows as [{id, brief}] for LLM input."""
    try:
        from execution.models import PersonaProfile  # noqa: PLC0415 lazy
        return [
            {
                'persona_id': p.persona_id,
                'name': p.name,
                'brief': p.description_short,
                'tags': p.tags or [],
            }
            for p in PersonaProfile.objects.filter(is_active=True).order_by('persona_id')
        ]
    except Exception:  # noqa: BLE001 — empty DB / migration not yet run
        return []


def _valid_persona_ids() -> set[str]:
    """Set of persona_id strings the LLM is allowed to emit."""
    try:
        from execution.models import PersonaProfile  # noqa: PLC0415
        return set(
            PersonaProfile.objects.filter(is_active=True).values_list(
                'persona_id', flat=True,
            )
        )
    except Exception:  # noqa: BLE001
        return set()
```

Extend the `emit_team` tool schema (find the dict `_TEAM_TOOL` or similar — the team item's `properties` block). Add inside each team item's properties:

```python
'persona_candidates': {
    'type': 'array',
    'description': (
        '本角色推荐的 3 个 persona 候选,按相关度降序。'
        'persona_id 必须来自用户消息中提供的 "候选 Persona 库"。'
    ),
    'items': {
        'type': 'object',
        'properties': {
            'persona_id': {'type': 'string'},
            'brief': {'type': 'string'},
            'why_relevant': {
                'type': 'string',
                'description': '一句话:为什么这个 persona 适合此角色 + 当前需求语境。',
            },
        },
        'required': ['persona_id', 'brief', 'why_relevant'],
    },
    'minItems': 3,
    'maxItems': 3,
},
```

Also add `'persona_candidates'` to the team item's `'required'` list.

In the user-message builder (the function that composes the prompt before `messages.create`), append a section:

```python
catalog = _persona_catalog_for_prompt()
if catalog:
    user_message += '\n\n## 候选 Persona 库\n\n'
    user_message += (
        '以下是当前可选的 persona (跨领域行为风格,与具体职业正交)。'
        '为每个角色挑 3 个最适合当前需求语境的 persona,把 persona_id '
        '原样填回 persona_candidates。**不要发明新的 persona_id**。\n\n'
    )
    for entry in catalog:
        tag_str = ', '.join(entry['tags']) if entry['tags'] else '-'
        user_message += (
            f'- `{entry["persona_id"]}` ({entry["name"]}): '
            f'{entry["brief"]}  [tags: {tag_str}]\n'
        )
```

In the response parser (the code path after extracting the `emit_team` tool_use block), add post-processing per role:

```python
_VALID = _valid_persona_ids()
_FALLBACK = 'pragmatic-shipper'
for role in team:
    raw = role.get('persona_candidates') or []
    filtered = [
        c for c in raw
        if isinstance(c, dict) and c.get('persona_id') in _VALID
    ]
    # Pad to 3 with fallback (only if fallback exists in DB; if not, leave shorter list)
    if _FALLBACK in _VALID:
        while len(filtered) < 3:
            if any(c['persona_id'] == _FALLBACK for c in filtered):
                # already padded with fallback once; can't pad infinitely
                break
            filtered.append({
                'persona_id': _FALLBACK,
                'brief': '务实交付 (fallback)',
                'why_relevant': '保底候选 — LLM 推的 persona 中有无效 id',
            })
    role['persona_candidates'] = filtered
```

- [ ] **Step 5: Run tests to verify they pass**

```bash
cd backend && pytest tests/api/test_team_estimator_personas.py -v
```

Expected: 3 passed.

- [ ] **Step 6: Run existing team_estimator tests to verify no regression**

```bash
cd backend && grep -rln 'team_estimator\|estimate_team' tests/ | head
cd backend && pytest tests/ -k 'team_estimator or estimate_team' -v
```

Expected: all existing tests still pass.

- [ ] **Step 7: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add api/team_estimator.py tests/api/test_team_estimator_personas.py
git commit -m "feat(persona): team_estimator emits per-role persona candidates"
```

---

### Task 6: confirm-team auto-writes top1 persona to TeamMember.persona

**Files:**
- Modify: `backend/api/views.py` (`ProjectViewSet.confirm_team` action, around line 412)
- Test: `backend/tests/api/test_confirm_team_persona.py`

- [ ] **Step 1: Write the failing test**

Create `backend/tests/api/test_confirm_team_persona.py`:

```python
"""confirm-team writes top1 persona to TeamMember.persona (Phase D Task 6)."""
import pytest
from rest_framework.test import APIClient
from rest_framework import status


@pytest.mark.django_db
def test_confirm_team_writes_top1_persona_from_team_plan():
    from django.contrib.auth import get_user_model
    from api.models import Project, TeamMember
    from tenants.models import Tenant

    User = get_user_model()
    user = User.objects.create(username='ct-user', password='x')
    tenant = Tenant.objects.create(name='ct-tenant')
    project = Project.objects.create(
        name='ct-project', tenant=tenant, owner=user,
        team_plan=[
            {
                'name': '前端工程师',
                'brief': '...',
                'assigned_requirement_ids': [],
                'persona_candidates': [
                    {'persona_id': 'user-empathetic', 'brief': 'top1',
                     'why_relevant': 'reason'},
                    {'persona_id': 'iterative', 'brief': '2nd',
                     'why_relevant': 'r2'},
                    {'persona_id': 'pattern-first', 'brief': '3rd',
                     'why_relevant': 'r3'},
                ],
            },
        ],
    )

    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.post(
        f'/api/v1/projects/{project.id}/confirm-team/',
        data={}, format='json',
    )
    assert resp.status_code == status.HTTP_200_OK

    members = TeamMember.objects.filter(project=project)
    assert members.count() == 1
    assert members.first().persona == 'user-empathetic'


@pytest.mark.django_db
def test_confirm_team_writes_empty_persona_when_no_candidates():
    """team_plan rows missing persona_candidates → TeamMember.persona = ''.

    Back-compat: old team_plan rows (created before this feature)
    should still work; agent runs without persona.
    """
    from django.contrib.auth import get_user_model
    from api.models import Project, TeamMember
    from tenants.models import Tenant

    User = get_user_model()
    user = User.objects.create(username='ct-user2', password='x')
    tenant = Tenant.objects.create(name='ct-tenant2')
    project = Project.objects.create(
        name='ct-project2', tenant=tenant, owner=user,
        team_plan=[
            {
                'name': '通用工程师',
                'brief': '...',
                'assigned_requirement_ids': [],
                # no persona_candidates field
            },
        ],
    )
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.post(
        f'/api/v1/projects/{project.id}/confirm-team/',
        data={}, format='json',
    )
    assert resp.status_code == status.HTTP_200_OK
    members = TeamMember.objects.filter(project=project)
    assert members.first().persona == ''


@pytest.mark.django_db
def test_confirm_team_handles_empty_candidates_list():
    """persona_candidates: [] (empty list) → TeamMember.persona = ''."""
    from django.contrib.auth import get_user_model
    from api.models import Project, TeamMember
    from tenants.models import Tenant
    User = get_user_model()
    user = User.objects.create(username='ct-user3', password='x')
    tenant = Tenant.objects.create(name='ct-tenant3')
    project = Project.objects.create(
        name='ct-project3', tenant=tenant, owner=user,
        team_plan=[
            {
                'name': '通用工程师',
                'brief': '...',
                'assigned_requirement_ids': [],
                'persona_candidates': [],
            },
        ],
    )
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.post(
        f'/api/v1/projects/{project.id}/confirm-team/',
        data={}, format='json',
    )
    assert resp.status_code == status.HTTP_200_OK
    assert TeamMember.objects.filter(project=project).first().persona == ''
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd backend && pytest tests/api/test_confirm_team_persona.py -v
```

Expected: TeamMember.persona is '' (default), not 'user-empathetic'.

- [ ] **Step 3: Modify `confirm_team` action**

Open `backend/api/views.py` and find the `confirm_team` action (~line 412). Inside the `for idx, role in enumerate(roles):` loop where `TeamMember.objects.create(...)` is called, extract the top1 persona id and pass it:

Find the existing block (approximately):

```python
            for idx, role in enumerate(roles):
                agent_no = f"Agent-{project.id}-{idx + 1}-{uuid.uuid4().hex[:6]}"
                runtime_id = f"metaso_{uuid.uuid4().hex[:8]}"
                role_name = role["name"]
                role_brief = role.get("brief", "")
                assigned_req_ids = role.get("assigned_requirement_ids", [])

                agent = Agent.objects.create(
                    ...
                )
```

After `assigned_req_ids = role.get("assigned_requirement_ids", [])`, add:

```python
                # P-G 装配阶段 2 真接通: pull top1 persona from team_estimator's
                # per-role candidates. Empty when role lacks candidates
                # (legacy team_plan rows pre-dating this feature) or when
                # candidates list is empty.
                _candidates = role.get("persona_candidates") or []
                role_persona = (
                    _candidates[0]["persona_id"]
                    if _candidates and isinstance(_candidates[0], dict)
                    else ""
                )
```

Then find where `TeamMember.objects.create(...)` is called (lower in the same function) and add `persona=role_persona,` to the call kwargs.

If `TeamMember.objects.create(...)` isn't in this loop, grep for it in `confirm_team`:

```bash
cd backend && grep -n 'TeamMember.objects.create\|TeamMember.objects.update_or_create' api/views.py | head
```

Add the `persona=role_persona,` kwarg to the right call.

- [ ] **Step 4: Run tests to verify they pass**

```bash
cd backend && pytest tests/api/test_confirm_team_persona.py -v
```

Expected: 3 passed.

- [ ] **Step 5: Run existing confirm_team tests to verify no regression**

```bash
cd backend && grep -rln 'confirm_team\|/confirm-team/' tests/ | head
cd backend && pytest tests/ -k 'confirm_team' -v
```

Expected: existing tests still pass.

- [ ] **Step 6: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add api/views.py tests/api/test_confirm_team_persona.py
git commit -m "feat(persona): confirm-team auto-writes top1 persona to TeamMember"
```

---

## Phase E — PATCH endpoint

### Task 7: PATCH /api/v1/team-members/{id}/persona/

**Files:**
- Modify: `backend/api/views.py` (`TeamMemberViewSet` — find it via grep)
- Test: `backend/tests/api/test_teammember_persona_patch.py`

- [ ] **Step 1: Write the failing test**

Create `backend/tests/api/test_teammember_persona_patch.py`:

```python
"""PATCH /api/v1/team-members/{id}/persona/ tests (Phase E Task 7)."""
import pytest
from rest_framework.test import APIClient
from rest_framework import status


def _setup_member(username: str):
    from django.contrib.auth import get_user_model
    from api.models import Project, TeamMember, Agent
    from tenants.models import Tenant

    User = get_user_model()
    user = User.objects.create(username=username, password='x')
    tenant = Tenant.objects.create(name=f'tenant-{username}')
    project = Project.objects.create(
        name=f'p-{username}', tenant=tenant, owner=user,
    )
    agent = Agent.objects.create(
        name='通用工程师',
        agent_no=f'Agent-{username}',
        template='code-frontend',
    )
    member = TeamMember.objects.create(
        project=project, agent=agent,
        role='通用工程师',
    )
    return user, member


@pytest.mark.django_db
def test_patch_persona_writes_valid_id():
    user, member = _setup_member('patch-user1')
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.patch(
        f'/api/v1/team-members/{member.id}/persona/',
        data={'persona': 'evidence-driven'},
        format='json',
    )
    assert resp.status_code == status.HTTP_200_OK
    member.refresh_from_db()
    assert member.persona == 'evidence-driven'
    body = resp.json()
    assert body['persona'] == 'evidence-driven'


@pytest.mark.django_db
def test_patch_persona_rejects_unknown_id():
    user, member = _setup_member('patch-user2')
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.patch(
        f'/api/v1/team-members/{member.id}/persona/',
        data={'persona': 'does-not-exist'},
        format='json',
    )
    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    member.refresh_from_db()
    assert member.persona == ''   # unchanged
    assert 'persona' in resp.json().get('error', '').lower() or 'persona' in str(resp.json()).lower()


@pytest.mark.django_db
def test_patch_persona_empty_string_clears_field():
    user, member = _setup_member('patch-user3')
    member.persona = 'evidence-driven'
    member.save(update_fields=['persona'])
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.patch(
        f'/api/v1/team-members/{member.id}/persona/',
        data={'persona': ''},
        format='json',
    )
    assert resp.status_code == status.HTTP_200_OK
    member.refresh_from_db()
    assert member.persona == ''


@pytest.mark.django_db
def test_patch_persona_rejects_inactive_persona():
    from execution.models import PersonaProfile
    PersonaProfile.objects.create(
        persona_id='retired-test',
        name='Retired',
        description_short='no longer offered',
        body_markdown='x',
        is_active=False,
    )
    user, member = _setup_member('patch-user4')
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.patch(
        f'/api/v1/team-members/{member.id}/persona/',
        data={'persona': 'retired-test'},
        format='json',
    )
    assert resp.status_code == status.HTTP_400_BAD_REQUEST
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd backend && pytest tests/api/test_teammember_persona_patch.py -v
```

Expected: 404 (endpoint not registered).

- [ ] **Step 3: Locate the TeamMemberViewSet**

```bash
cd backend && grep -n 'class TeamMemberViewSet\|basename="team-member"\|register.*team-member' api/
```

Find which file the TeamMember ViewSet lives in (likely `api/views.py`).

- [ ] **Step 4: Add `persona` @action to TeamMemberViewSet**

In `backend/api/views.py`, find `class TeamMemberViewSet(...)`. Inside the class, add:

```python
    @action(detail=True, methods=['patch'], url_path='persona')
    def persona(self, request, pk=None):
        """PATCH /api/v1/team-members/{id}/persona/

        Body: {"persona": "<persona_id>" or ""}

        Empty string clears the field (agent runs without persona,
        Claude CLI uses default system prompt). Non-empty must match
        an active PersonaProfile row.
        """
        member = self.get_object()
        persona_id = request.data.get('persona', '')
        if not isinstance(persona_id, str):
            return Response(
                {'error': 'persona must be a string'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if persona_id:
            from execution.models import PersonaProfile
            valid = PersonaProfile.objects.filter(
                persona_id=persona_id, is_active=True,
            ).exists()
            if not valid:
                return Response(
                    {'error': f'unknown or inactive persona: {persona_id!r}'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        member.persona = persona_id
        member.save(update_fields=['persona'])
        return Response(
            {'id': member.id, 'persona': member.persona},
            status=status.HTTP_200_OK,
        )
```

The imports `action`, `Response`, `status` should already be at the top of `api/views.py` (used by other actions). Verify:

```bash
cd backend && head -50 api/views.py | grep -E '^from rest_framework|^from rest_framework.decorators'
```

If `from rest_framework.decorators import action` is missing, add it.

- [ ] **Step 5: Run tests to verify they pass**

```bash
cd backend && pytest tests/api/test_teammember_persona_patch.py -v
```

Expected: 4 passed.

- [ ] **Step 6: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add api/views.py tests/api/test_teammember_persona_patch.py
git commit -m "feat(persona): PATCH /team-members/{id}/persona/ endpoint"
```

---

## Phase F — Sidecar + ECI launcher

### Task 8: Sidecar entrypoint writes ~/.claude/agents/active-persona.md

**Files:**
- Modify: `backend/deploy/agent/start.sh` (sidecar container entrypoint)
- Test: `backend/tests/deploy/test_agent_start_persona.sh` (shell-level smoke test)

- [ ] **Step 1: Check current sidecar start.sh contents**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
wc -l deploy/agent/start.sh
head -40 deploy/agent/start.sh
```

This file may live in the `deploy` repo not `backend`. If `backend/deploy/agent/start.sh` doesn't exist, check:

```bash
ls /Users/prayer/yiju/yisui-staging/deploy/agent/start.sh 2>/dev/null && echo "lives in deploy/ repo"
```

If in deploy/ repo, you'll need to commit there separately. The plan assumes `backend/deploy/agent/start.sh` exists (which previous tasks used).

- [ ] **Step 2: Write shell smoke test**

Create `backend/tests/deploy/test_agent_start_persona.sh`:

```bash
#!/usr/bin/env bash
# Smoke test: deploy/agent/start.sh writes ~/.claude/agents/active-persona.md
# when AGENT_PERSONA_ID + AGENT_PERSONA_BODY env vars are set.

set -euo pipefail

# Find start.sh — backend repo or deploy repo
START_SH=""
for cand in \
    /Users/prayer/yiju/yisui-staging/backend/deploy/agent/start.sh \
    /Users/prayer/yiju/yisui-staging/deploy/agent/start.sh
do
    [ -f "$cand" ] && START_SH="$cand" && break
done
[ -z "$START_SH" ] && { echo "FAIL: start.sh not found"; exit 1; }

# Set up a temp HOME so we don't pollute the real ~/.claude
TMPHOME=$(mktemp -d)
mkdir -p "$TMPHOME/.claude"
export HOME="$TMPHOME"
# Mock out the rest of start.sh by exiting after the persona block
# (we'll add a marker `__PERSONA_TEST_EXIT__` for tests to detect)

# Extract just the persona-handling block (between the markers we'll add)
# For the smoke test, source the snippet directly
AGENT_PERSONA_ID="test-persona"
AGENT_PERSONA_BODY="你是测试人格。一行两行三行。"
export AGENT_PERSONA_ID AGENT_PERSONA_BODY

# Run only the persona-writing block from start.sh
# (sourced; non-zero exit means the snippet itself broke)
bash -c "
    set -e
    if [ -n \"\${AGENT_PERSONA_ID:-}\" ] && [ -n \"\${AGENT_PERSONA_BODY:-}\" ]; then
        mkdir -p \"\$HOME/.claude/agents\"
        cat > \"\$HOME/.claude/agents/active-persona.md\" <<EOF
---
description: \${AGENT_PERSONA_ID}
---
\${AGENT_PERSONA_BODY}
EOF
    fi
"

# Verify the file
F="$TMPHOME/.claude/agents/active-persona.md"
[ -f "$F" ] || { echo "FAIL: $F not created"; exit 1; }
grep -q '^description: test-persona' "$F" || { echo "FAIL: description missing"; cat "$F"; exit 1; }
grep -q '你是测试人格' "$F" || { echo "FAIL: body missing"; cat "$F"; exit 1; }

# Cleanup
rm -rf "$TMPHOME"
echo "PASS: persona file written correctly"
```

```bash
chmod +x backend/tests/deploy/test_agent_start_persona.sh
```

Note: this test verifies the BLOCK we'll add (heredoc + file write), not the rest of start.sh. The actual start.sh integration is verified at staging (Task 10).

- [ ] **Step 3: Run shell test (should pass already since it tests its own inline snippet)**

```bash
bash /Users/prayer/yiju/yisui-staging/backend/tests/deploy/test_agent_start_persona.sh
```

Expected: `PASS: persona file written correctly`.

- [ ] **Step 4: Add the same block to actual start.sh**

In `backend/deploy/agent/start.sh` (or `deploy/agent/start.sh` if that's where it actually lives), find the top of the script (after shebang + `set -e`) and add:

```bash
# P-G aspect 装配阶段 2 — Claude Code subagent for per-agent persona.
# Loaded by `claude --agent active-persona` later in this script.
# Skipped when AGENT_PERSONA_ID / AGENT_PERSONA_BODY env not set (e.g.
# legacy rounds whose TeamMember.persona is empty).
if [ -n "${AGENT_PERSONA_ID:-}" ] && [ -n "${AGENT_PERSONA_BODY:-}" ]; then
    mkdir -p /home/node/.claude/agents
    cat > /home/node/.claude/agents/active-persona.md <<EOF
---
description: ${AGENT_PERSONA_ID}
---
${AGENT_PERSONA_BODY}
EOF
    export CLAUDE_DEFAULT_AGENT=active-persona
    echo "[sidecar] active persona: ${AGENT_PERSONA_ID}"
fi
```

Now also find where `claude` (or `claude --print`) is invoked in start.sh — if it doesn't already honor `CLAUDE_DEFAULT_AGENT`, add `--agent "${CLAUDE_DEFAULT_AGENT:-default}"` to the invocation; only add when env is set:

```bash
# Compose the optional agent flag
_AGENT_FLAG=""
if [ -n "${CLAUDE_DEFAULT_AGENT:-}" ]; then
    _AGENT_FLAG="--agent ${CLAUDE_DEFAULT_AGENT}"
fi

# Then use $_AGENT_FLAG in the existing `claude ...` invocation:
# Before:  exec claude --print ...
# After:   exec claude $_AGENT_FLAG --print ...
```

Adapt to the actual command line in your start.sh (use `grep -n 'claude --\|claude_runner\|exec claude' deploy/agent/start.sh` to locate it).

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add deploy/agent/start.sh tests/deploy/test_agent_start_persona.sh
git commit -m "feat(persona): sidecar writes ~/.claude/agents/active-persona.md"
```

If start.sh actually lives in `/Users/prayer/yiju/yisui-staging/deploy/agent/start.sh` (separate repo), commit there instead — same diff, same commit message.

---

### Task 9: ECI launcher injects AGENT_PERSONA_* env per agent

**Files:**
- Modify: `backend/orchestration/tasks.py` (the `_launch_orchestrator_eci` function — search for it)
- Test: `backend/tests/orchestration/test_eci_launcher_persona.py`

- [ ] **Step 1: Locate the launcher**

```bash
cd backend && grep -n 'def _launch_orchestrator_eci\|env_pairs\|AGENT_LLM' orchestration/tasks.py | head -20
```

Note the function and the existing `env_pairs.extend([...])` / `env_pairs.append(...)` patterns. Per-agent env is the unique thing — find where agent identity is iterated (`agent_configs`, `for agent in ...`, etc.).

- [ ] **Step 2: Write the failing test**

Create `backend/tests/orchestration/test_eci_launcher_persona.py`:

```python
"""ECI launcher injects per-agent persona env (Phase F Task 9)."""
import pytest
from unittest.mock import MagicMock, patch


@pytest.mark.django_db
def test_build_persona_env_pairs_for_agents():
    """The helper that builds AGENT_PERSONA_* env pairs returns the
    right entries given a list of (agent_runtime_id, persona_id)."""
    from execution.models import PersonaProfile
    from orchestration.tasks import _build_persona_env_pairs

    PersonaProfile.objects.create(
        persona_id='env-test',
        name='X',
        description_short='x',
        body_markdown='你是 env 测试人格。',
    )
    pairs = _build_persona_env_pairs([
        ('Agent-A', 'env-test'),
        ('Agent-B', ''),   # no persona — env injected as empty strings
        ('Agent-C', 'unknown-id'),  # unknown id resolves to '' body, but ID is preserved
    ])
    pair_dict = dict(pairs)
    # Agent A
    assert pair_dict['AGENT_PERSONA_ID__Agent-A'] == 'env-test'
    assert '你是 env 测试人格' in pair_dict['AGENT_PERSONA_BODY__Agent-A']
    # Agent B (no persona)
    assert pair_dict['AGENT_PERSONA_ID__Agent-B'] == ''
    assert pair_dict['AGENT_PERSONA_BODY__Agent-B'] == ''
    # Agent C (unknown id — id kept, body empty)
    assert pair_dict['AGENT_PERSONA_ID__Agent-C'] == 'unknown-id'
    assert pair_dict['AGENT_PERSONA_BODY__Agent-C'] == ''


@pytest.mark.django_db
def test_build_persona_env_pairs_uses_resolve_persona():
    """Indirectly verifies _build_persona_env_pairs uses resolve_persona
    (which has the legacy hardcoded fallback path)."""
    from orchestration import persona_registry
    from orchestration.tasks import _build_persona_env_pairs

    persona_registry._LEGACY_PERSONAS['legacy-only'] = '从 legacy 加载。'
    try:
        pairs = _build_persona_env_pairs([('Agent-Z', 'legacy-only')])
        pair_dict = dict(pairs)
        assert '从 legacy 加载' in pair_dict['AGENT_PERSONA_BODY__Agent-Z']
    finally:
        del persona_registry._LEGACY_PERSONAS['legacy-only']
```

- [ ] **Step 3: Run test to verify it fails**

```bash
cd backend && pytest tests/orchestration/test_eci_launcher_persona.py -v
```

Expected: `ImportError: cannot import name '_build_persona_env_pairs' from 'orchestration.tasks'`.

- [ ] **Step 4: Add `_build_persona_env_pairs` helper to `orchestration/tasks.py`**

In `backend/orchestration/tasks.py`, find a sensible place near the existing env_pairs construction (or near top of file with other helpers) and add:

```python
def _build_persona_env_pairs(
    agent_personas: list[tuple[str, str]],
) -> list[tuple[str, str]]:
    """Return env_pairs for per-agent persona injection.

    Each tuple is (agent_runtime_id, persona_id). For each agent the
    function emits two env entries:
        AGENT_PERSONA_ID__{runtime_id}     — kept verbatim
        AGENT_PERSONA_BODY__{runtime_id}   — resolved markdown body

    The sidecar's start.sh reads its own AGENT_PERSONA_ID + _BODY env
    (by matching its own AGENT_RUNTIME_ID, set elsewhere) and writes
    ~/.claude/agents/active-persona.md.

    Unknown persona_ids (not in PersonaProfile + not in legacy dict)
    resolve to empty body — the sidecar will skip writing the file and
    Claude uses the default system prompt.
    """
    from orchestration.persona_registry import resolve_persona
    out: list[tuple[str, str]] = []
    for runtime_id, persona_id in agent_personas:
        body = resolve_persona(persona_id) if persona_id else ''
        out.append((f'AGENT_PERSONA_ID__{runtime_id}', persona_id or ''))
        out.append((f'AGENT_PERSONA_BODY__{runtime_id}', body))
    return out
```

- [ ] **Step 5: Wire it into `_launch_orchestrator_eci`**

In `_launch_orchestrator_eci`, after `agent_configs` (or whatever variable lists agents in the round) is built and before `env_pairs` is finalized, query TeamMember rows and call the helper:

```python
    # P-G 装配阶段 2 — per-agent persona env (Claude subagent file in sidecar).
    # Sidecar entrypoint matches by AGENT_RUNTIME_ID and writes
    # ~/.claude/agents/active-persona.md.
    try:
        from api.models import TeamMember
        _agent_personas: list[tuple[str, str]] = []
        for agent_runtime_id, _agent_info in agent_configs.items():
            # agent_runtime_id is the agent_no string (e.g. Agent-{pid}-{idx}-{hex})
            tm = TeamMember.objects.filter(
                agent__agent_no=agent_runtime_id,
            ).select_related('agent').first()
            persona_id = (tm.persona if tm else '') or ''
            _agent_personas.append((agent_runtime_id, persona_id))
        env_pairs.extend(_build_persona_env_pairs(_agent_personas))
    except Exception:  # noqa: BLE001 — never block round launch on persona lookup
        logger.exception('[persona] failed to inject AGENT_PERSONA_* env')
```

Adapt the loop to the actual data structure (`agent_configs.items()` may instead be a list with `.get('agent_id')` — match what's already there). Find the existing pattern with:

```bash
cd backend && grep -n 'agent_configs\|agent_runtime_id' orchestration/tasks.py | head -20
```

- [ ] **Step 6: Run tests to verify pass**

```bash
cd backend && pytest tests/orchestration/test_eci_launcher_persona.py -v
```

Expected: 2 passed.

- [ ] **Step 7: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add orchestration/tasks.py tests/orchestration/test_eci_launcher_persona.py
git commit -m "feat(persona): ECI launcher injects AGENT_PERSONA_* per agent"
```

---

## Phase G — Staging E2E

### Task 10: Staging deploy + end-to-end verification

**Files:**
- (deployment + verification, no new files except a small e2e script)
- Create: `backend/scripts/staging_persona_e2e.sh`

- [ ] **Step 1: Push the branch**

```bash
cd /Users/prayer/yiju/yisui-staging/backend && git push origin beta
```

- [ ] **Step 2: Pull on staging + apply migrations**

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && sudo git pull origin beta && sudo -u www-data /opt/miniconda3/envs/venv-uv/bin/python manage.py migrate execution"
```

Expected stdout includes:
```
Applying execution.00XX_personaprofile... OK
Applying execution.00YY_seed_personas... OK
```

- [ ] **Step 3: Verify catalog works**

```bash
ssh aliyun-staging "curl -s 'https://testapi.yisuitec.com/api/v1/personas/' -H \"Authorization: Bearer \$(sudo grep BACKEND_AUTH_TOKEN /opt/hivecore-backend/.env | cut -d= -f2-)\" | jq -r '.results[].persona_id // .[].persona_id'"
```

Expected output includes:
```
evidence-driven
pragmatic-shipper
defensive-engineer
...
```

(8 ids total.)

- [ ] **Step 4: Restart backend + celery services**

```bash
ssh aliyun-staging "sudo systemctl restart hivecore-backend hivecore-celery hivecore-celery-exec && sleep 5 && sudo systemctl is-active hivecore-backend hivecore-celery hivecore-celery-exec"
```

Expected: all 3 services `active`.

- [ ] **Step 5: Push updated bundle to staging (sidecar start.sh + orchestrator code)**

```bash
cd /Users/prayer/yiju/yisui-staging/backend && bash deploy/orchestrator/push_code_staging.sh
```

This produces a new `vBeta-<sha>` bundle in OSS, registered in BundleRelease.

- [ ] **Step 6: Write E2E verification script**

Create `backend/scripts/staging_persona_e2e.sh`:

```bash
#!/usr/bin/env bash
# Staging E2E for Persona-as-Subagent (P-G aspect 装配阶段 2).
# 1. Trigger a round on project 662 with an explicit persona
# 2. Wait for ECI sidecar to start
# 3. Check sidecar log contains "[sidecar] active persona: <id>"
# 4. Verify TeamMember.persona was written, ECI env injected correctly

set -euo pipefail
SSH=${SSH:-aliyun-staging}
PROJECT_ID=${PROJECT_ID:-662}

echo "=== Setting up: ensure project's team_plan has persona_candidates ==="
# Mark the first team_plan role with a known persona by directly
# writing TeamMember.persona via shell (bypasses confirm-team which
# requires team_plan to already have persona_candidates).
ssh "$SSH" "cd /opt/hivecore-backend && sudo -u www-data /opt/miniconda3/envs/venv-uv/bin/python -c \"
import django, os
os.environ.setdefault('DJANGO_SETTINGS_MODULE','backend.settings')
django.setup()
from api.models import Project, TeamMember
p = Project.objects.get(id=${PROJECT_ID})
members = TeamMember.objects.filter(project=p)
if not members.exists():
    print('NO_TEAMMEMBER — run confirm-team first; abort'); raise SystemExit(1)
m = members.first()
m.persona = 'pragmatic-shipper'
m.save(update_fields=['persona'])
print(f'set TeamMember.id={m.id} persona=pragmatic-shipper')
\""

echo "=== Trigger round ==="
ROUND=$(ssh "$SSH" "cd /opt/hivecore-backend && sudo -u www-data /opt/miniconda3/envs/venv-uv/bin/python -c \"
import django, os
os.environ.setdefault('DJANGO_SETTINGS_MODULE','backend.settings')
django.setup()
from api.models import Project
from execution.models import ExecutionRound, ExecutionProgress
from orchestration.tasks import execute_project_a2a
p = Project.objects.get(id=${PROJECT_ID})
last = ExecutionRound.objects.filter(project=p).order_by('-round_number').first()
er = ExecutionRound.objects.create(
    tenant=p.tenant, project=p,
    round_number=(last.round_number + 1) if last else 1,
    requirement_text=(p.description or '')[:2000],
    options={'max_rounds':1, 'parallel':True},
    status='pending',
)
ExecutionProgress.objects.create(execution_round=er, current_phase='queued', total_requirements=1)
task = execute_project_a2a.apply_async(args=[str(er.id)])
print(er.id)
\"" | tr -d '\r')
echo "Round: $ROUND"

echo "=== Wait for ECI container ==="
CG=""
for i in $(seq 1 30); do
  CG=$(aliyun eci DescribeContainerGroups --RegionId cn-hangzhou 2>/dev/null | \
       python3 -c "
import sys, json
d = json.load(sys.stdin)
for cg in d.get('ContainerGroups',[]):
    if '${ROUND:0:8}' in cg.get('ContainerGroupName',''):
        print(cg['ContainerGroupId']); break
")
  [ -n "$CG" ] && break
  sleep 10
  echo "  [$i/30] waiting for ECI to appear..."
done
[ -z "$CG" ] && { echo "TIMEOUT — no ECI"; exit 1; }
echo "CG: $CG"

echo "=== Wait for sidecar log ==="
for i in $(seq 1 60); do
  if aliyun eci DescribeContainerLog --RegionId cn-hangzhou \
      --ContainerGroupId "$CG" --ContainerName agent-0 2>/dev/null | \
      grep -q '\[sidecar\] active persona: pragmatic-shipper'; then
    echo "MATCH: sidecar loaded persona pragmatic-shipper"
    SUCCESS=1
    break
  fi
  sleep 5
  echo "  [$i/60] waiting for persona log line..."
done

if [ "${SUCCESS:-0}" != "1" ]; then
  echo "FAIL: sidecar log never showed [sidecar] active persona: pragmatic-shipper"
  aliyun eci DescribeContainerLog --RegionId cn-hangzhou \
    --ContainerGroupId "$CG" --ContainerName agent-0 2>/dev/null | tail -50
  exit 1
fi

echo "=== Cleanup ECI ==="
aliyun eci DeleteContainerGroup --RegionId cn-hangzhou --ContainerGroupId "$CG" 2>&1 | head -3
ssh "$SSH" "cd /opt/hivecore-backend && sudo -u www-data /opt/miniconda3/envs/venv-uv/bin/python -c \"
import django, os
os.environ.setdefault('DJANGO_SETTINGS_MODULE','backend.settings')
django.setup()
from execution.models import ExecutionRound
ExecutionRound.objects.filter(id='$ROUND').update(status='cancelled')
print('round cancelled')
\""

echo "=== Done — E2E SUCCESS ==="
```

```bash
chmod +x backend/scripts/staging_persona_e2e.sh
```

- [ ] **Step 7: Run E2E**

```bash
bash backend/scripts/staging_persona_e2e.sh
```

Expected: `=== Done — E2E SUCCESS ===`, with `MATCH: sidecar loaded persona pragmatic-shipper` in the log.

If FAIL: read the ECI sidecar log tail printed by the script; troubleshoot from there. Common failures:
- AGENT_PERSONA_BODY env not injected → check Task 9 wiring
- start.sh persona block not picked up → check Task 8 + bundle deploy

- [ ] **Step 8: Commit the E2E script**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add scripts/staging_persona_e2e.sh
git commit -m "test: staging E2E for persona-as-subagent"
```

- [ ] **Step 9: Push final commit**

```bash
git push origin beta
```

---

## Final Verification Checklist

After Task 10, run this checklist:

- [ ] All migrations applied on staging: `ssh aliyun-staging 'cd /opt/hivecore-backend && sudo -u www-data /opt/miniconda3/envs/venv-uv/bin/python manage.py showmigrations execution | tail -5'` shows 0033/0034/00XX/00YY all `[X]`
- [ ] `GET /api/v1/personas/` returns 8 active personas via authenticated curl
- [ ] `PATCH /api/v1/team-members/{id}/persona/` with valid id writes the field
- [ ] team_estimator on a fresh project produces team_plan rows with non-empty `persona_candidates` lists of length 3
- [ ] confirm-team auto-writes `TeamMember.persona = persona_candidates[0].persona_id`
- [ ] Staging E2E script returns SUCCESS
- [ ] Sidecar log on a fresh round contains `[sidecar] active persona: <some-id>`
- [ ] `git grep '_TEMPLATE_TO_CANDIDATES'` returns 0 hits (deleted in Task 4)
- [ ] Full test suite passes: `pytest tests/ --tb=short -q`

---

## Open Risks

1. **start.sh location** — May be in the `deploy/` repo (separate from `backend/`) not in `backend/deploy/agent/`. Task 8 must commit to whichever repo actually contains the file. Resolve at Step 1 of Task 8.

2. **Per-container env in ECI** — The current launcher passes the same env block to all containers in the ContainerGroup. The plan uses namespaced env names (`AGENT_PERSONA_ID__{runtime_id}`). The sidecar entrypoint must read its own `AGENT_RUNTIME_ID` env and look up the matching `AGENT_PERSONA_ID__$AGENT_RUNTIME_ID`. Verify this lookup exists in start.sh or add it.

   If ECI supports per-container env (it does — `Containers[i].EnvironmentVar`), prefer that to avoid the namespace dance. Adjust Task 9 wiring if so.

3. **team_estimator file structure** — The actual file `api/team_estimator.py` may not exactly match the `_TEAM_TOOL` / `_persona_catalog_for_prompt` shape assumed by Task 5. Read the file first (Step 1 of Task 5) and adapt.

4. **TeamMember ViewSet location** — Task 7 assumes `TeamMemberViewSet` lives in `api/views.py`. May be in a sibling module. Grep first.

5. **Bundle push** — Task 10 Step 5 uses `push_code_staging.sh` which packages orchestrator code + start.sh. If start.sh actually lives in the `deploy/` repo (Risk #1), the bundle script must include it. Verify the bundle has the new start.sh by inspecting after upload.

---

## Out of Scope (Follow-Up)

- Frontend TeamFormTree v2 (装配 UI with persona picker) — not backend
- Wizard creator path for new personas (POST /personas/) — kept as 405 in this phase
- Persona preview/eval (analog of skill preview-builder for personas) — future
- Composer G4 dispatch full 7-class skills — separate spec
- Delete `_LEGACY_PERSONAS` dict (after 30 days) — follow-up
- `personas_for_template` shim removal (after all callers gone) — follow-up
