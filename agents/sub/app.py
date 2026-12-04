"""Sub Agent - AgentCore Runtime entrypoint (MicroVM, PUBLIC network mode, inbound AWS_IAM).

Only the Main Agent execution role may invoke this runtime (resource policy, see infra).
Invocation returns immediately with ``accepted``; the pipeline runs in the background and the
runtime reports HealthyBusy (add_async_task) until it finishes.

Start command (Dockerfile): opentelemetry-instrument python -m agents.sub.app
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from bedrock_agentcore.runtime import BedrockAgentCoreApp

from agents.common.config import load_settings
from agents.common.credentials import IdentityApiKeyProvider
from agents.common.gateway import SigV4McpGateway
from agents.common.llm import build_chat_model
from agents.common.telemetry import setup_logging

from .browser import AgentCoreBrowserVerifier
from .pipeline import GamePipeline
from .sandbox import CodeInterpreterSandbox

setup_logging()
log = logging.getLogger(__name__)
app = BedrockAgentCoreApp()
_UUID = re.compile(r"^[0-9a-f-]{36}$")
_background: set[asyncio.Task] = set()
_components: dict[str, Any] = {}


def build_pipeline() -> GamePipeline:
    if "pipeline" not in _components:
        settings = load_settings()
        keys = IdentityApiKeyProvider(region=settings.region)
        gateway = SigV4McpGateway(settings.gateway_url, region=settings.region)
        _components["settings"] = settings
        _components["pipeline"] = GamePipeline(
            settings=settings,
            tools=gateway,
            sandbox_factory=lambda: CodeInterpreterSandbox(settings.code_interpreter_id, region=settings.region),
            model_factory=lambda: build_chat_model(settings, keys),
            browser=AgentCoreBrowserVerifier(settings.browser_id, region=settings.region),
        )
    return _components["pipeline"]


async def _run_tracked(pipeline: GamePipeline, task_id: str, spec: str, inject: object) -> None:
    job = app.add_async_task("generate_game", {"task_id": task_id})
    try:
        await pipeline.run(task_id, spec, inject)
    finally:
        app.complete_async_task(job)


def start_background(pipeline: GamePipeline, task_id: str, spec: str, inject: object) -> asyncio.Task:
    # create_task copies contextvars, so the workload access token injected by the Runtime for
    # this request is still available to IdentityApiKeyProvider inside the background task.
    t = asyncio.create_task(_run_tracked(pipeline, task_id, spec, inject))
    _background.add(t)
    t.add_done_callback(_background.discard)
    return t


async def handle(payload: dict, pipeline_factory=build_pipeline) -> dict:
    kind = payload.get("type", "generate")
    if kind == "security_probe":
        from .security_probe import run_probe
        settings = load_settings()
        return await run_probe(CodeInterpreterSandbox(settings.code_interpreter_id, region=settings.region))
    if kind != "generate":
        return {"error": f"unsupported type {kind}"}
    task_id = str(payload.get("task_id", ""))
    spec = str(payload.get("spec", ""))[:4000]
    if not _UUID.match(task_id) or not spec:
        return {"error": "task_id (uuid) and spec are required"}
    start_background(pipeline_factory(), task_id, spec, payload.get("inject_bug"))
    return {"accepted": True, "task_id": task_id}


@app.entrypoint
async def invoke(payload: dict, context: Any = None) -> dict:
    return await handle(payload or {})


if __name__ == "__main__":
    app.run()
