"""Helpers for AgentCore Runtime invocation identifiers."""
from __future__ import annotations

import hashlib
import re

_SAFE = re.compile(r"[^A-Za-z0-9-]")


def runtime_session_id(session_id: str, prefix: str = "gomoku") -> str:
    """Deterministic runtimeSessionId (AgentCore requires >= 33 chars).

    One user chat session maps to one runtime session, hence one isolated microVM.
    """
    digest = hashlib.sha256(session_id.encode()).hexdigest()[:32]
    return f"{prefix}-{digest}"


def runtime_user_id(session_id: str) -> str:
    """runtimeUserId is required for SigV4 callers so the Runtime can mint a workload access
    token (needed to read the API key from AgentCore Identity)."""
    return _SAFE.sub("-", session_id)[:128] or "anonymous"
