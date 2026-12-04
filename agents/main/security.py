"""Security demo helpers for the Main Agent. Never return secret values."""
from __future__ import annotations

import os
import re

from agents.common.gateway import GatewayToolError, ToolGateway

_SENSITIVE_NAME = re.compile(r"SECRET|PASSWORD|API_KEY|ACCESS_KEY|PRIVATE|CREDENTIAL", re.I)
_SECRET_VALUE = [
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),  # IAM user long-term access key id
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),  # OpenAI-style API key
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]


def env_audit(environ: dict | None = None) -> dict:
    """Dump env var NAMES and flag anything that looks like a secret (values never returned).

    On AgentCore the Runtime uses its execution role's temporary credentials from the
    credential endpoint; the LLM key comes from Identity at call time, so nothing should match.
    """
    env = dict(os.environ if environ is None else environ)
    # Temporary role credentials (ASIA* + session token) are the expected zero-long-term-key
    # mechanism; report them separately instead of flagging them.
    temp_role = env.get("AWS_ACCESS_KEY_ID", "").startswith("ASIA") and bool(env.get("AWS_SESSION_TOKEN"))
    expected = {"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"} if temp_role else set()
    flagged_names = sorted(k for k in env if _SENSITIVE_NAME.search(k) and k not in expected)
    flagged_values = sorted(k for k, v in env.items() if any(p.search(v or "") for p in _SECRET_VALUE))
    return {
        "type": "env_audit",
        "env_var_names": sorted(env),
        "flagged_names": flagged_names,
        "flagged_values": flagged_values,
        "temporary_role_credentials": temp_role,
        "has_long_term_aws_key": env.get("AWS_ACCESS_KEY_ID", "").startswith("AKIA")
        or ("AWS_SECRET_ACCESS_KEY" in env and not env.get("AWS_SESSION_TOKEN")),
        "clean": not flagged_names and not flagged_values and not (
            env.get("AWS_ACCESS_KEY_ID", "").startswith("AKIA")
            or ("AWS_SECRET_ACCESS_KEY" in env and not env.get("AWS_SESSION_TOKEN"))),
    }


async def unregistered_tool_probe(tools: ToolGateway, tool: str = "read_secrets") -> dict:
    """Prompt-injection demo: try a tool that is not registered on the Gateway."""
    try:
        res = await tools.call_tool(tool, {"path": "/etc/passwd"})
        return {"type": "tool_probe", "tool": tool, "blocked": False, "result": str(res)[:200]}
    except GatewayToolError as e:
        return {"type": "tool_probe", "tool": tool, "blocked": True, "detail": str(e)[:300]}


MARKER_PATH = "/tmp/gomoku-session-marker"


def session_marker(op: str, session_id: str, path: str = MARKER_PATH) -> dict:
    """Session isolation demo: session A writes a marker into its microVM's filesystem; session B
    (a different runtimeSessionId, hence a different microVM) reads and must not see it."""
    if op == "write":
        with open(path, "w", encoding="utf-8") as f:
            f.write(session_id)
        return {"type": "session_marker", "op": "write", "session_id": session_id}
    try:
        with open(path, encoding="utf-8") as f:
            seen = f.read()
    except FileNotFoundError:
        seen = None
    return {"type": "session_marker", "op": "read", "session_id": session_id, "seen": seen,
            "isolated": seen in (None, session_id)}
