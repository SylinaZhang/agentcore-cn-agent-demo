import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from agents.eks.dispatch import SqsDispatcher
from agents.eks.events import consume
from agents.eks.sandbox_k8s import K8sJobSandbox, job_manifest
from agents.eks.worker import handle_message
from agents.sub.validation import RESULT_MARKER
from tests.unit.fakes import RecordingPusher

ROOT = Path(__file__).resolve().parents[2]
MANIFESTS = sorted((ROOT / "infra/eks/manifests").glob("*.yaml"))


def docs():
    out = []
    for f in MANIFESTS:
        out += [(f.name, d) for d in yaml.safe_load_all(f.read_text()) if d]
    return out


class NotifyGateway:
    def __init__(self):
        self.calls = []

    async def call_tool(self, name, args):
        self.calls.append((name, args))
        return {}


async def test_sqs_dispatch(aws):
    q = aws["sqs"].create_queue(QueueName="gomoku-eks-tasks")["QueueUrl"]
    d = SqsDispatcher(q, NotifyGateway(), sqs=aws["sqs"])
    d.start("t-1", "五子棋", "sess-1", "logic")
    await d.drain()
    body = json.loads(aws["sqs"].receive_message(QueueUrl=q)["Messages"][0]["Body"])
    assert body == {"type": "generate", "task_id": "t-1", "spec": "五子棋", "session_id": "sess-1", "inject_bug": "logic"}


async def test_sqs_dispatch_failure_marks_failed():
    class BadSqs:
        def send_message(self, **kw):
            raise ConnectionError("down")
    gw = NotifyGateway()
    d = SqsDispatcher("https://sqs.cn-northwest-1.amazonaws.com.cn/1/q", gw, sqs=BadSqs())
    d.start("t-1", "x", "s", None)
    await d.drain()
    assert gw.calls[0][1]["status"] == "FAILED"


def test_sqs_dispatch_region_guard():
    with pytest.raises(ValueError):
        SqsDispatcher("https://sqs.us-east-1.amazonaws.com/1/q", NotifyGateway(), sqs=object())


async def test_worker_handle_message():
    class P:
        async def run(self, task_id, spec, inject):
            return {"task_id": task_id, "spec": spec, "inject": inject}
    out = await handle_message(P(), json.dumps({"type": "generate", "task_id": "t", "spec": "s", "inject_bug": None}))
    assert out == {"task_id": "t", "spec": "s", "inject": None}
    assert (await handle_message(P(), json.dumps({"type": "other"}))) == {"ignored": True}


async def test_events_consumer_unwraps_sns_and_is_idempotent(aws):
    q = aws["sqs"].create_queue(QueueName="gomoku-eks-events")["QueueUrl"]
    ev = {"task_id": "t", "session_id": "s", "status": "SUCCEEDED"}
    for _ in range(2):  # duplicate delivery
        aws["sqs"].send_message(QueueUrl=q, MessageBody=json.dumps({"TopicArn": "arn", "Message": json.dumps(ev)}))
    seen = []

    class A:
        async def on_task_event(self, e):
            seen.append(e)
    assert await consume(A(), aws["sqs"], q, once=True) == 2
    assert seen == [ev, ev]  # MainAgent.on_task_event dedupes via DynamoDB claim (tested elsewhere)


# ---------- K8s Job sandbox ----------
class FakeK8s:
    def __init__(self, logs, failed=False):
        self.logs, self.failed, self.created, self.deleted = logs, failed, [], []

    def create_namespaced_config_map(self, ns, body):
        self.created.append(("cm", ns, body))

    def create_namespaced_job(self, ns, body):
        self.created.append(("job", ns, body))

    def read_namespaced_job_status(self, name, ns):
        return SimpleNamespace(status=SimpleNamespace(succeeded=0 if self.failed else 1, failed=1 if self.failed else 0))

    def list_namespaced_pod(self, ns, label_selector):
        return SimpleNamespace(items=[SimpleNamespace(metadata=SimpleNamespace(name="pod-1"))])

    def read_namespaced_pod_log(self, name, ns):
        return self.logs

    def delete_namespaced_job(self, name, ns, propagation_policy):
        self.deleted.append(("job", name))

    def delete_namespaced_config_map(self, name, ns):
        self.deleted.append(("cm", name))


async def test_k8s_sandbox_runs_job_and_cleans_up():
    k = FakeK8s(RESULT_MARKER + '{"errors": []}')
    sb = K8sJobSandbox("runner:1", batch=k, core=k, poll_s=0)
    r = await sb.run("print(1)", "python")
    assert r.stdout.endswith('{"errors": []}') and not r.is_error
    kinds = [c[0] for c in k.created]
    assert kinds == ["cm", "job"] and k.created[1][1] == "gomoku-sandbox"
    assert {d[0] for d in k.deleted} == {"job", "cm"}


async def test_k8s_sandbox_failure():
    k = FakeK8s("Traceback", failed=True)
    r = await K8sJobSandbox("runner:1", batch=k, core=k, poll_s=0).run("x", "javascript")
    assert r.is_error and r.exit_code == 1


def test_job_manifest_hardening():
    spec = job_manifest("sbx-1", "img", "python")["spec"]["template"]["spec"]
    c = spec["containers"][0]
    assert spec["runtimeClassName"] == "gvisor" and spec["automountServiceAccountToken"] is False
    assert spec["securityContext"]["runAsNonRoot"] and spec["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
    assert c["securityContext"]["readOnlyRootFilesystem"] and c["securityContext"]["capabilities"]["drop"] == ["ALL"]
    assert c["resources"]["limits"]["memory"] == "256Mi"


# ---------- manifests / infra static checks ----------
def test_manifests_parse_and_have_no_secrets_or_public_entry():
    kinds = [d["kind"] for _, d in docs()]
    assert "Secret" not in kinds and "Ingress" not in kinds
    for _, d in docs():
        if d["kind"] == "Service":
            assert d["spec"].get("type", "ClusterIP") == "ClusterIP"
    text = "".join(f.read_text() for f in MANIFESTS)
    assert "AKIA" not in text and "AWS_SECRET_ACCESS_KEY" not in text


def test_sandbox_namespace_default_deny():
    np = next(d for _, d in docs() if d["kind"] == "NetworkPolicy")
    assert np["metadata"]["namespace"] == "gomoku-sandbox" and np["spec"]["podSelector"] == {}
    assert set(np["spec"]["policyTypes"]) == {"Ingress", "Egress"} and "egress" not in np["spec"]


def test_config_region_and_no_keys():
    cm = next(d for _, d in docs() if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "gomoku-config")
    assert cm["data"]["AWS_REGION"] == "cn-northwest-1" and cm["data"]["AGENT_BACKEND"] == "eks"
    assert not any("KEY" in k or "SECRET" in k for k in cm["data"])


def test_service_accounts_use_irsa():
    sas = [d for _, d in docs() if d["kind"] == "ServiceAccount"]
    assert sas and all("eks.amazonaws.com/role-arn" in d["metadata"]["annotations"] for d in sas)


def test_cluster_config():
    c = yaml.safe_load((ROOT / "infra/eks/cluster.yaml").read_text())
    assert c["metadata"]["region"] == "cn-northwest-1" and c["iam"]["withOIDC"] is True
    assert "enableNetworkPolicy" in next(a for a in c["addons"] if a["name"] == "vpc-cni")["configurationValues"]


@pytest.mark.parametrize("name", ["main-policy.json", "worker-policy.json"])
def test_irsa_policies(name):
    p = json.loads((ROOT / "infra/eks/iam" / name).read_text())
    for s in p["Statement"]:
        assert s["Action"] != "*" and "iam:" not in json.dumps(s["Action"])
        assert "bedrock:InvokeModel" not in json.dumps(s)
    assert "overseas-bedrock-proxy" in json.dumps(p)


def test_queues_template_lint():
    exe = Path(sys.executable).with_name("cfn-lint")
    r = subprocess.run([str(exe), "--regions", "cn-northwest-1", "--", str(ROOT / "infra/eks/queues.yaml")],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout
