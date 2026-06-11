"""Tests for skill-test-run one-shot token mint + verify."""
import os
import time

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings_test")

import pytest


@pytest.mark.django_db
def test_mint_and_verify_roundtrip():
    from api._skill_test_run_auth import mint_token, verify_token
    token = mint_token(run_id='550e8400-e29b-41d4-a716-446655440000', ttl_seconds=600)
    payload = verify_token(token)
    assert payload['run_id'] == '550e8400-e29b-41d4-a716-446655440000'


@pytest.mark.django_db
def test_verify_rejects_tampered():
    from api._skill_test_run_auth import mint_token, verify_token, TokenInvalid
    token = mint_token(run_id='abc', ttl_seconds=600)
    with pytest.raises(TokenInvalid):
        verify_token(token[:-4] + 'AAAA')


@pytest.mark.django_db
def test_verify_rejects_malformed():
    from api._skill_test_run_auth import verify_token, TokenInvalid
    with pytest.raises(TokenInvalid):
        verify_token('a.b.c')
    with pytest.raises(TokenInvalid):
        verify_token('')


@pytest.mark.django_db
def test_verify_rejects_expired():
    from api._skill_test_run_auth import mint_token, verify_token, TokenInvalid
    token = mint_token(run_id='abc', ttl_seconds=1)
    time.sleep(2)
    with pytest.raises(TokenInvalid):
        verify_token(token)


@pytest.mark.django_db
def test_mint_rejects_nonpositive_ttl():
    from api._skill_test_run_auth import mint_token
    with pytest.raises(ValueError, match='ttl_seconds'):
        mint_token(run_id='abc', ttl_seconds=0)
    with pytest.raises(ValueError, match='ttl_seconds'):
        mint_token(run_id='abc', ttl_seconds=-1)


@pytest.mark.django_db
def test_mint_accepts_uuid_object():
    """run_id might be a uuid.UUID object — should coerce to str."""
    import uuid
    from api._skill_test_run_auth import mint_token, verify_token
    rid = uuid.uuid4()
    token = mint_token(run_id=rid, ttl_seconds=60)
    payload = verify_token(token)
    assert payload['run_id'] == str(rid)
