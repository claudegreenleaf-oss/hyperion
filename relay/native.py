"""Work that runs native code (libxml2 via lxml and trafilatura, PDFium). The relay runs these
in a small pool of worker processes, so a crash inside a C library kills a worker, not the
server. Each worker handles one call at a time, which also makes PDFium's thread-safety
problem moot. Keep this module free of anything the server needs to import itself."""

import re

import lxml.html
import pypdfium2 as pdfium
import trafilatura

TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


def warm() -> None:
    """Worker initializer: pay the import and first-parse cost before the first request."""
    trafilatura.extract("<html><body><article><p>warm up text for the extractor to chew on, "
                        "long enough to pass its size checks.</p></article></body></html>")


def extract_html(html: str, url: str) -> tuple[str, str]:
    # fast=True skips trafilatura's fallback extractors: identical text on the pages measured,
    # 1.3 to 3x faster. The title comes from <title> rather than a second full metadata parse.
    text = trafilatura.extract(
        html, url=url, output_format="markdown", include_comments=False, include_tables=True,
        include_images=False, include_links=False, deduplicate=True, fast=True,
    ) or ""
    m = TITLE.search(html, 0, 200000)
    title = lxml.html.fromstring(m.group(1)).text_content().strip() if m and m.group(1).strip() else ""
    return text, title


def pdf_text(data: bytes, max_pages: int = 40) -> str:
    doc = pdfium.PdfDocument(data)
    try:
        parts = []
        for i in range(min(len(doc), max_pages)):
            parts.append(doc[i].get_textpage().get_text_range())
        return "\n\n".join(parts)
    finally:
        doc.close()


def _se_html_to_text(html: str) -> str:
    # Stack Exchange bodies are HTML fragments; keep code blocks fenced.
    root = lxml.html.fromstring(f"<div>{html}</div>")
    for pre in root.iter("pre"):
        pre.text = "\n```\n" + pre.text_content().strip("\n") + "\n```\n"
        for child in list(pre):
            pre.remove(child)
    return re.sub(r"\n{3,}", "\n\n", root.text_content()).strip()


def se_render(question: dict, answers: list[dict]) -> tuple[str, str]:
    title = lxml.html.fromstring(question["title"]).text_content()
    parts = [f"# {title}", f"(score {question.get('score', 0)})", _se_html_to_text(question.get("body", ""))]
    for a in answers:
        mark = "accepted answer" if a.get("is_accepted") else "answer"
        parts.append(f"## {mark}, score {a.get('score', 0)}\n\n" + _se_html_to_text(a.get("body", "")))
    return title, "\n\n".join(parts)


def parse_bing(html: str, limit: int) -> list[tuple[str, str, str]]:
    """Bing result page -> [(href, title, snippet)]; hrefs are still Bing's click redirects."""
    doc = lxml.html.fromstring(html)
    out = []
    for li in doc.xpath('//li[contains(@class,"b_algo")]'):
        a = li.xpath(".//h2/a")
        if not a:
            continue
        snip = li.xpath('.//p | .//div[contains(@class,"b_caption")]')
        out.append((a[0].get("href", ""), a[0].text_content().strip(),
                    (snip[0].text_content().strip() if snip else "")[:300]))
        if len(out) >= limit * 2:
            break
    return out

