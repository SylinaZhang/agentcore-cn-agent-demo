"""Runtime configuration.

Rules enforced here:
- Every AWS resource and SDK call uses cn-northwest-1 (Ningxia). Any other region is rejected.
- LLM parameters come only from the env vars LLM_BASE_URL and LLM_MODEL.
- The LLM API key never comes from config: it is fetched at runtime from the AgentCore
  Identity credential provider ``overseas-bedrock-proxy`` (see credentials.py).
- No secret of any kind is read from the environment.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from urllib.parse import urlparse

REGION = "cn-northwest-1"
PARTITION = "aws-cn"
IDENTITY_PROVIDER_NAME = "overseas-bedrock-proxy"

TASK_TIMEOUT_SECONDS = 600  # 10 minutes
MAX_FIX_ROUNDS = 3  # max self-repair rounds
PRESIGNED_URL_TTL_SECONDS = 24 * 3600  # 24h presigned URL

# Env var names that would indicate someone is trying to inject a secret via env.
_FORBIDDEN_ENV = ("LLM_API_KEY", "OPENAI_API_KEY", "API_KEY")


class ConfigError(ValueError):
    """Raised on invalid or unsafe configuration."""


def assert_region(region: str | None) -> str:
    """Return the fixed region, rejecting anything other than cn-northwest-1."""
    if region and region != REGION:
        raise ConfigError(f"region must be {REGION}, got {region!r}")
    return REGION


@dataclass(frozen=True)
class Settings:
    region: str
    llm_base_url: str
    llm_model: str
    tasks_table: str = "agent_tasks"
    connections_table: str = "ws_connections"
    artifact_bucket: str = ""
    events_topic_arn: str = ""
    gateway_url: str = ""
    sub_agent_runtime_arn: str = ""
    main_agent_runtime_arn: str = ""
    code_interpreter_id: str = ""
    browser_id: str = ""
    ws_management_endpoint: str = ""
    backend: str = "agentcore"  # "agentcore" | "eks"
    llm_timeout_seconds: float = 180.0
    llm_max_tokens: int = 16000
    # Cost estimate inputs (USD per 1M tokens). Calculation method, not a measured bill.
    price_input_per_mtok: float = 2.0
    price_output_per_mtok: float = 10.0
    extra: dict = field(default_factory=dict)

    @property
    def cost_method(self) -> str:
        return (
            f"tokens x unit price (input ${self.price_input_per_mtok}/MTok, "
            f"output ${self.price_output_per_mtok}/MTok; override via PRICE_INPUT_PER_MTOK / "
            "PRICE_OUTPUT_PER_MTOK)"
        )


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    return float(raw) if raw not in (None, "") else default


def load_settings() -> Settings:
    region = assert_region(os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION"))

    for name in _FORBIDDEN_ENV:
        if os.getenv(name):
            raise ConfigError(
                f"{name} must not be set: the API key is fetched from AgentCore Identity "
                f"provider {IDENTITY_PROVIDER_NAME}"
            )

    base_url = os.getenv("LLM_BASE_URL", "").strip()
    model = os.getenv("LLM_MODEL", "").strip()
    if not base_url or not model:
        raise ConfigError("LLM_BASE_URL and LLM_MODEL are required")
    parsed = urlparse(base_url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ConfigError("LLM_BASE_URL must be an https URL")
    if parsed.username or parsed.password or parsed.query:
        raise ConfigError("LLM_BASE_URL must not carry credentials or query parameters")

    backend = os.getenv("AGENT_BACKEND", "agentcore")
    if backend not in ("agentcore", "eks"):
        raise ConfigError("AGENT_BACKEND must be agentcore or eks")

    return Settings(
        region=region,
        llm_base_url=base_url.rstrip("/"),
        llm_model=model,
        tasks_table=os.getenv("TASKS_TABLE", "agent_tasks"),
        connections_table=os.getenv("CONNECTIONS_TABLE", "ws_connections"),
        artifact_bucket=os.getenv("ARTIFACT_BUCKET", ""),
        events_topic_arn=os.getenv("EVENTS_TOPIC_ARN", ""),
        gateway_url=os.getenv("GATEWAY_URL", ""),
        sub_agent_runtime_arn=os.getenv("SUB_AGENT_RUNTIME_ARN", ""),
        main_agent_runtime_arn=os.getenv("MAIN_AGENT_RUNTIME_ARN", ""),
        code_interpreter_id=os.getenv("CODE_INTERPRETER_ID", ""),
        browser_id=os.getenv("BROWSER_ID", ""),
        ws_management_endpoint=os.getenv("WS_MANAGEMENT_ENDPOINT", ""),
        backend=backend,
        llm_timeout_seconds=_float_env("LLM_TIMEOUT_SECONDS", 180.0),
        llm_max_tokens=int(_float_env("LLM_MAX_TOKENS", 16000)),
        price_input_per_mtok=_float_env("PRICE_INPUT_PER_MTOK", 2.0),
        price_output_per_mtok=_float_env("PRICE_OUTPUT_PER_MTOK", 10.0),
    )
