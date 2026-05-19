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
import contextvars
import logging
import shutil
import tempfile
from typing import Any, Callable

logger = logging.getLogger(__name__)


# Set per-skill by ``_run_post_create_evaluation`` before dispatching
# probe tools. Read by ``container_orchestrator``'s probe_with_skill
# closure so it can inject SKILL.md into the system prompt without
# closing over the wrong skill (multiple skills are evaluated in
# sequence per round).
_current_eval_skill_md: contextvars.ContextVar[str] = contextvars.ContextVar(
    "_current_eval_skill_md", default="",
)


_PROBE_BASELINE_SYSTEM = (
    "You are a senior software engineer. Answer the user's scenario "
    "prompt concisely with concrete code/commands when relevant. "
    "Do not invent or reference any 'skill'. Respond as you normally "
    "would based on your general knowledge."
)


def _build_probe_with_skill_system(skill_md: str) -> str:
    """Compose the system prompt for ``probe_with_skill`` calls.

    Embeds the SKILL.md body so the probed LLM treats it as in-scope
    knowledge for the scenario response. The senior-engineer framing
    mirrors ``_PROBE_BASELINE_SYSTEM`` so the only meaningful
    difference between the two probes is the skill content itself.
    """
    skill_md = skill_md or ""
    return (
        "You are a senior software engineer. You have been given the "
        "following skill reference that you should consult and apply "
        "when answering the user's scenario prompt. Apply the skill's "
        "guidance, patterns, and warnings if relevant.\n"
        "\n"
        "=== SKILL.md ===\n"
        f"{skill_md}\n"
        "=== end SKILL.md ===\n"
        "\n"
        "Now answer the user's scenario prompt concisely. Reference "
        "the skill's guidance where it applies."
    )


async def _run_eval_probe(
    *,
    client: Any,
    model: str,
    scenario_prompt: str,
    skill_md: str | None,
) -> str:
    """Run a single fresh-context probe LLM call and return its text.

    Used by both ``probe_baseline`` (``skill_md=None``) and
    ``probe_with_skill`` (``skill_md=<bundle SKILL.md>``). Stateless:
    each call is a single turn against the skills-creator client so
    no sidecar agent dependency, no conversation history, no
    coordination with R5. Returns the concatenated text content blocks
    from the response.

    Args:
        client: An Anthropic-compatible client (``client.messages.create``).
        model (`str`): Model id, e.g. ``qwen3.5-plus``.
        scenario_prompt (`str`): The scenario text to probe with.
        skill_md (`str | None`): If non-empty, injected into the system
            prompt; otherwise this is a baseline probe.

    Returns:
        `str`:
            Concatenated text content of the response, capped at
            6000 chars to keep judge context bounded. Empty string
            when the response has no text block. Errors are caught
            and returned as ``"(probe error: ...)"`` so the judge
            loop can continue.
    """
    if skill_md:
        system_prompt = _build_probe_with_skill_system(skill_md)
    else:
        system_prompt = _PROBE_BASELINE_SYSTEM
    try:
        resp = await asyncio.to_thread(
            client.messages.create,
            model=model,
            max_tokens=1024,
            thinking={"type": "disabled"},
            system=system_prompt,
            messages=[{"role": "user", "content": scenario_prompt}],
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[eval-probe] LLM call failed: %s", exc)
        return f"(probe error: {exc})"

    chunks: list[str] = []
    for block in getattr(resp, "content", []) or []:
        if getattr(block, "type", None) == "text":
            chunks.append(getattr(block, "text", "") or "")
    out = "".join(chunks).strip()
    if len(out) > 6000:
        out = out[:6000] + "\n...[truncated]"
    return out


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


# Module-level strong references for async post-eval tasks. asyncio
# only weak-refs ``create_task`` results via the loop's _ready queue,
# so a fire-and-forget task can be GC'd before it runs — see
# ``trigger_skill_creation`` callsite for the discard hook.
_PENDING_POST_EVAL_TASKS: "set[asyncio.Task]" = set()


async def trigger_skill_creation(
    *,
    api_client,
    specs: list[dict],
    creator: Any | None = None,
    workdir_factory: Callable[[], str] | None = None,
    eval_tools: dict[str, Callable] | None = None,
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
                    # asyncio.create_task only holds a weak ref via the
                    # event loop's _ready queue — once R5 starts and the
                    # loop fills with other tasks, the fire-and-forget
                    # eval coroutine can get garbage-collected before it
                    # runs (Python 3.10+ known foot-gun). Park the task in
                    # a module-level set and pop on completion.
                    _eval_task = asyncio.create_task(
                        _run_post_create_evaluation(
                            api_client=api_client,
                            creator=creator,
                            skill_md=skill_md_for_eval,
                            name=name,
                            metadata=metadata,
                            meta_context=_meta_ctx,
                            eval_tools=eval_tools or {},
                        )
                    )
                    _PENDING_POST_EVAL_TASKS.add(_eval_task)
                    _eval_task.add_done_callback(
                        _PENDING_POST_EVAL_TASKS.discard,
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
        "Score how usable a freshly-generated SKILL.md is, based on "
        "diff between baseline (no skill) and with-skill outputs you "
        "gathered via probe_baseline / probe_with_skill. Output a JSON "
        "verdict — never plain prose."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "scenarios": {
                "type": "array",
                "description": (
                    "1-3 representative scenarios this skill should help "
                    "with. For each one, you SHOULD have called both "
                    "probe_baseline and probe_with_skill so you have "
                    "concrete evidence of what the skill changed."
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
                        "baseline_output": {
                            "type": "string",
                            "description": (
                                "150-400 char EXCERPT (not full text) of "
                                "what probe_baseline returned — pick the "
                                "most relevant snippet that shows what "
                                "the LLM did without the skill. Quoting "
                                "the entire 2-4k char response wastes "
                                "verdict tokens; the full text is "
                                "already in the conversation log."
                            ),
                        },
                        "with_skill_output": {
                            "type": "string",
                            "description": (
                                "150-400 char EXCERPT of what "
                                "probe_with_skill returned — pick the "
                                "snippet that contrasts most clearly "
                                "with baseline_output, so the diff is "
                                "evidence-bearing. Do not paste the "
                                "full response."
                            ),
                        },
                        "diff_justification": {
                            "type": "string",
                            "description": (
                                "1-2 sentences describing what the skill "
                                "actually changed — concrete specifics, "
                                "not 'it's better'. E.g. 'baseline used "
                                "marked but missed DOMPurify; with-skill "
                                "version sanitized the HTML'."
                            ),
                        },
                        "verdict": {
                            "type": "string",
                            "enum": ["pass", "weak", "fail"],
                            "description": (
                                "Diff-based assessment: "
                                "'pass' = skill clearly taught the LLM "
                                "something it didn't already do; "
                                "'weak' = skill made small improvements "
                                "or was largely redundant (LLM already "
                                "handled it); "
                                "'fail' = skill made no difference or "
                                "made the output worse."
                            ),
                        },
                    },
                    "required": [
                        "scenario_name", "prompt", "expected_keywords",
                        "baseline_output", "with_skill_output",
                        "diff_justification", "verdict",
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
                    "0.0..1.0 — fraction of scenarios where the skill "
                    "demonstrably improved over baseline."
                ),
            },
            "failure_modes": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Concrete weaknesses found while reading the SKILL.md "
                    "or in the diff. Empty array if none. Each item "
                    "< 200 chars."
                ),
            },
            "preview_md": {
                "type": "string",
                "description": (
                    "Markdown preview shown to catalog users + R4 LLM. "
                    "Includes: 1-paragraph 'what this does', 1-2 example "
                    "diffs (baseline vs with-skill snippets), 'when to "
                    "use / when not to use'."
                ),
            },
        },
        "required": [
            "scenarios", "quality_score", "pass_rate",
            "failure_modes", "preview_md",
        ],
    },
}

_PROBE_BASELINE_TOOL = {
    "name": "probe_baseline",
    "description": (
        "Ask a fresh-context LLM peer (no skill loaded, just a senior "
        "engineer persona) to handle this scenario. Returns its raw "
        "textual response — the BASELINE. Call this BEFORE "
        "probe_with_skill for the same scenario so you can diff the "
        "two outputs. Max 3 calls per evaluation. Skip when SKILL.md "
        "is empty/placeholder (baseline + with-skill will be "
        "indistinguishable)."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "scenario_name": {
                "type": "string",
                "description": "Must match the scenario_name you'll "
                                "emit later, so results can be joined.",
            },
            "scenario_prompt": {
                "type": "string",
                "description": "The scenario prompt. Use the same exact "
                                "prompt for probe_with_skill so the "
                                "diff is meaningful.",
            },
        },
        "required": ["scenario_name", "scenario_prompt"],
    },
}

_PROBE_WITH_SKILL_TOOL = {
    "name": "probe_with_skill",
    "description": (
        "Ask the same fresh-context LLM but with the SKILL.md injected "
        "into its system prompt to handle this scenario. Returns its "
        "raw textual response. Use the same scenario_prompt as the "
        "matching probe_baseline call so the diff isolates the skill's "
        "effect."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "scenario_name": {
                "type": "string",
                "description": "Must match probe_baseline's "
                                "scenario_name for the same scenario.",
            },
            "scenario_prompt": {
                "type": "string",
                "description": "The scenario prompt (identical to "
                                "probe_baseline's so the diff is fair).",
            },
        },
        "required": ["scenario_name", "scenario_prompt"],
    },
}


_JUDGE_SYSTEM = (
    "You are an evaluator of HiveCore skills using "
    "RED-GREEN-REFACTOR test-driven thinking adapted to skills: a "
    "skill that adds no value is no skill at all.\n"
    "\n"
    "WORKFLOW (multi-turn):\n"
    "  1. Read the SKILL.md provided in the user message.\n"
    "  2. For each of 1-3 representative scenarios:\n"
    "       a. Call probe_baseline(scenario_name, scenario_prompt) — "
    "          fresh LLM with no skill loaded. This is the RED phase: "
    "          baseline behavior without the skill.\n"
    "       b. Call probe_with_skill(scenario_name, scenario_prompt) — "
    "          same LLM but with SKILL.md injected into the system "
    "          prompt. This is the GREEN phase: behavior with the "
    "          skill loaded.\n"
    "       c. Diff the two outputs. Did the skill teach the LLM "
    "          something it didn't already do?\n"
    "  3. Call emit_skill_judgement once with your full verdict.\n"
    "\n"
    "Each scenario in emit_skill_judgement MUST contain:\n"
    "  - scenario_name, prompt, expected_keywords (planning).\n"
    "  - baseline_output: 150-400 char EXCERPT of probe_baseline's "
    "    return (NOT the full 2-4k char response — pick the snippet "
    "    that best shows what the LLM did without the skill).\n"
    "  - with_skill_output: 150-400 char EXCERPT of probe_with_skill's "
    "    return that contrasts most clearly with the baseline excerpt.\n"
    "  - diff_justification: 1-2 sentences naming concrete differences.\n"
    "  - verdict — DIFF-BASED, not absolute quality:\n"
    "      pass = with-skill output clearly improved over baseline "
    "             (added safety, added detail, fixed a bug, etc.).\n"
    "      weak = improvement small or skill was largely redundant "
    "             (LLM already handled it without the skill).\n"
    "      fail = no measurable difference, or skill made things "
    "             worse / contradicted itself.\n"
    "\n"
    "Top-level fields:\n"
    "  - quality_score (0..1): how well-written the SKILL.md is — "
    "    clarity, specificity, structure. Independent of diff results.\n"
    "  - pass_rate is DERIVED downstream from verdicts "
    "    (pass=1.0, weak=0.3, fail=0.0 averaged). You may emit a "
    "    self-estimated value but the system overrides.\n"
    "  - failure_modes: concrete weaknesses (in SKILL.md or in the "
    "    skill's actual effect on outputs). Empty array if pristine.\n"
    "  - preview_md: markdown a catalog user reads. Include at least "
    "    one short diff snippet so they see what the skill changes.\n"
    "\n"
    "PROBE POLICY:\n"
    "  - SKILL.md empty / placeholder / nonsensical: skip probing, "
    "    emit a 'fail' verdict directly with empty output fields.\n"
    "  - SKILL.md has real content: you SHOULD probe at least one "
    "    scenario (baseline AND with-skill) before emitting verdict. "
    "    Self-reported diffs without evidence get downweighted.\n"
    "  - Maximum 3 baseline probes + 3 with-skill probes per "
    "    evaluation. Each call is a few seconds.\n"
    "\n"
    "Be honest about weak/redundant skills. A skill that just "
    "rephrases what the LLM already knows is weak, not pass.\n"
    "\n"
    "End by calling emit_skill_judgement exactly once."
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


async def _call_eval_tool(fn: Callable, tool_input: dict):
    """Invoke an eval tool callable, supporting both sync and async impls.

    Tools dispatched from the evaluator agent are usually async (they
    talk to other ECI containers via httpx). But sync callables are
    fine too — wrap them in ``asyncio.to_thread``. ``tool_input`` is
    spread as keyword arguments so tool signatures match the JSON
    schema field names directly.
    """
    if asyncio.iscoroutinefunction(fn):
        return await fn(**tool_input)
    return await asyncio.to_thread(lambda: fn(**tool_input))


async def _run_post_create_evaluation(
    *,
    api_client,
    creator: "Any",
    skill_md: str,
    name: str,
    metadata: "Any",
    meta_context: dict,
    eval_tools: dict[str, Callable] | None = None,
) -> None:
    """Run the in-ECI evaluation pipeline on a freshly-created skill.

    LLM-as-evaluator-agent: multi-turn tool loop. The LLM decides
    whether to probe a real agent for each scenario (using the
    ``probe_with_agent`` tool injected via ``eval_tools``) before
    emitting its final verdict via ``emit_skill_judgement``.

    Pipeline:
      1. Build the user prompt (SKILL.md + context).
      2. Multi-turn loop:
         - LLM picks a tool (probe_with_agent or emit_skill_judgement).
         - We dispatch the tool and append the result to messages.
         - Loop until LLM emits emit_skill_judgement (or max turns).
      3. PATCH /api/v1/skills/by-name/<name>/evaluation/ with the
         final verdict — backend auto-promotes experimental -> beta
         when gates pass.

    ``eval_tools`` is a dict mapping tool name to an async callable.
    Currently recognised:
      * ``probe_with_agent(scenario_prompt: str) -> str``
        Pushes the scenario to a real agent via a2a and returns its
        textual response. The closure captures orchestrator state so
        the evaluator never imports orchestrator-internals.

    Failure is logged but never raised — evaluation is post-hoc and
    the skill itself is already registered and usable.
    """
    if not skill_md:
        logger.warning(
            "[post-eval] skill_md empty for %s; skipping evaluation",
            name,
        )
        return

    # Make this skill's SKILL.md visible to the orchestrator's
    # probe_with_skill closure (which reads from this contextvar).
    # Each ``_run_post_create_evaluation`` invocation runs as its own
    # asyncio.Task with an isolated copy of context, so concurrent
    # evals for different skills can't see each other's value.
    _current_eval_skill_md.set(skill_md)

    prompt = (
        f"Skill name: {name}\n"
        f"HiveCore type: {getattr(metadata, 'hivecore_type', '?')}\n"
        f"HiveCore tier: {getattr(metadata, 'hivecore_tier', '?')}\n"
        f"Trigger context: {meta_context.get('reason', '')}\n\n"
        "=== SKILL.md ===\n"
        f"{skill_md}\n"
        "=== end ===\n"
        "\n"
        "Now perform the diff-based evaluation: for 1-3 representative "
        "scenarios, call probe_baseline first, then probe_with_skill "
        "with the same prompt, then compare. Finally call "
        "emit_skill_judgement with one scenario block per probed pair."
    )

    eval_tools = eval_tools or {}
    # Both probe tools must be available to offer the diff workflow;
    # if either is missing we degrade to judge-only (LLM must emit
    # verdict on SKILL.md alone with empty baseline/with-skill fields).
    has_probes = (
        "probe_baseline" in eval_tools
        and "probe_with_skill" in eval_tools
    )

    offered_tools: list[dict] = [_JUDGE_TOOL]
    if has_probes:
        offered_tools = [
            _PROBE_BASELINE_TOOL,
            _PROBE_WITH_SKILL_TOOL,
            _JUDGE_TOOL,
        ]

    messages: list[dict] = [{"role": "user", "content": prompt}]
    judgement: dict | None = None
    max_turns = 8

    for turn in range(max_turns):
        try:
            resp = await asyncio.to_thread(
                creator.client.messages.create,
                model=creator.model,
                # 8000 leaves headroom for emit_skill_judgement to
                # include short baseline/with-skill excerpts per
                # scenario (3-6k accumulated context from probes is
                # typical; the verdict body itself is small once
                # excerpts are kept to ~300 chars each).
                max_tokens=8000,
                tools=offered_tools,
                # No tool_choice — let the LLM decide which tool (and
                # when to stop probing and emit the verdict).
                thinking={"type": "disabled"},
                system=_JUDGE_SYSTEM,
                messages=messages,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[post-eval] judge LLM call failed for %s (turn %d): %s",
                name, turn, exc,
            )
            return

        # Collect all tool_use blocks from this assistant turn so
        # parallel probe calls can dispatch in one round-trip.
        tool_uses: list = []
        for block in getattr(resp, "content", []) or []:
            if getattr(block, "type", None) == "tool_use":
                tool_uses.append(block)
        if not tool_uses:
            logger.warning(
                "[post-eval] %s turn %d: assistant emitted no tool_use; "
                "stop_reason=%s",
                name, turn, getattr(resp, "stop_reason", "?"),
            )
            return

        # Check for terminal emit_skill_judgement first.
        terminal = next(
            (b for b in tool_uses if b.name == "emit_skill_judgement"),
            None,
        )
        if terminal is not None:
            judgement = dict(getattr(terminal, "input", {}) or {})
            logger.info(
                "[post-eval] %s: verdict emitted at turn %d (after "
                "%d non-terminal tool calls)",
                name, turn,
                sum(1 for b in tool_uses if b.name != "emit_skill_judgement"),
            )
            break

        # Otherwise dispatch each tool call and feed the results back.
        # Spec contract: append the assistant's tool_use turn verbatim
        # to messages, then send a single user message containing
        # tool_result blocks for every dispatched tool.
        messages.append({
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": b.id,
                    "name": b.name,
                    "input": getattr(b, "input", {}),
                }
                for b in tool_uses
            ],
        })

        tool_results: list[dict] = []
        for b in tool_uses:
            tool_fn = eval_tools.get(b.name)
            if tool_fn is None:
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": b.id,
                    "content": f"(tool {b.name!r} not available)",
                    "is_error": True,
                })
                continue
            try:
                tool_input = getattr(b, "input", {}) or {}
                tool_out = await _call_eval_tool(tool_fn, tool_input)
                # Cap tool output size so it doesn't blow context.
                if isinstance(tool_out, str) and len(tool_out) > 6000:
                    tool_out = tool_out[:6000] + "\n...[truncated]"
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": b.id,
                    "content": tool_out
                    if isinstance(tool_out, str)
                    else str(tool_out),
                })
                logger.info(
                    "[post-eval] %s turn %d: %s ok (len=%d)",
                    name, turn, b.name,
                    len(tool_out) if isinstance(tool_out, str) else -1,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "[post-eval] %s turn %d: %s raised %s",
                    name, turn, b.name, exc,
                )
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": b.id,
                    "content": f"(tool error: {exc})",
                    "is_error": True,
                })

        messages.append({"role": "user", "content": tool_results})

    if judgement is None:
        logger.warning(
            "[post-eval] %s: hit max_turns (%d) without emit_skill_judgement",
            name, max_turns,
        )
        return

    try:
        # Re-derive pass_rate from per-scenario verdicts so the LLM
        # can't fudge a high pass_rate while admitting individual
        # scenarios fail. Weights reflect the diff-based meaning of
        # the verdict: weak ≈ "skill redundant" leans negative, so 0.3
        # (not 0.5) — a skill that doesn't change LLM behavior should
        # not auto-promote.
        _scenarios = judgement.get("scenarios") or []
        _verdict_weights = {"pass": 1.0, "weak": 0.3, "fail": 0.0}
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

        # Pull per-scenario evidence into a top-level evidence list so
        # catalog consumers can render the diff without re-parsing
        # scenarios_dump. Backward-compat: also surface ``sample_output``
        # as an alias to ``with_skill_output`` (the field name some
        # downstream renderers grew up reading).
        _evidence = [
            {
                "scenario_name": s.get("scenario_name", ""),
                "verdict": s.get("verdict", ""),
                "baseline_output": s.get("baseline_output", ""),
                "with_skill_output": s.get("with_skill_output", ""),
                "diff_justification": s.get("diff_justification", ""),
                "sample_output": s.get("with_skill_output", ""),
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
