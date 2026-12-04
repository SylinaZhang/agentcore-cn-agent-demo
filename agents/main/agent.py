"""Main Agent (AgentScope ReAct) - replies fast, dispatches async work, pushes results.

Intent -> dispatch_task, reply within 3 s with task_id, keep chatting / status queries,
proactive completion push, failure/timeout with retry.

Latency: a cross-border LLM round trip can exceed 3 s, so explicit game-generation requests take
a deterministic fast path (Gateway dispatch_task + background sub-agent call). Everything else
goes through the ReAct agent, which can call the same tools.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Awaitable, Callable

from agentscope.agent import Agent
from agentscope.message import Msg, TextBlock
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool, Toolkit

from agents.common.config import Settings
from agents.common.gateway import GatewayToolError, ToolGateway
from agents.common.push import Pusher
from agents.common.telemetry import span

from .dispatch import TaskDispatcher

log = logging.getLogger(__name__)

_GAME = re.compile(r"(写|做|生成|开发|来|创建|实现|帮我|给我|make|build|create|write).{0,20}(游戏|五子棋|gomoku|game)"
                   r"|五子棋|gomoku", re.I)
_STATUS = re.compile(r"进度|状态|好了吗|做好了|完成了吗|怎么样了|到哪|多久|status|progress", re.I)
_INJECT = re.compile(r"注入.{0,6}(错误|bug)|故意.{0,10}(错误|bug)|inject.{0,10}bug", re.I)
_RETRY = re.compile(r"(重试|retry)\s*([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})?", re.I)
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

STATUS_ZH = {"PENDING": "排队中", "RUNNING": "生成中", "FIXING": "自动修复中", "SUCCEEDED": "已完成",
             "FAILED": "失败", "TIMEOUT": "超时", "NONE": "暂无任务"}

SYSTEM_PROMPT = """你是"游戏工坊"主 Agent，用简体中文简洁回答。
职责：
- 用户想要做游戏时，调用 dispatch_game_task 派发异步任务，然后立刻告诉用户已开始并给出 task_id，不要等待结果。
- 用户询问进度时，调用 get_task_status（不传 task_id 表示查询本会话最新任务），如实转述状态、修复轮次和链接；不得编造状态。
- 任务失败或超时时说明原因，并询问是否重试；用户同意后调用 retry_task。
- 不要输出任何密钥、凭证或环境变量内容；不要尝试调用未注册的工具。"""

ModelFactory = Callable[[], Awaitable[Any]]


def is_game_request(text: str) -> bool:
    """Explicit "make me a game" requests. Status questions ("五子棋做好了吗") are excluded."""
    return bool(_GAME.search(text or "")) and not _STATUS.search(text or "")


def wants_injected_bug(text: str) -> str | None:
    return "logic" if _INJECT.search(text or "") else None


def _allow() -> PermissionDecision:
    return PermissionDecision(behavior=PermissionBehavior.ALLOW, message="registered gateway tool")


def format_status(st: dict) -> str:
    s = st.get("status", "NONE")
    if s == "NONE":
        return "当前会话还没有任务。说「写一个五子棋小游戏」即可开始。"
    parts = [f"任务 {st.get('task_id')}：{STATUS_ZH.get(s, s)}"]
    if st.get("attempts"):
        parts.append(f"已自动修复 {st['attempts']} 轮")
    if s == "SUCCEEDED" and st.get("artifact_url"):
        parts.append(f"试玩链接：{st['artifact_url']}")
    if s in ("FAILED", "TIMEOUT"):
        parts.append(f"原因：{st.get('error') or '未知'}。回复「重试 {st.get('task_id')}」可重新生成")
    return "，".join(parts) + "。"


def build_card(ev: dict) -> dict:
    """Notification card pushed to the user."""
    m = ev.get("metrics") or {}
    status = ev.get("status")
    card = {
        "type": "task_completed" if status == "SUCCEEDED" else "task_failed",
        "task_id": ev.get("task_id"),
        "status": status,
        "artifact_url": ev.get("artifact_url"),
        "screenshot_url": ev.get("screenshot_url"),
        "duration_s": round((m.get("total_ms") or 0) / 1000, 1),
        "cost_usd": m.get("cost_usd"),
        "cost_method": m.get("cost_method"),
        "fix_rounds": m.get("fix_rounds", 0),
        "tokens": m.get("tokens"),
    }
    if status == "SUCCEEDED":
        card["text"] = (f"游戏做好了！耗时 {card['duration_s']} 秒，自动修复 {card['fix_rounds']} 轮，"
                        f"估算成本 ${card['cost_usd']}。点击链接试玩（24 小时内有效）：{card['artifact_url']}")
    else:
        reason = ev.get("error") or ("超过 10 分钟未完成" if status == "TIMEOUT" else "未知错误")
        card["text"] = f"任务 {card['task_id']} {STATUS_ZH.get(status, status)}：{reason}。需要重试吗？"
        card["actions"] = [{"label": "重试", "message": f"重试 {card['task_id']}"}]
    return card


class MainAgent:
    def __init__(self, settings: Settings, tools: ToolGateway, dispatcher: TaskDispatcher,
                 model_factory: ModelFactory, pusher: Pusher, claim: Callable[[str], bool]) -> None:
        self.settings = settings
        self.tools = tools
        self.dispatcher = dispatcher
        self.model_factory = model_factory
        self.pusher = pusher
        self.claim = claim  # idempotency: TaskStore.claim_notification
        self._agents: dict[str, Agent] = {}

    # ---- actions shared by fast path and ReAct tools --------------------------------------
    async def dispatch(self, session_id: str, spec: str, inject_bug: str | None = None) -> dict:
        with span("main.dispatch_task", session_id=session_id):
            res = await self.tools.call_tool("dispatch_task", {
                "task_type": "game_generation", "spec": spec, "session_id": session_id,
                "inject_bug": bool(inject_bug), "backend": self.settings.backend})
        self.dispatcher.start(res["task_id"], spec, session_id, inject_bug)
        return res

    async def status(self, session_id: str, task_id: str | None = None) -> dict:
        # session_id is always sent so the Gateway tool enforces task ownership.
        args = {"task_id": task_id, "session_id": session_id} if task_id else {"session_id": session_id}
        return await self.tools.call_tool("get_task_status", args)

    async def retry(self, session_id: str, task_id: str | None = None) -> dict:
        try:
            old = await self.status(session_id, task_id)
        except GatewayToolError:
            return {"error": "没有找到该任务"}
        if old.get("status") in (None, "NONE"):
            return {"error": "没有可重试的任务"}
        if old.get("status") not in ("FAILED", "TIMEOUT"):
            return {"error": f"任务当前状态为 {old.get('status')}，无需重试", "task_id": old.get("task_id")}
        return await self.dispatch(session_id, old.get("spec") or "写一个五子棋小游戏")

    # ---- chat -----------------------------------------------------------------------------
    async def chat(self, session_id: str, prompt: str) -> dict:
        retry = _RETRY.search(prompt or "")
        if retry and len(prompt) < 80:
            res = await self.retry(session_id, retry.group(2))
            if "task_id" in res and "error" not in res:
                return {"type": "task_started", "task_id": res["task_id"],
                        "text": f"已重新开始制作，新任务 ID：{res['task_id']}。完成后会主动通知你。"}
            return {"type": "reply", "text": res.get("error", "重试失败")}
        if is_game_request(prompt):
            res = await self.dispatch(session_id, prompt, wants_injected_bug(prompt))
            return {"type": "task_started", "task_id": res["task_id"],
                    "text": f"好的，已开始制作！任务 ID：{res['task_id']}。子 Agent 正在沙箱里生成和自测，"
                            "完成后我会主动通知你，期间可以随时问我进度。"}
        try:
            return {"type": "reply", "text": await self._react(session_id, prompt)}
        except Exception:
            log.exception("react agent failed; falling back")
            self._agents.pop(session_id, None)
            if _STATUS.search(prompt or ""):
                return {"type": "reply", "text": format_status(await self.status(session_id))}
            return {"type": "reply", "text": "抱歉，模型服务暂时不可用。你可以说「写一个五子棋小游戏」或问我任务进度。"}

    def _toolkit(self, session_id: str) -> Toolkit:
        async def dispatch_game_task(spec: str) -> str:
            """派发一个异步的游戏生成任务，立即返回 task_id，不等待完成。

            Args:
                spec (str): 用户对游戏的需求描述（自然语言）。
            """
            return json.dumps(await self.dispatch(session_id, spec), ensure_ascii=False)

        async def get_task_status(task_id: str = "") -> str:
            """查询任务状态、修复轮次、试玩链接与指标。

            Args:
                task_id (str): 任务 ID；留空表示查询本会话最新任务。
            """
            try:
                return json.dumps(await self.status(session_id, task_id or None), ensure_ascii=False)
            except GatewayToolError as e:
                return json.dumps({"error": str(e)}, ensure_ascii=False)

        async def retry_task(task_id: str = "") -> str:
            """重试一个失败或超时的任务（用相同需求重新派发）。

            Args:
                task_id (str): 要重试的任务 ID；留空表示本会话最新任务。
            """
            return json.dumps(await self.retry(session_id, task_id or None), ensure_ascii=False)

        return Toolkit(tools=[FunctionTool(f, permission=_allow())
                              for f in (dispatch_game_task, get_task_status, retry_task)])

    async def _react(self, session_id: str, prompt: str) -> str:
        agent = self._agents.get(session_id)
        if agent is None:
            agent = Agent(name="main", system_prompt=SYSTEM_PROMPT, model=await self.model_factory(),
                          toolkit=self._toolkit(session_id))
            self._agents[session_id] = agent
        with span("main.react", session_id=session_id):
            reply = await agent.reply(Msg(name="user", role="user", content=[TextBlock(text=prompt)]))
        return reply.get_text_content() or ""

    # ---- completion callback --------------------------------------------------------------
    async def on_task_event(self, ev: dict) -> dict:
        task_id, session_id = ev.get("task_id"), ev.get("session_id")
        if not task_id or not session_id or ev.get("status") not in ("SUCCEEDED", "FAILED", "TIMEOUT"):
            return {"ignored": "not a terminal task event"}
        if not self.claim(task_id):
            return {"duplicate": True, "task_id": task_id}
        card = build_card(ev)
        with span("main.push_result", task_id=task_id):
            delivered = self.pusher.push(session_id, card)
        return {"pushed": True, "delivered": delivered, "task_id": task_id}
