# -*- coding: utf-8 -*-
"""Skills Creator — LLM-driven distillation of materials into a skill bundle.

P-G.2 Task 3 — given user-uploaded materials already normalised to
markdown (Task 2 :mod:`material_parser`) and a small metadata blob,
ask an LLM to produce a Claude-conformant skill directory:

::

    {name}/
    ├── SKILL.md                # frontmatter + body
    ├── references/             # only if LLM kept any
    │   └── *.md
    ├── scripts/                # only if LLM extracted any
    │   └── *.{py,sh,js,...}
    └── templates/              # only if LLM extracted any
        └── *

The LLM is constrained to ``tool_use`` with a strict schema so the
output is always parseable; ``thinking=disabled`` works around the
v121-B SDK hang (see ``memory/v121_b_sdk_thinking_bug.md``).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Public dataclasses
# ---------------------------------------------------------------------------


@dataclass
class Material:
    """One user-uploaded item, already markdown-normalised by Task 2."""

    filename: str
    content: str


@dataclass
class CreatorMetadata:
    """Creator-supplied metadata about the skill being authored.

    Free-form (not validated against the SkillRelease enum at this
    layer) so the Creator can be reused for ephemeral / experimental
    skills that bypass the formal registry.
    """

    name: str
    description_hint: str = ""
    intended_templates: list[str] = field(default_factory=list)
    hivecore_type: str = "knowledge"
    hivecore_tier: str = "workshop"


# ---------------------------------------------------------------------------
# LLM contract
# ---------------------------------------------------------------------------


def _looks_corrupt(bundle_data: dict[str, Any]) -> str | None:
    """Return a short reason string if ``bundle_data`` looks malformed.

    Some OpenAI-compatible adapters (notably GLM-4.x and a few qwen
    variants) serialize tool_use input as XML and fail to deserialize,
    leaking ``</arg_value><arg_key>foo</arg_key><arg_value>`` literals
    into the string fields and dropping the actual body.

    Returns ``None`` when the payload looks plausible.
    """
    desc = (bundle_data.get("description") or "").strip()
    body = (bundle_data.get("skill_md_body") or "").strip()
    if "<arg_key>" in desc or "<arg_value>" in desc:
        return f"xml-residue in description: {desc[:120]!r}"
    if "<arg_key>" in body or "<arg_value>" in body:
        return "xml-residue in skill_md_body"
    if not body:
        return f"empty skill_md_body (description_len={len(desc)})"
    return None


_TOOL: dict[str, Any] = {
    "name": "emit_skill_bundle",
    "description": (
        "Emit a Claude-conformant skill bundle. The caller will wrap "
        "skill_md_body in YAML frontmatter and write subdirectories "
        "for references/scripts/templates only when their list is "
        "non-empty."
    ),
    "input_schema": {
        "type": "object",
        "required": ["description", "skill_md_body"],
        "properties": {
            "description": {
                "type": "string",
                "description": (
                    "One short imperative sentence that goes into the "
                    "SKILL.md frontmatter `description` field. Must "
                    "begin with 'Use when ...' or 'Use ... when ...' "
                    "and contain trigger keywords — Claude uses this "
                    "for progressive disclosure."
                ),
            },
            "skill_md_body": {
                "type": "string",
                "description": (
                    "The markdown body of SKILL.md, AFTER frontmatter. "
                    "Distil the user's materials into a focused, "
                    "actionable guide; do NOT include the '---' "
                    "frontmatter delimiters or the `name`/`description` "
                    "fields — the caller adds those."
                ),
            },
            "references": {
                "type": "array",
                "description": (
                    "Original-source material worth preserving for "
                    "lazy-loaded reference. Each item becomes a file "
                    "under references/. Use this for long-form content "
                    "the LLM should re-read on demand (e.g. API specs, "
                    "lookup tables). Leave empty if the body already "
                    "captures everything."
                ),
                "items": {
                    "type": "object",
                    "required": ["filename", "content"],
                    "properties": {
                        "filename": {"type": "string"},
                        "content": {"type": "string"},
                    },
                },
            },
            "scripts": {
                "type": "array",
                "description": (
                    "Executable helpers extracted from the materials. "
                    "Each item becomes a file under scripts/ with "
                    "exec bit set. Include only when there's a clearly "
                    "runnable artefact (e.g. a CLI, a build script)."
                ),
                "items": {
                    "type": "object",
                    "required": ["filename", "content"],
                    "properties": {
                        "filename": {"type": "string"},
                        "content": {"type": "string"},
                    },
                },
            },
            "templates": {
                "type": "array",
                "description": (
                    "Sample / template files. Each becomes a file "
                    "under templates/. Use for boilerplate the LLM "
                    "should copy then modify (config files, "
                    "scaffolding)."
                ),
                "items": {
                    "type": "object",
                    "required": ["filename", "content"],
                    "properties": {
                        "filename": {"type": "string"},
                        "content": {"type": "string"},
                    },
                },
            },
        },
    },
}


# ---------------------------------------------------------------------------
# Prompt construction
# ---------------------------------------------------------------------------


_SYSTEM = (
    "You are the HiveCore Skills Creator. Your job is to distill "
    "user-uploaded materials into a Claude-conformant skill bundle.\n\n"
    "Claude skill convention:\n"
    "- SKILL.md frontmatter has `name`, `description` (caller adds these).\n"
    "- The body is the guide an agent reads when the description matches.\n"
    "- references/ holds long-form sources for lazy re-reading.\n"
    "- scripts/ holds executable helpers (one file per tool).\n"
    "- templates/ holds boilerplate the agent copies and modifies.\n\n"
    "Guidelines:\n"
    "- Keep `description` to one sentence with a clear trigger.\n"
    "- The body should be opinionated and actionable; avoid pasting "
    "  raw materials wholesale into the body — that's what references/ "
    "  is for.\n"
    "- Only include references / scripts / templates when they add "
    "  value; leave the array empty otherwise.\n"
    "- File names must be safe relative paths (no '..', no leading '/')."
)


def build_prompt(
    materials: list[Material], metadata: CreatorMetadata,
) -> str:
    """Format a user-side prompt embedding metadata + all materials.

    Args:
        materials (`list[Material]`):
            Markdown-normalised user uploads.
        metadata (`CreatorMetadata`):
            Skill identity (name, description hint, target templates,
            HiveCore type / tier).

    Returns:
        `str`:
            A single user message with metadata header followed by all
            materials, each preceded by its filename.
    """
    header = (
        f"# Skill to author\n\n"
        f"- name: {metadata.name}\n"
        f"- description hint: {metadata.description_hint or '(none — infer from materials)'}\n"
        f"- intended templates: {', '.join(metadata.intended_templates) or '(any)'}\n"
        f"- hivecore_type: {metadata.hivecore_type}\n"
        f"- hivecore_tier: {metadata.hivecore_tier}\n\n"
    )

    if not materials:
        body = (
            f"## Materials\n\n"
            f"(none provided — base the skill on the description hint "
            f"and your domain knowledge)\n"
        )
    else:
        chunks = [f"## Materials ({len(materials)} items)\n"]
        for m in materials:
            chunks.append(f"### `{m.filename}`\n\n{m.content}\n")
        body = "\n".join(chunks)

    instruction = (
        "\n## Task\n\n"
        "Emit a skill bundle via the `emit_skill_bundle` tool. "
        "Decide what belongs in the body vs references/scripts/templates."
    )

    return header + body + instruction


# ---------------------------------------------------------------------------
# Filename sanitisation
# ---------------------------------------------------------------------------


_UNSAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._\-/]")


def _safe_relative(name: str) -> str | None:
    """Sanitise an LLM-provided filename or return ``None`` to reject.

    Rules:
    * No absolute paths.
    * No ``..`` components.
    * No non-ASCII / control / shell-meta characters.
    * No empty name.

    Returns the normalised relative path or ``None`` if the input is
    irrecoverable (caller skips the entry and logs a warning).
    """
    if not name:
        return None
    # Strip leading separators — the LLM occasionally prefixes "/".
    cleaned = name.lstrip("/\\")
    if not cleaned or cleaned.startswith("."):
        return None
    if ".." in cleaned.split("/"):
        return None
    if _UNSAFE_FILENAME_RE.search(cleaned):
        return None
    return cleaned


# ---------------------------------------------------------------------------
# Frontmatter assembly
# ---------------------------------------------------------------------------


def _frontmatter(metadata: CreatorMetadata, description: str) -> str:
    """Build a YAML frontmatter block for SKILL.md.

    Includes name/description (Claude required) plus HiveCore tags
    (hivecore_type, hivecore_tier, for_templates) that downstream
    Composer logic consumes for tier derivation.
    """
    lines = [
        "---",
        f"name: {metadata.name}",
        f"description: {description}",
        f"hivecore_type: {metadata.hivecore_type}",
        f"hivecore_tier: {metadata.hivecore_tier}",
    ]
    if metadata.intended_templates:
        lines.append("for_templates:")
        for t in metadata.intended_templates:
            lines.append(f"  - {t}")
    else:
        lines.append("for_templates: []")
    lines.append("---")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Creator
# ---------------------------------------------------------------------------


@dataclass
class SkillsCreator:
    """Drives the Skills Creator LLM and writes the resulting bundle to disk.

    Args:
        client:
            An Anthropic-compatible client instance (e.g. built via
            ``orchestration._coupling_estimator._llm_client_and_model``
            for production, or a ``MagicMock`` for tests).
        model:
            Model identifier (e.g. ``"qwen3.5-plus"``).
        max_tokens:
            Per-request output cap.  10K is enough for a long SKILL.md
            with several references; bump if the LLM truncates.
    """

    client: Any
    model: str
    max_tokens: int = 10_000

    def create_bundle(
        self,
        *,
        materials: list[Material],
        metadata: CreatorMetadata,
        output_root: str,
        meta_context: dict | None = None,
    ) -> str:
        """Generate the skill bundle directory.

        Args:
            materials (`list[Material]`):
                Markdown-normalised user uploads.
            metadata (`CreatorMetadata`):
                Skill identity + HiveCore tags.
            output_root (`str`):
                Parent directory where the ``{name}/`` bundle dir is
                written.  Caller is responsible for creating /
                cleaning it.
            meta_context (`dict | None`):
                Optional context written into ``_meta/creation_log.md``
                for self-contained audit. Recognised keys:
                ``trigger`` (``wizard`` / ``round-r4`` / ...), ``reason``,
                ``requested_by_agents`` (list[str]), ``round_id``,
                ``project_id``, ``llm_model``. Anything else is rendered
                as a bullet under "Extra context".

        Returns:
            `str`:
                Absolute path to the newly-created bundle directory.

        Raises:
            RuntimeError: If the LLM did not return a ``tool_use``
                block (likely a prompt or model misconfiguration).
        """
        prompt = build_prompt(materials, metadata)
        logger.info(
            "[skills-creator] model=%s name=%s materials=%d",
            self.model, metadata.name, len(materials),
        )

        # GLM/qwen OpenAI-compatible adapters intermittently mangle
        # tool_use serialization (XML residue leaks into string fields,
        # body comes back empty). One-shot retry recovers most of these
        # before raising — see ``_looks_corrupt`` below.
        bundle_data: dict[str, Any] | None = None
        elapsed = 0.0
        resp = None
        last_corruption: str = ""
        for attempt in range(2):
            t0 = time.time()
            resp = self.client.messages.create(
                model=self.model,
                max_tokens=self.max_tokens,
                tools=[_TOOL],
                tool_choice={"type": "tool", "name": "emit_skill_bundle"},
                # v121-B SDK bug — qwen models hang when thinking is on and
                # tool_choice is set.  See memory: v121_b_sdk_thinking_bug.md.
                thinking={"type": "disabled"},
                system=_SYSTEM,
                messages=[{"role": "user", "content": prompt}],
            )
            elapsed = time.time() - t0

            bundle_data = None
            for block in resp.content:
                if getattr(block, "type", None) == "tool_use":
                    bundle_data = dict(block.input)
                    break
            if bundle_data is None:
                last_corruption = (
                    "no tool_use block; content_types="
                    f"{[type(b).__name__ for b in resp.content]}"
                )
                logger.warning(
                    "[skills-creator] %s attempt %d: %s",
                    metadata.name, attempt, last_corruption,
                )
                continue
            corrupt = _looks_corrupt(bundle_data)
            if corrupt is None:
                break
            last_corruption = corrupt
            logger.warning(
                "[skills-creator] %s attempt %d: corrupt tool_use (%s); "
                "retrying",
                metadata.name, attempt, corrupt,
            )
        else:
            # Both attempts produced corrupt output.
            raise RuntimeError(
                f"LLM tool_use payload corrupt after retry for "
                f"{metadata.name!r}: {last_corruption}"
            )

        if bundle_data is None:
            raise RuntimeError(
                f"LLM did not return tool_use block: {last_corruption}"
            )

        logger.info(
            "[skills-creator] name=%s elapsed=%.1fs in=%d out=%d",
            metadata.name, elapsed,
            getattr(resp.usage, "input_tokens", 0),
            getattr(resp.usage, "output_tokens", 0),
        )

        bundle_dir = self._write_bundle(bundle_data, metadata, output_root)
        # Phase 2: write `_meta/creation_log.md` for self-contained audit.
        try:
            self._write_meta_creation_log(
                bundle_dir=bundle_dir,
                metadata=metadata,
                description=bundle_data.get("description", ""),
                materials_count=len(materials),
                elapsed_s=elapsed,
                usage_in=getattr(resp.usage, "input_tokens", 0),
                usage_out=getattr(resp.usage, "output_tokens", 0),
                meta_context=meta_context or {},
            )
        except Exception as exc:  # noqa: BLE001 — meta is audit, never abort create
            logger.warning(
                "[skills-creator] _meta/creation_log write failed for %s: %s",
                metadata.name, exc,
            )
        return bundle_dir

    def _write_meta_creation_log(
        self,
        *,
        bundle_dir: str,
        metadata: CreatorMetadata,
        description: str,
        materials_count: int,
        elapsed_s: float,
        usage_in: int,
        usage_out: int,
        meta_context: dict,
    ) -> None:
        """Write ``_meta/creation_log.md`` recording how this skill was authored.

        Called by ``create_bundle``. The ``_meta/`` directory is part of
        the bundle (gets packed into the tar.gz and uploaded to OSS) but
        is filtered out at install time so the LLM-facing runtime view
        only sees SKILL.md + references/ + scripts/ + templates/.
        """
        import datetime as _dt
        meta_dir = Path(bundle_dir) / "_meta"
        meta_dir.mkdir(parents=True, exist_ok=True)

        trigger = meta_context.get("trigger", "unknown")
        reason = meta_context.get("reason", "")
        agents = meta_context.get("requested_by_agents") or []
        round_id = meta_context.get("round_id", "")
        project_id = meta_context.get("project_id", "")
        llm_model = meta_context.get("llm_model") or self.model

        lines = [
            f"# Creation log — `{metadata.name}`",
            "",
            f"- **Created at**: {_dt.datetime.utcnow().isoformat()}Z",
            f"- **Trigger**: `{trigger}`",
            f"- **HiveCore type**: `{metadata.hivecore_type}`",
            f"- **HiveCore tier**: `{metadata.hivecore_tier}`",
            f"- **LLM model**: `{llm_model}`",
            f"- **LLM elapsed**: {elapsed_s:.1f}s "
            f"(in={usage_in}, out={usage_out})",
            f"- **Materials count**: {materials_count}",
            "",
            "## Description",
            "",
            description.strip() or "_(no description supplied)_",
            "",
        ]
        if reason:
            lines += ["## Reason given by caller", "", reason.strip(), ""]
        if agents:
            lines += [
                "## Requested by agents",
                "",
                *(f"- `{a}`" for a in agents),
                "",
            ]
        if round_id or project_id:
            lines += [
                "## Round context",
                "",
                f"- round_id: `{round_id}`" if round_id else "",
                f"- project_id: `{project_id}`" if project_id else "",
                "",
            ]
        extras = {
            k: v for k, v in meta_context.items()
            if k not in {
                "trigger", "reason", "requested_by_agents",
                "round_id", "project_id", "llm_model",
            }
        }
        if extras:
            lines += ["## Extra context", ""]
            for k, v in extras.items():
                lines.append(f"- **{k}**: `{v}`")
            lines.append("")
        (meta_dir / "creation_log.md").write_text(
            "\n".join(l for l in lines if l is not None),
            encoding="utf-8",
        )

    # ------------------------------------------------------------------
    # Bundle writing (no LLM here — purely deterministic)
    # ------------------------------------------------------------------

    def _write_bundle(
        self,
        bundle: dict[str, Any],
        metadata: CreatorMetadata,
        output_root: str,
    ) -> str:
        """Persist the LLM-emitted bundle dict to disk."""
        safe_name = _safe_relative(metadata.name)
        if safe_name is None:
            raise ValueError(
                f"skill name {metadata.name!r} contains unsafe characters"
            )

        bundle_dir = Path(output_root) / safe_name
        bundle_dir.mkdir(parents=True, exist_ok=True)

        # SKILL.md = frontmatter + body
        description = bundle.get("description", "").strip()
        body = bundle.get("skill_md_body", "").strip()
        skill_md = bundle_dir / "SKILL.md"
        skill_md.write_text(
            _frontmatter(metadata, description) + "\n\n" + body + "\n",
            encoding="utf-8",
        )

        # Subdirectories — only create when non-empty
        for subdir, entries, set_exec in (
            ("references", bundle.get("references", []), False),
            ("scripts", bundle.get("scripts", []), True),
            ("templates", bundle.get("templates", []), False),
        ):
            if not entries:
                continue
            target_dir = bundle_dir / subdir
            target_dir.mkdir(parents=True, exist_ok=True)
            for entry in entries:
                fname = _safe_relative(entry.get("filename", ""))
                if fname is None:
                    logger.warning(
                        "[skills-creator] dropping unsafe filename %r in %s",
                        entry.get("filename"), subdir,
                    )
                    continue
                # Disallow escaping target_dir even after _safe_relative
                # (defence in depth — _safe_relative already blocks "..").
                target = (target_dir / fname).resolve()
                try:
                    target.relative_to(target_dir.resolve())
                except ValueError:
                    logger.warning(
                        "[skills-creator] dropping out-of-bundle path %s",
                        target,
                    )
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(entry.get("content", ""), encoding="utf-8")
                if set_exec:
                    try:
                        target.chmod(0o755)
                    except OSError:
                        pass

        return str(bundle_dir)

    # ------------------------------------------------------------------
    # Async convenience wrapper
    # ------------------------------------------------------------------

    async def create_bundle_async(
        self,
        *,
        materials: list[Material],
        metadata: CreatorMetadata,
        output_root: str,
        timeout_s: float = 180.0,
    ) -> str:
        """Async wrapper running :meth:`create_bundle` in a thread.

        Same return / raise contract as the sync version, plus
        :class:`asyncio.TimeoutError` if ``timeout_s`` is exceeded.
        """
        return await asyncio.wait_for(
            asyncio.to_thread(
                self.create_bundle,
                materials=materials,
                metadata=metadata,
                output_root=output_root,
            ),
            timeout=timeout_s,
        )
