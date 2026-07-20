"""v165: ask_agent empty-final-text retry (problem 9).

v126.6 removed all retries on the acceptance peer-query path; v165 adds a
single retry before falling back to the placeholder.
"""
import asyncio
import types


class _Executor:
    def __init__(self, outputs):
        # outputs: list of output_text values returned per call
        self._outputs = list(outputs)
        self.calls = []

    async def execute_node(self, **kwargs):
        self.calls.append(kwargs)
        val = self._outputs.pop(0) if self._outputs else ""
        return {"output_text": val}


def _make_self(executor):
    return types.SimpleNamespace(_executor=executor)


def _inst():
    return types.SimpleNamespace(
        agent_id="Agent-1", url="http://a", role="dev",
    )


def _call(executor):
    from orchestration._acceptance import AcceptanceValidator
    return asyncio.run(
        AcceptanceValidator._ask_agent(
            _make_self(executor), _inst(), "q?",
        )
    )


def test_first_call_nonempty_no_retry():
    ex = _Executor(["real answer"])
    assert _call(ex) == "real answer"
    assert len(ex.calls) == 1


def test_empty_then_retry_recovers():
    ex = _Executor(["", "recovered answer"])
    assert _call(ex) == "recovered answer"
    assert len(ex.calls) == 2
    # retry is tagged attempt=2
    assert ex.calls[1]["metadata"]["attempt"] == "2"


def test_both_empty_falls_back_to_placeholder():
    ex = _Executor(["", ""])
    out = _call(ex)
    assert len(ex.calls) == 2
    assert "placeholder" in out
    assert "Agent-1" in out
