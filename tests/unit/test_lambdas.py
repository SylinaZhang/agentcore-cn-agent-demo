import base64
import json
from types import SimpleNamespace

import pytest

from agents.common.runtime_client import RuntimeInvoker, parse_runtime_response
from agents.common.runtime_ids import runtime_session_id
from agents.lambdas import callback, gateway_tools, timeout_sweeper, ws_handler
from agents.lambdas.gateway_tools import GameTools, ToolError
from tests.unit.conftest import drain_events


@pytest.fixture
def tools(aws):
    return GameTools(aws["store"], aws["s3"], aws["sns"], "test-artifacts", aws["topic"])


def test_full_task_flow_via_tools(aws, tools):
    t = tools.dispatch("dispatch_task", {"task_type": "game_generation", "spec": "五子棋", "session_id": "sess-12345"})
    tid = t["task_id"]
    assert t["status"] == "PENDING"
    tools.dispatch("notify", {"task_id": tid, "status": "RUNNING"})
    tools.dispatch("notify", {"task_id": tid, "status": "FIXING", "attempt": {"round": 1, "errors": ["SyntaxError"]}})
    up = tools.dispatch("upload_artifact", {"task_id": tid, "filename": "index.html", "content": "<html></html>"})
    assert "X-Amz-Expires=86400" in up["url"] and up["key"] == f"tasks/{tid}/index.html"
    png = base64.b64encode(b"\x89PNG fake").decode()
    tools.dispatch("upload_artifact", {"task_id": tid, "filename": "screenshot.png", "content": png, "encoding": "base64"})
    done = tools.dispatch("notify", {"task_id": tid, "status": "SUCCEEDED", "metrics": {"total_ms": 1000}})
    assert done["status"] == "SUCCEEDED" and done["artifact_url"] and done["screenshot_url"]
    events = drain_events(aws)
    assert len(events) == 1
    ev = events[0]
    assert set(["task_id", "session_id", "status", "artifact_url", "metrics"]) <= set(ev)
    assert ev["session_id"] == "sess-12345" and ev["metrics"]["total_ms"] == 1000
    assert ev["backend"] == "agentcore"
    status = tools.dispatch("get_task_status", {"task_id": tid})
    assert status["attempts"] == 1 and status["attempt_log"][0]["errors"] == ["SyntaxError"]
    obj = aws["s3"].get_object(Bucket="test-artifacts", Key=f"tasks/{tid}/index.html")
    assert obj["ContentType"].startswith("text/html")


def test_duplicate_terminal_notify_is_noop(aws, tools):
    tid = tools.dispatch_task("game_generation", "x", "sess-12345")["task_id"]
    tools.notify(tid, "RUNNING")
    tools.notify(tid, "SUCCEEDED")
    again = tools.notify(tid, "SUCCEEDED")
    late = tools.notify(tid, "FIXING", attempt={"round": 9})
    assert "ignored" in again and "ignored" in late
    assert len(drain_events(aws)) == 1


def test_unknown_tool_rejected(tools):
    with pytest.raises(ToolError):
        tools.dispatch("delete_everything", {})


def test_upload_rejects_path_traversal_and_bad_task(tools):
    tid = tools.dispatch_task("game_generation", "x", "sess-12345")["task_id"]
    with pytest.raises(ToolError):
        tools.upload_artifact(tid, "../../etc/passwd", "x")
    with pytest.raises(ToolError):
        tools.upload_artifact("not-a-uuid", "index.html", "x")


def test_dispatch_validates_input(tools):
    with pytest.raises(ToolError):
        tools.dispatch_task("other", "x", "s")
    with pytest.raises(ToolError):
        tools.dispatch_task("game_generation", "", "s")


def test_status_marks_timeout(aws, tools, monkeypatch):
    tid = tools.dispatch_task("game_generation", "x", "sess-12345")["task_id"]
    import agents.common.task_store as ts
    real = ts._now
    monkeypatch.setattr(ts, "_now", lambda: real() + 601)
    st = tools.get_task_status(tid)
    assert st["status"] == "TIMEOUT"
    assert drain_events(aws)[0]["status"] == "TIMEOUT"


def test_lambda_handler_reads_tool_name_from_context(aws, monkeypatch):
    monkeypatch.setenv("EVENTS_TOPIC_ARN", aws["topic"])
    gateway_tools._tools = None
    ctx = SimpleNamespace(client_context=SimpleNamespace(custom={"bedrockAgentCoreToolName": "game-tools___dispatch_task"}))
    out = gateway_tools.handler({"task_type": "game_generation", "spec": "x", "session_id": "sess-12345"}, ctx)
    assert "task_id" in out
    ctx.client_context.custom["bedrockAgentCoreToolName"] = "game-tools___nope"
    assert "error" in gateway_tools.handler({}, ctx)
    gateway_tools._tools = None


def test_sweeper(aws):
    store = aws["store"]
    t1 = store.create("s1", "a")
    store.create("s2", "b")
    ids = timeout_sweeper.sweep(store, aws["sns"], aws["topic"], now=t1["created_at"] + 700)
    assert len(ids) == 2
    assert {e["status"] for e in drain_events(aws)} == {"TIMEOUT"}


class FakeInvoker:
    def __init__(self, reply=None):
        self.calls = []
        self.reply = reply or {"type": "reply", "text": "ok"}

    def invoke(self, session_id, payload):
        self.calls.append((session_id, payload))
        return dict(self.reply)


def test_callback_forwards_events():
    inv = FakeInvoker()
    ev = {"Records": [{"Sns": {"Message": json.dumps({"task_id": "t", "session_id": "s1", "status": "SUCCEEDED"})}}]}
    callback.handle_records(ev, inv)
    assert inv.calls == [("s1", {"type": "task_event", "event": {"task_id": "t", "session_id": "s1", "status": "SUCCEEDED"}})]


class FakePusher:
    def __init__(self):
        self.sent = []

    def push(self, sid, msg):
        self.sent.append((sid, msg))
        return 1


def test_ws_routes(aws):
    reg, inv, pusher = aws["registry"], FakeInvoker(), FakePusher()
    ctx = lambda key, cid="c1": {"connectionId": cid, "routeKey": key, "domainName": "x", "stage": "prod"}
    assert ws_handler.route({"requestContext": ctx("$connect"), "queryStringParameters": {"session_id": "sess-abcdef12"}},
                            reg, inv, pusher)["statusCode"] == 200
    assert reg.connections_for("sess-abcdef12") == ["c1"]
    assert ws_handler.route({"requestContext": ctx("$connect", "c2"), "queryStringParameters": {"session_id": "bad id!"}},
                            reg, inv, pusher)["statusCode"] == 400
    r = ws_handler.route({"requestContext": ctx("sendMessage"), "body": json.dumps({"message": "写一个五子棋小游戏"})},
                         reg, inv, pusher)
    assert r["statusCode"] == 200
    assert inv.calls[0][1] == {"type": "chat", "prompt": "写一个五子棋小游戏", "session_id": "sess-abcdef12"}
    assert pusher.sent[0][1]["text"] == "ok" and "latency_ms" in pusher.sent[0][1]
    # unknown connection cannot chat
    assert ws_handler.route({"requestContext": ctx("sendMessage", "zzz"), "body": "{}"}, reg, inv, pusher)["statusCode"] == 403
    ws_handler.route({"requestContext": ctx("$disconnect")}, reg, inv, pusher)
    assert reg.connections_for("sess-abcdef12") == []


def test_runtime_ids():
    rid = runtime_session_id("s")
    assert len(rid) >= 33 and rid == runtime_session_id("s") != runtime_session_id("t")


def test_runtime_invoker_rejects_foreign_region():
    with pytest.raises(ValueError):
        RuntimeInvoker("arn:aws:bedrock-agentcore:us-east-1:123:runtime/x", client=object())


def test_runtime_invoker_passes_user_id():
    class C:
        def invoke_agent_runtime(self, **kw):
            self.kw = kw
            import io
            return {"response": io.BytesIO(b'{"ok": true}'), "contentType": "application/json"}

    c = C()
    inv = RuntimeInvoker("arn:aws-cn:bedrock-agentcore:cn-northwest-1:123456789012:runtime/main-abc", client=c)
    assert inv.invoke("sess-1", {"a": 1}) == {"ok": True}
    assert c.kw["runtimeUserId"] == "sess-1" and len(c.kw["runtimeSessionId"]) >= 33


def test_parse_sse_runtime_response():
    import io
    resp = {"response": io.BytesIO(b'data: {"a": 1}\n\ndata: {"a": 2}\n\n'), "contentType": "text/event-stream"}
    assert parse_runtime_response(resp) == {"a": 2}


def test_backend_routing_attribute(aws, tools):
    tid = tools.dispatch_task("game_generation", "x", "sess-12345", backend="eks")["task_id"]
    tools.notify(tid, "RUNNING")
    tools.notify(tid, "SUCCEEDED")
    assert drain_events(aws)[0]["backend"] == "eks"
    with pytest.raises(ToolError):
        tools.dispatch_task("game_generation", "x", "sess-12345", backend="k8s-prod")


def test_ws_warmup_invokes_runtime_without_push(aws):
    reg, inv, pusher = aws["registry"], FakeInvoker(), FakePusher()
    ctx = lambda key, cid="c1": {"connectionId": cid, "routeKey": key, "domainName": "x", "stage": "prod"}
    ws_handler.route({"requestContext": ctx("$connect"), "queryStringParameters": {"session_id": "sess-warm0001"}},
                     reg, inv, pusher)
    r = ws_handler.route({"requestContext": ctx("sendMessage"), "body": json.dumps({"warmup": True})}, reg, inv, pusher)
    assert r["statusCode"] == 200
    assert inv.calls == [("sess-warm0001", {"type": "warmup", "session_id": "sess-warm0001"})]
    assert pusher.sent == []
