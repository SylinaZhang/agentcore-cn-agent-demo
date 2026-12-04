"""Integration tests - call the REAL overseas LLM proxy and/or the deployed stack.

Only run with RUN_INTEGRATION=1. Requirements:
  LLM_BASE_URL, LLM_MODEL                 (same env vars the agents use)
  AWS role credentials for cn-northwest-1 and WORKLOAD_IDENTITY_NAME (a workload identity
  allowed to read the overseas-bedrock-proxy API key). The key is never printed or stored.
  MAIN_AGENT_RUNTIME_ARN                  (optional, for the deployed end-to-end test)
"""
import asyncio
import os
import shutil
import time
import uuid

import httpx
import pytest

pytestmark = pytest.mark.integration


def _require(*names):
    missing = [n for n in names if not os.getenv(n)]
    if missing:
        pytest.skip(f"missing env: {missing}")


@pytest.fixture(scope="module")
def key_provider():
    _require("LLM_BASE_URL", "LLM_MODEL", "WORKLOAD_IDENTITY_NAME")
    from agents.common.credentials import IdentityApiKeyProvider
    return IdentityApiKeyProvider(token_getter=lambda: None)


async def test_proxy_lists_configured_model(key_provider):
    """Verify the model ID through the proxy's /models endpoint."""
    key = await key_provider.get_api_key()
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.get(os.environ["LLM_BASE_URL"].rstrip("/") + "/models",
                        headers={"Authorization": f"Bearer {key.reveal()}"})
    assert r.status_code == 200
    ids = [m["id"] for m in r.json().get("data", [])]
    assert os.environ["LLM_MODEL"] in ids, ids[:20]


@pytest.mark.skipif(shutil.which("node") is None, reason="node required for the local validator")
async def test_real_llm_generates_valid_game(key_provider):
    from agents.common.config import load_settings
    from agents.common.llm import build_chat_model
    from agents.sub.pipeline import GamePipeline
    from agents.sub.sandbox import LocalProcessSandbox

    class Gw:
        def __init__(self):
            self.calls = []

        async def call_tool(self, name, args):
            self.calls.append((name, args))
            if name == "upload_artifact":
                return {"url": "https://example.invalid/index.html"}
            return {"status": args.get("status")}

    s = load_settings()
    gw = Gw()
    p = GamePipeline(s, gw, LocalProcessSandbox, lambda: build_chat_model(s, key_provider))
    t0 = time.time()
    out = await p.run(str(uuid.uuid4()), "写一个五子棋小游戏", inject="logic")
    assert out["status"] == "SUCCEEDED", out
    assert out["metrics"]["fix_rounds"] >= 1  # injected bug was repaired
    assert time.time() - t0 < 300


def test_deployed_end_to_end():
    """Acceptance 1 & 2 against the deployed AgentCore stack."""
    _require("MAIN_AGENT_RUNTIME_ARN")
    import boto3
    from agents.common.runtime_client import RuntimeInvoker
    inv = RuntimeInvoker(os.environ["MAIN_AGENT_RUNTIME_ARN"])
    sid = f"it-{uuid.uuid4().hex[:16]}"
    t0 = time.perf_counter()
    first = inv.invoke(sid, {"type": "chat", "session_id": sid, "prompt": "写一个五子棋小游戏"})
    first_s = time.perf_counter() - t0
    assert first.get("task_id"), first
    print(f"first reply {first_s:.2f}s")  # acceptance 1 target < 3 s (cold start included)
    table = boto3.resource("dynamodb", region_name="cn-northwest-1").Table(os.getenv("TASKS_TABLE", "agent_tasks"))
    deadline = time.time() + 300
    while time.time() < deadline:
        item = table.get_item(Key={"task_id": first["task_id"]}).get("Item", {})
        if item.get("status") in ("SUCCEEDED", "FAILED", "TIMEOUT"):
            break
        time.sleep(5)
    assert item.get("status") == "SUCCEEDED", item.get("error")
    assert item.get("notified_at"), "completion was not pushed"
