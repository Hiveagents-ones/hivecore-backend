"""Tests the orchestrator pause-and-wait gate logic in isolation.

The gate function is a free helper in container_orchestrator (importable
without instantiating the orchestrator class).
"""

from unittest.mock import MagicMock


def test_gate_skips_when_no_proposal_needed():
    from orchestration.container_orchestrator import _wait_for_skill_approval

    client = MagicMock()
    result = _wait_for_skill_approval(
        api_client=client,
        round_id='00000000-0000-0000-0000-000000000001',
        round_seq=0,
        proposed_skills=[],
        auto_install=['platform-skill'],
        poll_interval_sec=0.01,
        timeout_sec=10,
    )
    assert result['final_skills'] == ['platform-skill']
    assert result['decided_via'] == 'auto_approved_empty'
    client.post.assert_not_called()
    client.get.assert_not_called()


def test_gate_polls_until_approved():
    from orchestration.container_orchestrator import _wait_for_skill_approval

    client = MagicMock()
    client.post.return_value = {'id': 42, 'status': 'pending'}
    client.get.side_effect = [
        {'id': 42, 'status': 'pending', 'final_skills': None},
        {'id': 42, 'status': 'pending', 'final_skills': None},
        {'id': 42, 'status': 'approved', 'final_skills': ['tenant-skill']},
    ]
    result = _wait_for_skill_approval(
        api_client=client,
        round_id='00000000-0000-0000-0000-000000000001',
        round_seq=0,
        proposed_skills=[{'name': 'tenant-skill'}],
        auto_install=['platform-skill'],
        poll_interval_sec=0.01,
        timeout_sec=10,
    )
    assert set(result['final_skills']) == {'platform-skill', 'tenant-skill'}
    assert result['decided_via'] == 'approved'
    assert client.get.call_count == 3


def test_gate_auto_rejects_on_timeout():
    from orchestration.container_orchestrator import _wait_for_skill_approval

    client = MagicMock()
    client.post.return_value = {'id': 42, 'status': 'pending'}
    client.get.return_value = {
        'id': 42, 'status': 'pending', 'final_skills': None,
    }
    client.decide_proposal = MagicMock(return_value={
        'id': 42, 'status': 'auto_rejected', 'final_skills': [],
    })
    result = _wait_for_skill_approval(
        api_client=client,
        round_id='00000000-0000-0000-0000-000000000001',
        round_seq=0,
        proposed_skills=[{'name': 'tenant-skill'}],
        auto_install=['platform-skill'],
        poll_interval_sec=0.01,
        timeout_sec=0.05,
    )
    assert result['final_skills'] == ['platform-skill']
    assert result['decided_via'] == 'auto_rejected_timeout'
    assert 'tenant-skill' in result['rejected_skills']


def test_gate_handles_user_reject():
    from orchestration.container_orchestrator import _wait_for_skill_approval

    client = MagicMock()
    client.post.return_value = {'id': 42, 'status': 'pending'}
    client.get.side_effect = [
        {'id': 42, 'status': 'pending', 'final_skills': None},
        {'id': 42, 'status': 'rejected', 'final_skills': []},
    ]
    result = _wait_for_skill_approval(
        api_client=client,
        round_id='00000000-0000-0000-0000-000000000001',
        round_seq=0,
        proposed_skills=[{'name': 'tenant-skill'}],
        auto_install=[],
        poll_interval_sec=0.01,
        timeout_sec=10,
    )
    assert result['final_skills'] == []
    assert result['decided_via'] == 'rejected'
    assert 'tenant-skill' in result['rejected_skills']
