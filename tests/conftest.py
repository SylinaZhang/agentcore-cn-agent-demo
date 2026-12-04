"""Shared pytest fixtures. Unit tests never touch real AWS or the real LLM proxy."""
import os

import pytest

# Safe, fake defaults for unit tests. No real credentials anywhere.
_TEST_ENV = {
    "AWS_REGION": "cn-northwest-1",
    "AWS_DEFAULT_REGION": "cn-northwest-1",
    "AWS_ACCESS_KEY_ID": "testing",  # moto placeholder, not a real key
    "AWS_SECRET_ACCESS_KEY": "testing",  # moto placeholder, not a real key
    "AWS_SESSION_TOKEN": "testing",
    "LLM_BASE_URL": "https://llm-proxy.example.invalid/api/v1",
    "LLM_MODEL": "test-model",
    "TASKS_TABLE": "agent_tasks",
    "CONNECTIONS_TABLE": "ws_connections",
    "ARTIFACT_BUCKET": "test-artifacts",
}


def pytest_collection_modifyitems(config, items):
    if os.getenv("RUN_INTEGRATION") == "1":
        return
    skip = pytest.mark.skip(reason="integration test; set RUN_INTEGRATION=1 to run")
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _unit_env(monkeypatch, request):
    if "integration" in request.keywords:
        return
    for k, v in _TEST_ENV.items():
        monkeypatch.setenv(k, v)
    for k in ("AWS_PROFILE", "GATEWAY_URL", "SUB_AGENT_RUNTIME_ARN", "EVENTS_TOPIC_ARN"):
        monkeypatch.delenv(k, raising=False)
