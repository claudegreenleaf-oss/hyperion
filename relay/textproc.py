"""Pure text helpers for the relay: URL cleanup, query-aware passage selection, outlines and
short error labels. No native dependencies, so it imports anywhere and unit-tests fast."""

import math
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# ---------------------------------------------------------------------------- URLs

TRACKING_EXACT = frozenset("""
fbclid gclid dclid gbraid wbraid msclkid msockid yclid twclid ttclid li_fat_id igshid igsh
mc_cid mc_eid mkt_tok _hsenc _hsmi _ga _gl ref_src ref_url referrer spm scid sc_cid trk
cmpid ocid ncid icid ito cvid sr_share s_cid vero_id vero_conv oly_enc_id oly_anon_id _bhlid
soc_src soc_trk mbid guccounter guce_referrer guce_referrer_sig taid smid sref fromgat
""".split())
TRACKING_PREFIX = ("utm_", "mc_", "hsa_", "pk_", "mtm_", "matomo_", "__s", "ga_", "itm_")
# Pages that never help an agent: Keenable's own result "cards" and search-engine redirectors.
JUNK_HOSTS = frozenset({"cards.keenable.ai", "keenable.ai"})


def _tracking(name: str) -> bool:
    n = name.lower()
    return n in TRACKING_EXACT or n.startswith(TRACKING_PREFIX)


def clean_url(url: str) -> str:
    """Drop tracking parameters and the fragment; keep everything that selects content."""
    try:
        u = urlsplit(url.strip())
    except ValueError:
        return url
    if u.scheme not in ("http", "https"):
        return url
    q = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True) if not _tracking(k)]
    return urlunsplit((u.scheme, u.netloc, u.path, urlencode(q), ""))


def host_of(url: str) -> str:
    try:
        h = urlsplit(url).netloc.lower()
    except ValueError:
        return ""
    return h.removeprefix("www.")


def canon_key(url: str) -> str:
    """Identity for dedupe: scheme, www, fragment, trailing slash and parameter order ignored."""
    u = urlsplit(clean_url(url))
    q = sorted(parse_qsl(u.query, keep_blank_values=True))
    return f"{u.netloc.lower().removeprefix('www.')}{u.path.rstrip('/')}?{urlencode(q)}".rstrip("?")


def is_homepage(url: str) -> bool:
    u = urlsplit(url)
    return u.path in ("", "/") and not u.query


# ---------------------------------------------------------------------------- snippets

IMG = re.compile(r"!\[[^\]]*\]\([^)]*\)")
LEAD_AGE = re.compile(r"^(?:\d+ (?:minute|hour|day|week|month|year)s? ago|[A-Z][a-z]{2} \d{1,2}, \d{4})\s*\.\.\.\s*")


def clean_snippet(s: str) -> str:
    """Plain one-line text: markdown images and heading marks removed, 'Jul 6, 2026 ...' and
    '4 days ago ...' prefixes (search-engine date stamps) dropped."""
    s = IMG.sub("", s or "")
    s = re.sub(r"(?:^|\s)#{1,6}\s+", " ", s)
    s = " ".join(s.split())
    return LEAD_AGE.sub("", s)


# ---------------------------------------------------------------------------- freshness

FRESH_DAYS = {"day": 1, "week": 7, "month": 31, "year": 366}


def fresh_cutoff(freshness: str | None, now: datetime | None = None) -> datetime | None:
    d = FRESH_DAYS.get((freshness or "").lower())
    if not d:
        return None
    return (now or datetime.now(timezone.utc)) - timedelta(days=d)


def short_date(s) -> str:
    """'2026-12-09T16:57:37' or datetime -> '2026-12-09'; anything unparseable -> ''."""
    if not s:
        return ""
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s if isinstance(s, str) else str(s))
    return m.group(1) if m else ""


# ---------------------------------------------------------------------------- passages

STOP = frozenset("""
a an the of and or to in on for with is are was were be been being it its this that these those as at by
from how what when where who whom which why do does did can could should would will not no into than then
there their they you your i we our about over under up out if so but also have has had i'm
""".split())
TOKEN = re.compile(r"[a-z0-9]+")


def _stem(w: str) -> str:
    if len(w) > 5 and w.endswith("ing"):
        return w[:-3]
    if len(w) > 4 and w.endswith("ed"):
        return w[:-2]
    if len(w) > 4 and w.endswith("es"):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def terms(text: str) -> list[str]:
    return [_stem(w) for w in TOKEN.findall(text.lower()) if w not in STOP]


HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")
WIKI_HEADING = re.compile(r"^(={2,6})\s*(.+?)\s*\1$")
NUMBERED = re.compile(r"^(?:(?:\d+\.)+\d*|[IVX]+\.|\d+)\s+[A-Z][^.!?]{2,80}$")
CAPS = re.compile(r"^[A-Z][A-Z \-&]{3,40}$")


def _heading(line: str) -> tuple[int, str] | None:
    m = HEADING.match(line)
    if m:
        return len(m.group(1)), m.group(2)
    m = WIKI_HEADING.match(line)
    if m:
        return len(m.group(1)), m.group(2)
    return None


def headings(text: str, limit: int = 80) -> list[str]:
    """Outline lines ('# Title', '## Section') from markdown, wiki-style or plain-text (PDF) headings.
    A markdown heading must stand alone between blank lines, which keeps '# comment' lines inside
    code samples out."""
    lines = text.split("\n")
    out = []
    for i, raw in enumerate(lines):
        line = raw.strip()
        if not line or len(line) > 160:
            continue
        h = _heading(line)
        if not h:
            continue
        if line.startswith("#"):
            before = lines[i - 1].strip() if i else ""
            after = lines[i + 1].strip() if i + 1 < len(lines) else ""
            if before or after:
                continue
        out.append(("#" * h[0]) + " " + h[1][:100])
        if len(out) >= limit:
            break
    if not out:
        # Plain text (PDFs): numbered or all-caps section lines.
        for line in lines:
            line = line.strip()
            if (4 <= len(line) <= 90 and (NUMBERED.match(line) or CAPS.match(line))
                    and not line.endswith((";", ",")) and "=" not in line):
                out.append("# " + line)
            if len(out) >= limit:
                break
    return out


def passages(text: str, target: int = 350, hard: int = 600) -> list[str]:
    """Split text into passages of roughly `target` characters. A heading starts a new passage
    and stays with the text under it; very long lines split at sentence ends."""
    lines = []
    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            continue
        while len(line) > hard:
            cut = max(line.rfind(". ", 0, hard), line.rfind("; ", 0, hard))
            if cut < target // 2:
                cut = line.rfind(" ", 0, hard)
            if cut <= 0:
                cut = hard
            lines.append(line[: cut + 1].strip())
            line = line[cut + 1:].strip()
        if line:
            lines.append(line)
    # A heading followed by another heading or by nothing ("== References ==") says nothing.
    lines = [ln for i, ln in enumerate(lines)
             if not (_heading(ln) and (i + 1 == len(lines) or _heading(lines[i + 1])))]
    out, cur = [], ""
    for line in lines:
        is_head = _heading(line) is not None
        if cur and (len(cur) + len(line) + 1 > target or (is_head and len(cur) > 120)):
            out.append(cur)
            cur = ""
        cur = f"{cur}\n{line}" if cur else line
    if cur:
        out.append(cur)
    return out


def _quality(p: str) -> float:
    """Table cells, calendars and link lists match query words but answer nothing: short lines and
    mostly digits score low."""
    lines = p.split("\n")
    q = 1.0
    if len(lines) > 4 and len(p) / len(lines) < 28:
        q *= 0.35
    if sum(c.isdigit() for c in p) > 0.3 * len(p):
        q *= 0.5
    return q


def bm25_rank(query: str, docs: list[str], k1: float = 1.2, b: float = 0.75) -> list[float]:
    """BM25 over the passages, with a bonus for passages that contain more of the distinct query
    terms and for adjacent query-term pairs; a tiny preference for earlier passages breaks ties."""
    q = list(dict.fromkeys(terms(query)))
    toks = [terms(d) for d in docs]
    n = len(docs)
    if not q or not n:
        return [0.0] * n
    avg = (sum(len(t) for t in toks) / n) or 1.0
    df = {w: sum(1 for t in toks if w in t) for w in q}
    qpairs = {(a, c) for a, c in zip(terms(query), terms(query)[1:])}
    scores = []
    for i, t in enumerate(toks):
        if not t:
            scores.append(0.0)
            continue
        tf: dict[str, int] = {}
        for w in t:
            tf[w] = tf.get(w, 0) + 1
        s, hit = 0.0, 0
        for w in q:
            f = tf.get(w, 0)
            if not f:
                continue
            hit += 1
            idf = math.log(1 + (n - df[w] + 0.5) / (df[w] + 0.5))
            s += idf * f * (k1 + 1) / (f + k1 * (1 - b + b * len(t) / avg))
        if s:
            s *= _quality(docs[i])
            s *= 1 + 0.5 * hit / len(q)
            s *= 1 + 0.25 * sum(1 for p in zip(t, t[1:]) if p in qpairs)
            s += 0.02 / (1 + i)
        scores.append(s)
    return scores


def best_passages(text: str, query: str | None, budget: int) -> tuple[str, int]:
    """Return (excerpt, chars_not_shown). With a query: the highest-scoring passages in document
    order, '[...]' between gaps, up to `budget` characters. Without one, or when nothing matches:
    the start of the text."""
    total = len(text)
    if total <= budget:
        return text.strip(), 0
    if not query or not terms(query):
        return _head(text, budget), max(0, total - budget)
    ps = passages(text[:400000])
    scores = bm25_rank(query, ps)
    if not any(s > 0.05 for s in scores):
        return _head(text, budget), max(0, total - budget)
    order = sorted(range(len(ps)), key=lambda i: -scores[i])
    chosen, used = [], 0
    for i in order:
        if scores[i] <= 0.05 and chosen:
            break
        cost = len(ps[i]) + 1
        if used + cost > budget:
            if not chosen:
                # One passage bigger than the whole budget: keep the lines of it that match best.
                return _window(ps[i], query, budget), max(0, total - budget)
            continue
        chosen.append(i)
        used += cost
        if used >= budget - 40:
            break
    chosen.sort()
    parts, prev = [], None
    for i in chosen:
        if prev is not None and i != prev + 1:
            parts.append("[...]")
        parts.append(ps[i])
        prev = i
    out = "\n".join(parts)
    if len(out) > budget:
        out = out[:budget].rsplit(" ", 1)[0] + "..."
    return out, max(0, total - len(out))


def _window(passage: str, query: str, budget: int) -> str:
    qs = set(terms(query))
    lines = passage.split("\n")
    hits = [len(qs & set(terms(ln))) for ln in lines]
    best, best_at = -1, 0
    for i in range(len(lines)):
        size, h, j = 0, 0, i
        while j < len(lines) and size + len(lines[j]) + 1 <= budget:
            size += len(lines[j]) + 1
            h += hits[j]
            j += 1
        if h > best:
            best, best_at = h, i
    out = "\n".join(lines[best_at:best_at + 1] if len(lines[best_at]) > budget else lines[best_at:])
    return out[:budget].rsplit(" ", 1)[0] + ("..." if len(out) > budget else "")


def _head(text: str, budget: int) -> str:
    t = text[:budget]
    if len(text) > budget:
        cut = max(t.rfind(". "), t.rfind("\n"))
        if cut > budget * 0.6:
            t = t[: cut + 1]
    return t.strip()


# ---------------------------------------------------------------------------- errors

def short_status(status: int) -> str:
    if status in (404, 410):
        return str(status)
    if status in (401, 402, 403, 406, 429, 451, 999):
        return f"blocked {status}"
    if status >= 500:
        return f"server error {status}"
    return f"http {status}"


def short_exception(e: BaseException) -> str:
    name = type(e).__name__
    low = name.lower()
    if "timeout" in low:
        return "timeout"
    if "connect" in low or "ssl" in low or "dns" in low:
        return "connection failed"
    if "pdfium" in low:
        return "unreadable PDF"
    return f"{name}: {e}"[:120]
