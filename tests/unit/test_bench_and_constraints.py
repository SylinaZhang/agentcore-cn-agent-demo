"""Benchmark helpers + repository-wide China-region / security constraint scan."""
import re
from pathlib import Path

import pytest

from infra.bench.bench import percentile, run_round
from infra.bench.count_assets import measure

ROOT = Path(__file__).resolve().parents[2]
CODE_DIRS = ["agents", "infra", "frontend"]


def files(*exts, dirs=CODE_DIRS):
    for d in dirs:
        for p in (ROOT / d).rglob("*"):
            if p.is_file() and p.suffix in exts and "__pycache__" not in p.parts and not p.name.startswith(".") \
                    and "gvisor" not in p.parts:  # downloaded third-party binaries (gitignored)
                yield p


def test_percentiles():
    assert percentile([], 50) is None and percentile([5.0], 95) == 5.0
    vals = [float(i) for i in range(1, 101)]
    assert percentile(vals, 50) == pytest.approx(50.5, abs=1) and percentile(vals, 95) == pytest.approx(95, abs=1)


def test_run_round_counts_errors():
    n = {"i": 0}

    def call(session):
        n["i"] += 1
        if n["i"] % 5 == 0:
            raise RuntimeError("x")

    r = run_round(call, concurrency=4, requests=10)
    assert r["samples"] + r["errors"] == 10 and r["errors"] == 2 and r["p50_ms"] is not None


def test_assets_measured_from_repo():
    a = measure(ROOT)
    assert set(a) == {"shared", "agentcore", "eks"}
    assert a["agentcore"]["config_files"] > 0 and a["eks"]["config_files"] > a["agentcore"]["config_files"]
    assert a["eks"]["sandbox_components"] > a["agentcore"]["sandbox_components"] == 1
    for f in a["agentcore"]["files"] + a["eks"]["files"] + a["shared"]["files"]:
        assert (ROOT / f).exists(), f


# ---------------- China-region & security constraints ----------------
def test_no_china_bedrock_memory_harness_or_cognito_in_code():
    bad = re.compile(r"bedrock-runtime|bedrock_runtime|MemoryClient|bedrock_agentcore\.memory|create_memory|"
                     r"create_harness|HarnessClient|harness_client|agentcore[\w.-]*harness|cognito|CUSTOM_JWT", re.I)
    hits = [str(p.relative_to(ROOT)) for p in files(".py", ".yaml", ".sh", ".json", ".html")
            if bad.search(p.read_text(encoding="utf-8"))]
    # Allowed: comments/docs stating these are NOT used.
    allowed = {"infra/agentcore/agentcore_resources.py", "infra/agentcore/template.yaml"}
    assert set(hits) <= allowed, hits
    for f in allowed & set(hits):
        for line in (ROOT / f).read_text().splitlines():
            if bad.search(line):
                assert re.search(r"(?i)not used|no cognito|not available|is not used|cognito is not", line), line


def test_only_ningxia_region_in_code_and_infra():
    region = re.compile(r"\b(us|eu|ap|sa|ca|me|af|il|mx|cn)-(east|west|north|south|central|northeast|southeast|northwest|southwest)-\d\b")
    for p in files(".py", ".yaml", ".sh", ".json", ".html", ".env", ""):
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            for m in region.finditer(line):
                if m.group(0) == "cn-northwest-1":
                    continue
                # The overseas LLM proxy URL lives only in the deploy config files (us-east-1 proxy region).
                ok = p.name in ("config.env", "config.local.env") and line.startswith("LLM_BASE_URL=")
                assert ok, f"{p.relative_to(ROOT)}:{i}: {line.strip()}"


def test_llm_endpoint_not_hardcoded_in_agent_code():
    for p in files(".py", dirs=["agents"]):
        t = p.read_text(encoding="utf-8")
        assert not re.search(r"execute-api\.[a-z0-9-]+\.amazonaws\.com", t), p
        assert "claude-sonnet" not in t, p


def test_no_long_term_keys_or_secrets_committed():
    key = re.compile(r"\bAKIA[0-9A-Z]{16}\b|\bsk-[A-Za-z0-9]{20,}\b|-----BEGIN [A-Z ]*PRIVATE KEY-----")
    for p in files(".py", ".yaml", ".sh", ".json", ".html", ".env", ".md", "", dirs=CODE_DIRS + ["docs"]):
        assert not key.search(p.read_text(encoding="utf-8")), p


def test_api_key_only_from_identity_provider():
    uses = [p for p in files(".py", dirs=["agents"]) if "get_api_key(" in p.read_text()]
    assert {p.name for p in uses} <= {"credentials.py", "llm.py"}
    assert 'IDENTITY_PROVIDER_NAME = "overseas-bedrock-proxy"' in (ROOT / "agents/common/config.py").read_text()


def test_all_six_agentcore_components_used():
    text = "\n".join(p.read_text() for p in files(".py", dirs=["agents", "infra"]))
    for marker in ("create_agent_runtime", "CodeInterpreter", "BrowserClient", "create_gateway",
                   "get_api_key_credential_provider", "opentelemetry-instrument"):
        assert marker in text or marker in "\n".join(p.read_text() for p in (ROOT / "infra/agentcore").glob("Dockerfile.*")), marker
    assert '"networkMode": "SANDBOX"' in (ROOT / "infra/agentcore/agentcore_resources.py").read_text()


# ---------------- browser acceptance helper (fake Playwright page) ----------------
class FakePage:
    def __init__(self):
        self.clicks = []

    async def goto(self, url, wait_until, timeout):
        self.url = url

    async def wait_for_selector(self, sel, timeout):
        assert sel == ".cell"

    async def click(self, sel, timeout):
        self.clicks.append(sel)

    async def inner_text(self, sel):
        return "黑方获胜！"

    async def screenshot(self, full_page, type):
        return b"\x89PNG"


async def test_play_and_capture():
    from agents.sub.browser import DEMO_MOVES, play_and_capture
    page = FakePage()
    r = await play_and_capture(page, "https://s3/x.html")
    assert r["ok"] and r["moves"] == len(DEMO_MOVES) and r["screenshot_b64"]
    assert page.clicks[0] == '.cell[data-row="7"][data-col="3"]'
