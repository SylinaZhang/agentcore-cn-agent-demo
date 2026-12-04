"""Create / update / delete the AgentCore resources (cn-northwest-1 only).

Generated for the operator to run via deploy.sh / destroy.sh. Uses the operator's IAM *role*
credentials (SSO / assumed role); never IAM-user access keys. Resources:

  Code Interpreter  gomoku_sandbox_nr network mode SANDBOX, NO execution role (a role, even Deny *, is served via IMDS)
  Browser           gomoku_browser   PUBLIC (must load the S3 presigned game URL)
  Gateway           gomoku-gateway   MCP, inbound AWS_IAM, Lambda target "game-tools"
  Runtime           gomoku_sub       container, PUBLIC network, inbound AWS_IAM (default),
                                     resource policy: only the Main Agent role may invoke
  Runtime           gomoku_main      container, PUBLIC network, inbound AWS_IAM (default)
  Identity          overseas-bedrock-proxy  pre-existing API key provider; only VERIFIED here,
                                     the key itself is never read or written by this script.

Not used (not available in China regions / out of scope): Memory, Harness, Policy, Evaluations.

Usage:
  python -m infra.agentcore.agentcore_resources deploy --stack-outputs outputs.json --main-image URI --sub-image URI
  python -m infra.agentcore.agentcore_resources destroy
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import boto3

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from agents.common.config import IDENTITY_PROVIDER_NAME, REGION  # noqa: E402
from agents.common.gateway import TOOL_TARGET  # noqa: E402
from agents.lambdas.gateway_tools import TOOL_SCHEMAS  # noqa: E402

STATE = Path(__file__).with_name(".state.json")


def _ignore_missing(fn, **kwargs) -> None:
    """Call a delete API; an already-deleted resource is not an error."""
    try:
        fn(**kwargs)
    except Exception as e:  # botocore ClientError or a stub's exception
        code = getattr(e, "response", {}).get("Error", {}).get("Code", "")
        if code not in ("ResourceNotFoundException", "NotFoundException"):
            raise


def delete_gateway_delivery(logs: Any, gateway_id: str) -> None:
    """Undo enable_observability.enable_gateway_delivery: deliveries, sources, destinations."""
    sources = (f"{gateway_id}-logs", f"{gateway_id}-traces")
    token = None
    while True:
        page = logs.describe_deliveries(**({"nextToken": token} if token else {}))
        for d in page.get("deliveries", []):
            if d.get("deliverySourceName") in sources:
                _ignore_missing(logs.delete_delivery, id=d["id"])
        token = page.get("nextToken")
        if not token:
            break
    for name in sources:
        _ignore_missing(logs.delete_delivery_source, name=name)
    for name in (f"{gateway_id}-logs-dst", f"{gateway_id}-traces-dst"):
        _ignore_missing(logs.delete_delivery_destination, name=name)


def demo_log_groups(state: dict) -> list[str]:
    """Log groups created by the runtimes and the gateway delivery (Lambda groups: destroy.sh)."""
    groups = [f"/aws/bedrock-agentcore/runtimes/{state[k]['id']}-DEFAULT"
              for k in ("main_runtime", "sub_runtime") if state.get(k)]
    if state.get("gateway"):
        groups.append(f"/aws/vendedlogs/bedrock-agentcore/gateway/APPLICATION_LOGS/{state['gateway']['id']}")
    return groups
PROJECT = os.getenv("PROJECT_NAME", "gomoku")
NAMES = {
    "ci": f"{PROJECT}_sandbox_nr",  # _nr: no execution role (IMDS then serves no credentials at all)
    "browser": f"{PROJECT}_browser",
    "gateway": f"{PROJECT}-gateway",
    "sub": f"{PROJECT}_sub",
    "main": f"{PROJECT}_main",
}


def _assert_region() -> None:
    region = os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION") or REGION
    if region != REGION:
        raise SystemExit(f"refusing to run outside {REGION} (got {region})")


def load_state() -> dict:
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save_state(state: dict) -> None:
    STATE.write_text(json.dumps(state, indent=2))


def wait(fn, ready=("READY", "ACTIVE"), failed=("FAILED", "CREATE_FAILED", "UPDATE_FAILED"), timeout=900) -> dict:
    deadline = time.time() + timeout
    while True:
        res = fn()
        status = res.get("status")
        if status in ready:
            return res
        if status in failed:
            raise RuntimeError(f"resource failed: {res.get('failureReason') or res.get('statusReasons')}")
        if time.time() > deadline:
            raise TimeoutError(f"timed out waiting, last status {status}")
        time.sleep(5)


def runtime_env(outputs: dict, llm: dict, extra: dict) -> dict:
    """Runtime environment variables. Configuration only - no secrets, no keys."""
    env = {
        "AWS_REGION": REGION,
        "LLM_BASE_URL": llm["base_url"],
        "LLM_MODEL": llm["model"],
        "TASKS_TABLE": outputs["TasksTableName"],
        "CONNECTIONS_TABLE": outputs["ConnectionsTableName"],
        "AGENT_BACKEND": "agentcore",
        "UNIFIED_TRACES_DESTINATION_ENABLED": "true",
        "OTEL_RESOURCE_ATTRIBUTES": f"deployment.environment.name=poc,project={PROJECT}",
    }
    env.update(extra)
    # Optional cost-estimate unit prices (USD per 1M tokens) for the customer's own model.
    for price_var in ("PRICE_INPUT_PER_MTOK", "PRICE_OUTPUT_PER_MTOK"):
        if os.environ.get(price_var):
            env[price_var] = os.environ[price_var]
    for k, v in env.items():
        if any(s in k.upper() for s in ("KEY", "SECRET", "PASSWORD", "TOKEN")):
            raise ValueError(f"refusing to put {k} into runtime environment")
        if not isinstance(v, str):
            raise ValueError(f"{k} must be a string")
    return env


def gateway_tool_schema() -> list[dict]:
    return [{"name": t["name"], "description": t["description"], "inputSchema": t["inputSchema"]} for t in TOOL_SCHEMAS]


def sub_runtime_policy(sub_arn: str, main_role_arn: str) -> dict:
    return {
        "Version": "2012-10-17",
        "Statement": [
            {"Sid": "AllowMainAgentOnly", "Effect": "Allow", "Principal": {"AWS": main_role_arn},
             "Action": "bedrock-agentcore:InvokeAgentRuntime", "Resource": sub_arn},
            {"Sid": "DenyEveryoneElse", "Effect": "Deny", "Principal": "*",
             "Action": "bedrock-agentcore:InvokeAgentRuntime", "Resource": sub_arn,
             "Condition": {"ArnNotEquals": {"aws:PrincipalArn": main_role_arn}}},
        ],
    }


class AgentCoreDeployer:
    def __init__(self, control: Any = None, logs: Any = None) -> None:
        self.c = control or boto3.client("bedrock-agentcore-control", region_name=REGION)
        self._logs = logs

    @property
    def logs(self) -> Any:
        if self._logs is None:
            self._logs = boto3.client("logs", region_name=REGION)
        return self._logs

    # ---- identity (verify only) ---------------------------------------------------------
    def verify_identity_provider(self) -> str:
        resp = self.c.get_api_key_credential_provider(name=IDENTITY_PROVIDER_NAME)
        return resp.get("credentialProviderArn", IDENTITY_PROVIDER_NAME)

    # ---- built-in tools -------------------------------------------------------------------
    def ensure_code_interpreter(self, role_arn: str) -> str:
        for ci in self.c.list_code_interpreters(type="CUSTOM").get("codeInterpreterSummaries", []):
            if ci.get("name") == NAMES["ci"]:
                return ci["codeInterpreterId"]
        resp = self.c.create_code_interpreter(
            name=NAMES["ci"], description="Gomoku validation sandbox (no network, no AWS role at all)",
            networkConfiguration={"networkMode": "SANDBOX"})
        cid = resp["codeInterpreterId"]
        wait(lambda: self.c.get_code_interpreter(codeInterpreterId=cid))
        return cid

    def ensure_browser(self) -> str:
        for b in self.c.list_browsers(type="CUSTOM").get("browserSummaries", []):
            if b.get("name") == NAMES["browser"]:
                return b["browserId"]
        resp = self.c.create_browser(name=NAMES["browser"], description="Gomoku acceptance browser",
                                     networkConfiguration={"networkMode": "PUBLIC"})
        bid = resp["browserId"]
        wait(lambda: self.c.get_browser(browserId=bid))
        return bid

    # ---- gateway --------------------------------------------------------------------------
    def ensure_gateway(self, role_arn: str, tools_lambda_arn: str) -> dict:
        gw = next((g for g in self.c.list_gateways().get("items", []) if g.get("name") == NAMES["gateway"]), None)
        if gw is None:
            gw = self.c.create_gateway(
                name=NAMES["gateway"], description="Gomoku tools (dispatch/status/upload/notify)",
                roleArn=role_arn, protocolType="MCP", authorizerType="AWS_IAM",
                protocolConfiguration={"mcp": {"supportedVersions": ["2025-06-18", "2025-03-26"],
                                               "instructions": "Game task tools. Only these tools exist."}})
        gid = gw["gatewayId"]
        gw = wait(lambda: self.c.get_gateway(gatewayIdentifier=gid))
        targets = self.c.list_gateway_targets(gatewayIdentifier=gid).get("items", [])
        target_cfg = {"mcp": {"lambda": {"lambdaArn": tools_lambda_arn,
                                         "toolSchema": {"inlinePayload": gateway_tool_schema()}}}}
        creds = [{"credentialProviderType": "GATEWAY_IAM_ROLE"}]
        existing = next((t for t in targets if t.get("name") == TOOL_TARGET), None)
        if existing:
            self.c.update_gateway_target(gatewayIdentifier=gid, targetId=existing["targetId"], name=TOOL_TARGET,
                                         targetConfiguration=target_cfg, credentialProviderConfigurations=creds)
        else:
            self.c.create_gateway_target(gatewayIdentifier=gid, name=TOOL_TARGET, targetConfiguration=target_cfg,
                                         credentialProviderConfigurations=creds)
        return {"id": gid, "url": gw["gatewayUrl"], "arn": gw["gatewayArn"]}

    # ---- runtimes -------------------------------------------------------------------------
    def ensure_runtime(self, name: str, image: str, role_arn: str, env: dict) -> dict:
        kwargs = dict(
            agentRuntimeArtifact={"containerConfiguration": {"containerUri": image}},
            roleArn=role_arn,
            networkConfiguration={"networkMode": "PUBLIC"},
            protocolConfiguration={"serverProtocol": "HTTP"},
            lifecycleConfiguration={"idleRuntimeSessionTimeout": 900, "maxLifetime": 3600},
            environmentVariables=env,
            # No authorizerConfiguration: inbound auth stays AWS_IAM (SigV4). Cognito is not used.
        )
        found = next((r for r in self.c.list_agent_runtimes().get("agentRuntimes", [])
                      if r.get("agentRuntimeName") == name), None)
        if found:
            rid = found["agentRuntimeId"]
            self.c.update_agent_runtime(agentRuntimeId=rid, **kwargs)
        else:
            rid = self.c.create_agent_runtime(agentRuntimeName=name, **kwargs)["agentRuntimeId"]
        rt = wait(lambda: self.c.get_agent_runtime(agentRuntimeId=rid))
        return {"id": rid, "arn": rt["agentRuntimeArn"]}

    def restrict_sub_runtime(self, sub_arn: str, main_role_arn: str) -> None:
        self.c.put_resource_policy(resourceArn=sub_arn, policy=json.dumps(sub_runtime_policy(sub_arn, main_role_arn)))

    # ---- orchestration --------------------------------------------------------------------
    def deploy(self, outputs: dict, main_image: str, sub_image: str, llm: dict) -> dict:
        state = load_state()
        state["identity_provider"] = self.verify_identity_provider()
        state["code_interpreter_id"] = self.ensure_code_interpreter(outputs["CodeInterpreterRoleArn"])
        state["browser_id"] = self.ensure_browser()
        state["gateway"] = self.ensure_gateway(outputs["GatewayRoleArn"], outputs["GatewayToolsFunctionArn"])
        save_state(state)
        sub_env = runtime_env(outputs, llm, {
            "GATEWAY_URL": state["gateway"]["url"],
            "CODE_INTERPRETER_ID": state["code_interpreter_id"],
            "BROWSER_ID": state["browser_id"],
            "OTEL_SERVICE_NAME": "gomoku-sub-agent",
        })
        state["sub_runtime"] = self.ensure_runtime(NAMES["sub"], sub_image, outputs["SubRuntimeRoleArn"], sub_env)
        self.restrict_sub_runtime(state["sub_runtime"]["arn"], outputs["MainRuntimeRoleArn"])
        save_state(state)
        main_env = runtime_env(outputs, llm, {
            "GATEWAY_URL": state["gateway"]["url"],
            "SUB_AGENT_RUNTIME_ARN": state["sub_runtime"]["arn"],
            "WS_MANAGEMENT_ENDPOINT": outputs["WebSocketManagementEndpoint"],
            "OTEL_SERVICE_NAME": "gomoku-main-agent",
        })
        state["main_runtime"] = self.ensure_runtime(NAMES["main"], main_image, outputs["MainRuntimeRoleArn"], main_env)
        save_state(state)
        return state

    def destroy(self) -> None:
        state = load_state()
        for key in ("main_runtime", "sub_runtime"):
            if state.get(key):
                try:
                    self.c.delete_agent_runtime(agentRuntimeId=state[key]["id"])
                except self.c.exceptions.ResourceNotFoundException:
                    pass
        gw = state.get("gateway")
        if gw:
            # Log/trace deliveries first: they reference the gateway as their source.
            delete_gateway_delivery(self.logs, gw["id"])
            for t in self.c.list_gateway_targets(gatewayIdentifier=gw["id"]).get("items", []):
                self.c.delete_gateway_target(gatewayIdentifier=gw["id"], targetId=t["targetId"])
            time.sleep(5)
            self.c.delete_gateway(gatewayIdentifier=gw["id"])
        if state.get("browser_id"):
            self.c.delete_browser(browserId=state["browser_id"])
        if state.get("code_interpreter_id"):
            self.c.delete_code_interpreter(codeInterpreterId=state["code_interpreter_id"])
        for group in demo_log_groups(state):
            _ignore_missing(self.logs.delete_log_group, logGroupName=group)
        # The Identity provider overseas-bedrock-proxy is owned by the customer and is NOT deleted.
        if STATE.exists():
            STATE.unlink()


def main(argv: list[str]) -> None:
    _assert_region()
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("deploy")
    d.add_argument("--stack-outputs", required=True)
    d.add_argument("--main-image", required=True)
    d.add_argument("--sub-image", required=True)
    sub.add_parser("destroy")
    args = ap.parse_args(argv)
    dep = AgentCoreDeployer()
    if args.cmd == "deploy":
        outputs = json.loads(Path(args.stack_outputs).read_text())
        llm = {"base_url": os.environ["LLM_BASE_URL"], "model": os.environ["LLM_MODEL"]}
        state = dep.deploy(outputs, args.main_image, args.sub_image, llm)
        print(json.dumps({"main_runtime_arn": state["main_runtime"]["arn"],
                          "sub_runtime_arn": state["sub_runtime"]["arn"],
                          "gateway_url": state["gateway"]["url"]}, indent=2))
    else:
        dep.destroy()


if __name__ == "__main__":
    main(sys.argv[1:])
