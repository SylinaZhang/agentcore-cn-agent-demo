"""EKS control group: sub-agent worker Deployment consuming the SQS task queue.

Same GamePipeline as the AgentCore Sub Agent; differences are the sandbox (K8s Job + gVisor),
the queue (SQS instead of async Runtime invocation) and no managed browser.
Credentials: IRSA (temporary role credentials) - no access keys; the LLM key still comes from
AgentCore Identity via a workload identity (WORKLOAD_IDENTITY_NAME).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

import boto3

from agents.common.config import REGION, load_settings
from agents.common.credentials import IdentityApiKeyProvider
from agents.common.gateway import SigV4McpGateway
from agents.common.llm import build_chat_model
from agents.common.telemetry import setup_logging
from agents.sub.pipeline import GamePipeline

from .sandbox_k8s import K8sJobSandbox

log = logging.getLogger(__name__)


async def handle_message(pipeline: Any, body: str) -> dict:
    msg = json.loads(body)
    if msg.get("type") != "generate":
        return {"ignored": True}
    return await pipeline.run(msg["task_id"], msg["spec"], msg.get("inject_bug"))


async def poll_forever(pipeline: Any, sqs: Any, queue_url: str, concurrency: int = 4) -> None:
    sem = asyncio.Semaphore(concurrency)

    async def one(m: dict) -> None:
        async with sem:
            try:
                await handle_message(pipeline, m["Body"])
            finally:
                # The pipeline records FAILED itself; always delete to avoid poison loops (DLQ for crashes).
                await asyncio.to_thread(sqs.delete_message, QueueUrl=queue_url, ReceiptHandle=m["ReceiptHandle"])

    while True:
        resp = await asyncio.to_thread(sqs.receive_message, QueueUrl=queue_url, MaxNumberOfMessages=concurrency,
                                       WaitTimeSeconds=20, VisibilityTimeout=900)
        msgs = resp.get("Messages", [])
        if msgs:
            await asyncio.gather(*(one(m) for m in msgs))


def build() -> tuple[GamePipeline, Any, str]:
    s = load_settings()
    keys = IdentityApiKeyProvider(region=s.region)
    pipeline = GamePipeline(
        settings=s, tools=SigV4McpGateway(s.gateway_url, region=s.region),
        sandbox_factory=lambda: K8sJobSandbox(os.environ["SANDBOX_IMAGE"]),
        model_factory=lambda: build_chat_model(s, keys), browser=None)
    return pipeline, boto3.client("sqs", region_name=REGION), os.environ["TASK_QUEUE_URL"]


if __name__ == "__main__":
    setup_logging()
    p, sqs, q = build()
    asyncio.run(poll_forever(p, sqs, q))
