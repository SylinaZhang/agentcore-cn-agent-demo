import json
import logging

import boto3
import httpx
import pytest
from moto import mock_aws

from agents.common import config as cfg
from agents.common.credentials import IdentityApiKeyProvider, SecretStr
from agents.common.gateway import GatewayToolError, SigV4McpGateway
from agents.common.llm import build_chat_model, estimate_cost_usd
from agents.common.task_store import InvalidTransition, TaskStatus, TaskStore, public_view
from agents.common.telemetry import RedactingFilter, redact, span


# ---------------- config ----------------
def test_settings_loads_from_env_only():
    s = cfg.load_settings()
    assert s.region == "cn-northwest-1"
    assert s.llm_base_url == "https://llm-proxy.example.invalid/api/v1"
    assert s.llm_model == "test-model"


@pytest.mark.parametrize("region", ["us-east-1", "cn-north-1", "ap-southeast-1"])
def test_settings_rejects_other_regions(monkeypatch, region):
    monkeypatch.setenv("AWS_REGION", region)
    with pytest.raises(cfg.ConfigError):
        cfg.load_settings()


def test_settings_requires_llm_env(monkeypatch):
    monkeypatch.delenv("LLM_BASE_URL")
    with pytest.raises(cfg.ConfigError):
        cfg.load_settings()


@pytest.mark.parametrize("url", ["http://x.example/api", "https://user:pw@x.example/api", "https://x.example/api?key=1"])
def test_settings_rejects_unsafe_base_url(monkeypatch, url):
    monkeypatch.setenv("LLM_BASE_URL", url)
    with pytest.raises(cfg.ConfigError):
        cfg.load_settings()


def test_settings_refuses_api_key_in_env(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "sk-should-not-be-here")
    with pytest.raises(cfg.ConfigError):
        cfg.load_settings()


def test_provider_name_is_fixed():
    assert cfg.IDENTITY_PROVIDER_NAME == "overseas-bedrock-proxy"


# ---------------- credentials ----------------
class FakeIdentity:
    def __init__(self):
        self.calls = []

    async def get_api_key(self, *, provider_name, agent_identity_token):
        self.calls.append((provider_name, agent_identity_token))
        return "sk-fake-proxy-key"

    def get_workload_access_token_for_user_id(self, workloadName, userId):
        return {"workloadAccessToken": f"wat-{workloadName}-{userId}"}


async def test_identity_provider_uses_context_token_and_caches():
    fake = FakeIdentity()
    p = IdentityApiKeyProvider(client_factory=lambda r: fake, token_getter=lambda: "wat-ctx")
    k1 = await p.get_api_key()
    k2 = await p.get_api_key()
    assert k1.reveal() == "sk-fake-proxy-key" and k1 is k2
    assert fake.calls == [("overseas-bedrock-proxy", "wat-ctx")]
    assert "sk-fake" not in repr(k1) and "sk-fake" not in str(k1)
    p.invalidate()
    await p.get_api_key()
    assert len(fake.calls) == 2


async def test_identity_provider_falls_back_to_workload_identity():
    fake = FakeIdentity()
    p = IdentityApiKeyProvider(client_factory=lambda r: fake, token_getter=lambda: None,
                               workload_name="eks-gomoku", user_id="pod")
    await p.get_api_key()
    assert fake.calls[0][1] == "wat-eks-gomoku-pod"


async def test_identity_provider_without_token_fails_closed(monkeypatch):
    monkeypatch.delenv("WORKLOAD_IDENTITY_NAME", raising=False)
    p = IdentityApiKeyProvider(client_factory=lambda r: FakeIdentity(), token_getter=lambda: None)
    with pytest.raises(RuntimeError):
        await p.get_api_key()


def test_secretstr_rejects_empty():
    with pytest.raises(ValueError):
        SecretStr("")


# ---------------- llm ----------------
async def test_build_chat_model_uses_env_base_url_and_identity_key():
    class KP:
        async def get_api_key(self):
            return SecretStr("sk-from-identity")

    s = cfg.load_settings()
    m = await build_chat_model(s, KP())
    assert m.model == "test-model"
    assert str(m.client.base_url).rstrip("/") == s.llm_base_url
    assert m.client.api_key == "sk-from-identity"


def test_cost_estimate():
    s = cfg.load_settings()
    assert estimate_cost_usd(s, 1_000_000, 100_000) == pytest.approx(2.0 + 1.0)


# ---------------- task store ----------------
@pytest.fixture
def store():
    with mock_aws():
        from tests.unit.conftest import create_tasks_table
        ddb = boto3.resource("dynamodb", region_name="cn-northwest-1")
        create_tasks_table(ddb)
        yield TaskStore("agent_tasks", resource=ddb)


def test_task_lifecycle(store):
    t = store.create("sess-1", "gomoku")
    assert t["status"] == "PENDING"
    store.transition(t["task_id"], TaskStatus.RUNNING)
    rec = store.record_attempt(t["task_id"], {"round": 1, "errors": ["x"], "duration_ms": 1.5})
    assert rec["status"] == "FIXING" and rec["attempts"] == 1 and rec["attempt_log"][0]["round"] == 1
    done = store.transition(t["task_id"], "SUCCEEDED", artifact_url="https://u", metrics={"cost": 0.01})
    assert done["status"] == "SUCCEEDED" and done["metrics"]["cost"] == 0.01


def test_terminal_state_is_final(store):
    t = store.create("s", "x")
    store.transition(t["task_id"], "RUNNING")
    store.transition(t["task_id"], "SUCCEEDED")
    with pytest.raises(InvalidTransition):
        store.transition(t["task_id"], "FIXING")
    with pytest.raises(InvalidTransition):
        store.transition(t["task_id"], "FAILED")


def test_claim_notification_is_idempotent(store):
    t = store.create("s", "x")
    assert store.claim_notification(t["task_id"]) is True
    assert store.claim_notification(t["task_id"]) is False


def test_timeout_detection(store):
    t = store.create("s", "x")
    assert store.mark_timeout_if_overdue(t, now=t["created_at"] + 60) is None
    out = store.mark_timeout_if_overdue(t, now=t["created_at"] + 601)
    assert out["status"] == "TIMEOUT"
    assert [x["task_id"] for x in store.scan_active()] == []


def test_public_view_hides_internal_fields(store):
    t = store.create("s", "x", options={"inject_bug": True})
    assert "options" not in public_view(t) and "artifact_key" not in public_view(t)


def test_latest_for_session(store, monkeypatch):
    import agents.common.task_store as ts
    monkeypatch.setattr(ts, "_now_ms", lambda: 100_000)
    store.create("s", "old")
    monkeypatch.setattr(ts, "_now_ms", lambda: 100_001)
    new = store.create("s", "new")
    store.create("other", "z")
    assert store.latest_for_session("s")["task_id"] == new["task_id"]
    assert store.latest_for_session("nobody") is None


# ---------------- gateway ----------------
class _Creds:
    def get_frozen_credentials(self):
        from botocore.credentials import ReadOnlyCredentials
        return ReadOnlyCredentials("ASIATESTTEMPORARY", "secret", "session")


class _Session:
    def get_credentials(self):
        return _Creds()


def _gw(handler):
    return SigV4McpGateway("https://gw.gateway.bedrock-agentcore.cn-northwest-1.amazonaws.com.cn/mcp",
                           session=_Session(), http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def test_gateway_signs_and_calls_tool():
    seen = []

    def handler(req: httpx.Request):
        body = json.loads(req.content)
        seen.append((body["method"], req.headers))
        if body["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}},
                                  headers={"mcp-session-id": "m1"})
        assert body["params"]["name"] == "game-tools___dispatch_task"
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
            "content": [{"type": "text", "text": json.dumps({"task_id": "t-1"})}]}})

    out = await _gw(handler).call_tool("dispatch_task", {"spec": "x"})
    assert out == {"task_id": "t-1"}
    hdrs = seen[1][1]
    assert hdrs["authorization"].startswith("AWS4-HMAC-SHA256")
    assert "/cn-northwest-1/bedrock-agentcore/aws4_request" in hdrs["authorization"]
    assert hdrs["mcp-session-id"] == "m1"


async def test_gateway_sse_and_lambda_body_unwrap():
    def handler(req):
        body = json.loads(req.content)
        inner = json.dumps({"statusCode": 200, "body": json.dumps({"ok": True})})
        res = {"jsonrpc": "2.0", "id": body["id"], "result": {"content": [{"type": "text", "text": inner}]}}
        return httpx.Response(200, text=f"event: message\ndata: {json.dumps(res)}\n\n",
                              headers={"content-type": "text/event-stream"})

    assert await _gw(handler).call_tool("notify", {}) == {"ok": True}


async def test_gateway_unregistered_tool_is_error():
    def handler(req):
        body = json.loads(req.content)
        if body["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                         "error": {"code": -32602, "message": "Unknown tool"}})

    with pytest.raises(GatewayToolError):
        await _gw(handler).call_tool("read_secrets", {})


async def test_gateway_403():
    with pytest.raises(GatewayToolError):
        await _gw(lambda r: httpx.Response(403)).call_tool("x", {})


def test_gateway_requires_https():
    with pytest.raises(ValueError):
        SigV4McpGateway("http://insecure", session=_Session())


# ---------------- telemetry ----------------
def test_redact():
    s = redact('{"api_key": "sk-abc123", "Authorization": "Bearer xyz"} AKIAABCDEFGHIJKLMNOP')
    assert "sk-abc123" not in s and "xyz" not in s and "AKIAABCDEFGHIJKLMNOP" not in s


def test_redacting_filter():
    rec = logging.LogRecord("x", logging.INFO, "f", 1, "key api_key=%s", ("sk-1",), None)
    RedactingFilter().filter(rec)
    assert "sk-1" not in rec.getMessage()


def test_span_records_duration():
    with span("stage", a=1) as r:
        pass
    assert r["duration_ms"] >= 0


def test_flatten_text_content_for_proxy():
    from agents.common.llm import flatten_text_content
    msgs = [
        {"role": "system", "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]},
        {"role": "user", "content": [{"type": "text", "text": "hi"}, {"type": "image_url", "image_url": {}}]},
        {"role": "assistant", "content": "plain"},
    ]
    out = flatten_text_content(msgs)
    assert out[0]["content"] == "a\nb"
    assert isinstance(out[1]["content"], list)  # mixed parts untouched
    assert out[2]["content"] == "plain"
