"""LLM proxy API key retrieval from AgentCore Identity.

The key is fetched at runtime from the API-key credential provider ``overseas-bedrock-proxy``
(cn-northwest-1) using the Runtime's workload access token. It lives only in process memory
(short TTL cache), is wrapped so it never appears in repr/logs, and is never written to env,
files or images.
"""
from __future__ import annotations

import asyncio
import os
import time
from typing import Any, Callable, Protocol

from .config import IDENTITY_PROVIDER_NAME, REGION


class SecretStr:
    """Minimal secret wrapper: repr/str never reveal the value."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not value:
            raise ValueError("empty secret")
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "SecretStr('***')"

    __str__ = __repr__


class ApiKeyProvider(Protocol):
    async def get_api_key(self) -> SecretStr: ...


def _default_identity_client(region: str) -> Any:
    from bedrock_agentcore.services.identity import IdentityClient

    return IdentityClient(region)


def _context_workload_token() -> str | None:
    try:
        from bedrock_agentcore.runtime.context import BedrockAgentCoreContext

        return BedrockAgentCoreContext.get_workload_access_token()
    except Exception:  # pragma: no cover - SDK missing
        return None


class IdentityApiKeyProvider:
    """Fetch the proxy API key from AgentCore Identity.

    Workload access token resolution:
    1. AgentCore Runtime injects it per request (requires the caller to pass runtimeUserId).
    2. Outside Runtime (EKS pods via IRSA, Lambda), exchange the caller's IAM role credentials
       for a token with GetWorkloadAccessTokenForUserId on a pre-created workload identity
       (WORKLOAD_IDENTITY_NAME). No long-term keys are involved in either path.
    """

    def __init__(
        self,
        provider_name: str = IDENTITY_PROVIDER_NAME,
        region: str = REGION,
        ttl_seconds: float = 300.0,
        client_factory: Callable[[str], Any] = _default_identity_client,
        token_getter: Callable[[], str | None] = _context_workload_token,
        workload_name: str | None = None,
        user_id: str | None = None,
    ) -> None:
        self.provider_name = provider_name
        self.region = region
        self.ttl_seconds = ttl_seconds
        self._client_factory = client_factory
        self._token_getter = token_getter
        self._workload_name = workload_name or os.getenv("WORKLOAD_IDENTITY_NAME")
        self._user_id = user_id or os.getenv("WORKLOAD_USER_ID", "system")
        self._client: Any = None
        self._cached: SecretStr | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    def _get_client(self) -> Any:
        if self._client is None:
            self._client = self._client_factory(self.region)
        return self._client

    def _workload_token(self) -> str:
        token = self._token_getter()
        if token:
            return token
        if not self._workload_name:
            raise RuntimeError(
                "no workload access token in request context; invoke the Runtime with "
                "runtimeUserId, or set WORKLOAD_IDENTITY_NAME outside AgentCore Runtime"
            )
        resp = self._get_client().get_workload_access_token_for_user_id(
            workloadName=self._workload_name, userId=self._user_id
        )
        return resp["workloadAccessToken"]

    async def get_api_key(self) -> SecretStr:
        async with self._lock:
            now = time.monotonic()
            if self._cached is not None and now < self._expires_at:
                return self._cached
            token = self._workload_token()
            key = await self._get_client().get_api_key(
                provider_name=self.provider_name, agent_identity_token=token
            )
            self._cached = SecretStr(key)
            self._expires_at = now + self.ttl_seconds
            return self._cached

    def invalidate(self) -> None:
        """Drop the cached key (e.g. after a 401 from the proxy, to pick up a rotated key)."""
        self._cached = None
        self._expires_at = 0.0


class StaticApiKeyProvider:
    """Test-only provider. Never wired in production entrypoints."""

    def __init__(self, value: str) -> None:
        self._secret = SecretStr(value)

    async def get_api_key(self) -> SecretStr:
        return self._secret
