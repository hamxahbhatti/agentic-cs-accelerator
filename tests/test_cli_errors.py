"""The terminal chat survives model and tool failures: the customer gets an apology, the chat goes on."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from agent_framework.exceptions import ChatClientException, ToolException

from csa.agent import cli
from csa.agent.tokens import TokenError


class FakeAgent:
    """Returns or raises the queued results, one per agent.run call."""

    def __init__(self, *results):
        self.results = list(results)
        self.calls = 0

    async def run(self, message, session=None):
        self.calls += 1
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


def reply(text):
    return SimpleNamespace(text=text, user_input_requests=[])


@pytest.mark.anyio
@pytest.mark.parametrize("error", [
    ChatClientException("Error code: 400 - tool call validation failed"),
    ToolException("Failed to create MCP session"),
    TokenError("Token exchange failed (401)"),
])
async def test_failed_turn_apologises_and_the_next_turn_works(error):
    agent = FakeAgent(error, reply("Your balance is $12.00."))
    assert await cli.answer(agent, None, "balance?", demo=True, turn=1) == cli.TURN_FAILED
    assert await cli.answer(agent, None, "balance?", demo=True, turn=2) == "Your balance is $12.00."


@pytest.mark.anyio
async def test_programming_errors_are_not_hidden():
    agent = FakeAgent(KeyError("bug"))
    with pytest.raises(KeyError):
        await cli.answer(agent, None, "hi", demo=True, turn=1)


@pytest.mark.anyio
async def test_declined_approval_is_sent_back_to_the_agent():
    seen = []

    class Request:
        function_call = SimpleNamespace(name="subscribe_package", arguments="{}")

        def to_function_approval_response(self, approved):
            seen.append(approved)
            return "approval"

    agent = FakeAgent(SimpleNamespace(text="", user_input_requests=[Request()]), reply("Okay, nothing bought."))
    text = await cli.answer(agent, None, "buy it", demo=False, turn=1, ask=lambda prompt: "n")
    assert text == "Okay, nothing bought."
    assert seen == [False]
