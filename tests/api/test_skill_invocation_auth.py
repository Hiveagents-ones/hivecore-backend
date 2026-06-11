"""Tests for skill-invocation one-shot token mint + verify."""
import os
import time

# Must precede any Django-aware import — settings are read at import time.
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings_test")

import pytest


@pytest.mark.django_db
def test_mint_and_verify_roundtrip():
    """A freshly minted token must verify, and the verified payload must
    match the scope it was minted with."""
    from api._skill_invocation_auth import mint_token, verify_token

    token = mint_token(
        project_id='proj-1',
        round_seq=42,
        agent_id='agent-1',
        ttl_seconds=600,
    )

    payload = verify_token(token)
    assert payload['project_id'] == 'proj-1'
    assert payload['round_seq'] == 42
    assert payload['agent_id'] == 'agent-1'


@pytest.mark.django_db
def test_verify_rejects_tampered_token():
    from api._skill_invocation_auth import mint_token, verify_token, TokenInvalid

    token = mint_token(
        project_id='proj-1',
        round_seq=42,
        agent_id='agent-1',
        ttl_seconds=600,
    )
    tampered = token[:-4] + 'AAAA'
    with pytest.raises(TokenInvalid):
        verify_token(tampered)


@pytest.mark.django_db
def test_verify_rejects_malformed_token():
    from api._skill_invocation_auth import verify_token, TokenInvalid
    with pytest.raises(TokenInvalid):
        verify_token('not.a.valid.token.at.all')
    with pytest.raises(TokenInvalid):
        verify_token('')


@pytest.mark.django_db
def test_verify_rejects_expired_token():
    from api._skill_invocation_auth import mint_token, verify_token, TokenInvalid

    token = mint_token(
        project_id='proj-1',
        round_seq=42,
        agent_id='agent-1',
        ttl_seconds=1,
    )
    time.sleep(2)
    with pytest.raises(TokenInvalid):
        verify_token(token)


@pytest.mark.django_db
def test_mint_accepts_int_project_id_and_stringifies():
    """project_id is FK to api.Project (int). Token payload stores as str
    so the wire format from sidecar matches."""
    from api._skill_invocation_auth import mint_token, verify_token
    token = mint_token(
        project_id=42,  # int
        round_seq=1,
        agent_id='agent-1',
        ttl_seconds=600,
    )
    payload = verify_token(token)
    assert payload['project_id'] == '42'  # str-coerced


@pytest.mark.django_db
def test_verify_rejects_multi_dot_token():
    """A token with extra dots must be rejected explicitly as malformed,
    not silently sliced via split(maxsplit=1) and then bounced by HMAC."""
    from api._skill_invocation_auth import verify_token, TokenInvalid
    with pytest.raises(TokenInvalid, match='malformed'):
        verify_token('a.b.c.d')


@pytest.mark.django_db
def test_mint_rejects_nonpositive_ttl():
    """ttl_seconds <= 0 would mint an already-expired token; reject up front."""
    from api._skill_invocation_auth import mint_token
    with pytest.raises(ValueError, match='ttl_seconds'):
        mint_token(project_id='p', round_seq=1, agent_id='a', ttl_seconds=0)
    with pytest.raises(ValueError, match='ttl_seconds'):
        mint_token(project_id='p', round_seq=1, agent_id='a', ttl_seconds=-5)
