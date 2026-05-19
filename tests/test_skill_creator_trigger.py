"""Tests for trigger_skill_creation (P-G.5 §4.6)."""

import pytest
from unittest.mock import MagicMock, patch


@pytest.mark.asyncio
async def test_trigger_creates_skill_and_returns_metadata():
    """Happy path: LLM writes SKILL.md, OSS upload OK, backend register OK."""
    from orchestration.composer.skill_creator_trigger import trigger_skill_creation

    api_client = MagicMock()
    api_client.post.return_value = {
        'id': 1, 'name': 'fastapi-streaming',
        'version': '2026-05-15-001', 'tier': 'production',
    }

    fake_creator = MagicMock()
    # Mock creator.create_bundle to write a fake bundle dir we control.
    import tempfile, os
    workdir = tempfile.mkdtemp()
    bundle_dir = os.path.join(workdir, 'fastapi-streaming')
    os.makedirs(bundle_dir, exist_ok=True)
    with open(os.path.join(bundle_dir, 'SKILL.md'), 'w') as f:
        f.write('# Fake SKILL.md\n')
    fake_creator.create_bundle.return_value = bundle_dir

    with patch(
        'orchestration.composer.skill_creator_trigger._upload_to_oss'
    ) as mock_upload:
        mock_upload.return_value = (
            'skills/fastapi-streaming/2026-05-15-001.tar.gz',  # oss_key
            'a' * 64,  # sha256
        )
        results = await trigger_skill_creation(
            api_client=api_client,
            specs=[
                {
                    'name': 'fastapi-streaming',
                    'reason': 'Need SSE',
                    'requested_by_agent': 'backend-1',
                },
            ],
            creator=fake_creator,
            workdir_factory=lambda: workdir,
        )

    assert len(results['created']) == 1
    assert results['created'][0]['name'] == 'fastapi-streaming'
    assert results['failed'] == []
    api_client.post.assert_called_once()


@pytest.mark.asyncio
async def test_trigger_skips_on_409_duplicate():
    """On 409, skip + record failure (LLM-rename was at R4)."""
    from orchestration.composer.skill_creator_trigger import trigger_skill_creation

    api_client = MagicMock()
    # Simulate 409 conflict on POST /skills/.
    from httpx import HTTPStatusError, Response, Request
    fake_req = Request('POST', 'http://x/api/v1/skills/')
    err_resp = Response(409, json={'name': ['already exists']}, request=fake_req)
    api_client.post.side_effect = HTTPStatusError(
        'conflict', request=fake_req, response=err_resp,
    )

    fake_creator = MagicMock()
    import tempfile, os
    workdir = tempfile.mkdtemp()
    bundle_dir = os.path.join(workdir, 'name-clash')
    os.makedirs(bundle_dir, exist_ok=True)
    with open(os.path.join(bundle_dir, 'SKILL.md'), 'w') as f:
        f.write('# x')
    fake_creator.create_bundle.return_value = bundle_dir

    with patch(
        'orchestration.composer.skill_creator_trigger._upload_to_oss'
    ) as mock_upload:
        mock_upload.return_value = ('skills/name-clash/v1.tar.gz', 'a' * 64)
        results = await trigger_skill_creation(
            api_client=api_client,
            specs=[{'name': 'name-clash', 'reason': '...', 'requested_by_agent': 'a'}],
            creator=fake_creator,
            workdir_factory=lambda: workdir,
        )

    assert results['created'] == []
    assert len(results['failed']) == 1
    assert results['failed'][0]['name'] == 'name-clash'
    assert '409' in results['failed'][0]['reason'] or 'exists' in results['failed'][0]['reason'] or 'conflict' in results['failed'][0]['reason'].lower()


@pytest.mark.asyncio
async def test_trigger_skips_on_oss_failure():
    """P2: creator/upload failure → skip + record."""
    from orchestration.composer.skill_creator_trigger import trigger_skill_creation

    api_client = MagicMock()
    fake_creator = MagicMock()
    fake_creator.create_bundle.side_effect = RuntimeError('LLM unavailable')

    results = await trigger_skill_creation(
        api_client=api_client,
        specs=[{'name': 'sk-1', 'reason': '...', 'requested_by_agent': 'a'}],
        creator=fake_creator,
        workdir_factory=lambda: '/tmp/x',
    )
    assert results['created'] == []
    assert len(results['failed']) == 1
    assert 'LLM unavailable' in results['failed'][0]['reason']


@pytest.mark.asyncio
async def test_trigger_dedups_same_name_specs():
    """P3: two agents requesting the same skill share one creator call."""
    from orchestration.composer.skill_creator_trigger import trigger_skill_creation

    api_client = MagicMock()
    api_client.post.return_value = {
        'id': 1, 'name': 'shared', 'version': '2026-05-15-001',
        'tier': 'production',
    }

    fake_creator = MagicMock()
    import tempfile, os
    workdir = tempfile.mkdtemp()
    bundle_dir = os.path.join(workdir, 'shared')
    os.makedirs(bundle_dir, exist_ok=True)
    with open(os.path.join(bundle_dir, 'SKILL.md'), 'w') as f:
        f.write('# x')
    fake_creator.create_bundle.return_value = bundle_dir

    with patch(
        'orchestration.composer.skill_creator_trigger._upload_to_oss'
    ) as mock_upload:
        mock_upload.return_value = ('skills/shared/v1.tar.gz', 'a' * 64)
        results = await trigger_skill_creation(
            api_client=api_client,
            specs=[
                {'name': 'shared', 'reason': 'r1', 'requested_by_agent': 'a1'},
                {'name': 'shared', 'reason': 'r2', 'requested_by_agent': 'a2'},
            ],
            creator=fake_creator,
            workdir_factory=lambda: workdir,
        )

    # Only one bundle was created.
    assert fake_creator.create_bundle.call_count == 1
    assert len(results['created']) == 1
    assert results['created'][0]['name'] == 'shared'
    # Both requesting agents recorded.
    assert set(results['created'][0]['requested_by_agents']) == {'a1', 'a2'}


@pytest.mark.asyncio
async def test_trigger_requires_creator_kwarg():
    """Task 7 review: explicit ValueError when caller forgets to pass creator."""
    from orchestration.composer.skill_creator_trigger import trigger_skill_creation
    with pytest.raises(ValueError, match='requires creator'):
        await trigger_skill_creation(
            api_client=MagicMock(),
            specs=[{'name': 'x', 'reason': 'y', 'requested_by_agent': 'a'}],
            creator=None,
        )


@pytest.mark.asyncio
async def test_trigger_propagates_semantic_duplicate():
    """Phase B Task 16: 409 with code=SEMANTIC_DUPLICATE surfaces the dedup
    verdict payload (``similar_to`` / ``judge_reason`` / ``suggestion``) into
    the ``failed`` entry so the R4 LLM can adjust the plan."""
    from orchestration.composer.skill_creator_trigger import trigger_skill_creation

    api_client = MagicMock()
    from httpx import HTTPStatusError, Request, Response
    fake_req = Request('POST', 'http://x/api/v1/skills/')
    err_body = {
        'error': 'duplicate_or_similar',
        'code': 'SEMANTIC_DUPLICATE',
        'similar_to': {
            'name': 'django-rest-best-practices',
            'version': 'v1',
        },
        'judge_reason': 'overlap',
        'suggestion': 'use existing skill via source=catalog',
    }
    err_resp = Response(409, json=err_body, request=fake_req)
    api_client.post.side_effect = HTTPStatusError(
        'conflict', request=fake_req, response=err_resp,
    )

    fake_creator = MagicMock()
    import os
    import tempfile
    workdir = tempfile.mkdtemp()
    bundle_dir = os.path.join(workdir, 'django-rest-fancy')
    os.makedirs(bundle_dir, exist_ok=True)
    with open(os.path.join(bundle_dir, 'SKILL.md'), 'w') as f:
        f.write('# x')
    fake_creator.create_bundle.return_value = bundle_dir

    with patch(
        'orchestration.composer.skill_creator_trigger._upload_to_oss'
    ) as mock_upload:
        mock_upload.return_value = (
            'skills/django-rest-fancy/v1.tar.gz', 'a' * 64,
        )
        results = await trigger_skill_creation(
            api_client=api_client,
            specs=[
                {
                    'name': 'django-rest-fancy',
                    'reason': 'building Django REST API',
                    'requested_by_agent': 'Agent-1',
                },
            ],
            creator=fake_creator,
            workdir_factory=lambda: workdir,
        )

    assert results['created'] == []
    assert len(results['failed']) == 1
    failed = results['failed'][0]
    assert failed['name'] == 'django-rest-fancy'
    assert failed['reason'] == 'SEMANTIC_DUPLICATE'
    assert failed['similar_to']['name'] == 'django-rest-best-practices'
    assert failed['judge_reason'] == 'overlap'
    assert failed['suggestion'] == 'use existing skill via source=catalog'
    assert failed['requested_by_agents'] == ['Agent-1']


@pytest.mark.asyncio
async def test_trigger_plain_name_collision_is_distinct_from_semantic():
    """Phase B Task 16: a 409 without ``code=SEMANTIC_DUPLICATE`` keeps the
    legacy P-G.5 P1 'name collision' shape so the R4 LLM can tell the two
    error flavors apart."""
    from orchestration.composer.skill_creator_trigger import trigger_skill_creation

    api_client = MagicMock()
    from httpx import HTTPStatusError, Request, Response
    fake_req = Request('POST', 'http://x/api/v1/skills/')
    # Legacy 409 — no ``code`` field (plain name collision).
    err_resp = Response(
        409, json={'name': ['already exists']}, request=fake_req,
    )
    api_client.post.side_effect = HTTPStatusError(
        'conflict', request=fake_req, response=err_resp,
    )

    fake_creator = MagicMock()
    import os
    import tempfile
    workdir = tempfile.mkdtemp()
    bundle_dir = os.path.join(workdir, 'dup')
    os.makedirs(bundle_dir, exist_ok=True)
    with open(os.path.join(bundle_dir, 'SKILL.md'), 'w') as f:
        f.write('# x')
    fake_creator.create_bundle.return_value = bundle_dir

    with patch(
        'orchestration.composer.skill_creator_trigger._upload_to_oss'
    ) as mock_upload:
        mock_upload.return_value = ('skills/dup/v1.tar.gz', 'a' * 64)
        results = await trigger_skill_creation(
            api_client=api_client,
            specs=[
                {'name': 'dup', 'reason': '...', 'requested_by_agent': 'a'},
            ],
            creator=fake_creator,
            workdir_factory=lambda: workdir,
        )

    assert results['created'] == []
    assert len(results['failed']) == 1
    failed = results['failed'][0]
    assert failed['name'] == 'dup'
    assert failed['reason'] == 'name collision'
    assert 'similar_to' not in failed


# ---------------------------------------------------------------------------
# Diff-based post-evaluation (RED-GREEN baseline vs with-skill)
# ---------------------------------------------------------------------------


def _make_tool_use_block(name: str, tool_input: dict, block_id: str = "tu_x"):
    """Build a MagicMock that quacks like an Anthropic tool_use block."""
    b = MagicMock()
    b.type = "tool_use"
    b.id = block_id
    b.name = name
    b.input = tool_input
    return b


def _make_response(blocks):
    """Build a MagicMock that quacks like Anthropic's Messages response."""
    resp = MagicMock()
    resp.content = blocks
    resp.stop_reason = "end_turn"
    return resp


@pytest.mark.asyncio
async def test_post_eval_diff_verdict_full_loop():
    """LLM judge calls probe_baseline + probe_with_skill, then emits
    diff verdict — derived pass_rate uses the new weights."""
    from orchestration.composer.skill_creator_trigger import (
        _run_post_create_evaluation,
    )

    # Track probe calls so we can verify both tools fire.
    probe_calls: dict[str, list[dict]] = {
        "probe_baseline": [],
        "probe_with_skill": [],
    }

    async def _fake_baseline(scenario_name, scenario_prompt):
        probe_calls["probe_baseline"].append(
            {"name": scenario_name, "prompt": scenario_prompt},
        )
        return "baseline says: I'd just use marked.parse(input)"

    async def _fake_with_skill(scenario_name, scenario_prompt):
        probe_calls["probe_with_skill"].append(
            {"name": scenario_name, "prompt": scenario_prompt},
        )
        return (
            "with-skill says: use marked + DOMPurify.sanitize so XSS "
            "is prevented per the skill's security section"
        )

    # Fake creator with a client whose .messages.create returns a
    # script of turns. Turn 0 emits two parallel probe calls, turn 1
    # emits the final emit_skill_judgement.
    fake_creator = MagicMock()
    turn0 = _make_response([
        _make_tool_use_block("probe_baseline", {
            "scenario_name": "xss-safety",
            "scenario_prompt": "Show a markdown→HTML pipeline.",
        }, block_id="t0a"),
        _make_tool_use_block("probe_with_skill", {
            "scenario_name": "xss-safety",
            "scenario_prompt": "Show a markdown→HTML pipeline.",
        }, block_id="t0b"),
    ])
    turn1 = _make_response([
        _make_tool_use_block("emit_skill_judgement", {
            "scenarios": [
                {
                    "scenario_name": "xss-safety",
                    "prompt": "Show a markdown→HTML pipeline.",
                    "expected_keywords": ["DOMPurify", "sanitize"],
                    "baseline_output": "marked.parse(input)",
                    "with_skill_output": "marked + DOMPurify.sanitize(...)",
                    "diff_justification": (
                        "Skill taught the LLM to sanitize with "
                        "DOMPurify; baseline omitted sanitization."
                    ),
                    "verdict": "pass",
                },
                {
                    "scenario_name": "lib-selection",
                    "prompt": "Pick a parser for Python.",
                    "expected_keywords": ["markdown-it"],
                    "baseline_output": "use markdown lib",
                    "with_skill_output": "use markdown lib",
                    "diff_justification": (
                        "No measurable diff — LLM already knew this."
                    ),
                    "verdict": "weak",
                },
            ],
            "quality_score": 0.7,
            "pass_rate": 0.99,  # judge fudges; system should override
            "failure_modes": [],
            "preview_md": "# md-rendering preview",
        }, block_id="t1"),
    ])
    fake_creator.client.messages.create.side_effect = [turn0, turn1]
    fake_creator.model = "qwen3.5-plus"

    api_client = MagicMock()
    patch_calls = []
    def _capture_patch(path, body):
        patch_calls.append((path, body))
        return {}
    api_client.patch.side_effect = _capture_patch

    metadata = MagicMock()
    metadata.hivecore_type = "knowledge"
    metadata.hivecore_tier = "workshop"

    await _run_post_create_evaluation(
        api_client=api_client,
        creator=fake_creator,
        skill_md="# Markdown Rendering\n\nUse DOMPurify ...",
        name="markdown-rendering",
        metadata=metadata,
        meta_context={"reason": "test"},
        eval_tools={
            "probe_baseline": _fake_baseline,
            "probe_with_skill": _fake_with_skill,
        },
    )

    # Both probe tools fired.
    assert len(probe_calls["probe_baseline"]) == 1
    assert len(probe_calls["probe_with_skill"]) == 1
    # Final PATCH happened with derived pass_rate using new weights:
    #   pass=1.0, weak=0.3 → mean = (1.0+0.3)/2 = 0.65
    assert len(patch_calls) == 1
    path, body = patch_calls[0]
    assert path == "/api/v1/skills/by-name/markdown-rendering/evaluation/"
    assert body["test_run_summary"]["pass_rate"] == pytest.approx(0.65)
    assert body["test_run_summary"]["llm_reported_pass_rate"] == 0.99
    # Evidence carries both baseline + with-skill outputs.
    evidence = body["test_run_summary"]["evidence"]
    assert len(evidence) == 2
    assert evidence[0]["baseline_output"] == "marked.parse(input)"
    assert evidence[0]["with_skill_output"] == (
        "marked + DOMPurify.sanitize(...)"
    )
    assert evidence[0]["diff_justification"].startswith("Skill taught")
    # Backward-compat alias: sample_output mirrors with_skill_output.
    assert evidence[0]["sample_output"] == evidence[0]["with_skill_output"]


@pytest.mark.asyncio
async def test_post_eval_weak_verdict_weight_is_negative_leaning():
    """Three weak verdicts → pass_rate = 0.3, below 0.6 promote gate."""
    from orchestration.composer.skill_creator_trigger import (
        _run_post_create_evaluation,
    )

    fake_creator = MagicMock()
    fake_creator.model = "qwen3.5-plus"
    judgement = _make_response([
        _make_tool_use_block("emit_skill_judgement", {
            "scenarios": [
                {
                    "scenario_name": f"s{i}",
                    "prompt": "x",
                    "expected_keywords": [],
                    "baseline_output": "a",
                    "with_skill_output": "a-but-slightly-different",
                    "diff_justification": "minor",
                    "verdict": "weak",
                }
                for i in range(3)
            ],
            "quality_score": 0.4,
            "pass_rate": 0.5,
            "failure_modes": ["skill mostly redundant"],
            "preview_md": "preview",
        }),
    ])
    fake_creator.client.messages.create.return_value = judgement
    api_client = MagicMock()
    captured = {}
    api_client.patch.side_effect = (
        lambda path, body: captured.update({"path": path, "body": body})
        or {}
    )

    metadata = MagicMock()
    metadata.hivecore_type = "knowledge"
    metadata.hivecore_tier = "workshop"
    await _run_post_create_evaluation(
        api_client=api_client,
        creator=fake_creator,
        skill_md="# redundant skill",
        name="redundant",
        metadata=metadata,
        meta_context={},
        eval_tools={},  # no probes — judge alone path
    )
    assert captured["body"]["test_run_summary"]["pass_rate"] == (
        pytest.approx(0.3)
    )


def test_probe_with_skill_system_embeds_skill_md():
    """The with-skill probe's system prompt must include the SKILL.md
    body verbatim so the LLM sees the actual guidance."""
    from orchestration.composer.skill_creator_trigger import (
        _build_probe_with_skill_system,
    )

    body = "# my skill\n\nUse pattern X for case Y."
    system = _build_probe_with_skill_system(body)
    assert body in system
    # And that the SKILL.md is fenced so the model can tell where it
    # starts/ends.
    assert "=== SKILL.md ===" in system
    assert "=== end SKILL.md ===" in system


def test_probe_with_skill_system_handles_empty():
    """An empty skill_md must not crash the composer."""
    from orchestration.composer.skill_creator_trigger import (
        _build_probe_with_skill_system,
    )

    system = _build_probe_with_skill_system("")
    assert "=== SKILL.md ===" in system  # structure still emitted


@pytest.mark.asyncio
async def test_run_eval_probe_baseline_no_skill_md_uses_baseline_system():
    """probe_baseline: system prompt is the senior-engineer baseline,
    SKILL.md is NOT included."""
    from orchestration.composer.skill_creator_trigger import (
        _run_eval_probe, _PROBE_BASELINE_SYSTEM,
    )

    fake_client = MagicMock()
    captured_system = {}
    def _record(model, max_tokens, thinking, system, messages, **kw):
        captured_system["s"] = system
        text_block = MagicMock()
        text_block.type = "text"
        text_block.text = "the agent response"
        resp = MagicMock()
        resp.content = [text_block]
        return resp
    fake_client.messages.create.side_effect = _record

    out = await _run_eval_probe(
        client=fake_client,
        model="qwen3.5-plus",
        scenario_prompt="implement X",
        skill_md=None,
    )
    assert out == "the agent response"
    assert captured_system["s"] == _PROBE_BASELINE_SYSTEM


@pytest.mark.asyncio
async def test_run_eval_probe_with_skill_injects_skill_md():
    """probe_with_skill: SKILL.md body shows up inside the system."""
    from orchestration.composer.skill_creator_trigger import _run_eval_probe

    fake_client = MagicMock()
    captured = {}
    def _record(model, max_tokens, thinking, system, messages, **kw):
        captured["s"] = system
        captured["msgs"] = messages
        text_block = MagicMock()
        text_block.type = "text"
        text_block.text = "with-skill response"
        resp = MagicMock()
        resp.content = [text_block]
        return resp
    fake_client.messages.create.side_effect = _record

    out = await _run_eval_probe(
        client=fake_client,
        model="qwen3.5-plus",
        scenario_prompt="implement X",
        skill_md="# UNIQUE SKILL TOKEN",
    )
    assert out == "with-skill response"
    assert "# UNIQUE SKILL TOKEN" in captured["s"]
    # The user message is just the scenario prompt — clean separation.
    assert captured["msgs"][0]["content"] == "implement X"


@pytest.mark.asyncio
async def test_run_eval_probe_caps_long_output():
    """Tool output must be capped to keep judge context bounded."""
    from orchestration.composer.skill_creator_trigger import _run_eval_probe

    fake_client = MagicMock()
    def _record(*a, **kw):
        text_block = MagicMock()
        text_block.type = "text"
        text_block.text = "x" * 10000
        resp = MagicMock()
        resp.content = [text_block]
        return resp
    fake_client.messages.create.side_effect = _record

    out = await _run_eval_probe(
        client=fake_client, model="m",
        scenario_prompt="p", skill_md=None,
    )
    assert len(out) <= 7000  # 6000 hard cap + truncation marker
    assert out.endswith("[truncated]")


@pytest.mark.asyncio
async def test_run_eval_probe_error_returns_string():
    """LLM client failure surfaces as a string, not an exception,
    so the judge loop can continue with a degraded probe result."""
    from orchestration.composer.skill_creator_trigger import _run_eval_probe

    fake_client = MagicMock()
    fake_client.messages.create.side_effect = RuntimeError("upstream 500")
    out = await _run_eval_probe(
        client=fake_client, model="m",
        scenario_prompt="p", skill_md=None,
    )
    assert out.startswith("(probe error:")
    assert "upstream 500" in out
