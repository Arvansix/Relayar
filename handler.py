#!/usr/bin/env python3
"""Claude guest-pass hunter — 24/7 asyncio worker.

Bluesky firehose (event-driven) + pollers ringan untuk sumber lain.
Dedupe di Postgres (Neon), race-safe via PRIMARY KEY. Tanpa volume.
"""
from __future__ import annotations

import asyncio
import html
import logging
import os
import signal
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

from sources import bluesky, pollers
from store import Store

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("hunter")

ALERT_MIN_GAP = 1.2
_last_alert = 0.0
_alert_lock = asyncio.Lock()


def link_code(url: str) -> str:
    return urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]


class Hunter:
    def __init__(self):
        self.store = None
        self.token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.owner = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        self.http = None
        self.alerted = 0

    async def start(self):
        import httpx

        self.store = Store()
        await self.store.connect()

        self.http = httpx.AsyncClient(
            timeout=httpx.Timeout(25.0, connect=8.0),
            follow_redirects=True,
            limits=httpx.Limits(max_keepalive_connections=8, max_connections=16),
            headers={"User-Agent": pollers.BROWSER_UA},
        )

    async def is_live(self, url: str) -> bool:
        # claude.ai membalas 403 untuk semua HEAD (bot detection),
        # jadi liveness tidak bisa ditentukan dari sini. Anggap hidup.
        return True

    async def _api(self, method: str, payload: dict) -> dict:
        if not self.token:
            return {"ok": False}
        try:
            r = await self.http.post(
                f"https://api.telegram.org/bot{self.token}/{method}",
                json=payload, timeout=15.0,
            )
            return r.json()
        except Exception as exc:
            log.warning("telegram %s: %s", method, exc.__class__.__name__)
            return {"ok": False}

    async def alert(self, url: str, source: str):
        global _last_alert
        async with _alert_lock:
            gap = time.time() - _last_alert
            if gap < ALERT_MIN_GAP:
                await asyncio.sleep(ALERT_MIN_GAP - gap)
            _last_alert = time.time()

            stamp = datetime.now(timezone.utc).astimezone().strftime(
                "%Y-%m-%d %H:%M:%S %Z")
            text = (
                "🚨 <b>[CLAUDE GUEST PASS]</b>\n\n"
                f"🔗 {html.escape(url)}\n"
                f"📍 {html.escape(source)}\n"
                f"⏰ {html.escape(stamp)}"
            )
            await self._api("sendMessage", {
                "chat_id": self.owner,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            })
            self.alerted += 1
            log.info("ALERT %s <- %s", link_code(url), source)

    async def on_link(self, url: str, source: str):
        code = link_code(url)
        if not code:
            return
        if not await self.store.claim(code, url, source):
            return
        if not await self.is_live(url):
            log.info("dead %s", code)
            return
        await self.alert(url, source)

    async def command_loop(self):
        offset = 0
        while True:
            data = await self._api("getUpdates", {
                "offset": offset, "timeout": 0,
                "allowed_updates": ["message"],
            })
            for upd in data.get("result", []) or []:
                offset = max(offset, int(upd.get("update_id", 0)) + 1)
                msg = upd.get("message") or {}
                chat = str(msg.get("chat", {}).get("id") or "")
                text = (msg.get("text") or "").strip()
                if not chat or not text.startswith("/"):
                    continue
                if chat != self.owner:
                    continue
                if text.startswith("/status"):
                    seen = await self.store.count()
                    await self._api("sendMessage", {
                        "chat_id": chat,
                        "text": (f"alive · seen={seen} · alerts={self.alerted}"),
                    })
            await asyncio.sleep(30)

    async def health_server(self):
        port = int(os.getenv("PORT", "8080"))
        from aiohttp import web

        async def h(request):
            seen = await self.store.count()
            return web.json_response({
                "ok": True,
                "seen": seen,
                "alerts": self.alerted,
            })

        app = web.Application()
        app.router.add_get("/", h)
        app.router.add_get("/health", h)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", port)
        await site.start()
        log.info("health on :%d", port)


async def main():
    h = Hunter()
    await h.start()
    log.info("start seen=%d", await h.store.count())

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass

    tasks = [
        asyncio.create_task(bluesky.stream(h.on_link), name="bluesky"),
        asyncio.create_task(pollers.poll_watch_pages(h.http, h.on_link), name="watch"),
        asyncio.create_task(pollers.poll_duckduckgo(h.http, h.on_link), name="ddg"),
        asyncio.create_task(pollers.poll_bing(h.http, h.on_link), name="bing"),
        asyncio.create_task(pollers.poll_hackernews(h.http, h.on_link), name="hn"),
        asyncio.create_task(pollers.poll_github(h.http, h.on_link), name="gh"),
        asyncio.create_task(pollers.poll_reddit(h.http, h.on_link), name="reddit"),
        asyncio.create_task(pollers.poll_lemmy(h.http, h.on_link), name="lemmy"),
        asyncio.create_task(pollers.poll_mastodon(h.http, h.on_link), name="mastodon"),
        asyncio.create_task(h.command_loop(), name="cmd"),
        asyncio.create_task(h.health_server(), name="health"),
    ]

    await stop.wait()
    log.info("shutting down")
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)

    log.info("bye · alerts=%d", h.alerted)
    if h.http:
        await h.http.aclose()
    if h.store:
        await h.store.close()


if __name__ == "__main__":
    asyncio.run(main())
