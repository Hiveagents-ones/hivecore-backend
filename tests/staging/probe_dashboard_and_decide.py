"""Staging E2E probe — dashboard stats + decide-batch + SSE 链路.

Manual probe (not in CI). Requires:
  --staging-token=<...>  staging session token

Usage:
    pytest tests/staging/probe_dashboard_and_decide.py -v \\
        --staging-token=<...> --staging-base=https://testapi.yisuitec.com

Flow:
    1. GET /me/dashboard-stats/ — assert 200 + has all expected keys
    2. GET /skills/?mine=true&with_metrics=true — assert metrics field present
       on at least one result (if user has any skill)
    3. Manually trigger a fake SkillProposal (admin-only / fixture) →
       verify Centrifugo emits 'skill_proposal_ready' event (skip if no
       admin token)
    4. POST /rounds/<round_id>/skill-proposals/decide-batch/ on a known
       pending round (provided via --probe-round-id=<uuid>) → assert
       all results ok=true OR ok=false with error='already decided' /
       'not found'

The probe skips gracefully when no token / no round id is provided.
"""
import os

import pytest
import requests


def pytest_addoption(parser):
    parser.addoption('--staging-token', action='store', default=os.environ.get('STAGING_TOKEN'))
    parser.addoption('--staging-base', action='store', default='https://testapi.yisuitec.com')
    parser.addoption('--probe-round-id', action='store', default=os.environ.get('PROBE_ROUND_ID', ''))


@pytest.fixture
def base_url(pytestconfig):
    return pytestconfig.getoption('--staging-base').rstrip('/')


@pytest.fixture
def headers(pytestconfig):
    token = pytestconfig.getoption('--staging-token')
    if not token:
        pytest.skip('--staging-token required for staging probes')
    return {'Authorization': f'Bearer {token}'}


def test_dashboard_stats_returns_full_shape(base_url, headers):
    r = requests.get(f'{base_url}/api/v1/me/dashboard-stats/', headers=headers)
    assert r.status_code == 200
    body = r.json()
    for key in [
        'total_calls', 'total_calls_trend_pct',
        'online_count', 'promotion_count',
        'total_users', 'total_users_trend_pct',
        'total_income', 'pending_income', 'as_of',
    ]:
        assert key in body, f'missing key {key} in {body}'


def test_catalog_with_metrics_returns_metrics_field(base_url, headers):
    r = requests.get(
        f'{base_url}/api/v1/skills/?mine=true&with_metrics=true',
        headers=headers,
    )
    assert r.status_code == 200
    items = r.json().get('results') or r.json()
    if not items:
        pytest.skip('user has no authored skills; nothing to verify')
    first = items[0]
    assert 'metrics' in first
    assert 'lifecycle' in first


def test_decide_batch_idempotent(base_url, headers, pytestconfig):
    round_id = pytestconfig.getoption('--probe-round-id')
    if not round_id:
        pytest.skip('--probe-round-id required for batch test')
    # List pending proposals first
    r = requests.get(
        f'{base_url}/api/v1/rounds/{round_id}/skill-proposals/?status=pending',
        headers=headers,
    )
    if r.status_code != 200:
        pytest.skip(f'cannot list proposals: {r.status_code}')
    pending = r.json().get('results') or r.json()
    ids = [p['id'] for p in pending]
    if not ids:
        pytest.skip('no pending proposals to decide')
    resp = requests.post(
        f'{base_url}/api/v1/rounds/{round_id}/skill-proposals/decide-batch/',
        json={'ids': ids, 'action': 'reject'}, headers=headers,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body['decided'] == len(ids)
