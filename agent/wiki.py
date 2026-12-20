"""Read the Japanese Factorio wiki (wikiwiki.jp/factorio) as plain text.

    bin/wiki read PAGE|URL [--section WORD] [--fresh]   page text (headings, lists, tables as rows)
    bin/wiki toc PAGE|URL                              the page's headings
    bin/wiki links PAGE|URL                            other wiki pages it links to
    bin/wiki search WORD                               lines with WORD in the pages read so far
    bin/wiki cached                                    pages in the cache

PAGE is the page name as the wiki writes it ("敵", "電力/蒸気"); a full URL works too.
Pages are cached in runtime/wiki/ for CACHE_DAYS, so a page is fetched at most once a week
and never more than one request every MIN_GAP seconds. Only the page body is kept: no ads,
scripts, menus or comments. The cache stays out of git (runtime/ is ignored).
Standard library only.
"""
import html
import json
import pathlib
import re
import sys
import time
import urllib.parse
import urllib.request
from html.parser import HTMLParser

BASE = "https://wikiwiki.jp/factorio/"
ROOT = pathlib.Path(__file__).resolve().parent.parent
CACHE = ROOT / "runtime" / "wiki"
CACHE_DAYS = 7
MIN_GAP = 3.0
AGENT = "Mozilla/5.0 (compatible; factorio-wiki-reader/1.0)"

SKIP_TAGS = {"script", "style", "noscript", "iframe", "form", "button", "svg", "select", "textarea"}
VOID = {"img", "br", "hr", "input", "meta", "link", "col", "source", "wbr"}
BLOCK = {"p", "div", "br", "li", "tr", "table", "ul", "ol", "dl", "dt", "dd", "pre", "blockquote",
         "h1", "h2", "h3", "h4", "h5", "h6", "hr"}
# Boxes inside #body that are not the article.
SKIP_IDS = re.compile(r"ad|gpt|lastmodified|comment|footer|toolbox|menu", re.I)
SKIP_CLASSES = re.compile(r"search-words|advert|ad-container|anchor_super|jumpmenu|edit|pcomment|comment|toc-close", re.I)


def page_name(arg):
    """'敵', '/factorio/敵' or a URL -> '敵'."""
    if arg.startswith("http"):
        arg = urllib.parse.urlparse(arg).path
    arg = urllib.parse.unquote(arg).split("#")[0].split("?")[0].strip("/")
    if arg.startswith("factorio/"):
        arg = arg[len("factorio/"):]
    return arg.split("#")[0] or "FrontPage"


def url_of(name):
    return BASE + urllib.parse.quote(name)


def cache_file(name):
    safe = urllib.parse.quote(name, safe="")
    return CACHE / (safe[:180] + ".json")


class Body(HTMLParser):
    """Collects the text of <div id="body">, keeping structure as Markdown-ish lines."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth = 0          # div depth inside #body (0 = outside)
        self.skip = []          # stack of tags whose content is dropped
        self.out = []
        self.line = []
        self.links = []
        self.cell = None
        self.row = None
        self.list_depth = 0
        self.pre = False
        self.heading = None

    # --- helpers
    def flush(self):
        text = "".join(self.line)
        if not self.pre:
            indent = re.match(r" *", text).group()   # list nesting from put()
            text = indent + re.sub(r"\s+", " ", text).strip()
        if text.strip():
            self.out.append(text)
        self.line = []

    def put(self, text):
        if self.cell is not None:
            self.cell.append(text)
        else:
            self.line.append(text)

    # --- parser events
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if self.depth == 0:
            if tag == "div" and a.get("id") == "body":
                self.depth = 1
            return
        if tag == "div":
            self.depth += 1
        if self.skip:
            if tag == self.skip[-1][0]:
                self.skip[-1][1] += 1
            return
        if (tag in SKIP_TAGS or SKIP_IDS.search(a.get("id") or "")
                or SKIP_CLASSES.search(a.get("class") or "")):
            if tag not in VOID:
                self.skip.append([tag, 1])
            return
        if tag in BLOCK and self.cell is None:
            self.flush()
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self.heading = tag
            self.put("#" * int(tag[1]) + " ")
        elif tag in ("ul", "ol"):
            self.list_depth += 1
        elif tag == "li":
            self.put("  " * (self.list_depth - 1) + "- ")
        elif tag == "tr":
            self.row = []
        elif tag in ("td", "th"):
            self.cell = []
        elif tag == "pre":
            self.pre = True
        elif tag == "img" and a.get("alt") and self.cell is not None:
            self.put(a["alt"])
        elif tag == "a":
            href = a.get("href") or ""
            if href.startswith("/factorio/") and "::cmd" not in href:
                name = page_name(href)
                if name not in self.links:
                    self.links.append(name)
        elif tag == "br":
            self.put(" / " if self.cell is not None else "")

    def handle_endtag(self, tag):
        if self.depth == 0:
            return
        if tag == "div":
            self.depth -= 1
        if self.skip:
            if tag == self.skip[-1][0]:
                self.skip[-1][1] -= 1
                if not self.skip[-1][1]:
                    self.skip.pop()
            return
        if tag in ("td", "th") and self.cell is not None:
            text = re.sub(r"\s+", " ", "".join(self.cell)).strip()
            if self.row is not None:
                self.row.append(text)
            self.cell = None
        elif tag == "tr" and self.row is not None:
            if any(self.row):
                self.out.append("| " + " | ".join(self.row) + " |")
            self.row = None
        elif tag in ("ul", "ol"):
            self.list_depth = max(0, self.list_depth - 1)
        elif tag == "pre":
            self.flush()
            self.pre = False
        if tag in BLOCK and self.cell is None:
            self.flush()
        if tag == self.heading:
            self.heading = None
        if tag == "div" and self.depth == 0:
            self.flush()

    def handle_data(self, data):
        if self.depth and not self.skip:
            self.put(data)


def extract(page_html):
    """HTML of a wiki page -> {"title", "modified", "text": [lines], "links": [names]}."""
    title = re.search(r'<h1 class="title">(.*?)</h1>', page_html, re.S)
    modified = re.search(r"Last-modified:\s*([^<]+?)\s*<", page_html)
    p = Body()
    p.feed(page_html)
    p.flush()
    lines = [l for l in p.out if not l.startswith("# ") or l[2:].strip()]
    if lines and title and lines[0].lstrip("# ").strip() == html.unescape(title.group(1)).strip():
        lines = lines[1:]
    # wikiwiki puts a '†' anchor after each heading; drop it.
    lines = [re.sub(r"\s*†\s*$", "", l) for l in lines]
    return {"title": html.unescape(re.sub("<[^>]+>", "", title.group(1))).strip() if title else "",
            "modified": modified.group(1).strip() if modified else "",
            "text": lines, "links": p.links}


_last = [0.0]


def fetch(name, fresh=False):
    """The extracted page, from the cache when it is younger than CACHE_DAYS."""
    f = cache_file(name)
    if f.exists() and not fresh:
        data = json.loads(f.read_text())
        if time.time() - data.get("fetched", 0) < CACHE_DAYS * 86400:
            return data
    wait = MIN_GAP - (time.time() - _last[0])
    if wait > 0:
        time.sleep(wait)
    req = urllib.request.Request(url_of(name), headers={"User-Agent": AGENT, "Accept-Language": "ja"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read().decode("utf-8", "replace")
    _last[0] = time.time()
    data = extract(raw)
    data.update(name=name, url=url_of(name), fetched=time.time())
    CACHE.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(data, ensure_ascii=False, indent=0))
    return data


def section(lines, word):
    """The lines from the first heading containing word down to the next heading of its level."""
    out, level = [], None
    for l in lines:
        m = re.match(r"(#+) ", l)
        if level is None:
            if m and word in l:
                level = len(m.group(1))
                out.append(l)
        elif m and len(m.group(1)) <= level:
            break
        else:
            out.append(l)
    return out


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    flags = [a for a in args if a.startswith("--")]
    args = [a for a in args if not a.startswith("--")]
    sec = None
    for i, a in enumerate(list(sys.argv[1:] if argv is None else argv)):
        if a == "--section":
            sec = (sys.argv[1:] if argv is None else argv)[i + 1]
            args.remove(sec)
    if not args or args[0] not in ("read", "toc", "links", "search", "cached"):
        sys.exit(__doc__)
    cmd = args[0]
    if cmd == "cached":
        for f in sorted(CACHE.glob("*.json")):
            d = json.loads(f.read_text())
            print(f"{d['name']:30s} {len(d['text']):5d} lines  {d.get('modified', '')}")
        return
    if cmd == "search":
        word = " ".join(args[1:])
        for f in sorted(CACHE.glob("*.json")):
            d = json.loads(f.read_text())
            head = ""
            for l in d["text"]:
                if l.startswith("#"):
                    head = l.lstrip("# ")
                if word.lower() in l.lower():
                    print(f"{d['name']} > {head}: {l[:200]}")
        return
    name = page_name(" ".join(args[1:]) if len(args) > 1 else "FrontPage")
    d = fetch(name, fresh="--fresh" in flags)
    if cmd == "toc":
        for l in d["text"]:
            if l.startswith("#"):
                print(l)
    elif cmd == "links":
        print("\n".join(d["links"]))
    else:
        lines = section(d["text"], sec) if sec else d["text"]
        print(f"{d['title']}  ({d['url']}, Last-modified {d['modified']})\n")
        print("\n".join(lines))


if __name__ == "__main__":
    main()
