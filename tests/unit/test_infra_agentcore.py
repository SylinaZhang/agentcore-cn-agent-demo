import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
from cfnlint.decode import cfn_yaml

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "infra/agentcore/template.yaml"


@pytest.fixture(scope="module")
def tpl():
    return cfn_yaml.load(str(TEMPLATE))


def test_cfn_lint_clean():
    exe = Path(sys.executable).with_name("cfn-lint")
    r = subprocess.run([str(exe), "--regions", "cn-northwest-1", "--", str(TEMPLATE)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_region_locked(tpl):
    assertion = tpl["Rules"]["NingxiaOnly"]["Assertions"][0]["Assert"]
    assert "cn-northwest-1" in json.dumps(assertion)


def test_no_iam_users_or_access_keys(tpl):
    types = {r["Type"] for r in tpl["Resources"].values()}
    assert not types & {"AWS::IAM::User", "AWS::IAM::AccessKey", "AWS::SecretsManager::Secret"}
    assert "AKIA" not in TEMPLATE.read_text()


def test_artifacts_bucket_private_and_tls_only(tpl):
    b = tpl["Resources"]["ArtifactsBucket"]["Properties"]
    assert all(b["PublicAccessBlockConfiguration"].values())
    stmt = tpl["Resources"]["ArtifactsBucketPolicy"]["Properties"]["PolicyDocument"]["Statement"][0]
    assert stmt["Effect"] == "Deny" and stmt["Condition"]["Bool"]["aws:SecureTransport"] == "false"


def test_websocket_connect_requires_iam(tpl):
    assert tpl["Resources"]["ConnectRoute"]["Properties"]["AuthorizationType"] == "AWS_IAM"


def test_sandbox_role_has_no_permissions(tpl):
    role = tpl["Resources"]["CodeInterpreterRole"]["Properties"]
    assert "ManagedPolicyArns" not in role
    stmts = [s for p in role["Policies"] for s in p["PolicyDocument"]["Statement"]]
    assert stmts == [{"Effect": "Deny", "Action": "*", "Resource": "*"}]


def test_runtime_roles_trust_agentcore_with_confused_deputy_guard(tpl):
    for name in ("MainRuntimeRole", "SubRuntimeRole"):
        st = tpl["Resources"][name]["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]
        assert st["Principal"] == {"Service": "bedrock-agentcore.amazonaws.com"}
        assert "aws:SourceAccount" in st["Condition"]["StringEquals"]


def test_identity_key_access_scoped_to_provider(tpl):
    stmts = tpl["Resources"]["RuntimeBasePolicy"]["Properties"]["PolicyDocument"]["Statement"]
    api = next(s for s in stmts if s["Sid"] == "LlmProxyApiKeyFromIdentity")
    assert api["Action"] == "bedrock-agentcore:GetResourceApiKey"
    assert "apikeycredentialprovider/${IdentityProviderName}" in json.dumps(api["Resource"])
    assert not any(s.get("Action") in ("*", "bedrock:*") for s in stmts)
    assert not any("bedrock:InvokeModel" in json.dumps(s) for s in stmts)  # no China-region Bedrock


def test_only_main_can_invoke_sub(tpl):
    main = json.dumps(tpl["Resources"]["MainRuntimeRole"]["Properties"]["Policies"])
    sub = json.dumps(tpl["Resources"]["SubRuntimeRole"]["Properties"]["Policies"])
    assert "runtime/${ProjectName}_sub*" in main and "InvokeAgentRuntime" not in sub


# ---------- AgentCore resource deployer (stubbed control plane) ----------
class Exc(Exception):
    pass


class StubControl:
    class exceptions:
        ResourceNotFoundException = Exc

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def call(**kw):
            self.calls.append((name, kw))
            if name.startswith("list_"):
                return {}
            if name == "get_api_key_credential_provider":
                return {"credentialProviderArn": "arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:token-vault/default/apikeycredentialprovider/overseas-bedrock-proxy"}
            if name == "create_code_interpreter":
                return {"codeInterpreterId": "gomoku_sandbox-abc"}
            if name == "create_browser":
                return {"browserId": "gomoku_browser-abc"}
            if name == "create_gateway":
                return {"gatewayId": "gomoku-gateway-abc"}
            if name == "create_agent_runtime":
                return {"agentRuntimeId": kw["agentRuntimeName"] + "-xyz"}
            if name == "get_gateway":
                return {"status": "READY", "gatewayUrl": "https://gomoku-gateway-abc.gateway.bedrock-agentcore.cn-northwest-1.amazonaws.com.cn/mcp",
                        "gatewayArn": "arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:gateway/gomoku-gateway-abc"}
            if name == "get_agent_runtime":
                return {"status": "READY", "agentRuntimeArn": f"arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:runtime/{kw['agentRuntimeId']}"}
            return {"status": "READY"}
        return call


OUTPUTS = {"TasksTableName": "agent_tasks", "ConnectionsTableName": "ws_connections",
           "CodeInterpreterRoleArn": "arn:aws-cn:iam::1:role/ci", "GatewayRoleArn": "arn:aws-cn:iam::1:role/gw",
           "GatewayToolsFunctionArn": "arn:aws-cn:lambda:cn-northwest-1:1:function:tools",
           "SubRuntimeRoleArn": "arn:aws-cn:iam::1:role/sub", "MainRuntimeRoleArn": "arn:aws-cn:iam::1:role/main",
           "WebSocketManagementEndpoint": "https://abc.execute-api.cn-northwest-1.amazonaws.com.cn/prod"}
LLM = {"base_url": "https://proxy.example.invalid/api/v1", "model": "us.anthropic.claude-sonnet-5-5"}


@pytest.fixture
def deployed(tmp_path, monkeypatch):
    from infra.agentcore import agentcore_resources as ar
    monkeypatch.setattr(ar, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(ar, "wait", lambda fn, **kw: fn())
    stub = StubControl()
    state = ar.AgentCoreDeployer(stub).deploy(OUTPUTS, "main:1", "sub:1", LLM)
    return stub, state, {n: kw for n, kw in stub.calls}, [c for c in stub.calls]


def test_deployer_uses_china_constraints(deployed):
    stub, state, by_name, calls = deployed
    names = [n for n, _ in calls]
    assert "get_api_key_credential_provider" in names
    assert not any("create_api_key" in n or "memory" in n or "harness" in n for n in names)
    assert by_name["create_code_interpreter"]["networkConfiguration"] == {"networkMode": "SANDBOX"}
    assert by_name["create_gateway"]["authorizerType"] == "AWS_IAM"
    runtimes = [kw for n, kw in calls if n == "create_agent_runtime"]
    assert [r["agentRuntimeName"] for r in runtimes] == ["gomoku_sub", "gomoku_main"]
    for r in runtimes:
        assert r["networkConfiguration"] == {"networkMode": "PUBLIC"}
        assert "authorizerConfiguration" not in r  # inbound stays AWS_IAM, no Cognito/JWT
        env = r["environmentVariables"]
        assert env["AWS_REGION"] == "cn-northwest-1" and env["LLM_BASE_URL"] == LLM["base_url"]
        assert not any(re.search(r"KEY|SECRET|PASSWORD|TOKEN", k) for k in env)
    main_env = runtimes[1]["environmentVariables"]
    assert main_env["SUB_AGENT_RUNTIME_ARN"].endswith("runtime/gomoku_sub-xyz")


def test_gateway_target_registers_exact_tools(deployed):
    _, _, by_name, _ = deployed
    tgt = by_name["create_gateway_target"]
    tools = tgt["targetConfiguration"]["mcp"]["lambda"]["toolSchema"]["inlinePayload"]
    assert sorted(t["name"] for t in tools) == ["dispatch_task", "get_task_status", "notify", "upload_artifact"]
    assert tgt["credentialProviderConfigurations"] == [{"credentialProviderType": "GATEWAY_IAM_ROLE"}]


def test_sub_runtime_resource_policy(deployed):
    _, _, by_name, _ = deployed
    pol = json.loads(by_name["put_resource_policy"]["policy"])
    allow, deny = pol["Statement"]
    assert allow["Principal"] == {"AWS": OUTPUTS["MainRuntimeRoleArn"]}
    assert deny["Effect"] == "Deny" and deny["Condition"]["ArnNotEquals"]["aws:PrincipalArn"] == OUTPUTS["MainRuntimeRoleArn"]


def test_runtime_env_rejects_secrets():
    from infra.agentcore.agentcore_resources import runtime_env
    with pytest.raises(ValueError):
        runtime_env(OUTPUTS, LLM, {"LLM_API_KEY": "sk-x"})


def test_deployer_refuses_other_region(monkeypatch):
    from infra.agentcore import agentcore_resources as ar
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    with pytest.raises(SystemExit):
        ar.main(["destroy"])


# ---------- images, scripts ----------
@pytest.mark.parametrize("df", ["Dockerfile.main", "Dockerfile.sub"])
def test_dockerfile_observability_and_no_secrets(df):
    text = (ROOT / "infra/agentcore" / df).read_text()
    assert 'CMD ["opentelemetry-instrument", "python"' in text
    assert "linux/arm64" in text and "USER 10001" in text
    assert not re.search(r"(?i)ENV .*(API_KEY|SECRET|PASSWORD|AWS_ACCESS_KEY)", text)


def test_adot_dependency():
    assert re.search(r"aws-opentelemetry-distro>=0\.18", (ROOT / "agents/requirements-agent.txt").read_text())


def test_deploy_scripts_region_and_key_guards():
    deploy = (ROOT / "infra/agentcore/deploy.sh").read_text()
    assert 'cn-northwest-1' in deploy
    for script in (deploy, (ROOT / "infra/eks/deploy.sh").read_text()):
        # IAM users are refused by default, allowed only with the explicit opt-in.
        assert '*":user/"*' in script and '"${ALLOW_IAM_USER_KEYS:-}" == "1"' in script and "exit 1" in script
    assert "enable_observability.py" in deploy
    destroy = (ROOT / "infra/agentcore/destroy.sh").read_text()
    assert "Type 'yes'" in destroy and "overseas-bedrock-proxy is NOT touched" in destroy


def test_transaction_search_policy():
    from infra.agentcore.enable_observability import transaction_search_policy
    p = transaction_search_policy("123456789012")["Statement"][0]
    assert p["Principal"] == {"Service": "xray.amazonaws.com"}
    assert all(r.startswith("arn:aws-cn:logs:cn-northwest-1:123456789012:") for r in p["Resource"])


def test_presign_ws(monkeypatch):
    import boto3
    from infra.agentcore.presign_ws import presign
    monkeypatch.delenv("ALLOW_IAM_USER_KEYS", raising=False)
    s = boto3.Session(aws_access_key_id="ASIATESTTEMPORARY", aws_secret_access_key="x",
                      aws_session_token="t", region_name="cn-northwest-1")
    url = presign("wss://abc.execute-api.cn-northwest-1.amazonaws.com.cn/prod", "sess-12345678", session=s)
    assert url.startswith("wss://") and "X-Amz-Signature=" in url and "session_id=sess-12345678" in url
    assert "cn-northwest-1%2Fexecute-api" in url
    lt = boto3.Session(aws_access_key_id="AKIAABCDEFGHIJKLMNOP", aws_secret_access_key="x", region_name="cn-northwest-1")
    with pytest.raises(SystemExit):
        presign("wss://abc.execute-api.cn-northwest-1.amazonaws.com.cn/prod", "s", session=lt)
    # Explicit opt-in allows IAM user keys on the operator machine.
    monkeypatch.setenv("ALLOW_IAM_USER_KEYS", "1")
    assert presign("wss://abc.execute-api.cn-northwest-1.amazonaws.com.cn/prod", "s", session=lt).startswith("wss://")


def test_runtime_env_forwards_price_overrides(monkeypatch):
    from infra.agentcore.agentcore_resources import runtime_env
    monkeypatch.delenv("PRICE_INPUT_PER_MTOK", raising=False)
    monkeypatch.delenv("PRICE_OUTPUT_PER_MTOK", raising=False)
    assert "PRICE_INPUT_PER_MTOK" not in runtime_env(OUTPUTS, LLM, {})
    monkeypatch.setenv("PRICE_INPUT_PER_MTOK", "0.5")
    monkeypatch.setenv("PRICE_OUTPUT_PER_MTOK", "1.5")
    env = runtime_env(OUTPUTS, LLM, {})
    assert env["PRICE_INPUT_PER_MTOK"] == "0.5" and env["PRICE_OUTPUT_PER_MTOK"] == "1.5"


# ---------- teardown completeness ----------
class _NotFound(Exception):
    response = {"Error": {"Code": "ResourceNotFoundException"}}


class _LogsStub:
    def __init__(self, deliveries, missing=()):
        self.pages = deliveries
        self.missing = set(missing)
        self.calls = []

    def describe_deliveries(self, **kw):
        i = int(kw.get("nextToken", 0))
        page = {"deliveries": self.pages[i]}
        if i + 1 < len(self.pages):
            page["nextToken"] = str(i + 1)
        return page

    def _rec(self, op, key):
        self.calls.append((op, key))
        if key in self.missing:
            raise _NotFound()

    def delete_delivery(self, id):
        self._rec("delivery", id)

    def delete_delivery_source(self, name):
        self._rec("source", name)

    def delete_delivery_destination(self, name):
        self._rec("destination", name)

    def delete_log_group(self, logGroupName):
        self._rec("group", logGroupName)


def test_delete_gateway_delivery_removes_everything_it_created():
    from infra.agentcore.agentcore_resources import delete_gateway_delivery
    logs = _LogsStub([[{"id": "d1", "deliverySourceName": "gw-1-logs"}, {"id": "other", "deliverySourceName": "x"}],
                      [{"id": "d2", "deliverySourceName": "gw-1-traces"}]],
                     missing={"gw-1-traces-dst"})  # already gone: must not raise
    delete_gateway_delivery(logs, "gw-1")
    assert ("delivery", "d1") in logs.calls and ("delivery", "d2") in logs.calls
    assert ("delivery", "other") not in logs.calls  # never touches unrelated deliveries
    assert {("source", "gw-1-logs"), ("source", "gw-1-traces"),
            ("destination", "gw-1-logs-dst"), ("destination", "gw-1-traces-dst")} <= set(logs.calls)


def test_demo_log_groups_from_state():
    from infra.agentcore.agentcore_resources import demo_log_groups
    state = {"main_runtime": {"id": "gomoku_main-A"}, "sub_runtime": {"id": "gomoku_sub-B"}, "gateway": {"id": "gw-1"}}
    assert demo_log_groups(state) == [
        "/aws/bedrock-agentcore/runtimes/gomoku_main-A-DEFAULT",
        "/aws/bedrock-agentcore/runtimes/gomoku_sub-B-DEFAULT",
        "/aws/vendedlogs/bedrock-agentcore/gateway/APPLICATION_LOGS/gw-1",
    ]
    assert demo_log_groups({}) == []


def test_destroy_scripts_cover_every_created_repo_and_log_group():
    eks_deploy = (ROOT / "infra/eks/deploy.sh").read_text()
    eks_destroy = (ROOT / "infra/eks/destroy.sh").read_text()
    for repo in set(re.findall(r"gomoku-eks-[a-z]+", eks_deploy)) & {"gomoku-eks-worker", "gomoku-eks-sandbox", "gomoku-eks-gvisor"}:
        assert repo in eks_destroy, repo
    assert "/aws/eks/${CLUSTER_NAME}/cluster" in eks_destroy
    ac_destroy = (ROOT / "infra/agentcore/destroy.sh").read_text()
    template = (ROOT / "infra/agentcore/template.yaml").read_text()
    for fn in re.findall(r'FunctionName: !Sub "\$\{ProjectName\}-([a-z-]+)"', template):
        assert fn in ac_destroy, fn
