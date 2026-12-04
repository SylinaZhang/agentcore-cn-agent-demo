"""AgentCore Gateway MCP client with AWS SigV4 (inbound auth AWS_IAM).

Agents only see the tools registered on the Gateway; downstream addresses and credentials live
in the Gateway/Lambda, never in agent code. Signing uses the Runtime execution role's temporary
credentials from the default boto3 chain (no AKSK).
"""
from __future__ import annotations

import itertools
import json
from typing import Any, Protocol

import boto3
import httpx
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

from .config import REGION

SIGNING_SERVICE = "bedrock-agentcore"
TOOL_TARGET = "game-tools"  # Gateway target name; tools are exposed as "<target>___<tool>"
MCP_PROTOCOL_VERSION = "2025-06-18"


class ToolGateway(Protocol):
    async def call_tool(self, name: str, arguments: dict) -> dict: ...


class GatewayToolError(RuntimeError):
    pass


def _parse_mcp_body(resp: httpx.Response) -> dict:
    ctype = resp.headers.get("content-type", "")
    if "text/event-stream" in ctype:
        last: dict | None = None
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload:
                    last = json.loads(payload)
        if last is None:
            raise GatewayToolError("empty SSE response from gateway")
        return last
    return resp.json()


class SigV4McpGateway:
    def __init__(self, gateway_url: str, region: str = REGION, target: str = TOOL_TARGET,
                 session: Any = None, http: httpx.AsyncClient | None = None,
                 timeout: float = 60.0) -> None:
        if not gateway_url.startswith("https://"):
            raise ValueError("gateway_url must be https")
        self.url = gateway_url
        self.region = region
        self.target = target
        self._session = session or boto3.Session(region_name=region)
        self._http = http or httpx.AsyncClient(timeout=timeout)
        self._ids = itertools.count(1)
        self._mcp_session: str | None = None
        self._initialized = False

    def _signed_headers(self, body: bytes) -> dict[str, str]:
        creds = self._session.get_credentials()
        if creds is None:
            raise GatewayToolError("no AWS credentials (expected Runtime execution role)")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
        }
        if self._mcp_session:
            headers["Mcp-Session-Id"] = self._mcp_session
        req = AWSRequest(method="POST", url=self.url, data=body, headers=headers)
        SigV4Auth(creds.get_frozen_credentials(), SIGNING_SERVICE, self.region).add_auth(req)
        return dict(req.headers.items())

    async def _rpc(self, method: str, params: dict | None = None) -> dict:
        msg = {"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params or {}}
        body = json.dumps(msg).encode()
        resp = await self._http.post(self.url, content=body, headers=self._signed_headers(body))
        if resp.status_code in (401, 403):
            raise GatewayToolError(f"gateway rejected request: HTTP {resp.status_code}")
        resp.raise_for_status()
        sid = resp.headers.get("mcp-session-id")
        if sid:
            self._mcp_session = sid
        data = _parse_mcp_body(resp)
        if "error" in data:
            raise GatewayToolError(f"gateway error: {data['error']}")
        return data.get("result", {})

    async def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        await self._rpc("initialize", {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "gomoku-agent", "version": "0.1.0"},
        })
        self._initialized = True

    def qualified(self, name: str) -> str:
        return name if "___" in name else f"{self.target}___{name}"

    async def list_tools(self) -> list[str]:
        await self._ensure_initialized()
        result = await self._rpc("tools/list")
        return [t["name"] for t in result.get("tools", [])]

    async def call_tool(self, name: str, arguments: dict) -> dict:
        await self._ensure_initialized()
        result = await self._rpc("tools/call", {"name": self.qualified(name), "arguments": arguments})
        text = "".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
        if result.get("isError"):
            raise GatewayToolError(f"tool {name} failed: {text[:500]}")
        if "structuredContent" in result and isinstance(result["structuredContent"], dict):
            return result["structuredContent"]
        try:
            parsed = json.loads(text) if text else {}
        except json.JSONDecodeError:
            return {"text": text}
        # Lambda targets may wrap the payload as {"statusCode":..,"body":"..."}
        if isinstance(parsed, dict) and "body" in parsed and isinstance(parsed["body"], str):
            try:
                return json.loads(parsed["body"])
            except json.JSONDecodeError:
                return {"text": parsed["body"]}
        if isinstance(parsed, dict) and set(parsed) == {"error"}:
            raise GatewayToolError(f"tool {name} rejected: {str(parsed['error'])[:500]}")
        return parsed if isinstance(parsed, dict) else {"result": parsed}

    async def aclose(self) -> None:
        await self._http.aclose()
