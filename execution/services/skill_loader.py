# -*- coding: utf-8 -*-
"""Agent Skills loader — parses SKILL.md files and generates the index.

Skills are pluggable knowledge directories that live under ``backend/skills/``.
Each Skill is a sub-directory containing a ``SKILL.md`` with YAML frontmatter.

Usage::

    from execution.services.skill_loader import list_available_skills, generate_index

    skills = list_available_skills()
    index_md = generate_index()
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

# Resolve skills root relative to the *backend* package directory.
# backend/execution/services/skill_loader.py  →  backend/skills/
_SKILLS_ROOT = Path(__file__).resolve().parent.parent.parent / "skills"


@dataclass
class AgentSkill:
    """Parsed representation of a single Skill directory.

    Attributes:
        name (`str`):
            Unique skill identifier (directory name).
        description (`str`):
            One-line description from YAML frontmatter.
        tags (`list[str]`):
            Searchable tags from YAML frontmatter.
        dir (`Path`):
            Absolute path to the skill directory.
    """

    name: str
    description: str = ""
    tags: list[str] = field(default_factory=list)
    dir: Path = field(default_factory=lambda: Path("."))


def _parse_frontmatter(text: str) -> dict:
    """Extract YAML frontmatter from a Markdown string.

    Handles the ``---`` delimited block at the top of a Markdown file.
    Uses a simple line-based parser to avoid requiring PyYAML at import
    time (lazy-loading principle).

    Args:
        text (`str`):
            Full text content of a SKILL.md file.

    Returns:
        `dict`:
            Parsed frontmatter key-value pairs.
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}

    fm_lines: list[str] = []
    for line in lines[1:]:
        if line.strip() == "---":
            break
        fm_lines.append(line)
    else:
        # No closing --- found
        return {}

    result: dict = {}
    for line in fm_lines:
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip().strip('"').strip("'")

        # Handle inline YAML list:  [a, b, c]
        if value.startswith("[") and value.endswith("]"):
            items = value[1:-1].split(",")
            value = [item.strip().strip('"').strip("'") for item in items if item.strip()]

        result[key] = value

    return result


def parse_skill_md(path: Path) -> AgentSkill:
    """Parse a single SKILL.md file into an ``AgentSkill``.

    Args:
        path (`Path`):
            Path to the SKILL.md file.

    Returns:
        `AgentSkill`:
            Parsed skill data.
    """
    text = path.read_text(encoding="utf-8")
    fm = _parse_frontmatter(text)

    name = fm.get("name", path.parent.name)
    description = fm.get("description", "")
    tags = fm.get("tags", [])
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",") if t.strip()]

    return AgentSkill(name=name, description=description, tags=tags, dir=path.parent)


def list_available_skills(skills_root: Path | None = None) -> list[AgentSkill]:
    """List all available Skills under the skills root directory.

    Scans ``backend/skills/*/SKILL.md`` and returns parsed ``AgentSkill``
    objects for each valid entry.

    Args:
        skills_root (`Path | None`, optional):
            Override the default skills root directory.

    Returns:
        `list[AgentSkill]`:
            Sorted list of available skills.
    """
    root = skills_root or _SKILLS_ROOT
    if not root.is_dir():
        logger.warning("[skill_loader] Skills root not found: %s", root)
        return []

    skills: list[AgentSkill] = []
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name.startswith("_"):
            continue
        skill_md = child / "SKILL.md"
        if not skill_md.is_file():
            logger.debug("[skill_loader] Skipping %s — no SKILL.md", child.name)
            continue
        try:
            skill = parse_skill_md(skill_md)
            skills.append(skill)
        except Exception as e:
            logger.warning("[skill_loader] Failed to parse %s: %s", skill_md, e)

    logger.info("[skill_loader] Found %d skills under %s", len(skills), root)
    return skills


def generate_index(skills_root: Path | None = None) -> str:
    """Generate ``_index.md`` content from available Skills.

    Args:
        skills_root (`Path | None`, optional):
            Override the default skills root directory.

    Returns:
        `str`:
            Markdown index content.
    """
    skills = list_available_skills(skills_root)
    lines = ["# Available Skills", ""]
    for skill in skills:
        lines.append(f"- {skill.name}: {skill.description}")
    lines.append("")  # trailing newline
    return "\n".join(lines)


# ============ External Skills Discovery (via npx skills CLI) ============

import re
import subprocess

# Pattern: "owner/repo@skill-name" at start of line (after stripping ANSI)
_SKILL_ID_RE = re.compile(r"^([\w.\-]+)/([\w.\-]+)@([\w.\-]+)$")


def _strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences from a string.

    Args:
        text (`str`):
            Text potentially containing ANSI escape codes.

    Returns:
        `str`:
            Clean text without escape sequences.
    """
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def search_skills(
    query: str,
    limit: int = 10,
) -> list[dict]:
    """Search the skills.sh registry via ``npx skills find``.

    Runs ``npx skills find <query>`` as a subprocess and parses
    the CLI output to extract matching skill IDs.

    Args:
        query (`str`):
            Search keywords (e.g. ``"react"``, ``"playwright testing"``).
        limit (`int`, optional):
            Maximum number of results to return. Defaults to 10.

    Returns:
        `list[dict]`:
            Matching skills with keys ``id``, ``owner``, ``repo``,
            ``skill_name``, ``url``.
    """
    try:
        proc = subprocess.run(
            ["npx", "skills", "find", query],
            capture_output=True,
            text=True,
            timeout=30,
        )
        raw_output = proc.stdout or ""
    except FileNotFoundError:
        logger.warning("[skill_loader] npx not found — is Node.js installed?")
        return []
    except subprocess.TimeoutExpired:
        logger.warning("[skill_loader] npx skills find timed out")
        return []
    except Exception as e:
        logger.warning("[skill_loader] npx skills find error: %s", e)
        return []

    clean = _strip_ansi(raw_output)
    results: list[dict] = []

    for line in clean.splitlines():
        line = line.strip()
        m = _SKILL_ID_RE.match(line)
        if not m:
            continue
        owner, repo, skill_name = m.group(1), m.group(2), m.group(3)
        results.append({
            "id": f"{owner}/{repo}@{skill_name}",
            "owner": owner,
            "repo": repo,
            "skill_name": skill_name,
            "url": f"https://skills.sh/{owner}/{repo}/{skill_name}",
        })
        if len(results) >= limit:
            break

    logger.info(
        "[skill_loader] search_skills(%r) → %d results",
        query, len(results),
    )
    return results
