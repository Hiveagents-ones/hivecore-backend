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
