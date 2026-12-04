"""EKS control group sandbox: one short-lived Kubernetes Job per execution under gVisor.

What you have to build yourself on K8s (vs the managed Code Interpreter):
  RuntimeClass "gvisor" + runsc installed on a dedicated node group (gvisor-installer DaemonSet),
  a sandbox namespace with default-deny NetworkPolicy (VPC CNI network policy enabled),
  RBAC for the worker to create Jobs/ConfigMaps and read pod logs, a runner image with
  python + node, Pod security hardening (non-root, read-only rootfs, no SA token, seccomp).
"""
from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

from agents.sub.sandbox import ExecResult

RUNNER_CMD = {"python": ["python3", "-I", "/code/main.py"], "javascript": ["node", "/code/main.js"]}
FILENAME = {"python": "main.py", "javascript": "main.js"}


def job_manifest(name: str, image: str, language: str, deadline_s: int = 60) -> dict:
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name, "labels": {"app": "gomoku-sandbox"}},
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": deadline_s,
            "ttlSecondsAfterFinished": 120,
            "template": {
                "metadata": {"labels": {"app": "gomoku-sandbox"}},
                "spec": {
                    "runtimeClassName": "gvisor",
                    "restartPolicy": "Never",
                    "automountServiceAccountToken": False,
                    "enableServiceLinks": False,
                    "nodeSelector": {"gomoku/sandbox": "true"},
                    "tolerations": [{"key": "gomoku/sandbox", "operator": "Exists", "effect": "NoSchedule"}],
                    "securityContext": {"runAsNonRoot": True, "runAsUser": 65534,
                                        "seccompProfile": {"type": "RuntimeDefault"}},
                    "containers": [{
                        "name": "runner",
                        "image": image,
                        "command": RUNNER_CMD[language],
                        "resources": {"limits": {"cpu": "500m", "memory": "256Mi", "ephemeral-storage": "64Mi"},
                                      "requests": {"cpu": "100m", "memory": "64Mi"}},
                        "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                            "capabilities": {"drop": ["ALL"]}},
                        "volumeMounts": [{"name": "code", "mountPath": "/code", "readOnly": True},
                                         {"name": "tmp", "mountPath": "/tmp"}],
                    }],
                    "volumes": [{"name": "code", "configMap": {"name": name}},
                                {"name": "tmp", "emptyDir": {"sizeLimit": "32Mi"}}],
                },
            },
        },
    }


class K8sJobSandbox:
    def __init__(self, image: str, namespace: str = "gomoku-sandbox", batch: Any = None, core: Any = None,
                 poll_s: float = 1.0, timeout_s: float = 90.0) -> None:
        if batch is None or core is None:
            from kubernetes import client, config
            config.load_incluster_config()
            batch, core = client.BatchV1Api(), client.CoreV1Api()
        self.image, self.ns, self.batch, self.core = image, namespace, batch, core
        self.poll_s, self.timeout_s = poll_s, timeout_s

    def _run_sync(self, code: str, language: str) -> ExecResult:
        name = f"sbx-{uuid.uuid4().hex[:10]}"
        self.core.create_namespaced_config_map(self.ns, {"apiVersion": "v1", "kind": "ConfigMap",
                                                         "metadata": {"name": name},
                                                         "data": {FILENAME[language]: code}})
        try:
            self.batch.create_namespaced_job(self.ns, job_manifest(name, self.image, language))
            deadline = time.time() + self.timeout_s
            while True:
                st = self.batch.read_namespaced_job_status(name, self.ns).status
                if (st.succeeded or 0) > 0 or (st.failed or 0) > 0:
                    break
                if time.time() > deadline:
                    return ExecResult("", "sandbox job timed out", 124, True)
                time.sleep(self.poll_s)
            pods = self.core.list_namespaced_pod(self.ns, label_selector=f"job-name={name}").items
            logs = self.core.read_namespaced_pod_log(pods[0].metadata.name, self.ns) if pods else ""
            failed = (st.failed or 0) > 0
            return ExecResult(stdout=logs, stderr=logs if failed else "", exit_code=1 if failed else 0, is_error=failed)
        finally:
            self.batch.delete_namespaced_job(name, self.ns, propagation_policy="Background")
            self.core.delete_namespaced_config_map(name, self.ns)

    async def run(self, code: str, language: str) -> ExecResult:
        return await asyncio.to_thread(self._run_sync, code, language)

    async def run_command(self, command: str) -> ExecResult:
        return await self.run(f"import subprocess,sys\nr=subprocess.run({command!r},shell=True,capture_output=True,text=True)\n"
                              "print(r.stdout);print(r.stderr,file=sys.stderr);sys.exit(r.returncode)", "python")

    async def close(self) -> None:
        return None
