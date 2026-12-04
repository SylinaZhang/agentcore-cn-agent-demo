"""Measure deployment assets from the repository (real, reproducible numbers)."""
from __future__ import annotations

from pathlib import Path

import yaml

# Shared by both deployments: base stack (DynamoDB/S3/SNS/tool Lambdas/WebSocket + roles) and the
# account-level Transaction Search setup. Counted separately so the comparison is like-for-like.
SHARED = ["infra/agentcore/template.yaml", "infra/agentcore/enable_observability.py"]
AGENTCORE_DEPLOY = ["infra/agentcore/Dockerfile.main", "infra/agentcore/Dockerfile.sub",
                    "infra/agentcore/config.env", "infra/agentcore/deploy.sh", "infra/agentcore/destroy.sh",
                    "infra/agentcore/agentcore_resources.py"]
EKS_DEPLOY = ["infra/eks/cluster.yaml", "infra/eks/queues.yaml", "infra/eks/config.env", "infra/eks/deploy.sh",
              "infra/eks/destroy.sh", "infra/eks/Dockerfile.worker", "infra/eks/Dockerfile.sandbox-runner",
              "infra/eks/Dockerfile.gvisor-installer", "infra/eks/iam/main-policy.json",
              "infra/eks/iam/worker-policy.json"]
# agents/main/app.py is shared (the EKS main pod runs the same entrypoint), so it is not counted.
AGENTCORE_ADAPTERS = ["agents/main/dispatch.py", "agents/sub/browser.py", "agents/common/runtime_client.py",
                      "agents/sub/app.py"]
EKS_ADAPTERS = ["agents/eks/dispatch.py", "agents/eks/sandbox_k8s.py", "agents/eks/worker.py", "agents/eks/events.py"]
SANDBOX_KINDS = {"RuntimeClass", "DaemonSet", "NetworkPolicy", "ResourceQuota", "Role", "RoleBinding"}


def loc(path: Path) -> int:
    n = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            n += 1
    return n


def otel_lines(path: Path) -> int:
    return sum(1 for line in path.read_text(encoding="utf-8").splitlines()
               if "opentelemetry" in line.lower() or "otel_" in line.lower() or "adot" in line.lower())


def measure(root: Path) -> dict:
    manifests = sorted((root / "infra/eks/manifests").glob("*.yaml"))
    eks_files = EKS_DEPLOY + [str(p.relative_to(root)) for p in manifests]
    sandbox_objs = [d["kind"] for p in manifests for d in yaml.safe_load_all(p.read_text()) if d and d["kind"] in SANDBOX_KINDS
                    and (d.get("metadata", {}).get("namespace") in ("gomoku-sandbox", "kube-system", None))]
    adot = root / "infra/eks/manifests/60-adot-collector.yaml"
    return {
        "shared": {
            "config_files": len(SHARED),
            "deploy_loc": sum(loc(root / f) for f in SHARED),
            "adapter_loc": sum(loc(root / f) for f in ("agents/common/telemetry.py",)),
            "instrumentation_loc": loc(root / "infra/agentcore/enable_observability.py") + otel_lines(root / "agents/common/telemetry.py"),
            "files": SHARED,
            "method": "两边共用：基础栈 + 账户级 Transaction Search + 业务 span；EKS 对照组还复用 AgentCore Gateway 作为工具层（真正全自建需另加工具路由）",
        },
        "agentcore": {
            "config_files": len(AGENTCORE_DEPLOY),
            "deploy_loc": sum(loc(root / f) for f in AGENTCORE_DEPLOY),
            "adapter_loc": sum(loc(root / f) for f in AGENTCORE_ADAPTERS),
            "instrumentation_loc": sum(otel_lines(root / f) for f in ("infra/agentcore/Dockerfile.main", "infra/agentcore/Dockerfile.sub")),
            "sandbox_components": 1,
            "files": AGENTCORE_DEPLOY,
            "method": "仓库静态统计：非空非注释行；埋点 = 启动命令包装（Transaction Search 与业务 span 两边共用，计入 shared）",
        },
        "eks": {
            "config_files": len(eks_files),
            "deploy_loc": sum(loc(root / f) for f in eks_files),
            "adapter_loc": sum(loc(root / f) for f in EKS_ADAPTERS),
            "instrumentation_loc": otel_lines(root / "infra/eks/manifests/30-config.yaml") + loc(adot)
                                   + sum(otel_lines(root / f) for f in ("infra/eks/Dockerfile.worker", "infra/eks/manifests/40-main.yaml", "infra/eks/manifests/50-worker.yaml")),
            # + dedicated tainted node group (cluster.yaml) + runner image
            "sandbox_components": len(sandbox_objs) + 2,
            "sandbox_component_kinds": sorted(sandbox_objs) + ["NodeGroup(sandbox)", "RunnerImage"],
            "files": eks_files,
            "method": "仓库静态统计：非空非注释行；埋点 = OTEL 环境变量 + 自建 ADOT Collector 清单",
        },
    }
