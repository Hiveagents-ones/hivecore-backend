"""录制运行中 ECI 项目的 _build_agent_skills 产物作为 parity fixture。

从 aliyun ECI 容器（orchestrator）里 cat 出 /workspace/_agent-homes/{aid}/skills/{aid}/SKILL.md
+ references/*.md，写到 tests/composer_parity_fixtures/build_skills/{tag}/{aid}/。

Plan 原文用 ssh+rsync，实际数据源在 ECI 不在 ECS，故改用 aliyun eci ExecContainerCommand。

已确认的运行中项目：
  project_id=335, execution_round_id=95c2cf8d-f7ec-44ab-8bd8-380917e5138f,
    container_group_id=eci-bp1ixf0k6s9iilfjhotv,
    agents: Agent-335-1-e0e4f9, Agent-335-2-6cda2e, Agent-335-3-dd324a
  project_id=510, execution_round_id=1856834f-6bb8-4922-9d15-ad5c912a0b40,
    container_group_id=eci-bp16l02ghhhmzvlwodlk,
    agents: (auto-discovered)

用法：
    python scripts/record_build_skills_fixtures.py \\
        --container-group-id eci-bp1ixf0k6s9iilfjhotv --tag 335
"""
from __future__ import annotations
import argparse
import json
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_BASE = ROOT / "tests" / "composer_parity_fixtures" / "build_skills"
REGION = "cn-hangzhou"
CONTAINER = "orchestrator"


def eci_exec(eci_id: str, command: str) -> str:
    cmd = [
        "aliyun", "eci", "ExecContainerCommand",
        "--RegionId", REGION,
        "--ContainerGroupId", eci_id,
        "--ContainerName", CONTAINER,
        "--Sync", "true",
        "--Command", json.dumps(["/bin/sh", "-c", command]),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"eci_exec: non-JSON response for command {command!r}\n"
            f"stdout: {proc.stdout[:200]!r}"
        ) from exc
    return data.get("SyncResponse", "")


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Record _build_agent_skills output from a running ECI container as parity fixtures."
    )
    ap.add_argument("--container-group-id", required=True, help="ECI container group ID")
    ap.add_argument("--tag", required=True, help="Fixture subdirectory tag, e.g. project id (335, 510)")
    args = ap.parse_args()

    out_dir = OUT_BASE / args.tag
    out_dir.mkdir(parents=True, exist_ok=True)

    listing = eci_exec(args.container_group_id, "ls /workspace/_agent-homes")
    aids = [line.strip() for line in listing.splitlines() if line.strip()]
    if not aids:
        print(f"ERROR: no agents found under /workspace/_agent-homes in {args.container_group_id}", file=sys.stderr)
        return 1

    print(f"Found agents: {aids}")

    count = 0
    for aid in aids:
        skill_md = eci_exec(
            args.container_group_id,
            f"cat /workspace/_agent-homes/{shlex.quote(aid)}/skills/{shlex.quote(aid)}/SKILL.md 2>/dev/null || true",
        )
        if not skill_md.strip():
            print(f"WARN: no SKILL.md for {aid}", file=sys.stderr)
            continue

        agent_out = out_dir / aid
        agent_out.mkdir(exist_ok=True)
        (agent_out / "SKILL.md").write_text(skill_md, encoding="utf-8")
        count += 1
        print(f"  Recorded {aid}/SKILL.md ({len(skill_md)} chars)")

        # References（optional — 如果目录不存在则 ls 返回空）
        refs_listing = eci_exec(
            args.container_group_id,
            f"ls /workspace/_agent-homes/{shlex.quote(aid)}/skills/{shlex.quote(aid)}/references/ 2>/dev/null || true",
        )
        ref_names = [r.strip() for r in refs_listing.splitlines() if r.strip()]
        if ref_names:
            (agent_out / "references").mkdir(exist_ok=True)
            for rname in ref_names:
                content = eci_exec(
                    args.container_group_id,
                    f"cat /workspace/_agent-homes/{shlex.quote(aid)}/skills/{shlex.quote(aid)}/references/{shlex.quote(rname)} 2>/dev/null || true",
                )
                if content.strip():
                    (agent_out / "references" / rname).write_text(content, encoding="utf-8")
                    count += 1
                    print(f"  Recorded {aid}/references/{rname} ({len(content)} chars)")

    print(f"Recorded {count} files for tag={args.tag} (agents={len(aids)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
