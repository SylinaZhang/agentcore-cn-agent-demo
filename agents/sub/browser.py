"""AgentCore Browser acceptance check: open the game, play a few moves, screenshot.

The browser runs in AgentCore's managed, isolated environment (not on the agent host). We drive
it over CDP with Playwright using SigV4-signed WebSocket headers from the SDK.
"""
from __future__ import annotations

import asyncio
import base64
import logging
from typing import Any, Protocol

from agents.common.config import REGION

log = logging.getLogger(__name__)

# Black wins horizontally on row 7 while white plays row 8.
DEMO_MOVES = [(7, 3), (8, 3), (7, 4), (8, 4), (7, 5), (8, 5), (7, 6), (8, 6), (7, 7)]


class BrowserVerifier(Protocol):
    async def verify(self, url: str) -> dict: ...


async def play_and_capture(page: Any, url: str, moves: list[tuple[int, int]] = DEMO_MOVES) -> dict:
    await page.goto(url, wait_until="load", timeout=60_000)
    await page.wait_for_selector(".cell", timeout=30_000)
    played = 0
    for r, c in moves:
        await page.click(f'.cell[data-row="{r}"][data-col="{c}"]', timeout=10_000)
        played += 1
        await asyncio.sleep(0.1)
    status = (await page.inner_text("#status")).strip()
    png = await page.screenshot(full_page=True, type="png")
    return {
        "ok": "黑" in status and ("胜" in status or "赢" in status),
        "moves": played,
        "status_text": status[:200],
        "screenshot_b64": base64.b64encode(png).decode(),
    }


class AgentCoreBrowserVerifier:
    def __init__(self, browser_id: str = "aws.browser.v1", region: str = REGION,
                 client_factory: Any = None) -> None:
        self.browser_id = browser_id or "aws.browser.v1"
        self.region = region
        self._client_factory = client_factory

    def _client(self) -> Any:
        if self._client_factory:
            return self._client_factory(self.region)
        from bedrock_agentcore.tools.browser_client import BrowserClient
        return BrowserClient(self.region)

    async def verify(self, url: str) -> dict:
        from playwright.async_api import async_playwright

        client = self._client()
        await asyncio.to_thread(client.start, identifier=self.browser_id, session_timeout_seconds=600)
        try:
            ws_url, headers = await asyncio.to_thread(client.generate_ws_headers)
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(ws_url, headers=headers)
                try:
                    ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                    page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                    return await play_and_capture(page, url)
                finally:
                    await browser.close()
        finally:
            await asyncio.to_thread(client.stop)
