"""Invoke an AgentCore Runtime with SigV4 (inbound auth AWS_IAM) using role credentials."""
from __future__ import annotations

import json
from typing import Any

import boto3
from botocore.config import Config

from .config import REGION
from .runtime_ids import runtime_session_id, runtime_user_id


def _trace_headers() -> dict:
    """W3C trace context of the current span, so the callee's spans join this trace."""
    try:
        from opentelemetry.propagate import inject
    except Exception:  # pragma: no cover
        return {}
    carrier: dict = {}
    inject(carrier)
    out = {}
    if carrier.get("traceparent"):
        out["traceParent"] = carrier["traceparent"]
    if carrier.get("tracestate"):
        out["traceState"] = carrier["tracestate"]
    if carrier.get("baggage"):
        out["baggage"] = carrier["baggage"]
    return out


class RuntimeInvoker:
    def __init__(self, runtime_arn: str, region: str = REGION, client: Any = None,
                 read_timeout: int = 300) -> None:
        if not runtime_arn.startswith("arn:aws-cn:bedrock-agentcore:cn-northwest-1:"):
            raise ValueError("runtime ARN must be in aws-cn / cn-northwest-1")
        self.arn = runtime_arn
        self.client = client or boto3.client(
            "bedrock-agentcore", region_name=region,
            config=Config(read_timeout=read_timeout, connect_timeout=20,
                          retries={"max_attempts": 4, "mode": "adaptive"}))

    def invoke(self, session_id: str, payload: dict, session_prefix: str = "gomoku",
               user_id: str | None = None) -> dict:
        """``session_id`` selects the runtime session (microVM); ``user_id`` (defaults to the
        session) is the runtimeUserId used to mint the workload access token."""
        resp = self.client.invoke_agent_runtime(
            agentRuntimeArn=self.arn,
            runtimeSessionId=runtime_session_id(session_id, session_prefix),
            runtimeUserId=runtime_user_id(user_id or session_id),
            contentType="application/json",
            accept="application/json",
            payload=json.dumps(payload, ensure_ascii=False).encode(),
            **_trace_headers(),
        )
        return parse_runtime_response(resp)


def parse_runtime_response(resp: dict) -> dict:
    body = resp.get("response")
    raw = body.read() if hasattr(body, "read") else (body or b"")
    text = raw.decode() if isinstance(raw, (bytes, bytearray)) else str(raw)
    if "text/event-stream" in (resp.get("contentType") or ""):
        chunks = [ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:")]
        text = chunks[-1] if chunks else "{}"
    try:
        data = json.loads(text) if text else {}
    except json.JSONDecodeError:
        return {"text": text}
    if isinstance(data, str):
        try:
            return json.loads(data)
        except json.JSONDecodeError:
            return {"text": data}
    return data
