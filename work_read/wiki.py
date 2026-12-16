"""Wikipedia articles as paragraphs with links, for work-read.

An article is fetched with the MediaWiki API (`action=parse`), its HTML reduced to the
text of its ``<p>`` paragraphs (tables, figures, footnote marks and the like are left
out), and each paragraph kept as ``(text, spans, section)`` where a span is
``(start, end, title)`` for a link to another article and `section` names the heading it
sits under. Parsed articles are cached on disk.
"""
import json
import os
import time
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

CACHE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "work-read" / "wiki"
CACHE_SECONDS = 7 * 24 * 3600
USER_AGENT = "work-read/0.1 (personal reading overlay; python-urllib)"
TIMEOUT = 10
MIN_PARAGRAPH = 40  # characters

# text inside these elements, or inside anything with one of these classes, is dropped
SKIP_TAGS = {"style", "script", "table", "figure", "math", "annotation", "ol", "ul", "dl"}
SKIP_CLASSES = {"reference", "mw-editsection", "noprint", "mwe-math-element", "hatnote",
                "navbox", "infobox", "sidebar", "thumb", "reflist", "metadata", "toc"}
VOID_TAGS = {"br", "img", "hr", "wbr", "meta", "link", "input", "area", "col", "source"}
NAMESPACES = {"file", "image", "category", "help", "special", "template", "wikipedia", "portal",
              "talk", "user", "draft", "mediawiki", "module", "media", "wp", "project"}


def link_target(href):
    """The article an `href` points at, or None for anything that isn't an article
    (files, categories, external and red links, bare anchors)."""
    if href.startswith("./"):
        href = "/wiki/" + href[2:]
    if not href.startswith("/wiki/"):
        return None
    title = urllib.parse.unquote(href[len("/wiki/"):].split("#")[0]).replace("_", " ").strip()
    if not title:
        return None
    if ":" in title and title.split(":")[0].lower() in NAMESPACES:
        return None
    return title


def build(segments):
    """[(text, target-or-None)] -> (text, spans): whitespace collapsed to single spaces,
    nothing at either end, and the link spans following the text through all that."""
    out, spans = [], []
    for text, target in segments:
        first = last = None
        for ch in text:
            if ch.isspace():
                if out and out[-1] != " ":
                    out.append(" ")
            else:
                out.append(ch)
                first = len(out) - 1 if first is None else first
                last = len(out)
        if target and first is not None:
            spans.append((first, last, target))
    while out and out[-1] == " ":
        out.pop()
    size = len(out)
    return "".join(out), tuple((a, min(b, size), t) for a, b, t in spans if a < size)


class ArticleParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.paragraphs = []   # [(text, spans)]
        self.stack = []        # open elements: (tag, was it skipped)
        self.skipping = 0
        self.segments = None   # [(text, target)] while inside a kept <p>
        self.target = None     # the link we are inside
        self.heading = None    # text pieces while inside an <h2> or <h3>
        self.h2 = self.h3 = ""  # the headings we are under

    def section(self):
        """The section the next paragraph is in: "Introduction" before the first heading,
        else the heading, with its parent in front for a sub-heading."""
        if not self.h2:
            return "Introduction"
        return f"{self.h2} › {self.h3}" if self.h3 else self.h2

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "br":
            if self.segments is not None and not self.skipping:
                self.segments.append((" ", None))
            return
        if tag in VOID_TAGS:
            return
        classes = set((attrs.get("class") or "").split())
        skipped = tag in SKIP_TAGS or bool(classes & SKIP_CLASSES)
        self.stack.append((tag, skipped))
        if skipped:
            self.skipping += 1
        elif tag == "p":
            self.segments = []
        elif tag in ("h2", "h3"):
            self.heading = []
        elif tag == "a" and self.segments is not None:
            self.target = link_target(attrs.get("href") or "")

    def handle_endtag(self, tag):
        if tag in VOID_TAGS or tag not in [t for t, _ in self.stack]:
            return
        while self.stack:  # close everything up to the matching element
            open_tag, skipped = self.stack.pop()
            if skipped:
                self.skipping -= 1
            if open_tag == "a":
                self.target = None
            if open_tag in ("h2", "h3") and not skipped and self.heading is not None:
                name = " ".join("".join(self.heading).split())
                if open_tag == "h2":
                    self.h2, self.h3 = name, ""
                else:
                    self.h3 = name
                self.heading = None
            if open_tag == "p" and not skipped and self.segments is not None:
                text, spans = build(self.segments)
                if len(text) >= MIN_PARAGRAPH:
                    self.paragraphs.append((text, spans, self.section()))
                self.segments = None
            if open_tag == tag:
                break

    def handle_data(self, data):
        if self.skipping:
            return
        if self.segments is not None:
            self.segments.append((data, self.target))
        elif self.heading is not None:
            self.heading.append(data)


def parse_article(html):
    parser = ArticleParser()
    parser.feed(html)
    parser.close()
    return parser.paragraphs


def api(lang, **params):
    query = urllib.parse.urlencode({**params, "format": "json", "formatversion": "2"})
    request = urllib.request.Request(f"https://{lang}.wikipedia.org/w/api.php?{query}",
                                     headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return json.load(response)


def fetch_article(title, lang="en"):
    """(canonical title, [(text, spans, section)]) for an article; ValueError if there isn't
    one, OSError if the network fails."""
    path = CACHE / f"{lang}-v2-{urllib.parse.quote(title.lower(), safe='')}.json"
    try:
        if time.time() - path.stat().st_mtime < CACHE_SECONDS:
            data = json.loads(path.read_text())
            return data["title"], [(t, tuple(map(tuple, s)), sec)
                                   for t, s, sec in data["paragraphs"]]
    except (OSError, ValueError, KeyError):
        pass
    data = api(lang, action="parse", page=title, prop="text", redirects="1",
               disableeditsection="1", disabletoc="1")
    if "error" in data:
        raise ValueError(data["error"].get("info") or "no such article")
    canonical = data["parse"]["title"]
    paragraphs = parse_article(data["parse"]["text"])
    if not paragraphs:
        raise ValueError("no paragraphs in this article")
    try:
        CACHE.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"title": canonical, "paragraphs": paragraphs}))
    except OSError:
        pass  # the cache is only a convenience
    return canonical, paragraphs


def search_title(query, lang="en"):
    """The title of the article that best matches `query`, or None if nothing does."""
    data = api(lang, action="query", list="search", srsearch=query, srnamespace="0",
               srlimit="1", srprop="")
    hits = data["query"]["search"]
    return hits[0]["title"] if hits else None


def random_title(lang="en"):
    data = api(lang, action="query", list="random", rnnamespace="0", rnlimit="1")
    return data["query"]["random"][0]["title"]
