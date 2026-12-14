"""Hyperion agent search relay.

Runs next to a fast uplink. One request from a slow client becomes a SearXNG query plus
parallel fetches of the top results, all at datacenter latency; the client gets back a
single compressed bundle of extracted text instead of paying DNS, TCP, TLS, redirects and
megabytes of subresources per page over its own link.

Pages still loading at the deadline keep loading in the background, so a follow-up
/v1/fetch for them is usually served from cache.

Native code (libxml2, trafilatura, PDFium) runs in worker processes, see native.py.
"""

import asyncio
import base64
import functools
import gzip
import json
import multiprocessing
import os
import re
import sys
import time
import urllib.parse
from collections import OrderedDict
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx
import zstandard
from curl_cffi import requests as cffi
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route

import answer as ans
import native
import textproc as tp

SEARXNG = os.environ.get("RELAY_SEARXNG", "http://127.0.0.1:8855")
# Another relay on a different (residential) IP that takes pages this one is blocked from.
WORKER = os.environ.get("RELAY_WORKER", "")
MAX_BODY = 3 * 1024 * 1024
MAX_PDF = 25 * 1024 * 1024  # a truncated PDF does not parse; papers with figures run past 5 MB
PAGE_TTL = 6 * 3600
SEARCH_TTL = 30 * 60
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/155.0.0.0 Safari/537.36"
)
TEXT_TYPES = ("text/html", "application/xhtml+xml", "text/plain", "application/pdf")

# Extraction is CPU-bound and the box is shared with SCOTUS prod, so cap concurrency.
EXTRACT_SLOTS = asyncio.Semaphore(4)
# Concurrent browser-fingerprinted fetches; libcurl is native code too, so keep it bounded.
CFFI_SLOTS = asyncio.Semaphore(6)
KEENABLE = "https://api.keenable.ai/v1/search/public"
NATIVE_TIMEOUT = 25.0


class NativePool:
    """Runs native.* calls in worker processes. A crash in a C library (libxml2, PDFium) kills a
    worker; the pool is rebuilt and the call retried once, so the server and the other requests
    carry on. A call that hangs past the timeout gets the workers killed and the pool rebuilt."""

    def __init__(self, workers=2, max_tasks=200):
        self.workers, self.max_tasks = workers, max_tasks
        self.pool = None
        self.restarts = 0

    def _new(self):
        # spawn, not fork: forking a process that already runs threads and an event loop is
        # exactly the kind of thing that corrupts native state.
        return ProcessPoolExecutor(
            max_workers=self.workers, mp_context=multiprocessing.get_context("spawn"),
            max_tasks_per_child=self.max_tasks, initializer=native.warm)

    def _reset(self, old):
        if self.pool is not old:  # another request already rebuilt it
            return
        self.restarts += 1
        pool, self.pool = self.pool, None
        try:
            for p in list((getattr(pool, "_processes", None) or {}).values()):
                p.kill()
            pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass

    async def run(self, fn, *args):
        loop = asyncio.get_running_loop()
        for attempt in (0, 1):
            if self.pool is None:
                self.pool = self._new()
            pool = self.pool
            try:
                return await asyncio.wait_for(loop.run_in_executor(pool, fn, *args), NATIVE_TIMEOUT)
            except BrokenProcessPool:
                log(ev="native_crash", fn=fn.__name__, attempt=attempt)
                self._reset(pool)
                if attempt:
                    raise RuntimeError("extractor crashed twice on this page")
            except asyncio.TimeoutError:
                log(ev="native_timeout", fn=fn.__name__)
                self._reset(pool)
                raise RuntimeError("extractor timed out")


native_pool = NativePool()


def log(**fields):
    """One compact JSON line per event to stdout (the journal). Never put secrets in here."""
    fields = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z", **fields}
    sys.stdout.write(json.dumps(fields, ensure_ascii=False, separators=(",", ":"), default=str) + "\n")
    sys.stdout.flush()


class TTLCache:
    def __init__(self, size, ttl):
        self.size, self.ttl, self.d = size, ttl, OrderedDict()

    def get(self, k):
        v = self.d.get(k)
        if v is None or time.monotonic() - v[0] > self.ttl:
            self.d.pop(k, None)
            return None
        self.d.move_to_end(k)
        return v[1]

    def put(self, k, v):
        self.d[k] = (time.monotonic(), v)
        self.d.move_to_end(k)
        while len(self.d) > self.size:
            self.d.popitem(last=False)


pages = TTLCache(2000, PAGE_TTL)
searches = TTLCache(500, SEARCH_TTL)
inflight: dict[str, asyncio.Task] = {}

client = httpx.AsyncClient(
    http2=True,
    follow_redirects=True,
    max_redirects=6,
    timeout=httpx.Timeout(8.0, connect=3.0),
    limits=httpx.Limits(max_connections=64, max_keepalive_connections=32, keepalive_expiry=120),
    headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
        "Accept-Language": "en-US,en;q=0.9",
    },
)


BLOCKED = (403, 429, 503)
SE_SITES = {"stackoverflow.com": "stackoverflow", "superuser.com": "superuser", "serverfault.com": "serverfault",
            "askubuntu.com": "askubuntu", "mathoverflow.net": "mathoverflow.net"}
SE_QUESTION = re.compile(r"^/questions/(\d+)")


def _blocked(status: int, headers) -> bool:
    return status in BLOCKED or headers.get("cf-mitigated") == "challenge"


async def _get_httpx(url):
    async with client.stream("GET", url) as r:
        body = bytearray()
        limit = MAX_PDF if "pdf" in r.headers.get("content-type", "") else MAX_BODY
        if r.status_code < 400:
            async for chunk in r.aiter_bytes():
                body += chunk
                if len(body) > limit:
                    break
        return r.status_code, r.headers, bytes(body), str(r.url), r.num_bytes_downloaded


async def _get_browserlike(url):
    # Chrome's TLS and HTTP/2 fingerprint gets past bot filters that reject plain clients.
    # One session per request, never shared, and at most CFFI_SLOTS at once.
    async with CFFI_SLOTS:
        async with cffi.AsyncSession(impersonate="chrome", timeout=10, allow_redirects=True) as sess:
            r = await sess.get(url, headers={"Accept-Language": "en-US,en;q=0.9"})
            limit = MAX_PDF if "pdf" in r.headers.get("content-type", "") else MAX_BODY
            body = r.content[:limit] if r.status_code < 400 else b""
            return r.status_code, r.headers, body, str(r.url), len(r.content)


async def _stack_exchange(url):
    u = urlsplit(url)
    host = u.netloc.lower().removeprefix("www.")
    site = SE_SITES.get(host) or (host.removesuffix(".stackexchange.com") if host.endswith(".stackexchange.com") else None)
    m = SE_QUESTION.match(u.path)
    if not site or not m:
        return None
    qid = m.group(1)
    api = "https://api.stackexchange.com/2.3"
    common = {"site": site, "filter": "withbody"}
    q, a = await asyncio.gather(
        client.get(f"{api}/questions/{qid}", params=common),
        client.get(f"{api}/questions/{qid}/answers", params={**common, "sort": "votes", "order": "desc", "pagesize": 5}),
    )
    items = q.json().get("items") if q.status_code == 200 else None
    if not items:
        return None
    title, text = await native_pool.run(native.se_render, items[0], a.json().get("items", []) if a.status_code == 200 else [])
    return {"title": title, "text": text, "status": 200, "final_url": url,
            "wire_bytes": len(q.content) + len(a.content), "via": "stackexchange-api"}


WIKI_PAGE = re.compile(r"^([a-z\-]+)\.(?:m\.)?wikipedia\.org$")
API_UA = "hyperion-relay/0.1 (https://github.com/claudegreenleaf-oss/hyperion)"


async def _wikipedia(url):
    # The extracts API returns the article as plain text: about 0.3 s, against about 2 s to
    # fetch and extract a long article's HTML.
    u = urlsplit(url)
    m = WIKI_PAGE.match(u.netloc.lower())
    if not m or not u.path.startswith("/wiki/") or u.query:
        return None
    title = urllib.parse.unquote(u.path[len("/wiki/"):])
    if not title or ":" in title:
        return None
    r = await client.get(f"https://{m.group(1)}.wikipedia.org/w/api.php", headers={"User-Agent": API_UA}, params={
        "action": "query", "prop": "extracts", "explaintext": 1, "redirects": 1, "titles": title, "format": "json"})
    if r.status_code != 200:
        return None
    page = next(iter(r.json().get("query", {}).get("pages", {}).values()), {})
    text = page.get("extract") or ""
    if not text:
        return None
    return {"title": page.get("title", title), "text": text, "status": 200, "final_url": url,
            "wire_bytes": len(r.content), "via": "wikipedia-api"}


async def _from_worker(url):
    async with httpx.AsyncClient(timeout=20, headers={"Accept-Encoding": "zstd, gzip"}) as c:
        r = await c.post(f"{WORKER}/v1/fetch", json={"urls": [url], "max_chars": 200000, "deadline_ms": 15000})
        p = r.json()["pages"][0]
    p["via"] = "worker:" + p.get("via", "direct")
    return p


async def _convert(rec, body: bytes, ctype: str, encoding: str | None):
    if ctype == "application/pdf" or body[:5] == b"%PDF-":
        async with EXTRACT_SLOTS:
            text = await native_pool.run(native.pdf_text, body)
        rec.setdefault("title", "")
    elif ctype == "text/plain":
        text = body.decode(encoding or "utf-8", errors="replace")
        rec.setdefault("title", "")
    elif ctype and not ctype.startswith(TEXT_TYPES):
        rec["error"] = f"unsupported type {ctype}"
        return
    else:
        html = body.decode(encoding or "utf-8", errors="replace")
        t0 = time.monotonic()
        async with EXTRACT_SLOTS:
            t1 = time.monotonic()
            text, rec["title"] = await native_pool.run(native.extract_html, html, rec["final_url"])
        rec["slot_wait_ms"], rec["extract_ms"] = round((t1 - t0) * 1000), round((time.monotonic() - t1) * 1000)
    rec["text"] = text
    if not text.strip():
        # Nothing server-rendered to extract: the page builds itself with JavaScript.
        rec["error"] = "needs JavaScript"


async def _load(url: str) -> dict:
    """Tiered fetch: site API adapters, then a plain client, then a Chrome-fingerprinted
    client for bot filters, then the residential worker (a different IP) when one is set."""
    t0 = time.monotonic()
    rec = {"url": url}
    try:
        adapted = await _stack_exchange(url) or await _wikipedia(url)
        if adapted:
            rec.update(adapted)
        else:
            status, headers, body, final, wire = await _get_httpx(url)
            via = "direct"
            if _blocked(status, headers):
                status, headers, body, final, wire = await _get_browserlike(url)
                via = "browserlike"
            if _blocked(status, headers) and WORKER:
                rec.update(await _from_worker(url))
            else:
                rec.update({"status": status, "final_url": final, "wire_bytes": wire, "via": via})
                if status >= 400:
                    rec["error"] = tp.short_status(status)
                    if headers.get("cf-mitigated") == "challenge":
                        rec["error"] = f"blocked {status} (bot challenge)"
                else:
                    ctype = headers.get("content-type", "").split(";")[0].strip().lower()
                    m = re.search(r"charset=([\w-]+)", headers.get("content-type", ""))
                    await _convert(rec, body, ctype, m.group(1) if m else None)
    except Exception as e:  # network errors, decode errors, extractor failures
        rec["error"] = tp.short_exception(e)
    finally:
        rec["fetch_ms"] = round((time.monotonic() - t0) * 1000)
    # Cache answers that will not change on retry; transient network failures and 5xx do not count.
    err = rec.get("error", "")
    if not err or 400 <= rec.get("status", 0) < 500 or err.startswith(("unsupported", "needs JavaScript")):
        pages.put(url, rec)
    return rec


def _page_task(url: str) -> asyncio.Task:
    t = inflight.get(url)
    if t is None:
        t = asyncio.create_task(_load(url))
        inflight[url] = t
        t.add_done_callback(lambda _t: inflight.pop(url, None))
    return t


async def _pages(urls, deadline_s, max_chars, use_cache=True, query=None, outline=False):
    out, tasks = {}, {}
    for u in urls:
        cached = pages.get(u) if use_cache else None
        if cached is not None:
            out[u] = dict(cached, cached=True)
        else:
            tasks[u] = _page_task(u) if use_cache else asyncio.create_task(_load(u))
    if tasks:
        await asyncio.wait(list(tasks.values()), timeout=deadline_s)
    for u, t in tasks.items():
        # asyncio.wait does not cancel, so a page past the deadline keeps loading into the cache.
        out[u] = t.result() if t.done() else {"url": u, "error": "still loading; retry shortly"}
    return [present(out[u], max_chars, query, outline) for u in urls]


# ------------------------------------------------------------------------------ search

# Searching is two sources in parallel, fused by rank: Keenable's keyless API called directly (it
# is fast, built for agents, and filters by publish date) and SearXNG across the engines below,
# which merges them by agreement. Measured through Cloudflare WARP on 2026-12-14: Yahoo, Google,
# Qwant, DuckDuckGo, Brave and Mojeek were suspended or rate-limited, and SearXNG's Bing engine
# matches single words of natural-language queries, so those are not used.
BASE_ENGINES = ("luxxle", "s1search", "yandex", "wikipedia")
NEWS_ENGINES = ("bing news", "yahoo news")  # the only engines here that honour time_range
ACADEMIC_ENGINES = ("arxiv", "semantic scholar")
CODE_ENGINES = ("stackoverflow", "github")
WEB_ENGINES = ("mdn",)
GRACE_S = 2.0  # how long the slower of the two sources may trail the faster one
ACADEMIC_CUES = {"paper", "papers", "arxiv", "preprint", "preprints", "abstract", "journal", "doi", "citation",
                 "citations", "proceedings", "theorem", "lemma", "meta-analysis", "survey", "benchmark"}
ACADEMIC_PHRASES = re.compile(r"\b(et al|clinical trial|literature review|peer[- ]reviewed|state of the art)\b", re.I)
CODE_CUES = {"error", "exception", "traceback", "stackoverflow", "github", "segfault", "compile", "compiler",
             "syntax", "regex", "api", "sdk", "cli", "npm", "pip", "cargo", "docker", "kubernetes", "git",
             "python", "javascript", "typescript", "rust", "golang", "java", "sql", "bash", "linux", "ubuntu",
             "asyncio", "react", "django", "flask", "nodejs", "node", "pytest", "stderr", "deprecated"}
WEB_CUES = {"css", "html", "dom", "javascript", "webassembly", "fetch", "svg", "canvas", "mdn", "http"}


def plan_engines(q: str, freshness: str | None) -> list[str]:
    words = set(re.findall(r"[a-z0-9.+#-]+", q.lower()))
    engines = list(BASE_ENGINES)
    if words & ACADEMIC_CUES or ACADEMIC_PHRASES.search(q):
        engines += ACADEMIC_ENGINES
    if words & CODE_CUES or re.search(r"\b[a-z]+\d{3,}\b", q.lower()):  # error codes like E0502
        engines += CODE_ENGINES
    if words & WEB_CUES:
        engines += WEB_ENGINES
    if freshness:
        engines += NEWS_ENGINES
    return engines


def _snip(s: str, cap: int = 300) -> str:
    s = tp.clean_snippet(s)
    if len(s) <= cap:
        return s
    return s[:cap].rsplit(" ", 1)[0] + "..."


async def _searx(q: str, engines: list[str], time_range: str | None = None, timeout: float = 6.0):
    """One SearXNG query across `engines`. Returns (results, answered engines, unresponsive notes)."""
    params = {"q": q, "format": "json", "language": "en", "engines": ",".join(engines)}
    if time_range:
        params["time_range"] = time_range
    r = await client.get(f"{SEARXNG}/search", params=params, timeout=timeout)
    if r.status_code != 200:
        raise RuntimeError(f"searxng http {r.status_code}")
    d = r.json()
    out, answered = [], set()
    for x in d.get("results", []):
        u = x.get("url")
        if not u:
            continue
        engs = x.get("engines") or ([x["engine"]] if x.get("engine") else [])
        answered.update(engs)
        out.append({"title": x.get("title", ""), "url": u, "snippet": x.get("content") or "",
                    "date": tp.short_date(x.get("publishedDate")), "engines": list(engs)})
    unresponsive = [f"{n}: {why}" for n, why in d.get("unresponsive_engines", [])]
    return out, sorted(answered), unresponsive


async def _keenable(q: str, n: int, after: str | None = None, timeout: float = 5.0):
    """Keenable's keyless API directly: SearXNG's engine cannot pass `published_after`."""
    body = {"query": q, "max_results": min(n + 2, 12), "snippet_max_length": 300}
    if after:
        body["published_after"] = after
    r = await client.post(KEENABLE, json=body, headers={"X-Keenable-Title": "hyperion-relay"}, timeout=timeout)
    if r.status_code != 200:
        raise RuntimeError(f"keenable http {r.status_code}")
    out = [{"title": x.get("title", ""), "url": x["url"], "snippet": x.get("snippet") or "",
            "date": tp.short_date(x.get("published_at")), "engines": ["keenable"]}
           for x in r.json().get("results", []) if x.get("url")]
    return out, (["keenable"] if out else []), []


def _tidy(raw: list[dict], n: int, q: str, cutoff: datetime | None = None) -> list[dict]:
    """Clean URLs, merge duplicates by canonical URL, drop junk, put real pages before bare
    homepages, and show at most two results per site."""
    seen, order = {}, []
    for x in raw:
        u = tp.clean_url(x["url"])
        h = tp.host_of(u)
        if not u.startswith(("http://", "https://")) or h in tp.JUNK_HOSTS:
            continue
        if cutoff and x.get("date") and x["date"] < cutoff.strftime("%Y-%m-%d"):
            continue
        k = tp.canon_key(u)
        e = seen.get(k)
        if e:
            e["engines"] += [g for g in x.get("engines", []) if g not in e["engines"]]
            e["snippet"] = e["snippet"] or _snip(x.get("snippet", ""))
            e["date"] = e["date"] or x.get("date", "")
            continue
        e = {"title": " ".join((x.get("title") or "").split()) or h, "url": u, "host": h,
             "snippet": _snip(x.get("snippet", "")), "date": x.get("date", ""), "engines": list(x.get("engines", []))}
        seen[k] = e
        order.append(e)
    qt = set(tp.terms(q))
    if len(qt) >= 3:
        def bare(e):
            return tp.is_homepage(e["url"]) and not (set(tp.terms(e["host"].rsplit(".", 1)[0])) & qt)
        real = [e for e in order if not bare(e)]
        if len(real) >= 3:
            order = real + [e for e in order if bare(e)]
    out, rest, count = [], [], {}
    for e in order:
        if count.get(e["host"], 0) < 2:
            out.append(e)
            count[e["host"]] = count.get(e["host"], 0) + 1
        else:
            rest.append(e)
    return (out + rest)[:n]


def _rrf(lists: list[list[dict]], k: int = 60) -> list[dict]:
    """Reciprocal rank fusion of ranked lists that came from different services."""
    score, first = {}, {}
    for lst in lists:
        for rank, x in enumerate(lst):
            key = tp.canon_key(tp.clean_url(x["url"]))
            score[key] = score.get(key, 0.0) + 1.0 / (k + rank)
            if key in first:
                first[key]["engines"] += [g for g in x.get("engines", []) if g not in first[key]["engines"]]
                first[key]["date"] = first[key].get("date") or x.get("date", "")
            else:
                first[key] = dict(x, engines=list(x.get("engines", [])))
    return [first[key] for key in sorted(score, key=lambda c: -score[c])]


BING_UNWRAP = re.compile(r"^https?://(?:www\.)?bing\.com/ck/a\?")
bing_client = httpx.AsyncClient(
    http2=True, timeout=httpx.Timeout(5.0, connect=2.0),
    limits=httpx.Limits(max_keepalive_connections=8, keepalive_expiry=300),
    headers={"User-Agent": UA, "Accept": "text/html", "Accept-Language": "en-US,en;q=0.9"},
)


def _bing_url(href: str) -> str:
    # Result links are click-tracking redirects carrying the target as "a1" + urlsafe base64.
    if not BING_UNWRAP.match(href):
        return href
    u = urllib.parse.parse_qs(urlsplit(href).query).get("u", [""])[0]
    if not u.startswith("a1"):
        return href
    try:
        return base64.urlsafe_b64decode(u[2:] + "=" * (-len(u[2:]) % 4)).decode()
    except ValueError:
        return href


async def _bing(q: str, n: int):
    """Last resort: Bing's own results page, en-US market. It matches single words of
    natural-language queries, so it only runs when SearXNG returned fewer than 3 results."""
    r = await bing_client.get("https://www.bing.com/search", params={"q": q, "setlang": "en-US", "cc": "US", "mkt": "en-US"})
    r.raise_for_status()
    rows = await native_pool.run(native.parse_bing, r.text, n)
    out = [{"title": t, "url": _bing_url(h), "snippet": sn, "date": "", "engines": ["bing-direct"]}
           for h, t, sn in rows if _bing_url(h).startswith("http")]
    if not out:
        raise RuntimeError("bing returned no results (challenge page?)")
    return out, ["bing-direct"], []


def _reply(request: Request, obj, status=200) -> Response:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()
    ae = request.headers.get("accept-encoding", "")
    headers = {"Content-Type": "application/json", "X-Raw-Bytes": str(len(raw))}
    if "zstd" in ae:
        body = zstandard.ZstdCompressor(level=9).compress(raw)
        headers["Content-Encoding"] = "zstd"
    elif "gzip" in ae:
        body = gzip.compress(raw, 6)
        headers["Content-Encoding"] = "gzip"
    else:
        body = raw
    return Response(body, status_code=status, headers=headers)


def _int(d, k, default, lo, hi):
    try:
        return max(lo, min(hi, int(d.get(k, default))))
    except (TypeError, ValueError):
        return default


GOOD_CHARS = 300  # a fetched page counts toward the reply once it has this much text


def present(rec, max_chars, query=None, outline=False):
    """Shape one fetched page for a reply: the outline, the passages that best match `query`, or
    the start of the text; `chars` is the full length and `more` what was left out."""
    r = {k: v for k, v in rec.items() if k != "text"}
    text = rec.get("text") or ""
    r["chars"] = len(text)
    if outline:
        r["headings"] = tp.headings(text)
    elif text:
        r["text"], r["more"] = tp.best_passages(text, query, max_chars)
        r["truncated"] = r["more"] > 0
    return r


class SearchError(Exception):
    pass


def endpoint(name):
    """Decode the JSON body, time the call, and turn any failure into a JSON error plus a log line."""
    def deco(fn):
        @functools.wraps(fn)
        async def wrapper(request: Request):
            t0 = time.monotonic()
            try:
                d = await request.json()
                if not isinstance(d, dict):
                    raise ValueError("not an object")
            except Exception:
                log(ep=name, err="bad request body")
                return _reply(request, {"error": "request body must be a JSON object"}, 400)
            try:
                return await fn(request, d, t0)
            except SearchError as e:
                return _reply(request, {"error": str(e)}, 502)
            except Exception as e:
                msg = f"{type(e).__name__}: {e}"[:300]
                log(ep=name, err=msg, ms=round((time.monotonic() - t0) * 1000))
                return _reply(request, {"error": f"relay error: {msg}"}, 500)
        return wrapper
    return deco


@endpoint("search")
async def search(request: Request, d: dict, t0: float):
    q = " ".join(str(d.get("q", "")).split())
    if not q:
        return _reply(request, {"error": "missing q"}, 400)
    out = await _run_search(q, _int(d, "n", 8, 1, 20), _int(d, "fetch", 3, 0, 8),
                            _int(d, "max_chars", 6000, 200, 100000),
                            t0 + _int(d, "deadline_ms", 5000, 500, 30000) / 1000,
                            d.get("cache", True) is not False, t0,
                            freshness=str(d.get("freshness") or "").lower() or None,
                            excerpt=_int(d, "excerpt_chars", 0, 0, 20000), src="search")
    return _reply(request, out)


def _quiet(t: asyncio.Task):
    if not t.cancelled():
        t.exception()  # mark retrieved: a source that finishes after we moved on may have failed


async def _gather(q, n, engines, freshness, cutoff, left):
    """Ask Keenable and SearXNG at once. Returns (ranked lists, engines that answered, problems).
    The slower source gets GRACE_S after the faster one; if it is still busy we move on, and it
    keeps running (Keenable then has the answer cached for the next, identical, query)."""
    after = cutoff.strftime("%Y-%m-%d") if cutoff else None
    sx_engines = list(NEWS_ENGINES) if cutoff else [e for e in engines if e not in NEWS_ENGINES]
    names = {asyncio.ensure_future(_keenable(q, n, after, 6.0)): "keenable",
             asyncio.ensure_future(_searx(q, sx_engines, freshness if cutoff else None, left())): "searxng"}
    for t in names:
        t.add_done_callback(_quiet)
    done, pending = await asyncio.wait(names, timeout=left(), return_when=asyncio.FIRST_COMPLETED)
    if pending and done:
        more, pending = await asyncio.wait(pending, timeout=min(GRACE_S * (2.5 if cutoff else 1), left()))
        done |= more
    lists, answered, problems = [], set(), []
    for t, name in names.items():
        if t not in done:
            problems.append(f"{name}: slow, left out")
        elif t.exception():
            problems.append(f"{name}: {type(t.exception()).__name__}: {t.exception()}"[:120])
        else:
            r, a, u = t.result()
            if name == "searxng":
                lists.insert(0, r)  # SearXNG's list already merges engines; Keenable's follows
            else:
                lists.append(r)
            answered.update(a)
            problems += u
    return lists, answered, problems


async def _search_results(q, n, freshness, deadline, use_cache):
    """Ranked results plus which engines answered. Cached for SEARCH_TTL."""
    key = (q, n, freshness or "")
    hit = searches.get(key) if use_cache else None
    if hit is not None:
        return dict(hit, cached=True)
    cutoff = tp.fresh_cutoff(freshness)
    engines = plan_engines(q, freshness)
    fallback, notes = False, []

    def left():
        return max(0.5, min(6.0, deadline - time.monotonic()))

    # With a freshness window: Keenable filtered by publish date, SearXNG restricted to the news
    # engines that honour time_range. Fewer than 3 survivors means the window was too tight.
    lists, answered, problems = await _gather(q, n, engines, freshness, cutoff, left)
    results = _tidy(_rrf(lists), n, q, cutoff) if lists else []
    if cutoff and len(results) < 3:
        notes.append(f"fewer than 3 results from the last {freshness}; older pages included")
        more, a2, p2 = await _gather(q, n, engines, None, None, left)
        answered |= a2
        problems += p2
        results = _tidy(_rrf([results] + more), n, q)
    if len(results) < 3 and deadline - time.monotonic() > 0.4:
        try:
            r, a, _ = await asyncio.wait_for(_bing(q, n), timeout=min(4.0, left()))
            answered.update(a)
            fallback = True
            results = _tidy(results + r, n, q)
        except Exception as e:
            problems.append(f"bing-direct: {type(e).__name__}: {e}"[:120])
    if not results:
        why = "; ".join(problems[:4]) or "no engine returned results"
        log(ep="search", q=q[:200], err=why[:300], unresponsive=problems[:8])
        raise SearchError(f"search failed: {why}"[:300])
    out = {"results": results, "engines": sorted(answered), "unresponsive": problems[:8],
           "fallback": fallback, "notes": notes}
    if not any("left out" in p for p in problems):  # an incomplete answer is not worth remembering
        searches.put(key, out)
    return dict(out, cached=False)


async def _run_search(q, n, fetch, max_chars, deadline, use_cache, t0, freshness=None, excerpt=0, src="answer"):
    """Search, then read `fetch` result pages, optimized for time to a useful answer.

    Pages are read from the top fetch+2 results, starting the moment the search answers, and the
    reply goes out as soon as `fetch` of them have usable text, in rank order, instead of
    waiting for the slowest page. Stragglers keep loading into the cache. (Speculatively
    loading Bing's top results while the search works was measured and dropped: only 4 of 60 of
    them ended up in the final top 3, so it mostly took extraction slots from real pages.)
    With `excerpt` set, each page's text is the best-matching passages for the query, up to that
    many characters, instead of the start of the page.
    """
    # use_cache False measures a cold search (used by the benchmark).
    tasks: dict[str, asyncio.Task] = {}

    def start(url):
        if url in tasks:
            return
        hit = pages.get(url) if use_cache else None
        if hit is not None:
            done = asyncio.get_running_loop().create_future()
            done.set_result(dict(hit, cached=True))
            tasks[url] = done
        else:
            tasks[url] = _page_task(url) if use_cache else asyncio.create_task(_load(url))

    sr = await _search_results(q, n, freshness, deadline, use_cache)
    results = sr["results"]
    t_search = time.monotonic()

    def shape(rec):
        return present(rec, excerpt or max_chars, q if excerpt else None)

    chosen = []
    if fetch:
        candidates = [r["url"] for r in results[:fetch + 2]]
        for u in candidates:
            start(u)

        def good():
            return [u for u in candidates if tasks[u].done() and not tasks[u].exception()
                    and len(tasks[u].result().get("text") or "") >= GOOD_CHARS]

        pending = {tasks[u] for u in candidates}
        while len(good()) < fetch and pending:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            done, pending = await asyncio.wait(pending, timeout=left, return_when=asyncio.FIRST_COMPLETED)
        chosen = [shape(tasks[u].result()) for u in good()[:fetch]]
        if len(chosen) < fetch:
            # Say what happened to the rest so the agent can decide whether to retry them.
            for u in candidates:
                if len(chosen) >= fetch:
                    break
                t = tasks[u]
                if t.done() and not t.exception() and len(t.result().get("text") or "") >= GOOD_CHARS:
                    continue
                rec = t.result() if t.done() and not t.exception() else {
                    "url": u, "error": "still loading; retry shortly"}
                chosen.append(shape(rec))
    total_ms = round((time.monotonic() - t0) * 1000)
    ok = sum(1 for p in chosen if not p.get("error"))
    log(ep=src, q=q[:200], freshness=freshness, engines=sr["engines"], unresponsive=sr["unresponsive"],
        results=len(results), fallback=sr["fallback"], search_cached=sr["cached"], pages_ok=ok,
        pages_failed=len(chosen) - ok, page_errors=[p["error"] for p in chosen if p.get("error")],
        search_ms=round((t_search - t0) * 1000), ms=total_ms)
    return {
        "query": q,
        "results": results,
        "pages": chosen,
        "engines": sr["engines"],
        "notes": sr["notes"],
        "timing": {"search_ms": round((t_search - t0) * 1000), "total_ms": total_ms,
                   "search_cached": sr["cached"], "engine": "bing" if sr["fallback"] else "searxng",
                   "engines": sr["engines"], "unresponsive": sr["unresponsive"]},
    }


@endpoint("fetch")
async def fetch(request: Request, d: dict, t0: float):
    urls = [u for u in d.get("urls", []) if isinstance(u, str) and urlsplit(u).scheme in ("http", "https")][:10]
    if not urls:
        return _reply(request, {"error": "missing urls"}, 400)
    max_chars = _int(d, "max_chars", 12000, 200, 200000)
    deadline = _int(d, "deadline_ms", 8000, 500, 30000) / 1000
    query = " ".join(str(d.get("query") or "").split()) or None
    got = await _pages(urls, deadline, max_chars, d.get("cache", True) is not False, query, bool(d.get("outline")))
    ms = round((time.monotonic() - t0) * 1000)
    log(ep="fetch", urls=len(urls), query=(query or "")[:120], outline=bool(d.get("outline")),
        pages_ok=sum(1 for p in got if not p.get("error")), pages_failed=sum(1 for p in got if p.get("error")),
        page_errors=[p["error"] for p in got if p.get("error")], ms=ms)
    return _reply(request, {"pages": got, "timing": {"total_ms": ms}})


answers = TTLCache(300, 10 * 60)


def _marks(short: str, voice: bool) -> str:
    """Answers mark the words that answer the question in **asterisks**; the notch draws them as a
    highlight, and anything else gets plain text."""
    return short if voice else short.replace("**", "")


async def _produce(q: str, st: ans.Stream, voice: bool = False, commands: str = "", now: str = ""):
    """Fill one answer stream. Spoken requests are routed first: open a site, answer from the
    model's knowledge, or search (with a cleaned-up query) and answer from the pages."""
    t0 = time.monotonic()
    sq = q
    early = None
    if voice:
        # Search the words as heard while the router decides; if it keeps the query (or the
        # request turns out to be a command), no time was spent waiting for it.
        early = asyncio.get_running_loop().create_task(_run_search(q, 8, 2, 8000, t0 + 4.5, True, t0))
        r = await ans.route(q, commands, now)
        if r and r["kind"] != "search":
            early.cancel()
        if r and r["kind"] == "command":
            await st.put({"type": "command", "id": r["id"], "args": r["args"], "done": r["done"]})
            await st.put({"type": "done"}, last=True)
            return
        if r and r["kind"] == "open":
            await st.put({"type": "open", "url": r["url"], "label": r["label"]})
            await st.put({"type": "done"}, last=True)
            return
        if r and r["kind"] == "answer":
            await st.put({"type": "answer", "easy": True, "short": _marks(r["answer"], voice), "url": "", "host": "",
                          "by": "knowledge", "model": ans.MODEL})
            await st.put({"type": "done"}, last=True)
            return
        if r and r["kind"] == "search":
            sq = r["query"]
        await st.put({"type": "query", "q": sq})
    try:
        if early is not None and not early.cancelled() and sq.lower().strip(" ?.") == q.lower().strip(" ?."):
            out = await early
        else:
            if early is not None:
                early.cancel()
            # Two pages are enough for a short spoken answer and arrive sooner than three.
            out = await _run_search(sq, 8, 2 if voice else 3, 8000, t0 + 4.5, True, t0)
    except SearchError as e:
        await st.put({"type": "error", "error": str(e)}, last=True)
        return
    results = [{"title": r.get("title", ""), "url": r["url"], "host": ans.host_of(r["url"]),
                "snippet": r.get("content") or r.get("snippet") or "", "official": ans.is_official(r["url"])}
               for r in out["results"]]
    await st.put({"type": "sources", "results": results, "timing": out["timing"]})
    got = [p for p in out["pages"] if p.get("text")]
    await st.put({"type": "pages", "pages": [
        {"url": p["url"], "final_url": p.get("final_url", p["url"]), "title": p.get("title", ""),
         "host": ans.host_of(p.get("final_url", p["url"])), "text": p["text"]} for p in got]})
    picks = ans.best_sentences(sq, got)
    best = picks[0] if picks else None
    if best:
        page = got[best["i"]]
        await st.put({"type": "passage", "text": best["text"], "score": best["score"], "url": page["url"],
                      "host": ans.host_of(page.get("final_url", page["url"])), "title": page.get("title", "")})
    excerpts = [{"text": c["text"], "host": ans.host_of(got[c["i"]]["url"]), "url": got[c["i"]]["url"]} for c in picks[:5]]
    m = await ans.model_answer(sq, excerpts, got)
    if m and m.get("easy"):
        ev = {"type": "answer", "easy": True, "short": _marks(m["short"], voice), "url": m["url"], "host": m["host"],
              "passage": m["passage"], "by": "model", "model": ans.CLAUDE_MODEL if ans._claude else ans.MODEL,
              "model_ms": m["ms"]}
    elif best:
        easy = ans.heuristic_easy(sq, best) and m is None
        ev = {"type": "answer", "easy": easy, "short": best["text"], "url": excerpts[0]["url"],
              "host": excerpts[0]["host"], "by": "extract", "model_ms": m["ms"] if m else None}
    else:
        ev = {"type": "answer", "easy": False, "short": "", "url": results[0]["url"] if results else "",
              "host": results[0]["host"] if results else "", "by": "none"}
    await st.put(ev)
    await st.put({"type": "done"}, last=True)


async def answer(request: Request):
    """POST {q, texts?, prefetch?} -> NDJSON events: sources, pages (only with texts), passage,
    answer, done. Requests for the same query share one stream, and finished ones replay
    from cache, so the listener's speculative request warms the final one."""
    d = await request.json()
    q = re.sub(r"\s+", " ", str(d.get("q", ""))).strip()[:300]
    if not q:
        return _reply(request, {"error": "missing q"}, 400)
    key = q.lower().rstrip("?. ")
    st = answers.get(key)
    if st is None:
        st = ans.Stream()
        answers.put(key, st)
        asyncio.get_running_loop().create_task(_produce(
            q, st, bool(d.get("voice")), str(d.get("commands", ""))[:20000], str(d.get("now", ""))[:40]))
    if d.get("prefetch"):
        return Response(status_code=204)
    texts = bool(d.get("texts"))

    async def lines():
        async for ev in st.follow():
            if ev["type"] == "pages" and not texts:
                continue
            yield json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n"

    return StreamingResponse(lines(), media_type="application/x-ndjson", headers={"Cache-Control": "no-store"})


async def healthz(request: Request):
    return _reply(request, {"ok": True, "pages_cached": len(pages.d), "inflight": len(inflight),
                            "native_restarts": native_pool.restarts,
                            "answers_cached": len(answers.d), "claude": ans.CLAUDE_MODEL if ans._claude else None,
                            "local_model": ans.MODEL if ans.LLM else None})


async def _warm_native():
    # Spawn the extractor workers now so the first page read does not pay for their imports.
    if native_pool.pool is None:
        native_pool.pool = native_pool._new()
    loop = asyncio.get_running_loop()
    await asyncio.gather(*(loop.run_in_executor(native_pool.pool, native.warm) for _ in range(native_pool.workers)),
                         return_exceptions=True)
    log(ev="start", searxng=SEARXNG, worker=bool(WORKER), native_workers=native_pool.workers)


app = Starlette(on_startup=[lambda: asyncio.get_running_loop().create_task(_warm_native())], routes=[
    Route("/v1/search", search, methods=["POST"]),
    Route("/v1/fetch", fetch, methods=["POST"]),
    Route("/v1/answer", answer, methods=["POST"]),
    Route("/healthz", healthz),
])
