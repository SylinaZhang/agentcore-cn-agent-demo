"""EventBridge (rate 1 minute): mark tasks older than 10 minutes TIMEOUT and publish events."""
from __future__ import annotations

import os
from typing import Any

import boto3

from agents.common.config import REGION
from agents.common.task_store import TaskStore
from agents.lambdas.events import publish


def sweep(store: TaskStore, sns: Any, topic_arn: str, now: int | None = None) -> list[str]:
    timed_out = []
    for task in store.scan_active():
        updated = store.mark_timeout_if_overdue(task, now=now)
        if updated:
            publish(sns, topic_arn, updated)
            timed_out.append(updated["task_id"])
    return timed_out


def handler(event: dict, context: Any) -> dict:
    store = TaskStore(os.environ["TASKS_TABLE"], region=REGION)
    ids = sweep(store, boto3.client("sns", region_name=REGION), os.environ["EVENTS_TOPIC_ARN"])
    return {"timed_out": ids}
