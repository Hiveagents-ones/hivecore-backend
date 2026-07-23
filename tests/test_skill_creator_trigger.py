"""Tests for trigger_skill_creation (P-G.5 §4.6)."""

import pytest
from unittest.mock import MagicMock, patch


@pytest.mark.asyncio
async def test_trigger_creates_skill_and_returns_metadata():
    """Happy path: LLM writes SKILL.md, OSS upload OK, backend register OK."""
    from orchestration.composer.skill_creator_trigger import trigger_skill_creation

    api_client = MagicMock()
    api_client.post.return_value = {
        'id': 1, 'name': 'fastapi-streaming',
        'version': '2026-05-15-001', 'tier': 'production',
    }

    fake_creator = MagicMock()
    # Mock creator.create_bundle to write a fake bundle dir we control.
    import tempfile, os
    workdir = tempfile.mkdtemp()
    bundle_dir = os.path.join(workdir, 'fastapi-streaming')
    os.makedirs(bundle_dir, exist_ok=True)
    with open(os.path.join(bundle_dir, 'SKILL.md'), 'w') as f:
        f.write('# Fake SKILL.md\n')
    fake_creator.create_bundle.return_value = bundle_dir

    with patch(
        'orchestration.composer.skill_creator_trigger._upload_to_oss'
    ) as mock_upload:
        mock_upload.return_value = (
            'skills/fastapi-streaming/2026-05-15-001.tar.gz',  # oss_key
            'a' * 64,  # sha256
        )
        results = await trigger_skill_creation(
            api_client=api_client,
            specs=[
                {
                    'name': 'fastapi-streaming',
                    'reason': 'Need SSE',
                    'requested_by_agent': 'backend-1',
                },
            ],
            creator=fake_creator,
            workdir_factory=lambda: workdir,
        )

    assert len(results['created']) == 1
    assert results['created'][0]['name'] == 'fastapi-streaming'
    assert results['failed'] == []
    api_client.post.assert_called_once()


@pytest.mark.asyncio
async def test_trigger_reuses_on_409_duplicate():
    """On plain 409 name collision, record the skill as ``reused`` so the
    caller installs the existing same-name release instead of dropping it."""
    from orchestration.composer.skill_creator_trigger import trigger_skill_creation

    api_client = MagicMock()
    # Simulate 409 conflict on POST /skills/.
    from httpx import HTTPStatusError, Response, Request
    fake_req = Request('POST', 'http://x/api/v1/skills/')
    err_resp = Response(409, json={'name': ['already exists']}, request=fake_req)
    api_client.post.side_effect = HTTPStatusError(
        'conflict', request=fake_req, response=err_resp,
    )

    fake_creator = MagicMock()
    import tempfile, os
    workdir = tempfile.mkdtemp()
    bundle_dir = os.path.join(workdir, 'name-clash')
    os.makedirs(bundle_dir, exist_ok=True)
    with open(os.path.join(bundle_dir, 'SKILL.md'), 'w') as f:
        f.write('# x')
    fake_creator.create_bundle.return_value = bundle_dir

    with patch(
        'orchestration.composer.skill_creator_trigger._upload_to_oss'
    ) as mock_upload:
        mock_upload.return_value = ('skills/name-clash/v1.tar.gz', 'a' * 64)
        results = await trigger_skill_creation(
            api_client=api_client,
            specs=[{'name': 'name-clash', 'reason': '...', 'requested_by_agent': 'a'}],
            creator=fake_creator,
            workdir_factory=lambda: workdir,
        )

    assert results['created'] == []
    assert results['failed'] == []
    assert len(results['reused']) == 1
    assert results['reused'][0]['name'] == 'name-clash'
    assert results['reused'][0]['requested_by_agents'] == ['a']


@pytest.mark.asyncio
async def test_trigger_skips_on_oss_failure():
    """P2: creator/upload failure → skip + record."""
    from orchestration.composer.skill_creator_trigger import trigger_skill_creation

    api_client = MagicMock()
    fake_creator = MagicMock()
    fake_creator.create_bundle.side_effect = RuntimeError('LLM unavailable')

    results = await trigger_skill_creation(
        api_client=api_client,
        specs=[{'name': 'sk-1', 'reason': '...', 'requested_by_agent': 'a'}],
        creator=fake_creator,
        workdir_factory=lambda: '/tmp/x',
    )
    assert results['created'] == []
    assert len(results['failed']) == 1
    assert 'LLM unavailable' in results['failed'][0]['reason']


@pytest.mark.asyncio
async def test_trigger_dedups_same_name_specs():
    """P3: two agents requesting the same skill share one creator call."""
    from orchestration.composer.skill_creator_trigger import trigger_skill_creation

    api_client = MagicMock()
    api_client.post.return_value = {
        'id': 1, 'name': 'shared', 'version': '2026-05-15-001',
        'tier': 'production',
    }

    fake_creator = MagicMock()
    import tempfile, os
    workdir = tempfile.mkdtemp()
    bundle_dir = os.path.join(workdir, 'shared')
    os.makedirs(bundle_dir, exist_ok=True)
    with open(os.path.join(bundle_dir, 'SKILL.md'), 'w') as f:
        f.write('# x')
    fake_creator.create_bundle.return_value = bundle_dir

    with patch(
        'orchestration.composer.skill_creator_trigger._upload_to_oss'
    ) as mock_upload:
        mock_upload.return_value = ('skills/shared/v1.tar.gz', 'a' * 64)
        results = await trigger_skill_creation(
            api_client=api_client,
            specs=[
                {'name': 'shared', 'reason': 'r1', 'requested_by_agent': 'a1'},
                {'name': 'shared', 'reason': 'r2', 'requested_by_agent': 'a2'},
            ],
            creator=fake_creator,
            workdir_factory=lambda: workdir,
        )

    # Only one bundle was created.
    assert fake_creator.create_bundle.call_count == 1
    assert len(results['created']) == 1
    assert results['created'][0]['name'] == 'shared'
    # Both requesting agents recorded.
    assert set(results['created'][0]['requested_by_agents']) == {'a1', 'a2'}


@pytest.mark.asyncio
async def test_trigger_requires_creator_kwarg():
    """Task 7 review: explicit ValueError when caller forgets to pass creator."""
    from orchestration.composer.skill_creator_trigger import trigger_skill_creation
    with pytest.raises(ValueError, match='requires creator'):
        await trigger_skill_creation(
            api_client=MagicMock(),
            specs=[{'name': 'x', 'reason': 'y', 'requested_by_agent': 'a'}],
            creator=None,
        )


@pytest.mark.asyncio
async def test_trigger_propagates_semantic_duplicate():
    """Phase B Task 16: 409 with code=SEMANTIC_DUPLICATE surfaces the dedup
    verdict payload (``similar_to`` / ``judge_reason`` / ``suggestion``) into
    the ``failed`` entry so the R4 LLM can adjust the plan."""
    from orchestration.composer.skill_creator_trigger import trigger_skill_creation

    api_client = MagicMock()
    from httpx import HTTPStatusError, Request, Response
    fake_req = Request('POST', 'http://x/api/v1/skills/')
    err_body = {
        'error': 'duplicate_or_similar',
        'code': 'SEMANTIC_DUPLICATE',
        'similar_to': {
            'name': 'django-rest-best-practices',
            'version': 'v1',
        },
        'judge_reason': 'overlap',
        'suggestion': 'use existing skill via source=catalog',
    }
    err_resp = Response(409, json=err_body, request=fake_req)
    api_client.post.side_effect = HTTPStatusError(
        'conflict', request=fake_req, response=err_resp,
    )

    fake_creator = MagicMock()
    import os
    import tempfile
    workdir = tempfile.mkdtemp()
    bundle_dir = os.path.join(workdir, 'django-rest-fancy')
    os.makedirs(bundle_dir, exist_ok=True)
    with open(os.path.join(bundle_dir, 'SKILL.md'), 'w') as f:
        f.write('# x')
    fake_creator.create_bundle.return_value = bundle_dir

    with patch(
        'orchestration.composer.skill_creator_trigger._upload_to_oss'
    ) as mock_upload:
        mock_upload.return_value = (
            'skills/django-rest-fancy/v1.tar.gz', 'a' * 64,
        )
        results = await trigger_skill_creation(
            api_client=api_client,
            specs=[
                {
                    'name': 'django-rest-fancy',
                    'reason': 'building Django REST API',
                    'requested_by_agent': 'Agent-1',
                },
            ],
            creator=fake_creator,
            workdir_factory=lambda: workdir,
        )

    assert results['created'] == []
    assert len(results['failed']) == 1
    failed = results['failed'][0]
    assert failed['name'] == 'django-rest-fancy'
    assert failed['reason'] == 'SEMANTIC_DUPLICATE'
    assert failed['similar_to']['name'] == 'django-rest-best-practices'
    assert failed['judge_reason'] == 'overlap'
    assert failed['suggestion'] == 'use existing skill via source=catalog'
    assert failed['requested_by_agents'] == ['Agent-1']


@pytest.mark.asyncio
async def test_trigger_plain_name_collision_is_distinct_from_semantic():
    """A 409 without ``code=SEMANTIC_DUPLICATE`` is a plain name collision:
    it goes into ``reused`` (install the existing release) while
    SEMANTIC_DUPLICATE stays in ``failed`` with dedup metadata."""
    from orchestration.composer.skill_creator_trigger import trigger_skill_creation

    api_client = MagicMock()
    from httpx import HTTPStatusError, Request, Response
    fake_req = Request('POST', 'http://x/api/v1/skills/')
    # Legacy 409 — no ``code`` field (plain name collision).
    err_resp = Response(
        409, json={'name': ['already exists']}, request=fake_req,
    )
    api_client.post.side_effect = HTTPStatusError(
        'conflict', request=fake_req, response=err_resp,
    )

    fake_creator = MagicMock()
    import os
    import tempfile
    workdir = tempfile.mkdtemp()
    bundle_dir = os.path.join(workdir, 'dup')
    os.makedirs(bundle_dir, exist_ok=True)
    with open(os.path.join(bundle_dir, 'SKILL.md'), 'w') as f:
        f.write('# x')
    fake_creator.create_bundle.return_value = bundle_dir

    with patch(
        'orchestration.composer.skill_creator_trigger._upload_to_oss'
    ) as mock_upload:
        mock_upload.return_value = ('skills/dup/v1.tar.gz', 'a' * 64)
        results = await trigger_skill_creation(
            api_client=api_client,
            specs=[
                {'name': 'dup', 'reason': '...', 'requested_by_agent': 'a'},
            ],
            creator=fake_creator,
            workdir_factory=lambda: workdir,
        )

    assert results['created'] == []
    assert results['failed'] == []
    assert len(results['reused']) == 1
    reused = results['reused'][0]
    assert reused['name'] == 'dup'
    assert 'name collision' in reused['reason']
    assert 'similar_to' not in reused

