"""Regression tests for the deterministic Playwright runtime probe."""

import asyncio
import shutil
from pathlib import Path
from unittest.mock import MagicMock


class _SuccessfulProcess:
    returncode = 0

    async def communicate(self) -> tuple[bytes, bytes]:
        return b"", b""


def test_probe_uses_global_runtime_when_delivery_has_newer_playwright(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """A local 1.62 CLI/module must not shadow the image's 1.58 runtime."""
    from orchestration import _acceptance as acceptance

    node_binary = shutil.which("node")
    assert node_binary is not None

    delivery = tmp_path / "delivery"
    local_bin = delivery / "node_modules" / ".bin"
    local_module = delivery / "node_modules" / "playwright"
    local_bin.mkdir(parents=True)
    local_module.mkdir(parents=True)
    local_cli = local_bin / "playwright"
    local_cli.write_text("#!/bin/sh\necho 'Version 1.62.0'\n")
    local_cli.chmod(0o755)
    (local_module / "index.js").write_text(
        "throw new Error('delivery Playwright 1.62 was loaded');\n",
    )

    global_module = tmp_path / "global" / "playwright"
    global_module.mkdir(parents=True)
    global_cli = global_module / "cli.js"
    global_cli.write_text("console.log('Version 1.58.2');\n")
    (global_module / "index.js").write_text(
        "module.exports = { chromium: { launch: async () => "
        "({ close: async () => {} }) } };\n",
    )
    browsers_path = tmp_path / "playwright-browsers"
    browsers_path.mkdir()

    monkeypatch.setattr(
        acceptance,
        "_GLOBAL_NODE_BINARY",
        node_binary,
        raising=False,
    )
    monkeypatch.setattr(
        acceptance,
        "_GLOBAL_PLAYWRIGHT_CLI",
        str(global_cli),
        raising=False,
    )
    monkeypatch.setattr(
        acceptance,
        "_GLOBAL_PLAYWRIGHT_MODULE",
        str(global_module),
        raising=False,
    )
    monkeypatch.setattr(
        acceptance,
        "_PLAYWRIGHT_BROWSERS_PATH",
        str(browsers_path),
        raising=False,
    )

    real_spawn = asyncio.create_subprocess_exec

    async def _spawn(*args, **kwargs):
        if args[:4] == ("npm", "list", "-g", "@playwright/mcp"):
            return _SuccessfulProcess()
        return await real_spawn(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _spawn)

    workspace = MagicMock()
    workspace.repo_dir = str(delivery)
    validator = acceptance.AcceptanceValidator(
        config={},
        workspace=workspace,
        sse=MagicMock(),
        task_board=MagicMock(),
        requirement="test",
    )

    result = asyncio.run(validator._check_playwright())

    assert "Playwright Version 1.58.2 + Chromium" in result
    assert "1.62.0" not in result
