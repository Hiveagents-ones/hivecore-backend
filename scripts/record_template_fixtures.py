# -*- coding: utf-8 -*-
"""录制 4 个 agent_template 在不同 role 下产出的 CLAUDE.md。

输出到 tests/composer_parity_fixtures/templates/{template}.{role}.md
"""
from __future__ import annotations
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from orchestration.agent_templates import (  # noqa: E402
    list_templates, get_template, get_plan_guidance, get_repo_guidance,
)

ROLES = [
    "frontend_dev", "backend_dev", "fullstack_dev", "ui_designer",
    "ux_designer", "qa", "architect", "scaffold",
]

OUT = ROOT / "tests" / "composer_parity_fixtures" / "templates"


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    count = 0
    for tpl in list_templates():
        for role in ROLES:
            claude = get_template(tpl, role=role)
            plan = get_plan_guidance(tpl)
            repo = get_repo_guidance(tpl)
            blob = (
                f"=== CLAUDE_MD ===\n{claude}\n"
                f"=== PLAN_GUIDANCE ===\n{plan}\n"
                f"=== REPO_GUIDANCE ===\n{repo}\n"
            )
            path = OUT / f"{tpl}.{role}.md"
            path.write_text(blob, encoding="utf-8")
            count += 1
    print(f"Recorded {count} fixtures to {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
