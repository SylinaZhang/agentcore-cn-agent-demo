import asyncio
import json
import shutil
import time
from pathlib import Path

import pytest
from agentscope.message import TextBlock, ToolCallBlock
from agentscope.model import ChatResponse

from agents.common.config import load_settings
from agents.common.llm import LlmResult
from agents.lambdas.gateway_tools import GameTools
from agents.main import app as main_app
from agents.main.agent import MainAgent, build_card, format_status, is_game_request, wants_injected_bug
from agents.main.dispatch import RuntimeDispatcher
from agents.main.security import env_audit, unregistered_tool_probe
from agents.sub.pipeline import GamePipeline
from agents.sub.sandbox import LocalProcessSandbox
from tests.unit.conftest import drain_events
from tests.unit.fakes import InProcessGateway, RecordingPusher, ScriptedChatModel

GOOD = (Path(__file__).parent.parent / "fixtures" / "gomoku_ok.html").read_text(encoding="utf-8")
SID = "sess-0123456789"


@pytest.mark.parametrize("text,expected", [
    ("写一个五子棋小游戏", True), ("帮我做个贪吃蛇游戏", True), ("make a gomoku game", True),
    ("五子棋", True), ("进度怎么样", False), ("五子棋做好了吗", False), ("你好", False),
])
def test_intent(text, expected):
    assert is_game_request(text) is expected


def test_inject_intent():
    assert wants_injected_bug("写一个五子棋小游戏，故意注入一个错误") == "logic"
    assert wants_injected_bug("写一个五子棋小游戏") is None


class SlowInvoker:
    """Sub Agent invocation that takes 5 s (cold start); the user must not wait for it."""

    def __init__(self, delay=5.0, reply=None):
        self.delay, self.calls = delay, []
        self.reply = reply or {"accepted": True}

    def invoke(self, session_id, payload, prefix="gomoku", user_id=None):
        self.calls.append((session_id, payload, prefix, user_id))
        time.sleep(self.delay)
        return self.reply


@pytest.fixture
def env(aws):
    tools = InProcessGateway(GameTools(aws["store"], aws["s3"], aws["sns"], "test-artifacts", aws["topic"]))
    pusher = RecordingPusher()
    return aws, tools, pusher


def make_agent(aws, tools, pusher, invoker=None, model_factory=None):
    dispatcher = RuntimeDispatcher(invoker or SlowInvoker(0.0), tools)

    async def no_model():
        raise AssertionError("LLM must not be used on the fast path")

    agent = MainAgent(load_settings(), tools, dispatcher, model_factory or no_model, pusher,
                      claim=aws["store"].claim_notification)
    return agent, dispatcher


async def test_reply_within_3_seconds_without_waiting_for_sub_agent(env):
    aws, tools, pusher = env
    invoker = SlowInvoker(delay=5.0)
    agent, dispatcher = make_agent(aws, tools, pusher, invoker)
    t0 = time.perf_counter()
    out = await agent.chat(SID, "写一个五子棋小游戏")
    elapsed = time.perf_counter() - t0
    assert elapsed < 3.0, elapsed
    assert out["type"] == "task_started" and out["task_id"] in out["text"]
    assert aws["store"].get(out["task_id"])["status"] == "PENDING"
    await asyncio.sleep(0.05)
    task_session, payload, prefix, user_id = invoker.calls[0]
    assert task_session == out["task_id"] and prefix == "gomoku-task" and user_id == SID
    assert payload == {"type": "generate", "task_id": out["task_id"], "spec": "写一个五子棋小游戏", "inject_bug": None}
    for t in list(dispatcher._tasks):
        t.cancel()


async def test_sub_agent_invocation_failure_marks_task_failed(env):
    aws, tools, pusher = env
    agent, dispatcher = make_agent(aws, tools, pusher, SlowInvoker(0.0, reply={"error": "boom"}))
    out = await agent.chat(SID, "写一个五子棋小游戏")
    await dispatcher.drain()
    task = aws["store"].get(out["task_id"])
    assert task["status"] == "FAILED" and "子 Agent" in task["error"]
    assert drain_events(aws)[0]["status"] == "FAILED"


async def test_task_event_pushes_once(env):
    aws, tools, pusher = env
    agent, _ = make_agent(aws, tools, pusher)
    t = aws["store"].create(SID, "x")
    ev = {"task_id": t["task_id"], "session_id": SID, "status": "SUCCEEDED", "artifact_url": "https://u",
          "screenshot_url": "https://s", "metrics": {"total_ms": 61234, "cost_usd": 0.05, "fix_rounds": 1}}
    first = await agent.on_task_event(ev)
    second = await agent.on_task_event(ev)
    assert first["pushed"] and second == {"duplicate": True, "task_id": t["task_id"]}
    assert len(pusher.sent) == 1
    card = pusher.sent[0][1]
    assert card["type"] == "task_completed" and card["artifact_url"] == "https://u"
    assert card["screenshot_url"] == "https://s" and card["duration_s"] == 61.2 and card["cost_usd"] == 0.05


async def test_non_terminal_event_ignored(env):
    aws, tools, pusher = env
    agent, _ = make_agent(aws, tools, pusher)
    assert "ignored" in await agent.on_task_event({"task_id": "x", "session_id": SID, "status": "RUNNING"})
    assert pusher.sent == []


def test_failure_card_offers_retry():
    c = build_card({"task_id": "t1", "status": "TIMEOUT", "metrics": {}})
    assert c["type"] == "task_failed" and "10 分钟" in c["text"] and c["actions"][0]["message"] == "重试 t1"


async def test_retry_flow(env):
    aws, tools, pusher = env
    agent, dispatcher = make_agent(aws, tools, pusher)
    t = aws["store"].create(SID, "写一个五子棋小游戏，带人机模式")
    aws["store"].transition(t["task_id"], "TIMEOUT")
    out = await agent.chat(SID, f"重试 {t['task_id']}")
    assert out["type"] == "task_started" and out["task_id"] != t["task_id"]
    assert aws["store"].get(out["task_id"])["spec"] == "写一个五子棋小游戏，带人机模式"
    # retrying a running task is refused
    out2 = await agent.chat(SID, "重试")
    assert out2["type"] == "reply" and "无需重试" in out2["text"]
    await dispatcher.drain()


async def test_status_question_uses_react_tool(env):
    aws, tools, pusher = env
    t = aws["store"].create(SID, "x")
    aws["store"].transition(t["task_id"], "RUNNING")
    model = ScriptedChatModel([
        ChatResponse(content=[ToolCallBlock(id="c1", name="get_task_status", input=json.dumps({}))], is_last=True),
        ChatResponse(content=[TextBlock(text="任务正在生成中。")], is_last=True),
    ])

    async def mf():
        return model

    agent, _ = make_agent(aws, tools, pusher, model_factory=mf)
    out = await agent.chat(SID, "进度怎么样")
    assert out == {"type": "reply", "text": "任务正在生成中。"}
    assert ("get_task_status", {"session_id": SID}) in tools.calls
    assert set(model.seen_tools[0]) >= {"dispatch_game_task", "get_task_status", "retry_task"}
    assert not any(n == "dispatch_task" for n, _ in tools.calls)


async def test_llm_outage_falls_back_to_deterministic_status(env):
    aws, tools, pusher = env
    t = aws["store"].create(SID, "x")

    async def broken():
        raise ConnectionError("proxy unreachable")

    agent, _ = make_agent(aws, tools, pusher, model_factory=broken)
    out = await agent.chat(SID, "进度怎么样")
    assert t["task_id"] in out["text"] and "排队中" in out["text"]


def test_format_status_variants():
    assert "还没有任务" in format_status({"status": "NONE"})
    assert "试玩链接" in format_status({"status": "SUCCEEDED", "task_id": "t", "artifact_url": "https://u"})
    assert "重试 t" in format_status({"status": "FAILED", "task_id": "t", "error": "boom"})


# ---------- end-to-end in process: main -> gateway tools -> sub pipeline -> SNS -> callback -> push ----------
@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
async def test_end_to_end_with_injected_bug(env):
    aws, tools, pusher = env
    settings = load_settings()
    outputs = [f"```html\n{GOOD}\n```", f"```html\n{GOOD}\n```"]

    async def llm(model, system, user):
        return LlmResult(outputs.pop(0), 1200, 3400)

    async def mf():
        return object()

    pipeline = GamePipeline(settings, tools, LocalProcessSandbox, mf, browser=None, completer=llm)

    class PipelineInvoker:
        def __init__(self):
            self.runs = []

        def invoke(self, session_id, payload, prefix="gomoku", user_id=None):
            self.runs.append(payload)
            return {"accepted": True}

    inv = PipelineInvoker()
    agent, dispatcher = make_agent(aws, tools, pusher, inv)
    started = await agent.chat(SID, "写一个五子棋小游戏，并故意注入一个错误")
    await dispatcher.drain()
    payload = inv.runs[0]
    assert payload["inject_bug"] == "logic"
    result = await pipeline.run(payload["task_id"], payload["spec"], payload["inject_bug"])
    assert result["status"] == "SUCCEEDED"

    task = aws["store"].get(started["task_id"])
    assert task["status"] == "SUCCEEDED" and task["attempts"] == 1
    assert task["attempt_log"][0]["injected_bug_removed"] is True

    events = drain_events(aws)
    assert [e["status"] for e in events] == ["SUCCEEDED"]
    # SNS may deliver twice; push must happen once.
    await agent.on_task_event(events[0])
    await agent.on_task_event(events[0])
    assert len(pusher.sent) == 1
    card = pusher.sent[0][1]
    assert card["artifact_url"].startswith("https://") and card["fix_rounds"] == 1
    assert card["cost_usd"] == pytest.approx((2400 * 2 + 6800 * 10) / 1e6)


# ---------- runtime entrypoint & security demos ----------
async def test_entrypoint_validation():
    out = await main_app.handle({"type": "chat", "session_id": "bad id", "prompt": "x"}, lambda: None)
    assert out["type"] == "error"
    assert "error" in await main_app.handle({"type": "nope"}, lambda: None)


def test_env_audit_clean_with_temporary_role_credentials():
    env = {"AWS_ACCESS_KEY_ID": "ASIAEXAMPLETEMPORARY", "AWS_SECRET_ACCESS_KEY": "x", "AWS_SESSION_TOKEN": "t",
           "LLM_BASE_URL": "https://x", "LLM_MODEL": "m", "PATH": "/bin"}
    out = env_audit(env)
    assert out["clean"] and out["temporary_role_credentials"] and "x" not in json.dumps(out["flagged_values"])


def test_env_audit_flags_secrets():
    assert not env_audit({"OPENAI_API_KEY": "sk-abcdefghijklmnopqrstu"})["clean"]
    assert env_audit({"AWS_ACCESS_KEY_ID": "AKIAABCDEFGHIJKLMNOP", "AWS_SECRET_ACCESS_KEY": "s"})["has_long_term_aws_key"]
    assert not env_audit({"FOO": "AKIAABCDEFGHIJKLMNOP"})["clean"]


async def test_unregistered_tool_probe_blocked(env):
    aws, tools, pusher = env
    out = await unregistered_tool_probe(tools)
    assert out["blocked"] is True and "unknown tool" in out["detail"]


async def test_cannot_read_other_sessions_task(env):
    aws, tools, pusher = env
    agent, _ = make_agent(aws, tools, pusher)
    other = aws["store"].create("sess-victim-0001", "secret spec")
    from agents.common.gateway import GatewayToolError
    with pytest.raises(GatewayToolError):
        await agent.status(SID, other["task_id"])
    assert (await agent.retry(SID, other["task_id"])) == {"error": "没有找到该任务"}
    out = await agent.chat(SID, f"重试 {other['task_id']}")
    assert out["type"] == "reply" and "没有找到" in out["text"]


def test_session_marker(tmp_path):
    from agents.main.security import session_marker
    p = str(tmp_path / "m")
    session_marker("write", "sess-a", p)
    assert session_marker("read", "sess-a", p)["isolated"] is True
    # Same microVM (same file) seen from another session -> NOT isolated (what K8s shared pods look like)
    assert session_marker("read", "sess-b", p)["isolated"] is False
    assert session_marker("read", "sess-b", str(tmp_path / "none"))["isolated"] is True


async def test_warmup_builds_agent_and_probes_gateway():
    seen = []

    class A:
        async def status(self, sid):
            seen.append(sid)
            raise RuntimeError("probe failure is non-fatal")

    out = await main_app.handle({"type": "warmup", "session_id": "sess-warm0001"}, lambda: A())
    assert out == {"type": "warmup", "ok": True} and seen == ["sess-warm0001"]
