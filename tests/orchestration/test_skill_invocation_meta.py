"""Tests for write_skill_invocation_meta helper."""
import json
import os
import tempfile

import pytest


def test_write_meta_creates_file_with_expected_fields():
    """Happy path: helper writes a valid JSON to <home>/skill_invocation_meta.json
    with all 6 required fields."""
    from orchestration.composer.skill_invocation_meta import (
        write_skill_invocation_meta,
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        home_root = os.path.join(tmpdir, 'agent-1')
        os.makedirs(home_root, exist_ok=True)

        write_skill_invocation_meta(
            home_root=home_root,
            project_id='proj-42',
            round_seq=3,
            agent_id='agent-1',
            skill_names=['skill-a', 'skill-b'],
            backend_url='https://mainapi.yisuitec.com',
            token_ttl_seconds=7200,
        )

        meta_path = os.path.join(home_root, 'skill_invocation_meta.json')
        assert os.path.isfile(meta_path)
        with open(meta_path, encoding='utf-8') as fh:
            meta = json.load(fh)

        assert meta['project_id'] == 'proj-42'
        assert meta['round_seq'] == 3
        assert meta['agent_id'] == 'agent-1'
        assert meta['skill_names'] == ['skill-a', 'skill-b']
        assert meta['url'] == 'https://mainapi.yisuitec.com/api/v1/skill-invocations/'
        assert isinstance(meta['token'], str) and meta['token']

        # Verify the token actually decodes back to the scope we minted with
        from api._skill_invocation_auth import verify_token
        payload = verify_token(meta['token'])
        assert payload['project_id'] == 'proj-42'
        assert payload['round_seq'] == 3
        assert payload['agent_id'] == 'agent-1'


def test_write_meta_creates_home_dir_if_missing():
    """If home_root doesn't exist yet, the helper creates it."""
    from orchestration.composer.skill_invocation_meta import (
        write_skill_invocation_meta,
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        home_root = os.path.join(tmpdir, 'agent-new', 'nested')
        # NOT pre-created

        write_skill_invocation_meta(
            home_root=home_root,
            project_id='p', round_seq=1, agent_id='a',
            skill_names=[],
            backend_url='https://x.example/',
        )

        assert os.path.isfile(
            os.path.join(home_root, 'skill_invocation_meta.json')
        )


def test_write_meta_trailing_slash_on_backend_url_handled():
    """backend_url with or without trailing slash both produce a clean URL."""
    from orchestration.composer.skill_invocation_meta import (
        write_skill_invocation_meta,
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        home_root = os.path.join(tmpdir, 'h1')
        os.makedirs(home_root)
        write_skill_invocation_meta(
            home_root=home_root,
            project_id='p', round_seq=1, agent_id='a',
            skill_names=[],
            backend_url='https://x.example/',  # trailing slash
        )
        with open(os.path.join(home_root, 'skill_invocation_meta.json')) as fh:
            meta = json.load(fh)
        assert meta['url'] == 'https://x.example/api/v1/skill-invocations/'

        home_root2 = os.path.join(tmpdir, 'h2')
        os.makedirs(home_root2)
        write_skill_invocation_meta(
            home_root=home_root2,
            project_id='p', round_seq=1, agent_id='a',
            skill_names=[],
            backend_url='https://x.example',  # no trailing slash
        )
        with open(os.path.join(home_root2, 'skill_invocation_meta.json')) as fh:
            meta = json.load(fh)
        assert meta['url'] == 'https://x.example/api/v1/skill-invocations/'


def test_write_meta_uses_caller_supplied_token():
    """When caller provides ``token=``, the helper writes it verbatim
    and does NOT attempt to mint (so it works without Django settings,
    matching the ECI container's no-Django runtime).
    """
    from orchestration.composer.skill_invocation_meta import (
        write_skill_invocation_meta,
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        home_root = os.path.join(tmpdir, 'agent-x')

        write_skill_invocation_meta(
            home_root=home_root,
            project_id='p', round_seq=1, agent_id='a',
            skill_names=['s'],
            backend_url='https://x.example',
            token='PRE_MINTED_TOKEN_FROM_CELERY',
        )

        with open(os.path.join(home_root, 'skill_invocation_meta.json')) as fh:
            meta = json.load(fh)
        assert meta['token'] == 'PRE_MINTED_TOKEN_FROM_CELERY'


def test_write_meta_empty_skill_names_still_writes():
    """Even if skill_names is empty, the meta file is still written so the
    Stop hook can run (it will just find no skills to count and POST nothing)."""
    from orchestration.composer.skill_invocation_meta import (
        write_skill_invocation_meta,
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        home_root = os.path.join(tmpdir, 'agent')
        os.makedirs(home_root)
        write_skill_invocation_meta(
            home_root=home_root,
            project_id='p', round_seq=1, agent_id='a',
            skill_names=[],
            backend_url='https://x.example',
        )
        with open(os.path.join(home_root, 'skill_invocation_meta.json')) as fh:
            meta = json.load(fh)
        assert meta['skill_names'] == []
