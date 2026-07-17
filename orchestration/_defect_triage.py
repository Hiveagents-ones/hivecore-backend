"""Root-cause triage for the defect-driven fix round (layer ①).

The historical fix round dispatched one task *per failed requirement*.
When a single defect (e.g. a frontend crash) cascades into many failed
requirements, that mismatch sends healthy-code agents off to "fix"
things that aren't broken — regressing what already worked.

This module re-clusters failed requirements around their *root cause*
using the cross-diagnosis report (which already traces UX/API symptoms
to ``file:line`` root causes).  Each cluster becomes a :class:`Defect`
owned by the agent whose repo contains the root-cause file.

Anti-hallucination: a defect's ``files`` must be a subset of the files
actually named in the diagnosis (mirrors the v153 critic-anchor fix).
When no diagnosis is available the caller falls back to the legacy
per-requirement behaviour.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# file path, optionally suffixed with ``:line``.  Requires a dotted
# extension so prose words aren't mistaken for files.
_FILE_LINE_RE = re.compile(
    r"([A-Za-z0-9_./\-]+\.[A-Za-z0-9]+)(?::(\d+))?",
)

# Known source/code extensions.  A dotted token only counts as a file
# when it contains a path separator OR carries one of these extensions —
# otherwise expressions like ``T.filter`` or ``arr.map`` get mis-parsed
# as file paths.
_CODE_EXTS = frozenset(
    {
        "ts", "tsx", "js", "jsx", "mjs", "cjs", "vue", "svelte",
        "py", "go", "rs", "java", "kt", "rb", "php", "c", "cc", "cpp",
        "h", "hpp", "cs", "swift", "css", "scss", "less", "html", "htm",
        "json", "yaml", "yml", "toml", "md", "sql", "sh", "env",
    },
)


def _looks_like_file(token: str) -> bool:
    """Return whether a dotted token is plausibly a real file path.

    Args:
        token (`str`):
            Candidate token such as ``src/App.tsx`` or ``T.filter``.

    Returns:
        `bool`:
            ``True`` when the token has a path separator or a known code
            extension.
    """
    if "/" in token:
        return True
    ext = token.rsplit(".", 1)[-1].lower()
    return ext in _CODE_EXTS


@dataclass
class DiagnosisEntry:
    """A single 问题/根因/修复 block parsed from cross-diagnosis text.

    Attributes:
        symptom (`str`):
            The observed UX/API symptom.
        root_cause (`str`):
            Free-text root-cause description (includes ``file:line``).
        fix_hint (`str`):
            One-line fix instruction.
        files (`list[str]`):
            ``file`` or ``file:line`` tokens found in ``root_cause``.
    """

    symptom: str = ""
    root_cause: str = ""
    fix_hint: str = ""
    files: list[str] = field(default_factory=list)


@dataclass
class Defect:
    """A clustered defect: one root cause, possibly many failed reqs.

    Attributes:
        root_cause (`str`):
            Human-readable root-cause description.
        files (`list[str]`):
            ``file:line`` tokens for the root cause (anchored to the
            diagnosis — never hallucinated).
        affected_req_ids (`list[str]`):
            Failed requirement node ids attributed to this defect.
        owner_agent (`str | None`):
            Agent id that owns the root-cause file, or ``None`` when it
            could not be resolved (dispatch falls back to consensus).
        fix_hint (`str`):
            Suggested fix instruction from the diagnosis.
    """

    root_cause: str
    files: list[str] = field(default_factory=list)
    affected_req_ids: list[str] = field(default_factory=list)
    owner_agent: str | None = None
    fix_hint: str = ""

    def file_paths(self) -> list[str]:
        """Return root-cause files with any ``:line`` suffix stripped.

        Returns:
            `list[str]`:
                Distinct file paths.
        """
        out: list[str] = []
        for f in self.files:
            path = f.split(":", 1)[0]
            if path and path not in out:
                out.append(path)
        return out


def _extract_files(text: str) -> list[str]:
    """Pull ``file`` / ``file:line`` tokens out of a text blob.

    Args:
        text (`str`):
            Arbitrary text (typically a root-cause line).

    Returns:
        `list[str]`:
            Distinct tokens, preserving ``:line`` when present.
    """
    out: list[str] = []
    for m in _FILE_LINE_RE.finditer(text or ""):
        path, line = m.group(1), m.group(2)
        if not _looks_like_file(path):
            continue
        token = f"{path}:{line}" if line else path
        if token not in out:
            out.append(token)
    return out


def parse_diagnosis_report(text: str) -> list[DiagnosisEntry]:
    """Parse the cross-diagnosis report into structured entries.

    Recognises the documented block format::

        问题：{symptom}
        根因：{file}:{line} — {description}
        修复：{instruction}

    Blocks may be separated by blank lines or fences; parsing is
    line-oriented and tolerant of missing fields.

    Args:
        text (`str`):
            Raw cross-diagnosis report.

    Returns:
        `list[DiagnosisEntry]`:
            One entry per recognised block (entries with neither a
            symptom nor a root cause are dropped).
    """
    if not text:
        return []
    entries: list[DiagnosisEntry] = []
    cur = DiagnosisEntry()

    def _flush() -> None:
        nonlocal cur
        if cur.symptom or cur.root_cause:
            cur.files = _extract_files(cur.root_cause)
            entries.append(cur)
        cur = DiagnosisEntry()

    for raw in text.splitlines():
        line = raw.strip().lstrip("-*# ").strip()
        if not line:
            continue
        m = re.match(r"^(问题|现象|symptom)\s*[:：]\s*(.*)$", line, re.I)
        if m:
            if cur.symptom or cur.root_cause:
                _flush()
            cur.symptom = m.group(2).strip()
            continue
        m = re.match(r"^(根因|root\s*cause)\s*[:：]\s*(.*)$", line, re.I)
        if m:
            cur.root_cause = m.group(2).strip()
            continue
        m = re.match(r"^(修复|fix)\s*[:：]\s*(.*)$", line, re.I)
        if m:
            cur.fix_hint = m.group(2).strip()
            continue
    _flush()
    return entries


def diagnosis_files(entries: list[DiagnosisEntry]) -> set[str]:
    """Return the set of file paths named anywhere in the diagnosis.

    Used to anchor LLM-clustered defects: a defect referencing a file
    outside this set is hallucinated and must be dropped.

    Args:
        entries (`list[DiagnosisEntry]`):
            Parsed diagnosis entries.

    Returns:
        `set[str]`:
            Distinct file paths (``:line`` suffixes stripped).
    """
    files: set[str] = set()
    for e in entries:
        for f in e.files:
            files.add(f.split(":", 1)[0])
    return files


def resolve_owner(
    file_path: str,
    agent_repo_map: dict[str, str],
) -> str | None:
    """Map a root-cause file to the agent whose repo contains it.

    Matching is by longest repo-path prefix.  ``agent_repo_map`` values
    are repo path prefixes (absolute like ``/workspace/frontend`` or
    bare like ``frontend``); the file path is normalised the same way.

    Args:
        file_path (`str`):
            Root-cause file path (``:line`` already stripped).
        agent_repo_map (`dict[str, str]`):
            ``agent_id -> repo path prefix``.

    Returns:
        `str | None`:
            Owning agent id, or ``None`` when no repo prefix matches.
    """
    if not file_path or not agent_repo_map:
        return None
    norm = file_path.lstrip("./")
    best_agent: str | None = None
    best_len = -1
    for agent_id, repo in agent_repo_map.items():
        if not repo:
            continue
        prefix = repo.rstrip("/").split("/")[-1] if "/" in repo else repo
        prefix = prefix.strip("/")
        if not prefix:
            continue
        if norm == prefix or norm.startswith(prefix + "/"):
            if len(prefix) > best_len:
                best_len = len(prefix)
                best_agent = agent_id
    return best_agent


def _match_reqs_to_entry(
    entry: DiagnosisEntry,
    failed_reqs: dict[str, str],
) -> list[str]:
    """Attribute failed requirements to a diagnosis entry heuristically.

    A requirement is attributed when the entry's symptom or root cause
    mentions the requirement id, or shares a file token with it.

    Args:
        entry (`DiagnosisEntry`):
            Parsed diagnosis entry.
        failed_reqs (`dict[str, str]`):
            ``req_id -> reason/description text``.

    Returns:
        `list[str]`:
            Matched requirement ids.
    """
    blob = f"{entry.symptom} {entry.root_cause} {entry.fix_hint}"
    matched: list[str] = []
    for rid, reason in failed_reqs.items():
        if rid and rid in blob:
            matched.append(rid)
            continue
        for f in entry.files:
            path = f.split(":", 1)[0]
            if path and reason and path in reason:
                matched.append(rid)
                break
    return matched


def triage_defects(
    diagnosis_text: str,
    failed_reqs: dict[str, str],
    agent_repo_map: dict[str, str] | None = None,
) -> list[Defect]:
    """Cluster failed requirements into root-cause defects.

    Deterministic clustering: one defect per distinct root-cause file
    named in the diagnosis.  Requirements are attributed to defects by
    id / file mention; any failed requirement not attributed to a
    file-anchored defect is collected into a residual defect so nothing
    is silently dropped.

    Args:
        diagnosis_text (`str`):
            Raw cross-diagnosis report. Empty → returns ``[]`` and the
            caller falls back to legacy per-requirement dispatch.
        failed_reqs (`dict[str, str]`):
            ``req_id -> reason/description`` for failed requirements.
        agent_repo_map (`dict[str, str] | None`, optional):
            ``agent_id -> repo path prefix`` for owner resolution.

    Returns:
        `list[Defect]`:
            Root-cause-anchored defects. Empty when there is no usable
            diagnosis.
    """
    agent_repo_map = agent_repo_map or {}
    entries = parse_diagnosis_report(diagnosis_text)
    entries = [e for e in entries if e.files]
    if not entries:
        return []

    valid_files = diagnosis_files(entries)

    # Group entries by their primary (first) root-cause file so several
    # symptoms tracing to the same file collapse into one defect.
    by_file: dict[str, Defect] = {}
    attributed: set[str] = set()
    for entry in entries:
        primary = entry.files[0].split(":", 1)[0]
        # Anchor guard: primary must be a genuine diagnosis file.
        if primary not in valid_files:
            logger.warning(
                "[triage] dropped defect with unanchored file %s", primary,
            )
            continue
        defect = by_file.get(primary)
        if defect is None:
            defect = Defect(
                root_cause=entry.root_cause or entry.symptom,
                files=[],
                owner_agent=resolve_owner(primary, agent_repo_map),
                fix_hint=entry.fix_hint,
            )
            by_file[primary] = defect
        # Merge anchored files only.
        for f in entry.files:
            if f.split(":", 1)[0] in valid_files and f not in defect.files:
                defect.files.append(f)
        for rid in _match_reqs_to_entry(entry, failed_reqs):
            if rid not in defect.affected_req_ids:
                defect.affected_req_ids.append(rid)
                attributed.add(rid)

    defects = list(by_file.values())

    # Residual: failed reqs no file-anchored defect claimed.  Attach
    # them to the single defect if there is exactly one (the common
    # "one crash cascaded to everything" case); otherwise keep a
    # dedicated residual defect so they still get worked.
    residual = [r for r in failed_reqs if r not in attributed]
    if residual:
        if len(defects) == 1:
            for r in residual:
                if r not in defects[0].affected_req_ids:
                    defects[0].affected_req_ids.append(r)
        else:
            defects.append(
                Defect(
                    root_cause="未归因到具体根因文件的失败需求",
                    files=[],
                    affected_req_ids=list(residual),
                    owner_agent=None,
                ),
            )
    return defects
