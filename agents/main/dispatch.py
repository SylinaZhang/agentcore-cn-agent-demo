"""Fire-and-forget hand-off of a task to the Sub Agent.

AgentCore: invoke the Sub Agent Runtime (SigV4) in the background, one runtime session (microVM)
per task. EKS: send to SQS (agents/eks/dispatch.py). The caller never waits for the result.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Protocol

from agents.common.gateway import ToolGateway

log = logging.getLogger(__name__)


class TaskDispatcher(Protocol):
    def start(self, task_id: str, spec: str, session_id: str, inject_bug: object = None) -> None: ...


class RuntimeDispatcher:
    def __init__(self, invoker: Any, tools: ToolGateway,
                 track: Callable[[str, dict], int] | None = None,
                 untrack: Callable[[int], Any] | None = None) -> None:
        self.invoker = invoker
        self.tools = tools
        self._track = track
        self._untrack = untrack
        self._tasks: set[asyncio.Task] = set()

    def start(self, task_id: str, spec: str, session_id: str, inject_bug: object = None) -> None:
        t = asyncio.create_task(self._invoke(task_id, spec, session_id, inject_bug))
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _invoke(self, task_id: str, spec: str, session_id: str, inject_bug: object) -> None:
        job = self._track("dispatch_sub_agent", {"task_id": task_id}) if self._track else None
        payload = {"type": "generate", "task_id": task_id, "spec": spec, "inject_bug": inject_bug}
        try:
            resp = await asyncio.to_thread(self.invoker.invoke, task_id, payload, "gomoku-task", session_id)
            if not resp.get("accepted"):
                raise RuntimeError(f"sub agent refused task: {resp}")
        except Exception as e:
            log.exception("sub agent invocation failed for %s", task_id)
            try:
                await self.tools.call_tool("notify", {"task_id": task_id, "status": "FAILED",
                                                      "error": f"子 Agent 调用失败: {type(e).__name__}"})
            except Exception:
                log.exception("could not mark %s FAILED", task_id)
        finally:
            if job is not None and self._untrack:
                self._untrack(job)

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
