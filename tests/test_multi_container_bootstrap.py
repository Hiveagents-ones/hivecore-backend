"""Tests for sidecar inline-bootstrap entrypoint.

Verifies that _build_agent_container produces a container spec
with bash inline-bootstrap rather than direct baked start.sh
execution. Regression guard for the case where image-baked
/opt/agent/start.sh is older than the bundle's version.
"""
from unittest.mock import MagicMock, patch
import pytest


def test_agent_container_uses_inline_bootstrap():
    """ENTRYPOINT must be `bash -c` with inline bootstrap that
    downloads bundle and exec's /opt/agent/start.sh. NOT
    `bash /opt/agent/start.sh` directly (that loads stale baked
    start.sh into memory and ignores bundle updates)."""
    # Stub the alibabacloud SDK Container model
    with patch("alibabacloud_eci20180808.models.CreateContainerGroupRequestContainer") as MockContainer, \
         patch("alibabacloud_eci20180808.models.CreateContainerGroupRequestContainerEnvironmentVar"), \
         patch("alibabacloud_eci20180808.models.CreateContainerGroupRequestContainerPort"), \
         patch("alibabacloud_eci20180808.models.CreateContainerGroupRequestContainerVolumeMount"):
        from orchestration.multi_container import _build_agent_container
        _build_agent_container(
            index=0,
            agent_id="Agent-X",
            role="developer",
            image="example.com/img:latest",
            base_env={},
            cpu=1.0,
            memory=2.0,
        )
        # Inspect the kwargs passed to Container(...)
        kwargs = MockContainer.call_args.kwargs
        assert kwargs["command"] == ["/bin/bash", "-c"]
        # arg must be a single-element list with inline shell
        assert isinstance(kwargs["arg"], list)
        assert len(kwargs["arg"]) == 1
        boot = kwargs["arg"][0]
        # Critical: must download CODE_BUNDLE_URL, extract, then exec
        assert "CODE_BUNDLE_URL" in boot
        assert "tar xzf" in boot
        assert "exec /opt/agent/start.sh" in boot
        # Must NOT directly invoke baked start.sh as the only arg
        assert kwargs["arg"] != ["/opt/agent/start.sh"]


def test_agent_container_bootstrap_handles_missing_bundle_url():
    """If CODE_BUNDLE_URL is empty, bootstrap must still exec
    start.sh (fallback to image baked-in version, may be stale
    but at least starts)."""
    with patch("alibabacloud_eci20180808.models.CreateContainerGroupRequestContainer") as MockContainer, \
         patch("alibabacloud_eci20180808.models.CreateContainerGroupRequestContainerEnvironmentVar"), \
         patch("alibabacloud_eci20180808.models.CreateContainerGroupRequestContainerPort"), \
         patch("alibabacloud_eci20180808.models.CreateContainerGroupRequestContainerVolumeMount"):
        from orchestration.multi_container import _build_agent_container
        _build_agent_container(
            index=1,
            agent_id="Agent-Y",
            role="reviewer",
            image="example.com/img:latest",
            base_env={},
            cpu=1.0,
            memory=2.0,
        )
        kwargs = MockContainer.call_args.kwargs
        boot = kwargs["arg"][0]
        # exec must be unconditional (no `if CODE_BUNDLE_URL` wrapping
        # the exec line — only the download is conditional)
        # Specifically: `fi;` should appear before `exec`, meaning
        # the if-block has closed before the exec.
        fi_pos = boot.rfind("fi;")
        exec_pos = boot.find("exec /opt/agent/start.sh")
        assert fi_pos < exec_pos, "exec must run unconditionally (after the if's fi)"
