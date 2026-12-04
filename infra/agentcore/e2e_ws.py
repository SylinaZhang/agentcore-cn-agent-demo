"""Acceptance 1-3 over the real WebSocket path (needs role credentials, cn-northwest-1).

  python infra/agentcore/e2e_ws.py --url wss://<api>.execute-api.cn-northwest-1.amazonaws.com.cn/prod \
      [--prompt "写一个五子棋小游戏"] [--timeout 300]

Prints one JSON line: first-reply latency (acceptance 1), time to the proactive completion
notification (acceptance 2), and the full completion payload.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time
import uuid

import websockets

from infra.agentcore.presign_ws import presign


async def run(url: str, prompt: str, timeout: int, warmup_s: float = 8.0) -> dict:
    sid = f"e2e-{uuid.uuid4().hex[:12]}"
    out: dict = {"session_id": sid, "prompt": prompt, "messages": []}
    async with websockets.connect(presign(url, sid), open_timeout=30, max_size=2**22) as ws:
        if warmup_s > 0:  # the chat page sends this on connect; wait like a user typing
            await ws.send(json.dumps({"action": "sendMessage", "warmup": True}))
            await asyncio.sleep(warmup_s)
        out["warmup_s"] = warmup_s
        t0 = time.perf_counter()
        await ws.send(json.dumps({"action": "sendMessage", "message": prompt}))
        deadline = t0 + timeout
        while time.perf_counter() < deadline:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=max(1, deadline - time.perf_counter()))
            except asyncio.TimeoutError:
                break
            dt = round(time.perf_counter() - t0, 2)
            msg = json.loads(raw)
            out["messages"].append({"t": dt, **msg})
            if "first_reply_s" not in out:
                out["first_reply_s"] = dt
            if msg.get("type") in ("task_completed", "task_failed"):
                out["completion_s"] = dt
                break
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--prompt", default="写一个五子棋小游戏")
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--warmup-s", type=float, default=8.0, help="0 = no warm-up (cold session)")
    a = ap.parse_args()
    print(json.dumps(asyncio.run(run(a.url, a.prompt, a.timeout, a.warmup_s)), ensure_ascii=False))


if __name__ == "__main__":
    main()
