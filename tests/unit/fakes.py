"""Shared fakes for unit tests (no network, no real AWS)."""
import json

from agentscope.credential import OpenAICredential
from agentscope.model import ChatResponse, OpenAIChatModel

from agents.common.gateway import GatewayToolError
from agents.lambdas.gateway_tools import ToolError


class ScriptedChatModel(OpenAIChatModel):
    """AgentScope OpenAIChatModel whose API call is replaced by scripted responses."""

    def __init__(self, responses):
        super().__init__(credential=OpenAICredential(api_key="unit-test", base_url="https://llm.invalid/v1"),
                         model="fake", stream=False)
        self.responses = list(responses)
        self.seen_tools = []

    async def _call_api(self, model_name, messages, tools=None, tool_choice=None, **kw):
        self.seen_tools.append([t.get("function", {}).get("name") for t in (tools or [])])
        return self.responses.pop(0)


class InProcessGateway:
    """ToolGateway backed by the real GameTools Lambda logic (moto-backed)."""

    def __init__(self, game_tools):
        self.game_tools = game_tools
        self.calls = []

    async def call_tool(self, name, arguments):
        self.calls.append((name, json.loads(json.dumps(arguments))))
        try:
            return self.game_tools.dispatch(name, arguments)
        except ToolError as e:
            raise GatewayToolError(str(e)) from e


class RecordingPusher:
    def __init__(self):
        self.sent = []

    def push(self, session_id, message):
        self.sent.append((session_id, message))
        return 1
