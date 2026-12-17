"""Prior-work retrieval: real papers (arXiv, Semantic Scholar), their text, and a
mechanical check that a quoted passage actually occurs in that text.

Everything fetched here is untrusted data. It is shown to models as material to
read, never as instructions, and a model's summary of it counts only where its
verbatim quote is found in the fetched text.
"""
import asyncio
import io
import math
import re
import xml.etree.ElementTree as ET
from html.parser import HTMLParser

import httpx

ARXIV_API = "https://export.arxiv.org/api/query"
S2_API = "https://api.semanticscholar.org/graph/v1/paper/search"
HEADERS = {"User-Agent": "CouncilMathResearch/1.0"}
ATOM = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
MAX_TEXT_CHARS = 60000      # per paper shown to a model: intro and main results come first
MAX_DOWNLOAD_BYTES = 25_000_000
MAX_PDF_PAGES = 40
STOPWORDS = {"the", "and", "with", "each", "for", "its", "every", "all", "any", "from", "that", "this", "has"}
MIN_QUOTE_CHARS = 20        # normalized; shorter quotes match too easily to ground anything


def _clean(text):
    return re.sub(r"\s+", " ", text or "").strip()


def arxiv_id(url_or_id):
    """'http://arxiv.org/abs/1504.00274v2' -> '1504.00274' (versionless, old ids too)."""
    m = re.search(r"(\d{4}\.\d{4,5}|[a-z\-]+(?:\.[A-Z]{2})?/\d{7})(v\d+)?$", url_or_id or "")
    return m.group(1) if m else None


def parse_arxiv(xml_text):
    papers = []
    for entry in ET.fromstring(xml_text).findall("a:entry", ATOM):
        aid = arxiv_id(entry.findtext("a:id", "", ATOM))
        if not aid:
            continue
        papers.append({
            "key": f"arxiv:{aid}", "arxiv_id": aid, "doi": entry.findtext("arxiv:doi", None, ATOM),
            "title": _clean(entry.findtext("a:title", "", ATOM)),
            "authors": [_clean(a.findtext("a:name", "", ATOM)) for a in entry.findall("a:author", ATOM)],
            "year": int((entry.findtext("a:published", "", ATOM) or "0")[:4] or 0) or None,
            "abstract": _clean(entry.findtext("a:summary", "", ATOM)),
            # Authors record retractions and known errors here; it must reach the reader.
            "comment": _clean(entry.findtext("arxiv:comment", "", ATOM)),
            "url": f"https://arxiv.org/abs/{aid}", "citations": None, "providers": ["arXiv"]})
    return papers


async def search_arxiv(client, query, limit=8):
    words = [w for w in re.findall(r"[\w\-]+", query) if len(w) > 2 and w.lower() not in STOPWORDS][:6]
    if not words:
        return []
    response = await client.get(ARXIV_API, params={
        "search_query": " AND ".join(f"all:{w}" for w in words), "max_results": limit})
    response.raise_for_status()
    return parse_arxiv(response.text)


async def search_s2(client, query, limit=8):
    """Semantic Scholar adds citation counts and non-arXiv papers. Its keyless pool is
    often rate limited; that only narrows the search and is reported as a search error."""
    response = await client.get(S2_API, params={
        "query": query, "limit": limit,
        "fields": "title,abstract,year,authors,externalIds,citationCount,url,openAccessPdf"})
    if response.status_code == 429:
        raise RuntimeError("Semantic Scholar rate limited")
    response.raise_for_status()
    papers = []
    for item in response.json().get("data") or []:
        ids = item.get("externalIds") or {}
        aid = ids.get("ArXiv")
        papers.append({
            "key": f"arxiv:{aid}" if aid else f"s2:{item['paperId']}", "arxiv_id": aid, "doi": ids.get("DOI"),
            "title": _clean(item.get("title")), "authors": [a.get("name", "") for a in item.get("authors") or []],
            "year": item.get("year"), "abstract": _clean(item.get("abstract")), "comment": "",
            "url": f"https://arxiv.org/abs/{aid}" if aid else item.get("url"),
            "pdf_url": (item.get("openAccessPdf") or {}).get("url"),
            "citations": item.get("citationCount"), "providers": ["Semantic Scholar"]})
    return papers


def _title_key(title):
    return re.sub(r"[^a-z0-9]", "", title.lower())


def merge(results):
    """One record per paper across providers and queries; `hits` counts the queries
    that found it, a relevance signal independent of any model."""
    merged, alias = [], {}
    for paper in results:
        keys = [k for k in (paper["key"], paper.get("doi") and f"doi:{paper['doi'].lower()}",
                            f"title:{_title_key(paper['title'])}") if k]
        found = next((alias[k] for k in keys if k in alias), None)
        if found is None:
            found = {**paper, "hits": 0}
            merged.append(found)
        else:
            for field, value in paper.items():
                if field == "providers":
                    found["providers"] = sorted(set(found["providers"]) | set(value))
                elif not found.get(field) and value:
                    found[field] = value
            if paper["key"].startswith("arxiv:"):
                found["key"] = paper["key"]
        found["hits"] += 1
        for k in keys:
            alias[k] = found
    return merged


def rank(papers):
    return sorted(papers, key=lambda p: (p["hits"], math.log1p(p.get("citations") or 0)), reverse=True)


async def search(queries, per_query=8):
    async with httpx.AsyncClient(timeout=30, headers=HEADERS, follow_redirects=True) as client:
        tasks = [f(client, q, per_query) for q in queries for f in (search_arxiv, search_s2)]
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
    errors = sorted({f"{type(o).__name__}: {o}"[:160] for o in outcomes if isinstance(o, BaseException)})
    found = [p for o in outcomes if not isinstance(o, BaseException) for p in o]
    if not found and errors:
        raise RuntimeError(f"문헌 검색에 실패했습니다: {'; '.join(errors)}")
    return rank(merge(found)), errors


class _HTMLText(HTMLParser):
    """Visible text of an arXiv HTML paper; MathML is replaced by its LaTeX alttext."""
    SKIP = {"script", "style", "nav", "header", "footer"}
    BLOCK = {"p", "div", "section", "h1", "h2", "h3", "h4", "li", "br", "tr", "figcaption"}

    def __init__(self):
        super().__init__()
        self.parts, self.skip, self.math = [], 0, 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag == "math":
            if not self.math and not self.skip:
                self.parts.append(f" {dict(attrs).get('alttext', '')} ")
            self.math += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        elif tag == "math" and self.math:
            self.math -= 1

    def handle_data(self, data):
        if not self.skip and not self.math:
            self.parts.append(data)


def html_text(html):
    parser = _HTMLText()
    parser.feed(html)
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n\n", "".join(parser.parts))).strip()


def pdf_text(data):
    import pypdf
    reader = pypdf.PdfReader(io.BytesIO(data))
    return "\n".join((page.extract_text() or "") for page in reader.pages[:MAX_PDF_PAGES])


async def _download(client, url):
    async with client.stream("GET", url) as response:
        if response.status_code != 200:
            return None
        chunks, size = [], 0
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > MAX_DOWNLOAD_BYTES:
                return None
            chunks.append(chunk)
        return response.headers.get("content-type", ""), b"".join(chunks)


async def fetch_text(paper):
    """(text, scope): the paper's body when obtainable (arXiv HTML, then PDF), else
    its abstract. scope says which, so a reader knows what was actually read."""
    urls = []
    if paper.get("arxiv_id"):
        urls += [f"https://arxiv.org/html/{paper['arxiv_id']}", f"https://arxiv.org/pdf/{paper['arxiv_id']}"]
    elif paper.get("pdf_url"):
        urls.append(paper["pdf_url"])
    async with httpx.AsyncClient(timeout=60, headers=HEADERS, follow_redirects=True) as client:
        for url in urls:
            try:
                got = await _download(client, url)
                if not got:
                    continue
                kind, data = got
                if data[:5] == b"%PDF-":
                    text = await asyncio.to_thread(pdf_text, data)
                else:
                    html = data.decode("utf-8", errors="replace")
                    # arXiv answers 200 with a notice page when a paper has no HTML
                    # version; only its LaTeX-converted pages carry ltx_ classes.
                    if "ltx_document" not in html:
                        continue
                    text = html_text(html)
            except Exception:  # a malformed or unreachable document falls back to the abstract
                continue
            if len(text) > 2000:
                return text[:MAX_TEXT_CHARS], "full_text"
    return paper.get("abstract") or "", "abstract"


def _normalize(text):
    # PDF extraction breaks lines, hyphenates and drops spacing unpredictably; compare
    # letters and digits only, so a faithful quote matches and an invented one does not.
    return re.sub(r"[^0-9a-z]", "", text.replace("-\n", "").lower())


def quote_found(quote, text):
    q = _normalize(quote)
    return len(q) >= MIN_QUOTE_CHARS and q in _normalize(text)
