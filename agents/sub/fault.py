"""Deliberate fault injection for acceptance test #3 (self-repair demo).

Modes:
- "logic":  override checkWin so only horizontal lines win (vertical/diagonal tests fail).
- "syntax": append an unterminated function to the rules script (JS syntax error).
The injection is recorded in metrics and the attempt log so the repair is auditable.
"""
from __future__ import annotations

import re

MARK = "/* INJECTED-BUG */"

_LOGIC_BUG = (
    "\n" + MARK + "\n"
    "checkWin = function (board, row, col, player) {\n"
    "  let n = 1;\n"
    "  for (let c = col - 1; c >= 0 && board[row][c] === player; c--) n++;\n"
    "  for (let c = col + 1; c < 15 && board[row][c] === player; c++) n++;\n"
    "  return n >= 5;\n"
    "};\n"
)
_SYNTAX_BUG = "\n" + MARK + "\nfunction brokenHelper( {\n  return 1;\n"

_RULES_CLOSE = re.compile(r'(<script[^>]*id=["\']gomoku-rules["\'][^>]*>)(.*?)(</script>)', re.S | re.I)


def inject_bug(html: str, mode: str = "logic") -> str:
    bug = _LOGIC_BUG if mode == "logic" else _SYNTAX_BUG
    m = _RULES_CLOSE.search(html)
    if not m:
        # No rules script: the validator will fail anyway; still mark the injection.
        return html.replace("</body>", f"<script>{bug}</script></body>", 1)
    return html[: m.end(2)] + bug + html[m.end(2):]


def normalize_mode(value: object) -> str | None:
    if value in (None, False, "", "none"):
        return None
    if value in ("syntax", "logic"):
        return str(value)
    return "logic"
