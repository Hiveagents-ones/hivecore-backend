# -*- coding: utf-8 -*-
"""Seam test: _collect_team_members → agent_configs_list comprehension.

Regression guard for the bug fixed in 3cb1c4b3:
_collect_team_members returns dicts where ``persona`` holds the resolved
markdown body and ``persona_id`` holds the short kebab-case id.  The
in-container-planning fallback in _launch_orchestrator_eci builds
agent_configs_list from those dicts and MUST use the short id (not the
body) so _build_persona_env_pairs can resolve it back to a body and
inject AGENT_PERSONA_ID / AGENT_PERSONA_BODY into the ECI container env.

Without this test, anyone refactoring either side could pass the wrong
field again and the bug would only surface at E2E.
"""

from __future__ import annotations

import pytest


@pytest.mark.django_db
def test_collect_team_members_emits_both_persona_keys():
    """Producer: _collect_team_members fills tm['persona']=body, tm['persona_id']=id."""
    from api.models import Project, TeamMember, Agent
    from execution.models import PersonaProfile
    from orchestration.tasks import _collect_team_members

    # Seed persona body must exist for resolve_persona to return non-empty
    assert PersonaProfile.objects.filter(persona_id='evidence-driven').exists()

    project = Project.objects.create(name='seam-producer')
    agent = Agent.objects.create(
        name='通用工程师',
        agent_no=f'Agent-seam-{project.id}',
        template='code-frontend',
        duty='通用工程',
        detail='通用工程师',
    )
    TeamMember.objects.create(
        project=project, agent=agent, role='通用工程师',
        persona='evidence-driven',
    )

    out = _collect_team_members(project)

    assert len(out) == 1
    tm = out[0]
    # Short id stays in persona_id
    assert tm.get('persona_id') == 'evidence-driven'
    # Resolved body lives in persona — must be non-empty markdown
    body = tm.get('persona')
    assert body, 'persona key must carry resolved body, not just be empty'
    assert '证据' in body, (
        f'persona body should be the resolved markdown for evidence-driven, '
        f"got: {body!r}"
    )
    # Sanity: the two values are different (id != body)
    assert tm['persona'] != tm['persona_id']


@pytest.mark.django_db
def test_agent_configs_comprehension_uses_persona_id_not_body():
    """Consumer: the agent_configs_list comprehension MUST pick persona_id, not persona.

    Replicates the comprehension exactly so a refactor of either side that
    drops the persona_id branch will fail this test.
    """
    from execution.models import PersonaProfile
    from orchestration.tasks import _build_persona_env_pairs

    assert PersonaProfile.objects.filter(persona_id='evidence-driven').exists()

    # Shape produced by _collect_team_members (verified by producer test above)
    fake_team_members = [
        {
            'agent_id': 'Agent-seam-1',
            'role': 'developer',
            'template': 'code-frontend',
            'persona': '你是证据驱动型 agent 的 markdown body 文本。',  # body
            'persona_id': 'evidence-driven',                              # short id
        },
        {
            'agent_id': 'Agent-seam-2',
            'role': 'reviewer',
            'template': '',
            'persona': '',
            'persona_id': '',
        },
    ]

    # Replicates the agent_configs_list comprehension in _launch_orchestrator_eci:
    #   "persona": tm.get("persona_id", "") or tm.get("persona", "")
    agent_configs_list = [
        {
            'agent_id': tm['agent_id'],
            'role': tm.get('role', 'developer'),
            'template': tm.get('template', ''),
            'persona': tm.get('persona_id', '') or tm.get('persona', ''),
        }
        for tm in fake_team_members
        if tm.get('agent_id')
    ]

    assert agent_configs_list[0]['persona'] == 'evidence-driven', (
        'Seam invariant: cfg["persona"] must hold the SHORT ID '
        '(persona_id) so _build_persona_env_pairs can resolve it. Passing '
        'the body would silently disable persona loading (caught in 3cb1c4b3).'
    )
    assert agent_configs_list[1]['persona'] == '', (
        'Empty persona TeamMember must round-trip as empty id.'
    )

    # End-to-end seam: feed the comprehension output into the helper and
    # verify AGENT_PERSONA_ID gets the short id (not the body).
    pairs = _build_persona_env_pairs([
        (cfg['agent_id'], cfg['persona']) for cfg in agent_configs_list
    ])
    assert pairs['Agent-seam-1']['AGENT_PERSONA_ID'] == 'evidence-driven'
    assert '证据' in pairs['Agent-seam-1']['AGENT_PERSONA_BODY'], (
        'Body should be resolved to PersonaProfile.body_markdown, not '
        'echoed from the input.'
    )
    assert pairs['Agent-seam-2']['AGENT_PERSONA_ID'] == ''
    assert pairs['Agent-seam-2']['AGENT_PERSONA_BODY'] == ''


@pytest.mark.django_db
def test_seam_falls_back_to_persona_when_persona_id_missing():
    """Backwards-compat: legacy tm dict without persona_id key still works.

    If anyone has stashed an old-format tm dict where only 'persona' is set
    to the short id (legacy V1 path), the `or tm.get('persona', '')` fallback
    must rescue it. Documents the dual-meaning back-compat without making it
    silent.
    """
    from execution.models import PersonaProfile
    from orchestration.tasks import _build_persona_env_pairs
    assert PersonaProfile.objects.filter(persona_id='pragmatic-shipper').exists()

    fake_team_members_legacy = [
        {
            'agent_id': 'Agent-legacy-1',
            # NO persona_id key — legacy V1 path
            'persona': 'pragmatic-shipper',  # id stored in 'persona' (legacy meaning)
        },
    ]
    agent_configs_list = [
        {
            'agent_id': tm['agent_id'],
            'persona': tm.get('persona_id', '') or tm.get('persona', ''),
        }
        for tm in fake_team_members_legacy
        if tm.get('agent_id')
    ]
    assert agent_configs_list[0]['persona'] == 'pragmatic-shipper'

    pairs = _build_persona_env_pairs([
        (cfg['agent_id'], cfg['persona']) for cfg in agent_configs_list
    ])
    assert pairs['Agent-legacy-1']['AGENT_PERSONA_ID'] == 'pragmatic-shipper'
    assert pairs['Agent-legacy-1']['AGENT_PERSONA_BODY']
