"""Launch a one-shot ECI ContainerGroup for skill testing (Phase 2).

This module is the "real ECI" alternative to the LLM-emulate path in
:func:`orchestration.composer.skill_test_runner._run_skill_via_llm`.
When the env flag ``SKILL_TEST_USE_REAL_ECI=1`` is set, the test runner
calls this launcher to start an ephemeral container that:

1. Downloads the skill bundle from a pre-signed OSS URL
2. Extracts it to ``~/.claude/skills/<name>/``
3. Runs ``claude --print "<scenario.prompt>"`` with the mounted skill
4. POSTs the captured output back to
   ``POST /api/v1/skill-test-runs/<run_id>/result/``

The container script is embedded inline via the ``command`` override so
no image rebuild is needed when the script changes — see also the
``inline_bootstrap`` pattern in ``orchestration/multi_container.py``.
"""
from __future__ import annotations

import logging
import os
from typing import Optional

logger = logging.getLogger(__name__)


# Inline test-container bootstrap. Equivalent to running
# backend/scripts/skill_test_entry.sh, but embedded here so no
# image-baked script is needed.  ``set -euo pipefail`` is intentional —
# any step that fails should NOT silently POST a bogus result.
_INLINE_BOOTSTRAP = r"""set -euo pipefail
mkdir -p /home/node/.claude/skills/"$SKILL_NAME"
curl -fsSL "$SKILL_OSS_URL" -o /tmp/skill.tar.gz
tar xzf /tmp/skill.tar.gz -C /home/node/.claude/skills/"$SKILL_NAME"
SCENARIO_OUTPUT=$(claude --print "$SCENARIO_PROMPT" --max-turns 10 2>&1 || echo "[claude-error] $?")
curl -fsSL -X POST "$BACKEND_URL/api/v1/skill-test-runs/$RUN_ID/result/" \
    -H "Authorization: Bearer $BACKEND_TOKEN" \
    -H "Content-Type: application/json" \
    -d "$(python3 -c 'import json,os; print(json.dumps({"output": os.environ["SCENARIO_OUTPUT"]}))')"
"""


def _get_eci_client():
    """Build a fresh aliyun ECI client.

    Lazy import to avoid loading the SDK in environments that don't need
    ECI (e.g. unit-test fast path).

    Returns:
        `alibabacloud_eci20180808.client.Client`:
            Configured ECI client.
    """
    from alibabacloud_eci20180808.client import Client
    from alibabacloud_tea_openapi import models as open_api_models

    config = open_api_models.Config(
        access_key_id=os.environ.get('ALIBABA_CLOUD_ACCESS_KEY_ID', ''),
        access_key_secret=os.environ.get('ALIBABA_CLOUD_ACCESS_KEY_SECRET', ''),
        region_id=os.environ.get('ECI_REGION', 'cn-hangzhou'),
        endpoint=os.environ.get(
            'ECI_ENDPOINT', 'eci.cn-hangzhou.aliyuncs.com',
        ),
    )
    return Client(config)


def build_and_launch_skill_test_eci(
    *,
    run,
    signed_skill_url: str,
    backend_token: str,
    backend_url: str,
) -> Optional[str]:
    """Create a one-shot skill-test ECI ContainerGroup.

    Args:
        run (`SkillTestRun`):
            The run row this container will report back against.
        signed_skill_url (`str`):
            Pre-signed OSS GET URL for the skill bundle tar.gz.
        backend_token (`str`):
            HMAC bearer minted by
            :func:`api._skill_test_run_auth.mint_token` scoped to
            ``run.id``. The container POSTs back with this.
        backend_url (`str`):
            Public backend URL (e.g. ``https://mainapi.yisuitec.com``)
            the container POSTs to. NO trailing slash.

    Returns:
        `Optional[str]`:
            The ECI ContainerGroup ID on success, ``None`` on any
            failure (SDK error, missing config, etc.). Caller should
            mark ``run`` FAILED on None.
    """
    from alibabacloud_eci20180808.models import (
        CreateContainerGroupRequest,
        CreateContainerGroupRequestContainer,
        CreateContainerGroupRequestContainerEnvironmentVar as EnvVar,
    )

    # Build env var dict — mandatory 6 + optional Anthropic keys
    env_pairs: dict[str, str] = {
        'SKILL_OSS_URL': signed_skill_url,
        'SKILL_NAME': run.scenario.skill_release.name,
        'SCENARIO_PROMPT': run.scenario.prompt or '',
        'BACKEND_URL': backend_url.rstrip('/'),
        'RUN_ID': str(run.id),
        'BACKEND_TOKEN': backend_token,
    }

    # Claude CLI needs ANTHROPIC_API_KEY (and optional sibling vars) in the
    # container environment.
    for _k in ('ANTHROPIC_API_KEY', 'ANTHROPIC_BASE_URL', 'ANTHROPIC_AUTH_TOKEN'):
        _v = os.environ.get(_k, '')
        if _v:
            env_pairs[_k] = _v

    env_vars = [EnvVar(key=k, value=v) for k, v in env_pairs.items()]

    # Reuse the existing agent image — it ships claude CLI + curl + tar.
    registry = os.environ.get(
        'ECI_CONTAINER_REGISTRY',
        'hivecore-registry.cn-hangzhou.cr.aliyuncs.com/hivecore',
    )
    image_name = os.environ.get('ECI_AGENT_IMAGE', 'agent:latest')
    image_url = f'{registry}/{image_name}'

    container = CreateContainerGroupRequestContainer(
        name=f'skill-test-{run.id}',
        image=image_url,
        image_pull_policy='Always',
        # Inline bootstrap via command override — no image rebuild needed.
        command=['bash', '-c', _INLINE_BOOTSTRAP],
        environment_var=env_vars,
        cpu=1.0,
        memory=2.0,
    )

    region = os.environ.get('ECI_REGION', 'cn-hangzhou')
    security_group_id = os.environ.get('ECI_SECURITY_GROUP_ID', '')
    # Pick primary VSwitch; mirrors ECIAgentLauncher round-robin intent.
    vswitch_id = os.environ.get('ECI_VSWITCH_ID_PRIMARY', '')
    if not vswitch_id:
        # Fall back to first entry in the comma-separated list if set.
        vswitch_list = [
            s for s in os.environ.get('ECI_VSWITCH_IDS', '').split(',') if s
        ]
        vswitch_id = vswitch_list[0] if vswitch_list else ''

    request = CreateContainerGroupRequest(
        region_id=region,
        container_group_name=f'skill-test-{str(run.id)[:12]}',
        container=[container],
        security_group_id=security_group_id,
        v_switch_id=vswitch_id,
        auto_create_eip=False,
        restart_policy='Never',
        tag=[
            {'Key': 'skill_test_run_id', 'Value': str(run.id)},
            {'Key': 'skill_name', 'Value': run.scenario.skill_release.name},
        ],
    )

    try:
        client = _get_eci_client()
        response = client.create_container_group(request)
        cg_id = response.body.container_group_id
        if not cg_id:
            logger.error(
                '[skill-test-eci] run=%s create_container_group returned no ID',
                run.id,
            )
            return None
        logger.info(
            '[skill-test-eci] run=%s ContainerGroup %s launched',
            run.id, cg_id,
        )
        return cg_id
    except Exception:
        logger.exception(
            '[skill-test-eci] run=%s launch failed',
            run.id,
        )
        return None
