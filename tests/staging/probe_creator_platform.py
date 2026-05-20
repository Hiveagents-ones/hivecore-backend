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
