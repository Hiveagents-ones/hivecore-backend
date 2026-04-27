"""Tests for the public supporter-stats endpoint."""
import pytest
from rest_framework.test import APIClient

from tenants.models import Tenant


@pytest.mark.django_db
def test_supporter_stats_empty():
    """No supporters yet → remaining=100."""
    c = APIClient()  # no auth
    resp = c.get('/api/v1/tenant/supporter-stats/')
    assert resp.status_code == 200
    assert resp.json() == {
        'total_limit': 100,
        'current_count': 0,
        'remaining': 100,
    }


@pytest.mark.django_db
def test_supporter_stats_with_supporters():
    """Counts only tenants with non-null, non-empty supporter_number."""
    Tenant.objects.create(name='s1', slug='s1', api_key='k1', supporter_number='001')
    Tenant.objects.create(name='s2', slug='s2', api_key='k2', supporter_number='002')
    Tenant.objects.create(name='ns', slug='ns', api_key='kn')  # no supporter
    Tenant.objects.create(name='es', slug='es', api_key='ke', supporter_number='')  # empty

    c = APIClient()
    resp = c.get('/api/v1/tenant/supporter-stats/')
    assert resp.status_code == 200
    body = resp.json()
    assert body['total_limit'] == 100
    assert body['current_count'] == 2
    assert body['remaining'] == 98


@pytest.mark.django_db
def test_supporter_stats_no_auth_required():
    """Endpoint must work without any credentials."""
    c = APIClient()  # explicitly no auth
    resp = c.get('/api/v1/tenant/supporter-stats/')
    assert resp.status_code == 200


@pytest.mark.django_db
def test_supporter_stats_sold_out():
    """100 supporters → remaining=0."""
    for i in range(1, 101):
        Tenant.objects.create(
            name=f's{i}', slug=f's{i}', api_key=f'k{i}',
            supporter_number=f'{i:03d}',
        )
    c = APIClient()
    resp = c.get('/api/v1/tenant/supporter-stats/')
    assert resp.json() == {
        'total_limit': 100,
        'current_count': 100,
        'remaining': 0,
    }
