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
        assert row["result"] in (None, "拦截成功", "未拦截", "已验证", "已统计")
    for k in ("dimensions", "cost", "security", "acceptance"):
        assert data[k]


def test_cost_example_matches_docs():
    """docs/00 section 2.2 quotes these numbers; they must come from the same calculation."""
    from infra.bench.comparison import cost_example
    ex = cost_example()
    assert (ex["per_task_upper"], ex["per_task_low"]) == (0.118, 0.045)
    assert (ex["agentcore_month_upper"], ex["agentcore_month_low"], ex["eks_month_floor"]) == (518, 198, 1716)
    assert (ex["break_even_tasks_upper"], ex["break_even_tasks_low"]) == (14600, 38000)
    doc = (ROOT / "docs/00-材料索引与使用指南.md")
    if doc.exists():  # customer repo layout
        text = doc.read_text(encoding="utf-8")
        for s in ("¥518", "¥198", "¥1,716", "14,600", "38,000"):
            assert s in text, s
    data = json.loads((ROOT / "frontend/data/comparison.json").read_text(encoding="utf-8"))
    assert data["cost_example"]["agentcore_month_upper"] == ex["agentcore_month_upper"]


def test_refresh_keeps_measurements():
    from infra.bench.comparison import init_data, merge_latency, merge_security, refresh
    d = merge_security(init_data(), {"入口暴露面": True})
    d = merge_latency(d, [{"backend": "agentcore", "concurrency": 1, "p50_ms": 1900, "measured_at": "t"},
                          {"backend": "agentcore", "concurrency": 20, "p50_ms": 2500, "measured_at": "t"}])
    r = refresh(d)
    res = {x["dimension"]: x["result"] for x in r["security"]}
    assert res["入口暴露面"] == "拦截成功" and res["审计"] == "已验证" and res["会话隔离"] is None
    elas = {x["key"]: x for x in r["dimensions"]}["elasticity"]["agentcore"]["value"]
    assert "1.90" in elas and "2.50" in elas
    assert r["cost"][0]["result"] and r["latency"] == d["latency"]


def test_merge_helpers():
    from infra.bench.comparison import init_data, merge_latency, merge_security
    d = init_data()
    d = merge_latency(d, [{"backend": "agentcore", "concurrency": 1, "p50_ms": 900, "measured_at": "t"}])
    d = merge_latency(d, [{"backend": "agentcore", "concurrency": 1, "p50_ms": 800, "measured_at": "t2"}])
    assert len(d["latency"]) == 1 and d["latency"][0]["p50_ms"] == 800
    d = merge_security(d, {"入口暴露面": True, "工具调用边界": False})
    res = {r["dimension"]: r["result"] for r in d["security"]}
    assert res["入口暴露面"] == "拦截成功" and res["工具调用边界"] == "未拦截" and res["审计"] is None
