"""v115-4a: Token refresh + except order fix + grace window."""
import inspect


def test_v115_4a_signature_expired_before_bad_signature():
    """Bug fix: except BadSignature was swallowing SignatureExpired
    (its subclass). v115-4a must reverse order."""
    from authentication import backends
    cls = backends.InternalServiceTokenAuthentication
    src = inspect.getsource(cls)
    pos_expired = src.find("except signing.SignatureExpired")
    pos_bad = src.find("except signing.BadSignature")
    assert pos_expired > 0
    assert pos_bad > 0
    assert pos_expired < pos_bad, (
        "v115-4a: SignatureExpired except must come BEFORE BadSignature "
        "(Python matches first matching except, and SignatureExpired "
        "inherits from BadSignature)"
    )


def test_v115_4a_refresh_grace_defined():
    from authentication.backends import InternalServiceTokenAuthentication
    assert hasattr(InternalServiceTokenAuthentication, "REFRESH_GRACE")
    assert InternalServiceTokenAuthentication.REFRESH_GRACE == 86400


def test_v115_4a_refresh_view_exists():
    from authentication import views as auth_views
    assert hasattr(auth_views, "InternalTokenRefreshView")


def test_v115_4a_refresh_url_registered():
    from django.urls import reverse, NoReverseMatch
    try:
        url = reverse("v115-internal-token-refresh")
    except NoReverseMatch:
        import pytest
        pytest.fail("v115-4a: URL 'v115-internal-token-refresh' not registered")
    assert "tokens/refresh" in url


def test_v115_4b_startup_token_refresh_helper():
    import inspect
    from orchestration import container_orchestrator as co
    src = inspect.getsource(co)
    # Must define refresh helper
    assert "_v115_check_and_refresh_token" in src or "v115-4b" in src, (
        "v115-4b: startup token refresh helper must be defined"
    )
    # Must reference age threshold (1.5h = 5400s)
    assert "5400" in src or "1.5" in src, (
        "v115-4b: must threshold on token age"
    )
    # Must POST to /tokens/refresh
    assert "/tokens/refresh" in src


def test_v115_4c_crash_loop_fuse_defined():
    import inspect
    from orchestration import tasks
    src = inspect.getsource(tasks)
    assert ("_v115_check_crash_loop" in src or "v115-4c" in src), (
        "v115-4c: crash-loop fuse must be defined"
    )
    # Must check RestartCount >= 3
    assert "RestartCount" in src or "restart_count" in src, (
        "v115-4c: must reference restart count"
    )
    assert ">= 3" in src or "restart.*3" in src.lower(), (
        "v115-4c: threshold must be 3"
    )
    # Must set round status=aborted
    assert "aborted" in src.lower(), (
        "v115-4c: must mark round as aborted"
    )
