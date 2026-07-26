"""Tests for the ScheduledRound CRUD API (P2 frontend contract)."""

import pytest
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from execution.views import ScheduledRoundViewSet


def _fixture(slug):
    from api.models import Project
    from django.contrib.auth import get_user_model
    from tenants.models import Tenant

    tenant = Tenant.objects.create(name='t', slug=slug)
    project = Project.objects.create(name='p', tenant=tenant)
    user = get_user_model().objects.create(username=f'u-{slug}', password='x')
    return tenant, project, user


def _call(view_action, tenant, user, *, data=None, pk=None, query=''):
    factory = APIRequestFactory()
    method, action_map = view_action
    url = f'/api/v1/execution/scheduled-rounds/{query}'
    raw = getattr(factory, method)(url, data, format='json')
    raw.tenant = tenant
    force_authenticate(raw, user=user)
    view = ScheduledRoundViewSet.as_view(action_map)
    return view(raw, pk=pk) if pk else view(raw)


LIST = ('get', {'get': 'list'})
CREATE = ('post', {'post': 'create'})
PATCH = ('patch', {'patch': 'partial_update'})
DELETE = ('delete', {'delete': 'destroy'})
PAUSE = ('post', {'post': 'pause'})
RESUME = ('post', {'post': 'resume'})
TEMPLATES = ('get', {'get': 'templates'})


@pytest.mark.django_db
def test_create_sets_tenant_and_defaults_next_run():
    tenant, project, user = _fixture('sr-create')
    resp = _call(CREATE, tenant, user, data={
        'project': project.id,
        'name': '每日巡检',
        'requirement_template': '巡检站点并输出报告',
        'interval_minutes': 1440,
    })
    assert resp.status_code == 201, resp.data
    from execution.models import ScheduledRound
    sched = ScheduledRound.objects.get(id=resp.data['id'])
    assert sched.tenant_id == tenant.id
    assert sched.enabled is True
    assert sched.next_run_at is not None
    assert sched.next_run_at <= timezone.now()


@pytest.mark.django_db
def test_create_rejects_cross_tenant_project():
    tenant, _, user = _fixture('sr-xtenant')
    from api.models import Project
    from tenants.models import Tenant
    other = Tenant.objects.create(name='o', slug='sr-xtenant-other')
    foreign_project = Project.objects.create(name='fp', tenant=other)
    resp = _call(CREATE, tenant, user, data={
        'project': foreign_project.id,
        'name': 'x',
        'requirement_template': 'x',
        'interval_minutes': 60,
    })
    assert resp.status_code == 400
    assert 'project' in resp.data


@pytest.mark.django_db
def test_create_rejects_interval_below_floor():
    tenant, project, user = _fixture('sr-floor')
    resp = _call(CREATE, tenant, user, data={
        'project': project.id,
        'name': 'x',
        'requirement_template': 'x',
        'interval_minutes': 5,
    })
    assert resp.status_code == 400
    assert 'interval_minutes' in resp.data


@pytest.mark.django_db
def test_list_is_tenant_scoped_and_project_filterable():
    tenant, project, user = _fixture('sr-list')
    from execution.models import ScheduledRound
    ScheduledRound.objects.create(
        tenant=tenant, project=project, name='mine',
        requirement_template='x', interval_minutes=60,
        next_run_at=timezone.now(),
    )
    other_t, other_p, _ = _fixture('sr-list-other')
    ScheduledRound.objects.create(
        tenant=other_t, project=other_p, name='theirs',
        requirement_template='x', interval_minutes=60,
        next_run_at=timezone.now(),
    )
    resp = _call(LIST, tenant, user)
    names = [row['name'] for row in resp.data['results']] \
        if isinstance(resp.data, dict) and 'results' in resp.data \
        else [row['name'] for row in resp.data]
    assert names == ['mine']

    resp2 = _call(LIST, tenant, user, query=f'?project={other_p.id}')
    rows = resp2.data['results'] \
        if isinstance(resp2.data, dict) and 'results' in resp2.data \
        else resp2.data
    assert rows == []


@pytest.mark.django_db
def test_pause_and_resume_cycle():
    tenant, project, user = _fixture('sr-pause')
    from execution.models import ScheduledRound
    sched = ScheduledRound.objects.create(
        tenant=tenant, project=project, name='s',
        requirement_template='x', interval_minutes=60,
        next_run_at=timezone.now(), consecutive_failures=2,
    )
    resp = _call(PAUSE, tenant, user, pk=str(sched.id))
    assert resp.status_code == 200
    sched.refresh_from_db()
    assert sched.enabled is False

    resp = _call(RESUME, tenant, user, pk=str(sched.id))
    assert resp.status_code == 200
    sched.refresh_from_db()
    assert sched.enabled is True
    assert sched.consecutive_failures == 0


@pytest.mark.django_db
def test_patch_cannot_touch_bookkeeping_fields():
    tenant, project, user = _fixture('sr-patch')
    from execution.models import ScheduledRound
    sched = ScheduledRound.objects.create(
        tenant=tenant, project=project, name='s',
        requirement_template='x', interval_minutes=60,
        next_run_at=timezone.now(), consecutive_failures=1,
        last_round_id='keep-me',
    )
    resp = _call(PATCH, tenant, user, pk=str(sched.id), data={
        'name': 'renamed',
        'consecutive_failures': 99,
        'last_round_id': 'hacked',
    })
    assert resp.status_code == 200, resp.data
    sched.refresh_from_db()
    assert sched.name == 'renamed'
    assert sched.consecutive_failures == 1
    assert sched.last_round_id == 'keep-me'


@pytest.mark.django_db
def test_delete_removes_schedule():
    tenant, project, user = _fixture('sr-del')
    from execution.models import ScheduledRound
    sched = ScheduledRound.objects.create(
        tenant=tenant, project=project, name='s',
        requirement_template='x', interval_minutes=60,
        next_run_at=timezone.now(),
    )
    resp = _call(DELETE, tenant, user, pk=str(sched.id))
    assert resp.status_code == 204
    assert not ScheduledRound.objects.filter(id=sched.id).exists()


@pytest.mark.django_db
def test_templates_returns_operational_presets():
    tenant, _, user = _fixture('sr-tmpl')
    resp = _call(TEMPLATES, tenant, user)
    assert resp.status_code == 200
    data = resp.data
    assert isinstance(data, list)
    assert len(data) == 3
    assert {t['key'] for t in data} == {
        'weekly-report', 'daily-inspection', 'periodic-update',
    }
    for t in data:
        for field in (
            'key', 'name', 'description',
            'requirement_template', 'interval_minutes', 'options',
        ):
            assert field in t, f'missing field {field!r} in {t.get("key")}'
        assert isinstance(t['requirement_template'], str)
        assert t['requirement_template'].strip()
        assert t['interval_minutes'] >= 30
