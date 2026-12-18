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
import time
import unicodedata
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

NOTION = "https://api.notion.com/v1"
ZOTERO = "https://api.zotero.org"
MAX_PDF = 50 * 1024 * 1024
SCOPE = ["https://www.googleapis.com/auth/drive.file"]
AUTO_TAG = "veille-pdf-auto"
FOLDER_MIME = "application/vnd.google-apps.folder"
FIELDS = "id,name,md5Checksum,size,webViewLink,appProperties,mimeType"
DEFAULT_STATE = Path.home() / ".veille-pdf"


class PipelineError(Exception):
    """Sanitized, user-facing error."""


class ApiError(PipelineError):
    def __init__(self, service, status):
        self.service, self.status = service, status
        super().__init__(f"{service}: HTTP {status}")


class Ambiguous(PipelineError):
    pass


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
    temp = path.with_name(path.name + ".tmp")
    with temp.open("wb") as stream:
        if os.name != "nt":
            os.chmod(temp, 0o600)
        stream.write(data)
    os.replace(temp, path)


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
                url = urljoin(url, exc.headers["Location"])
                continue
            if exc.code == 429:
                wait_header(exc.headers)
            raise ApiError("Source PDF", exc.code) from None
        except (URLError, TimeoutError, OSError):
            raise PipelineError("Source PDF: réseau indisponible.") from None
    raise PipelineError("Trop de redirections.")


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


def validate_pdf(data, paper):
    if not data or len(data) > MAX_PDF or b"%PDF-" not in data[:1024]:
        return False, "signature PDF invalide"
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            return False, "PDF chiffré"
        sample = " ".join((reader.pages[n].extract_text() or "") for n in range(min(3, len(reader.pages))))
        meta_title = (reader.metadata.title or "") if reader.metadata else ""
        body = compact(sample)
        # Match title on the first pages, or exact DOI there. Metadata title alone is
        # insufficient when there is no extractable text.
        has_text = len(body) >= 100
        title_ok = len(compact(paper.title)) >= 15 and (compact(paper.title) in body or same_title(meta_title, paper.title))
        doi_ok = bool(paper.doi and compact(paper.doi) in body)
        if has_text and (title_ok or doi_ok):
            return True, f"{len(reader.pages)} pages"
        return False, "titre/DOI non confirmé sur les premières pages"
    except Exception:
        return False, "PDF illisible ou numérisé (contrôle manuel)"


def direct_candidates(paper):
    """Only direct PDF links and conventional public repository PDF endpoints."""
    urls = []
    u = paper.url.strip()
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
        doi = paper.doi or norm_doi(metadata.get("DOI"))
        if doi:
            try:
                reply = self.get("https://api.unpaywall.org/v2/" + quote(doi, safe="") +
                                 "?" + urlencode({"email": self.email}), "Unpaywall")
                locations = [reply.get("best_oa_location")] + (reply.get("oa_locations") or [])
                for loc in locations:
                    if loc and loc.get("url_for_pdf"):
                        urls.append((loc["url_for_pdf"], "Unpaywall"))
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
                        if loc and loc.get("is_oa") and loc.get("pdf_url"):
                            urls.append((loc["pdf_url"], "OpenAlex"))
            except PipelineError as exc:
                errors.append(str(exc))
        unique = {}
        for url, source in urls:
            if isinstance(url, str) and url.startswith("https://"):
                unique.setdefault(url, source)
        return list(unique.items()), errors

    def find(self, paper, metadata):
        candidates, errors = self.candidates(paper, metadata)
        assessment = Paper(**asdict(paper))
        if not assessment.doi:
            assessment.doi = norm_doi(metadata.get("DOI"))
        for url, source in candidates[:12]:
            try:
                self.pause()
                data = download_public(url, self.ua)
                ok, reason = validate_pdf(data, assessment)
                if ok:
                    # Only resolver name is retained; URLs can carry temporary secrets.
                    return data, source, reason
                errors.append(f"{source}: {reason}")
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
                          phase["source"], ("https://drive.google.com/open?id=" + phase["drive_id"]) if phase["drive_id"] else "",
                          phase["zotero_item"], phase["zotero_attachment"], phase["detail"], p.filename]
                w.writerow(["'" + str(v) if str(v).startswith(("=", "+", "-", "@")) else v for v in values])
            return stream.getvalue().encode("utf-8-sig")
        reports = {
            "progression.csv": csv_bytes(rows),
            "PDF_introuvables.csv": csv_bytes([x for x in rows if x["status"] in {"missing", "ambiguous"} and not x["drive_id"]]),
            "Zotero_a_completer.csv": csv_bytes([x for x in rows if x["status"] == "zotero_pending"]),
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
    def __init__(self, client_file, root, folder_name):
        try:
            from google.auth.transport.requests import Request as GoogleRequest
            from google.oauth2.credentials import Credentials
            from google_auth_oauthlib.flow import InstalledAppFlow
            from googleapiclient.discovery import build
            from googleapiclient.http import MediaIoBaseUpload
            from google.auth.exceptions import RefreshError
        except ImportError:
            raise PipelineError("Installe les dépendances : python -m pip install -r requirements.txt") from None
        self.MediaIoBaseUpload = MediaIoBaseUpload
        token_path = root / "google-token.json"
        creds = None
        if token_path.exists():
            creds = Credentials.from_authorized_user_file(str(token_path), SCOPE)
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(GoogleRequest())
            except RefreshError:
                creds = None
        if not creds or not creds.valid or not creds.has_scopes(SCOPE):
            if not client_file.is_file():
                raise PipelineError("Fichier OAuth Google Desktop absent : " + str(client_file))
            flow = InstalledAppFlow.from_client_secrets_file(str(client_file), SCOPE)
            creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
        write_atomic(token_path, creds.to_json().encode())
        self.service = build("drive", "v3", credentials=creds, cache_discovery=False)
        self.files = self.service.files()
        self.root_id = self.folder("root", folder_name, None)
        self.pdf_folder = self.folder("pdf", "PDF", self.root_id)
        self.manual_folder = self.folder("manual", "À traiter manuellement", self.root_id)
        self.existing = {}
        self.refresh()

    def execute(self, req, read=False):
        try:
            return req.execute(num_retries=2 if read else 0)
        except Exception as exc:
            status = getattr(getattr(exc, "resp", None), "status", None)
            if status:
                raise ApiError("Google Drive", int(status)) from None
            raise PipelineError("Google Drive : requête interrompue (aucune relance aveugle).") from None

    def list(self, q):
        page = None
        while True:
            result = self.execute(self.files.list(q=q, spaces="drive", pageSize=100,
                       fields="nextPageToken,files(" + FIELDS + ",shared,trashed)", pageToken=page), read=True)
            yield from result.get("files", [])
            page = result.get("nextPageToken")
            if not page:
                break

    @staticmethod
    def safe_id(value):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", str(value)):
            raise PipelineError("Identifiant Google Drive invalide.")
        return value

    def folder(self, role, name, parent):
        q = "trashed = false and mimeType = '" + FOLDER_MIME + "' and appProperties has { key='veilleRole' and value='" + role + "' }"
        if parent:
            q += f" and '{self.safe_id(parent)}' in parents"
        matches = list(self.list(q))
        if len(matches) > 1:
            raise PipelineError("Google Drive : plusieurs dossiers gérés identiques. Vérification requise.")
        if matches:
            if matches[0].get("shared"):
                raise PipelineError("Le dossier Google Drive de veille est partagé. Utiliser un dossier privé.")
            return self.safe_id(matches[0]["id"])
        body = {"name":name, "mimeType":FOLDER_MIME, "parents":[parent or "root"],
                "appProperties":{"veilleRole":role}}
        file = self.execute(self.files.create(body=body, fields="id,shared"))
        if file.get("shared"):
            raise PipelineError("Le dossier de destination hérite d'un partage. Arrêt.")
        return self.safe_id(file["id"])

    def refresh(self):
        self.existing = {}
        for file in self.list(f"trashed = false and '{self.pdf_folder}' in parents"):
            prop = file.get("appProperties", {})
            if "paperKey" in prop:
                self.existing.setdefault(prop["paperKey"], []).append(file)

    @staticmethod
    def title_key(paper):
        return digest((compact(paper.title) + ":" + paper.year).encode())[:32]

    @staticmethod
    def doi_hash(paper):
        return digest(paper.doi.encode())[:32] if paper.doi else ""

    def match(self, paper):
        matches = self.existing.get(paper.pid, [])
        if not matches:
            matches = [f for files in self.existing.values() for f in files
                       if f.get("appProperties", {}).get("titleKey") == self.title_key(paper)]
            matches = [f for f in matches if not (self.doi_hash(paper)
                       and f["appProperties"].get("doiHash") and f["appProperties"]["doiHash"] != self.doi_hash(paper))]
        if len(matches) > 1:
            raise Ambiguous("Plusieurs PDF identiques dans le dossier Google Drive.")
        if matches and matches[0].get("shared"):
            raise PipelineError("PDF Google Drive partagé : aucune copie automatique.")
        return matches[0] if matches else None

    def download(self, file):
        if int(file.get("size", 0) or 0) > MAX_PDF:
            raise PipelineError("PDF déjà sur Drive supérieur à 50 Mio.")
        data = self.execute(self.files.get_media(fileId=file["id"]), read=True)
        if not isinstance(data, bytes) or len(data) > MAX_PDF or md5(data) != file.get("md5Checksum"):
            raise PipelineError("Google Drive : contenu non confirmé par son empreinte.")
        return data

    def pdf(self, paper, data):
        existing = self.match(paper)
        checksum = md5(data)
        if existing:
            if existing.get("md5Checksum") != checksum:
                raise Ambiguous("Drive et la source contiennent des versions différentes. Aucun écrasement.")
            return existing
        media = self.MediaIoBaseUpload(io.BytesIO(data), mimetype="application/pdf", chunksize=4*1024*1024, resumable=True)
        props = {"paperKey":paper.pid, "titleKey":self.title_key(paper)}
        if paper.doi:
            props["doiHash"] = self.doi_hash(paper)
        body = {"name":paper.filename,"parents":[self.pdf_folder],"appProperties":props}
        req = self.files.create(body=body, media_body=media, fields=FIELDS+",shared")
        result = None
        try:
            while result is None:
                _, result = req.next_chunk(num_retries=2)
        except Exception as exc:
            status = getattr(getattr(exc, "resp", None), "status", None)
            if status:
                raise ApiError("Google Drive", int(status)) from None
            raise PipelineError("Google Drive : upload interrompu ; la reprise vérifiera les fichiers existants.") from None
        if result.get("shared") or result.get("md5Checksum") != checksum or not result.get("id"):
            raise PipelineError("Google Drive : transfert non confirmé (partage ou checksum).")
        self.existing.setdefault(paper.pid, []).append(result)
        return result

    def reports(self, reports):
        for name, data in reports.items():
            parent = self.root_id if name == "progression.csv" else self.manual_folder
            marker = digest(name.encode())[:20]
            q = f"trashed = false and '{parent}' in parents and appProperties has {{ key='veilleReport' and value='{marker}' }}"
            matches = list(self.list(q))
            if len(matches) > 1 or any(f.get("shared") for f in matches):
                raise PipelineError("Rapport Google Drive ambigu ou partagé.")
            media = self.MediaIoBaseUpload(io.BytesIO(data), mimetype="text/csv", resumable=False)
            if matches:
                self.execute(self.files.update(fileId=matches[0]["id"], media_body=media, fields="id"))
            else:
                self.execute(self.files.create(body={"name":name,"parents":[parent],"appProperties":{"veilleReport":marker}},
                                              media_body=media,fields="id"))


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


def process(paper, state, resolver, zotero, drive, manual_dir):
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
    if zotero_data and md5(zotero_data) != md5(data):
        state.set(pid, status="zotero_pending", zotero_item=item["key"],
                  zotero_attachment=zotero_att["key"],
                  detail="Drive et Zotero possèdent deux versions différentes ; aucun fichier remplacé.")
        return
    try:
        parent = zotero.parent(target, metadata, item)
        state.set(pid, zotero_item=parent["key"])
        if zotero_att:
            state.set(pid, status="done", zotero_attachment=zotero_att["key"], detail="PDF existant réutilisé")
            return
        attachments = zotero.attachments(parent)
        key = zotero.attach(parent, paper.filename, data, attachments)
        state.set(pid, status="done", zotero_attachment=key, detail="PDF confirmé sur Drive et Zotero")
    except ApiError as exc:
        if exc.status in (403, 413):
            zotero.storage_blocked = True
        state.set(pid, status="zotero_pending", detail=str(exc))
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
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE, help="Stockage privé local (hors Git et Drive).")
    parser.add_argument("--google-client", type=Path, help="Chemin du JSON OAuth Google Desktop (par défaut : état/google-client.json).")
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
    state = State(root)
    manual_dir.mkdir(parents=True, exist_ok=True)
    drive = DriveClient((args.google_client or root/"google-client.json").expanduser(), root, args.drive_folder)
    bind_accounts(state, notion_source, zotero, drive)
    print("Dossier privé Drive : https://drive.google.com/drive/folders/" + drive.root_id, flush=True)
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
                if row["status"] == "done" and not args.recheck:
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
                    process(paper, state, resolver, zotero, drive, manual_dir)
                except Ambiguous as exc:
                    row = state.get(paper.pid)
                    phase = "zotero_pending" if row["drive_id"] else "ambiguous"
                    state.set(paper.pid, status=phase, detail=str(exc))
                except PipelineError as exc:
                    row = state.get(paper.pid)
                    state.set(paper.pid, status="zotero_pending" if row["drive_id"] else "error", detail=str(exc))
                    if isinstance(exc, ApiError) and exc.service == "Google Drive" and exc.status in (401,403,429):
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
