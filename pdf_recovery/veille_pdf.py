#!/usr/bin/env python3
"""Notion -> open-access PDFs -> personal Google Drive + Zotero.
No credentials, article lists, or PDFs belong in the repository.
"""
from __future__ import annotations

import argparse
import csv
import getpass
import hashlib
import io
import ipaddress
import json
import os
import re
import socket
import sqlite3
import sys
import tempfile
import time
import unicodedata
import uuid
from dataclasses import asdict, dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

NOTION = "https://api.notion.com/v1"
ZOTERO = "https://api.zotero.org"
MAX_PDF = 50 * 1024 * 1024
AUTO_TAG = "veille-pdf-auto"
DEFAULT_STATE = Path.home() / ".veille-pdf"


class PipelineError(Exception):
    """Sanitized, user-facing error."""


class ApiError(PipelineError):
    def __init__(self, service, status):
        self.service, self.status = service, status
        super().__init__(f"{service}: HTTP {status}")


class Ambiguous(PipelineError):
    pass


class LocalDriveError(PipelineError):
    """Disk or synchronization-folder problem: stop to avoid repeated failures."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


HTTP = build_opener(NoRedirect())


def compact(value):
    return "".join(c for c in unicodedata.normalize("NFKC", str(value or "")).casefold() if c.isalnum())


def digest(data):
    return hashlib.sha256(data).hexdigest()


def md5(data):
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


def norm_doi(value):
    value = unquote(str(value or "").strip())
    value = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value, flags=re.I)
    return value.casefold() if re.fullmatch(r"10\.\d{4,9}/[^\s]+", value, re.I) else ""


def year_of(value):
    m = re.search(r"\b(?:19|20)\d{2}\b", str(value or ""))
    return m.group() if m else ""


def key_ok(key):
    return isinstance(key, str) and bool(re.fullmatch(r"[A-Z0-9]{8}", key))


def same_title(a, b):
    return bool(compact(a)) and compact(a) == compact(b)


def compatible_year(a, b):
    return not a or not b or abs(int(a) - int(b)) <= 1


def write_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".veille-", suffix=".tmp", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(temp, path)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def secret(name, prompt, required=True):
    value = os.environ.get(name, "").strip()
    if not value and sys.stdin.isatty():
        value = getpass.getpass(prompt + " : ").strip()
    if required and not value:
        raise PipelineError(f"{name} manquant.")
    return value


def setting(name, prompt, default=""):
    value = os.environ.get(name, "").strip()
    if value:
        return value
    if sys.stdin.isatty():
        suffix = f" [{default}]" if default else ""
        return input(prompt + suffix + " : ").strip() or default
    return default


def https_url(value):
    """Upgrade old HTTP references to HTTPS without ever requesting plain HTTP."""
    try:
        p = urlsplit(str(value or "").strip())
        if p.scheme not in {"http", "https"} or not p.hostname or p.username or p.password:
            return ""
        if p.port not in {None, 443}:
            return ""
        return urlunsplit(("https", p.netloc, p.path, p.query, ""))
    except (ValueError, AttributeError):
        return ""


def public_https(url):
    """Reject credentials, localhost, private IPs and unsafe protocols/ports.
    Recheck redirects; public DNS validation is not a DNS-rebinding guarantee.
    """
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.username or parsed.password or not parsed.hostname:
        raise PipelineError("URL publique HTTPS requise.")
    try:
        if parsed.port not in (None, 443):
            raise PipelineError("Port de téléchargement non autorisé.")
        ips = {info[4][0] for info in socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)}
        if not ips or any(not ipaddress.ip_address(ip).is_global for ip in ips):
            raise PipelineError("Adresse privée ou non publique refusée.")
    except (OSError, ValueError):
        raise PipelineError("Hôte de téléchargement inaccessible.") from None
    return parsed


def wait_header(headers):
    for name in ("Retry-After", "Backoff"):
        try:
            delay = float(headers.get(name, "0"))
        except (ValueError, TypeError):
            delay = 0
        if delay > 0:
            time.sleep(min(delay, 300))
            return


def request(method, url, label, headers=None, body=None, retry_read=False, max_bytes=20_000_000):
    """Known service endpoints only; do not follow authenticated redirects."""
    attempts = 3 if retry_read else 1
    for attempt in range(attempts):
        req = Request(url, method=method, headers=headers or {}, data=body)
        try:
            with HTTP.open(req, timeout=60) as response:
                raw = response.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raise PipelineError(f"{label}: réponse trop volumineuse.")
                wait_header(response.headers)
                return raw, response.headers
        except HTTPError as exc:
            code = exc.code
            if retry_read and code in (429, 500, 502, 503, 504) and attempt + 1 < attempts:
                if exc.headers.get("Retry-After") or exc.headers.get("Backoff"):
                    wait_header(exc.headers)
                else:
                    time.sleep(2 ** (attempt + 1))
                continue
            raise ApiError(label, code) from None
        except (URLError, TimeoutError, OSError):
            if retry_read and attempt + 1 < attempts:
                time.sleep(2 ** (attempt + 1))
                continue
            raise PipelineError(f"{label}: réseau indisponible ou délai dépassé.") from None
    raise PipelineError(f"{label}: requête non terminée.")


def json_request(method, url, label, headers=None, payload=None, read=False):
    headers = dict(headers or {})
    body = None
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    raw, _ = request(method, url, label, headers, body, retry_read=read)
    try:
        return json.loads(raw) if raw else {}
    except (ValueError, UnicodeError):
        raise PipelineError(f"{label}: réponse JSON invalide.") from None


def download_public(url, user_agent):
    """Fetch only a direct candidate URL, no cookies, credentials, or paywall tricks."""
    for _ in range(6):
        public_https(url)
        req = Request(url, headers={"User-Agent": user_agent, "Accept": "application/pdf, application/octet-stream;q=0.8"})
        try:
            with HTTP.open(req, timeout=90) as response:
                declared = response.headers.get("Content-Length")
                if declared and declared.isdecimal() and int(declared) > MAX_PDF:
                    raise PipelineError("PDF supérieur à 50 Mio.")
                data = response.read(MAX_PDF + 1)
                if len(data) > MAX_PDF:
                    raise PipelineError("PDF supérieur à 50 Mio.")
                if b"%PDF-" not in data[:1024]:
                    raise PipelineError("Lien non PDF (HTML, accès restreint ou erreur).")
                return data
        except HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308) and exc.headers.get("Location"):
                url = https_url(urljoin(url, exc.headers["Location"]))
                if not url:
                    raise PipelineError("Redirection non publique HTTPS refusée.")
                continue
            if exc.code == 429:
                wait_header(exc.headers)
            raise ApiError("Source PDF", exc.code) from None
        except (URLError, TimeoutError, OSError):
            raise PipelineError("Source PDF: réseau indisponible.") from None
    raise PipelineError("Trop de redirections.")


def pdf_link_shape(url):
    try:
        path = urlsplit(url).path.lower().rstrip("/")
        return (path.endswith(".pdf") or path.endswith("/pdf")
                or bool(re.search(r"/bitstreams/[0-9a-f-]{36}/(?:download|content)$", path)))
    except ValueError:
        return False


class PDFLinks(HTMLParser):
    """Recognize actual publicly advertised document links, not arbitrary scripts."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.preferred = []
        self.links = []
        self.anchor = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta":
            key = (a.get("name") or a.get("property") or "").lower()
            value = a.get("content") or ""
            if key in {"citation_pdf_url", "bepress_citation_pdf_url", "eprints.document_url", "og:pdf"} and value:
                self.preferred.append(value)
            elif key in {"dc.identifier", "dc.identifier.uri", "dc.relation"} and pdf_link_shape(value):
                self.preferred.append(value)
        elif tag == "link" and (a.get("type") or "").lower().split(";")[0] == "application/pdf":
            if a.get("href"):
                self.preferred.append(a["href"])
        elif tag == "a":
            href = a.get("href") or ""
            self.anchor = [href, " ".join((a.get("title") or "", a.get("aria-label") or ""))]
        elif tag == "img" and self.anchor:
            self.anchor[1] += " " + (a.get("alt") or "")

    def handle_data(self, data):
        if self.anchor:
            self.anchor[1] += " " + data[:300]

    def handle_endtag(self, tag):
        if tag != "a" or not self.anchor:
            return
        href, label = self.anchor
        self.anchor = None
        context = (urlsplit(href).path + " " + label).lower()
        if re.search(r"slide|poster|supplement|appendix|appendices|copyright|license|proceedings[-_ ](?:full|interior)", context):
            return
        if pdf_link_shape(href) or ("pdf" in label.lower() and any(word in label.lower() for word in ("download", "full text", "télécharger"))):
            if href:
                self.links.append(href)


def landing_pdf_links(html, url):
    parser = PDFLinks()
    try:
        parser.feed(html)
        parser.close()
    except (ValueError, TypeError):
        # A malformed page is not sufficient evidence for a candidate.
        return []
    found = {}
    for value in parser.preferred + parser.links:
        link = https_url(urljoin(url, value))
        if link and link != url:
            found.setdefault(link, None)
    return list(found)[:8]


def read_landing(url, user_agent):
    """Read public page metadata/links, or an actual PDF served by the URL.

    No cookies, JavaScript, publisher login, CAPTCHA handling or paywall bypass.
    """
    for _ in range(6):
        public_https(url)
        req = Request(url, headers={"User-Agent": user_agent, "Accept": "text/html,application/pdf;q=0.9"})
        try:
            with HTTP.open(req, timeout=45) as response:
                prefix = response.read(1024)
                if b"%PDF-" in prefix:
                    declared = response.headers.get("Content-Length")
                    if declared and declared.isdecimal() and int(declared) > MAX_PDF:
                        raise PipelineError("PDF supérieur à 50 Mio.")
                    body = prefix + response.read(MAX_PDF + 1 - len(prefix))
                    if len(body) > MAX_PDF:
                        raise PipelineError("PDF supérieur à 50 Mio.")
                    return body, []
                if "html" not in response.headers.get("Content-Type", "").lower() and b"<html" not in prefix.lower() and b"<!doctype html" not in prefix.lower():
                    raise PipelineError("Page sans PDF ni métadonnées HTML.")
                body = prefix + response.read(3_000_000 - len(prefix))
                charset = response.headers.get_content_charset() or "utf-8"
                try:
                    html = body.decode(charset, errors="replace")
                except LookupError:
                    html = body.decode("utf-8", errors="replace")
                return None, landing_pdf_links(html, url)
        except HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308) and exc.headers.get("Location"):
                url = https_url(urljoin(url, exc.headers["Location"]))
                if not url:
                    raise PipelineError("Redirection non publique HTTPS refusée.")
                continue
            if exc.code == 429:
                wait_header(exc.headers)
            raise ApiError("Page article", exc.code) from None
        except (URLError, TimeoutError, OSError):
            raise PipelineError("Page article : réseau indisponible ou délai dépassé.") from None
    raise PipelineError("Page article : trop de redirections.")



@dataclass
class Paper:
    title: str
    doi: str = ""
    url: str = ""
    authors: str = ""
    date: str = ""
    publication_type: str = ""
    themes: list[str] = field(default_factory=list)
    notion_url: str = ""
    relevance: float = 0
    priority: str = ""

    @property
    def year(self):
        return year_of(self.date)

    @property
    def pid(self):
        identity = "doi:" + self.doi if self.doi else "title:" + compact(self.title) + ":" + self.year
        return digest(identity.encode())[:32]

    @property
    def filename(self):
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", self.title)
        name = re.sub(r"\s+", " ", name).strip(" .")[:100].rstrip(" .")
        return f"{self.year or 'sans-date'} - {name or 'article'} - {self.pid[:10]}.pdf"


def property_value(prop):
    if not prop:
        return ""
    t = prop.get("type")
    value = prop.get(t)
    if t in ("title", "rich_text"):
        return "".join(v.get("plain_text", v.get("text", {}).get("content", "")) for v in (value or []))
    if t == "multi_select":
        return [v.get("name", "") for v in (value or [])]
    if t in ("select", "status"):
        return (value or {}).get("name", "")
    if t == "date":
        return (value or {}).get("start", "")
    return value if value is not None else ""


def notion_papers(token, source):
    source = str(uuid.UUID(source))
    cursor = None
    headers = {"Authorization": "Bearer " + token, "Notion-Version": "2025-09-03"}
    while True:
        payload = {"page_size": 100}
        if cursor:
            payload["start_cursor"] = cursor
        data = json_request("POST", f"{NOTION}/data_sources/{source}/query", "Notion (lecture)", headers, payload, read=True)
        for obj in data.get("results", []):
            if obj.get("object") != "page" or obj.get("archived") or obj.get("in_trash"):
                continue
            props = obj.get("properties", {})
            val = lambda name: property_value(props.get(name))
            title = val("Titre")
            if not title:
                title = next((property_value(v) for v in props.values() if v.get("type") == "title"), "")
            if not title:
                continue
            ptype = val("Type publication")
            priority = val("Priorité")
            themes = val("Thèmes")
            yield Paper(str(title), norm_doi(val("DOI")) or norm_doi(val("Lien article")), str(val("Lien article")),
                        str(val("Auteurs")), str(val("Date de publication")),
                        ptype[0] if isinstance(ptype, list) and ptype else str(ptype or ""),
                        [str(x) for x in themes] if isinstance(themes, list) else [],
                        obj.get("url", ""), float(val("Pertinence") or 0),
                        priority[0] if isinstance(priority, list) and priority else str(priority or ""))
        if not data.get("has_more"):
            break
        next_cursor = data.get("next_cursor")
        if not next_cursor or next_cursor == cursor:
            raise PipelineError("Pagination Notion incohérente.")
        cursor = next_cursor
        time.sleep(0.35)


def dedup_papers(papers):
    """Merge matching DOI, or an exact title and compatible year when one DOI is absent."""
    result = []
    by_doi, by_title = {}, {}
    for p in papers:
        title_key = compact(p.title)
        same = by_doi.get(p.doi) if p.doi else None
        if same is None:
            options = [x for x in by_title.get(title_key, [])
                       if compatible_year(p.year, x.year) and not (p.doi and x.doi and p.doi != x.doi)]
            if len(options) == 1:
                same = options[0]
        if same is None:
            result.append(p)
            by_title.setdefault(title_key, []).append(p)
            if p.doi:
                by_doi[p.doi] = p
        else:
            same.themes = sorted(set(same.themes + p.themes))
            same.relevance = max(same.relevance, p.relevance)
            if p.priority.casefold() == "haute":
                same.priority = p.priority
            for fieldname in ("doi", "authors", "date", "url", "publication_type"):
                if not getattr(same, fieldname) and getattr(p, fieldname):
                    setattr(same, fieldname, getattr(p, fieldname))
            if same.doi:
                by_doi[same.doi] = same
    return sorted(result, key=lambda p: (p.priority.casefold() == "haute", p.relevance, p.year), reverse=True)


def pdf_title_key(value):
    # Equivalent acronym used in conference and arXiv titles; do not apply to
    # bibliographic de-duplication, which keeps separate DOI versions distinct.
    text = re.sub(r"\bTEEs\b", "trusted execution environments", str(value or ""), flags=re.I)
    text = re.sub(r"\bTEE\b", "trusted execution environment", text, flags=re.I)
    return compact(text)


def validate_pdf(data, paper):
    if not data or len(data) > MAX_PDF or b"%PDF-" not in data[:1024]:
        return False, "signature PDF invalide"
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            return False, "PDF chiffré"
        extracted = [(reader.pages[n].extract_text() or "") for n in range(min(3, len(reader.pages)))]
        sample = " ".join(extracted)
        meta_title = (reader.metadata.title or "") if reader.metadata else ""
        body = pdf_title_key(sample)
        # Match title on the first pages, or exact DOI there. Metadata title alone is
        # insufficient when there is no extractable text.
        has_text = len(body) >= 100
        title = pdf_title_key(paper.title)
        title_ok = len(title) >= 15 and (title in body or pdf_title_key(meta_title) == title)
        doi_ok = bool(paper.doi and extracted and compact(paper.doi) in compact(extracted[0]))
        if has_text and (title_ok or doi_ok):
            return True, f"{len(reader.pages)} pages"
        return False, "titre/DOI non confirmé sur les premières pages"
    except Exception:
        return False, "PDF illisible ou numérisé (contrôle manuel)"


def direct_candidates(paper):
    """Only direct PDF links and conventional public repository PDF endpoints."""
    urls = []
    u = https_url(paper.url)
    if u:
        try:
            p = urlsplit(u)
            host, path = (p.hostname or "").lower(), p.path
            if p.scheme == "https":
                if path.lower().endswith(".pdf"):
                    urls.append((u, "lien Notion"))
                if host in {"arxiv.org", "www.arxiv.org"} and path.startswith("/abs/"):
                    urls.append(("https://arxiv.org/pdf/" + path.removeprefix("/abs/"), "arXiv"))
                if host in {"arxiv.org", "www.arxiv.org"} and path.startswith("/pdf/"):
                    urls.append((u, "arXiv"))
                if host == "eprint.iacr.org" and re.fullmatch(r"/\d{4}/\d+", path):
                    urls.append(("https://eprint.iacr.org" + path + ".pdf", "IACR ePrint"))
                # USENIX's public conference papers commonly have this filename.
                usenix = re.fullmatch(r"/conference/([a-z0-9]+)/(?:technical-sessions/)?presentation/([a-z0-9_-]+)/?", path, re.I)
                if host in {"usenix.org", "www.usenix.org"} and usenix:
                    urls.append((f"https://www.usenix.org/system/files/{usenix[1]}-{usenix[2]}.pdf", "USENIX"))
                if host in {"hal.science", "hal.archives-ouvertes.fr"} and re.fullmatch(r"/(?:hal|halshs|inria|tel)-[0-9]+(?:v[0-9]+)?/?", path):
                    urls.append(("https://hal.science" + path.rstrip("/") + "/document", "HAL"))
        except (ValueError, AttributeError):
            pass
    if paper.doi.startswith("10.48550/arxiv."):
        identifier = paper.doi.split("arxiv.", 1)[1]
        if re.fullmatch(r"[\w./-]+", identifier):
            urls.append(("https://arxiv.org/pdf/" + identifier, "arXiv"))
    return urls


class Resolver:
    def __init__(self, email, openalex_key):
        self.email = email
        self.openalex_key = openalex_key
        self.ua = "VeilleScientifiquePDF/1.0 (mailto:" + email + ")"
        self.last_request = 0.0

    def pause(self):
        time.sleep(max(0, 0.8 - (time.monotonic() - self.last_request)))
        self.last_request = time.monotonic()

    def get(self, url, label):
        self.pause()
        return json_request("GET", url, label, {"User-Agent": self.ua}, read=True)

    def crossref(self, paper):
        try:
            if paper.doi:
                res = self.get("https://api.crossref.org/works/" + quote(paper.doi, safe="") +
                               "?" + urlencode({"mailto": self.email}), "Crossref")
                msg = res.get("message", {})
                return msg if same_title((msg.get("title") or [""])[0], paper.title) else {}
            res = self.get("https://api.crossref.org/works?" + urlencode({"query.bibliographic": paper.title,
                           "rows": 5, "mailto": self.email}), "Crossref")
            matches = []
            for item in res.get("message", {}).get("items", []):
                yr = str(((item.get("issued", {}).get("date-parts") or [[""]])[0] or [""])[0])
                yr = yr if re.fullmatch(r"(?:19|20)\d{2}", yr) else ""
                if same_title((item.get("title") or [""])[0], paper.title) and compatible_year(yr, paper.year):
                    if norm_doi(item.get("DOI")):
                        matches.append(item)
            distinct = {norm_doi(item["DOI"]): item for item in matches}
            return next(iter(distinct.values())) if len(distinct) == 1 else {}
        except PipelineError:
            return {}

    def candidates(self, paper, metadata):
        errors = []
        urls = direct_candidates(paper)
        landings = []
        if paper.url:
            landings.append((paper.url, "page Notion"))
            parsed = urlsplit(https_url(paper.url))
            if parsed.hostname in {"hdl.handle.net", "handle.net"} and re.fullmatch(r"/1721\.1/\d+/?", parsed.path):
                landings.append(("https://dspace.mit.edu/handle" + parsed.path.rstrip("/"), "MIT DSpace"))
        doi = paper.doi or norm_doi(metadata.get("DOI"))
        if doi:
            try:
                reply = self.get("https://api.unpaywall.org/v2/" + quote(doi, safe="") +
                                 "?" + urlencode({"email": self.email}), "Unpaywall")
                locations = [reply.get("best_oa_location")] + (reply.get("oa_locations") or [])
                for loc in locations:
                    if loc and loc.get("url_for_pdf"):
                        urls.append((loc["url_for_pdf"], "Unpaywall"))
                    if loc and loc.get("url_for_landing_page"):
                        landings.append((loc["url_for_landing_page"], "Unpaywall (page)"))
            except PipelineError as exc:
                errors.append(str(exc))
        if self.openalex_key:
            try:
                params = {"api_key": self.openalex_key}
                if doi:
                    work = self.get("https://api.openalex.org/works/https://doi.org/" + quote(doi, safe="/") +
                                    "?" + urlencode(params), "OpenAlex")
                    candidates = [work]
                else:
                    params.update({"search": paper.title, "per_page": 5})
                    candidates = self.get("https://api.openalex.org/works?" + urlencode(params), "OpenAlex").get("results", [])
                for work in candidates:
                    if doi and norm_doi(work.get("doi")) != doi:
                        continue
                    if not doi and (not same_title(work.get("display_name", ""), paper.title)
                                    or not compatible_year(year_of(work.get("publication_year")), paper.year)):
                        continue
                    for loc in [work.get("best_oa_location")] + (work.get("locations") or []):
                        if loc and loc.get("is_oa"):
                            if loc.get("pdf_url"):
                                urls.append((loc["pdf_url"], "OpenAlex"))
                            if loc.get("landing_page_url"):
                                landings.append((loc["landing_page_url"], "OpenAlex (page)"))
            except PipelineError as exc:
                errors.append(str(exc))
        # DOI publisher landing page and Crossref primary resource are public
        # bibliographic pointers, not authorization to access restricted full text.
        primary = (metadata.get("resource") or {}).get("primary") or {}
        if primary.get("URL"):
            landings.append((primary["URL"], "Crossref (page)"))
        for raw, _ in list(landings):
            page = urlsplit(https_url(raw))
            if page.hostname in {"mdpi.com", "www.mdpi.com"} and re.fullmatch(r"/[0-9]{4}-[0-9Xx]{4}/[0-9]+/[0-9]+/[0-9]+/?", page.path):
                urls.append(("https://www.mdpi.com" + page.path.rstrip("/") + "/pdf", "MDPI"))
        if metadata.get("URL"):
            landings.append((metadata["URL"], "Crossref (page)"))
        if doi:
            landings.append(("https://doi.org/" + quote(doi, safe="/"), "DOI (page)"))
        # Handle repositories can serve a redirect or a linked DSpace bitstream.
        def clean(items):
            unique = {}
            for url, source in items:
                url = https_url(url)
                if url:
                    unique.setdefault(url, source)
            return list(unique.items())
        return clean(urls), clean(landings), errors

    def find(self, paper, metadata):
        candidates, landings, errors = self.candidates(paper, metadata)
        assessment = Paper(**asdict(paper))
        if not assessment.doi:
            assessment.doi = norm_doi(metadata.get("DOI"))
        attempted = set()

        def attempt(url, source):
            if url in attempted or len(attempted) >= 20:
                return None
            attempted.add(url)
            try:
                self.pause()
                data = download_public(url, self.ua)
                ok, reason = validate_pdf(data, assessment)
                if ok:
                    return data, source, reason
                errors.append(f"{source}: {reason}")
            except PipelineError as exc:
                errors.append(f"{source}: {exc}")
            return None

        for url, source in candidates[:12]:
            found = attempt(url, source)
            if found:
                return found

        # Only visit public article/archive landing pages after the direct
        # candidates fail. Bound total requests, links and response sizes.
        for url, source in landings[:6]:
            if url in attempted or len(attempted) >= 20:
                continue
            try:
                self.pause()
                data, links = read_landing(url, self.ua)
                if data:
                    ok, reason = validate_pdf(data, assessment)
                    if ok:
                        return data, source, reason
                    errors.append(f"{source}: {reason}")
                if not links and not data:
                    errors.append(f"{source}: aucun lien PDF public identifié")
                for pdf_url in links:
                    found = attempt(pdf_url, source)
                    if found:
                        return found
            except PipelineError as exc:
                errors.append(f"{source}: {exc}")
        return None, "", "; ".join(dict.fromkeys(errors))[:700] or "Aucune URL PDF ouverte identifiée"


class State:
    def __init__(self, root):
        root.mkdir(parents=True, exist_ok=True)
        self.root = root
        self.db = sqlite3.connect(root / "progression.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.execute("""CREATE TABLE IF NOT EXISTS papers (
            pid TEXT PRIMARY KEY, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            drive_id TEXT DEFAULT '', drive_md5 TEXT DEFAULT '', zotero_item TEXT DEFAULT '',
            zotero_attachment TEXT DEFAULT '', source TEXT DEFAULT '', detail TEXT DEFAULT '',
            updated REAL DEFAULT 0
        )""")
        self.db.commit()
        self.lock = sqlite3.connect(root / "execution.sqlite3", timeout=0)
        try:
            self.lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError:
            raise PipelineError("Une autre instance du programme est déjà active.") from None

    def register(self, paper):
        self.db.execute("""INSERT INTO papers(pid,payload) VALUES(?,?)
            ON CONFLICT(pid) DO UPDATE SET payload=excluded.payload""",
                        (paper.pid, json.dumps(asdict(paper), ensure_ascii=False)))
        self.db.commit()

    def get(self, pid):
        return dict(self.db.execute("SELECT * FROM papers WHERE pid=?", (pid,)).fetchone())

    def set(self, pid, **fields):
        valid = {"status", "drive_id", "drive_md5", "zotero_item", "zotero_attachment", "source", "detail"}
        if not fields.keys() <= valid:
            raise ValueError("Invalid progress field")
        fields["updated"] = time.time()
        self.db.execute("UPDATE papers SET " + ",".join(k + "=?" for k in fields) + " WHERE pid=?",
                        (*fields.values(), pid))
        self.db.commit()

    def report(self, papers):
        rows = [self.get(p.pid) for p in papers]
        columns = ["Statut", "Titre", "DOI", "Date", "Thèmes", "Lien article", "Notion",
                   "Source PDF", "Drive", "Zotero item", "Zotero pièce jointe", "Motif", "Nom de fichier attendu"]
        def csv_bytes(selected):
            stream = io.StringIO(newline="")
            w = csv.writer(stream)
            w.writerow(columns)
            for phase in selected:
                p = Paper(**json.loads(phase["payload"]))
                url = "https://doi.org/" + p.doi if p.doi else p.url
                values = [phase["status"], p.title, p.doi, p.date, " ; ".join(p.themes), url, p.notion_url,
                          phase["source"], phase["drive_id"],
                          phase["zotero_item"], phase["zotero_attachment"], phase["detail"], p.filename]
                w.writerow(["'" + str(v) if str(v).startswith(("=", "+", "-", "@")) else v for v in values])
            return stream.getvalue().encode("utf-8-sig")
        reports = {
            "progression.csv": csv_bytes(rows),
            "PDF_introuvables.csv": csv_bytes([x for x in rows if x["status"] in {"missing", "ambiguous"} and not x["drive_id"]]),
            "Correspondance_Zotero_Drive.csv": csv_bytes([x for x in rows if x["drive_id"] and x["zotero_item"]]),
            "Zotero_a_completer.csv": csv_bytes([x for x in rows if x["status"] in {"zotero_pending", "metadata_done"}]),
            "Erreurs_a_reessayer.csv": csv_bytes([x for x in rows if x["status"] == "error"]),
        }
        local = self.root / "rapports"
        for name, data in reports.items():
            write_atomic(local / name, data)
        return reports


def item_doi(data):
    direct = norm_doi(data.get("DOI"))
    if direct:
        return direct
    extra = re.search(r"(?im)^\s*DOI\s*:\s*(\S+)", data.get("extra", ""))
    return norm_doi(extra.group(1)) if extra else ""


def exact_item(paper, items):
    """Match DOI first, then exact normalized title and compatible year.
    Refuse ambiguous existing references instead of guessing or overwriting.
    """
    doi_matches = [i for i in items if paper.doi and item_doi(i.get("data", {})) == paper.doi]
    if len(doi_matches) > 1:
        raise Ambiguous("Plusieurs références Zotero ont ce DOI.")
    if doi_matches:
        return doi_matches[0]
    matches = []
    conflicting = False
    for i in items:
        d = i.get("data", {})
        if same_title(paper.title, d.get("title", "")) and compatible_year(paper.year, year_of(d.get("date"))):
            if paper.doi and item_doi(d) and paper.doi != item_doi(d):
                conflicting = True
                continue
            matches.append(i)
    if conflicting or len(matches) > 1:
        raise Ambiguous("Références Zotero ambiguës (titre commun, DOI ou doublons).")
    return matches[0] if matches else None


def zotero_create_key(result):
    obj = (result.get("successful") or {}).get("0")
    if isinstance(obj, dict):
        key = obj.get("key") or obj.get("data", {}).get("key")
    else:
        key = obj
    if not key:
        key = (result.get("success") or {}).get("0")
    if not key_ok(key):
        raise PipelineError("Zotero: création non confirmée. Relancer après vérification.")
    return key


class ZoteroClient:
    def __init__(self, token, apply, collection_name):
        self.headers = {"Zotero-API-Key": token, "Zotero-API-Version": "3"}
        key_info = self.get("/keys/current")
        uid = key_info.get("userID")
        if type(uid) is not int or uid <= 0:
            raise PipelineError("Zotero: identifiant utilisateur introuvable.")
        self.prefix = f"/users/{uid}"
        self.user_id = uid
        access = key_info.get("access", {}).get("user", {})
        if not access.get("library") or (apply and not access.get("write")):
            raise PipelineError("Zotero: clé d'accès à la bibliothèque personnelle avec écriture requise pour --apply.")
        self.storage_blocked = False
        self.collection_name = collection_name
        self.items = []
        self.collections = []
        self.refresh()

    def get(self, route):
        return json_request("GET", ZOTERO + route, "Zotero", self.headers, read=True)

    def pages(self, route):
        for start in range(0, 100000, 100):
            separator = "&" if "?" in route else "?"
            batch = self.get(route + separator + urlencode({"limit":100, "start":start}))
            if not isinstance(batch, list):
                raise PipelineError("Zotero: réponse de liste inattendue.")
            yield from batch
            if len(batch) < 100:
                return
            time.sleep(0.2)
        raise PipelineError("Zotero: pagination excessive.")

    def refresh(self):
        self.items = [i for i in self.pages(self.prefix + "/items/top")
                      if i.get("data", {}).get("itemType") not in {"attachment", "note", "annotation"}]
        self.collections = list(self.pages(self.prefix + "/collections"))

    def get_item(self, key):
        if not key_ok(key):
            raise PipelineError("Clé item Zotero invalide.")
        return self.get(f"{self.prefix}/items/{key}")

    def create(self, endpoint, data):
        headers = dict(self.headers, **{"Zotero-Write-Token": uuid.uuid4().hex})
        response = json_request("POST", ZOTERO + self.prefix + endpoint, "Zotero (création)", headers, [data])
        return zotero_create_key(response)

    def collection(self, name, parent=None):
        def match(c):
            d = c.get("data", {})
            return same_title(d.get("name", ""), name) and (d.get("parentCollection") or None) == parent
        matches = [c for c in self.collections if match(c)]
        if len(matches) > 1:
            raise Ambiguous("Collections Zotero ambiguës : " + name)
        if matches:
            return matches[0]["key"]
        key = self.create("/collections", {"name": name, "parentCollection": parent or False})
        self.collections.append({"key":key, "data":{"name":name, "parentCollection":parent or False}})
        return key

    def memberships(self, paper):
        root = self.collection(self.collection_name)
        themes = paper.themes or ["Sans thème"]
        return sorted(set([root] + [self.collection(t, root) for t in themes]))

    def add_memberships(self, item, keys):
        item = self.get_item(item["key"])
        previous = item["data"].get("collections", [])
        merged = sorted(set(previous) | set(keys))
        if set(merged) == set(previous):
            return item
        headers = dict(self.headers, **{"If-Unmodified-Since-Version":str(item["version"])})
        json_request("PATCH", ZOTERO + f"{self.prefix}/items/{item['key']}", "Zotero (collections)", headers,
                     {"collections":merged})
        return self.get_item(item["key"])

    def parent(self, paper, metadata, item):
        memberships = self.memberships(paper)
        if item:
            # Preserve the existing item, notes, metadata and original collections.
            return self.add_memberships(item, memberships)
        typ = metadata.get("type", "")
        ptype = paper.publication_type.casefold()
        item_type = {
            "journal-article":"journalArticle", "proceedings-article":"conferencePaper",
            "posted-content":"preprint", "book":"book", "book-chapter":"bookSection", "report":"report",
        }.get(typ, {"revue":"journalArticle","conférence":"conferencePaper","preprint":"preprint"}.get(ptype, "document"))
        template = self.get("/items/new?" + urlencode({"itemType": item_type}))
        template["title"] = paper.title
        template["collections"] = memberships
        template["tags"] = [{"tag":AUTO_TAG}] + [{"tag":t} for t in paper.themes]
        values = {
            "url": "https://doi.org/" + paper.doi if paper.doi else paper.url,
            "date": paper.date,
            "DOI": paper.doi,
            "publicationTitle": (metadata.get("container-title") or [""])[0],
            "proceedingsTitle": (metadata.get("container-title") or [""])[0],
            "bookTitle": (metadata.get("container-title") or [""])[0],
            "volume": metadata.get("volume", ""), "issue": metadata.get("issue", ""),
            "pages": metadata.get("page", ""), "publisher": metadata.get("publisher", ""),
            "ISSN": (metadata.get("ISSN") or [""])[0],
        }
        for k, v in values.items():
            if k in template and v:
                template[k] = str(v)
        if paper.doi and "DOI" not in template and "extra" in template:
            template["extra"] = "DOI: " + paper.doi
        creators = []
        for author in metadata.get("author", []):
            if author.get("family"):
                creators.append({"creatorType":"author", "firstName":author.get("given", ""),
                                 "lastName":author["family"]})
            elif author.get("name"):
                creators.append({"creatorType":"author", "name":author["name"]})
        if not creators:
            # Fallback from Notion. Keep compound names intact instead of guessing surnames.
            creators = [{"creatorType":"author", "name":s.strip()} for s in re.split(r"[,;]", paper.authors) if s.strip()]
        if "creators" in template and creators:
            template["creators"] = creators
        key = self.create("/items", template)
        result = self.get_item(key)
        self.items.append(result)
        return result

    def attachments(self, item):
        if not item:
            return []
        return [a for a in self.pages(f"{self.prefix}/items/{item['key']}/children")
                if a.get("data", {}).get("itemType") == "attachment"
                and a["data"].get("contentType") == "application/pdf"]

    def file(self, attachment):
        key = attachment["key"]
        if not key_ok(key):
            raise PipelineError("Clé de pièce jointe Zotero invalide.")
        url = ZOTERO + f"{self.prefix}/items/{key}/file"
        req = Request(url, headers=self.headers)
        try:
            try:
                response = HTTP.open(req, timeout=60)
            except HTTPError as exc:
                if exc.code not in (301,302,303,307,308) or not exc.headers.get("Location"):
                    raise
                location = urljoin(url, exc.headers["Location"])
                # No Zotero credentials to the storage host.
                data = download_public(location, "VeilleScientifiquePDF/1.0")
                declared = attachment.get("data", {}).get("md5")
                if declared and md5(data) != declared:
                    raise PipelineError("Fichier Zotero: checksum différent (synchronisation en cours).")
                return data
            with response:
                data = response.read(MAX_PDF + 1)
        except HTTPError as exc:
            raise ApiError("Zotero (PDF existant)", exc.code) from None
        except (URLError, TimeoutError, OSError):
            raise PipelineError("Zotero: téléchargement interrompu.") from None
        if len(data) > MAX_PDF:
            raise PipelineError("Fichier Zotero supérieur à 50 Mio.")
        declared = attachment.get("data", {}).get("md5")
        if declared and md5(data) != declared:
            raise PipelineError("Fichier Zotero : checksum différent.")
        return data

    @staticmethod
    def owned_pending(attachment, filename):
        d = attachment.get("data", {})
        return (d.get("linkMode") in {"imported_file","imported_url"}
                and not d.get("md5") and d.get("filename") == filename
                and AUTO_TAG in {t.get("tag") for t in d.get("tags", [])})

    def attach(self, parent, filename, data, attachments):
        if self.storage_blocked:
            raise PipelineError("Quota ou droits Zotero : upload suspendu pour cette exécution.")
        resumable = [a for a in attachments if self.owned_pending(a, filename)]
        others = [a for a in attachments if a.get("data", {}).get("linkMode") in
                  {"imported_file", "imported_url", "linked_file"} and a not in resumable]
        if others:
            raise Ambiguous("Une autre pièce jointe PDF existe déjà ; contrôle manuel nécessaire.")
        if len(resumable) > 1:
            raise Ambiguous("Plusieurs pièces jointes incomplètes ; contrôle manuel nécessaire.")
        if resumable:
            key = resumable[0]["key"]
        else:
            template = self.get("/items/new?itemType=attachment&linkMode=imported_file")
            template.update({"parentItem":parent["key"],"title":"Full Text PDF",
                             "linkMode":"imported_file","contentType":"application/pdf","filename":filename,
                             "tags":[{"tag":AUTO_TAG}],"md5":None,"mtime":None})
            key = self.create("/items", template)
        url = ZOTERO + f"{self.prefix}/items/{key}/file"
        headers = dict(self.headers, **{"Content-Type":"application/x-www-form-urlencoded","If-None-Match":"*"})
        checksum = md5(data)
        form = urlencode({"md5":checksum, "filename":filename, "filesize":len(data), "mtime":int(time.time()*1000)}).encode()
        raw, _ = request("POST", url, "Zotero (autorisation upload)", headers, form)
        auth = json.loads(raw)
        if not auth.get("exists"):
            storage_url = auth["url"]
            public_https(storage_url)
            body = auth["prefix"].encode("utf-8") + data + auth["suffix"].encode("utf-8")
            # Send the multipart body to the authorized storage service only.
            request("POST", storage_url, "Stockage Zotero", {"Content-Type":auth["contentType"]}, body)
            request("POST", url, "Zotero (enregistrement upload)", headers, urlencode({"upload":auth["uploadKey"]}).encode())
        confirmed = self.get_item(key)
        if confirmed.get("data", {}).get("md5") != checksum:
            raise PipelineError("Zotero: checksum final non confirmé.")
        return key


class DriveClient:
    """Archive in a folder synchronized by Google Drive for desktop.

    Only local writes and readback are verified. The desktop app handles cloud
    synchronization separately, and this program cannot inspect sharing or upload status.
    """
    def __init__(self, base, folder_name):
        self.base = base.expanduser().resolve()
        if not self.base.is_dir():
            raise LocalDriveError("Le dossier Google Drive sélectionné n'existe pas. Ouvrir Google Drive pour ordinateur, puis vérifier le chemin.")
        if not folder_name or Path(folder_name).name != folder_name or folder_name in {".", ".."} or any(c in folder_name for c in "/\\:"):
            raise LocalDriveError("Le nom du dossier de veille doit être un nom simple.")
        self.root = self.base / folder_name
        repo = Path(__file__).resolve().parent.parent
        if self.root.is_relative_to(repo):
            raise LocalDriveError("Le dossier PDF ne doit pas se trouver dans le dépôt Git.")
        self.pdf_folder = self.root / "PDF"
        self.manual_folder = self.root / "À traiter manuellement"
        self.root_id = "local:" + str(self.root)
        try:
            for folder in (self.root, self.pdf_folder, self.manual_folder):
                if folder.is_symlink():
                    raise LocalDriveError("Le dossier de veille ne doit pas être un lien symbolique.")
                folder.mkdir(exist_ok=True)
        except OSError as exc:
            raise LocalDriveError("Impossible de créer les dossiers Google Drive (" + type(exc).__name__ + ").") from None
        self.refresh()

    def check_dirs(self):
        for folder in (self.base, self.root, self.pdf_folder, self.manual_folder):
            if not folder.is_dir() or folder.is_symlink():
                raise LocalDriveError("Le dossier Google Drive est indisponible : vérifier que l'application est ouverte et reconnectée.")

    def refresh(self):
        self.check_dirs()
        self.by_id = {}
        self.by_stem = {}
        try:
            for path in self.pdf_folder.iterdir():
                match = re.fullmatch(r"(.+) - ([0-9a-f]{10})\.pdf", path.name, re.I)
                if match:
                    self.by_id.setdefault(match[2].lower(), []).append(path)
                    self.by_stem.setdefault(match[1].casefold(), []).append(path)
        except OSError as exc:
            raise LocalDriveError("Impossible de lire le dossier Google Drive (" + type(exc).__name__ + ").") from None

    def info(self, path):
        self.check_dirs()
        if path.parent != self.pdf_folder or path.is_symlink() or not path.is_file():
            raise LocalDriveError("Le PDF de destination n'est pas un fichier ordinaire.")
        try:
            with path.open("rb") as stream:
                data = stream.read(MAX_PDF + 1)
        except OSError as exc:
            raise LocalDriveError("PDF local illisible (" + type(exc).__name__ + ").") from None
        if len(data) > MAX_PDF:
            raise PipelineError("Le PDF présent dans Google Drive dépasse 50 Mio.")
        return {"id": "PDF/" + path.name, "name": path.name, "md5Checksum": md5(data), "size": len(data)}

    def match(self, paper):
        self.check_dirs()
        ids = {paper.pid[:10]}
        # A reference without DOI can later acquire one in Notion.
        if paper.doi:
            old = Paper(**asdict(paper))
            old.doi = ""
            ids.add(old.pid[:10])
        matches = {path for key in ids for path in self.by_id.get(key, [])}
        direct = self.pdf_folder / paper.filename
        if direct.exists() or direct.is_symlink():
            matches.add(direct)
        stem = paper.filename.rsplit(" - ", 1)[0].casefold()
        similar = set(self.by_stem.get(stem, []))
        if similar - matches:
            raise Ambiguous("Un PDF au titre similaire mais à l'identifiant différent existe dans Drive ; contrôle manuel.")
        if len(matches) > 1:
            raise Ambiguous("Plusieurs PDF correspondants dans le dossier Google Drive.")
        return self.info(next(iter(matches))) if matches else None

    def download(self, file):
        path = self.pdf_folder / file["name"]
        info = self.info(path)
        if info["md5Checksum"] != file["md5Checksum"]:
            raise Ambiguous("Le PDF dans Drive a été modifié ; aucune copie remplacée.")
        try:
            with path.open("rb") as stream:
                data = stream.read(MAX_PDF + 1)
        except OSError as exc:
            raise LocalDriveError("PDF local illisible (" + type(exc).__name__ + ").") from None
        if len(data) > MAX_PDF or md5(data) != info["md5Checksum"]:
            raise Ambiguous("Le contenu du PDF dans Drive n'a pas pu être confirmé.")
        return data

    def pdf(self, paper, data):
        existing = self.match(paper)
        checksum = md5(data)
        if existing:
            if existing["md5Checksum"] != checksum:
                raise Ambiguous("Drive et la source contiennent des versions différentes. Aucun écrasement.")
            return existing
        path = self.pdf_folder / paper.filename
        try:
            # Exclusive creation: never overwrite a file even if Drive creates it concurrently.
            with path.open("xb") as stream:
                try:
                    stream.write(data)
                    stream.flush()
                except BaseException:
                    # An interrupted partial write is not treated as a successful PDF.
                    stream.close()
                    try:
                        path.unlink()
                    except OSError:
                        pass
                    raise
        except FileExistsError:
            raise Ambiguous("Un PDF est apparu dans Drive pendant la copie ; relancer pour le vérifier.") from None
        except OSError as exc:
            raise LocalDriveError("Écriture Google Drive impossible (" + type(exc).__name__ + "). Vérifier l'espace disponible et la synchronisation.") from None
        confirmed = self.info(path)
        if confirmed["md5Checksum"] != checksum:
            raise LocalDriveError("La copie locale du PDF n'a pas été confirmée.")
        self.by_id.setdefault(paper.pid[:10], []).append(path)
        self.by_stem.setdefault(path.name.rsplit(" - ", 1)[0].casefold(), []).append(path)
        return confirmed

    def reports(self, reports):
        self.check_dirs()
        for name, data in reports.items():
            parent = self.root if name in {"progression.csv", "Correspondance_Zotero_Drive.csv"} else self.manual_folder
            path = parent / name
            if path.is_symlink():
                raise LocalDriveError("Le rapport est un lien symbolique ; aucune écriture.")
            try:
                write_atomic(path, data)
            except OSError as exc:
                raise LocalDriveError("Rapport Drive non copié (" + type(exc).__name__ + ").") from None


def transient(detail):
    return any(s in detail.casefold() for s in ("réseau", "délai", "http 429", "http 500",
                                                "http 502", "http 503", "http 504"))


def existing_zotero_pdf(zotero, item, paper):
    attachments = zotero.attachments(item)
    problem = ""
    for att in attachments:
        d = att.get("data", {})
        if d.get("linkMode") not in {"imported_file","imported_url"} or not d.get("md5"):
            continue
        try:
            data = zotero.file(att)
            valid, reason = validate_pdf(data, paper)
            if valid:
                return data, att, attachments, ""
            problem = reason
        except PipelineError as exc:
            problem = str(exc)
    return None, None, attachments, problem


def process(paper, state, resolver, zotero, drive, manual_dir, upload_zotero_pdfs=False):
    pid = paper.pid
    row = state.get(pid)
    details = []
    # Resolve DOI and bibliographic metadata without changing the stable Notion work key.
    metadata = resolver.crossref(paper)
    target = Paper(**asdict(paper))
    if not target.doi:
        target.doi = norm_doi(metadata.get("DOI"))
    try:
        item = exact_item(target, zotero.items)
        zotero_conflict = ""
    except Ambiguous as exc:
        item, zotero_conflict = None, str(exc)

    # Reuse an attachment already present in Zotero, or a previous upload to Drive.
    zotero_data, zotero_att, attachments, existing_problem = existing_zotero_pdf(zotero, item, target)
    drive_file = drive.match(paper)
    data = None
    source = row["source"]
    if drive_file:
        data = drive.download(drive_file)
        valid, reason = validate_pdf(data, target)
        if not valid:
            raise Ambiguous("Le PDF déjà archivé sur Drive ne correspond pas à la référence.")
        source = source or "Google Drive (reprise)"
    elif zotero_data:
        data, source = zotero_data, "Zotero (PDF existant)"
    manual = manual_dir / paper.filename
    if data is None and manual.is_file():
        if manual.stat().st_size <= MAX_PDF:
            candidate = manual.read_bytes()
            valid, reason = validate_pdf(candidate, target)
            if valid:
                data, source = candidate, "Ajout manuel"
            else:
                details.append("Fichier manuel : " + reason)
        else:
            details.append("Fichier manuel supérieur à 50 Mio.")
    if data is None:
        data, source, reason = resolver.find(target, metadata)
        if data is None:
            detail = "; ".join(details + ([existing_problem] if existing_problem else []) + [reason])
            state.set(pid, status="error" if transient(detail) else "missing", detail=detail)
            return
    # In any case the Drive copy must be verified before touching Zotero.
    if not drive_file:
        drive_file = drive.pdf(paper, data)
    state.set(pid, status="zotero_pending", drive_id=drive_file["id"],
              drive_md5=drive_file["md5Checksum"], source=source, detail="")
    if zotero_conflict:
        state.set(pid, status="zotero_pending", detail=zotero_conflict)
        return
    different_versions = bool(zotero_data and md5(zotero_data) != md5(data))
    if different_versions and upload_zotero_pdfs:
        state.set(pid, status="zotero_pending", zotero_item=item["key"],
                  zotero_attachment=zotero_att["key"],
                  detail="Drive et Zotero possèdent deux versions différentes ; aucun fichier remplacé.")
        return
    try:
        parent = zotero.parent(target, metadata, item)
        state.set(pid, zotero_item=parent["key"])
        if zotero_att and not different_versions:
            state.set(pid, status="done", zotero_attachment=zotero_att["key"], detail="PDF existant réutilisé")
            return
        if not upload_zotero_pdfs:
            # Intentional completion: the user archives the actual PDF in Drive
            # and retains bibliographic metadata in Zotero. No attachment creation
            # or binary upload, and no existing attachment is modified.
            detail = "Métadonnées Zotero confirmées ; PDF archivé dans Drive uniquement."
            if different_versions:
                detail += " Une autre version existe dans Zotero ; aucune pièce jointe modifiée."
            state.set(pid, status="metadata_done", zotero_attachment=zotero_att["key"] if zotero_att else "",
                      detail=detail)
            return
        attachments = zotero.attachments(parent)
        key = zotero.attach(parent, paper.filename, data, attachments)
        state.set(pid, status="done", zotero_attachment=key, detail="PDF confirmé dans le dossier Drive local et Zotero Web ; synchronisation Drive à vérifier")
    except ApiError as exc:
        if exc.status in (403, 413):
            zotero.storage_blocked = True
        detail = str(exc) + (" — quota de stockage Zotero insuffisant ; PDF conservé dans Drive." if exc.status == 413 else "")
        state.set(pid, status="zotero_pending", detail=detail)
    except PipelineError as exc:
        state.set(pid, status="zotero_pending", detail=str(exc))


def counts(state, papers):
    result = {}
    for p in papers:
        status = state.get(p.pid)["status"]
        result[status] = result.get(status, 0) + 1
    return result


def sync_reports(state, papers, drive=None):
    reports = state.report(papers)
    if drive:
        try:
            drive.reports(reports)
        except PipelineError as exc:
            print("Rapports à jour localement, copie Drive à réessayer :", exc, flush=True)


def bind_accounts(state, source, zotero, drive):
    target = {"notion":str(uuid.UUID(source)), "zotero_user":zotero.user_id, "drive_root":drive.root_id}
    path = state.root / "comptes.json"
    if path.exists():
        if json.loads(path.read_text(encoding="utf-8")) != target:
            raise PipelineError("Le dossier d'état appartient à une autre combinaison de comptes. Utiliser --state-dir distinct.")
    else:
        write_atomic(path, json.dumps(target).encode())


def main():
    parser = argparse.ArgumentParser(description="Récupération des PDF Notion -> Google Drive + Zotero.")
    parser.add_argument("--apply", action="store_true", help="Autorise les écritures Drive/Zotero. Sans option : aperçu en lecture seule.")
    parser.add_argument("--limit", type=int, default=0, help="Nombre maximum de références à essayer par passage (0 = toutes).")
    parser.add_argument("--watch", type=int, default=0, metavar="SECONDES", help="Relire Notion périodiquement (minimum 600 s).")
    parser.add_argument("--retry-missing", action="store_true", help="Retenter les références sans PDF déjà recherchées.")
    parser.add_argument("--recheck", action="store_true", help="Recontrôler aussi les références terminées.")
    parser.add_argument("--upload-zotero-pdfs", action="store_true",
                        help="Optionnel : joindre aussi les PDF à Zotero Web (nécessite un quota suffisant). Par défaut : métadonnées Zotero et PDF dans Drive uniquement.")
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE, help="Stockage privé local (hors Git et Drive).")
    parser.add_argument("--drive-dir", type=Path, help="Chemin du dossier Mon Drive déjà synchronisé par Google Drive pour ordinateur.")
    parser.add_argument("--manual-dir", type=Path, help="Répertoire local des PDF ajoutés manuellement avec le nom du rapport.")
    parser.add_argument("--notion-source", help="Identifiant du DATA SOURCE Notion (et non de la base seule).")
    parser.add_argument("--drive-folder", default="Veille scientifique — PDF")
    parser.add_argument("--zotero-collection", default="Veille scientifique")
    args = parser.parse_args()
    if args.limit < 0 or args.watch < 0 or (args.watch and args.watch < 600) or (args.watch and not args.apply):
        parser.error("--limit >= 0 ; --watch >= 600 et nécessite --apply.")
    root = args.state_dir.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(root, 0o700)
    manual_dir = (args.manual_dir or root / "manuels").expanduser().resolve()

    notion_source = args.notion_source or setting("NOTION_DATA_SOURCE_ID", "Identifiant du data source Notion")
    if not notion_source:
        raise PipelineError("Data source Notion absent.")
    try:
        notion_source = str(uuid.UUID(notion_source))
    except ValueError:
        raise PipelineError("Identifiant de data source Notion invalide.") from None
    notion_token = secret("NOTION_TOKEN", "Clé de lecture Notion (saisie masquée)")
    zotero_key = secret("ZOTERO_WRITE_API_KEY", "Clé API Zotero (écriture requise en mode apply, saisie masquée)")
    # The preview performs no Drive authentication, external searches, or writes.
    papers = dedup_papers(list(notion_papers(notion_token, notion_source)))
    if not papers:
        raise PipelineError("Aucune référence Notion trouvée : vérifier la connexion et l'identifiant.")
    zotero = ZoteroClient(zotero_key, args.apply, args.zotero_collection)
    print(f"Notion : {len(papers)} travaux distincts après déduplication ; Zotero : {len(zotero.items)} références existantes.", flush=True)
    if not args.apply:
        matches = conflicts = 0
        for p in papers:
            try:
                matches += bool(exact_item(p, zotero.items))
            except Ambiguous:
                conflicts += 1
        print(f"Aperçu en lecture seule : {matches} références Zotero reconnues, {conflicts} ambiguës, "
              f"{len(papers)-matches-conflicts} non reconnues.")
        print("Aucun PDF téléchargé et aucune écriture Drive/Zotero. Pour lancer : --apply (tous), ou --apply --limit 10.")
        return

    email = setting("UNPAYWALL_EMAIL", "Adresse mail de contact pour Unpaywall/Crossref")
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise PipelineError("Adresse e-mail de contact invalide.")
    # OpenAlex is optional: avoids consuming paid API credits unless explicitly configured.
    oa_key = os.getenv("OPENALEX_API_KEY", "").strip()
    resolver = Resolver(email, oa_key)
    previous = root / "comptes.json"
    saved = ""
    if previous.is_file():
        saved_root = json.loads(previous.read_text(encoding="utf-8")).get("drive_root", "")
        if saved_root.startswith("local:"):
            saved = str(Path(saved_root[6:]).parent)
    selected = str(args.drive_dir) if args.drive_dir else setting(
        "GOOGLE_DRIVE_DIR", "Chemin du dossier Mon Drive sur ton ordinateur", saved)
    if not selected:
        raise PipelineError("Dossier Google Drive absent. Indiquer --drive-dir.")
    drive_base = Path(selected.strip().strip('"').strip("'")).expanduser().resolve()
    if root.is_relative_to(drive_base):
        raise LocalDriveError("Le dossier d'état doit être hors du dossier Google Drive.")
    state = State(root)
    try:
        manual_dir.mkdir(parents=True, exist_ok=True)
        drive = DriveClient(drive_base, args.drive_folder)
        bind_accounts(state, notion_source, zotero, drive)
    except BaseException:
        state.db.close()
        state.lock.close()
        raise
    print("Dossier Google Drive local : " + str(drive.root), flush=True)
    print("Mode Zotero : " + ("métadonnées et envoi des PDF" if args.upload_zotero_pdfs else "métadonnées uniquement ; aucune création/envoi de nouvelle pièce jointe PDF"), flush=True)
    print("Google Drive pour ordinateur synchronise ce dossier ; vérifier la fin de la synchronisation sur Drive Web.", flush=True)
    print("Rapports locaux : " + str(root / "rapports"), flush=True)
    first = True
    try:
        while True:
            if not first:
                refreshed_papers = dedup_papers(list(notion_papers(notion_token, notion_source)))
                if not refreshed_papers:
                    raise PipelineError("Notion ne renvoie plus de références ; arrêt sans effacer les rapports.")
                papers = refreshed_papers
                zotero.refresh()
                drive.refresh()
            first = False
            for paper in papers:
                state.register(paper)
            attempted = 0
            for index, paper in enumerate(papers, 1):
                row = state.get(paper.pid)
                local_manual = (manual_dir/paper.filename).is_file()
                if (row["status"] == "done" or (row["status"] == "metadata_done" and not args.upload_zotero_pdfs)) and not args.recheck:
                    continue
                if row["status"] == "missing" and not args.retry_missing and not local_manual:
                    continue
                if row["status"] == "ambiguous" and not args.recheck and not local_manual:
                    continue
                if args.watch and row["status"] in {"error","zotero_pending","missing"} and row["updated"] > time.time()-3600 and not local_manual:
                    continue
                if args.limit and attempted >= args.limit:
                    break
                attempted += 1
                print(f"[{index}/{len(papers)}] {paper.title[:110]}", flush=True)
                try:
                    process(paper, state, resolver, zotero, drive, manual_dir,
                            upload_zotero_pdfs=args.upload_zotero_pdfs)
                except Ambiguous as exc:
                    row = state.get(paper.pid)
                    phase = "zotero_pending" if row["drive_id"] else "ambiguous"
                    state.set(paper.pid, status=phase, detail=str(exc))
                except PipelineError as exc:
                    row = state.get(paper.pid)
                    state.set(paper.pid, status="zotero_pending" if row["drive_id"] else "error", detail=str(exc))
                    if isinstance(exc, LocalDriveError):
                        print("Drive indisponible : arrêt propre pour éviter des erreurs en série.", flush=True)
                        break
                except Exception as exc:
                    # No exception bodies in logs: they may contain authenticated URLs.
                    row = state.get(paper.pid)
                    state.set(paper.pid, status="zotero_pending" if row["drive_id"] else "error",
                              detail="Erreur technique : " + type(exc).__name__)
                result = state.get(paper.pid)
                print("   -> " + result["status"] + (" : " + result["detail"][:180] if result["detail"] else ""), flush=True)
                if attempted % 10 == 0:
                    sync_reports(state, papers, drive)
                time.sleep(0.7)
            sync_reports(state, papers, drive)
            print("Bilan :", json.dumps(counts(state, papers), ensure_ascii=False), flush=True)
            if not args.watch:
                break
            print(f"Prochaine vérification dans {args.watch} s. Ctrl+C pour arrêter.", flush=True)
            time.sleep(args.watch)
    except KeyboardInterrupt:
        print("\nArrêt demandé. Progression SQLite conservée.", flush=True)
        registered = {r[0] for r in state.db.execute("SELECT pid FROM papers")}
        sync_reports(state, [p for p in papers if p.pid in registered], drive)
    finally:
        state.db.close()
        state.lock.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nArrêt demandé.")
        sys.exit(130)
    except PipelineError as exc:
        print("ERREUR : " + str(exc), file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print("ERREUR TECHNIQUE : " + type(exc).__name__, file=sys.stderr)
        sys.exit(1)
