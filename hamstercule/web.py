"""Searching the web and reading pages, for agents whose own program has no tool for it.

Most agent programs search and fetch on their own (Claude Code, Codex with `web_search="live"`, Antigravity,
Cursor, Droid, Kimi, Amp). Some do not (pi; Qwen Code and Hermes without a search key). `ham search` and
`ham fetch` give every agent the same two things through its shell.

Search needs an engine that answers programs. A keyless page such as DuckDuckGo's often answers a script with a
bot challenge instead, so a member with a key sets one (Brave, Tavily, Exa) or names a SearXNG server they run.
Whatever answers, a challenge, a login wall or an empty page is reported as an error, never as a result."""
from __future__ import annotations

import codecs
import datetime
import html
import http.client
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from html.parser import HTMLParser

from .ws import HamError

UA = "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0"
TIMEOUT = 25
MAX_BYTES = 15 * 1024 * 1024
BLOCKED = ("verify you are human", "are you a robot", "just a moment...", "checking your browser",
           "attention required! | cloudflare", "access denied", "log in to continue", "sign in to continue",
           "enable javascript and cookies to continue", "unusual traffic", "anomaly-modal")


class Private(OSError):
    """An address on this machine or a private network: `ham fetch` does not go there."""


_BLOCKED_NETS = (
    ipaddress.ip_network("64:ff9b::/96"),      # NAT64 well-known prefix (RFC 6052)
    ipaddress.ip_network("64:ff9b:1::/48"),    # NAT64 local-use prefix (RFC 8215)
    ipaddress.ip_network("::ffff:0:0:0/96"),   # IPv4-translated addresses (RFC 2765)
)


def allowed(ip) -> bool:
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if ip.version == 6 and any(ip in net for net in _BLOCKED_NETS):
        return False
    return ip.is_global and not ip.is_multicast


def public(host) -> None:
    """Raise Private unless every address `host` has is on the public internet. Loopback, link-local (cloud
    metadata at 169.254.169.254), private ranges and the tailnet's 100.64.0.0/10 are all refused: an agent asked to
    read a page must not be able to read the hub, the machine's own services or a cloud's credentials instead."""
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise OSError(f"cannot resolve {host}: {e}") from None
    for *_, addr in infos:
        ip = ipaddress.ip_address(addr[0].split("%")[0])
        if not allowed(ip):
            raise Private(f"{host if host == str(ip) else f'{host} ({ip})'} is an address on this machine or a private "
                          "network: `ham fetch` reads only the public web (fetch it yourself if it is meant for you)")


def _guarded_connection(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None, **kw):
    """socket.create_connection, to a public address only, and to the very address that was checked: a name that
    resolves to a public address for the check and a private one a moment later gets nowhere."""
    host, port = address
    public(host)
    err = None
    for *_, addr in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        if allowed(ipaddress.ip_address(addr[0].split("%")[0])):
            try:
                return socket.create_connection((addr[0], port), timeout, source_address)
            except OSError as e:
                err = e
    if err is not None:
        raise err
    raise Private(f"{host} has no public address")


class _GuardedHTTP(http.client.HTTPConnection):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._create_connection = _guarded_connection


class _GuardedHTTPS(http.client.HTTPSConnection):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._create_connection = _guarded_connection


class _HTTP(urllib.request.HTTPHandler):
    def http_open(self, req):           # through a proxy, the proxy is connected to: the page is checked before
        return self.do_open(http.client.HTTPConnection if req.has_proxy() else _GuardedHTTP, req)


class _HTTPS(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(http.client.HTTPSConnection if getattr(req, "_tunnel_host", None) else _GuardedHTTPS,
                            req, context=self._context)


class _Redirect(urllib.request.HTTPRedirectHandler):
    """Redirects to http(s) only (urllib also follows ftp://), each one checked like the first address."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        u = urllib.parse.urlsplit(newurl)
        if u.scheme.lower() not in ("http", "https"):
            raise urllib.error.URLError(f"it redirects to {u.scheme or 'a'}:// address, and only http(s) is read")
        if u.hostname:
            public(u.hostname)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_GUARDED = urllib.request.build_opener(_HTTP, _HTTPS, _Redirect).open


def _get(url, headers=None, data=None, method=None, guard=False) -> tuple[int, str, bytes]:
    """One request: (status, content type, body). `guard`: an address an agent chose, which must be on the
    public internet (see public()); search engines' own addresses need no guard, and a SearXNG server the member
    runs on their own machine must not be refused."""
    req = urllib.request.Request(url, data=data, method=method, headers={"User-Agent": UA, **(headers or {})})
    try:
        if guard:
            host = urllib.parse.urlsplit(url).hostname or ""
            public(host)                # also through a proxy, which would otherwise resolve it for us
        with (_GUARDED if guard else urllib.request.urlopen)(req, timeout=TIMEOUT) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read(MAX_BYTES)
    except urllib.error.HTTPError as e:
        with e:
            return e.code, e.headers.get("Content-Type", ""), e.read(200_000)
    except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
        if isinstance(getattr(e, "reason", e), Private):
            raise HamError(str(getattr(e, "reason", e))) from None
        raise HamError(f"could not reach {urllib.parse.urlsplit(url).netloc}: {getattr(e, 'reason', e)}")


def blocked(text) -> bool:
    low = text[:4000].lower()
    return any(m in low for m in BLOCKED)


# --------------------------------------------------------------------------- search

def engine(environ=os.environ) -> str:
    """Which engine `ham search` uses here, from the keys this member has set."""
    for name, key in (("brave", "BRAVE_API_KEY"), ("tavily", "TAVILY_API_KEY"), ("exa", "EXA_API_KEY"),
                      ("searxng", "SEARXNG_URL")):
        if environ.get(key, "").strip():
            return name
    return "duckduckgo"


def search(query, n=10, environ=os.environ, get=_get) -> dict:
    """{engine, results: [{title, url, snippet}]}. Raises HamError with the fix when nothing usable came back."""
    which, q = engine(environ), str(query).strip()
    if not q:
        raise HamError("usage: ham search WORDS")
    n = max(1, int(n))
    if which == "brave":
        status, _, body = get("https://api.search.brave.com/res/v1/web/search?" + urllib.parse.urlencode({"q": q, "count": min(n, 20)}),
                              {"Accept": "application/json", "X-Subscription-Token": environ["BRAVE_API_KEY"].strip()})
        d = _json(status, body, "Brave")
        rows = [{"title": r.get("title"), "url": r.get("url"), "snippet": r.get("description")}
                for r in (d.get("web") or {}).get("results", [])]
    elif which == "tavily":
        status, _, body = get("https://api.tavily.com/search", {"Content-Type": "application/json",
                              "Authorization": "Bearer " + environ["TAVILY_API_KEY"].strip()},
                              json.dumps({"query": q, "max_results": min(n, 20)}).encode(), "POST")
        rows = [{"title": r.get("title"), "url": r.get("url"), "snippet": r.get("content")}
                for r in _json(status, body, "Tavily").get("results", [])]
    elif which == "exa":
        status, _, body = get("https://api.exa.ai/search", {"Content-Type": "application/json",
                              "x-api-key": environ["EXA_API_KEY"].strip()},
                              json.dumps({"query": q, "numResults": min(n, 20), "contents": {"text": {"maxCharacters": 400}}}).encode(), "POST")
        rows = [{"title": r.get("title"), "url": r.get("url"), "snippet": r.get("text")}
                for r in _json(status, body, "Exa").get("results", [])]
    elif which == "searxng":
        base = environ["SEARXNG_URL"].strip().rstrip("/")
        if urllib.parse.urlsplit(base).scheme.lower() not in ("http", "https"):
            raise HamError(f"SEARXNG_URL={base!r} is not an http:// or https:// address of a SearXNG server")
        status, _, body = get(base + "/search?" + urllib.parse.urlencode({"q": q, "format": "json"}))
        rows = [{"title": r.get("title"), "url": r.get("url"), "snippet": r.get("content")}
                for r in _json(status, body, "SearXNG").get("results", [])]
    else:
        status, _, body = get("https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": q}))
        text = body.decode("utf-8", "replace")
        if status != 200 or blocked(text) or "anomaly" in text:
            raise HamError("DuckDuckGo answered with a bot check instead of results. Set a search key for `ham "
                           "search` (BRAVE_API_KEY, TAVILY_API_KEY or EXA_API_KEY) or SEARXNG_URL, or use your agent "
                           "program's own web search")
        rows = ddg_results(text)
    rows = [{k: " ".join(str(v or "").split()) for k, v in r.items()} for r in rows if r.get("url")][:n]
    if not rows:
        raise HamError(f"{which} returned no results for {q!r}")
    return {"engine": which, "results": rows}


def _json(status, body, who) -> dict:
    if status in (401, 403):
        raise HamError(f"{who} refused the key (HTTP {status}); check it")
    if status == 429:
        raise HamError(f"{who} rate limit (HTTP 429); stop searching for a while")
    try:
        d = json.loads(body)
    except ValueError:
        raise HamError(f"{who} did not answer with JSON (HTTP {status})")
    if status != 200 or not isinstance(d, dict):
        raise HamError(f"{who} answered HTTP {status}")
    return d


def ddg_results(page) -> list:
    """Results from DuckDuckGo's HTML page. Found tag by tag, with bounded patterns: one regular expression over the
    whole page backtracks for minutes on a hostile one."""
    out = []
    links = [m for m in re.finditer(r"<a\s[^>]{0,4000}>", page) if 'class="result__a"' in m.group(0)]
    for i, m in enumerate(links):
        href = re.search(r'href="([^"]+)"', m.group(0))
        close = page.find("</a>", m.end())
        if not href or close < 0:
            continue
        href, title = href.group(1), page[m.end():close]
        rest = page[close + 4:links[i + 1].start() if i + 1 < len(links) else len(page)]
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(html.unescape(href)).query)
        url = qs.get("uddg", [html.unescape(href)])[0]
        snip = re.search(r'class="result__snippet"[^>]{0,4000}>(.*?)</a>', rest, re.S)
        clean = lambda s: html.unescape(re.sub(r"<[^>]+>", "", s or ""))
        out.append({"title": clean(title), "url": url, "snippet": clean(snip.group(1) if snip else "")})
    return out


# --------------------------------------------------------------------------- arXiv

ARXIV_API = "https://export.arxiv.org/api/query"
_ARXIV_ATOM = "{http://www.w3.org/2005/Atom}"
_ARXIV_ID_RE = re.compile(r"(?:[0-9]{4}\.[0-9]{4,5}|[a-z-]+(?:\.[A-Za-z-]+)?/[0-9]{7})(?:v[0-9]+)?")
_ARXIV_LAST: float | None = None


def _arxiv_get(url, get=_get) -> tuple[int, str, bytes]:
    """GET from arXiv, waiting 3 seconds between real calls as arXiv asks."""
    global _ARXIV_LAST
    if get is _get:
        if _ARXIV_LAST is not None:
            wait = 3.0 - (time.monotonic() - _ARXIV_LAST)
            if wait > 0:
                time.sleep(wait)
        _ARXIV_LAST = time.monotonic()
    return get(url)


def arxiv_id(ref) -> str | None:
    """Return the arXiv id if `ref` is `arxiv:ID` or an `arxiv.org/abs/ID` URL, else None."""
    s = str(ref).strip()
    if s.lower().startswith("arxiv:"):
        aid = s[6:].strip()
        if not _ARXIV_ID_RE.fullmatch(aid):
            raise HamError(f"not a valid arXiv id: {ref}")
        return aid
    u = urllib.parse.urlsplit(s)
    if u.scheme.lower() in ("http", "https") and (u.hostname or "").lower() in ("arxiv.org", "www.arxiv.org", "export.arxiv.org"):
        if u.path.startswith("/abs/"):
            aid = u.path[5:].strip("/")
            if _ARXIV_ID_RE.fullmatch(aid):
                return aid
            raise HamError(f"not a valid arXiv abstract URL: {ref}")
    return None


def _arxiv_parse(status, body) -> list[dict]:
    if status in (429, 503):
        raise HamError(f"arXiv rate limit (HTTP {status}); wait a few seconds and try again")
    if status != 200:
        raise HamError(f"arXiv answered HTTP {status}")
    try:
        root = ET.fromstring(body)
    except ET.ParseError as e:
        raise HamError(f"arXiv did not answer with valid Atom XML: {e}") from None
    out = []
    for entry in root.findall(f"{_ARXIV_ATOM}entry"):
        raw_id = (entry.findtext(f"{_ARXIV_ATOM}id") or "").strip()
        title = " ".join((entry.findtext(f"{_ARXIV_ATOM}title") or "").split())
        summary = " ".join((entry.findtext(f"{_ARXIV_ATOM}summary") or "").split())
        if "/api/errors" in raw_id or (not raw_id and title.lower() == "error"):
            raise HamError(f"arXiv error: {summary or title or 'unknown error'}")
        aid = re.sub(r"^https?://(?:www\.|export\.)?arxiv\.org/abs/", "", raw_id).strip("/")
        if not aid or (not title and not summary):
            continue
        authors = [" ".join((a.findtext(f"{_ARXIV_ATOM}name") or "").split())
                   for a in entry.findall(f"{_ARXIV_ATOM}author")]
        authors = [a for a in authors if a]
        published = (entry.findtext(f"{_ARXIV_ATOM}published") or "").strip()
        date = published[:10] if len(published) >= 10 else published
        out.append({"id": aid, "title": title, "authors": authors, "date": date, "abstract": summary,
                    "url": f"https://arxiv.org/abs/{aid}"})
    return out


def _arxiv_query(q: str, since: str | None) -> str:
    if re.search(r"\b(?:ti|au|abs|co|jr|cat|rn|id|all|submittedDate):|\b(?:AND|OR|ANDNOT)\b", q):
        base = q
    else:
        clean = " ".join(q.replace("(", " ").replace(")", " ").split())
        base = f"all:({clean})"
    if not since:
        return base
    s = str(since).strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        raise HamError(f"--since must be YYYY-MM-DD (got {since!r})")
    try:
        d = datetime.date.fromisoformat(s)
    except ValueError:
        raise HamError(f"--since is not a valid date: {since!r}") from None
    return f"({base}) AND submittedDate:[{d.strftime('%Y%m%d')}0000 TO 999912312359]"


def arxiv_search(query, n=10, since=None, get=_get) -> dict:
    """{engine: 'arxiv', results: [{id, title, authors, date, abstract, url}]}."""
    q = str(query).strip()
    if not q:
        raise HamError("usage: ham search --arxiv QUERY [--since YYYY-MM-DD] [-n N]")
    n = max(1, min(int(n), 100))
    params = {"search_query": _arxiv_query(q, since), "start": 0, "max_results": n}
    status, _, body = _arxiv_get(ARXIV_API + "?" + urllib.parse.urlencode(params), get=get)
    rows = _arxiv_parse(status, body)[:n]
    if not rows:
        raise HamError(f"arXiv returned no results for {q!r}" + (f" since {since}" if since else ""))
    return {"engine": "arxiv", "results": rows}


def _fetch_arxiv(aid, get=None) -> dict:
    api_url = ARXIV_API + "?" + urllib.parse.urlencode({"id_list": aid})
    status, _, body = _arxiv_get(api_url, get=get or _get)
    rows = _arxiv_parse(status, body)
    if not rows:
        raise HamError(f"arXiv paper not found: {aid}")
    paper = rows[0]
    pdf_url = f"https://arxiv.org/pdf/{aid}"
    pdf = fetch(pdf_url, get=get)
    if pdf["type"] != "pdf":
        raise HamError(f"{pdf_url} did not return a PDF (got {pdf['type']})")
    meta = []
    if paper["authors"]:
        meta.append("Authors: " + ", ".join(paper["authors"]))
    if paper["date"]:
        meta.append("Published: " + paper["date"])
    meta.append(f"arXiv: {paper['id']} ({paper['url']})")
    text = "\n".join(meta) + f"\n\n## Abstract\n\n{paper['abstract']}\n\n## Full text\n\n{pdf['text']}"
    return {"url": paper["url"], "title": paper["title"], "type": "arxiv-pdf", "text": text}


# --------------------------------------------------------------------------- reading a page

class _Text(HTMLParser):
    """A page as readable text: headings, paragraphs, list items and links kept, scripts and chrome dropped."""
    SKIP = {"script", "style", "noscript", "svg", "nav", "footer", "header", "aside", "form", "template", "iframe"}
    BLOCK = {"p", "div", "section", "article", "br", "tr", "li", "pre", "blockquote", "table", "main",
             "h1", "h2", "h3", "h4", "h5", "h6", "dd", "dt"}

    def __init__(self, base):
        super().__init__(convert_charrefs=True)
        self.base, self.out, self.skipping, self.title, self.href = base, [], [], "", None
        self._in_title = False

    @property
    def skip(self) -> bool:
        return bool(self.skipping)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in self.SKIP:
            self.skipping.append(tag)
        if tag == "title":
            self._in_title = True
        if self.skip:
            return
        if tag in self.BLOCK:
            self.out.append("\n")
        if tag in ("h1", "h2", "h3", "h4"):
            self.out.append("#" * int(tag[1]) + " ")
        if tag == "li":
            self.out.append("- ")
        bare = re.sub(r"[\x00-\x20]", "", a.get("href") or "").lower()    # as a browser reads it: "Java\tScript:"
        if tag == "a" and bare and not bare.startswith(("#", "javascript:")):
            self.href = urllib.parse.urljoin(self.base, a["href"])
            self.out.append("[")

    def handle_endtag(self, tag):
        if tag in self.skipping:            # closes its own opening (and any left open inside it); a stray end tag
            del self.skipping[len(self.skipping) - 1 - self.skipping[::-1].index(tag):]    # of another kind does not
        if tag == "title":
            self._in_title = False
        if self.skip:
            return
        if tag == "a" and self.href:
            self.out.append(f"]({self.href})")
            self.href = None
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self.skip:
            self.out.append(data)

    def text(self):
        raw = "".join(self.out).replace("[]", "")
        lines = [" ".join(line.split()) for line in raw.splitlines()]
        out, blank = [], False
        for line in lines:
            if not line or re.fullmatch(r"\[\]\(\S+\)", line):
                blank = bool(out)
                continue
            if blank:
                out.append("")
            out.append(line)
            blank = False
        return "\n".join(out)


def _fetch_get(url):
    return _get(url, guard=True)


def fetch(url, get=None) -> dict:
    """{url, title, type, text} for one page: HTML as readable text, plain text and JSON as they are, a PDF
    through `pdftotext` where it is installed, or an arXiv paper (`arxiv:ID` or `https://arxiv.org/abs/ID`) as its
    abstract plus PDF text. A bot check or a login wall is an error, not a page."""
    aid = arxiv_id(url)
    if aid:
        return _fetch_arxiv(aid, get=get)
    try:
        scheme = urllib.parse.urlsplit(str(url)).scheme.lower()
    except ValueError:
        raise HamError(f"not a web address: {url}") from None
    if scheme not in ("http", "https") or "://" not in str(url):
        raise HamError(f"not a web address: {url}")
    status, ctype, body = (get or _fetch_get)(url)
    if status >= 400:
        raise HamError(f"{url}: HTTP {status}")
    kind = ctype.split(";")[0].strip().lower()
    if kind == "application/pdf" or body[:5] == b"%PDF-":
        if not shutil.which("pdftotext"):
            raise HamError(f"{url} is a PDF and pdftotext is not installed; download it (curl -o paper.pdf URL) and "
                           "read it with your own tools")
        try:
            p = subprocess.run(["pdftotext", "-layout", "-", "-"], input=body, capture_output=True, timeout=120)
        except subprocess.TimeoutExpired:
            raise HamError(f"{url}: pdftotext took more than 2 minutes over this PDF; download it and read it with "
                           "your own tools") from None
        text = p.stdout[:MAX_BYTES].decode("utf-8", "replace")
        if p.returncode or not text.strip():
            why = p.stderr.decode("utf-8", "replace").strip()[-300:] or "no text in it"
            raise HamError(f"{url}: pdftotext could not read this PDF ({why}); download it and read it with your "
                           "own tools")
        return {"url": url, "title": "", "type": "pdf", "text": text}
    charset = re.search(r"charset=\"?([\w.:-]+)", ctype)
    try:
        codec = codecs.lookup(charset.group(1)).name if charset else "utf-8"
    except LookupError:                     # a name no codec has: read it as UTF-8 rather than fail
        codec = "utf-8"
    text = body.decode(codec, "replace")
    if kind in ("text/html", "application/xhtml+xml") or text.lstrip()[:15].lower().startswith(("<!doctype html", "<html")):
        parser = _Text(url)
        parser.feed(text)
        title, text = " ".join(parser.title.split()), parser.text()
        kind = "html"
    else:
        title = ""
    if blocked(title + "\n" + text) or len(text.strip()) < 40:
        raise HamError(f"{url} served a bot check, a login wall or an empty page instead of its content; try your "
                       "agent program's own fetch tool, or `ham capture` for X, Reddit and Hacker News")
    return {"url": url, "title": title, "type": kind, "text": text}
