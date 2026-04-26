"""A2A-based critic runner adapter.

Provides ClaudeRunner.run()-compatible interface but invokes the
critic via the a2a synthetic-task channel so the critic LLM runs
inside the worker agent sidecar (same cwd, same file visibility).

This eliminates the path-mismatch loop documented in
docs/superpowers/specs/2026-04-26-critic-in-sidecar-design.md.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable


@dataclass
class _A2AResult:
    """RunResult-shaped object for run_critic compatibility.

    Mirrors the shape of ``deploy/agent/claude_runner.RunResult`` so
    ``run_critic`` and any other caller that inspects the result do
    not need a code path for this adapter.
    """

    text: str = ""
    return_code: int = 0
    turn_count: int = 0
    tool_count: int = 0
    elapsed: float = 0.0
    loop_reason: str = ""
    tool_history: list[dict] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)

    @property
    def success(self) -> bool:
        return self.return_code == 0

    @property
    def loop_detected(self) -> bool:
        return False

    @property
    def idle_timeout(self) -> bool:
        return self.return_code == -1


class A2ACriticRunner:
    """Adapter exposing ClaudeRunner.run() while delegating to a2a invoker.

    Args:
        invoker: Async callable taking the critic prompt and returning
            the agent's text response. Empty string on failure.
    """

    def __init__(
        self,
        invoker: Callable[[str], Awaitable[str | None]],
    ) -> None:
        self._invoker = invoker

    async def run(
        self,
        prompt: str,
        cwd: str = "",
        **kwargs: Any,
    ) -> _A2AResult:
        """Send critic prompt to sidecar and wrap the reply.

        cwd and other kwargs are ignored — the sidecar already runs in
        the worker agent's working_dir, which is the whole point.

        Mirrors ``ClaudeRunner.run`` swallow-and-encode-as-rc semantics:
        invoker exceptions are captured and surfaced via
        ``return_code=-1`` + ``loop_reason`` rather than propagated.
        """
        try:
            text = await self._invoker(prompt)
        except Exception as exc:  # noqa: BLE001 — see docstring
            return _A2AResult(
                text="",
                return_code=-1,
                loop_reason=f"a2a_invoker_exception: {exc!r}",
            )
        if text is None:
            text = ""
        elif not isinstance(text, str):
            text = str(text)
        rc = 0 if text.strip() else -1
        return _A2AResult(text=text, return_code=rc)
