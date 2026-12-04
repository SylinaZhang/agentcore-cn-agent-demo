"""Sandbox runners and the validator that drives them.

Production (AgentCore): ``CodeInterpreterSandbox`` -> custom Code Interpreter with network mode
SANDBOX and an execution role with no AWS permissions. Files are passed inline / via the S3 API,
never via S3 Files mounts (China-region constraint).
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from agents.common.config import REGION
from agents.common.telemetry import span

from .validation import (ValidationReport, build_rule_tests, build_static_check, errors_from_rule_results,
                         extract_result)

log = logging.getLogger(__name__)


@dataclass
class ExecResult:
    stdout: str
    stderr: str = ""
    exit_code: int = 0
    is_error: bool = False


class SandboxRunner(Protocol):
    async def run(self, code: str, language: str) -> ExecResult: ...
    async def run_command(self, command: str) -> ExecResult: ...
    async def close(self) -> None: ...


def collect_ci_stream(resp: dict) -> ExecResult:
    """Flatten an InvokeCodeInterpreter event stream into stdout/stderr."""
    out, err, code, is_error = [], [], 0, False
    for event in resp.get("stream", []):
        result = event.get("result") if isinstance(event, dict) else None
        if not result:
            for k in ("accessDeniedException", "validationException", "internalServerException",
                      "throttlingException", "resourceNotFoundException", "conflictException",
                      "serviceQuotaExceededException"):
                if isinstance(event, dict) and k in event:
                    is_error = True
                    err.append(f"{k}: {event[k].get('message', '')}")
            continue
        sc = result.get("structuredContent") or {}
        if sc:
            out.append(sc.get("stdout", "") or "")
            err.append(sc.get("stderr", "") or "")
            code = int(sc.get("exitCode", 0) or 0)
        else:
            for c in result.get("content", []):
                if c.get("type") == "text":
                    out.append(c.get("text", ""))
        is_error = is_error or bool(result.get("isError"))
    return ExecResult("".join(out), "".join(err), code, is_error)


class CodeInterpreterSandbox:
    """AgentCore Code Interpreter session (one per task)."""

    def __init__(self, identifier: str, region: str = REGION, client: Any = None,
                 session_timeout_seconds: int = 900) -> None:
        if not identifier:
            raise ValueError("CODE_INTERPRETER_ID is required (custom interpreter, network mode SANDBOX)")
        if client is None:
            from bedrock_agentcore.tools.code_interpreter_client import CodeInterpreter
            client = CodeInterpreter(region)
        self.client = client
        self.identifier = identifier
        self.timeout = session_timeout_seconds
        self._started = False

    async def _ensure(self) -> None:
        if not self._started:
            await asyncio.to_thread(self.client.start, identifier=self.identifier,
                                    session_timeout_seconds=self.timeout)
            self._started = True

    async def run(self, code: str, language: str) -> ExecResult:
        await self._ensure()
        resp = await asyncio.to_thread(self.client.execute_code, code, language, False)
        return collect_ci_stream(resp)

    async def run_command(self, command: str) -> ExecResult:
        await self._ensure()
        resp = await asyncio.to_thread(self.client.execute_command, command)
        return collect_ci_stream(resp)

    async def close(self) -> None:
        if self._started:
            try:
                await asyncio.to_thread(self.client.stop)
            finally:
                self._started = False


class LocalProcessSandbox:
    """DEV/TEST ONLY. Runs checks in a local subprocess (python -I / node) with a timeout.

    This is NOT an isolation boundary and is never used by the Runtime entrypoints; it exists so
    the validator templates can be exercised for real in unit tests.
    """

    def __init__(self, timeout: float = 30.0) -> None:
        self.timeout = timeout

    async def run(self, code: str, language: str) -> ExecResult:
        if "rm -rf" in code or "169.254.169.254" in code:
            raise PermissionError("refusing to run security probes outside the managed sandbox")
        suffix, cmd = {"python": (".py", ["python3", "-I"]), "javascript": (".js", ["node"])}[language]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "main" + suffix)
            with open(path, "w", encoding="utf-8") as f:
                f.write(code)
            proc = await asyncio.to_thread(subprocess.run, cmd + [path], capture_output=True, text=True,
                                           timeout=self.timeout, cwd=d, env={"PATH": os.environ.get("PATH", "")})
        return ExecResult(proc.stdout, proc.stderr, proc.returncode, proc.returncode != 0)

    async def run_command(self, command: str) -> ExecResult:
        raise NotImplementedError("shell commands are not supported by the local test sandbox")

    async def close(self) -> None:
        return None


class Validator:
    def __init__(self, sandbox: SandboxRunner, clock: Callable[[], float] = time.perf_counter) -> None:
        self.sandbox = sandbox
        self.clock = clock

    async def validate(self, html: str) -> ValidationReport:
        start = self.clock()
        stages: dict = {}
        with span("sandbox.static_check") as s1:
            r1 = await self.sandbox.run(build_static_check(html), "python")
        stages["static_ms"] = s1["duration_ms"]
        static = extract_result(r1.stdout)
        if static is None:
            return ValidationReport(False, [f"static check crashed: {(r1.stderr or r1.stdout)[-500:]}"],
                                    duration_ms=int((self.clock() - start) * 1000), stages=stages)
        errors = list(static["errors"])
        with span("sandbox.js_tests") as s2:
            r2 = await self.sandbox.run(build_rule_tests(static["scripts"]), "javascript")
        stages["js_ms"] = s2["duration_ms"]
        res = extract_result(r2.stdout)
        if res is None and (r2.stderr or r2.is_error):
            errors.append(f"JS harness error: {(r2.stderr or r2.stdout)[-500:]}")
        js_errors, passed, total = errors_from_rule_results(res)
        errors += js_errors
        return ValidationReport(ok=not errors, errors=errors, tests_passed=passed, tests_total=total,
                                duration_ms=int((self.clock() - start) * 1000), stages=stages)
