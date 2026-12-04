"""Prompts and the output contract for the generated game."""

GAME_CONTRACT = """\
Output contract (must follow exactly):
1. Output ONE complete single-file HTML document (<!DOCTYPE html> ... </html>) inside one ```html fenced block. Nothing else.
2. Vanilla JS and CSS only. NO external resources: no <script src>, no <link href>, no CDN, no web fonts, no import(), no fetch/XMLHttpRequest. (China-region network constraint.)
3. Put the pure game rules in exactly one classic script tag: <script id="gomoku-rules"> ... </script>. This script must NOT touch window/document/DOM and must define at top level:
   - const BOARD_SIZE = 15;
   - function checkWin(board, row, col, player) -> boolean. board is BOARD_SIZE x BOARD_SIZE array of 0 (empty), 1 (black), 2 (white). Returns true if the stone of `player` at (row, col) is part of 5 or more consecutive stones horizontally, vertically, or on either diagonal (freestyle rule: 6+ also wins). Must handle board edges without reading out of bounds.
   - function isDraw(board) -> boolean. True when every cell is non-zero (board full).
4. UI in a second classic <script> tag that uses the functions above:
   - 15x15 grid built from DOM elements, each cell has class "cell" and attributes data-row and data-col (0-based). Clicking an empty cell places the current player's stone.
   - Two players alternate (black first). After a move, use checkWin to detect a winner and stop further moves; use isDraw for draws.
   - Element with id="status" shows whose turn it is / the winner / draw.
   - Button id="undo" (悔棋) undoes the last move (also after a win, re-opening the game). Button id="restart" (重新开始) resets the board.
   - Optional: a simple human-vs-AI mode toggle (id="ai-toggle").
5. UI text in Simplified Chinese. Keep total size under 60 KB.
"""

GENERATOR_SYSTEM = (
    "You are a senior front-end engineer. You write small, correct, dependency-free browser games. "
    "You follow output contracts exactly.\n\n" + GAME_CONTRACT
)

FIXER_SYSTEM = (
    "You are a senior front-end engineer fixing a single-file HTML game that failed automated checks. "
    "Fix ALL reported problems while keeping working features. Return the COMPLETE corrected file.\n\n"
    + GAME_CONTRACT
)


def generation_prompt(spec: str) -> str:
    return f"Build this game for the user.\n\nUser request:\n{spec}\n"


def fix_prompt(html: str, errors: list[str], round_no: int) -> str:
    joined = "\n".join(f"- {e}" for e in errors[:30])
    return (
        f"Fix round {round_no}. The automated sandbox checks reported:\n{joined}\n\n"
        f"Current file:\n```html\n{html}\n```\n"
    )
