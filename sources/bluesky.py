"""Jetstream: real-time filtered firehose Bluesky. JSON, ~500KB/s,
bisa difilter per-collection. Sub-detik setelah post di-publish."""
from __future__ import annotations

import asyncio
import json
import logging
import re

import websockets

log = logging.getLogger("bluesky")

ENDPOINTS = [
    "wss://jetstream2.us-east.bsky.network/subscribe",
    "wss://jetstream1.us-west.bsky.network/subscribe",
]
COLLECTIONS = "app.bsky.feed.post"

LINK_RE = re.compile(
    r"https?://(?:www\.)?claude\.ai/(?:invite|claim|promo|referral)/[A-Za-z0-9_\-]+",
    re.IGNORECASE,
)


async def stream(on_link) -> None:
    """Loop selamanya. on_link(url: str, source: str) dipanggil per temuan."""
    idx = 0
    while True:
        url = f"{ENDPOINTS[idx % len(ENDPOINTS)]}?wantedCollections={COLLECTIONS}"
        idx += 1
        try:
            async with websockets.connect(
                url, max_size=2**23, ping_interval=20, ping_timeout=20
            ) as ws:
                log.info("connected %s", url.split("?")[0])
                async for raw in ws:
                    try:
                        ev = json.loads(raw)
                    except ValueError:
                        continue
                    if ev.get("kind") != "commit":
                        continue
                    commit = ev.get("commit") or {}
                    if commit.get("collection") != COLLECTIONS:
                        continue
                    record = commit.get("record") or {}
                    text = record.get("text") or ""
                    if not text:
                        continue
                    for link in LINK_RE.findall(text):
                        handle = (ev.get("did") or "bsky")[:24]
                        await on_link(link.rstrip(".,;\"'"), f"Bluesky ({handle})")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("jetstream drop: %s: %s — retry in 3s",
                        exc.__class__.__name__, exc)
            await asyncio.sleep(3)
