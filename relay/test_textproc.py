"""Unit tests for the pure helpers: python3 test_textproc.py (no dependencies, no network)."""

import textproc as tp


def test_clean_url():
    assert tp.clean_url("https://www.foxnews.com/?msockid=1253") == "https://www.foxnews.com/"
    assert tp.clean_url("https://x.com/a?utm_source=x&id=5&fbclid=z&ref_src=t#f") == "https://x.com/a?id=5"
    assert tp.clean_url("https://e.com/p?mc_cid=1&mc_eid=2&q=a+b") == "https://e.com/p?q=a+b"


def test_canon_key():
    assert tp.canon_key("https://www.Example.com/a/b/?b=2&a=1&utm_medium=x") == tp.canon_key("http://example.com/a/b?a=1&b=2")
    assert tp.canon_key("https://e.com/a") != tp.canon_key("https://e.com/b")


def test_snippet():
    assert tp.clean_snippet("4 days ago ... The Committee decided") == "The Committee decided"
    assert tp.clean_snippet("# Title ![](http://i/x.gif) ## Sub text") == "Title Sub text"


def test_best_passages_finds_the_needle():
    filler = [f"Paragraph {i} is about gardening and has nothing to do with the question at all." for i in range(80)]
    needle = "Exclusion rules take a URL pattern and the passKeys to let through on matching pages."
    text = "\n\n".join(filler[:40] + [needle] + filler[40:])
    out, more = tp.best_passages(text, "exclusion rules passKeys", 300)
    assert "passKeys" in out and more > 0 and len(out) <= 320
    head, _ = tp.best_passages(text, None, 300)
    assert head.startswith("Paragraph 0") and "passKeys" not in head


def test_short_text_is_returned_whole():
    assert tp.best_passages("tiny page", "anything", 1000) == ("tiny page", 0)


def test_headings():
    assert tp.headings("# T\n\nx\n\n## A\n\ny\n\n### B\n") == ["# T", "## A", "### B"]
    assert tp.headings("# T\n\ncode:\n# a comment\n# another\nx = 1\n") == ["# T"]
    assert tp.headings("Intro\n== History ==\ntext\n== References ==\n") == ["## History", "## References"]
    assert tp.headings("abc\n1. Introduction\nxx\n2.1 Methods and data\nABSTRACT\n") == [
        "# 1. Introduction", "# 2.1 Methods and data", "# ABSTRACT"]


def test_empty_headings_dropped_from_passages():
    assert tp.passages("text\n== References ==\n== Links ==\nreal\n") == ["text\n== Links ==\nreal"]


def test_errors():
    assert tp.short_status(404) == "404" and tp.short_status(403) == "blocked 403"
    assert tp.short_status(999) == "blocked 999" and tp.short_status(502) == "server error 502"


def test_freshness():
    assert tp.fresh_cutoff("week") is not None and tp.fresh_cutoff("") is None and tp.fresh_cutoff("fortnight") is None


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
