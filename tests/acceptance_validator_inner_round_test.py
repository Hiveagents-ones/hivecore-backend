"""Verify AcceptanceValidator carries current_inner_round and exposes it."""
from unittest.mock import MagicMock

from orchestration._acceptance import AcceptanceValidator


def test_acceptance_validator_stores_inner_round():
    av = AcceptanceValidator(
        config={},
        workspace=MagicMock(),
        sse=MagicMock(),
        task_board=MagicMock(global_tasks={}),
        requirement="dummy",
        current_inner_round=3,   # NEW kw-only param
    )
    assert av.current_inner_round == 3


def test_acceptance_validator_defaults_inner_round_to_1():
    av = AcceptanceValidator(
        config={},
        workspace=MagicMock(),
        sse=MagicMock(),
        task_board=MagicMock(global_tasks={}),
        requirement="dummy",
    )
    assert av.current_inner_round == 1
