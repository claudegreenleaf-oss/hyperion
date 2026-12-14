# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=2,<3", "httpx>=0.28", "zstandard>=0.23"]
# ///
"""Thin MCP front end for the Hyperion search relay.

All the heavy work (search, page fetches, text extraction, picking the passages that matter)
happens on the relay; this process checks the relay is reachable, forwards the call on a warm
keep-alive connection, and formats the reply as compact text. It never raises into the agent:
every failure comes back as a plain tool result that says what went wrong.
"""

import asyncio
import os
import time
from typing import Literal
from urllib.parse import urlsplit

import httpx
from mcp.server.mcpserver import MCPServer

RELAY = os.environ.get("HYPERION_RELAY", "http://100.104.232.110:8790").rstrip("/")
_u = urlsplit(RELAY)
RELAY_HOST, RELAY_PORT = _u.hostname or "100.104.232.110", _u.port or (443 if _u.scheme == "https" else 80)

CONNECT_TIMEOUT = 1.5   # seconds to learn that the relay is not there
UP_TTL, DOWN_TTL = 30.0, 10.0  # how long a reachability result is trusted
SNIPPET = 220

mcp = MCPServer("hyperion-search")

# ---------------------------------------------------------------------------- reachability

_reach: dict = {"ok": None, "why": "", "at": 0.0, "task": None}


async def _probe() -> tuple[bool, str]:
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(RELAY_HOST, RELAY_PORT), CONNECT_TIMEOUT)
        w.close()
        return True, ""
    except ConnectionRefusedError:
        return False, "refused the connection (is the relay service running?)"
    except (asyncio.TimeoutError, OSError):
        return False, "did not answer (is Tailscale running on this machine? `tailscale up`)"


async def _reachable() -> str:
    """'' when the relay accepts TCP connections, else the reason it does not. Cached; parallel
    callers share one probe."""
    now = time.monotonic()
    if _reach["ok"] is not None and now - _reach["at"] < (UP_TTL if _reach["ok"] else DOWN_TTL):
        return "" if _reach["ok"] else _reach["why"]
    if _reach["task"] is None or _reach["task"].done():
        _reach["task"] = asyncio.ensure_future(_probe())
    ok, why = await asyncio.shield(_reach["task"])
    _reach.update(ok=ok, why=why, at=time.monotonic())
    return "" if ok else why


def _unreachable(why: str) -> str:
    return f"hyperion unreachable: relay {RELAY_HOST}:{RELAY_PORT} {why}. Use WebSearch/WebFetch for now."


# ---------------------------------------------------------------------------- transport

_clients: list[httpx.AsyncClient] = []
_ewma = 1.5
_last_call = 0.0
_warm_task: asyncio.Task | None = None


def _make_clients():
    # Two independent connections: on a lossy link a lost packet can stall one TCP connection
    # for a full retransmission timeout, so a hedge on the other connection usually wins.
    return [httpx.AsyncClient(
        base_url=RELAY, headers={"Accept-Encoding": "zstd, gzip"},
        timeout=httpx.Timeout(40.0, connect=5.0),
        limits=httpx.Limits(max_keepalive_connections=2, keepalive_expiry=600)) for _ in range(2)]


async def _attempt(c: httpx.AsyncClient, path: str, body: dict) -> tuple[int, dict | str]:
    r = await c.post(path, json=body)
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, r.text[:300]


async def _post(path: str, body: dict) -> tuple[int, dict | str]:
    """POST to the relay, hedged: with no answer within ~2.5x the usual time, send the same
    request on the second connection and take whichever answers first. The relay shares
    in-flight work between duplicates, so a hedge costs a few hundred bytes. Any HTTP reply,
    including an error status, counts as an answer; only transport failures trigger the hedge."""
    global _ewma, _last_call, _warm_task
    if not _clients:
        _clients.extend(_make_clients())
    if _warm_task is None or _warm_task.done():
        _warm_task = asyncio.ensure_future(_keep_warm())
    t0 = _last_call = time.monotonic()
    tasks = [asyncio.ensure_future(_attempt(_clients[0], path, body))]
    try:
        done, _ = await asyncio.wait(tasks, timeout=min(10.0, max(2.5, 2.5 * _ewma)))
        if not done or tasks[0].exception():
            tasks.append(asyncio.ensure_future(_attempt(_clients[1], path, body)))
        pending, err = set(tasks), None
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for f in done:
                if f.exception() is None:
                    _ewma = 0.8 * _ewma + 0.2 * (time.monotonic() - t0)
                    return f.result()
                err = f.exception()
        raise err
    finally:
        for t in tasks:
            t.cancel()


async def _keep_warm():
    # While an agent is active (a call in the last 10 minutes), touch the relay every minute so
    # the connections, NAT mappings and the tailnet path stay warm. Costs ~1 KB a minute.
    while time.monotonic() - _last_call < 600:
        await asyncio.sleep(60)
        if time.monotonic() - _last_call < 600:
            for c in _clients:
                try:
                    await c.get("/healthz", timeout=10)
                except Exception:
                    pass


async def _call(path: str, body: dict) -> dict | str:
    """The relay's JSON reply, or a plain-text explanation of why there is none. Never raises."""
    why = await _reachable()
    if why:
        return _unreachable(why)
    try:
        status, data = await _post(path, body)
    except httpx.TimeoutException:
        return "hyperion: the relay did not reply within 40 s. Use WebSearch/WebFetch for now."
    except Exception as e:
        _reach["ok"] = None  # re-probe on the next call
        return f"hyperion: could not reach the relay ({type(e).__name__}: {e}). Use WebSearch/WebFetch for now."
    if status != 200 or not isinstance(data, dict):
        msg = data.get("error") if isinstance(data, dict) else data
        return f"hyperion relay error {status}: {msg or 'no details'}"
    return data


# ---------------------------------------------------------------------------- formatting

def _trim(s: str, cap: int) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= cap else s[:cap].rsplit(" ", 1)[0].rstrip(",;:") + "..."


def _result_line(i: int, r: dict) -> str:
    head = f"{i}. {_trim(r.get('title') or r['url'], 110)} · {r.get('host') or ''}"
    if r.get("date"):
        head += f" · {r['date']}"
    out = f"{head}\n   {r['url']}"
    if r.get("snippet"):
        out += f"\n   {_trim(r['snippet'], SNIPPET)}"
    return out


def _more(p: dict) -> str:
    n = p.get("more") or 0
    return f"\n({n:,} more chars; read_pages(url, query=...) for more)" if p.get("truncated") and n else ""


def _page_block(p: dict, label: str | None = None) -> str:
    url = p.get("final_url") or p["url"]
    if p.get("error"):
        return f"- not read: {url} ({p['error']})"
    from_title = _trim(p.get("title") or "", 100)
    head = f"## {label or from_title or urlsplit(url).netloc}"
    if label is None:
        head += f"\n{url}"
    if p.get("headings") is not None:
        hs = p["headings"]
        body = "\n".join(hs) if hs else "(no headings found; read_pages with query=... to search it)"
        return f"{head}\n({p.get('chars', 0):,} chars)\n{body}"
    return f"{head}\n{(p.get('text') or '').strip()}{_more(p)}"


# ---------------------------------------------------------------------------- tools

@mcp.tool()
async def web_search(query: str, num_results: int = 6, read_top: int = 1, max_chars_per_page: int = 1200,
                     freshness: Literal["day", "week", "month", "year"] | None = None) -> str:
    """Search the web; returns ranked results (title, host, date, URL, snippet) and the passages of the top page(s) that best match the query.

    Args:
        query: keywords or a natural question.
        num_results: results to list (1-20).
        read_top: top results whose best passages are included (0-5); read_pages for others.
        max_chars_per_page: size of each included excerpt.
        freshness: only pages published within the last day/week/month/year (for news).
    """
    try:
        d = await _call("/v1/search", {
            "q": query, "n": max(1, min(20, num_results)), "fetch": max(0, min(5, read_top)),
            "excerpt_chars": max(200, min(20000, max_chars_per_page)), "freshness": freshness or ""})
        if isinstance(d, str):
            return d
        if d.get("error"):
            return f"hyperion search failed: {d['error']}"
        results = d.get("results", [])
        engines = ", ".join(d.get("engines") or []) or "unknown"
        head = f"# {_trim(d.get('query', query), 80)} | engines: {engines} | {len(results)} results"
        out = [head] + [_result_line(i, r) for i, r in enumerate(results, 1)]
        for note in d.get("notes") or []:
            out.append(f"(note: {note})")
        by_url = {r["url"]: i for i, r in enumerate(results, 1)}
        for p in d.get("pages") or []:
            n = by_url.get(p["url"])
            if p.get("error"):
                out.append(f"- result {n or '?'} not read ({p['error']})")
            else:
                out.append(_page_block(p, label=f"Result {n} excerpt" if n else None))
        return "\n".join(out)
    except Exception as e:
        return f"hyperion: web_search failed ({type(e).__name__}: {e}). Use WebSearch for now."


@mcp.tool()
async def read_pages(urls: list[str], query: str = "", max_chars: int = 4000, outline: bool = False) -> str:
    """Fetch web pages (up to 10, in parallel) and return extracted text. With query, only the passages that best match it.

    Args:
        urls: http(s) URLs.
        query: what you are looking for; returns the best-matching passages instead of the page start.
        max_chars: cap per page.
        outline: return only the page's headings (find a section, then call again with query).
    """
    try:
        urls = [u for u in urls if isinstance(u, str) and u.startswith(("http://", "https://"))]
        if not urls:
            return "hyperion: no http(s) URLs given."
        d = await _call("/v1/fetch", {"urls": urls[:10], "max_chars": max(200, min(200000, max_chars)),
                                      "query": query, "outline": outline})
        if isinstance(d, str):
            return d
        if d.get("error"):
            return f"hyperion fetch failed: {d['error']}"
        blocks = [_page_block(p) for p in d.get("pages", [])]
        ok = [b for b in blocks if not b.startswith("- not read")]
        dead = [b for b in blocks if b.startswith("- not read")]
        return "\n\n".join(ok + (["\n".join(dead)] if dead else [])) or "hyperion: the relay returned no pages."
    except Exception as e:
        return f"hyperion: read_pages failed ({type(e).__name__}: {e}). Use WebFetch for now."


if __name__ == "__main__":
    mcp.run()
