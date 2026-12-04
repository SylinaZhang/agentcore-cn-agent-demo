"""EKS control group: hand tasks to the sub-agent worker Deployment through SQS."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

import boto3

from agents.common.config import REGION
from agents.common.gateway import ToolGateway

log = logging.getLogger(__name__)


class SqsDispatcher:
    def __init__(self, queue_url: str, tools: ToolGateway, sqs: Any = None) -> None:
        if not queue_url.startswith(f"https://sqs.{REGION}.amazonaws.com.cn/"):
            raise ValueError(f"queue must be an SQS queue in {REGION}")
        self.queue_url = queue_url
        self.tools = tools
        self.sqs = sqs or boto3.client("sqs", region_name=REGION)
        self._tasks: set[asyncio.Task] = set()

    @classmethod
    def from_env(cls, tools: ToolGateway) -> "SqsDispatcher":
        return cls(os.environ["TASK_QUEUE_URL"], tools)

    def start(self, task_id: str, spec: str, session_id: str, inject_bug: object = None) -> None:
        t = asyncio.create_task(self._send(task_id, spec, session_id, inject_bug))
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _send(self, task_id: str, spec: str, session_id: str, inject_bug: object) -> None:
        body = json.dumps({"type": "generate", "task_id": task_id, "spec": spec, "session_id": session_id,
                           "inject_bug": inject_bug}, ensure_ascii=False)
        try:
            await asyncio.to_thread(self.sqs.send_message, QueueUrl=self.queue_url, MessageBody=body)
        except Exception as e:
            log.exception("enqueue failed for %s", task_id)
            await self.tools.call_tool("notify", {"task_id": task_id, "status": "FAILED",
                                                  "error": f"enqueue failed: {type(e).__name__}"})

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
