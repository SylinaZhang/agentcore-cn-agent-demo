"""DynamoDB-backed async task state (table ``agent_tasks``, PK ``task_id``).

AgentCore Memory is not available in China regions; all async state lives here.
"""
from __future__ import annotations

import json
import time
import uuid
from decimal import Decimal
from enum import StrEnum
from typing import Any

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from .config import REGION, TASK_TIMEOUT_SECONDS


class TaskStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    FIXING = "FIXING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    TIMEOUT = "TIMEOUT"


TERMINAL = {TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.TIMEOUT}

# Allowed transitions. Terminal states are final (protects against late/duplicate writes).
_ALLOWED: dict[TaskStatus, set[TaskStatus]] = {
    TaskStatus.PENDING: {TaskStatus.RUNNING, TaskStatus.FAILED, TaskStatus.TIMEOUT},
    # RUNNING is entered exactly once (PENDING -> RUNNING), which doubles as the sub agent's
    # "claim" so a duplicate invocation for the same task does not run the pipeline twice.
    TaskStatus.RUNNING: {TaskStatus.FIXING, TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.TIMEOUT},
    TaskStatus.FIXING: {TaskStatus.FIXING, TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.TIMEOUT},
}


class InvalidTransition(Exception):
    pass


class TaskNotFound(Exception):
    pass


def _now() -> int:
    return int(time.time())


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _to_ddb(value: Any) -> Any:
    """Convert floats to Decimal for DynamoDB."""
    return json.loads(json.dumps(value), parse_float=Decimal)


def _from_ddb(value: Any) -> Any:
    if isinstance(value, list):
        return [_from_ddb(v) for v in value]
    if isinstance(value, dict):
        return {k: _from_ddb(v) for k, v in value.items()}
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return value


class TaskStore:
    def __init__(self, table_name: str, region: str = REGION, resource: Any = None) -> None:
        ddb = resource or boto3.resource("dynamodb", region_name=region)
        self.table = ddb.Table(table_name)

    # ---- create / read -------------------------------------------------------------------
    def create(self, session_id: str, spec: str, task_type: str = "game_generation",
               options: dict | None = None, task_id: str | None = None) -> dict:
        now = _now()
        item = {
            "task_id": task_id or str(uuid.uuid4()),
            "session_id": session_id,
            "task_type": task_type,
            "spec": spec,
            "status": TaskStatus.PENDING.value,
            "attempts": 0,
            "attempt_log": [],
            "metrics": {},
            "options": options or {},
            "created_at": now,
            "created_ms": _now_ms(),  # GSI sort key: ms precision so "latest task" is unambiguous
            "updated_at": now,
        }
        self.table.put_item(Item=_to_ddb(item), ConditionExpression="attribute_not_exists(task_id)")
        return item

    def get(self, task_id: str) -> dict:
        resp = self.table.get_item(Key={"task_id": task_id}, ConsistentRead=True)
        if "Item" not in resp:
            raise TaskNotFound(task_id)
        return _from_ddb(resp["Item"])

    def latest_for_session(self, session_id: str) -> dict | None:
        """Most recent task of a chat session (GSI ``session_id-created_ms-index``)."""
        resp = self.table.query(IndexName="session_id-created_ms-index",
                                KeyConditionExpression=Key("session_id").eq(session_id),
                                ScanIndexForward=False, Limit=1)
        items = resp.get("Items", [])
        return _from_ddb(items[0]) if items else None

    # ---- transitions ---------------------------------------------------------------------
    def transition(self, task_id: str, new_status: TaskStatus | str, **fields: Any) -> dict:
        """Conditionally move a task to ``new_status`` and set extra fields.

        The update only succeeds if the current status allows the transition, so duplicate or
        out-of-order writes (e.g. a late FIXING after SUCCEEDED) are rejected.
        """
        new_status = TaskStatus(new_status)
        allowed_from = [s.value for s, targets in _ALLOWED.items() if new_status in targets]
        if not allowed_from:
            raise InvalidTransition(f"no state can move to {new_status}")
        names = {"#s": "status", "#u": "updated_at"}
        values: dict[str, Any] = {":s": new_status.value, ":u": _now()}
        sets = ["#s = :s", "#u = :u"]
        for i, (k, v) in enumerate(fields.items()):
            names[f"#f{i}"] = k
            values[f":f{i}"] = _to_ddb(v)
            sets.append(f"#f{i} = :f{i}")
        conds = []
        for i, s in enumerate(allowed_from):
            values[f":from{i}"] = s
            conds.append(f":from{i}")
        try:
            resp = self.table.update_item(
                Key={"task_id": task_id},
                UpdateExpression="SET " + ", ".join(sets),
                ConditionExpression=f"attribute_exists(task_id) AND #s IN ({', '.join(conds)})",
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
                ReturnValues="ALL_NEW",
            )
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise InvalidTransition(f"{task_id}: cannot move to {new_status}") from e
            raise
        return _from_ddb(resp["Attributes"])

    def record_attempt(self, task_id: str, attempt: dict) -> dict:
        """Append one fix-round record and bump ``attempts``; status -> FIXING."""
        try:
            resp = self._append_attempt(task_id, attempt)
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise InvalidTransition(f"{task_id}: cannot record attempt") from e
            raise
        return _from_ddb(resp["Attributes"])

    def _append_attempt(self, task_id: str, attempt: dict) -> dict:
        return self.table.update_item(
            Key={"task_id": task_id},
            UpdateExpression=(
                "SET attempt_log = list_append(if_not_exists(attempt_log, :empty), :a), "
                "attempts = if_not_exists(attempts, :zero) + :one, #s = :fixing, updated_at = :u"
            ),
            ConditionExpression="attribute_exists(task_id) AND #s IN (:running, :fixing)",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":a": [_to_ddb(attempt)], ":empty": [], ":zero": 0, ":one": 1,
                ":fixing": TaskStatus.FIXING.value, ":running": TaskStatus.RUNNING.value, ":u": _now(),
            },
            ReturnValues="ALL_NEW",
        )

    # ---- idempotent notification ---------------------------------------------------------
    def claim_notification(self, task_id: str) -> bool:
        """Atomically mark a terminal task as notified. Returns False if already claimed.

        Duplicate SNS deliveries / callback retries must not push twice.
        """
        try:
            self.table.update_item(
                Key={"task_id": task_id},
                UpdateExpression="SET notified_at = :n",
                ConditionExpression="attribute_exists(task_id) AND attribute_not_exists(notified_at)",
                ExpressionAttributeValues={":n": _now()},
            )
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise

    # ---- timeout -------------------------------------------------------------------------
    @staticmethod
    def is_overdue(task: dict, now: int | None = None, timeout_s: int = TASK_TIMEOUT_SECONDS) -> bool:
        status = TaskStatus(task["status"])
        return status not in TERMINAL and (now or _now()) - int(task["created_at"]) > timeout_s

    def mark_timeout_if_overdue(self, task: dict, now: int | None = None) -> dict | None:
        if not self.is_overdue(task, now):
            return None
        try:
            return self.transition(task["task_id"], TaskStatus.TIMEOUT,
                                   error="task did not finish within 10 minutes")
        except InvalidTransition:
            return None

    def scan_active(self) -> list[dict]:
        """Non-terminal tasks (PoC scale: scan with filter)."""
        items: list[dict] = []
        kwargs: dict[str, Any] = {
            "FilterExpression": "#s IN (:p, :r, :f)",
            "ExpressionAttributeNames": {"#s": "status"},
            "ExpressionAttributeValues": {":p": "PENDING", ":r": "RUNNING", ":f": "FIXING"},
        }
        while True:
            resp = self.table.scan(**kwargs)
            items.extend(_from_ddb(i) for i in resp.get("Items", []))
            if "LastEvaluatedKey" not in resp:
                return items
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def public_view(task: dict) -> dict:
    """Fields safe to return to the LLM / user (no internal options / S3 keys)."""
    keys = ("task_id", "session_id", "spec", "status", "attempts", "artifact_url", "screenshot_url",
            "metrics", "error", "created_at", "updated_at", "attempt_log")
    return {k: task[k] for k in keys if k in task}
