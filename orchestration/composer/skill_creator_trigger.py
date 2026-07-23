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
        return {"created": [], "failed": [], "reused": []}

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
    reused: list[dict] = []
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
                    # Plain name collision (P-G.5 P1): an *exact* same-name
                    # SkillRelease already exists in the registry.  There is
                    # no in-round re-plan loop, so treating this as a terminal
                    # failure just leaves the agent without the skill.  The
                    # by-name bundle endpoint installs any tier, so reuse the
                    # existing skill instead — callers merge ``reused`` names
                    # into the install list.
                    reused.append(
                        {
                            "name": name,
                            "reason": "name collision — reusing existing",
                            "detail": body,
                            "requested_by_agents": info["requested_by_agents"],
                        }
                    )
                    logger.info(
                        "[skill-creator] %s exists: name collision — "
                        "reusing existing skill",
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

    return {"created": created, "failed": failed, "reused": reused}
