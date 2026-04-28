"""Composer 切换 flag。

读取顺序：
1. 全局环境变量 (COMPOSER_BACKED_TEMPLATE / _TEAMSELECT) — "true" / "1" 视为开
2. 项目白名单 (COMPOSER_BACKED_TEMPLATE_PROJECTS=p1,p2,...)

默认全部关闭，保证零生产影响。
"""
from __future__ import annotations

import os


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _project_allowed(env_name: str, project_id: str | None) -> bool:
    if not project_id:
        return False
    raw = os.environ.get(env_name, "")
    if not raw:
        return False
    allow = {p.strip() for p in raw.split(",") if p.strip()}
    return str(project_id) in allow


def composer_backed_template_enabled(*, project_id: str | None = None) -> bool:
    """Return True if the Composer-backed template path is enabled.

    Args:
        project_id (`str | None`, optional):
            The project identifier used for per-project allowlist lookup.
            Pass ``None`` to skip allowlist check.

    Returns:
        `bool`:
            ``True`` when either the global env flag is truthy or the project
            is in the per-project allowlist; ``False`` otherwise.
    """
    if _env_truthy("COMPOSER_BACKED_TEMPLATE"):
        return True
    return _project_allowed("COMPOSER_BACKED_TEMPLATE_PROJECTS", project_id)


def composer_backed_teamselect_enabled(*, project_id: str | None = None) -> bool:
    """Return True if the Composer-backed team-select path is enabled.

    Args:
        project_id (`str | None`, optional):
            The project identifier used for per-project allowlist lookup.
            Pass ``None`` to skip allowlist check.

    Returns:
        `bool`:
            ``True`` when either the global env flag is truthy or the project
            is in the per-project allowlist; ``False`` otherwise.
    """
    if _env_truthy("COMPOSER_BACKED_TEAMSELECT"):
        return True
    return _project_allowed("COMPOSER_BACKED_TEAMSELECT_PROJECTS", project_id)
