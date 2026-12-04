"""SNS completion event -> invoke the Main Agent Runtime (task_event) so it pushes the result.

Idempotency lives in the Main Agent (DynamoDB conditional claim), so SNS redelivery is safe.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

from agents.common.runtime_client import RuntimeInvoker

log = logging.getLogger()
log.setLevel(logging.INFO)
_invoker: RuntimeInvoker | None = None


def handle_records(event: dict, invoker: Any) -> list[dict]:
    results = []
    for rec in event.get("Records", []):
        msg = json.loads(rec["Sns"]["Message"])
        payload = {"type": "task_event", "event": msg}
        results.append(invoker.invoke(msg["session_id"], payload))
    return results


def handler(event: dict, context: Any) -> dict:
    global _invoker
    _invoker = _invoker or RuntimeInvoker(os.environ["MAIN_AGENT_RUNTIME_ARN"])
    out = handle_records(event, _invoker)
    log.info(json.dumps({"forwarded": len(out)}))
    return {"forwarded": len(out)}
