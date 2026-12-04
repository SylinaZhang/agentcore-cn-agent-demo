"""Validation programs executed inside the Code Interpreter sandbox.

The checker programs are trusted templates. The LLM-generated HTML is passed in as base64 /
JSON *data* only; it is evaluated (on purpose) only inside the sandbox, never on the agent host.

Stage 1 (python): HTML parse, single-file / no-external-resource checks, required elements,
                  script extraction.
Stage 2 (javascript): syntax check of every inline script + unit tests for the win/draw rules
                  covering horizontal, vertical, both diagonals, edges, near-misses and draw.
"""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field

RESULT_MARKER = "__GOMOKU_RESULT__"

STATIC_CHECK_PY = r'''
import base64, json, re
from html.parser import HTMLParser

HTML = base64.b64decode("__HTML_B64__").decode("utf-8", "replace")

class P(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.scripts, self.ids, self.cur, self.errors, self.cells_hint = [], set(), None, [], False
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if a.get("id"):
            self.ids.add(a["id"])
        if tag == "script":
            if a.get("src"):
                self.errors.append("external script not allowed: src=%s" % a.get("src"))
            if (a.get("type") or "").lower() == "module":
                self.errors.append("module scripts not allowed; use classic <script>")
            self.cur = {"id": a.get("id"), "src": ""}
        if tag == "link" and a.get("href"):
            self.errors.append("external <link> not allowed: href=%s" % a.get("href"))
        for k in ("src", "href"):
            v = a.get(k) or ""
            if tag not in ("script", "link") and re.match(r"(?i)^(https?:)?//", v):
                self.errors.append("external resource not allowed: <%s %s=%s>" % (tag, k, v))
    def handle_endtag(self, tag):
        if tag == "script" and self.cur is not None:
            self.scripts.append(self.cur)
            self.cur = None
    def handle_data(self, data):
        if self.cur is not None:
            self.cur["src"] += data

errors = []
if len(HTML) > 200_000:
    errors.append("file too large (%d bytes)" % len(HTML))
if not re.search(r"(?is)<!doctype html>.*</html>\s*$", HTML.strip()):
    errors.append("must be a complete HTML document (<!DOCTYPE html> ... </html>)")
p = P()
try:
    p.feed(HTML)
    p.close()
except Exception as e:
    errors.append("HTML parse error: %s" % e)
errors += p.errors
for pat, msg in [
    (r"(?i)@import\s+url\(\s*['\"]?(https?:)?//", "CSS @import of external URL"),
    (r"(?i)url\(\s*['\"]?https?://", "CSS url() to external host"),
    (r"(?i)\bfetch\s*\(", "fetch() not allowed"),
    (r"(?i)XMLHttpRequest", "XMLHttpRequest not allowed"),
    (r"(?i)\bimport\s*\(", "dynamic import() not allowed"),
]:
    if re.search(pat, HTML):
        errors.append(msg)
rules = [s for s in p.scripts if s["id"] == "gomoku-rules"]
if len(rules) != 1:
    errors.append('need exactly one <script id="gomoku-rules">, found %d' % len(rules))
for rid in ("status", "undo", "restart"):
    if rid not in p.ids:
        errors.append('missing element id="%s"' % rid)
if not re.search(r"""(?i)data-row|dataset\.row""", HTML) or not re.search(r"""(?i)data-col|dataset\.col""", HTML):
    errors.append("cells must carry data-row / data-col attributes")
print("__MARKER__" + json.dumps({
    "errors": errors,
    "scripts": [{"id": s["id"], "src": s["src"]} for s in p.scripts],
}))
'''.replace("__MARKER__", RESULT_MARKER)

RULE_TESTS_JS = r'''
const SOURCES = __SOURCES_JSON__;
const out = { syntax: [], tests: [] };
for (const s of SOURCES) {
  try { new Function(s.src); out.syntax.push({ name: s.name, ok: true }); }
  catch (e) { out.syntax.push({ name: s.name, ok: false, error: String(e && e.message || e) }); }
}
const rulesSrc = (SOURCES.find(s => s.name === "gomoku-rules") || {}).src;
let R = null;
if (rulesSrc !== undefined) {
  try {
    R = new Function(rulesSrc + "\n;return {" +
      "checkWin: typeof checkWin === 'function' ? checkWin : undefined," +
      "isDraw: typeof isDraw === 'function' ? isDraw : undefined," +
      "BOARD_SIZE: typeof BOARD_SIZE !== 'undefined' ? BOARD_SIZE : undefined};")();
  } catch (e) { out.load_error = "rules script failed to load: " + String(e && e.message || e); }
}
const N = 15;
const empty = () => Array.from({ length: N }, () => Array(N).fill(0));
const place = (b, cells, p) => { for (const [r, c] of cells) b[r][c] = p; return b; };
const line = (r, c, dr, dc, n) => Array.from({ length: n }, (_, i) => [r + dr * i, c + dc * i]);
function t(name, fn) {
  try { const ok = fn(); out.tests.push({ name, ok: ok === true, error: ok === true ? undefined : "assertion failed" }); }
  catch (e) { out.tests.push({ name, ok: false, error: String(e && e.message || e) }); }
}
if (R && typeof R.checkWin === "function" && typeof R.isDraw === "function") {
  const W = R.checkWin, D = R.isDraw;
  t("BOARD_SIZE is 15", () => R.BOARD_SIZE === 15);
  t("horizontal five (middle stone)", () => W(place(empty(), line(7, 3, 0, 1, 5), 1), 7, 5, 1));
  t("horizontal five (last stone)", () => W(place(empty(), line(7, 3, 0, 1, 5), 1), 7, 7, 1));
  t("vertical five", () => W(place(empty(), line(2, 4, 1, 0, 5), 2), 6, 4, 2));
  t("diagonal \\ five", () => W(place(empty(), line(3, 3, 1, 1, 5), 1), 5, 5, 1));
  t("anti-diagonal / five", () => W(place(empty(), line(2, 10, 1, -1, 5), 2), 4, 8, 2));
  t("edge: top row right corner", () => W(place(empty(), line(0, 10, 0, 1, 5), 1), 0, 14, 1));
  t("edge: left column bottom", () => W(place(empty(), line(10, 0, 1, 0, 5), 2), 14, 0, 2));
  t("edge: diagonal into bottom-right corner", () => W(place(empty(), line(10, 10, 1, 1, 5), 1), 14, 14, 1));
  t("edge: anti-diagonal into bottom-left corner", () => W(place(empty(), line(10, 4, 1, -1, 5), 1), 14, 0, 1));
  t("edge: stone at (0,0) without five is not a win", () => !W(place(empty(), [[0, 0], [0, 1], [1, 1]], 1), 0, 0, 1));
  t("four in a row is not a win", () => !W(place(empty(), line(7, 3, 0, 1, 4), 1), 7, 6, 1));
  t("broken five (gap) is not a win", () => !W(place(empty(), [[7, 3], [7, 4], [7, 6], [7, 7], [7, 8]], 1), 7, 8, 1));
  t("opponent stones do not count", () => { const b = place(empty(), line(7, 3, 0, 1, 4), 1); b[7][7] = 2; return !W(b, 7, 6, 1); });
  t("freestyle: six in a row wins", () => W(place(empty(), line(7, 2, 0, 1, 6), 1), 7, 4, 1));
  const full = () => Array.from({ length: N }, (_, r) => Array.from({ length: N }, (_, c) => (((c + 2 * r) % 4) < 2 ? 1 : 2)));
  t("draw: full board without five", () => D(full()) === true);
  t("draw: empty board is not a draw", () => D(empty()) === false);
  t("draw: one empty cell left is not a draw", () => { const b = full(); b[7][7] = 0; return D(b) === false; });
  t("checkWin does not mutate the board", () => { const b = place(empty(), line(7, 3, 0, 1, 5), 1); const s = JSON.stringify(b); W(b, 7, 5, 1); return JSON.stringify(b) === s; });
} else if (!out.load_error) {
  out.load_error = "gomoku-rules must define checkWin(board,row,col,player) and isDraw(board)";
}
console.log("__MARKER__" + JSON.stringify(out));
'''.replace("__MARKER__", RESULT_MARKER)


def build_static_check(html: str) -> str:
    return STATIC_CHECK_PY.replace("__HTML_B64__", base64.b64encode(html.encode("utf-8")).decode())


def build_rule_tests(scripts: list[dict]) -> str:
    sources = [{"name": s.get("id") or f"script-{i}", "src": s.get("src", "")} for i, s in enumerate(scripts)]
    # JSON is a valid JS literal; escape "</" defensively.
    payload = json.dumps(sources, ensure_ascii=True).replace("</", "<\\/")
    return RULE_TESTS_JS.replace("__SOURCES_JSON__", payload)


def extract_result(stdout: str) -> dict | None:
    for line in reversed(stdout.splitlines()):
        idx = line.find(RESULT_MARKER)
        if idx >= 0:
            try:
                return json.loads(line[idx + len(RESULT_MARKER):])
            except json.JSONDecodeError:
                return None
    return None


@dataclass
class ValidationReport:
    ok: bool
    errors: list[str] = field(default_factory=list)
    tests_passed: int = 0
    tests_total: int = 0
    duration_ms: int = 0
    stages: dict = field(default_factory=dict)

    def summary(self) -> dict:
        return {"ok": self.ok, "errors": self.errors[:20], "tests": f"{self.tests_passed}/{self.tests_total}",
                "duration_ms": self.duration_ms}


def errors_from_rule_results(res: dict | None) -> tuple[list[str], int, int]:
    if res is None:
        return ["rule test harness produced no result"], 0, 0
    errors = [f"JS syntax error in <script {s['name']}>: {s.get('error')}" for s in res.get("syntax", []) if not s.get("ok")]
    if res.get("load_error"):
        errors.append(res["load_error"])
    tests = res.get("tests", [])
    passed = sum(1 for t in tests if t.get("ok"))
    errors += [f"rule test failed: {t['name']} ({t.get('error')})" for t in tests if not t.get("ok")]
    return errors, passed, len(tests)
