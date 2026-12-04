"""EKS control group: consume completion events (SNS -> SQS, filter backend=eks) and notify.

Uses the same MainAgent.on_task_event (idempotent claim + push). In the EKS demo the chat is
reached through `kubectl port-forward`, so pushes go to a NullPusher log unless a WebSocket
management endpoint is configured.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

import boto3

from agents.common.config import REGION
from agents.common.telemetry import setup_logging

log = logging.getLogger(__name__)


async def consume(agent: Any, sqs: Any, queue_url: str, once: bool = False) -> int:
    handled = 0
    while True:
        resp = await asyncio.to_thread(sqs.receive_message, QueueUrl=queue_url, MaxNumberOfMessages=10,
                                       WaitTimeSeconds=0 if once else 20)
        for m in resp.get("Messages", []):
            body = json.loads(m["Body"])
            ev = json.loads(body["Message"]) if "Message" in body and "TopicArn" in body else body
            await agent.on_task_event(ev)
            await asyncio.to_thread(sqs.delete_message, QueueUrl=queue_url, ReceiptHandle=m["ReceiptHandle"])
            handled += 1
        if once:
            return handled


if __name__ == "__main__":
    setup_logging()
    from agents.main.app import build_agent
    asyncio.run(consume(build_agent(), boto3.client("sqs", region_name=REGION), os.environ["EVENTS_QUEUE_URL"]))
