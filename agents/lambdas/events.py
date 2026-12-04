"""Completion events (SNS): {task_id, session_id, status, artifact_url, metrics}."""
from __future__ import annotations

import json
from typing import Any


def event_of(task: dict) -> dict:
    return {
        "task_id": task["task_id"],
        "session_id": task["session_id"],
        "status": task["status"],
        "artifact_url": task.get("artifact_url"),
        "screenshot_url": task.get("screenshot_url"),
        "metrics": task.get("metrics", {}),
        "error": task.get("error"),
        "backend": (task.get("options") or {}).get("backend", "agentcore"),
    }


def publish(sns: Any, topic_arn: str, task: dict) -> dict:
    ev = event_of(task)
    sns.publish(TopicArn=topic_arn, Message=json.dumps(ev, ensure_ascii=False),
                MessageAttributes={
                    "status": {"DataType": "String", "StringValue": task["status"]},
                    # SNS subscription filter policies route AgentCore vs EKS completions.
                    "backend": {"DataType": "String", "StringValue": ev["backend"]},
                })
    return ev
