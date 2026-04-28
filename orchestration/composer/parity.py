"""Legacy template name → Preset 的纯翻译。

阶段 2 在 workspace_manager 切换装配源时使用。"""
from __future__ import annotations

from orchestration.composer.builtin_skills import BUILTIN_PRESETS
from orchestration.composer.models import BodyTier, Preset


def preset_for_legacy_template(template_name: str, *, role: str) -> Preset | None:
    cfg = BUILTIN_PRESETS.get(template_name)
    if cfg is None:
        return None
    return Preset(
        body_tier=cfg["body_tier"],
        skill_ids=list(cfg["skill_ids"]),
        role=role,
    )
