#!/usr/bin/env python3
"""
Career page watcher -> Telegram alerts.

For every page in sites.yaml it:
  1. downloads the page (plain HTTP, or a headless browser for JavaScript pages),
  2. extracts job-like links (and the visible text as a backup),
  3. compares with the last run (state/ folder),
  4. sends a Telegram message with the page link + new postings.

Usage:
  python watcher.py                  # normal run (what GitHub Actions does)
  python watcher.py --check          # test all sites: print what is found, save nothing, send nothing
  python watcher.py --check Siemens  # test only sites whose name contains "Siemens"
  python watcher.py --test-telegram  # send a test message

Split mode (used by GitHub Actions, see .github/workflows/watch.yml):
  python watcher.py --shard 2/4      # check only part 2 of 4 of the list -> state/shard_2.json
  python watcher.py --report 4       # merge the 4 parts, answer Telegram commands, daily summary
Each page always lands in the same part (chosen from a hash of its URL).

Optional keys per site in sites.yaml:
  pages: ["&p=1", "&p=2"]   # also read these pages (text is added to url; same-name parameters are replaced)
  scrolls: 15               # how often the browser scrolls down (default 4) - for lists that load on scroll
  click_text: "Load More"   # browser clicks this button again and again (up to `clicks` times, default 10)
  title_must_contain: "Germany"  # only count job links whose text contains this (pattern, case ignored)
  items:                    # for sites whose jobs are NOT <a href> links (e.g. Audi): build the link yourself
    selector: "li.jobListItem"     # CSS selector of one job in the list
    title: ".title"                # CSS selector of the title inside it (optional: whole item text)
    id_attr: "data-id"             # attribute with the job's id
    url: "https://example.com/job?id={id}"   # link template, {id} is replaced
  mode: links               # only ever report new job links, never page-text changes (recommended)
  link_pattern / js / mode / wait_for as before. Other keys (group, flag, ...) are ignored.
"""
import argparse
import asyncio
import hashlib
import html
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import httpx
import yaml
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
SITES_FILE = ROOT / "sites.yaml"
STATE_FILE = ROOT / "state.json"          # old single-file state (read once for migration)
STATE_DIR = ROOT / "state"
META_FILE = STATE_DIR / "meta.json"
SITE_TIMEOUT = 150          # seconds: one page may never take longer than this
PAGE_EXTRA_TIMEOUT = 35     # seconds added per extra page (sites with `pages:`)
DEFAULT_BUDGET = 11 * 60    # seconds: stop starting new pages after this (job limit is 14 min)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept-Language": "de-DE,de;q=0.9,en;q=0.8"}

# A link counts as a "job link" if its URL matches this pattern.
JOB_URL_RE = re.compile(
    r"job|career|karriere|stelle|position|vacanc|opening|requisition|posting|"
    r"werkstudent|praktik|intern|thesis|abschlussarbeit|ausschreibung|recruit|bewerb",
    re.I)
# Words that suggest a text line is a job title (used by the text backup check).
JOB_TEXT_RE = re.compile(
    r"werkstudent|working student|studentische|student|intern|praktik|thesis|"
    r"abschlussarbeit|masterarbeit|m/w/d|w/m/d|f/m/d|m/f/d|d/m/w|all genders|"
    r"engineer|ingenieur|developer|entwickler|scientist|wissenschaftl|researcher",
    re.I)
SKIP_URL_RE = re.compile(
    r"^(mailto:|tel:|javascript:|#)|linkedin\.com|xing\.com|facebook\.com|twitter\.com|"
    r"//x\.com|instagram\.com|youtube\.com|kununu\.com|glassdoor\.|tiktok\.com", re.I)
# Query parameters that change on every visit (would cause fake "new" links).
VOLATILE_PARAMS_RE = re.compile(
    r"^(utm_.*|sid|session.*|jsessionid|phpsessid|token|_ga|_gl|gclid|fbclid|ts|timestamp|cache|rnd|random|"
    r"src|source|_s\.crb|crb|popupopen|_|cb|nocache)$"
    r"|.*(token|session|sessid|nonce|csrf).*",
    re.I)
# Parameter names that may carry a job's identity: never dropped, whatever their value looks like.
ID_PARAM_RE = re.compile(r"id$|^id|job|req|posting|position|vacanc|stelle|ref|oid", re.I)
# Values that look like a random code (long mix of upper case, lower case and digits, e.g. "7pZcKVjU...")
RANDOM_VALUE_RE = re.compile(r"^(?=.*[a-z])(?=.*[A-Z])(?=.*\d)[A-Za-z0-9+/=%_\-]{20,}$")

# Link texts that are never a job: login, page navigation, filters, sharing, language switch.
NAV_TITLE_RE = re.compile(
    r"(sign ?in|sign ?up|log ?in|log ?on|log ?out|anmelden|abmelden|einloggen|registrieren|register|"
    r"mein konto|my account|my profile|mein profil|"
    r"next|next page|previous|previous page|prev|last|last page|first|first page|"
    r"nächste|nächste seite|vorherige|vorherige seite|vorige|vorige seite|letzte|letzte seite|erste|erste seite|"
    r"alle filter|filter|filters|filtern|filter zurücksetzen|reset|reset filters?|alle|keine|"
    r"share|teilen|auf \w+ teilen|share on \w+|per e-?mail (teilen|senden)|link kopieren|copy link|"
    r"deutsch|english|englisch|german|de|en|fr|it|es|pl|cz|français|español|italiano|polski|čeština|"
    r"zum hauptinhalt springen|skip to (main )?content|zurück nach oben|back to top|nach oben|top|"
    r"\d{1,3}([.,]\d{3})*|[«»‹›<>←→]+)",
    re.I)
NAV_TITLE_PREFIX_RE = re.compile(r"^(kategorie|branche|category|standort|location|bereich|filter|ort|land|country)\s*:", re.I)
# Button texts that usually sit next to a real job title link (dropped only if the page has real titles too).
ACTION_TITLE_RE = re.compile(
    r"(apply|apply now|apply online|jetzt bewerben|bewerben|online bewerben|jetzt online bewerben|"
    r"zur bewerbung|bewerbung starten|job speichern|save job|merken|drucken|print)",
    re.I)
NAV_URL_RE = re.compile(
    r"wa\.me/|whatsapp\.com|whatsapp:|t\.me/share|telegram\.me/share|/sharer|[?&]share|"
    r"[?&]loginflowrequired=|/(login|signin|sign-in|logon|logout|anmelden|register|registrierung)(/|\?|$)|"
    r"/checklogin(/|\?|$)", re.I)

# Text-mode noise
COOKIE_RE = re.compile(
    r"cookie|consent|einwilligung|datenschutzeinstellung|privacy settings|tracking|"
    r"alle akzeptieren|alle ablehnen|accept all|reject all|zustimmen|ablehnen|"
    r"usercentrics|onetrust|cookiebot|borlabs", re.I)
COOKIE_BOX_RE = re.compile(
    r"cookie|consent|usercentrics|onetrust|cookiebot|borlabs|klaro|tarteaucitron|cmp-|cmpbox|gdpr|cc-window|"
    r"cc-banner|privacy-banner", re.I)
# Random codes inside text (hex / base64-like, 12+ chars with letters and digits)
RANDOM_TOKEN_RE = re.compile(r"\b(?=[A-Za-z0-9+/=_\-]*\d)(?=[A-Za-z0-9+/=_\-]*[A-Za-z])[A-Za-z0-9+/=_\-]{12,}\b")
FORGET_LINE_AFTER_DAYS = 14  # text lines seen within this many days do not alert again

TG_API = os.getenv("TELEGRAM_API_BASE", "https://api.telegram.org")
FAIL_ALERT_AFTER = 3        # consecutive failed runs before you get warned
FORGET_LINK_AFTER_DAYS = 60  # links unseen this long are forgotten
MIN_TEXT_CHARS = 300        # less visible text than this = page probably not loaded
# Text that shows a job list is really empty right now (so 0 links is NOT a loading problem)
EMPTY_RE = re.compile(
    r"\b0 (result|results|jobs?|treffer|ergebnisse?|stellen|positions?|job offers?)\b|"
    r"no results|keine (treffer|ergebnisse|stellen|jobs|offenen stellen)|no (open )?(job|jobs|positions|vacancies) "
    r"(found|available|match)|there are no open job|no matching jobs|0 jobs found|0 job opportunities", re.I)
# "Access denied" pages of bot-protection services (Akamai, Cloudflare, ...): never watch their text
BLOCK_RE = re.compile(
    r"errors\.edgesuite\.net|Reference #\d+\.[0-9a-f]+\.\d+|<title>\s*Access Denied|"
    r"Attention Required! \| Cloudflare|cf-error-details|Request unsuccessful\. Incapsula|"
    r"<title>\s*Just a moment\.\.\.|<title>\s*Nur einen Moment", re.I)
# Bot check pages that solve themselves after a few seconds (Cloudflare in front of Workday, ...)
CHALLENGE_RE = re.compile(r"just a moment|nur einen moment|einen moment bitte|security check|"
                          r"checking your browser|überprüfung|verifying you are human", re.I)
# Link texts that are buttons, not job titles: the job title is then taken from the job card around the link
GENERIC_TITLE_RE = re.compile(r"(job ?details?|stellendetails|details|view job|view details|see full role description|"
                              r"read more|mehr erfahren|mehr lesen|mehr|more|apply( now)?|jetzt bewerben|zur stelle|"
                              r"zum job|stellenanzeige|learn more)", re.I)
# Text cut away from job titles: 'Learn more about ' (Google), BMW job number + 'Veröffentlicht: ...' tail
GENERIC_WORDS_RE = re.compile(r"\b(job ?details?|stellendetails|view job|view details|see full role description|"
                              r"read more|mehr erfahren|mehr lesen|apply now|jetzt bewerben|zur stelle|learn more)\b", re.I)
TITLE_JUNK_RE = [re.compile(r"^learn more about\s+", re.I), re.compile(r"^\d{5,7}\s+(?=\D)"),
                 re.compile(r"\s+Veröffentlicht:.*$")]


# ----------------------------------------------------------------------------- helpers
def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def short_hash(s):
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:10]


JOB_KEY_RE = re.compile(r"job|req|posting|position|vacanc|stelle", re.I)


def _volatile(k, v):
    if JOB_KEY_RE.search(k):                              # may identify the job: always keep
        return False
    if VOLATILE_PARAMS_RE.match(k):
        return True
    if ID_PARAM_RE.search(k):
        return False
    if RANDOM_VALUE_RE.match(v):                          # random code, e.g. a session key
        return True
    if re.fullmatch(r"1[5-9]\d{8}(\d{3})?", v):           # a Unix timestamp (seconds or ms)
        return True
    return False


def normalize_url(url):
    url = re.sub(r";jsessionid=[^?#]*", "", url, flags=re.I)
    p = urlparse(url)
    query = urlencode([(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
                       if not _volatile(k, v)])
    path = p.path.rstrip("/") or "/"
    return urlunparse((p.scheme, p.netloc.lower(), path, "", query, ""))


def _clean_title(t):
    t = re.sub(r"[\s|•·:,.!?()\[\]\"'„“”«»‹›<>←→-]+$", "", t or "")
    return re.sub(r"^[\s|•·«»‹›<>←→-]+", "", t).strip() or (t or "").strip()


def is_nav_link(url, title):
    """True for links that are never a job (login, paging, filters, sharing, language)."""
    t = _clean_title(title)
    if NAV_URL_RE.search(url):
        return True
    if t and t != url and (NAV_TITLE_RE.fullmatch(t) or NAV_TITLE_PREFIX_RE.match(t)):
        return True
    return False


def is_action_link(title):
    t = _clean_title(title)
    return bool(t) and bool(ACTION_TITLE_RE.fullmatch(t))


def filter_links(links):
    """Removes navigation links; removes 'Apply now' buttons if the page also has real job titles."""
    links = {u: t for u, t in links.items() if not is_nav_link(u, t)}
    actions = {u for u, t in links.items() if is_action_link(t)}
    if actions and len(links) - len(actions) >= len(actions):
        links = {u: t for u, t in links.items() if u not in actions}
    return links


def clean_line(ln):
    """Text line used for change detection, or None if it is noise."""
    if COOKIE_RE.search(ln) and not JOB_TEXT_RE.search(ln):
        return None
    ln = RANDOM_TOKEN_RE.sub("#", ln)
    if len(re.sub(r"[#\W_]", "", ln)) < 3:
        return None
    return ln


def load_yaml(path):
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def read_json(path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            print(f"WARNING: {path.name} is broken, starting fresh", file=sys.stderr)
    return default


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def shard_of(url, n):
    """Stable part number 1..n for a page (same URL -> same part, every run)."""
    return int(hashlib.md5(url.encode("utf-8")).hexdigest(), 16) % n + 1


def shard_file(k):
    return STATE_DIR / f"shard_{k}.json"


def legacy_state():
    """state.json from the old one-job version (used once, so nothing is re-baselined)."""
    return read_json(STATE_FILE, {})


def page_urls(site):
    """The page itself, or one URL per entry in `pages:` (query parameters in the entry replace the same ones)."""
    url = site["url"]
    pages = site.get("pages") or []
    if not pages:
        return [url]
    out = []
    for suffix in pages:
        s = str(suffix)
        if s.startswith(("&", "?")) and "#" not in url:
            # work on the raw text so the rest of the URL stays byte-for-byte the same
            base, _, query = url.partition("?")
            new = [x for x in s.lstrip("&?").split("&") if x]
            keys = {x.split("=", 1)[0] for x in new}
            kept = [x for x in query.split("&") if x and x.split("=", 1)[0] not in keys]
            out.append(base + "?" + "&".join(kept + new))
        else:
            out.append(url + s)
    return out


# ----------------------------------------------------------------------------- parsing
def card_text(a, link_re, base):
    """Text of the job card around link <a>: the biggest parent (max 5 levels, max 700 chars)
    that still holds only this one job. Used for locations and for links without a real title."""
    best = " ".join(a.get_text(" ", strip=True).split())
    href0 = normalize_url(urljoin(base, a["href"].strip()))
    el = a
    for _ in range(5):
        el = el.parent
        if el is None or el.name in ("body", "html", "main", "ul", "ol", "table", "tbody"):
            break
        others = {normalize_url(urljoin(base, x["href"].strip())) for x in el.find_all("a", href=True)
                  if link_re.search(urljoin(base, x["href"].strip()))}
        if len(others - {href0}) > 0:
            break
        t = " ".join(el.get_text(" ", strip=True).split())
        if len(t) > 700:
            break
        best = t
    extra = [v for k, v in a.attrs.items() if "location" in k.lower() and isinstance(v, str)]
    return " ".join([best] + extra)          # Phenom sites keep the location in data-ph-at-job-location-text


def nice_title(title, card, url):
    """Replaces button texts ('Jobdetails', 'View Job', a bare URL) by the card text; cuts known junk."""
    t = (title or "").strip()
    if not t or t == url or t.startswith("http") or GENERIC_TITLE_RE.fullmatch(_clean_title(t)):
        c = GENERIC_WORDS_RE.sub(" ", card or "") if card and card != t else ""
        c = " ".join(c.split())
        if len(c) >= 8:
            t = c
        elif not t or t.startswith("http"):        # last try: words from the link address
            slug = urlparse(url).path.rstrip("/").split("/")
            words = [w for w in slug if re.search(r"[A-Za-zÄÖÜäöü]{4}", w) and not w.isdigit()]
            if words:
                from urllib.parse import unquote
                t = re.sub(r"[-_+]+", " ", unquote(max(words, key=len))).strip()
    for r in TITLE_JUNK_RE:
        t = r.sub("", t)
    return t.strip()[:150]


def parse_pages(pages, page_url, link_re, items=None, cards=None):
    """pages = list of (html, base_url). Returns (links, cleaned text lines, text char count, cleaned->raw line).
    items = optional dict (see `items:` in the header) for job lists without real links."""
    links, lines = {}, []
    own = normalize_url(page_url)
    for raw_html, base in pages:
        soup = BeautifulSoup(raw_html, "lxml")
        if items:
            for el in soup.select(items["selector"]):
                jid = el.get(items.get("id_attr", "data-id"))
                if not jid:
                    continue
                t_el = el.select_one(items["title"]) if items.get("title") else el
                title = " ".join((t_el or el).get_text(" ", strip=True).split())[:150]
                u = str(items["url"]).replace("{id}", str(jid))
                if cards is not None:
                    cards[u] = " ".join(el.get_text(" ", strip=True).split())[:700]
                if title and len(title) > len(links.get(u, "")):
                    links[u] = title
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if not href or SKIP_URL_RE.search(href):
                continue
            absu = urljoin(base, href)
            if not absu.startswith("http"):
                continue
            if not link_re.search(absu):
                continue
            nu = normalize_url(absu)
            if nu == own:
                continue
            title = " ".join(a.get_text(" ", strip=True).split())[:150]
            if not title:
                title = a.get("title") or a.get("aria-label") or nu
            card = card_text(a, link_re, base)
            title = nice_title(title, card, nu) or title
            if cards is not None and len(card) > len(cards.get(nu, "")):
                cards[nu] = card
            # keep the longest title seen for this URL
            if len(title) > len(links.get(nu, "")):
                links[nu] = title
        for tag in soup(["script", "style", "noscript", "svg", "template"]):
            tag.decompose()
        chars = len(soup.get_text())
        for tag in soup.find_all(lambda t: t.name not in ("html", "body", "main") and
                                 COOKIE_BOX_RE.search(" ".join([t.get("id") or ""] + (t.get("class") or [])))):
            if tag.decomposed:
                continue
            if len(tag.get_text()) < max(3000, chars // 3):     # never remove a big part of the page
                tag.decompose()
        for ln in soup.get_text("\n").splitlines():
            ln = " ".join(ln.split())
            if len(ln) >= 3:
                lines.append(ln)
    links = filter_links(links)
    total = sum(len(l) for l in lines)
    raw = {}                                   # cleaned line -> original line (for old saved state)
    for l in lines:
        c = clean_line(l)
        if c:
            raw.setdefault(c, l)
    return links, list(raw), total, raw


def blocked(pages):
    """True if every page we got is a bot-protection 'access denied' page."""
    return bool(pages) and all(BLOCK_RE.search(h[:20000]) for h, _ in pages)


def page_snippet(pages, n=300):
    """Debug: title + first visible text of what the site sent (to see blocks / consent pages)."""
    try:
        soup = BeautifulSoup(pages[0][0], "lxml")
        title = " ".join((soup.title.get_text() if soup.title else "").split())
        for tag in soup(["script", "style", "noscript", "svg", "template"]):
            tag.decompose()
        text = " ".join(soup.get_text(" ").split())
        return f'title="{title[:80]}" text="{text[:n]}"'
    except Exception as e:
        return f"(no snippet: {type(e).__name__})"


# ----------------------------------------------------------------------------- fetching
async def fetch_http(client, url):
    r = await client.get(url, headers=HEADERS, follow_redirects=True, timeout=30)
    r.raise_for_status()
    return [(r.text, str(r.url))]


async def _bot_check_shown(page):
    try:
        title = await page.title()
        if CHALLENGE_RE.search(title or ""):
            return True
        body = await page.evaluate("() => (document.body ? document.body.innerText : '').slice(0, 400)")
        return len(body) < 400 and bool(CHALLENGE_RE.search(body))
    except Exception:
        return False


async def pass_bot_check(page, url):
    """Cloudflare-style 'Nur einen Moment... / Security Check' pages pass by themselves after some
    seconds. Wait up to 45 s; if the page is still stuck, load it once more and wait again."""
    for attempt in range(2):
        for _ in range(15):
            if not await _bot_check_shown(page):
                if attempt or _:
                    try:
                        await page.wait_for_load_state("networkidle", timeout=15000)
                    except Exception:
                        pass
                return
            await page.wait_for_timeout(3000)
        if attempt == 0:
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            except Exception:
                return


async def fetch_browser(browser, urls, wait_for=None, scrolls=4, click_text=None, clicks=10):
    """Opens each URL in one browser tab (one after the other) and returns all HTML (page + iframes)."""
    if isinstance(urls, str):
        urls = [urls]
    ctx = await browser.new_context(user_agent=UA, locale="de-DE", viewport={"width": 1366, "height": 2000})
    out = []
    try:
        page = await ctx.new_page()

        async def block_heavy(route):
            if route.request.resource_type in ("image", "media", "font"):
                await route.abort()
            else:
                await route.continue_()
        await page.route("**/*", block_heavy)

        for i, url in enumerate(urls):
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            except Exception:
                if i == 0:
                    raise              # the first page must load; later pages may simply not exist
                continue
            try:
                await page.wait_for_load_state("networkidle", timeout=20000 if i == 0 else 10000)
            except Exception:
                pass
            await pass_bot_check(page, url)
            if wait_for:
                try:
                    await page.wait_for_selector(wait_for, timeout=20000)
                except Exception:
                    pass
            # scroll to trigger lazy-loaded job lists
            for _ in range(int(scrolls)):
                await page.mouse.wheel(0, 3000)
                await page.wait_for_timeout(700)
            # press a "Load more" button again and again until it is gone
            if click_text:
                for _ in range(int(clicks)):
                    try:
                        btn = page.get_by_text(click_text, exact=False).first
                        if not await btn.is_visible(timeout=2000):
                            break
                        try:
                            await btn.click(timeout=5000)
                        except Exception:          # e.g. a cookie banner lies on top of the button
                            await btn.dispatch_event("click")
                        await page.wait_for_timeout(1500)
                    except Exception:
                        break
            await page.wait_for_timeout(1500)

            out.append((await page.content(), page.url))
            for fr in page.frames[1:]:  # job lists embedded in iframes (Personio, softgarden, ...)
                try:
                    if fr.url and fr.url.startswith("http"):
                        out.append((await fr.content(), fr.url))
                except Exception:
                    pass
        return out
    finally:
        await ctx.close()


class BrowserPool:
    """Starts Chromium only if some site needs it."""
    def __init__(self):
        self._pw = self._browser = None
        self._lock = asyncio.Lock()

    async def get(self):
        async with self._lock:
            if self._browser is None:
                from playwright.async_api import async_playwright
                self._pw = await async_playwright().start()
                self._browser = await self._pw.chromium.launch(args=["--disable-dev-shm-usage"])
            return self._browser

    async def close(self):
        if self._browser:
            await self._browser.close()
        if self._pw:
            await self._pw.stop()


_HOST_LOCKS = {}
SLOW_HOSTS_RE = re.compile(r"myworkdayjobs\.com", re.I)   # one page at a time: Workday blocks/limits parallel visits


def host_lock(site):
    """A lock shared by all pages on a 'slow host' (Workday), or None."""
    m = SLOW_HOSTS_RE.search(site["url"])
    return _HOST_LOCKS.setdefault(m.group(0).lower(), asyncio.Lock()) if m else None


async def scan_site(site, defaults, client, pool, prev, deadline=None):
    """Returns dict with links, lines, used_js, or error. Never takes longer than SITE_TIMEOUT
    (plus one retry for Workday bot checks / rate limits, if there is time left)."""
    res = await _scan_site_limited(site, defaults, client, pool, prev)
    if host_lock(site) is None:
        return res
    loop = asyncio.get_event_loop()
    if ("error" in res and re.search(r"rate limited|nur einen moment|just a moment|security check", res["error"], re.I)
            and (deadline is None or loop.time() + 20 + site_timeout(site) < deadline + 60)):
        await asyncio.sleep(20)                     # one more try after a pause
        res2 = await _scan_site_limited(site, defaults, client, pool, prev)
        if "error" not in res2:
            res = res2
    await asyncio.sleep(3)
    return res


async def _scan_site_limited(site, defaults, client, pool, prev):
    try:
        limit = site_timeout(site)
        return await asyncio.wait_for(_scan_site(site, defaults, client, pool, prev), limit)
    except asyncio.TimeoutError:
        return {"error": f"page took longer than {site_timeout(site)}s - skipped this run"}


def site_timeout(site):
    return SITE_TIMEOUT + PAGE_EXTRA_TIMEOUT * max(0, len(page_urls(site)) - 1)


async def _scan_site(site, defaults, client, pool, prev):
    url = site["url"]
    js = str(site.get("js", defaults.get("js", "auto"))).lower()
    link_re = re.compile(site["link_pattern"], re.I) if site.get("link_pattern") else JOB_URL_RE
    wait_for = site.get("wait_for")
    urls = page_urls(site)
    scrolls = site.get("scrolls", defaults.get("scrolls", 4))
    click_text, clicks = site.get("click_text"), site.get("clicks", 10)
    must = re.compile(site["title_must_contain"], re.I) if site.get("title_must_contain") else None
    card_must = re.compile(site["card_must_contain"], re.I) if site.get("card_must_contain") else None

    def parse(got):
        cards = {}
        res = parse_pages(got, url, link_re, site.get("items"), cards)
        if must:                       # e.g. drop jobs from other countries the site shows by mistake
            res = ({u: tt for u, tt in res[0].items() if must.search(tt)},) + tuple(res[1:])
        if card_must:                  # same, but checks the whole job card (title + location + ...)
            res = ({u: tt for u, tt in res[0].items() if card_must.search(cards.get(u) or tt)},) + tuple(res[1:])
        return res

    async def fetch_all_http():
        out = []
        for i, u in enumerate(urls):
            try:
                out += await fetch_http(client, u)
            except Exception:
                if i == 0:
                    raise              # the first page must load; later pages may simply not exist
        return out

    def good(res):
        return res[0] or res[2] >= MIN_TEXT_CHARS

    errors = []
    # 1) plain HTTP (skip if js: true, or auto-mode learned that this site needs JS)
    if js == "false" or (js == "auto" and not prev.get("needs_js")):
        try:
            got = await fetch_all_http()
            res = parse(got)
            if not res[0] and blocked(got):
                errors.append(f"HTTP: blocked by the site's bot protection - site sent: {page_snippet(got)}")
                if js == "false":
                    return {"error": "; ".join(errors)}
                res = ([], [], 0, {})
            # In auto mode a page with no job links is retried in the browser.
            if js == "false" and good(res):
                return {"links": res[0], "lines": res[1], "raw": res[3], "used_js": False}
            if js == "auto" and res[0]:
                return {"links": res[0], "lines": res[1], "raw": res[3], "used_js": False}
            if js == "false":
                errors.append(f"page nearly empty ({res[2]} chars) - site sent: {page_snippet(got)}")
        except Exception as e:
            errors.append(f"HTTP: {type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"[:200])
            if js == "false":
                return {"error": "; ".join(errors)}

    # 2) headless browser
    if js in ("true", "auto"):
        try:
            browser = await pool.get()
            got = await fetch_browser(browser, urls, wait_for, scrolls, click_text, clicks)
            res = parse(got)
            if not res[0] and blocked(got):
                errors.append(f"browser: blocked by the site's bot protection - site sent: {page_snippet(got)}")
                return {"error": "; ".join(errors)}
            if good(res):
                return {"links": res[0], "lines": res[1], "raw": res[3], "used_js": True}
            errors.append(f"browser: page nearly empty ({res[2]} chars) - blocked or not loaded - "
                          f"site sent: {page_snippet(got)}")
        except Exception as e:
            errors.append(f"browser: {type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"[:200])
    return {"error": "; ".join(errors) or "unknown error"}


# ----------------------------------------------------------------------------- telegram
async def telegram_send(client, text):
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("\n[telegram not configured] would send:\n" + text + "\n")
        return True
    chunks, cur = [], ""
    for part in text.split("\n"):
        if len(cur) + len(part) + 1 > 3800:
            chunks.append(cur)
            cur = ""
        cur += part + "\n"
    chunks.append(cur)
    for c in chunks:
        for attempt in range(5):           # 4 parts may send at the same time -> respect Telegram's rate limit
            try:
                r = await client.post(f"{TG_API}/bot{token}/sendMessage",
                                      data={"chat_id": chat, "text": c, "parse_mode": "HTML",
                                            "disable_web_page_preview": "true"}, timeout=30)
            except httpx.HTTPError as e:
                print(f"Telegram network error: {e}", file=sys.stderr)
                await asyncio.sleep(3)
                continue
            if r.status_code == 429:
                try:
                    wait = int(r.json().get("parameters", {}).get("retry_after", 5))
                except Exception:
                    wait = 5
                await asyncio.sleep(min(wait, 60) + 1)
                continue
            break
        else:
            print("Telegram: gave up after 5 tries", file=sys.stderr)
            return False
        if r.status_code != 200:
            print(f"Telegram error {r.status_code}: {r.text}", file=sys.stderr)
            return False
        await asyncio.sleep(1.1)           # max ~1 message per second per chat
    return True


def esc(s):
    return html.escape(str(s), quote=True)


# ----------------------------------------------------------------------------- keyword filter
STAR = "\u2b50"   # star emoji


class KeywordFilter:
    """remove: never alert. show: alert first, marked with a star. Anything else: normal alert.
    Keywords ignore upper/lower case. Plain words match anywhere ("Werkstudent" also finds "Werkstudentin");
    words of 3 letters or less match only as a whole word ("RF" does not match "Performance").
    Advanced: any entry may be a regular expression, e.g. "\\bIntern\\b"."""
    def __init__(self, cfg):
        f = (cfg or {}).get("filter") or {}
        self.remove = self._compile(f.get("remove") or [])
        self.show = self._compile(f.get("show") or [])

    @staticmethod
    def _compile(words):
        parts = []
        for w in words:
            w = str(w).strip()
            if not w:
                continue
            if re.fullmatch(r"[A-Za-z0-9]{1,3}", w):
                parts.append(rf"(?<![A-Za-z0-9]){re.escape(w)}(?![A-Za-z0-9])")
            elif re.search(r"[\\()\[\]|.?*+{}^$]", w):
                parts.append(f"(?:{w})")
            else:
                parts.append(re.escape(w))
        return re.compile("|".join(parts), re.I) if parts else None

    def kind(self, text):
        """'remove', 'show' or 'normal'. REMOVE beats SHOW."""
        if self.remove and self.remove.search(text):
            return "remove"
        if self.show and self.show.search(text):
            return "show"
        return "normal"

    def split(self, items, text_of):
        """Returns (show items, normal items, number removed)."""
        show, normal, removed = [], [], 0
        for it in items:
            k = self.kind(text_of(it))
            if k == "remove":
                removed += 1
            elif k == "show":
                show.append(it)
            else:
                normal.append(it)
        return show, normal, removed


FILTER = KeywordFilter({})


def hidden_note(n):
    return f"\n({n} hidden by your keyword filter)" if n else ""


# ----------------------------------------------------------------------------- compare
def compare(site, prev, cur, mode):
    """Returns (message or None, new_state)."""
    name, url = site["name"], site["url"]
    ts = now_iso()
    # re-apply the current URL cleaning to remembered links (so a rule change never causes fake "new" links)
    old_links = {}
    for u, v in prev.get("links", {}).items():
        nu = normalize_url(u)
        if nu in old_links:
            v = dict(v, first_seen=min(v["first_seen"], old_links[nu]["first_seen"]),
                     last_seen=max(v["last_seen"], old_links[nu]["last_seen"]))
        old_links[nu] = v
    first_run = "line_hashes" not in prev and "line_seen" not in prev
    # a page watched by text so far that now gets job links for the first time (e.g. after `mode: links`
    # or `items:` was added): save its current jobs quietly instead of sending them all as "new"
    if not first_run and prev.get("mode") == "text" and not old_links and cur["links"] \
            and (mode == "links" or site.get("items")):
        first_run = True
    today = (datetime.now(timezone.utc).date() - datetime(1970, 1, 1).date()).days
    # text-line memory: hash -> day last seen (old state only had the last run's hashes)
    line_seen = dict(prev.get("line_seen", {}))
    for h in prev.get("line_hashes", []):
        line_seen.setdefault(h, today)

    cur_links, cur_lines = cur["links"], cur["lines"]
    use_links = mode == "links" or (mode == "auto" and len(cur_links) > 0)

    # links memory (keeps links for a while even if they vanish, so re-appearing ones don't re-alert)
    links_state = dict(old_links)
    new_links = []
    for u, title in cur_links.items():
        if u in links_state:
            links_state[u]["last_seen"] = ts
        else:
            links_state[u] = {"title": title, "first_seen": ts, "last_seen": ts}
            new_links.append((u, title))
    cutoff = (datetime.now(timezone.utc) - timedelta(days=FORGET_LINK_AFTER_DAYS)).isoformat()
    links_state = {u: v for u, v in links_state.items() if v["last_seen"] >= cutoff}

    # text lines: alert only for lines not seen in the last FORGET_LINE_AFTER_DAYS days
    added_lines, this_run = [], set()
    for ln in cur_lines:
        h = short_hash(ln)
        raw_h = short_hash(cur.get("raw", {}).get(ln, ln))
        if h not in line_seen and raw_h not in line_seen and h not in this_run:
            added_lines.append(ln)
        this_run.add(h)
    for h in this_run:
        line_seen[h] = today
    line_seen = {h: d for h, d in line_seen.items() if today - d <= FORGET_LINE_AFTER_DAYS}

    new_state = {
        "name": name, "links": links_state, "line_seen": dict(sorted(line_seen.items())),
        "mode": "links" if use_links else "text", "needs_js": cur["used_js"],
        "fails": 0, "last_ok": ts, "last_error": None,
    }
    if first_run:
        return None, new_state, []

    header = f"<b>{esc(name)}</b>\n<a href=\"{esc(url)}\">Open careers page</a>\n"
    if use_links:
        if new_links:
            show, normal, removed = FILTER.split(new_links, lambda x: x[1])
            ordered = [(u, t, True) for u, t in show] + [(u, t, False) for u, t in normal]
            if not ordered:                      # everything new was removed by the filter
                return None, new_state, []
            items = "\n".join(f"{STAR if s else '•'} <a href=\"{esc(u)}\">{esc(t)}</a>" for u, t, s in ordered[:15])
            more = f"\n…and {len(ordered) - 15} more" if len(ordered) > 15 else ""
            ev = [{"site": name, "title": t, "url": u, "kind": "new", "star": s} for u, t, s in ordered]
            head = f"{STAR} INTERESTING: {len(show)} of {len(ordered)} new link(s)" if show else \
                f"NEW: {len(ordered)} new link(s)"
            return f"{head}\n{header}{items}{more}{hidden_note(removed)}", new_state, ev
        # Backup check: job-looking text appeared but no new link (e.g. jobs without real <a> links)
        jobby = [l for l in added_lines if JOB_TEXT_RE.search(l) and len(l) < 200]
        show, normal, removed = FILTER.split(jobby, lambda l: l)
        jobby = [(l, True) for l in show] + [(l, False) for l in normal]
        if jobby:
            items = "\n".join(f"{STAR if s else '•'} {esc(l)}" for l, s in jobby[:10])
            ev = [{"site": name, "title": l[:150], "url": url, "kind": "possible", "star": s} for l, s in jobby[:10]]
            head = f"{STAR} POSSIBLE interesting posting" if show else "POSSIBLE new posting"
            return f"{head} (text changed, no new link)\n{header}{items}{hidden_note(removed)}", new_state, ev
        return None, new_state, []

    # text mode
    show, normal, removed = FILTER.split(added_lines, lambda l: l)
    lines = [(l, True) for l in show] + [(l, False) for l in normal]
    if lines:
        items = "\n".join(f"{STAR if s else '•'} {esc(l[:160])}" for l, s in lines[:10])
        more = f"\n…and {len(lines) - 10} more line(s)" if len(lines) > 10 else ""
        ev = [{"site": name, "title": f"{len(lines)} new text line(s), e.g. {lines[0][0][:100]}",
               "url": url, "kind": "text", "star": bool(show)}]
        head = f"{STAR} CHANGED: page text changed (interesting words)" if show else "CHANGED: page text changed"
        return f"{head}\n{header}{items}{more}{hidden_note(removed)}", new_state, ev
    return None, new_state, []


# ----------------------------------------------------------------------------- daily summary + commands
META_KEY = "_meta"
HELP_TEXT = ("Commands (read every ~15 min, so replies can take 15-30 min):\n"
             "/status - is the watcher OK, counts since the last daily summary, sites with problems\n"
             "/list - all watched pages with their state\n"
             "/help - this message")


def get_tz(cfg):
    try:
        return ZoneInfo(cfg.get("timezone", "Europe/Berlin"))
    except Exception:
        return timezone.utc


def site_health(state, sites):
    ok, failing, waiting = 0, [], 0
    for s in sites:
        st = state.get(s["url"], {})
        if st.get("fails", 0) > 0:
            failing.append(f"• {esc(s['name'])} (failed {st['fails']}x: {esc((st.get('last_error') or '')[:400])})")
        elif "line_seen" in st or "line_hashes" in st:
            ok += 1
        else:
            waiting += 1
    return ok, failing, waiting


def build_report(cfg, state, sites, title):
    meta = state[META_KEY]
    events = meta.get("events", [])
    new = sorted((e for e in events if e["kind"] == "new"), key=lambda e: not e.get("star"))
    other = [e for e in events if e["kind"] != "new"]
    ok, failing, waiting = site_health(state, sites)
    lines = [f"<b>{esc(title)}</b>",
             "Watcher is alive.",
             f"Runs: {meta.get('runs', 0)} | Alerts sent: {meta.get('alerts', 0)}",
             "", f"<b>New postings: {len(new)}</b> ({sum(1 for e in new if e.get('star'))} {STAR})"]
    if new:
        by_site = {}
        for e in new:
            by_site.setdefault(e["site"], []).append(e)
        shown = 0
        for site, items in by_site.items():
            lines.append(f"<i>{esc(site)}</i> ({len(items)})")
            for e in items:
                if shown >= 40:
                    break
                lines.append(f"{STAR if e.get('star') else '•'} <a href=\"{esc(e['url'])}\">{esc(e['title'])}</a>")
                shown += 1
        if len(new) > shown:
            lines.append(f"…and {len(new) - shown} more")
    if other:
        lines += ["", f"Possible postings / page changes: {len(other)}"]
        lines += [f"• {esc(e['site'])}: <a href=\"{esc(e['url'])}\">{esc(e['title'][:100])}</a>" for e in other[:15]]
    lines += ["", f"Sites OK: {ok} of {len(sites)}" + (f" ({waiting} not checked yet)" if waiting else "")]
    if meta.get("last_missing_parts"):
        lines += [f"<b>Last run: part(s) {meta['last_missing_parts']} crashed or timed out</b> - their pages were not checked."]
    if meta.get("last_skipped"):
        lines += [f"Last run: {meta['last_skipped']} page(s) skipped (out of time) - they are checked next run."]
    if failing:
        lines += [f"<b>Sites with problems: {len(failing)} (jobs there may be missed):</b>"] + failing[:25]
        if len(failing) > 25:
            lines.append(f"…and {len(failing) - 25} more (send /list for all)")
    return "\n".join(lines)


def daily_summary(cfg, state, sites):
    """Sends once per day at `daily_summary_time` (local). If GitHub runs late, it is sent on the next run."""
    t = cfg.get("daily_summary_time", "23:55")
    if t is None or t is False:
        return None
    hh, mm = (int(x) for x in str(t).split(":"))
    now = datetime.now(get_tz(cfg))
    slot = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if now < slot:
        slot -= timedelta(days=1)
    key = slot.date().isoformat()
    meta = state[META_KEY]
    if "last_summary_for" not in meta:      # first ever run: don't send a summary right away
        meta["last_summary_for"] = key
        return None
    if meta["last_summary_for"] == key:
        return None
    text = build_report(cfg, state, sites, f"Daily summary – {slot:%a %d %b %Y}")
    late_min = int((now - slot).total_seconds() // 60)
    if late_min > 30:
        text += f"\n\n(Sent {late_min} min late – GitHub started the run late.)"
    meta.update({"last_summary_for": key, "runs": 0, "alerts": 0, "events": []})
    return text


def build_list(state, sites):
    lines = [f"<b>Watched pages: {len(sites)}</b>"]
    for s in sites:
        st = state.get(s["url"], {})
        if st.get("fails", 0) > 0:
            tag = f"PROBLEM ({st['fails']}x)"
        elif "line_seen" in st or "line_hashes" in st:
            tag = f"OK – {st.get('mode')} mode, {len(st.get('links', {}))} links"
        else:
            tag = "not checked yet"
        lines.append(f"• <a href=\"{esc(s['url'])}\">{esc(s['name'])}</a>: {tag}")
    return "\n".join(lines)


async def handle_commands(client, cfg, state, sites):
    """Reads new Telegram messages sent to the bot and answers /status, /list, /help."""
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return []
    meta = state[META_KEY]
    api = f"{TG_API}/bot{token}"
    if not meta.get("commands_set"):        # show the commands in Telegram's "/" menu (once)
        try:
            cmds = [{"command": "status", "description": "Is the watcher OK? Counts + problems"},
                    {"command": "list", "description": "All watched pages"},
                    {"command": "help", "description": "How the commands work"}]
            r = await client.post(f"{api}/setMyCommands", json={"commands": cmds}, timeout=20)
            meta["commands_set"] = r.status_code == 200
        except Exception:
            pass
    try:
        r = await client.get(f"{api}/getUpdates", timeout=30,
                             params={"offset": meta.get("tg_offset", 0), "timeout": 0,
                                     "allowed_updates": json.dumps(["message"])})
        data = r.json()
    except Exception as e:
        print(f"Could not read Telegram commands: {e}", file=sys.stderr)
        return []
    if not data.get("ok"):
        print(f"Could not read Telegram commands: {data}", file=sys.stderr)
        return []

    replies = []
    stamp = datetime.now(get_tz(cfg)).strftime("%H:%M")
    for upd in data.get("result", []):
        meta["tg_offset"] = upd["update_id"] + 1
        msg = upd.get("message") or {}
        if str(msg.get("chat", {}).get("id")) != str(chat):   # ignore everyone except you
            continue
        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            continue
        cmd = text.split()[0].split("@")[0].lower()
        if cmd == "/status":
            replies.append(build_report(cfg, state, sites, f"Status at {stamp} (since last daily summary)"))
        elif cmd == "/list":
            replies.append(build_list(state, sites))
        elif cmd in ("/help", "/start"):
            replies.append(HELP_TEXT)
        else:
            replies.append("Unknown command.\n" + HELP_TEXT)
    return replies


# ----------------------------------------------------------------------------- main
def load_sites(cfg):
    sites = [s for s in cfg.get("sites", []) if s.get("url")]
    for s in sites:
        s.setdefault("name", urlparse(s["url"]).netloc)
    return sites


async def scan_part(args, cfg, client, k, n):
    """Checks part k of n of the list. Returns (site states of this part, run info)."""
    defaults = cfg.get("defaults", {}) or {}
    all_sites = load_sites(cfg)
    sites = [s for s in all_sites if shard_of(s["url"], n) == k]
    old = read_json(shard_file(k), {})
    if old.get("n") == n:
        state = old.get("sites", {})
    else:                                   # first run, or number of parts changed: reuse any known state
        state = {}
        sources = [legacy_state()] + [read_json(p, {}).get("sites", {}) for p in STATE_DIR.glob("shard_*.json")]
        for src in sources:
            for s in sites:
                if s["url"] in src and s["url"] not in state:
                    state[s["url"]] = src[s["url"]]

    sem = asyncio.Semaphore(int(cfg.get("concurrency", 4)))
    pool = BrowserPool()
    deadline = asyncio.get_event_loop().time() + args.budget
    messages, baselines, events, skipped = [], [], [], []

    async def one(site):
        lock = host_lock(site)                  # Workday pages: one after the other (they block parallel visits)
        if lock:
            await lock.acquire()
        try:
            async with sem:
                if asyncio.get_event_loop().time() > deadline:     # out of time: keep old state, try next run
                    return site, None, None
                prev = state.get(site["url"], {})
                cur = await scan_site(site, defaults, client, pool, prev, deadline)
                return site, prev, cur
        finally:
            if lock:
                lock.release()

    results = await asyncio.gather(*(one(s) for s in sites))
    await pool.close()

    for site, prev, cur in results:
        name, url = site["name"], site["url"]
        if cur is None:
            skipped.append(name)
            continue
        mode = str(site.get("mode", defaults.get("mode", "auto"))).lower()

        if "error" in cur:
            st = state.setdefault(url, {"name": name})
            st["fails"] = st.get("fails", 0) + 1
            st["last_error"] = cur["error"]
            print(f"[fail {st['fails']}] {name}: {cur['error']}")
            if st["fails"] == FAIL_ALERT_AFTER:
                messages.append(f"WARNING: cannot read <b>{esc(name)}</b> for {FAIL_ALERT_AFTER} runs.\n"
                                f"<a href=\"{esc(url)}\">Open page</a>\nError: {esc(cur['error'])}\n"
                                "New jobs on this page will be MISSED until fixed.")
            continue

        # A page that used to have job links but now has none is suspicious (broken load) -> count as fail.
        real_prev = [u for u, v in prev.get("links", {}).items() if not is_nav_link(u, v.get("title", ""))
                     and not is_action_link(v.get("title", ""))]
        says_empty = any(EMPTY_RE.search(l) for l in cur.get("lines", []))
        if prev.get("mode") == "links" and mode in ("auto", "links") and not cur["links"] \
                and len(real_prev) >= 3 and not says_empty:
            st = state[url]
            st["fails"] = st.get("fails", 0) + 1
            st["last_error"] = "no job links found this time (page may not have loaded)"
            print(f"[suspicious {st['fails']}] {name}: 0 links now")
            if st["fails"] == FAIL_ALERT_AFTER:
                messages.append(f"WARNING: <b>{esc(name)}</b> shows 0 job links for {FAIL_ALERT_AFTER} runs "
                                f"(was {len(real_prev)}).\n<a href=\"{esc(url)}\">Open page</a>")
            continue

        if prev.get("fails", 0) >= FAIL_ALERT_AFTER:
            messages.append(f"OK again: <b>{esc(name)}</b> can be read again.")

        msg, new_st, ev = compare(site, prev, cur, mode)
        state[url] = new_st
        events.extend(ev)
        if "line_seen" not in prev and "line_hashes" not in prev:
            baselines.append(f"• {esc(name)}: {new_st['mode']} mode, {len(cur['links'])} links, "
                             f"{'browser' if cur['used_js'] else 'http'}")
        if msg:
            messages.append(msg)
        print(f"[ok] {name}: {new_st['mode']}, {len(cur['links'])} links" + (" -> ALERT" if msg else ""))

    # forget pages that were removed from sites.yaml (or moved to another part)
    wanted = {s["url"] for s in sites}
    state = {u: v for u, v in state.items() if u in wanted}

    # interesting (star) alerts first, then the rest (warnings etc. keep their order)
    messages.sort(key=lambda m: 0 if m.startswith(STAR) else 1)
    if baselines:
        messages.insert(0, f"Started watching {len(baselines)} new page(s) (part {k}/{n}, no alerts on the first run):\n"
                        + "\n".join(baselines))
    if skipped:
        print(f"Time budget used up: {len(skipped)} page(s) skipped this run, they are checked next run.")
    sent_ok = await send_all(args, client, messages)
    stamp = now_iso()
    run_info = {"run_id": os.getenv("GITHUB_RUN_ID", "local"), "at": stamp, "pages": len(sites),
                "alerts": len(messages), "skipped": skipped[:50], "skipped_count": len(skipped),
                "events": [dict(e, at=stamp) for e in events]}
    write_json(shard_file(k), {"n": n, "k": k, "sites": state, "run": run_info})
    return sent_ok


async def report(args, cfg, client, n):
    """Merges all parts: counters, Telegram commands, daily summary. Writes state/meta.json."""
    all_sites = load_sites(cfg)
    meta = read_json(META_FILE, None)
    if meta is None:
        meta = legacy_state().get(META_KEY, {})
    run_id = os.getenv("GITHUB_RUN_ID", "local")
    merged, missing, skipped = {}, [], 0
    for k in range(1, n + 1):
        part = read_json(shard_file(k), {})
        merged.update(part.get("sites", {}))
        info = part.get("run", {})
        if info.get("run_id") != run_id:        # this part crashed / timed out in this run
            missing.append(k)
            continue
        meta["alerts"] = meta.get("alerts", 0) + info.get("alerts", 0)
        meta["events"] = (meta.get("events", []) + info.get("events", []))[-500:]
        skipped += info.get("skipped_count", 0)
    meta["runs"] = meta.get("runs", 0) + 1
    meta["last_run"] = now_iso()
    meta["last_missing_parts"] = missing
    meta["last_skipped"] = skipped
    merged[META_KEY] = meta

    messages = []
    if not args.no_notify:
        messages.extend(await handle_commands(client, cfg, merged, all_sites))
    summary = daily_summary(cfg, merged, all_sites)
    if summary:
        messages.append(summary)
    write_json(META_FILE, merged[META_KEY])
    for p in STATE_DIR.glob("shard_*.json"):    # parts that no longer exist (number of parts was lowered)
        if int(p.stem.split("_")[1]) > n:
            p.unlink()
    return await send_all(args, client, messages)


async def send_all(args, client, messages):
    ok = True
    for m in messages:
        if args.no_notify:
            print("\n[no-notify]\n" + m)
        else:
            ok = await telegram_send(client, m) and ok
    return ok


async def check_mode(args, cfg, client):
    defaults = cfg.get("defaults", {}) or {}
    sites = load_sites(cfg)
    if args.check != "*":
        sites = [s for s in sites if args.check.lower() in s["name"].lower()]
    if not sites:
        sys.exit("No sites found in sites.yaml (or no name matched).")
    sem = asyncio.Semaphore(int(cfg.get("concurrency", 4)))
    pool = BrowserPool()

    async def one(site):
        async with sem:
            return site, await scan_site(site, defaults, client, pool, {})
    results = await asyncio.gather(*(one(s) for s in sites))
    await pool.close()
    for site, cur in results:
        name = site["name"]
        if "error" in cur:
            print(f"\n=== {name}: ERROR - {cur['error']}")
            continue
        print(f"\n=== {name}  [{'browser' if cur['used_js'] else 'http'}] "
              f"{len(cur['links'])} job links, {len(cur['lines'])} text lines")
        for u, t in list(cur["links"].items())[:args.show]:
            print(f"  - {t[:70]!r:72} {u}")
        if not cur["links"]:
            print("  (no job links -> this site will be watched by TEXT changes)")


async def run(args):
    cfg = load_yaml(SITES_FILE)
    global FILTER
    FILTER = KeywordFilter(cfg)
    async with httpx.AsyncClient(http2=False) as client:
        if args.test_telegram:
            ok = await telegram_send(client, "Career watcher: test message OK.")
            print("Telegram test:", "sent" if ok else "FAILED")
            return
        if args.check is not None:
            return await check_mode(args, cfg, client)
        ok = True
        if args.shard:
            k, n = (int(x) for x in args.shard.split("/"))
            if not 1 <= k <= n:
                sys.exit("--shard must look like 2/4")
            ok = await scan_part(args, cfg, client, k, n)
        elif args.report:
            ok = await report(args, cfg, client, args.report)
        else:                                   # simple local run: whole list in one go
            ok = await scan_part(args, cfg, client, 1, 1)
            ok = await report(args, cfg, client, 1) and ok
        if not ok:
            sys.exit("Some Telegram messages could not be sent (check token / chat ID).")


def main():
    ap = argparse.ArgumentParser(description="Watch careers pages and alert via Telegram.")
    ap.add_argument("--check", nargs="?", const="*", default=None,
                    help="test mode: print what is found per site (optionally filter by name); saves/sends nothing")
    ap.add_argument("--show", type=int, default=10, help="links to print per site in --check mode")
    ap.add_argument("--test-telegram", action="store_true", help="send a test Telegram message")
    ap.add_argument("--no-notify", action="store_true", help="print alerts instead of sending them")
    ap.add_argument("--shard", help="check only one part of the list, e.g. 2/4")
    ap.add_argument("--report", type=int, metavar="N", help="merge N parts, answer commands, daily summary")
    ap.add_argument("--budget", type=int, default=DEFAULT_BUDGET,
                    help="seconds after which no new pages are started (rest is checked next run)")
    asyncio.run(run(ap.parse_args()))


if __name__ == "__main__":
    main()
