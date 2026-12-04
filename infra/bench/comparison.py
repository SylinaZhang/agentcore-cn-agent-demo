"""Build / update frontend/data/comparison.json for the comparison dashboard.

Every number is either measured (bench scripts, repository statistics, security demo output)
or explicitly a calculation with its formula. Unmeasured values stay null ("未实测").

Usage:
  python -m infra.bench.comparison init                 # write the skeleton (no measurements)
  python -m infra.bench.comparison assets               # measure repository assets (local, real)
  python -m infra.bench.comparison merge-latency FILE   # merge bench.py output
  python -m infra.bench.comparison merge-security FILE  # merge security_demo.sh output
"""
from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "frontend" / "data" / "comparison.json"

DIMENSIONS = [
    {"key": "isolation", "name": "会话隔离",
     "agentcore": {"value": "每个 runtimeSessionId 独立 microVM，会话结束销毁", "method": "AgentCore Runtime 机制说明"},
     "eks": {"value": "多会话共享 Pod 进程内存，需自建隔离", "method": "架构说明"},
     "method": "隔离机制说明（两个用户并发生成游戏演示）"},
    {"key": "sandbox", "name": "代码沙箱",
     "agentcore": {"value": "托管 Code Interpreter（SANDBOX 网络模式），自建组件 0 个", "method": "infra/agentcore 资源清单"},
     "eks": {"value": None, "method": "自建组件数见 assets.eks.sandbox_components（gVisor RuntimeClass、NetworkPolicy、Job 模板、节点组）"},
     "method": "自建沙箱需要的组件数"},
    {"key": "elasticity", "name": "弹性与冷启动",
     "agentcore": {"value": None, "method": "infra/bench/bench.py 实测 P50/P95"},
     "eks": {"value": None, "method": "infra/bench/bench.py 实测 P50/P95"},
     "method": "1 并发 vs 20 并发，见下方延迟表"},
    {"key": "billing", "name": "计费",
     "agentcore": {"value": "按会话实际使用计费（无常驻节点）", "method": "计费模式说明，单价以 cn-northwest-1 价格页为准，见计费表公式"},
     "eks": {"value": "控制面 + 节点常驻（含空闲）", "method": "见计费表公式"},
     "method": "同样请求量下按价格表计算"},
    {"key": "observability", "name": "可观测性",
     "agentcore": {"value": None, "method": "assets.agentcore.instrumentation_loc（自动埋点 + 业务 span）"},
     "eks": {"value": None, "method": "assets.eks.instrumentation_loc（需自建 ADOT Collector）"},
     "method": "两边需要改多少埋点代码（静态统计）"},
    {"key": "effort", "name": "上线工作量",
     "agentcore": {"value": None, "method": "assets.agentcore"}, "eks": {"value": None, "method": "assets.eks"},
     "method": "配置文件数、代码行数（静态统计）；部署耗时由 deploy.sh 记录"},
]

SECURITY = [
    {"dimension": "会话隔离", "k8s": "多会话共用 Pod 和进程内存", "agentcore": "每个 session 独立 microVM",
     "demo": "用户 A 的会话读取用户 B 的数据", "result": None},
    {"dimension": "不可信代码执行", "k8s": "自建 gVisor/NetworkPolicy/seccomp", "agentcore": "托管 Code Interpreter，SANDBOX 网络模式",
     "demo": "沙箱内访问 169.254.169.254、外连公网、rm -rf", "result": None},
    {"dimension": "凭证管理", "k8s": "Secret 常挂在 env/卷", "agentcore": "Identity 托管 API Key，执行角色临时凭证",
     "demo": "Agent 内 dump 环境变量", "result": None},
    {"dimension": "工具调用边界", "k8s": "Pod 网络内可达一切", "agentcore": "Gateway 只暴露注册工具，入站 IAM",
     "demo": "Prompt 注入调用未注册工具", "result": None},
    {"dimension": "入口暴露面", "k8s": "Ingress/LB/证书自建加固", "agentcore": "仅接受 IAM SigV4 调用",
     "demo": "未签名请求直接调 Agent", "result": None},
    {"dimension": "审计", "k8s": "自建日志与 trace", "agentcore": "Observability + CloudTrail",
     "demo": "CloudWatch 回放攻击 trace", "result": None},
    {"dimension": "补丁与基础设施", "k8s": "节点 OS/K8s/容器运行时自运维", "agentcore": "托管服务，无节点",
     "demo": "统计自维护安全组件数", "result": None},
]

COST = [
    {"backend": "agentcore", "model": "按需（Runtime 按会话活跃 vCPU-秒/GB-秒；Code Interpreter/Browser 按会话时长）",
     "formula": "Σ(会话活跃秒 × (vCPU 单价 × vCPU + GB 单价 × GB)) + LLM tokens × 单价；单价取 cn-northwest-1 价格表",
     "result": None},
    {"backend": "eks", "model": "常驻（控制面 + 节点 24×7）",
     "formula": "EKS 控制面小时价 × 730 + 节点实例小时价 × 节点数 × 730 + LLM tokens × 单价",
     "result": None},
]


def load() -> dict:
    if OUT.exists():
        return json.loads(OUT.read_text(encoding="utf-8"))
    return init_data()


def init_data() -> dict:
    return {"region": "cn-northwest-1", "generated_at": None, "dimensions": DIMENSIONS, "latency": [],
            "assets": {}, "cost": COST, "security": SECURITY}


def save(data: dict) -> None:
    data["generated_at"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def apply_assets_to_dimensions(data: dict) -> dict:
    a = data["assets"]
    dims = {d["key"]: d for d in data["dimensions"]}
    ac, ek = a["agentcore"], a["eks"]
    dims["sandbox"]["agentcore"]["value"] = f"需配置资源 {ac['sandbox_components']} 个（托管 Code Interpreter），自建组件 0 个"
    dims["sandbox"]["eks"]["value"] = f"自建组件 {ek['sandbox_components']} 个：" + "、".join(ek["sandbox_component_kinds"])
    dims["observability"]["agentcore"]["value"] = f"{ac['instrumentation_loc']} 行（opentelemetry-instrument 启动包装）"
    dims["observability"]["eks"]["value"] = f"{ek['instrumentation_loc']} 行（OTEL 环境变量 + 自建 ADOT Collector）"
    dims["effort"]["agentcore"]["value"] = f"{ac['config_files']} 个文件 / {ac['deploy_loc']} 行"
    dims["effort"]["eks"]["value"] = f"{ek['config_files']} 个文件 / {ek['deploy_loc']} 行"
    for key, path in (("agentcore", ROOT / "infra/agentcore/.last_deploy.json"), ("eks", ROOT / "infra/eks/.last_deploy.json")):
        if path.exists():
            secs = json.loads(path.read_text())["deploy_seconds"]
            dims["effort"][key]["value"] += f"，部署耗时 {secs} 秒（实测）"
    return data


def merge_latency(data: dict, rows: list[dict]) -> dict:
    keep = {(r["backend"], r["concurrency"]): r for r in data.get("latency", [])}
    for r in rows:
        keep[(r["backend"], r["concurrency"])] = r
    data["latency"] = sorted(keep.values(), key=lambda r: (r["backend"], r["concurrency"]))
    return data


def merge_security(data: dict, results: dict) -> dict:
    """results: {"dimension name": true (blocked) | false}"""
    for row in data["security"]:
        if row["dimension"] in results:
            row["result"] = "拦截成功" if results[row["dimension"]] else "未拦截"
    return data


def main(argv: list[str]) -> None:
    cmd = argv[0] if argv else "init"
    if cmd == "init":
        save(init_data())
    elif cmd == "assets":
        from infra.bench.count_assets import measure
        data = load()
        data["assets"] = measure(ROOT)
        apply_assets_to_dimensions(data)
        save(data)
    elif cmd == "merge-latency":
        save(merge_latency(load(), json.loads(Path(argv[1]).read_text())))
    elif cmd == "merge-security":
        save(merge_security(load(), json.loads(Path(argv[1]).read_text())))
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
