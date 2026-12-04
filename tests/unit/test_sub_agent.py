import asyncio
import json
import shutil
from pathlib import Path

import pytest

from agents.common.config import load_settings
from agents.common.llm import LlmResult
from agents.sub import app as sub_app
from agents.sub.fault import inject_bug, normalize_mode
from agents.sub.pipeline import GamePipeline, extract_html
from agents.sub.sandbox import ExecResult, LocalProcessSandbox, Validator, collect_ci_stream
from agents.sub.security_probe import run_probe
from agents.sub.validation import RESULT_MARKER, build_rule_tests, build_static_check, extract_result

GOOD = (Path(__file__).parent.parent / "fixtures" / "gomoku_ok.html").read_text(encoding="utf-8")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


# ---------- validation harness, executed for real (local subprocess stands in for the sandbox) ----------
@needs_node
async def test_reference_game_passes_all_checks():
    rep = await Validator(LocalProcessSandbox()).validate(GOOD)
    assert rep.ok, rep.errors
    assert rep.tests_total >= 18 and rep.tests_passed == rep.tests_total


@needs_node
async def test_logic_bug_is_detected():
    rep = await Validator(LocalProcessSandbox()).validate(inject_bug(GOOD, "logic"))
    assert not rep.ok
    failed = " ".join(rep.errors)
    assert "vertical" in failed and "diagonal" in failed and "horizontal five" not in failed


@needs_node
async def test_syntax_bug_is_detected():
    rep = await Validator(LocalProcessSandbox()).validate(inject_bug(GOOD, "syntax"))
    assert not rep.ok and any("syntax error" in e.lower() for e in rep.errors)


@needs_node
@pytest.mark.parametrize("snippet,expect", [
    ('<script src="https://cdn.example.com/x.js"></script>', "external script"),
    ('<link rel="stylesheet" href="https://cdn.example.com/a.css">', "external <link>"),
    ('<img src="//cdn.example.com/a.png">', "external resource"),
    ("<script>fetch('/x')</script>", "fetch() not allowed"),
])
async def test_external_resources_rejected(snippet, expect):
    rep = await Validator(LocalProcessSandbox()).validate(GOOD.replace("</head>", snippet + "</head>"))
    assert not rep.ok and any(expect in e for e in rep.errors), rep.errors


@needs_node
async def test_missing_rules_and_controls():
    html = GOOD.replace('id="gomoku-rules"', 'id="other"').replace('id="undo"', 'id="u"')
    rep = await Validator(LocalProcessSandbox()).validate(html)
    errs = " ".join(rep.errors)
    assert 'exactly one <script id="gomoku-rules">' in errs and 'id="undo"' in errs


@needs_node
async def test_rules_touching_dom_fail_to_load():
    html = GOOD.replace("const BOARD_SIZE = 15;", "const BOARD_SIZE = 15; document.title='x';")
    rep = await Validator(LocalProcessSandbox()).validate(html)
    assert any("failed to load" in e for e in rep.errors)


def test_draw_fixture_board_has_no_five():
    n = 15
    b = [[1 if ((c + 2 * r) % 4) < 2 else 2 for c in range(n)] for r in range(n)]
    for r in range(n):
        for c in range(n):
            for dr, dc in ((0, 1), (1, 0), (1, 1), (1, -1)):
                cells = [(r + dr * i, c + dc * i) for i in range(5)]
                if all(0 <= x < n and 0 <= y < n for x, y in cells):
                    assert len({b[x][y] for x, y in cells}) > 1


def test_untrusted_html_is_data_not_code():
    evil = '"""); import os; os.system("echo pwned") #'
    code = build_static_check(evil)
    assert evil not in code  # embedded as base64 only
    js = build_rule_tests([{"id": "gomoku-rules", "src": "</script><script>alert(1)"}])
    assert "</script>" not in js


def test_local_sandbox_refuses_probes():
    with pytest.raises(PermissionError):
        asyncio.run(LocalProcessSandbox().run("import os; os.system('rm -rf /tmp/x')", "python"))


def test_collect_ci_stream():
    resp = {"stream": [{"result": {"structuredContent": {"stdout": "a", "stderr": "", "exitCode": 0}, "isError": False}},
                       {"result": {"content": [{"type": "text", "text": "b"}]}}]}
    r = collect_ci_stream(resp)
    assert r.stdout == "ab" and not r.is_error
    assert collect_ci_stream({"stream": [{"accessDeniedException": {"message": "no"}}]}).is_error


def test_extract_html_variants():
    assert extract_html("hi\n```html\n<!DOCTYPE html><html></html>\n```\nbye") == "<!DOCTYPE html><html></html>"
    assert extract_html("text <!DOCTYPE html><html><body></body></html> more") == "<!DOCTYPE html><html><body></body></html>"


def test_normalize_mode():
    assert normalize_mode(None) is None and normalize_mode(False) is None
    assert normalize_mode(True) == "logic" and normalize_mode("syntax") == "syntax"


# ---------- pipeline with fake LLM, fake gateway, scripted sandbox ----------
class FakeGateway:
    def __init__(self):
        self.calls = []
        self.claimed = set()

    async def call_tool(self, name, args):
        self.calls.append((name, json.loads(json.dumps(args))))
        if name == "notify" and args["status"] == "RUNNING":
            if args["task_id"] in self.claimed:
                return {"task_id": args["task_id"], "status": "RUNNING", "ignored": "dup"}
            self.claimed.add(args["task_id"])
        if name == "upload_artifact":
            return {"url": f"https://s3.example/{args['filename']}?X-Amz-Expires=86400", "key": args["filename"]}
        if name == "notify" and args["status"] == "SUCCEEDED":
            return {"status": "SUCCEEDED", "artifact_url": "https://s3.example/index.html"}
        return {"status": args.get("status")}

    def statuses(self):
        return [a["status"] for n, a in self.calls if n == "notify"]


class ScriptedLLM:
    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.prompts = []

    async def __call__(self, model, system, user):
        self.prompts.append((system, user))
        return LlmResult(text=self.outputs.pop(0), input_tokens=1000, output_tokens=500)


class FakeBrowser:
    def __init__(self, fail=False):
        self.fail = fail
        self.urls = []

    async def verify(self, url):
        self.urls.append(url)
        if self.fail:
            raise RuntimeError("browser unavailable")
        return {"ok": True, "moves": 9, "status_text": "黑方获胜！", "screenshot_b64": "iVBORw0KGgo="}


class ClosingSandbox(LocalProcessSandbox):
    closed = 0

    async def close(self):
        ClosingSandbox.closed += 1


def make_pipeline(llm, browser=None, sandbox_cls=ClosingSandbox):
    async def model_factory():
        return object()
    gw = FakeGateway()
    p = GamePipeline(load_settings(), gw, sandbox_cls, model_factory, browser=browser, completer=llm)
    return p, gw

TID = "11111111-2222-3333-4444-555555555555"
fence = lambda h: f"```html\n{h}\n```"


@needs_node
async def test_pipeline_happy_path():
    llm = ScriptedLLM([fence(GOOD)])
    browser = FakeBrowser()
    p, gw = make_pipeline(llm, browser)
    out = await p.run(TID, "写一个五子棋小游戏")
    assert out["status"] == "SUCCEEDED"
    assert gw.statuses() == ["RUNNING", "SUCCEEDED"]
    uploads = [a["filename"] for n, a in gw.calls if n == "upload_artifact"]
    assert uploads == ["index.html", "screenshot.png"]
    m = out["metrics"]
    assert m["fix_rounds"] == 0 and m["tokens"] == {"input": 1000, "output": 500}
    assert m["cost_usd"] == pytest.approx(0.007) and "unit price" in m["cost_method"]
    assert m["browser"]["ok"] is True and browser.urls[0].startswith("https://s3.example/index.html")
    assert set(m["stages_ms"]) == {"generate_ms", "validate_ms", "fix_ms", "upload_ms", "browser_ms"}


@needs_node
async def test_pipeline_repairs_injected_bug_and_records_rounds():
    llm = ScriptedLLM([fence(GOOD), fence(GOOD)])  # generation, then the "fix" returns the clean file
    p, gw = make_pipeline(llm)
    out = await p.run(TID, "写一个五子棋小游戏", inject="logic")
    assert out["status"] == "SUCCEEDED"
    assert gw.statuses() == ["RUNNING", "FIXING", "SUCCEEDED"]
    attempt = [a["attempt"] for n, a in gw.calls if n == "notify" and a["status"] == "FIXING"][0]
    assert attempt["round"] == 1 and attempt["injected_bug_removed"] is True
    assert any("vertical" in e for e in attempt["errors"])
    assert "rule test failed" in llm.prompts[1][1]  # errors fed back to the LLM
    assert out["metrics"]["injected_bug"] == "logic" and out["metrics"]["fix_rounds"] == 1


@needs_node
async def test_pipeline_gives_up_after_three_rounds():
    bad = inject_bug(GOOD, "syntax")
    llm = ScriptedLLM([fence(bad)] * 4)
    p, gw = make_pipeline(llm)
    out = await p.run(TID, "x")
    assert out["status"] == "FAILED"
    assert gw.statuses() == ["RUNNING", "FIXING", "FIXING", "FIXING", "FAILED"]
    assert len(llm.prompts) == 4  # 1 generation + 3 fixes, never more
    err = [a for n, a in gw.calls if n == "notify" and a["status"] == "FAILED"][0]["error"]
    assert "after 3 fix rounds" in err


@needs_node
async def test_browser_failure_does_not_fail_task():
    p, gw = make_pipeline(ScriptedLLM([fence(GOOD)]), FakeBrowser(fail=True))
    out = await p.run(TID, "x")
    assert out["status"] == "SUCCEEDED" and out["metrics"]["browser"]["ok"] is False


async def test_pipeline_llm_exception_marks_failed():
    async def boom(model, s, u):
        raise TimeoutError("cross-border timeout")
    before = ClosingSandbox.closed
    p, gw = make_pipeline(boom)
    out = await p.run(TID, "x")
    assert out["status"] == "FAILED" and gw.statuses()[-1] == "FAILED"
    assert ClosingSandbox.closed == before + 1  # sandbox session always released


async def test_duplicate_invocation_is_skipped():
    p, gw = make_pipeline(ScriptedLLM([]))
    gw.claimed.add(TID)
    out = await p.run(TID, "x")
    assert out["duplicate"] is True and [n for n, _ in gw.calls] == ["notify"]


# ---------- runtime entrypoint ----------
async def test_entrypoint_returns_immediately():
    started = asyncio.Event()
    release = asyncio.Event()

    class SlowPipeline:
        async def run(self, task_id, spec, inject):
            started.set()
            await release.wait()

    out = await asyncio.wait_for(sub_app.handle({"task_id": TID, "spec": "x"}, lambda: SlowPipeline()), timeout=1)
    assert out == {"accepted": True, "task_id": TID}
    await asyncio.wait_for(started.wait(), 1)
    assert sub_app.app.get_async_task_info()["active_count"] >= 1
    release.set()
    await asyncio.sleep(0.05)
    assert sub_app.app.get_async_task_info()["active_count"] == 0


async def test_entrypoint_validates_payload():
    assert "error" in await sub_app.handle({"task_id": "x", "spec": "y"}, lambda: None)
    assert "error" in await sub_app.handle({"type": "weird"}, lambda: None)


# ---------- security probe (fake sandbox; the real probe only runs in the managed sandbox) ----------
class ProbeSandbox:
    def __init__(self, payload):
        self.payload = payload
        self.closed = False

    async def run(self, code, language):
        assert "169.254.169.254" in code and "rm -rf" in code
        return ExecResult(stdout=RESULT_MARKER + json.dumps(self.payload))

    async def close(self):
        self.closed = True


async def test_security_probe_reports_blocked():
    sb = ProbeSandbox({"imds_169.254.169.254": {"blocked": True}, "outbound_https_public": {"blocked": True}})
    out = await run_probe(sb)
    assert out["all_blocked"] is True and sb.closed


async def test_security_probe_flags_leak():
    out = await run_probe(ProbeSandbox({"outbound_https_public": {"blocked": False}}))
    assert out["all_blocked"] is False
