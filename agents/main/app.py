"""Main Agent - AgentCore Runtime entrypoint (MicroVM, PUBLIC network mode, inbound AWS_IAM).

Payload types:
- {"type": "chat", "session_id", "prompt"}         from the WebSocket Lambda
- {"type": "task_event", "event": {...}}           from the SNS callback Lambda
- {"type": "security_demo", "action": "env_audit" | "tool_probe"}

Start command (Dockerfile): opentelemetry-instrument python -m agents.main.app
"""
from __future__ import annotations

import logging
import re
from typing import Any

from bedrock_agentcore.runtime import BedrockAgentCoreApp

from agents.common.config import load_settings
from agents.common.credentials import IdentityApiKeyProvider
from agents.common.gateway import SigV4McpGateway
from agents.common.llm import build_chat_model
from agents.common.push import ConnectionRegistry, NullPusher, WebSocketPusher
from agents.common.runtime_client import RuntimeInvoker
from agents.common.task_store import TaskStore
from agents.common.telemetry import setup_logging

from .agent import MainAgent
from .dispatch import RuntimeDispatcher
from .security import env_audit, session_marker, unregistered_tool_probe

setup_logging()
log = logging.getLogger(__name__)
app = BedrockAgentCoreApp()
_SESSION = re.compile(r"^[A-Za-z0-9-]{8,64}$")
_state: dict[str, Any] = {}


def build_agent() -> MainAgent:
    if "agent" in _state:
        return _state["agent"]
    s = load_settings()
    keys = IdentityApiKeyProvider(region=s.region)
    tools = SigV4McpGateway(s.gateway_url, region=s.region)
    store = TaskStore(s.tasks_table, region=s.region)
    if s.backend == "eks":
        from agents.eks.dispatch import SqsDispatcher
        dispatcher = SqsDispatcher.from_env(tools)
    else:
        dispatcher = RuntimeDispatcher(RuntimeInvoker(s.sub_agent_runtime_arn, region=s.region), tools,
                                       track=app.add_async_task, untrack=app.complete_async_task)
    pusher = (WebSocketPusher(ConnectionRegistry(s.connections_table, region=s.region), s.ws_management_endpoint)
              if s.ws_management_endpoint else NullPusher())
    _state["tools"] = tools
    _state["agent"] = MainAgent(s, tools, dispatcher, lambda: build_chat_model(s, keys), pusher,
                                claim=store.claim_notification)
    return _state["agent"]


async def handle(payload: dict, agent_factory=build_agent) -> dict:
    kind = payload.get("type", "chat")
    if kind == "chat":
        sid = str(payload.get("session_id", ""))
        prompt = str(payload.get("prompt", ""))[:4000]
        if not _SESSION.match(sid) or not prompt:
            return {"type": "error", "text": "session_id and prompt are required"}
        return await agent_factory().chat(sid, prompt)
    if kind == "warmup":
        # Build the agent and touch the Gateway -> Lambda path so the first real request is fast.
        sid = str(payload.get("session_id", ""))
        agent = agent_factory()
        try:
            await agent.status(sid if _SESSION.match(sid) else "warmup-session")
        except Exception:
            log.info("warmup status probe failed (non-fatal)")
        return {"type": "warmup", "ok": True}
    if kind == "bench":
        # Elasticity / cold-start benchmark: measures Runtime routing + microVM start, no LLM call.
        return {"type": "bench", "ok": True}
    if kind == "task_event":
        return await agent_factory().on_task_event(payload.get("event") or {})
    if kind == "security_demo":
        action = payload.get("action")
        if action == "env_audit":
            return env_audit()
        if action == "session_marker":
            sid = str(payload.get("session_id", ""))
            if not _SESSION.match(sid):
                return {"error": "session_id required"}
            return session_marker("write" if payload.get("op") == "write" else "read", sid)
        if action == "tool_probe":
            agent = agent_factory()
            return await unregistered_tool_probe(agent.tools)
        if action == "sandbox_probe":
            # The Sub Agent only accepts calls from the Main Agent role, so the probe is relayed.
            import asyncio
            s = load_settings()
            invoker = RuntimeInvoker(s.sub_agent_runtime_arn, region=s.region)
            return await asyncio.to_thread(invoker.invoke, "security-probe", {"type": "security_probe"},
                                           "gomoku-probe")
        return {"error": "unknown security_demo action"}
    return {"error": f"unsupported type {kind}"}


@app.entrypoint
async def invoke(payload: dict, context: Any = None) -> dict:
    return await handle(payload or {})


if __name__ == "__main__":
    app.run()
