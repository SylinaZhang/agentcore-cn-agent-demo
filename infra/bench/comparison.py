"""Build / update frontend/data/comparison.json for the comparison dashboard.

Every number is either measured (bench scripts, repository statistics, security demo output)
or explicitly a calculation with its formula. Unmeasured values stay null ("未实测").

Usage:
  python -m infra.bench.comparison init                 # write the skeleton (no measurements)
  python -m infra.bench.comparison assets               # measure repository assets (local, real)
  python -m infra.bench.comparison merge-latency FILE   # merge bench.py output
  python -m infra.bench.comparison merge-security FILE  # merge security_demo.sh output
  python -m infra.bench.comparison refresh              # rebuild text and cost example, keep measurements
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
     "agentcore": {"value": "每个会话一个独立 microVM，会话结束即销毁", "method": "AgentCore Runtime 机制"},
     "eks": {"value": "多会话共用 Pod 和进程内存，靠应用层隔离", "method": "架构说明"},
     "method": "安全演示：会话 B 读取会话 A 的数据"},
    {"key": "sandbox", "name": "代码沙箱",
     "agentcore": {"value": None, "method": "托管 Code Interpreter，SANDBOX 网络模式，不绑定 AWS 角色"},
     "eks": {"value": None, "method": "gVisor RuntimeClass、安装 DaemonSet、专用节点组、NetworkPolicy 等"},
     "method": "自建沙箱需要的组件数（仓库统计）"},
    {"key": "elasticity", "name": "弹性与冷启动",
     "agentcore": {"value": None, "method": "每个请求一个新会话，含 microVM 启动；按会话横向扩展"},
     "eks": {"value": None, "method": "常驻热 Pod；扩容需 HPA 与节点扩容"},
     "method": "infra/bench/bench.py 实测，只测平台路由与冷启动，不调模型"},
    {"key": "billing", "name": "计费",
     "agentcore": {"value": None, "method": "按实际消耗计费，无常驻节点"},
     "eks": {"value": None, "method": "控制面与节点常驻计费，空闲也计费"},
     "method": "示例：每天 200 个任务，不含模型费；按中国区宁夏价格页计算，见下方成本示例"},
    {"key": "observability", "name": "可观测性",
     "agentcore": {"value": None, "method": "自动埋点 + 业务 span，Transaction Search"},
     "eks": {"value": None, "method": "需自建 ADOT Collector 与日志管道"},
     "method": "两边需要改多少埋点代码（仓库统计）"},
    {"key": "effort", "name": "上线工作量",
     "agentcore": {"value": None, "method": "部署与销毁脚本、配置、镜像"}, "eks": {"value": None, "method": "集群、清单、IRSA、沙箱组件、部署与销毁脚本"},
     "method": "配置文件数、代码行数（仓库统计）；首次部署耗时（实测）"},
    {"key": "ops", "name": "节点运维",
     "agentcore": {"value": "无节点", "method": "托管服务"},
     "eks": {"value": "3 个节点：OS、K8s 版本、容器运行时、CNI、gVisor 需持续维护", "method": "对照组实际形态"},
     "method": "需要自己打补丁的基础设施"},
]

SECURITY = [
    {"dimension": "会话隔离", "k8s": "多会话共用 Pod 和进程内存，应用层自己隔离",
     "agentcore": "每个会话一个独立 microVM，结束即销毁",
     "demo": "会话 B 读取会话 A 写入的标记", "result": None},
    {"dimension": "不可信代码执行", "k8s": "自建 gVisor 或 Kata、NetworkPolicy、seccomp、专用节点（8 类组件）",
     "agentcore": "托管 Code Interpreter，SANDBOX 网络模式，不绑定 AWS 角色",
     "demo": "沙箱内读元数据取凭证、外连公网、rm -rf /", "result": None},
    {"dimension": "凭证管理", "k8s": "Secret 常挂在环境变量或卷里；IRSA 令牌文件需要治理",
     "agentcore": "Identity 托管 API Key，运行时才取；Runtime 用临时角色凭证",
     "demo": "在主 Agent 内 dump 环境变量", "result": None},
    {"dimension": "工具调用边界", "k8s": "Agent 能访问 Pod 网络内一切，需自建出口代理",
     "agentcore": "Gateway 只暴露注册的 4 个工具，入站 IAM 认证",
     "demo": "模拟提示注入，调用未注册工具 read_secrets", "result": None},
    {"dimension": "入口暴露面", "k8s": "Ingress、LB、证书、认证、WAF 自建加固",
     "agentcore": "入站强制 IAM 签名，无匿名入口；子 Agent 只接受主 Agent 调用",
     "demo": "未签名直调 Runtime；管理员直调子 Runtime", "result": None},
    {"dimension": "审计", "k8s": "自建 ADOT Collector 与日志管道",
     "agentcore": "Observability + CloudTrail，每次调用可追溯",
     "demo": "在 Transaction Search 回放攻击会话的 span", "result": None},
    {"dimension": "补丁与基础设施", "k8s": "节点 OS、K8s 版本、containerd、runsc、CNI 自行打补丁",
     "agentcore": "托管服务，无节点",
     "demo": "统计需自行维护的组件：EKS 3 个节点 + 8 类沙箱组件", "result": None},
]

COST = [
    {"backend": "agentcore", "model": "按实际消耗计费：Runtime、Code Interpreter、Browser 按 CPU 实际消耗与峰值内存按秒计费，等待模型返回时不收 CPU 费；无常驻节点",
     "formula": "Σ(会话秒 × (vCPU 单价 × CPU 消耗 + GB 单价 × 内存)) + Gateway 调用 + 模型调用费用",
     "result": None},
    {"backend": "eks", "model": "常驻计费：控制面 + 节点 24×7，没有请求时也计费",
     "formula": "EKS 控制面小时价 × 730 + 节点小时价 × 节点数 × 730 + NAT、存储与流量 + 模型调用费用",
     "result": None},
]

# China (Ningxia) list prices in CNY, from the official China-region pricing pages (amazonaws.cn).
PRICES = {
    "source": "中国区宁夏价格页：amazonaws.cn/agentcore/pricing、EKS、EC2（Linux 按需）",
    "runtime_vcpu_h": 0.866904192, "runtime_gb_h": 0.114817248,
    "tool_vcpu_h": 0.60805584, "tool_gb_h": 0.064202544,       # Browser / Code Interpreter
    "gateway_per_1k": 0.0339696,
    "eks_control_h": 0.688, "m7g_large_h": 0.554,
}
# Example workload from docs/00 section 2.2: one task = the demo's "generate and self-test a game".
EXAMPLE = {"tasks_per_day": 200, "work_days": 22, "sub_s": 90, "main_s": 300, "ci_s": 30, "browser_s": 30,
           "gateway_calls": 8, "eks_nodes": 3, "cpu_busy_low": 0.3}

# First-deploy durations measured from a clean checkout (docs/06 section 2.6), including image builds.
DEPLOY_MEASURED = {"agentcore": "首次部署 535–754 秒（实测）", "eks": "首次部署 1387 秒（实测，含建集群）"}

# Functional acceptance results (docs/06 sections 2.1 and 2.8). Measured over the real WebSocket path.
ACCEPTANCE = [
    {"item": "3 秒内回复“已开始”", "result": "0.84–0.93 秒", "note": "连接预热后；新会话冷启动约 6–7 秒"},
    {"item": "5 分钟内主动通知，链接可玩", "result": "62–89 秒", "note": "游戏链接与验收截图均可打开"},
    {"item": "注入错误后自动修复，有记录", "result": "修复 1 轮后通过", "note": "每轮错误、耗时、token 写入 attempt_log"},
    {"item": "全链路 trace", "result": "已验证", "note": "主 Agent、Gateway、子 Agent、Identity、Code Interpreter、Browser、模型调用在同一条 trace"},
    {"item": "安全演示（5 类攻击）", "result": "全部拦截", "note": "攻击会话可在 Transaction Search 回放"},
    {"item": "按客户路径复测（2026-12-04）", "result": "通过", "note": "新克隆仓库，IAM 用户创建的部署角色部署、演示、销毁，无残留"},
]

# Rows whose result is not a pass/fail attack: verified by inspection, recorded here.
STATIC_SECURITY_RESULTS = {"审计": "已验证", "补丁与基础设施": "已统计"}


def cost_example(p: dict = PRICES, e: dict = EXAMPLE) -> dict:
    """Monthly cost example (docs/00 section 2.2). AgentCore 'upper' assumes CPU busy the whole session."""
    def sess(sec, vcpu_h, gb_h, cpu=1.0):
        return sec / 3600 * (vcpu_h * cpu + gb_h)

    def per_task(cpu):
        return (sess(e["sub_s"], p["runtime_vcpu_h"], p["runtime_gb_h"], cpu)
                + sess(e["main_s"], p["runtime_vcpu_h"], p["runtime_gb_h"], cpu)
                + sess(e["ci_s"], p["tool_vcpu_h"], p["tool_gb_h"], cpu)
                + sess(e["browser_s"], p["tool_vcpu_h"], p["tool_gb_h"], cpu)
                + e["gateway_calls"] / 1000 * p["gateway_per_1k"])

    upper, low = per_task(1.0), per_task(e["cpu_busy_low"])
    eks = p["eks_control_h"] * 730 + p["m7g_large_h"] * e["eks_nodes"] * 730
    tasks = e["tasks_per_day"] * e["work_days"]
    scales = [{"tasks_per_month": int(n), "agentcore_upper": round(n * upper), "agentcore_low": round(n * low),
               "eks_floor": round(eks)} for n in (1100, tasks, round(eks / upper, -2))]
    return {"prices": p, "assumptions": e, "per_task_upper": round(upper, 3), "per_task_low": round(low, 3),
            "tasks_per_month": tasks, "agentcore_month_upper": round(tasks * upper), "agentcore_month_low": round(tasks * low),
            "eks_month_floor": round(eks), "break_even_tasks_upper": int(round(eks / upper, -2)),
            "break_even_tasks_low": int(round(eks / low, -3)), "scales": scales}


def apply_cost(data: dict) -> dict:
    ex = cost_example()
    data["cost_example"] = ex
    for row in data["cost"]:
        if row["backend"] == "agentcore":
            row["result"] = (f"每天 {EXAMPLE['tasks_per_day']} 个任务：约 ¥{ex['agentcore_month_low']}–{ex['agentcore_month_upper']}/月"
                             f"（每任务 ¥{ex['per_task_low']}–{ex['per_task_upper']}）")
        else:
            row["result"] = f"最小集群约 ¥{ex['eks_month_floor']:,}/月起（{EXAMPLE['eks_nodes']} 个 m7g.large + 控制面，未含 NAT、存储、流量）"
    dims = {d["key"]: d for d in data["dimensions"]}
    dims["billing"]["agentcore"]["value"] = f"示例约 ¥{ex['agentcore_month_low']}–{ex['agentcore_month_upper']}/月"
    dims["billing"]["eks"]["value"] = f"示例约 ¥{ex['eks_month_floor']:,}/月起"
    return data


def apply_latency_to_dimensions(data: dict) -> dict:
    rows = {(r["backend"], r["concurrency"]): r for r in data.get("latency", [])}
    dims = {d["key"]: d for d in data["dimensions"]}
    for b in ("agentcore", "eks"):
        lo, hi = rows.get((b, 1)), rows.get((b, 20))
        if lo and hi:
            dims["elasticity"][b]["value"] = f"P50 {lo['p50_ms'] / 1000:.2f} 秒（1 并发）→ {hi['p50_ms'] / 1000:.2f} 秒（20 并发）"
    return data


def refresh(data: dict) -> dict:
    """Rebuild descriptive text from this file, keep every measured value already in the data."""
    results = {r["dimension"]: r.get("result") for r in data.get("security", [])}
    fresh = init_data()
    fresh["latency"], fresh["assets"] = data.get("latency", []), data.get("assets", {})
    for row in fresh["security"]:
        row["result"] = STATIC_SECURITY_RESULTS.get(row["dimension"], results.get(row["dimension"]))
    if fresh["assets"]:
        apply_assets_to_dimensions(fresh)
    apply_latency_to_dimensions(fresh)
    return apply_cost(fresh)


def load() -> dict:
    if OUT.exists():
        return json.loads(OUT.read_text(encoding="utf-8"))
    return init_data()


def init_data() -> dict:
    import copy
    return {"region": "cn-northwest-1", "generated_at": None, "dimensions": copy.deepcopy(DIMENSIONS), "latency": [],
            "assets": {}, "cost": copy.deepcopy(COST), "cost_example": None, "acceptance": copy.deepcopy(ACCEPTANCE),
            "security": copy.deepcopy(SECURITY)}


def save(data: dict) -> None:
    data["generated_at"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def apply_assets_to_dimensions(data: dict) -> dict:
    a = data["assets"]
    dims = {d["key"]: d for d in data["dimensions"]}
    ac, ek = a["agentcore"], a["eks"]
    dims["sandbox"]["agentcore"]["value"] = f"托管组件 {ac['sandbox_components']} 个，自建组件 0 个"
    dims["sandbox"]["eks"]["value"] = f"自建组件 {ek['sandbox_components']} 个：" + "、".join(ek["sandbox_component_kinds"])
    dims["observability"]["agentcore"]["value"] = f"{ac['instrumentation_loc']} 行（opentelemetry-instrument 启动包装）"
    dims["observability"]["eks"]["value"] = f"{ek['instrumentation_loc']} 行（OTEL 环境变量 + 自建 ADOT Collector）"
    for key, x in (("agentcore", ac), ("eks", ek)):
        dims["effort"][key]["value"] = f"{x['config_files']} 个文件 / {x['deploy_loc']} 行，{DEPLOY_MEASURED[key]}"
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
        save(refresh(data))
    elif cmd == "merge-latency":
        save(refresh(merge_latency(load(), json.loads(Path(argv[1]).read_text()))))
    elif cmd == "refresh":
        save(refresh(load()))
    elif cmd == "merge-security":
        save(merge_security(load(), json.loads(Path(argv[1]).read_text())))
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
