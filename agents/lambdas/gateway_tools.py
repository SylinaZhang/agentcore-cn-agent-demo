"""AgentCore Gateway Lambda target: dispatch_task / get_task_status / upload_artifact / notify.

Gateway (inbound AWS_IAM) invokes this Lambda with the tool arguments as ``event`` and the tool
name in ``context.client_context.custom["bedrockAgentCoreToolName"]`` ("<target>___<tool>").
Only the tools listed in TOOL_SCHEMAS exist; anything else is rejected.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
from typing import Any, Callable

import boto3
from botocore.config import Config

from agents.common.config import PRESIGNED_URL_TTL_SECONDS, REGION, assert_region
from agents.common.task_store import (TERMINAL, InvalidTransition, TaskNotFound, TaskStatus,
                                      TaskStore, public_view)
from agents.lambdas.events import publish

log = logging.getLogger()
log.setLevel(logging.INFO)

MAX_ARTIFACT_BYTES = 5 * 1024 * 1024
ALLOWED_FILES = {"index.html": "text/html; charset=utf-8", "screenshot.png": "image/png"}
_UUID = re.compile(r"^[0-9a-f-]{36}$")

TOOL_SCHEMAS: list[dict] = [
    {
        "name": "dispatch_task",
        "description": "Create an async game-generation task (status PENDING) and return its task_id.",
        "inputSchema": {"type": "object", "properties": {
            "task_type": {"type": "string", "description": "Always game_generation"},
            "spec": {"type": "string", "description": "Natural-language game requirements"},
            "session_id": {"type": "string", "description": "Main agent chat session id"},
            "inject_bug": {"type": "boolean", "description": "Demo: inject a bug to exercise self-repair"},
            "backend": {"type": "string", "description": "agentcore (default) or eks; routes the completion event"},
        }, "required": ["task_type", "spec", "session_id"]},
    },
    {
        "name": "get_task_status",
        "description": "Get task status, attempts, links and metrics (by task_id, or the latest task "
                       "of session_id). Marks overdue tasks TIMEOUT.",
        "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"},
                                                         "session_id": {"type": "string"}}},
    },
    {
        "name": "upload_artifact",
        "description": "Upload index.html or screenshot.png for a task to S3; returns a 24h presigned URL.",
        "inputSchema": {"type": "object", "properties": {
            "task_id": {"type": "string"},
            "filename": {"type": "string", "description": "index.html or screenshot.png"},
            "content": {"type": "string"},
            "encoding": {"type": "string", "description": "utf-8 or base64"},
        }, "required": ["task_id", "filename", "content"]},
    },
    {
        "name": "notify",
        "description": "Update task status (RUNNING/FIXING/SUCCEEDED/FAILED), record a fix attempt, "
                       "and publish a completion event on terminal states.",
        "inputSchema": {"type": "object", "properties": {
            "task_id": {"type": "string"},
            "status": {"type": "string"},
            "attempt": {"type": "object", "description": "Fix-round record"},
            "metrics": {"type": "object"},
            "error": {"type": "string"},
        }, "required": ["task_id", "status"]},
    },
]


class ToolError(Exception):
    pass


class GameTools:
    def __init__(self, store: TaskStore, s3: Any, sns: Any, bucket: str, topic_arn: str) -> None:
        self.store, self.s3, self.sns, self.bucket, self.topic = store, s3, sns, bucket, topic_arn

    # ---- helpers -------------------------------------------------------------------------
    def _presign(self, key: str) -> str:
        return self.s3.generate_presigned_url("get_object", Params={"Bucket": self.bucket, "Key": key},
                                              ExpiresIn=PRESIGNED_URL_TTL_SECONDS)

    def _refresh_urls(self, task: dict) -> dict:
        # Presigned URLs signed with role credentials expire with the credentials; re-sign on read.
        if task.get("artifact_key"):
            task["artifact_url"] = self._presign(task["artifact_key"])
        if task.get("screenshot_key"):
            task["screenshot_url"] = self._presign(task["screenshot_key"])
        return task

    def _get(self, task_id: str) -> dict:
        if not isinstance(task_id, str) or not _UUID.match(task_id):
            raise ToolError("invalid task_id")
        try:
            return self.store.get(task_id)
        except TaskNotFound as e:
            raise ToolError(f"task not found: {task_id}") from e

    def _finish(self, task: dict) -> dict:
        task = self._refresh_urls(task)
        if self.topic:
            publish(self.sns, self.topic, task)
        return task

    # ---- tools ---------------------------------------------------------------------------
    def dispatch_task(self, task_type: str, spec: str, session_id: str, inject_bug: bool = False,
                      backend: str = "agentcore") -> dict:
        if task_type != "game_generation":
            raise ToolError("unsupported task_type")
        if not spec or len(spec) > 4000:
            raise ToolError("spec must be 1..4000 chars")
        if not session_id or len(session_id) > 256:
            raise ToolError("invalid session_id")
        if backend not in ("agentcore", "eks"):
            raise ToolError("backend must be agentcore or eks")
        task = self.store.create(session_id=session_id, spec=spec, task_type=task_type,
                                 options={"inject_bug": bool(inject_bug), "backend": backend})
        return {"task_id": task["task_id"], "status": task["status"], "created_at": task["created_at"]}

    def get_task_status(self, task_id: str | None = None, session_id: str | None = None) -> dict:
        if task_id:
            task = self._get(task_id)
            if session_id and task.get("session_id") != session_id:
                # Session isolation: never reveal another session's task (same error as missing).
                raise ToolError(f"task not found: {task_id}")
        elif session_id:
            task = self.store.latest_for_session(session_id)
            if task is None:
                return {"status": "NONE", "message": "no task for this session"}
        else:
            raise ToolError("task_id or session_id is required")
        timed_out = self.store.mark_timeout_if_overdue(task)
        if timed_out:
            task = self._finish(timed_out)
        return public_view(self._refresh_urls(task))

    def upload_artifact(self, task_id: str, filename: str, content: str, encoding: str = "utf-8") -> dict:
        self._get(task_id)
        if filename not in ALLOWED_FILES:
            raise ToolError(f"filename must be one of {sorted(ALLOWED_FILES)}")
        if encoding == "base64":
            data = base64.b64decode(content, validate=True)
        elif encoding == "utf-8":
            data = content.encode("utf-8")
        else:
            raise ToolError("encoding must be utf-8 or base64")
        if len(data) > MAX_ARTIFACT_BYTES:
            raise ToolError("artifact too large")
        key = f"tasks/{task_id}/{filename}"
        self.s3.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=ALLOWED_FILES[filename],
                           ServerSideEncryption="AES256")
        field = "artifact_key" if filename == "index.html" else "screenshot_key"
        self.store.table.update_item(Key={"task_id": task_id}, UpdateExpression="SET #k = :k",
                                     ExpressionAttributeNames={"#k": field},
                                     ExpressionAttributeValues={":k": key})
        return {"key": key, "url": self._presign(key), "expires_in": PRESIGNED_URL_TTL_SECONDS}

    def notify(self, task_id: str, status: str, attempt: dict | None = None, metrics: dict | None = None,
               error: str | None = None) -> dict:
        self._get(task_id)
        try:
            new_status = TaskStatus(status)
        except ValueError as e:
            raise ToolError(f"invalid status {status}") from e
        try:
            if attempt is not None:
                task = self.store.record_attempt(task_id, attempt)
            else:
                fields: dict = {}
                if metrics is not None:
                    fields["metrics"] = metrics
                if error:
                    fields["error"] = error[:2000]
                task = self.store.transition(task_id, new_status, **fields)
        except InvalidTransition as e:
            # Duplicate/late update after a terminal state: idempotent no-op.
            current = self.store.get(task_id)
            return {"task_id": task_id, "status": current["status"], "ignored": str(e)}
        if TaskStatus(task["status"]) in TERMINAL:
            task = self._finish(task)
        return {"task_id": task_id, "status": task["status"],
                "artifact_url": task.get("artifact_url"), "screenshot_url": task.get("screenshot_url")}

    def dispatch(self, tool: str, args: dict) -> dict:
        handlers: dict[str, Callable[..., dict]] = {
            "dispatch_task": self.dispatch_task,
            "get_task_status": self.get_task_status,
            "upload_artifact": self.upload_artifact,
            "notify": self.notify,
        }
        if tool not in handlers:
            raise ToolError(f"unknown tool: {tool}")
        allowed = {p for s in TOOL_SCHEMAS if s["name"] == tool for p in s["inputSchema"]["properties"]}
        clean = {k: v for k, v in (args or {}).items() if k in allowed}
        try:
            return handlers[tool](**clean)
        except TypeError as e:
            raise ToolError(f"bad arguments for {tool}: {e}") from e


def tool_name_from_context(context: Any) -> str:
    custom = getattr(getattr(context, "client_context", None), "custom", None) or {}
    full = custom.get("bedrockAgentCoreToolName", "")
    return full.split("___", 1)[-1]


_tools: GameTools | None = None


def _build() -> GameTools:
    region = assert_region(os.getenv("AWS_REGION", REGION))
    s3 = boto3.client("s3", region_name=region, config=Config(signature_version="s3v4"))
    return GameTools(TaskStore(os.environ["TASKS_TABLE"], region=region), s3,
                     boto3.client("sns", region_name=region), os.environ["ARTIFACT_BUCKET"],
                     os.getenv("EVENTS_TOPIC_ARN", ""))


def handler(event: dict, context: Any) -> dict:
    global _tools
    _tools = _tools or _build()
    tool = tool_name_from_context(context)
    log.info(json.dumps({"tool": tool, "arg_keys": sorted((event or {}).keys())}))
    try:
        return _tools.dispatch(tool, event or {})
    except ToolError as e:
        return {"error": str(e)}
