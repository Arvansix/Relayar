#!/usr/bin/env python3
"""Claude Pro invite link hunter.

Single-run scanner for cron: checks public Reddit JSON, public Telegram
channel previews (t.me/s/<channel>), and DuckDuckGo Lite for
claude.ai/invite|claim|promo links, deduplicates via seen_links.txt,
and alerts via Telegram Bot API.

Usage:
    python3 hunter.py [--dry-run] [--no-validate]

--dry-run: scan and log only; sends nothing and does not mark links seen.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote_plus, unquote, urlparse, parse_qs

import httpx
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
SEEN_FILE = BASE_DIR / "seen_links.txt"
LOG_FILE = BASE_DIR / "hunter.log"
COOLDOWN_FILE = BASE_DIR / "host_cooldown.json"
SUBSCRIBERS_FILE = BASE_DIR / "subscribers.json"
# A host that answers 403/429 is left alone for this long (or its
# Retry-After, if longer) instead of being retried every 5-minute pass.
COOLDOWN_SECONDS = 6 * 3600

load_dotenv(BASE_DIR / ".env")


def _sanitize_no_proxy() -> None:
    """httpx raises InvalidURL on bare/bracketed IPv6 entries in NO_PROXY
    (e.g. '::1', '[::1]'), which some hosts set by default. Drop IPv6
    entries, keep hostnames/IPv4, so proxying still works."""
    for key in ("NO_PROXY", "no_proxy"):
        raw = os.environ.get(key)
        if not raw:
            continue
        kept = [
            part.strip()
            for part in raw.split(",")
            if part.strip() and "::" not in part and not part.strip().startswith("[")
        ]
        os.environ[key] = ",".join(kept)


_sanitize_no_proxy()

LINK_RE = re.compile(
    r"https?://(?:www\.)?claude\.ai/(?:invite|claim|promo|referral)/[A-Za-z0-9_\-]+",
    re.IGNORECASE,
)

REDDIT_URLS = [
    "https://www.reddit.com/r/ClaudeAI/new.json?limit=25",
    "https://www.reddit.com/search.json?q=claude+invite+OR+claude+pro+trial&sort=new&limit=25",
]
REDDIT_UA = "linux:claude-hunter:v1.0 (by /u/dev)"
BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
REQUEST_DELAY_SECONDS = 2.0  # respectful pacing between source requests


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    line = f"[{stamp}] {message}"
    print(line, flush=True)
    try:
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as exc:
        print(f"warning: cannot write log: {exc}", file=sys.stderr)


def load_seen() -> set[str]:
    if not SEEN_FILE.exists():
        SEEN_FILE.touch()
        return set()
    return {
        line.strip()
        for line in SEEN_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()
        if line.strip()
    }


def mark_seen(url: str) -> None:
    with SEEN_FILE.open("a", encoding="utf-8") as fh:
        fh.write(url + "\n")


def extract(text: str) -> list[str]:
    if not text:
        return []
    # Unescape common encodings so links hidden in JSON/HTML still match.
    cleaned = html.unescape(text).replace("\\/", "/")
    try:
        cleaned = unquote(cleaned)
    except Exception:
        pass
    found: list[str] = []
    for match in LINK_RE.findall(cleaned):
        url = match.rstrip(").,;\"'<>")
        code = url.rsplit("/", 1)[-1]
        # Referral codes are 10 chars in practice; shorter hits are
        # truncated OCR/search snippets, not usable links.
        if "/referral/" in url.lower() and len(code) < 9:
            continue
        if url not in found:
            found.append(url)
    return found


def _load_cooldowns() -> dict[str, float]:
    try:
        data = json.loads(COOLDOWN_FILE.read_text(encoding="utf-8"))
        return {str(k): float(v) for k, v in data.items()}
    except (OSError, ValueError, AttributeError):
        return {}


def _save_cooldowns(cooldowns: dict[str, float]) -> None:
    try:
        COOLDOWN_FILE.write_text(json.dumps(cooldowns), encoding="utf-8")
    except OSError as exc:
        log(f"WARN cannot write cooldown file: {exc}")


def _start_cooldown(host: str, retry_after: str | None) -> None:
    seconds = COOLDOWN_SECONDS
    if retry_after and retry_after.strip().isdigit():
        seconds = max(seconds, int(retry_after.strip()))
    cooldowns = _load_cooldowns()
    cooldowns[host] = time.time() + seconds
    _save_cooldowns(cooldowns)
    log(f"INFO {host} on cooldown for {seconds // 3600}h after block/rate-limit")


def fetch(client: httpx.Client, url: str, user_agent: str) -> str | None:
    host = urlparse(url).netloc
    until = _load_cooldowns().get(host, 0)
    if until > time.time():
        log(f"INFO skip {host}: cooldown until "
            f"{datetime.fromtimestamp(until).strftime('%H:%M %Z')}")
        return None
    try:
        resp = client.get(url, headers={"User-Agent": user_agent})
    except httpx.HTTPError as exc:
        log(f"ERROR fetch {url}: {exc.__class__.__name__}: {exc}")
        return None
    if resp.status_code in (403, 429):
        # Blocked or rate-limited: stop asking this host for a while
        # instead of retrying (or escalating) on every pass.
        log(f"WARN HTTP {resp.status_code} from {url}")
        _start_cooldown(host, resp.headers.get("Retry-After"))
        return None
    if resp.status_code >= 400:
        log(f"WARN HTTP {resp.status_code} from {url}")
        return None
    return resp.text


def scan_reddit(client: httpx.Client) -> list[tuple[str, str]]:
    results: list[tuple[str, str]] = []
    for url in REDDIT_URLS:
        text = fetch(client, url, REDDIT_UA)
        if text:
            for link in extract(text):
                results.append((link, "Reddit"))
        time.sleep(REQUEST_DELAY_SECONDS)
    return results


def scan_telegram_channels(client: httpx.Client) -> list[tuple[str, str]]:
    raw = os.getenv("TELEGRAM_CHANNELS", "").strip()
    channels = [c.strip().lstrip("@") for c in raw.split(",") if c.strip()]
    results: list[tuple[str, str]] = []
    for channel in channels:
        url = f"https://t.me/s/{channel}"
        text = fetch(client, url, BROWSER_UA)
        if text:
            # Prefer parsed text, but regex over raw HTML catches hrefs too.
            try:
                from selectolax.lexbor import LexborHTMLParser as HTMLParser

                tree = HTMLParser(text)
                visible = tree.body.text(separator="\n") if tree.body else ""
            except Exception:
                visible = ""
            for link in extract(visible + "\n" + text):
                results.append((link, f"Telegram (@{channel})"))
        time.sleep(REQUEST_DELAY_SECONDS)
    return results


def scan_duckduckgo(client: httpx.Client) -> list[tuple[str, str]]:
    query = '"claude.ai/referral/" OR "claude.ai/invite/" OR "claude.ai/claim/"'
    url = f"https://lite.duckduckgo.com/lite/?q={quote_plus(query)}"
    text = fetch(client, url, BROWSER_UA)
    if not text:
        return []
    results: list[tuple[str, str]] = []
    for link in extract(text):
        results.append((link, "Search (DuckDuckGo)"))
    # DDG wraps result URLs in /l/?uddg=<encoded>; unwrap those too.
    try:
        from selectolax.lexbor import LexborHTMLParser as HTMLParser

        tree = HTMLParser(text)
        for node in tree.css("a[href]"):
            href = node.attributes.get("href") or ""
            qs = parse_qs(urlparse(href).query)
            for target in qs.get("uddg", []):
                for link in extract(target):
                    results.append((link, "Search (DuckDuckGo)"))
    except Exception as exc:
        log(f"WARN DuckDuckGo parse failed: {exc}")
    return results

def scan_hackernews(client: httpx.Client) -> list[tuple[str, str]]:
    results: list[tuple[str, str]] = []
    for query in ("claude.ai/referral", "claude.ai/invite"):
        url = ("https://hn.algolia.com/api/v1/search_by_date?query="
               + quote_plus(query) + "&hitsPerPage=50")
        text = fetch(client, url, BROWSER_UA)
        if text:
            for link in extract(text):
                results.append((link, "Hacker News"))
        time.sleep(REQUEST_DELAY_SECONDS)
    return results


def scan_github(client: httpx.Client) -> list[tuple[str, str]]:
    url = ("https://api.github.com/search/issues?q="
           + quote_plus('"claude.ai/referral"')
           + "&per_page=20&sort=created&order=desc")
    text = fetch(client, url, BROWSER_UA)
    return [(link, "GitHub") for link in extract(text)] if text else []


def scan_bing(client: httpx.Client) -> list[tuple[str, str]]:
    url = "https://www.bing.com/search?q=" + quote_plus('"claude.ai/referral/"')
    text = fetch(client, url, BROWSER_UA)
    return [(link, "Search (Bing)") for link in extract(text)] if text else []

# Pages that publicly offer their own guest passes; codes rotate when
# they get new passes, so re-checking catches fresh links.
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


def scan_watch_pages(client: httpx.Client) -> list[tuple[str, str]]:
    results: list[tuple[str, str]] = []
    for url in WATCH_PAGES:
        text = fetch(client, url, BROWSER_UA)
        if text:
            host = urlparse(url).netloc
            for link in extract(text):
                if "XXXX" not in link:  # placeholder in guides
                    results.append((link, f"Web ({host})"))
        time.sleep(REQUEST_DELAY_SECONDS)
    return results


def _recent_iso(value: str | None, days: int = 7) -> bool:
    if not value:
        return False
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return dt >= datetime.now(timezone.utc) - timedelta(days=days)


def scan_lemmy(client: httpx.Client) -> list[tuple[str, str]]:
    """Federated Lemmy instances; only posts/comments from the last 7 days."""
    results: list[tuple[str, str]] = []
    for host in ("lemmy.world", "lemmy.ml", "lemm.ee", "feddit.org",
                 "sopuli.xyz", "programming.dev", "discuss.tchncs.de",
                 "lemmy.zip", "feddit.uk", "piefed.social"):
        url = (f"https://{host}/api/v3/search?q=" + quote_plus("claude.ai/referral")
               + "&type_=All&sort=New&limit=50")
        text = fetch(client, url, BROWSER_UA)
        if not text:
            continue
        try:
            data = json.loads(text)
        except ValueError:
            continue
        for kind in ("posts", "comments"):
            for item in data.get(kind, []) or []:
                obj = item.get("post") or item.get("comment") or {}
                if not _recent_iso(obj.get("published")):
                    continue
                body = " ".join(str(obj.get(k) or "") for k in ("name", "body", "url"))
                for link in extract(body):
                    results.append((link, f"Lemmy ({host})"))
        time.sleep(REQUEST_DELAY_SECONDS)
    return results


def scan_mastodon(client: httpx.Client) -> list[tuple[str, str]]:
    """Public Mastodon search on large instances; last 7 days only."""
    results: list[tuple[str, str]] = []
    for host in ("mastodon.social", "fosstodon.org", "hachyderm.io",
                 "infosec.exchange", "mstdn.social", "techhub.social"):
        url = (f"https://{host}/api/v2/search?q=" + quote_plus("claude.ai/referral")
               + "&type=statuses&limit=20")
        text = fetch(client, url, BROWSER_UA)
        if not text:
            continue
        try:
            data = json.loads(text)
        except ValueError:
            continue
        for status in data.get("statuses", []) or []:
            if not _recent_iso(status.get("created_at")):
                continue
            for link in extract(str(status.get("content") or "")):
                results.append((link, f"Mastodon ({host})"))
        time.sleep(REQUEST_DELAY_SECONDS)
    return results


def scan_more_search_engines(client: httpx.Client) -> list[tuple[str, str]]:
    """Additional public search engines beyond DuckDuckGo/Bing."""
    queries = ('"claude.ai/referral/"', '"Claude guest pass" referral link')
    engines = (
        ("Mojeek", "https://www.mojeek.com/search?q={q}"),
        ("Qwant", "https://www.qwant.com/?q={q}&t=web"),
        ("Startpage", "https://www.startpage.com/sp/search?query={q}"),
        ("Brave", "https://search.brave.com/search?q={q}&source=web"),
        ("Ecosia", "https://www.ecosia.org/search?q={q}"),
    )
    results: list[tuple[str, str]] = []
    for name, template in engines:
        for query in queries:
            text = fetch(client, template.format(q=quote_plus(query)), BROWSER_UA)
            if text:
                for link in extract(text):
                    results.append((link, f"Search ({name})"))
            time.sleep(REQUEST_DELAY_SECONDS)
    return results


def scan_code_search(client: httpx.Client) -> list[tuple[str, str]]:
    """Public code-search indexes that expose referral links in repos/gists."""
    results: list[tuple[str, str]] = []
    urls = (
        ("grep.app", "https://grep.app/api/search?q=" + quote_plus("claude.ai/referral")),
        ("GitHub issues", "https://api.github.com/search/issues?q="
         + quote_plus('"claude.ai/referral" guest pass') + "&per_page=20&sort=created&order=desc"),
        ("GitHub issues", "https://api.github.com/search/issues?q="
         + quote_plus('"Claude guest pass"') + "&per_page=20&sort=created&order=desc"),
    )
    for name, url in urls:
        text = fetch(client, url, BROWSER_UA)
        if text:
            for link in extract(text):
                results.append((link, name))
        time.sleep(REQUEST_DELAY_SECONDS)
    return results


def is_plausibly_live(client: httpx.Client, url: str) -> bool:
    """Fast HEAD check. Only a definite 404/410 counts as dead;
    redirects, 403s, and network errors are treated as unknown/keep."""
    try:
        resp = client.head(url, headers={"User-Agent": BROWSER_UA})
        if resp.status_code in (404, 410):
            return False
        if resp.status_code == 405:  # HEAD not allowed; try a light GET
            resp = client.get(url, headers={"User-Agent": BROWSER_UA})
            return resp.status_code not in (404, 410)
        return True
    except httpx.HTTPError:
        return True


def _telegram_token() -> str:
    return os.getenv("TELEGRAM_BOT_TOKEN", "").strip()


def _owner_chat_id() -> str:
    return os.getenv("TELEGRAM_CHAT_ID", "").strip()


def _load_subscriber_state() -> dict:
    try:
        data = json.loads(SUBSCRIBERS_FILE.read_text(encoding="utf-8"))
        subscribers = [str(x) for x in data.get("subscribers", []) if str(x).strip()]
        return {"subscribers": sorted(set(subscribers)), "offset": int(data.get("offset", 0))}
    except (OSError, ValueError, AttributeError, TypeError):
        return {"subscribers": [], "offset": 0}


def _save_subscriber_state(state: dict) -> None:
    SUBSCRIBERS_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")
    try:
        SUBSCRIBERS_FILE.chmod(0o600)
    except OSError:
        pass


def _telegram_api(client: httpx.Client, method: str, payload: dict) -> tuple[int, dict]:
    token = _telegram_token()
    if not token:
        return 0, {"ok": False, "description": "TELEGRAM_BOT_TOKEN not set"}
    try:
        resp = client.post(f"https://api.telegram.org/bot{token}/{method}", json=payload)
    except httpx.HTTPError as exc:
        log(f"ERROR Telegram {method} failed: {exc.__class__.__name__}")
        return 0, {"ok": False, "description": exc.__class__.__name__}
    try:
        data = resp.json()
    except ValueError:
        data = {"ok": False, "description": resp.text[:200]}
    return resp.status_code, data


def _send_telegram_text(client: httpx.Client, chat_id: str, text: str) -> tuple[bool, int]:
    status, data = _telegram_api(client, "sendMessage", {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    })
    return status == 200 and bool(data.get("ok")), status


def process_telegram_updates(client: httpx.Client, poll_timeout: int = 0) -> int:
    """Public subscription handling: anyone sending /start receives Claude alerts.

    /stop unsubscribes. Returns number of updates processed.
    """
    state = _load_subscriber_state()
    subscribers = set(state["subscribers"])
    payload = {"timeout": poll_timeout, "allowed_updates": ["message"]}
    if state["offset"]:
        payload["offset"] = state["offset"]
    status, data = _telegram_api(client, "getUpdates", payload)
    if status != 200 or not data.get("ok"):
        if status:
            log(f"WARN Telegram getUpdates HTTP {status}")
        return 0
    updates = data.get("result") or []
    changed = False
    for update in updates:
        update_id = update.get("update_id")
        if isinstance(update_id, int):
            state["offset"] = max(state["offset"], update_id + 1)
            changed = True
        message = update.get("message") or {}
        chat = message.get("chat") or {}
        chat_id = str(chat.get("id") or "")
        text = str(message.get("text") or "").strip()
        if not chat_id or not text.startswith("/"):
            continue
        command = text.split()[0].split("@")[0].lower()
        if command == "/start":
            already = chat_id in subscribers
            subscribers.add(chat_id)
            changed = True
            reply = (
                "✅ <b>Claude Guest Pass Hunter aktif.</b>\n\n"
                "Kamu akan menerima notifikasi link guest pass Claude baru yang ditemukan bot ini.\n"
                "Kirim /stop untuk berhenti."
                if not already else
                "✅ Kamu sudah terdaftar. Notifikasi link guest pass Claude tetap aktif.\nKirim /stop untuk berhenti."
            )
            _send_telegram_text(client, chat_id, reply)
            log(f"INFO Telegram subscriber {'already' if already else 'added'} total={len(subscribers)}")
        elif command == "/stop":
            subscribers.discard(chat_id)
            changed = True
            _send_telegram_text(client, chat_id, "🛑 Notifikasi link guest pass Claude dihentikan. Kirim /start untuk aktif lagi.")
            log(f"INFO Telegram subscriber removed total={len(subscribers)}")
        elif command in ("/status", "/help"):
            active = chat_id in subscribers
            _send_telegram_text(
                client,
                chat_id,
                "🤖 <b>Claude Guest Pass Hunter</b>\n"
                f"Status kamu: {'aktif ✅' if active else 'tidak aktif'}\n"
                "Kirim /start untuk menerima notifikasi link Claude baru.\n"
                "Kirim /stop untuk berhenti.",
            )
    if changed:
        state["subscribers"] = sorted(subscribers)
        _save_subscriber_state(state)
    return len(updates)


def send_telegram(client: httpx.Client, url: str, source: str) -> bool:
    if not _telegram_token():
        log("ERROR TELEGRAM_BOT_TOKEN not set in .env")
        return False
    # Pick up new /start subscribers before broadcasting.
    process_telegram_updates(client, poll_timeout=0)
    state = _load_subscriber_state()
    recipients = []
    owner = _owner_chat_id()
    if owner:
        recipients.append(owner)
    for chat_id in state["subscribers"]:
        if chat_id not in recipients:
            recipients.append(chat_id)
    if not recipients:
        log("ERROR no Telegram recipients configured")
        return False
    stamp = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    text = (
        "🚨 <b>[CLAUDE PRO INVITE DETECTED]</b> 🚨\n\n"
        f"🔗 Link: {html.escape(url)}\n"
        f"📍 Source: {html.escape(source)}\n"
        f"⏰ Time: {html.escape(stamp)}\n\n"
        "Kirim /stop untuk berhenti menerima notifikasi."
    )
    delivered = 0
    blocked = []
    for chat_id in recipients:
        ok, status = _send_telegram_text(client, chat_id, text)
        if ok:
            delivered += 1
        elif status == 403 and chat_id != owner:
            blocked.append(chat_id)
        time.sleep(0.05)
    if blocked:
        state["subscribers"] = [x for x in state["subscribers"] if x not in blocked]
        _save_subscriber_state(state)
        log(f"INFO removed {len(blocked)} blocked Telegram subscribers")
    log(f"INFO Telegram broadcast delivered={delivered}/{len(recipients)}")
    return delivered > 0

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="scan and log only; send nothing, mark nothing seen")
    parser.add_argument("--no-validate", action="store_true",
                        help="skip the HEAD liveness check")
    args = parser.parse_args()

    seen = load_seen()
    log(f"scan start dry_run={args.dry_run} seen_count={len(seen)}")

    found: list[tuple[str, str]] = []
    with httpx.Client(timeout=30.0, follow_redirects=True) as client:
        scanners = (scan_reddit, scan_telegram_channels, scan_duckduckgo,
                    scan_hackernews, scan_github, scan_bing, scan_watch_pages,
                    scan_lemmy, scan_mastodon, scan_more_search_engines,
                    scan_code_search)
        for scanner in scanners:
            try:
                found.extend(scanner(client))
            except Exception as exc:  # one bad source must not kill the pass
                log(f"ERROR {scanner.__name__}: {exc.__class__.__name__}: {exc}")

        # Deduplicate within this pass, preserving first source seen.
        unique: dict[str, str] = {}
        for url, source in found:
            unique.setdefault(url, source)

        new_links = {u: s for u, s in unique.items() if u not in seen}
        log(f"scanned_sources={len(scanners)} candidates={len(unique)} new={len(new_links)}")

        sent = 0
        for url, source in new_links.items():
            if not args.no_validate and not is_plausibly_live(client, url):
                log(f"skip dead link (404/410): {url}")
                if not args.dry_run:
                    mark_seen(url)  # don't re-check dead links every pass
                continue
            if args.dry_run:
                log(f"DRY-RUN would alert: {url} via {source}")
                continue
            if send_telegram(client, url, source):
                mark_seen(url)
                sent += 1
                log(f"alert sent: {url} via {source}")
            else:
                log(f"alert FAILED (will retry next pass): {url}")
            time.sleep(1.0)  # Telegram-friendly pacing

    log(f"scan done new={len(new_links)} sent={sent if not args.dry_run else 0}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
