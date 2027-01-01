"""Pollers ringan sebagai pengganti cron. Semua async, semua punya
backoff sendiri, satu sumber gagal tidak mematikan yang lain."""
from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus, unquote, urlparse, parse_qs

import httpx

log = logging.getLogger("pollers")

LINK_RE = re.compile(
    r"https?://(?:www\.)?claude\.ai/(?:invite|claim|promo|referral)/[A-Za-z0-9_\-]+",
    re.IGNORECASE,
)

BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
REDDIT_UA = "linux:claude-hunter:v1.0 (by /u/dev)"


def extract(text: str) -> list[str]:
    if not text:
        return []
    cleaned = text.replace("\\/", "/")
    try:
        cleaned = unquote(cleaned)
    except Exception:
        pass
    out, seen = [], set()
    for m in LINK_RE.findall(cleaned):
        u = m.rstrip(").,;\"'<>")
        code = urlparse(u).path.rstrip("/").rsplit("/", 1)[-1]
        if code in seen:
            continue
        seen.add(code)
        out.append(u)
    return out


# Pages yang publik menawarkan guest pass sendiri; kode rotate saat
# mereka dapat pass baru. Ini sumber paling produktif untuk kasus ini.
WATCH_PAGES = [
    "https://spilnoagency.com.ua/en/instructions-us/claude-pro-free-week-guest-pass",
    "https://ismailblogger.com/prompts/claude-pro-free-week/",
    "https://www.digitalleonard.tech/is-claude-cowork-free/",
    "https://www.startuphub.ai/ai-news/artificial-intelligence/2026/how-to-use-claude-ai-free-2026",
    "https://www.layer3labs.io/guides/claude-free-trial",
    "https://madrobot.blog/2026/09/27/claude-referral-link-guest-passes-how-to-refer/",
    "https://ipjudge.org/en/guides/claude-code-guest-pass/",
    "https://www.aifreeapi.com/en/posts/claude-pro-free-trial",
    "https://bonusroam.com/en/reviews/claude",
]


async def _get(client: httpx.AsyncClient, url: str, ua: str = BROWSER_UA,
               timeout: float = 20.0) -> str | None:
    try:
        r = await client.get(url, headers={"User-Agent": ua}, timeout=timeout)
    except Exception as exc:
        log.debug("fetch %s: %s", url, exc.__class__.__name__)
        return None
    if r.status_code >= 400:
        return None
    return r.text


async def poll_watch_pages(client, on_link, interval: float = 45.0):
    """Blog SEO yang memposting pass. Interval 45s: lebih cepat dari ini
    Cloudflare akan 403 (sudah terlihat di log lama)."""
    while True:
        for url in WATCH_PAGES:
            text = await _get(client, url)
            if text:
                host = urlparse(url).netloc
                for link in extract(text):
                    await on_link(link, f"Web ({host})")
            await asyncio.sleep(2.0)
        await asyncio.sleep(interval)


async def poll_duckduckgo(client, on_link, interval: float = 180.0):
    q = '"claude.ai/referral/"'
    while True:
        text = await _get(client, f"https://lite.duckduckgo.com/lite/?q={quote_plus(q)}")
        if text:
            for link in extract(text):
                await on_link(link, "Search (DuckDuckGo)")
        await asyncio.sleep(interval)


async def poll_bing(client, on_link, interval: float = 300.0):
    q = '"claude.ai/referral/"'
    while True:
        text = await _get(client, f"https://www.bing.com/search?q={quote_plus(q)}")
        if text:
            for link in extract(text):
                await on_link(link, "Search (Bing)")
        await asyncio.sleep(interval)


async def poll_hackernews(client, on_link, interval: float = 90.0):
    while True:
        for q in ("claude.ai/referral", "claude.ai/invite"):
            url = ("https://hn.algolia.com/api/v1/search_by_date?query="
                   + quote_plus(q) + "&hitsPerPage=50")
            text = await _get(client, url)
            if text:
                for link in extract(text):
                    await on_link(link, "Hacker News")
            await asyncio.sleep(2.0)
        await asyncio.sleep(interval)


async def poll_github(client, on_link, interval: float = 120.0):
    while True:
        for q in ('"claude.ai/referral"', '"Claude guest pass"'):
            url = ("https://api.github.com/search/issues?q=" + quote_plus(q)
                   + "&per_page=20&sort=created&order=desc")
            text = await _get(client, url)
            if text:
                for link in extract(text):
                    await on_link(link, "GitHub")
            await asyncio.sleep(6.0)   # unauth GitHub = 10 req/min
        await asyncio.sleep(interval)


async def poll_reddit(client, on_link, interval: float = 120.0):
    """old.reddit kadang lolos dari blokir datacenter; kalau tetap 403,
    sumber ini akan diam (tidak mati, hanya diam)."""
    urls = [
        "https://old.reddit.com/r/ClaudeAI/new.json?limit=25",
        "https://www.reddit.com/search.json?q=claude+invite&sort=new&limit=25",
    ]
    while True:
        for u in urls:
            text = await _get(client, u, REDDIT_UA)
            if text:
                for link in extract(text):
                    await on_link(link, "Reddit")
            await asyncio.sleep(3.0)
        await asyncio.sleep(interval)


async def poll_lemmy(client, on_link, interval: float = 240.0):
    hosts = ("lemmy.world", "lemmy.ml", "lemmy.zip", "discuss.tchncs.de",
             "programming.dev")
    while True:
        for host in hosts:
            url = (f"https://{host}/api/v3/search?q="
                   + quote_plus("claude.ai/referral")
                   + "&type_=All&sort=New&limit=50")
            text = await _get(client, url, timeout=12.0)
            if text:
                for link in extract(text):
                    await on_link(link, f"Lemmy ({host})")
            await asyncio.sleep(3.0)
        await asyncio.sleep(interval)


async def poll_mastodon(client, on_link, interval: float = 180.0):
    hosts = ("mastodon.social", "hachyderm.io", "mstdn.social", "techhub.social")
    while True:
        for host in hosts:
            url = (f"https://{host}/api/v2/search?q="
                   + quote_plus("claude.ai/referral")
                   + "&type=statuses&limit=20")
            text = await _get(client, url, timeout=12.0)
            if text:
                for link in extract(text):
                    await on_link(link, f"Mastodon ({host})")
            await asyncio.sleep(3.0)
        await asyncio.sleep(interval)
