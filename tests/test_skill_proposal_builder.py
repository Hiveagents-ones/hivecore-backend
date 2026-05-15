"""Unit tests for :func:`build_proposal` (P-G.4 Task 7 + Phase A.1).

The builder now talks to the backend over HTTP (Phase A.1 hotfix --
the ECI container has no Django ORM). Tests use a ``MagicMock``
api_client that fakes the two relevant endpoints:

  * ``GET /api/v1/skills/?name=...`` -- catalog (returns ``{results: [...]}``)
  * ``GET /api/v1/projects/<id>/skill-grants/?name=...`` -- grants
    (returns ``{granted_skill_names: [...]}``)
"""

from unittest.mock import MagicMock

from orchestration.composer.skill_proposal_builder import build_proposal


def _mk_client(catalog_items, granted_names=None):
    """Build a MagicMock api_client returning given catalog + grants payloads.

    Args:
        catalog_items (`list[dict]`):
            Pre-baked ``SkillCatalogSerializer``-shaped items returned
            from the ``/api/v1/skills/`` endpoint.
        granted_names (`list[str] | None`):
            Names returned from the ``/api/v1/projects/.../skill-grants/``
            endpoint. Defaults to empty.

    Returns:
        :class:`unittest.mock.MagicMock`:
            A mock with ``.get(path)`` wired via ``side_effect``.
    """
    granted_names = granted_names or []
    client = MagicMock()

    def _get(path, params=None):
        if path.startswith('/api/v1/skills/'):
            return {'results': catalog_items}
        if path.startswith('/api/v1/projects/') and 'skill-grants' in path:
            return {'granted_skill_names': granted_names}
        return {}

    client.get.side_effect = _get
    return client


def test_builder_partitions_platform_and_proposed():
    """Platform skill -> auto_install; tenant skill -> to_propose."""
    catalog = [
        {
            'name': 'django-orm-basics', 'is_platform': True,
            'est_cost_cny': None,
            'description_short': 'Django ORM intro',
        },
        {
            'name': 'tenant-skill', 'is_platform': False,
            'est_cost_cny': '0.0500',
            'description_short': 'Tenant skill',
            'royalty_percent': '10',
        },
    ]
    client = _mk_client(catalog)
    result = build_proposal(
        api_client=client,
        project_id=1,
        suggested_by_agent={
            'backend-1': ['django-orm-basics', 'tenant-skill'],
            'frontend-1': ['django-orm-basics'],
        },
    )
    assert set(result['auto_install']) == {'django-orm-basics'}
    assert len(result['to_propose']) == 1
    item = result['to_propose'][0]
    assert item['name'] == 'tenant-skill'
    assert item['requested_by_agents'] == ['backend-1']
    assert item['est_cost_cny'] == '0.0500'
    assert item['royalty_percent'] == '10'


def test_builder_drops_granted_skills():
    """Already-granted skill goes to auto_install, not to_propose."""
    catalog = [
        {
            'name': 'tenant-skill', 'is_platform': False,
            'est_cost_cny': '0.0500',
            'description_short': 'Tenant skill',
        },
    ]
    client = _mk_client(catalog, granted_names=['tenant-skill'])
    result = build_proposal(
        api_client=client,
        project_id=1,
        suggested_by_agent={'a': ['tenant-skill']},
    )
    assert 'tenant-skill' in result['auto_install']
    assert result['to_propose'] == []


def test_builder_ignores_unknown_skill():
    """Skill name that doesn't resolve goes to ``unknown`` (and is dropped)."""
    client = _mk_client(catalog_items=[])
    result = build_proposal(
        api_client=client,
        project_id=1,
        suggested_by_agent={'a': ['nonexistent-skill']},
    )
    assert result['unknown'] == ['nonexistent-skill']
    assert result['to_propose'] == []
    assert result['auto_install'] == []


def test_builder_empty_suggestions_is_noop():
    """Empty input short-circuits without hitting HTTP."""
    client = _mk_client([])
    result = build_proposal(
        api_client=client,
        project_id=1,
        suggested_by_agent={},
    )
    assert result == {'auto_install': [], 'to_propose': [], 'unknown': []}
    client.get.assert_not_called()


def test_builder_skips_grants_lookup_when_no_project():
    """``project_id=None`` skips the grants endpoint entirely."""
    catalog = [
        {
            'name': 'tenant-skill', 'is_platform': False,
            'est_cost_cny': '0.0500',
            'description_short': 'Tenant skill',
        },
    ]
    client = _mk_client(catalog)
    result = build_proposal(
        api_client=client,
        project_id=None,
        suggested_by_agent={'a': ['tenant-skill']},
    )
    # Only the catalog endpoint should have been hit.
    paths = [call.args[0] for call in client.get.call_args_list]
    assert any(p.startswith('/api/v1/skills/') for p in paths)
    assert not any('skill-grants' in p for p in paths)
    # Without grants, tenant skill must end up in to_propose.
    assert result['auto_install'] == []
    assert len(result['to_propose']) == 1
    assert result['to_propose'][0]['name'] == 'tenant-skill'
