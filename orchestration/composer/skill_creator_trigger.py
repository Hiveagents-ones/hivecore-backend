"""Trigger in-container skill creation + register via HTTP (P-G.5).

Called by Phase B.2-skills inside ECI container after R4 completes,
when ``source: create`` skills need to be auto-generated. Wraps the
existing P-G.2 skillscreator pipeline (which writes the bundle) +
the new ``POST /api/v1/skills/`` endpoint (which registers the
release).

This module deliberately does NOT import any Django ORM — it runs
in the ECI container and talks to backend over HTTP via the
``api_client``.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
from typing import Any, Callable

logger = logging.getLogger(__name__)


def _upload_to_oss(bundle_dir: str, name: str, version: str) -> tuple[str, str]:
    """Pack a bundle dir and upload to OSS; return ``(oss_key, sha256)``.

    Reuses :func:`pack_skill_bundle` + :func:`upload_skill_bundle` from
    P-G.2's ``skill_registry``. These are import-safe in ECI context
    (they don't trigger Django ORM).

    Args:
        bundle_dir (`str`):
            Path to the directory written by
            ``SkillsCreator.create_bundle``.
        name (`str`):
            Skill name (kebab-case).
        version (`str`):
            Version string (e.g. ``2026-05-15-001``).

    Returns:
        `tuple[str, str]`:
            OSS object key and the sha256 hex digest of the packed
            tarball.

    Raises:
        RuntimeError: When ``upload_skill_bundle`` returns False.
    """
    # ``pack_skill_bundle`` is pure stdlib (tarfile+gzip) — safe to call
    # from ECI. The Django/backend imports at the top of skill_registry
    # are now deferred to function bodies, so importing this symbol does
    # not pull in ORM or backend.cloud_storage.
    from orchestration.composer.skill_registry import pack_skill_bundle
    blob, sha = pack_skill_bundle(bundle_dir)
    oss_key = f"skills/{name}/{version}.tar.gz"

    # Inline OSS upload using oss2 directly. Avoids
    # ``backend.cloud_storage.upload_object`` which lives in the Django
    # app and isn't on the ECI container's sys.path. The credentials
    # come from env vars the orchestrator already receives from the
    # ECI launch (ALIBABA_CLOUD_ACCESS_KEY_ID / ..._SECRET /
    # OSS_BUCKET[_NAME] / OSS_ENDPOINT).
    import os
    import oss2

    access_id = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_ID", "")
    access_secret = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_SECRET", "")
    bucket_name = (
        os.environ.get("OSS_BUCKET_NAME")
        or os.environ.get("OSS_BUCKET")
        or "pro-hive"
    )
    endpoint = os.environ.get(
        "OSS_ENDPOINT",
        "https://oss-cn-hangzhou-internal.aliyuncs.com",
    )
    if not access_id or not access_secret:
        raise RuntimeError(
            "skill_creator_trigger._upload_to_oss: missing "
            "ALIBABA_CLOUD_ACCESS_KEY_ID/SECRET in container env"
        )
    auth = oss2.Auth(access_id, access_secret)
    bucket = oss2.Bucket(auth, endpoint, bucket_name)
    headers = {"Content-Type": "application/gzip"}
    bucket.put_object(oss_key, blob, headers=headers)
    return oss_key, sha


def _make_version_string() -> str:
    """Return a ``YYYY-MM-DD-NNN`` version string (Plan §D1).

    NNN is a coarse uniqueness suffix derived from epoch seconds.

    Returns:
        `str`:
            A version like ``2026-05-15-042``.
    """
    import datetime
    import time
    today = datetime.date.today().strftime("%Y-%m-%d")
    return f"{today}-{int(time.time()) % 1000:03d}"


async def trigger_skill_creation(
    *,
    api_client,
    specs: list[dict],
    creator: Any | None = None,
    workdir_factory: Callable[[], str] | None = None,
) -> dict:
    """Create and register each skill spec, dedup by name (P3).

    For each unique ``name`` in ``specs``:

    1. Run ``creator.create_bundle`` to write a bundle directory.
    2. Pack it and upload to OSS via :func:`_upload_to_oss`.
    3. POST ``/api/v1/skills/`` to register the release.

    Failures at any stage (including 409 conflict on register) are
    recorded in ``failed`` instead of raising, so a single bad spec
    does not abort the whole batch (P2 skip-on-failure).

    Args:
        api_client:
            Sync HiveCoreAPIClient (wrapped via ``asyncio.to_thread``
            to keep this coroutine non-blocking).
        specs (`list[dict]`):
            List of ``{name, reason, requested_by_agent}`` dicts.
        creator:
            ``SkillsCreator`` instance. If None, builds production
            default using current LLM credentials.
        workdir_factory:
            Callable returning a writable dir per spec; defaults to
            ``tempfile.mkdtemp``. Tests inject a controlled dir.

    Returns:
        `dict`:
            ``{'created': [{name, version, requested_by_agents}, ...],
            'failed':  [{name, reason, requested_by_agents}, ...]}``.
    """
    if not specs:
        return {"created": [], "failed": []}

    if creator is None:
        # Callers (Phase B.2-skills in Task 8) MUST inject a configured
        # SkillsCreator instance — this helper doesn't construct one
        # because the LLM client/model are orchestrator-scoped (see
        # _run_consensus). A no-arg SkillsCreator() would TypeError
        # because it's a @dataclass with required client + model.
        raise ValueError(
            "trigger_skill_creation requires creator= kwarg; "
            "caller must construct SkillsCreator(client=..., model=...) "
            "using the orchestrator-scoped LLM config."
        )

    # P3: dedup by name, merge requested_by_agent into a list.
    by_name: dict[str, dict] = {}
    for spec in specs:
        name = spec["name"]
        if name not in by_name:
            by_name[name] = {
                "name": name,
                "reason": spec.get("reason", ""),
                "requested_by_agents": [spec.get("requested_by_agent", "?")],
            }
        else:
            by_name[name]["requested_by_agents"].append(
                spec.get("requested_by_agent", "?"),
            )

    if workdir_factory is None:
        workdir_factory = lambda: tempfile.mkdtemp(prefix="skill-creator-")

    created: list[dict] = []
    failed: list[dict] = []
    version = _make_version_string()

    for name, info in by_name.items():
        workdir = workdir_factory()
        try:
            from orchestration.composer.skill_creator.creator import (
                CreatorMetadata,
                Material,
            )
            metadata = CreatorMetadata(
                name=name,
                description_hint=info["reason"],
                hivecore_type="knowledge",
                hivecore_tier="workshop",
                intended_templates=[],  # universal
            )
            materials: list[Material] = [
                Material(filename="requirements.md", content=info["reason"]),
            ]
            # creator.create_bundle is sync — wrap in thread.
            # Pass meta_context so creator writes _meta/creation_log.md
            # capturing where this auto-created skill came from.
            import os as _os
            _meta_ctx = {
                "trigger": "round-r4",
                "reason": info["reason"],
                "requested_by_agents": info["requested_by_agents"],
                "round_id": _os.environ.get("EXECUTION_ROUND_ID", ""),
                "project_id": _os.environ.get("PROJECT_ID", ""),
                "llm_model": getattr(creator, "model", ""),
            }
            bundle_dir = await asyncio.to_thread(
                creator.create_bundle,
                materials=materials,
                metadata=metadata,
                output_root=workdir,
                meta_context=_meta_ctx,
            )
            oss_key, sha256 = await asyncio.to_thread(
                _upload_to_oss, bundle_dir, name, version,
            )
            # Empty reason (caller bug at R4) → safe fallback.  The
            # backend SkillCreateSerializer doesn't currently require
            # description_short to be non-empty, but a placeholder is
            # friendlier to anyone reading the SkillRelease row later.
            description_short = (
                info["reason"][:500] if info.get("reason")
                else f"Auto-generated for {name}"
            )
            register_payload = {
                "name": name,
                "version": version,
                "oss_key": oss_key,
                "sha256": sha256,
                "hivecore_type": "knowledge",
                "hivecore_tier": "workshop",
                "description_short": description_short,
                "for_templates": [],
            }
            try:
                resp = await asyncio.to_thread(
                    api_client.post,
                    "/api/v1/skills/",
                    register_payload,
                )
                created.append(
                    {
                        "name": resp["name"],
                        "version": resp["version"],
                        "requested_by_agents": info["requested_by_agents"],
                    }
                )
                logger.info(
                    "[skill-creator] created %s@%s for %s",
                    name,
                    version,
                    info["requested_by_agents"],
                )
                # Phase 2 stage-2 redesign: async post-create evaluation.
                # Read SKILL.md NOW (before workdir cleanup) and pass
                # the content to the evaluator — workdir is removed in
                # the ``finally`` block below, so the async task can no
                # longer touch it.
                try:
                    skill_md_for_eval = _read_skill_md(bundle_dir)
                except Exception:  # noqa: BLE001
                    skill_md_for_eval = ""
                try:
                    asyncio.create_task(
                        _run_post_create_evaluation(
                            api_client=api_client,
                            creator=creator,
                            skill_md=skill_md_for_eval,
                            name=name,
                            metadata=metadata,
                            meta_context=_meta_ctx,
                        )
                    )
                except Exception as eval_exc:  # noqa: BLE001
                    logger.warning(
                        "[skill-creator] could not schedule post-create "
                        "evaluation for %s: %s",
                        name, eval_exc,
                    )
            except Exception as register_exc:
                # 409 has two flavors after Phase B:
                #   * P-G.5 P1 plain name collision (legacy behavior)
                #   * SEMANTIC_DUPLICATE — view-side dedup gate fired
                #     (cosine + LLM-judge), payload carries similar_to /
                #     judge_reason / suggestion so R4 LLM can adjust the
                #     plan (rename, or switch source to ``catalog``).
                resp_obj = getattr(register_exc, "response", None)
                status_code = getattr(resp_obj, "status_code", None)
                body: dict = {}
                if resp_obj is not None:
                    try:
                        body = resp_obj.json()
                    except Exception:
                        body = {}

                if (
                    status_code == 409
                    and body.get("code") == "SEMANTIC_DUPLICATE"
                ):
                    similar_to = body.get("similar_to", {}) or {}
                    failed.append(
                        {
                            "name": name,
                            "reason": "SEMANTIC_DUPLICATE",
                            "similar_to": similar_to,
                            "judge_reason": body.get("judge_reason", ""),
                            "suggestion": body.get("suggestion", ""),
                            "requested_by_agents": info["requested_by_agents"],
                        }
                    )
                    logger.info(
                        "[skill-creator] %s rejected: SEMANTIC_DUPLICATE "
                        "similar_to=%s",
                        name,
                        similar_to.get("name"),
                    )
                elif status_code == 409:
                    # Plain name collision (P-G.5 P1) — distinct path so the
                    # R4 LLM can tell the two apart in the next iteration.
                    failed.append(
                        {
                            "name": name,
                            "reason": "name collision",
                            "detail": body,
                            "requested_by_agents": info["requested_by_agents"],
                        }
                    )
                    logger.info(
                        "[skill-creator] %s rejected: name collision",
                        name,
                    )
                else:
                    logger.warning(
                        "[skill-creator] register failed for %s: %r",
                        name,
                        register_exc,
                    )
                    failed.append(
                        {
                            "name": name,
                            "reason": f"register: {register_exc!r}",
                            "requested_by_agents": info["requested_by_agents"],
                        }
                    )
        except Exception as creator_exc:
            logger.exception("[skill-creator] failed for %s", name)
            failed.append(
                {
                    "name": name,
                    "reason": f"create: {creator_exc!r}",
                    "requested_by_agents": info["requested_by_agents"],
                }
            )
        finally:
            # Always clean up the workdir we just used.  Existing tests
            # assert on the return value, not on workdir contents, so
            # this is safe.  ignore_errors keeps a cleanup failure from
            # masking the real exception above.
            shutil.rmtree(workdir, ignore_errors=True)

    return {"created": created, "failed": failed}


# ---------------------------------------------------------------------------
# Phase 2 stage-2 redesign: post-create evaluation pipeline (in-ECI)
# ---------------------------------------------------------------------------


_JUDGE_TOOL = {
    "name": "emit_skill_judgement",
    "description": (
        "Score how usable a freshly-generated SKILL.md is. "
        "Output a JSON verdict — never plain prose."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "scenarios": {
                "type": "array",
                "description": (
                    "3-5 representative scenarios this skill should help "
                    "with. Each scenario is fully self-contained: prompt, "
                    "expected_keywords, AND a sample_output simulating "
                    "what an agent loaded with this skill would actually "
                    "produce — this gives end users concrete evidence "
                    "they can read instead of just trusting a score."
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "scenario_name": {"type": "string"},
                        "prompt": {"type": "string"},
                        "expected_keywords": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "sample_output": {
                            "type": "string",
                            "description": (
                                "Simulate the agent's response if this "
                                "skill were loaded: 100-400 chars of "
                                "plausible output (code snippets, "
                                "explanation, or commands). Be concrete: "
                                "show actual file content, not 'the "
                                "agent would help with X'."
                            ),
                        },
                        "verdict": {
                            "type": "string",
                            "enum": ["pass", "weak", "fail"],
                            "description": (
                                "Per-scenario assessment. 'pass' = SKILL.md "
                                "clearly enables this scenario; 'weak' = "
                                "agent might get partial help; 'fail' = "
                                "SKILL.md gives no useful guidance for "
                                "this scenario."
                            ),
                        },
                    },
                    "required": [
                        "scenario_name", "prompt", "expected_keywords",
                        "sample_output", "verdict",
                    ],
                },
            },
            "quality_score": {
                "type": "number",
                "description": (
                    "0.0..1.0 — overall judgement of usefulness, "
                    "clarity, and specificity of the SKILL.md."
                ),
            },
            "pass_rate": {
                "type": "number",
                "description": (
                    "0.0..1.0 — fraction of scenarios this SKILL.md is "
                    "likely to help an agent complete successfully."
                ),
            },
            "failure_modes": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Concrete weaknesses found while reading the SKILL.md. "
                    "Empty array if none. Each item < 200 chars."
                ),
            },
            "preview_md": {
                "type": "string",
                "description": (
                    "Markdown preview shown to catalog users + R4 LLM. "
                    "Includes: 1-paragraph 'what this does', 2-3 example "
                    "invocations, 'when to use / when not to use'."
                ),
            },
        },
        "required": [
            "scenarios", "quality_score", "pass_rate",
            "failure_modes", "preview_md",
        ],
    },
}

_JUDGE_SYSTEM = (
    "You are an evaluator of HiveCore skills. Given a SKILL.md, produce a "
    "complete evidence-bearing verdict:\n"
    "\n"
    "  (a) 3-5 scenarios. For each scenario also include a sample_output: "
    "      what an agent that loaded this skill would actually emit (real "
    "      code, real commands, real explanations — 100-400 chars). And a "
    "      verdict (pass/weak/fail) — be honest about whether this exact "
    "      SKILL.md would actually help.\n"
    "  (b) quality_score (0..1) — overall usefulness, clarity, specificity.\n"
    "  (c) pass_rate (0..1) — derive from your per-scenario verdicts: "
    "      pass=1.0, weak=0.5, fail=0.0, averaged across all scenarios.\n"
    "  (d) failure_modes — concrete weaknesses found in SKILL.md.\n"
    "  (e) preview_md — markdown an end user reads to decide whether to "
    "      use this skill (include 1-2 sample_output snippets so they can "
    "      see real evidence, not just promises).\n"
    "\n"
    "Be honest. A bad SKILL.md should get a low score, failure_modes that "
    "say exactly what's missing, and sample_outputs that show the agent "
    "would actually fail (don't pretend the skill works). Output ONLY via "
    "emit_skill_judgement."
)


def _read_skill_md(bundle_dir: str) -> str:
    """Return the SKILL.md body, truncated to keep judge prompt bounded."""
    import os as _os
    path = _os.path.join(bundle_dir, "SKILL.md")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            body = fh.read()
    except Exception:
        return ""
    if len(body) > 4000:
        body = body[:4000] + "\n...[truncated]"
    return body


# NOTE: rendering test_report.md + writing _meta/scenarios.json /
# quality_score.json / preview/preview.md into the bundle tarball is
# intentionally deferred. The workdir is cleaned up before the async
# evaluator runs, so we'd have to download/modify/re-upload the
# tarball — significant complexity for a bundle audit feature that
# the catalog UI doesn't currently consume (it reads the DB fields
# directly). The DB columns ``preview_md`` / ``scenarios_dump`` /
# ``test_run_summary`` / ``quality_score`` carry all the metadata
# end-users actually see.


async def _run_post_create_evaluation(
    *,
    api_client,
    creator: "Any",
    skill_md: str,
    name: str,
    metadata: "Any",
    meta_context: dict,
) -> None:
    """Run the in-ECI evaluation pipeline on a freshly-created skill.

    Steps:
      1. LLM judge: emit scenarios + quality_score + pass_rate +
         failure_modes + preview_md (one tool_use call).
      2. PATCH ``/api/v1/skills/by-name/<name>/evaluation/`` so the
         backend stamps the SkillRelease with the same metadata and
         auto-promotes from experimental to beta when gates pass.

    Note: the ``_meta/creation_log.md`` file was already packed into
    the tarball uploaded to OSS by ``SkillsCreator.create_bundle``.
    The remaining ``_meta/`` files (scenarios.json, quality_score.json,
    test_report.md, preview/*.md) live only in the DB columns we PATCH
    below — re-packing the tarball post-upload would require
    download/modify/reupload and is deferred. Catalog UI reads from
    SkillRelease fields directly.

    Failure is logged but never raised — evaluation is post-hoc and
    the skill itself is already registered and usable.
    """
    if not skill_md:
        logger.warning(
            "[post-eval] skill_md empty for %s; skipping evaluation",
            name,
        )
        return

    prompt = (
        f"Skill name: {name}\n"
        f"HiveCore type: {getattr(metadata, 'hivecore_type', '?')}\n"
        f"HiveCore tier: {getattr(metadata, 'hivecore_tier', '?')}\n"
        f"Trigger context: {meta_context.get('reason', '')}\n\n"
        "=== SKILL.md ===\n"
        f"{skill_md}\n"
        "=== end ===\n"
    )

    try:
        resp = await asyncio.to_thread(
            creator.client.messages.create,
            model=creator.model,
            max_tokens=2500,
            tools=[_JUDGE_TOOL],
            tool_choice={"type": "tool", "name": "emit_skill_judgement"},
            thinking={"type": "disabled"},
            system=_JUDGE_SYSTEM,
            messages=[{"role": "user", "content": prompt}],
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[post-eval] judge LLM call failed for %s: %s", name, exc)
        return

    judgement: dict | None = None
    for block in getattr(resp, "content", []) or []:
        if getattr(block, "type", None) == "tool_use":
            judgement = dict(getattr(block, "input", {}) or {})
            break
    if judgement is None:
        logger.warning("[post-eval] judge returned no tool_use for %s", name)
        return

    try:
        # Re-derive pass_rate from per-scenario verdicts so the LLM
        # can't fudge a high pass_rate while admitting individual
        # scenarios fail. pass=1.0, weak=0.5, fail=0.0.
        _scenarios = judgement.get("scenarios") or []
        _verdict_weights = {"pass": 1.0, "weak": 0.5, "fail": 0.0}
        _verdicts_clean = [
            _verdict_weights[v] for v in (
                (s.get("verdict") or "").lower() for s in _scenarios
            )
            if v in _verdict_weights
        ]
        if _verdicts_clean:
            derived_pass_rate = sum(_verdicts_clean) / len(_verdicts_clean)
        else:
            derived_pass_rate = judgement.get("pass_rate") or 0.0

        # Pull per-scenario evidence (sample_output / verdict) into a
        # top-level evidence list so catalog consumers can render it
        # without re-parsing scenarios_dump.
        _evidence = [
            {
                "scenario_name": s.get("scenario_name", ""),
                "verdict": s.get("verdict", ""),
                "sample_output": s.get("sample_output", ""),
            }
            for s in _scenarios
        ]
        patch_body = {
            "test_run_summary": {
                "pass_rate": derived_pass_rate,
                "llm_reported_pass_rate": judgement.get("pass_rate"),
                "failure_modes": judgement.get("failure_modes") or [],
                "scenarios_evaluated": len(_scenarios),
                "evidence": _evidence,
            },
            "scenarios_dump": _scenarios,
            "quality_score": judgement.get("quality_score"),
            "preview_md": judgement.get("preview_md") or "",
        }
        await asyncio.to_thread(
            api_client.patch,
            f"/api/v1/skills/by-name/{name}/evaluation/",
            patch_body,
        )
        logger.info(
            "[post-eval] %s: quality=%.2f pass_rate=%.2f patched",
            name,
            judgement.get("quality_score") or 0,
            judgement.get("pass_rate") or 0,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[post-eval] PATCH evaluation failed for %s: %s", name, exc)
