# Hyperion search relay

Agent web search for slow, lossy links. An agent's search normally costs its own link
DNS, TCP, TLS and redirect round trips plus megabytes of subresources for every page it
reads. Here, one request to a relay with a fast uplink runs the search, fetches the top
results in parallel, extracts their main text, picks the passages that answer the query, and
returns a few kilobytes of compressed JSON: one round trip.

## Pieces

- `server.py`: the relay (Starlette + httpx) on scotus-vps, tailnet `100.104.232.110:8790`.
  - `POST /v1/search {q, n, fetch, max_chars, excerpt_chars, freshness, deadline_ms, cache}`:
    ranked results (`title, url, host, snippet, date, engines`), the engines that answered, and
    the top `fetch` pages. With `excerpt_chars` each page's text is the best-matching passages
    for `q`; without it, the start of the page (what the voice answer layer uses).
  - `POST /v1/fetch {urls, max_chars, query, outline, deadline_ms}`: up to 10 pages in parallel.
    `query` returns the best-matching passages, `outline` returns only the headings. Pages still
    loading at the deadline finish into a cache, so a follow-up fetch is usually instant.
  - `POST /v1/answer`: the notch's streamed answer (`answer.py`), built on the same search.
  - `GET /healthz`.
- `native.py`: everything that runs native code (trafilatura and lxml, PDFium). It runs in a
  pool of 2 worker processes (see Reliability).
- `textproc.py`: pure helpers: tracking-parameter stripping, canonical URLs, BM25 passage
  selection, outlines, short error labels. `test_textproc.py` tests them (`python3 test_textproc.py`).
- `mcp_client.py`: thin stdio MCP server for Claude Code and other agents, tools `web_search`
  and `read_pages`. Async httpx, so parallel calls run in parallel, with a 1.5 s reachability
  check and plain-text errors (see Client).
- `eval_queries.py`: the ten-query before/after check used for this design.
- `deploy/`: systemd units, the SearXNG settings (secret removed), `deploy.sh`.

Register the MCP client:

    claude mcp add --scope user hyperion-search -- uv run --quiet --script relay/mcp_client.py

## Search

Two sources run in parallel and are fused by rank (reciprocal rank fusion), with the slower
one given up to 2 s to trail the faster:

1. **Keenable**, called directly (`api.keenable.ai/v1/search/public`, keyless, no account). Fast
   (0.3 to 0.5 s warm, up to 5 s for a cold news query), built for agents, and the only source
   that filters by publish date. Called from the relay rather than through SearXNG because
   SearXNG suspends an engine after one slow reply.
2. **SearXNG** (`127.0.0.1:8855`, egress through Cloudflare WARP) across the engines chosen
   for the query, merged by SearXNG's own ranking (agreement between engines counts most).

Engines, from tests of each engine on 8 varied queries (news, technical, niche fact, product,
academic, natural language) on 2026-12-14:

| Engine | Used for | Result |
| --- | --- | --- |
| s1search (Google and Yahoo via System1) | general | answered every query, relevant, never failed |
| yandex | general, weight 0.7 | answered 32 of 32 through WARP and direct, relevant, noisier on news |
| luxxle | general, direct egress | relevant, but blocks the address after a few queries a minute; best effort |
| keenable | general (direct API) | best single engine; see above |
| wikipedia | always | answers only when the query is a page title; harmless otherwise |
| arxiv, semantic scholar | queries with paper, preprint, survey, citation, ... | relevant, 0.7 s |
| stackoverflow, github | queries that look like code (error, python, rust, E0502, ...) | relevant, 0.1 to 0.2 s |
| mdn | web platform queries (css, html, dom, ...) | relevant |
| bing news, yahoo news | only with `freshness` | the engines here that honour `time_range` |
| bing (SearXNG) | dropped | matches single words of natural-language queries ("how many people live in Texas" returned dictionary pages for "many") |
| yahoo | dropped | "Suspended: HTTP error" |
| brave, duckduckgo, google, qwant, mojeek, startpage | dropped | 429, CAPTCHA, access denied, blocked after 3 queries, proof-of-work CAPTCHA |

Bing's own results page, scraped directly, is the last resort: it runs only when the two
sources together return fewer than 3 results.

Results are cleaned before they leave the relay: tracking parameters removed (`utm_*`,
`msockid`, `fbclid`, `gclid`, `mc_*`, `ref_src`, and others), duplicates merged by canonical
URL, Keenable's own "card" pages dropped, bare homepages ranked after real pages for
multi-word queries, and at most two results per site. `freshness` (`day`, `week`, `month`,
`year`) sends Keenable a `published_after` date and restricts SearXNG to the news engines; if
fewer than 3 results survive, older pages are added and the reply says so.

Fetching is tiered: Stack Exchange question pages go through the official API (Stack
Overflow puts every non-browser client behind a Cloudflare JavaScript challenge); Wikipedia
articles through the extracts API; other pages try a plain client, then a Chrome TLS
fingerprint (curl_cffi, one session per request), then a worker relay on a6000-box's
residential IP (`RELAY_WORKER`), since some sites (deepwiki on Vercel) refuse datacenter IPs.
PDFs are extracted with pypdfium2 (first 40 pages, up to 25 MB). A failed page becomes a
short reason: `404`, `blocked 403`, `needs JavaScript`, `timeout`, `unsupported type ...`.

## Client tools

- `web_search(query, num_results=6, read_top=1, max_chars_per_page=1200, freshness=None)`:
  a header with the engines used, then numbered results as
  `1. Title · host · date`, the URL, and a snippet of at most 220 characters, then the best
  passages of the top page with `(N more chars; read_pages(url, query=...) for more)`.
- `read_pages(urls, query="", max_chars=4000, outline=False)`: with `query`, only the best
  matching passages; with `outline`, only the headings; dead pages are one short line each.

The client checks that the relay's port accepts a connection (1.5 s, result cached 30 s, or
10 s after a failure). If not, the tool result is
`hyperion unreachable: relay 100.104.232.110:8790 did not answer (is Tailscale running on this
machine? `tailscale up`). Use WebSearch/WebFetch for now.` The client never raises: relay
errors, timeouts and exceptions all come back as the result text. Two keep-alive connections
hedge each other on a lossy link.

## Reliability and logging

- Native code runs in a `ProcessPoolExecutor` of 2 spawned workers (recycled every 200 tasks).
  A crash inside libxml2 or PDFium kills a worker; the pool is rebuilt and the call retried
  once, so the server and other requests carry on (`native_restarts` in `/healthz`). A call
  stuck past 25 s gets the workers killed. The crash of 2026-12-14
  (`munmap_chunk(): invalid pointer`, SIGABRT during a search and fetch) was in this class.
- One JSON line per request goes to the journal (`journalctl -u hyperion-relay`): `ep`, `q`,
  `engines` that answered, `unresponsive` engines and why, `results`, `fallback`,
  `search_cached`, `pages_ok`, `pages_failed`, `page_errors`, `search_ms`, `ms`, `err`; plus
  `native_crash` and `native_timeout` events. No secrets are logged.

## Deployment (scotus-vps)

- `/opt/hyperion-relay/{searxng,relay}` with separate venvs; units `hyperion-searxng`
  (127.0.0.1:8855) and `hyperion-relay` (tailnet 100.104.232.110:8790), both inside
  `hyperion-relay.slice` (1.1 GB memory, 1.5 CPUs) so SCOTUS prod keeps its headroom. The
  extractor workers are inside the same cgroup; the whole slice sits near 330 MB.
- `deploy/deploy.sh` backs up, copies the code and SearXNG settings (keeping the server's own
  secret key), and restarts only `hyperion-relay` and, if its settings changed,
  `hyperion-searxng`. Nothing else on the box is touched.
- SearXNG egresses through the local Cloudflare WARP SOCKS proxy (127.0.0.1:40000); Luxxle
  goes out directly (`outgoing.networks.direct`).

## Evaluation (2026-12-14)

`eval_queries.py` runs ten queries through the client against the live relay. Before (Bing
scrape only, `read_top=3`, 6000 characters per page): no query had an on-topic result in the
top three (news homepages, dictionary pages for "many" and "designed", NBA pages for the
Hodgkin-Huxley query); median output 9.8k characters, median cold latency 0.78 s. After:
28 of 30 top-three results on topic; median output 3.5k characters (maximum 3.8k); median
cold latency 1.2 s, p90 2.2 s. Merging several engines costs about 0.4 s.
