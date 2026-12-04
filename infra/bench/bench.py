"""Elasticity / cold-start benchmark : 1 vs N concurrent first replies, P50/P95.

  # AgentCore (SigV4 via role credentials); fresh runtimeSessionId per request = new microVM
  python -m infra.bench.bench agentcore --runtime-arn ARN --concurrency 1 20 --requests 20 > lat.json
  # EKS (kubectl -n gomoku port-forward svc/gomoku-main 8080:80)
  python -m infra.bench.bench eks --url http://127.0.0.1:8080/invocations --concurrency 1 20 > lat_eks.json
  python -m infra.bench.comparison merge-latency lat.json

--mode bench (default) uses {"type":"bench"} (no LLM, no task) to isolate platform latency;
--mode full sends "写一个五子棋小游戏" and therefore creates real tasks and LLM spend.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import json
import statistics
import time
import uuid
from typing import Callable

import httpx

from agents.common.config import REGION


def percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    if len(values) == 1:
        return round(values[0], 1)
    qs = statistics.quantiles(values, n=100, method="inclusive")
    return round(qs[int(p) - 1], 1)


def payload(mode: str, session: str) -> dict:
    if mode == "full":
        return {"type": "chat", "session_id": session, "prompt": "写一个五子棋小游戏"}
    return {"type": "bench"}


def run_round(call: Callable[[str], None], concurrency: int, requests: int) -> dict:
    lat: list[float] = []
    errors = 0

    def one(_: int) -> float | None:
        session = f"bench-{uuid.uuid4().hex}"
        t0 = time.perf_counter()
        try:
            call(session)
        except Exception:
            return None
        return (time.perf_counter() - t0) * 1000

    with cf.ThreadPoolExecutor(max_workers=concurrency) as pool:
        for r in pool.map(one, range(requests)):
            if r is None:
                errors += 1
            else:
                lat.append(r)
    return {"samples": len(lat), "errors": errors, "p50_ms": percentile(lat, 50), "p95_ms": percentile(lat, 95)}


def agentcore_caller(arn: str, mode: str) -> Callable[[str], None]:
    from agents.common.runtime_client import RuntimeInvoker
    inv = RuntimeInvoker(arn, region=REGION)
    return lambda session: inv.invoke(session, payload(mode, session), session_prefix="bench")


def eks_caller(url: str, mode: str) -> Callable[[str], None]:
    client = httpx.Client(timeout=300)

    def call(session: str) -> None:
        client.post(url, json=payload(mode, session)).raise_for_status()
    return call


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("backend", choices=["agentcore", "eks"])
    ap.add_argument("--runtime-arn")
    ap.add_argument("--url", default="http://127.0.0.1:8080/invocations")
    ap.add_argument("--concurrency", type=int, nargs="+", default=[1, 20])
    ap.add_argument("--requests", type=int, default=20)
    ap.add_argument("--mode", choices=["bench", "full"], default="bench")
    a = ap.parse_args()
    call = agentcore_caller(a.runtime_arn, a.mode) if a.backend == "agentcore" else eks_caller(a.url, a.mode)
    rows = []
    for c in a.concurrency:
        res = run_round(call, c, max(a.requests, c))
        rows.append({"backend": a.backend, "concurrency": c, "mode": a.mode, "scale_out_s": None,
                     "measured_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), **res})
    print(json.dumps(rows, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
