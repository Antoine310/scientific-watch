#!/usr/bin/env python3
"""Build a compact, read-only deduplication index from tracked watch data."""
import hashlib
import json
from pathlib import Path

DATA = Path("data")
OUT = DATA / "chatgpt_dedup_index.json"
CACHE = DATA / "article_cache.json"
PRIMARY = DATA / "history_records.json"
SECONDARY = DATA / "history_secondary_records.json"
STATE = DATA / "chatgpt_ingest_state.json"

def read(path):
    raw = path.read_bytes()
    sha = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
    return json.loads(raw), sha

def main():
    sources, rows, counts = {}, set(), {}
    def load(path):
        value, sha = read(path)
        sources[path.as_posix()] = sha
        return value
    def add(key, row, status):
        if not isinstance(row, dict):
            raise ValueError("Invalid record")
        title = str(row.get("title") or "")
        doi = str(row.get("doi") or "")
        arxiv = str(row.get("arxiv") or row.get("arxiv_id") or "")
        url = str(row.get("url") or row.get("source") or "")
        # Keep identifiers present in URLs, not arbitrary source links.
        link = url if any(h in url.lower() for h in ("arxiv.org/", "doi.org/")) else ""
        entry = [str(key), title, str(status), doi, arxiv, link]
        while entry and not entry[-1]:
            entry.pop()
        rows.add(tuple(entry))
    cache = load(CACHE)["articles"]
    primary, secondary, state = load(PRIMARY), load(SECONDARY), load(STATE)
    for name, records in (("cache", cache), ("primary", primary), ("secondary", secondary), ("published", state["published"])):
        if not isinstance(records, dict):
            raise ValueError("Invalid archive: " + name)
        counts[name] = len(records)
        for key, row in records.items():
            add(key, row, row.get("status", "published") if name == "cache" else "published")
    counts["pending_lots"] = 0
    for path in sorted(Path("inbox/chatgpt").glob("*.json")):
        batch = load(path)
        if path.as_posix() not in state["processed"]:
            counts["pending_lots"] += 1
        for row in batch["articles"]:
            add("", row, "submitted")
    index = {"version": 1, "columns": ["key", "title", "status", "doi", "arxiv", "identifier_url"],
             "sources": sources, "counts": counts, "entries": sorted(rows)}
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(index, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(OUT)
    print(f"Dedup index: {len(rows)} rows; {OUT.stat().st_size} bytes")

if __name__ == "__main__":
    main()
