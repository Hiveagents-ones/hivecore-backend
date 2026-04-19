# -*- coding: utf-8 -*-
"""v108 T4 — micro-fix must actually patch ``api_spec.json``.

Background: v107.0 smoke rounds showed the contract-drift micro-fix
making zero progress (R1 7→7 undeclared URLs, R2 6→6).  The root
cause was that no code path ever wrote proposed entries back to
``/workspace/shared/contracts/api_spec.json`` — the "micro-fix" was
only A2A fix messages to agents about **port** issues, and T3 later
demoted drift from a blocking issue, so drift never even reached
that code path anymore.  T4 adds a dedicated
``_micro_fix_contract_drift`` method that:

1. Takes drift entries from ``_check_contract_drift``.
2. Asks the LLM for minimal contract entries for the undeclared URLs.
3. Appends accepted entries to ``api_spec.json`` on disk.
4. Returns the number of entries added so the caller can prune its
   stashed drift list.

These tests pin the contract of that function — no real network,
no real LLM, just the plumbing + shape + regression guards.
"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch


def _build_orch(shared_dir: str):
    """Construct a bare orchestrator wired to a temp shared dir."""
    from orchestration.container_orchestrator import (
        ContainerOrchestrator,
    )

    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orch._shared_dir = shared_dir
    orch.config = {}
    return orch


def _fake_llm_response(text: str) -> AsyncMock:
    """Build an AsyncAnthropic client whose messages.create returns
    a response with content=[TextBlock(text=...)]."""
    block = SimpleNamespace(type="text", text=text)
    resp = SimpleNamespace(content=[block])
    client = MagicMock()
    client.messages = MagicMock()
    client.messages.create = AsyncMock(return_value=resp)
    return client


def test_micro_fix_appends_missing_paths_to_api_spec():
    """Given drift entries + a valid LLM JSON-array response, the
    missing paths are appended to ``api_spec.json`` on disk."""
    with tempfile.TemporaryDirectory() as tmp:
        shared = os.path.join(tmp, "shared")
        contracts_dir = os.path.join(shared, "contracts")
        os.makedirs(contracts_dir, exist_ok=True)
        spec_path = os.path.join(contracts_dir, "api_spec.json")
        # Pre-seed one declared path.
        with open(spec_path, "w", encoding="utf-8") as f:
            json.dump(
                [{
                    "path": "/api/existing",
                    "method": "GET",
                    "provider": "backend",
                    "consumer": "frontend",
                    "description": "preexisting endpoint",
                }],
                f,
            )

        orch = _build_orch(shared)
        drift = [
            {
                "type": "contract_drift",
                "url": "/api/new1",
                "message": "frontend calls /api/new1",
            },
            {
                "type": "contract_drift",
                "url": "/api/new2",
                "message": "frontend calls /api/new2",
            },
        ]

        llm_text = json.dumps([
            {
                "path": "/api/new1", "method": "GET",
                "provider": "backend", "consumer": "frontend",
                "description": "list new1",
            },
            {
                "path": "/api/new2", "method": "POST",
                "provider": "backend", "consumer": "frontend",
                "description": "create new2",
            },
        ])
        fake_client = _fake_llm_response(llm_text)

        with patch(
            "anthropic.AsyncAnthropic", return_value=fake_client,
        ):
            added = asyncio.run(orch._micro_fix_contract_drift(
                drift,
                llm_config={
                    "anthropic_api_key": "k",
                    "anthropic_base_url": "http://x",
                    "model": "claude-test",
                },
            ))

        assert added == 2, f"expected 2 entries added, got {added}"
        with open(spec_path, encoding="utf-8") as f:
            final = json.load(f)
        paths = {e.get("path") for e in final}
        assert paths == {
            "/api/existing", "/api/new1", "/api/new2",
        }, f"unexpected paths: {paths}"


def test_micro_fix_no_duplicate_when_llm_proposes_existing_path():
    """If the LLM hallucinates an existing path, it must NOT be
    duplicated; only genuinely missing paths are added."""
    with tempfile.TemporaryDirectory() as tmp:
        shared = os.path.join(tmp, "shared")
        contracts_dir = os.path.join(shared, "contracts")
        os.makedirs(contracts_dir, exist_ok=True)
        spec_path = os.path.join(contracts_dir, "api_spec.json")
        with open(spec_path, "w", encoding="utf-8") as f:
            json.dump(
                [{
                    "path": "/api/dup",
                    "method": "GET",
                    "provider": "backend",
                    "consumer": "frontend",
                    "description": "",
                }],
                f,
            )

        orch = _build_orch(shared)
        drift = [
            {
                "type": "contract_drift", "url": "/api/real",
                "message": "fetch /api/real",
            },
        ]
        # LLM mischievously proposes /api/dup too.
        llm_text = json.dumps([
            {
                "path": "/api/dup", "method": "GET",
                "provider": "backend", "consumer": "frontend",
                "description": "this one already exists",
            },
            {
                "path": "/api/real", "method": "GET",
                "provider": "backend", "consumer": "frontend",
                "description": "genuinely new",
            },
        ])
        fake_client = _fake_llm_response(llm_text)

        with patch(
            "anthropic.AsyncAnthropic", return_value=fake_client,
        ):
            added = asyncio.run(orch._micro_fix_contract_drift(
                drift,
                llm_config={
                    "anthropic_api_key": "k",
                    "anthropic_base_url": "http://x",
                    "model": "claude-test",
                },
            ))

        assert added == 1
        with open(spec_path, encoding="utf-8") as f:
            final = json.load(f)
        dup_count = sum(
            1 for e in final if e.get("path") == "/api/dup"
        )
        assert dup_count == 1, (
            f"path /api/dup must not be duplicated; got "
            f"{dup_count} copies: {final}"
        )


def test_micro_fix_handles_empty_llm_response():
    """Non-JSON / empty LLM output must return 0 and leave the spec
    unchanged so drift still surfaces as feedback."""
    with tempfile.TemporaryDirectory() as tmp:
        shared = os.path.join(tmp, "shared")
        contracts_dir = os.path.join(shared, "contracts")
        os.makedirs(contracts_dir, exist_ok=True)
        spec_path = os.path.join(contracts_dir, "api_spec.json")
        original = [{
            "path": "/api/existing", "method": "GET",
            "provider": "backend", "consumer": "frontend",
            "description": "",
        }]
        with open(spec_path, "w", encoding="utf-8") as f:
            json.dump(original, f)

        orch = _build_orch(shared)
        drift = [{
            "type": "contract_drift", "url": "/api/new",
            "message": "fetch /api/new",
        }]

        # LLM returns gibberish markdown.
        fake_client = _fake_llm_response(
            "I'm afraid I can't help with that."
        )
        with patch(
            "anthropic.AsyncAnthropic", return_value=fake_client,
        ):
            added = asyncio.run(orch._micro_fix_contract_drift(
                drift,
                llm_config={
                    "anthropic_api_key": "k",
                    "anthropic_base_url": "http://x",
                    "model": "claude-test",
                },
            ))

        assert added == 0
        with open(spec_path, encoding="utf-8") as f:
            final = json.load(f)
        assert final == original, (
            f"spec must be unchanged on LLM parse failure; "
            f"got {final}"
        )


def test_micro_fix_skips_when_llm_config_missing():
    """Without a valid LLM config, micro-fix must no-op (return 0)
    without raising — drift just remains as feedback."""
    with tempfile.TemporaryDirectory() as tmp:
        shared = os.path.join(tmp, "shared")
        contracts_dir = os.path.join(shared, "contracts")
        os.makedirs(contracts_dir, exist_ok=True)
        spec_path = os.path.join(contracts_dir, "api_spec.json")
        with open(spec_path, "w", encoding="utf-8") as f:
            json.dump([], f)

        orch = _build_orch(shared)
        drift = [{
            "type": "contract_drift", "url": "/api/new",
            "message": "fetch /api/new",
        }]

        added = asyncio.run(orch._micro_fix_contract_drift(
            drift, llm_config=None,
        ))
        assert added == 0
        added2 = asyncio.run(orch._micro_fix_contract_drift(
            drift, llm_config={},  # empty dict
        ))
        assert added2 == 0


def test_micro_fix_strips_markdown_code_fences():
    """Some models wrap JSON in ```json ... ``` despite the prompt
    asking them not to; the patcher must still accept it."""
    with tempfile.TemporaryDirectory() as tmp:
        shared = os.path.join(tmp, "shared")
        contracts_dir = os.path.join(shared, "contracts")
        os.makedirs(contracts_dir, exist_ok=True)
        spec_path = os.path.join(contracts_dir, "api_spec.json")
        with open(spec_path, "w", encoding="utf-8") as f:
            json.dump([], f)

        orch = _build_orch(shared)
        drift = [{
            "type": "contract_drift", "url": "/api/fenced",
            "message": "fetch /api/fenced",
        }]

        wrapped = (
            "```json\n"
            + json.dumps([{
                "path": "/api/fenced", "method": "GET",
                "provider": "backend", "consumer": "frontend",
                "description": "fenced response",
            }])
            + "\n```"
        )
        fake_client = _fake_llm_response(wrapped)
        with patch(
            "anthropic.AsyncAnthropic", return_value=fake_client,
        ):
            added = asyncio.run(orch._micro_fix_contract_drift(
                drift,
                llm_config={
                    "anthropic_api_key": "k",
                    "anthropic_base_url": "http://x",
                    "model": "claude-test",
                },
            ))
        assert added == 1
        with open(spec_path, encoding="utf-8") as f:
            final = json.load(f)
        assert any(
            e.get("path") == "/api/fenced" for e in final
        ), f"fenced entry not appended: {final}"


def test_micro_fix_creates_spec_file_if_missing():
    """If api_spec.json does not yet exist (e.g. consensus wrote
    zero contracts), micro-fix must create the file with the
    proposed entries rather than silently no-op."""
    with tempfile.TemporaryDirectory() as tmp:
        shared = os.path.join(tmp, "shared")
        # NOTE: we intentionally do NOT pre-create the file.
        os.makedirs(
            os.path.join(shared, "contracts"), exist_ok=True,
        )
        spec_path = os.path.join(shared, "contracts", "api_spec.json")
        assert not os.path.exists(spec_path)

        orch = _build_orch(shared)
        drift = [{
            "type": "contract_drift", "url": "/api/brand_new",
            "message": "fetch /api/brand_new",
        }]

        fake_client = _fake_llm_response(json.dumps([{
            "path": "/api/brand_new", "method": "GET",
            "provider": "backend", "consumer": "frontend",
            "description": "seeded by micro-fix",
        }]))
        with patch(
            "anthropic.AsyncAnthropic", return_value=fake_client,
        ):
            added = asyncio.run(orch._micro_fix_contract_drift(
                drift,
                llm_config={
                    "anthropic_api_key": "k",
                    "anthropic_base_url": "http://x",
                    "model": "claude-test",
                },
            ))
        assert added == 1
        assert os.path.exists(spec_path)
        with open(spec_path, encoding="utf-8") as f:
            final = json.load(f)
        assert any(
            e.get("path") == "/api/brand_new" for e in final
        )


def test_micro_fix_does_not_expand_beyond_drifted_urls():
    """The LLM might propose extra endpoints it thinks "should" exist
    (e.g. /api/logout when drift was only /api/login).  The patcher
    must only apply entries whose path was actually flagged by the
    scanner, to prevent unbounded contract growth."""
    with tempfile.TemporaryDirectory() as tmp:
        shared = os.path.join(tmp, "shared")
        contracts_dir = os.path.join(shared, "contracts")
        os.makedirs(contracts_dir, exist_ok=True)
        spec_path = os.path.join(contracts_dir, "api_spec.json")
        with open(spec_path, "w", encoding="utf-8") as f:
            json.dump([], f)

        orch = _build_orch(shared)
        drift = [{
            "type": "contract_drift", "url": "/api/login",
            "message": "fetch /api/login",
        }]

        # LLM hallucinates a sibling endpoint.
        llm_text = json.dumps([
            {
                "path": "/api/login", "method": "POST",
                "provider": "backend", "consumer": "frontend",
                "description": "login",
            },
            {
                "path": "/api/logout", "method": "POST",
                "provider": "backend", "consumer": "frontend",
                "description": "unsolicited expansion",
            },
        ])
        fake_client = _fake_llm_response(llm_text)
        with patch(
            "anthropic.AsyncAnthropic", return_value=fake_client,
        ):
            added = asyncio.run(orch._micro_fix_contract_drift(
                drift,
                llm_config={
                    "anthropic_api_key": "k",
                    "anthropic_base_url": "http://x",
                    "model": "claude-test",
                },
            ))
        assert added == 1
        with open(spec_path, encoding="utf-8") as f:
            final = json.load(f)
        paths = {e.get("path") for e in final}
        assert paths == {"/api/login"}, (
            f"unsolicited expansion must be rejected; got {paths}"
        )


def test_micro_fix_returns_zero_on_empty_drift_list():
    """Degenerate input: no drift → no LLM call, no file change."""
    with tempfile.TemporaryDirectory() as tmp:
        shared = os.path.join(tmp, "shared")
        orch = _build_orch(shared)
        added = asyncio.run(orch._micro_fix_contract_drift(
            [],
            llm_config={
                "anthropic_api_key": "k",
                "anthropic_base_url": "http://x",
                "model": "claude-test",
            },
        ))
        assert added == 0
