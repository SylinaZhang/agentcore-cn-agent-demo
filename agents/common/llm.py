"""AgentScope model factory for the overseas Bedrock Access Gateway (OpenAI-compatible).

LLM calls go directly from the Runtime (PUBLIC network mode) to the proxy over HTTPS; they do
not traverse AgentCore Gateway. Cross-border links are flaky, so we use long timeouts and
retries.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from agentscope.agent import Agent
from agentscope.credential import OpenAICredential
from agentscope.formatter import OpenAIChatFormatter
from agentscope.message import Msg, TextBlock
from agentscope.model import OpenAIChatModel

from .config import Settings
from .credentials import ApiKeyProvider

log = logging.getLogger(__name__)


def flatten_text_content(messages: list[dict]) -> list[dict]:
    """The Bedrock Access Gateway validates `content` as a plain string for system (and
    assistant/tool) messages and rejects the OpenAI "list of text parts" form. Collapse
    text-only part lists to a string; leave lists that carry images/audio untouched."""
    for m in messages:
        c = m.get("content")
        if isinstance(c, list) and c and all(isinstance(p, dict) and p.get("type") == "text" for p in c):
            m["content"] = "\n".join(p.get("text", "") for p in c)
    return messages


class ProxyChatFormatter(OpenAIChatFormatter):
    async def format(self, msgs):  # type: ignore[override]
        return flatten_text_content(await super().format(msgs))


async def build_chat_model(settings: Settings, key_provider: ApiKeyProvider) -> OpenAIChatModel:
    key = await key_provider.get_api_key()
    return OpenAIChatModel(
        credential=OpenAICredential(api_key=key.reveal(), base_url=settings.llm_base_url),
        model=settings.llm_model,
        parameters=OpenAIChatModel.Parameters(max_tokens=settings.llm_max_tokens),
        stream=False,
        formatter=ProxyChatFormatter(),
        max_retries=3,
        retry_delay=3.0,
        # openai>=3 uses httpx2 internally; a plain float timeout is portable.
        client_kwargs={"timeout": settings.llm_timeout_seconds},
    )


@dataclass
class LlmResult:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0


def usage_of(msg: Msg) -> tuple[int, int]:
    usage = getattr(msg, "usage", None)
    if usage is None:
        return 0, 0
    return int(getattr(usage, "input_tokens", 0) or 0), int(getattr(usage, "output_tokens", 0) or 0)


async def complete(model: Any, system_prompt: str, user_prompt: str, name: str = "worker") -> LlmResult:
    """One-shot completion through a tool-less AgentScope agent."""
    agent = Agent(name=name, system_prompt=system_prompt, model=model)
    try:
        reply = await agent.reply(Msg(name="user", role="user", content=[TextBlock(text=user_prompt)]))
    except Exception as e:  # surface the proxy's error body (never contains our key) for diagnosis
        body = getattr(e, "body", None) or getattr(getattr(e, "response", None), "text", None)
        log.error("LLM call failed: %s: %s | body=%s", type(e).__name__, e, str(body)[:800])
        raise
    inp, out = usage_of(reply)
    return LlmResult(text=reply.get_text_content() or "", input_tokens=inp, output_tokens=out)


def estimate_cost_usd(settings: Settings, input_tokens: int, output_tokens: int) -> float:
    return round(
        input_tokens / 1e6 * settings.price_input_per_mtok
        + output_tokens / 1e6 * settings.price_output_per_mtok,
        6,
    )
