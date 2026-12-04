"""Push messages to a chat session's WebSocket connections (API Gateway Management API)."""
from __future__ import annotations

import json
import logging
from typing import Any, Protocol

import boto3
from boto3.dynamodb.conditions import Key

from .config import REGION

log = logging.getLogger(__name__)


class Pusher(Protocol):
    def push(self, session_id: str, message: dict) -> int: ...


class ConnectionRegistry:
    """Table ``ws_connections``: PK connection_id, GSI ``session_id-index``."""

    def __init__(self, table_name: str, region: str = REGION, resource: Any = None) -> None:
        self.table = (resource or boto3.resource("dynamodb", region_name=region)).Table(table_name)

    def add(self, connection_id: str, session_id: str, ttl: int) -> None:
        self.table.put_item(Item={"connection_id": connection_id, "session_id": session_id, "ttl": ttl})

    def remove(self, connection_id: str) -> None:
        self.table.delete_item(Key={"connection_id": connection_id})

    def session_of(self, connection_id: str) -> str | None:
        item = self.table.get_item(Key={"connection_id": connection_id}).get("Item")
        return item["session_id"] if item else None

    def connections_for(self, session_id: str) -> list[str]:
        resp = self.table.query(IndexName="session_id-index",
                                KeyConditionExpression=Key("session_id").eq(session_id))
        return [i["connection_id"] for i in resp.get("Items", [])]


class WebSocketPusher:
    def __init__(self, registry: ConnectionRegistry, endpoint_url: str, region: str = REGION,
                 client: Any = None) -> None:
        if not endpoint_url.startswith("https://"):
            raise ValueError("management endpoint must be https")
        self.registry = registry
        self.client = client or boto3.client("apigatewaymanagementapi", endpoint_url=endpoint_url,
                                             region_name=region)

    def push(self, session_id: str, message: dict) -> int:
        data = json.dumps(message, ensure_ascii=False).encode()
        sent = 0
        for cid in self.registry.connections_for(session_id):
            try:
                self.client.post_to_connection(ConnectionId=cid, Data=data)
                sent += 1
            except self.client.exceptions.GoneException:
                self.registry.remove(cid)
            except Exception:  # keep pushing to other connections
                log.exception("push to %s failed", cid)
        return sent


class NullPusher:
    """Used where no WebSocket is wired (e.g. EKS demo); records messages for inspection."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict]] = []

    def push(self, session_id: str, message: dict) -> int:
        self.sent.append((session_id, message))
        log.info("push(session=%s): %s", session_id, message.get("type"))
        return 0
