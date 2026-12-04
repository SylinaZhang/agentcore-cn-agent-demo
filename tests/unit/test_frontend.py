import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PAGES = ["frontend/index.html", "frontend/dashboard.html"]


@pytest.mark.parametrize("page", PAGES)
def test_no_external_resources(page):
    html = (ROOT / page).read_text(encoding="utf-8")
    assert not re.search(r'<script[^>]+src=', html, re.I)
    assert not re.search(r'<link[^>]+href=["\']https?:', html, re.I)
    assert "cdn" not in html.lower()


@pytest.mark.parametrize("page", PAGES)
def test_has_csp(page):
    assert 'http-equiv="Content-Security-Policy"' in (ROOT / page).read_text(encoding="utf-8")


def test_chat_uses_presigned_wss_and_safe_dom():
    html = (ROOT / "frontend/index.html").read_text(encoding="utf-8")
    assert "wss:" in html and "presign_ws.py" in html
    assert "innerHTML" not in html  # agent output rendered via textContent only


def test_comparison_data_has_no_unmeasured_numbers():
    data = json.loads((ROOT / "frontend/data/comparison.json").read_text(encoding="utf-8"))
    assert data["region"] == "cn-northwest-1"
    for row in data["latency"]:
        assert row.get("measured_at"), "latency rows must come from a measurement"
    for row in data["security"]:
        assert row["result"] in (None, "拦截成功", "未拦截")
    for k in ("dimensions", "cost", "security"):
        assert data[k]


def test_merge_helpers():
    from infra.bench.comparison import init_data, merge_latency, merge_security
    d = init_data()
    d = merge_latency(d, [{"backend": "agentcore", "concurrency": 1, "p50_ms": 900, "measured_at": "t"}])
    d = merge_latency(d, [{"backend": "agentcore", "concurrency": 1, "p50_ms": 800, "measured_at": "t2"}])
    assert len(d["latency"]) == 1 and d["latency"][0]["p50_ms"] == 800
    d = merge_security(d, {"入口暴露面": True, "工具调用边界": False})
    res = {r["dimension"]: r["result"] for r in d["security"]}
    assert res["入口暴露面"] == "拦截成功" and res["工具调用边界"] == "未拦截" and res["审计"] is None
