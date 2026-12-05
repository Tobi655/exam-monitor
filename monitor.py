#!/usr/bin/env python3
"""
Exam / admission notice monitor.

Flow per site:  fetch (HTTP -> headless browser fallback) -> extract notices
                -> insert into Supabase (atomic dedup) -> Telegram alert for NEW rows only.

Usage
  python monitor.py                       # normal run (needs env vars, see README)
  python monitor.py --dry-run             # fetch + parse + print, no DB, no Telegram
  python monitor.py --dry-run --only jeemain,cetcell
  python monitor.py --dry-run --tier fast # only sites with tier: fast
  python monitor.py --inspect URL         # print candidate CSS selectors for a page
  python monitor.py --inspect URL --browser
  python monitor.py --test-telegram       # send a hello message to your chats
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import html
import logging
import os
import re
import sys
import pathlib
import unicodedata
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import httpx
import yaml
from bs4 import BeautifulSoup

try:
    import lxml  # noqa: F401
    PARSER = "lxml"
except ImportError:  # e.g. Termux without libxml2
    PARSER = "html.parser"

def load_dotenv(path: pathlib.Path | None = None) -> None:
    """Minimal .env loader. Real environment variables (e.g. GitHub Secrets) always win."""
    p = path or pathlib.Path(__file__).with_name(".env")
    if not p.is_file():
        return                      # on GitHub Actions there is no .env: no-op
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:]
        key, val = line.split("=", 1)
        val = val.strip()
        if val[:1] in ("'", '"') and val.count(val[0]) >= 2:
            val = val[1:val.index(val[0], 1)]          # quoted: keep everything inside
        else:
            val = re.split(r"\s+#", val, maxsplit=1)[0].strip()  # drop inline comment
        os.environ.setdefault(key.strip(), val)


load_dotenv()

RUNNER = os.environ.get("RUNNER", "cloud")  # "cloud" (GitHub Actions) or "india" (Termux / home box)
FAIL_ALERT_AFTER = 3                        # consecutive failed runs before an admin alert
FLOOD_LIMIT = int(os.environ.get("FLOOD_LIMIT", "15"))  # more new items than this in one run = likely site redesign

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-IN,en;q=0.9",
}
BLOCK_MARKERS = (
    "just a moment", "cf-chl", "attention required", "access denied",
    "request unsuccessful", "_incapsula_", "checking your browser",
)

log = logging.getLogger("monitor")


class FetchError(Exception):
    """Page could not be fetched / was blocked / failed the sanity check."""


# --------------------------------------------------------------------------- #
# Normalisation & fingerprints
# --------------------------------------------------------------------------- #
def norm_title(t: str) -> str:
    t = unicodedata.normalize("NFKC", t or "")
    t = re.sub(r"\(\s*[\d.,]+\s*(kb|mb)\s*\)", "", t, flags=re.I)        # "(123 KB)"
    t = re.sub(r"^\s*new\b[\s:\-]*|[\s:\-]*\bnew\s*$", "", t, flags=re.I)  # NEW badges
    return re.sub(r"\s+", " ", t).strip()


def canon_url(u: str | None) -> str | None:
    if not u or u.strip().lower().startswith(("javascript:", "#", "mailto:", "tel:")):
        return None
    p = urlparse(u.strip())
    q = sorted((k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
               if not k.lower().startswith("utm_"))
    return urlunparse((p.scheme, p.netloc.lower(), p.path, "", urlencode(q), ""))


def fingerprint(site_id: str, url: str | None, title: str) -> str:
    if url and urlparse(url).path.lower().endswith(".pdf"):
        basis = url                                  # PDFs are unique per notice
    else:
        basis = f"{url or ''}|{title.lower()}"       # portal links: URL + title
    return hashlib.sha256(f"{site_id}|{basis}".encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# Extraction
# --------------------------------------------------------------------------- #
def extract(page_html: str, site: dict) -> list[dict]:
    soup = BeautifulSoup(page_html, PARSER)
    items: list[dict] = []
    seen: set[str] = set()
    route = site.get("tags") or {}
    for node in soup.select(site["item"]):
        a = node if node.name == "a" else node.select_one("a[href]")
        title_node = node.select_one(site["title"]) if site.get("title") else node
        title = norm_title(title_node.get_text(" ", strip=True)) if title_node else ""
        if len(title) < 8:
            continue
        href = a.get("href") if a is not None else None
        url = canon_url(urljoin(site["url"], href)) if href else None
        if site.get("exclude") and re.search(site["exclude"], title):
            continue
        tags = [t for t, rx in route.items() if re.search(rx, title)]
        if route and not tags:
            continue  # keyword routing: drop notices that match no tag
        fp = fingerprint(site["id"], url, title)
        if fp in seen:
            continue
        seen.add(fp)
        items.append({"site_id": site["id"], "fingerprint": fp,
                      "title": title, "url": url, "tags": tags})
    return items


def _sig(el, depth: int = 4) -> str:
    parts, cur = [], el
    for _ in range(depth):
        if cur is None or cur.name in (None, "[document]", "html", "body"):
            break
        s = cur.name
        if cur.get("id"):
            s += "#" + cur["id"]
        elif cur.get("class"):
            s += "." + cur["class"][0]
        parts.append(s)
        cur = cur.parent
    return " > ".join(reversed(parts))


def suggest_selectors(page_html: str, top: int = 6) -> list[tuple[str, int, list[str]]]:
    """Heuristic: group meaningful links by their ancestor signature; big groups are notice lists."""
    soup = BeautifulSoup(page_html, PARSER)
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    groups: dict[str, list[str]] = {}
    for a in soup.select("a[href]"):
        if a.find_parent(["footer", "nav", "header"]):
            continue
        text = norm_title(a.get_text(" ", strip=True))
        if len(text) < 15:
            continue
        groups.setdefault(_sig(a), []).append(text)
    ranked = sorted(groups.items(), key=lambda kv: -len(kv[1]))
    return [(sig, len(v), v[:3]) for sig, v in ranked[:top] if len(v) >= 3]


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #
def looks_blocked(status: int, body: str) -> bool:
    if status in (403, 429, 503):
        return True
    return any(m in body[:4000].lower() for m in BLOCK_MARKERS)


async def fetch_http(client: httpx.AsyncClient, url: str) -> str:
    last: Exception | None = None
    for attempt in range(2):
        try:
            r = await client.get(url, timeout=30)
            if looks_blocked(r.status_code, r.text):
                raise FetchError(f"blocked/challenge (HTTP {r.status_code})")
            r.raise_for_status()
            return r.text
        except (httpx.HTTPError, FetchError) as e:
            last = e
            await asyncio.sleep(2 * (attempt + 1))
    raise FetchError(str(last))


class BrowserPool:
    """Lazily starts one Chromium (cloud runner only). browser is None if unavailable."""

    def __init__(self):
        self.pw = None
        self.browser = None

    async def __aenter__(self):
        if RUNNER != "cloud":
            return self
        try:
            from playwright.async_api import async_playwright
            self.pw = await async_playwright().start()
            self.browser = await self.pw.chromium.launch(headless=True)
        except Exception as e:  # missing package / browser not installed
            log.warning("Browser tier unavailable: %s", e)
            self.browser = None
        return self

    async def __aexit__(self, *exc):
        if self.browser:
            await self.browser.close()
        if self.pw:
            await self.pw.stop()

    async def fetch(self, site: dict) -> str:
        if self.browser is None:
            raise FetchError("browser tier unavailable on this runner")
        ctx = await self.browser.new_context(
            user_agent=UA, locale="en-IN", timezone_id="Asia/Kolkata",
            viewport={"width": 1366, "height": 900},
            ignore_https_errors=not site.get("verify_ssl", True),
        )
        try:
            page = await ctx.new_page()
            await page.route(
                "**/*",
                lambda route: route.abort()
                if route.request.resource_type in ("image", "font", "media")
                else route.continue_(),
            )
            await page.goto(site["url"], wait_until="domcontentloaded", timeout=45_000)
            body = ""
            for _ in range(4):  # give non-interactive challenge pages time to clear
                body = await page.content()
                if not looks_blocked(200, body):
                    break
                await page.wait_for_timeout(5_000)
            else:
                raise FetchError("challenge page did not clear")
            if site.get("wait_for"):
                await page.wait_for_selector(site["wait_for"], timeout=20_000)
            else:
                try:
                    await page.wait_for_load_state("networkidle", timeout=15_000)
                except Exception:
                    pass
            return await page.content()
        except FetchError:
            raise
        except Exception as e:
            raise FetchError(f"browser error: {e}") from e
        finally:
            await ctx.close()


async def get_items(site, http_client, pool: BrowserPool, browser_sem) -> list[dict]:
    mode = site.get("mode", "auto")
    min_items = int(site.get("min_items", 1))
    if mode in ("auto", "static"):
        try:
            items = extract(await fetch_http(http_client, site["url"]), site)
            if len(items) >= min_items:
                return items
            if mode == "static":
                raise FetchError(f"only {len(items)} items (< min_items={min_items})")
            log.info("%s: HTTP gave %d items, escalating to browser", site["id"], len(items))
        except FetchError as e:
            if mode == "static":
                raise
            log.info("%s: HTTP tier failed (%s), escalating to browser", site["id"], e)
    async with browser_sem:
        items = extract(await pool.fetch(site), site)
    if len(items) < min_items:
        raise FetchError(f"parse sanity check failed: {len(items)} items < min_items={min_items}")
    return items


# --------------------------------------------------------------------------- #
# Supabase (PostgREST)
# --------------------------------------------------------------------------- #
class DB:
    def __init__(self, client: httpx.AsyncClient, url: str, key: str):
        self.c = client
        self.base = url.rstrip("/") + "/rest/v1"
        self.h = {"apikey": key, "Content-Type": "application/json"}
        if not key.startswith("sb_"):            # legacy JWT service_role key also goes in Authorization
            self.h["Authorization"] = f"Bearer {key}"

    async def state(self, site_id: str) -> dict | None:
        r = await self.c.get(f"{self.base}/site_state", headers=self.h,
                             params={"site_id": f"eq.{site_id}"})
        r.raise_for_status()
        rows = r.json()
        return rows[0] if rows else None

    async def insert_new(self, rows: list[dict], already_notified: bool) -> list[dict]:
        """Insert; rows whose fingerprint already exists are silently skipped."""
        if not rows:
            return []
        now = datetime.now(timezone.utc).isoformat()
        payload = [{**r, "notified_at": now if already_notified else None} for r in rows]
        r = await self.c.post(
            f"{self.base}/notices", params={"on_conflict": "fingerprint"}, json=payload,
            headers={**self.h, "Prefer": "resolution=ignore-duplicates,return=representation"},
        )
        r.raise_for_status()
        return r.json()

    async def pending(self, site_id: str) -> list[dict]:
        r = await self.c.get(f"{self.base}/notices", headers=self.h, params={
            "site_id": f"eq.{site_id}", "notified_at": "is.null", "order": "id.asc"})
        r.raise_for_status()
        return r.json()

    async def mark_sent(self, ids: list[int]) -> None:
        if not ids:
            return
        r = await self.c.patch(
            f"{self.base}/notices", headers=self.h,
            params={"id": f"in.({','.join(map(str, ids))})"},
            json={"notified_at": datetime.now(timezone.utc).isoformat()},
        )
        r.raise_for_status()

    async def upsert_state(self, site_id: str, **fields) -> None:
        r = await self.c.post(
            f"{self.base}/site_state", params={"on_conflict": "site_id"},
            json={"site_id": site_id, **fields},
            headers={**self.h, "Prefer": "resolution=merge-duplicates"},
        )
        r.raise_for_status()


# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #
class Telegram:
    def __init__(self, client: httpx.AsyncClient, token: str, chat: str, admin: str):
        base = os.environ.get("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")
        self.c, self.api, self.chat, self.admin = client, f"{base}/bot{token}", chat, admin

    async def send(self, chat: str, text: str) -> None:
        for _ in range(4):
            r = await self.c.post(f"{self.api}/sendMessage", json={
                "chat_id": chat, "text": text, "parse_mode": "HTML",
                "disable_web_page_preview": True})
            if r.status_code == 429:
                await asyncio.sleep(r.json().get("parameters", {}).get("retry_after", 5) + 1)
                continue
            if r.status_code >= 400:
                raise RuntimeError(f"Telegram {r.status_code}: {r.text[:200]}")
            return
        raise RuntimeError("Telegram rate-limited repeatedly")


def build_messages(site_name: str, rows: list[dict], limit: int = 3800) -> list[tuple[str, list[int]]]:
    """Split rows into Telegram-safe messages (<4096 chars). Returns [(text, [row ids])]."""
    head = f"🔔 <b>{html.escape(site_name)}</b>"
    msgs: list[tuple[str, list[int]]] = []
    lines: list[str] = []
    ids: list[int] = []

    def flush():
        if lines:
            msgs.append((f"{head} — {len(ids)} new\n" + "\n".join(lines), list(ids)))
            lines.clear()
            ids.clear()

    for r in rows:
        title = html.escape(r["title"][:300])
        tag = html.escape(f"[{', '.join(r['tags'])}] ") if r.get("tags") else ""
        line = (f'• {tag}<a href="{html.escape(r["url"], quote=True)}">{title}</a>'
                if r.get("url") else f"• {tag}{title}")
        if lines and sum(len(x) + 1 for x in lines) + len(line) + len(head) + 30 > limit:
            flush()
        lines.append(line)
        ids.append(r["id"])
    flush()
    return msgs


# --------------------------------------------------------------------------- #
# Per-site pipeline
# --------------------------------------------------------------------------- #
async def process(site, http_c, pool, browser_sem, http_sem, db: DB | None, tg: Telegram | None) -> bool:
    sid = site["id"]
    try:
        async with http_sem:
            items = await get_items(site, http_c, pool, browser_sem)

        if db is None:  # dry run
            print(f"\n== {sid}: {len(items)} items ==")
            for it in items[:15]:
                print(f"  - {it['title'][:110]}\n      {it['url']}  {it['tags'] or ''}")
            return True

        first_run = await db.state(sid) is None
        await db.insert_new(items, already_notified=first_run)   # first run = silent baseline
        pending = [] if first_run else await db.pending(sid)      # includes earlier unsent rows
        if len(pending) > FLOOD_LIMIT:                            # probably a redesign changed every URL
            sample = "\n".join(f"• {html.escape(r['title'][:90])}" for r in pending[:10])
            await tg.send(tg.admin,
                          f"🚨 <b>{html.escape(site['name'])}</b>: {len(pending)} 'new' items in one run. "
                          f"Held back from the public chat (looks like a site redesign). Check manually.\n{sample}")
            await db.mark_sent([r["id"] for r in pending])
            log.warning("%s: flood guard tripped (%d items)", sid, len(pending))
            pending = []
        for text, ids in build_messages(site["name"], pending):
            await tg.send(tg.chat, text)
            await db.mark_sent(ids)                               # mark immediately after send
        await db.upsert_state(
            sid, last_ok_at=datetime.now(timezone.utc).isoformat(), last_count=len(items),
            consecutive_failures=0, last_error=None, admin_alerted=False)
        log.info("%s ok: %d items, %d alerted%s", sid, len(items), len(pending),
                 " (baseline, silent)" if first_run else "")
        return True
    except Exception as e:  # noqa: BLE001 - one bad site must never stop the others
        log.error("%s FAILED: %s", sid, e)
        if db is None:
            print(f"\n== {sid}: FAILED -> {e}")
            return False
        try:
            st = await db.state(sid) or {}
            fails = (st.get("consecutive_failures") or 0) + 1
            alerted = bool(st.get("admin_alerted"))
            if fails >= FAIL_ALERT_AFTER and not alerted:
                await tg.send(tg.admin, f"⚠️ <b>{html.escape(site['name'])}</b> has failed "
                                        f"{fails} runs in a row:\n{html.escape(str(e))[:300]}")
                alerted = True
            await db.upsert_state(sid, consecutive_failures=fails,
                                  last_error=str(e)[:500], admin_alerted=alerted)
        except Exception as e2:  # noqa: BLE001
            log.error("%s: could not record failure: %s", sid, e2)
        return False


def need(name: str) -> str:
    v = os.environ.get(name)
    if not v:
        sys.exit(f"Missing environment variable: {name}")
    return v


def select_sites(
    all_sites: list[dict],
    runner: str = RUNNER,
    only: set[str] | None = None,
    tier: str | None = None,
) -> list[dict]:
    """Filter enabled sites by runner, optional --only set, and optional tier."""
    return [
        s for s in all_sites
        if s.get("enabled", True)
        and s.get("runner", "cloud") == runner
        and (only is None or s["id"] in only)
        and (tier is None or (s.get("tier") or "normal") == tier)
    ]


async def run(args) -> int:
    with open(args.config, encoding="utf-8") as f:
        all_sites = yaml.safe_load(f)["sites"]
    only = set(args.only.split(",")) if args.only else None
    tier = args.tier or os.environ.get("TIER") or None
    sites = select_sites(all_sites, runner=RUNNER, only=only, tier=tier)
    if not sites:
        log.warning("No sites to run (check enabled/runner/--only/--tier).")
        return 0
    dry = args.dry_run or os.environ.get("DRY_RUN") == "1"

    http_sem, browser_sem = asyncio.Semaphore(8), asyncio.Semaphore(3)
    async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, http2=True) as http_ok, \
            httpx.AsyncClient(headers=HEADERS, follow_redirects=True, verify=False) as http_insecure, \
            httpx.AsyncClient(timeout=20) as api_c, \
            BrowserPool() as pool:
        db = tg = None
        if not dry:
            db = DB(api_c, need("SUPABASE_URL"), need("SUPABASE_SERVICE_KEY"))
            chat = need("TELEGRAM_CHAT_ID")
            tg = Telegram(api_c, need("TELEGRAM_BOT_TOKEN"), chat,
                          os.environ.get("TELEGRAM_ADMIN_CHAT_ID", chat))
        results = await asyncio.gather(*(
            process(s, http_ok if s.get("verify_ssl", True) else http_insecure,
                    pool, browser_sem, http_sem, db, tg)
            for s in sites))
    failed = results.count(False)
    log.info("Done: %d ok, %d failed", len(results) - failed, failed)
    return 1 if failed == len(results) else 0   # non-zero only if EVERYTHING failed (systemic)


async def inspect(url: str, force_browser: bool) -> None:
    page_html = None
    if not force_browser:
        try:
            async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, verify=False) as c:
                page_html = await fetch_http(c, url)
        except FetchError as e:
            print(f"HTTP fetch failed ({e}); trying browser...")
    if page_html is None:
        async with BrowserPool() as pool:
            page_html = await pool.fetch({"url": url, "verify_ssl": False})
    found = suggest_selectors(page_html)
    if not found:
        print("No obvious notice lists found. Open the page in DevTools and inspect manually.")
    for sig, count, samples in found:
        print(f"\nitem: \"{sig}\"   ({count} links)")
        for s in samples:
            print(f"    e.g. {s[:100]}")


async def test_telegram() -> None:
    async with httpx.AsyncClient(timeout=20) as c:
        chat = need("TELEGRAM_CHAT_ID")
        tg = Telegram(c, need("TELEGRAM_BOT_TOKEN"), chat, os.environ.get("TELEGRAM_ADMIN_CHAT_ID", chat))
        await tg.send(tg.chat, "✅ Exam monitor: test message to the alerts chat.")
        await tg.send(tg.admin, "✅ Exam monitor: test message to the admin chat.")
        print("Sent. Check both chats.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="sites.yaml")
    ap.add_argument("--dry-run", action="store_true", help="fetch+parse+print only")
    ap.add_argument("--only", help="comma-separated site ids")
    ap.add_argument("--tier", choices=("fast", "normal"),
                    help="only run sites in this schedule tier (default: all)")
    ap.add_argument("--inspect", metavar="URL", help="suggest CSS selectors for a page")
    ap.add_argument("--browser", action="store_true", help="with --inspect: force headless browser")
    ap.add_argument("--test-telegram", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.test_telegram:
        asyncio.run(test_telegram())
    elif args.inspect:
        asyncio.run(inspect(args.inspect, args.browser))
    else:
        sys.exit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
