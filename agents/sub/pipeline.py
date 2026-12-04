"""Sub agent pipeline: generate -> sandbox validate -> repair (<= 3 rounds) -> upload -> browser check.

All state changes go through Gateway tools (notify / upload_artifact), which update DynamoDB and
publish the completion event.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from agents.common.config import MAX_FIX_ROUNDS, Settings
from agents.common.gateway import ToolGateway
from agents.common.llm import LlmResult, complete, estimate_cost_usd
from agents.common.telemetry import add_event, span

from . import prompts
from .browser import BrowserVerifier
from .fault import inject_bug, normalize_mode
from .sandbox import SandboxRunner, Validator

log = logging.getLogger(__name__)

ModelFactory = Callable[[], Awaitable[Any]]
Completer = Callable[[Any, str, str], Awaitable[LlmResult]]

_FENCE = re.compile(r"```(?:html)?\s*\n(.*?)```", re.S | re.I)
_DOC = re.compile(r"(<!DOCTYPE html>.*</html>)", re.S | re.I)


def extract_html(text: str) -> str:
    for block in _FENCE.findall(text or ""):
        if "<html" in block.lower():
            return block.strip()
    m = _DOC.search(text or "")
    return m.group(1).strip() if m else (text or "").strip()


@dataclass
class RunState:
    input_tokens: int = 0
    output_tokens: int = 0
    stages: dict = field(default_factory=lambda: {"generate_ms": 0, "validate_ms": 0, "fix_ms": 0,
                                                  "upload_ms": 0, "browser_ms": 0})
    attempts: list = field(default_factory=list)

    def add(self, r: LlmResult) -> None:
        self.input_tokens += r.input_tokens
        self.output_tokens += r.output_tokens


class GamePipeline:
    def __init__(self, settings: Settings, tools: ToolGateway, sandbox_factory: Callable[[], SandboxRunner],
                 model_factory: ModelFactory, browser: BrowserVerifier | None = None,
                 completer: Completer = complete, max_fix_rounds: int = MAX_FIX_ROUNDS) -> None:
        self.settings = settings
        self.tools = tools
        self.sandbox_factory = sandbox_factory
        self.model_factory = model_factory
        self.browser = browser
        self.completer = completer
        self.max_fix_rounds = max_fix_rounds

    def _metrics(self, st: RunState, t0: float, **extra: Any) -> dict:
        return {
            "stages_ms": dict(st.stages),
            "total_ms": int((time.perf_counter() - t0) * 1000),
            "tokens": {"input": st.input_tokens, "output": st.output_tokens},
            "cost_usd": estimate_cost_usd(self.settings, st.input_tokens, st.output_tokens),
            "cost_method": self.settings.cost_method,
            "fix_rounds": len(st.attempts),
            "backend": self.settings.backend,
            **extra,
        }

    async def run(self, task_id: str, spec: str, inject: object = None) -> dict:
        t0 = time.perf_counter()
        st = RunState()
        mode = normalize_mode(inject)
        claim = await self.tools.call_tool("notify", {"task_id": task_id, "status": "RUNNING"})
        if claim.get("ignored"):
            log.info("task %s already claimed (%s); skipping duplicate run", task_id, claim.get("status"))
            return {"task_id": task_id, "status": claim.get("status"), "duplicate": True}

        sandbox = self.sandbox_factory()
        try:
            with span("sub.pipeline", task_id=task_id):
                return await self._run(task_id, spec, mode, st, t0, sandbox)
        except Exception as e:  # any unexpected failure ends the task as FAILED
            log.exception("pipeline failed for %s", task_id)
            await self._safe_notify(task_id, "FAILED", metrics=self._metrics(st, t0, injected_bug=mode),
                                    error=f"{type(e).__name__}: {e}"[:1000])
            return {"task_id": task_id, "status": "FAILED", "error": str(e)}
        finally:
            await sandbox.close()

    async def _safe_notify(self, task_id: str, status: str, **kw: Any) -> None:
        try:
            await self.tools.call_tool("notify", {"task_id": task_id, "status": status, **kw})
        except Exception:
            log.exception("notify %s failed", status)

    async def _run(self, task_id: str, spec: str, mode: str | None, st: RunState, t0: float,
                   sandbox: SandboxRunner) -> dict:
        model = await self.model_factory()
        with span("sub.generate", task_id=task_id) as s:
            gen = await self.completer(model, prompts.GENERATOR_SYSTEM, prompts.generation_prompt(spec))
        st.stages["generate_ms"] += s["duration_ms"]
        st.add(gen)
        html = extract_html(gen.text)
        if mode:
            html = inject_bug(html, mode)
            add_event("fault_injected", mode=mode)

        validator = Validator(sandbox)
        report = None
        for round_no in range(0, self.max_fix_rounds + 1):
            with span("sub.validate", task_id=task_id, round=round_no) as s:
                report = await validator.validate(html)
            st.stages["validate_ms"] += s["duration_ms"]
            if report.ok:
                break
            if round_no == self.max_fix_rounds:
                break
            with span("sub.fix", task_id=task_id, round=round_no + 1) as s:
                fixed = await self.completer(model, prompts.FIXER_SYSTEM,
                                             prompts.fix_prompt(html, report.errors, round_no + 1))
            st.stages["fix_ms"] += s["duration_ms"]
            st.add(fixed)
            new_html = extract_html(fixed.text)
            attempt = {
                "round": round_no + 1,
                "errors": report.errors[:20],
                "tests": f"{report.tests_passed}/{report.tests_total}",
                "validate_ms": report.duration_ms,
                "fix_ms": s["duration_ms"],
                "tokens": {"input": fixed.input_tokens, "output": fixed.output_tokens},
                "changed": new_html != html,
                "injected_bug_removed": bool(mode) and "INJECTED-BUG" in html and "INJECTED-BUG" not in new_html,
            }
            st.attempts.append(attempt)
            await self.tools.call_tool("notify", {"task_id": task_id, "status": "FIXING", "attempt": attempt})
            html = new_html

        assert report is not None
        if not report.ok:
            metrics = self._metrics(st, t0, injected_bug=mode, last_validation=report.summary())
            await self.tools.call_tool("notify", {
                "task_id": task_id, "status": "FAILED", "metrics": metrics,
                "error": f"validation still failing after {self.max_fix_rounds} fix rounds: "
                         + "; ".join(report.errors[:5])})
            return {"task_id": task_id, "status": "FAILED", "metrics": metrics}

        with span("sub.upload", task_id=task_id) as s:
            up = await self.tools.call_tool("upload_artifact", {
                "task_id": task_id, "filename": "index.html", "content": html, "encoding": "utf-8"})
        st.stages["upload_ms"] += s["duration_ms"]

        browser_result: dict = {"ok": None, "skipped": self.browser is None}
        if self.browser is not None:
            with span("sub.browser", task_id=task_id) as s:
                try:
                    res = await self.browser.verify(up["url"])
                    shot = res.pop("screenshot_b64", None)
                    browser_result = res
                    if shot:
                        await self.tools.call_tool("upload_artifact", {
                            "task_id": task_id, "filename": "screenshot.png", "content": shot,
                            "encoding": "base64"})
                except Exception as e:  # bonus item: never fails the task
                    log.warning("browser check failed: %s", e)
                    browser_result = {"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}
            st.stages["browser_ms"] += s["duration_ms"]

        metrics = self._metrics(st, t0, injected_bug=mode, validation=report.summary(), browser=browser_result)
        done = await self.tools.call_tool("notify", {"task_id": task_id, "status": "SUCCEEDED", "metrics": metrics})
        return {"task_id": task_id, "status": "SUCCEEDED", "artifact_url": done.get("artifact_url") or up["url"],
                "metrics": metrics}
