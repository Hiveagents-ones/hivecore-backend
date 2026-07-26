"""Tests for observability.sms_notify + ExecutionRound SMS hooks."""

from unittest.mock import patch

import pytest


# ---------------------------------------------------------------------------
# resolve_phone / display name
# ---------------------------------------------------------------------------

class _FakeUser:
    def __init__(self, username='', first_name='', uid=1):
        self.username = username
        self.first_name = first_name
        self.id = uid


def test_resolve_phone_from_phone_username():
    from observability.sms_notify import resolve_phone
    assert resolve_phone(_FakeUser('phone_13812345678')) == '13812345678'


@pytest.mark.parametrize('username', [
    'alice',                    # plain username
    'phone_12345',              # too short
    'phone_23812345678',        # invalid prefix (not 1[3-9])
    'wx_openid_abc',            # social account
    '',                         # empty
])
def test_resolve_phone_rejects_non_phone_usernames(username):
    from observability.sms_notify import resolve_phone
    assert resolve_phone(_FakeUser(username)) is None


def test_display_name_prefers_first_name_and_truncates():
    from observability.sms_notify import _display_name
    u = _FakeUser('phone_13812345678', first_name='一个非常非常非常长的昵称超过十二个字')
    assert _display_name(u, '13812345678') == '一个非常非常非常长的昵称'
    u2 = _FakeUser('phone_13812345678', first_name='')
    assert _display_name(u2, '13812345678') == '5678'


# ---------------------------------------------------------------------------
# send_project_status_sms guards
# ---------------------------------------------------------------------------

def test_send_skips_without_config():
    """Missing Tencent config → False without importing the SDK."""
    from observability import sms_notify
    with patch.object(sms_notify, '_notify_config', return_value=None):
        assert sms_notify.send_project_status_sms(
            _FakeUser('phone_13812345678'), '已交付') is False


def test_send_skips_non_phone_account():
    from observability import sms_notify
    cfg = {
        'secret_id': 'x', 'secret_key': 'x', 'sdk_app_id': 'x',
        'sign_name': 'ONES', 'template_id': '2611089',
        'region': 'ap-guangzhou',
    }
    with patch.object(sms_notify, '_notify_config', return_value=cfg):
        assert sms_notify.send_project_status_sms(
            _FakeUser('alice'), '已交付') is False


# ---------------------------------------------------------------------------
# ExecutionRound transition hooks
# ---------------------------------------------------------------------------

def _make_round(slug, status='running'):
    from api.models import Project
    from execution.models import ExecutionRound
    from tenants.models import Tenant
    t = Tenant.objects.create(name='t', slug=slug)
    p = Project.objects.create(name='p', tenant=t)
    return ExecutionRound.objects.create(
        project=p, tenant=t, round_number=1, status=status,
    )


@pytest.mark.django_db
def test_complete_queues_delivered_sms():
    er = _make_round('sms-complete')
    with patch(
        'observability.sms_notify.queue_round_status_sms',
    ) as mock_q:
        er.complete(summary='done')
    mock_q.assert_called_once()
    assert mock_q.call_args.args[1] == '已交付'


@pytest.mark.django_db
def test_fail_queues_failed_sms():
    er = _make_round('sms-fail')
    with patch(
        'observability.sms_notify.queue_round_status_sms',
    ) as mock_q:
        er.fail('boom')
    mock_q.assert_called_once()
    assert mock_q.call_args.args[1] == '执行失败'


@pytest.mark.django_db
def test_mark_waiting_user_queues_confirm_sms_once():
    er = _make_round('sms-gate')
    with patch(
        'observability.sms_notify.queue_round_status_sms',
    ) as mock_q:
        er.mark_waiting_user()
        er.mark_waiting_user()  # idempotent re-mark must not double-send
    assert mock_q.call_count == 1
    assert mock_q.call_args.args[1] == '等待您确认'


@pytest.mark.django_db
def test_terminal_round_does_not_resend_on_refail():
    er = _make_round('sms-refail', status='failed')
    with patch(
        'observability.sms_notify.queue_round_status_sms',
    ) as mock_q:
        er.fail('again')
    mock_q.assert_not_called()


@pytest.mark.django_db
def test_cancel_sends_no_sms():
    er = _make_round('sms-cancel')
    with patch(
        'observability.sms_notify.queue_round_status_sms',
    ) as mock_q:
        er.cancel()
    mock_q.assert_not_called()


@pytest.mark.django_db
def test_hook_swallows_notify_errors():
    """A broken notify layer must never break the state machine."""
    er = _make_round('sms-broken')
    with patch(
        'observability.sms_notify.queue_round_status_sms',
        side_effect=RuntimeError('sms down'),
    ):
        er.complete(summary='ok')
    er.refresh_from_db()
    assert er.status == 'completed'


# ---------------------------------------------------------------------------
# queue_round_status_sms wiring
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_queue_noop_without_config():
    """No Tencent config → no owner walk, no task scheduling."""
    from observability import sms_notify
    er = _make_round('sms-nocfg')
    with patch.object(sms_notify, '_notify_config', return_value=None), \
            patch('observability.notifications._owner_of_round') as mock_owner:
        sms_notify.queue_round_status_sms(er, '已交付')
    mock_owner.assert_not_called()


@pytest.mark.django_db
def test_queue_schedules_task_on_commit(django_capture_on_commit_callbacks):
    from django.contrib.auth.models import User
    from observability import sms_notify
    er = _make_round('sms-queue')
    owner = User.objects.create(
        username='phone_13812345678', first_name='5678')
    cfg = {
        'secret_id': 'x', 'secret_key': 'x', 'sdk_app_id': 'x',
        'sign_name': 'ONES', 'template_id': '2611089',
        'region': 'ap-guangzhou',
    }
    with patch.object(sms_notify, '_notify_config', return_value=cfg), \
            patch('observability.notifications._owner_of_round',
                  return_value=owner), \
            patch('execution.tasks.send_round_status_sms') as mock_task:
        with django_capture_on_commit_callbacks(execute=True):
            sms_notify.queue_round_status_sms(er, '等待您确认')
    mock_task.delay.assert_called_once_with(owner.id, '等待您确认')
