#!/usr/bin/env python3
"""Build a strict public-domain sermon supplement for Scriptorium Batch 029."""
from __future__ import annotations

import argparse
import concurrent.futures
import html
import json
import re
import sys
import time
import zipfile
from collections import defaultdict
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import build_gutenberg_batch025 as builder

BASE = "https://thesermonarchive.org/wp-json/tsa/v1"
HEADERS = [
    "Title", "Author", "Date", "Translator", "Editor",
    "Source Edition", "Source URL", "Description",
    "Rights Status", "Rights Notes",
]
MIN_WORDS = 1200
MAX_PER_AUTHOR = 2

BLOCK_TAGS = {
    "p", "div", "section", "article", "blockquote", "h1", "h2", "h3",
    "h4", "h5", "li", "br", "tr", "td", "th", "pre",
}
SKIP_SOURCE_MARKERS = (
    "creative commons", "cc by", "cc-by", "cc by-sa", "cc by-nc",
    "cc-by-sa", "cc-by-nc", "wikisource", "proofreadpage quality 1",
    "not yet marked proofread", "unproofread", "scanned from",
    "scanned by", "ocr", "optical character recognition",
    "image-scanned", "page images", "internet archive scan",
)
SKIP_URL_MARKERS = (
    "wikisource.org", "archive.org", ".pdf", "scan", "ocr",
)

def get_session() -> requests.Session:
    s = requests.Session()
    retry = Retry(
        total=3, connect=3, read=3, backoff_factor=0.8,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET"]),
    )
    s.mount("https://", HTTPAdapter(max_retries=retry, pool_connections=12, pool_maxsize=12))
    s.headers.update({"User-Agent": "ScriptoriumReadingRoomBatch029/1.0"})
    return s

def get_session() -> requests.Session:
    s = requests.Session()
    retry = Retry(
        total=6, connect=6, read=3, backoff_factor=1.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET"]),
        respect_retry_after_header=True,
    )
    s.mount("https://", HTTPAdapter(max_retries=retry, pool_connections=12, pool_maxsize=12))
    s.headers.update({"User-Agent":"ScriptoriumReadingRoomBatch029/1.0"})
    return s

SESSION = get_session()

def get_json(url: str, timeout=(20, 60)) -> Any:
    response = SESSION.get(url, timeout=timeout)
    response.raise_for_status()
    return response.json()

def words(text: str) -> int:
    return len(re.findall(r"\b[\w’'-]+\b", text, flags=re.UNICODE))

class ProseExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        attrs_map = dict(attrs)
        classes = (attrs_map.get("class") or "").casefold()
        if tag in {"script", "style", "noscript"} or "footnote" in classes or "page-number" in classes:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if tag == "span" and ("pb" in classes or "pagebreak" in classes):
            return
        if tag in BLOCK_TAGS:
            self.parts.append("\n\n" if tag not in {"br"} else "\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript"}:
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if self.skip_depth:
            return
        if tag in BLOCK_TAGS:
            self.parts.append("\n\n" if tag not in {"br"} else "\n")

    def handle_data(self, data: str) -> None:
        if not self.skip_depth:
            self.parts.append(data)

def extract_text(fragment: str) -> str:
    parser = ProseExtractor()
    parser.feed(fragment or "")
    raw = html.unescape("".join(parser.parts))
    raw = raw.replace("\r\n", "\n").replace("\r", "\n").replace("\u00ad", "")
    raw = raw.replace("\xa0", " ")
    raw = re.sub(r"[ \t]+", " ", raw)
    paragraphs = []
    for item in re.split(r"\n\s*\n+", raw):
        lines = [re.sub(r"\s+", " ", line).strip() for line in item.splitlines() if line.strip()]
        if lines:
            paragraphs.append(" ".join(lines))
    text = "\n\n".join(paragraphs).strip()
    text = re.sub(r"(?im)^\s*(?:page|p\.)\s*\d+\s*$", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()

def validate_detail(detail: dict, item: dict) -> tuple[dict, str, int] | tuple[None, str, int]:
    title = str(detail.get("title") or item.get("title") or "").strip()
    author = str((detail.get("preacher") or {}).get("name") or (item.get("preacher") or {}).get("name") or "").strip()
    source = detail.get("source") or {}
    license_text = str(source.get("license") or "").strip()
    text_variants = detail.get("texts") or []
    if not title or not author:
        return None, "missing title or author", 0
    if not license_text or not re.search(r"\bpublic domain\b", license_text, re.I):
        return None, "source license does not explicitly say public domain", 0
    low_license = license_text.casefold()
    if any(x in low_license for x in ("creative commons", "cc by", "cc-by", "wikisource",
                                       "non-commercial", "noncommercial", "share alike")):
        return None, "electronic transcription has CC or other restrictive license", 0
    if str(detail.get("cleanup_level") or "").casefold() != "clean":
        return None, f"cleanup level not clean ({detail.get('cleanup_level')!r})", 0
    if not isinstance(text_variants, list) or not text_variants:
        return None, "no text variants", 0

    variant = next((x for x in text_variants
                    if isinstance(x, dict) and str(x.get("lang") or "").casefold() == "en"
                    and str(x.get("role") or "primary").casefold() == "primary"), None)
    if not variant:
        return None, "no English primary text variant", 0
    source_url = str(variant.get("source_url") or "").strip()
    if not source_url.startswith("https://"):
        return None, "missing upstream electronic source URL", 0
    low_url = source_url.casefold()
    if any(x in low_url for x in SKIP_URL_MARKERS):
        return None, "upstream source URL is scan, PDF, or Wikisource", 0
    if any(x in low_license for x in SKIP_SOURCE_MARKERS):
        return None, "source license/provenance flags scan, OCR, or unproofread text", 0
    fragment = variant.get("html") or variant.get("text") or ""
    if not isinstance(fragment, str) or len(fragment) < 2000:
        return None, "text variant too short or not textual", 0

    body = extract_text(fragment)
    count = words(body)
    declared = int(detail.get("word_count") or item.get("word_count") or 0)
    if count < MIN_WORDS:
        return None, f"body has only {count:,} words", count
    if declared and abs(count - declared) / declared > 0.20:
        return None, f"body length differs from credited word count ({count:,} vs {declared:,})", count
    if "\ufffd" in body or "\x00" in body or "_" in body:
        return None, "replacement/null/underscore characters", count
    if re.search(r"(?im)^\s*(?:transcriber'?s notes?|project gutenberg|produced by|contents|table of contents|illustrations)\s*$", body[:1600]):
        return None, "opening begins with front matter or transcription notes", count
    paragraphs = [p.strip() for p in body.split("\n\n") if p.strip()]
    first = paragraphs[0] if paragraphs else ""
    if words(first) < 24:
        heading = len(first.split()) <= 16 and bool(re.fullmatch(r"[A-Z0-9][A-Za-z0-9 ,:;.'’!?()—-]{0,110}", first))
        next_is_prose = len(paragraphs) > 1 and words(paragraphs[1]) >= 24
        front_matter = first.casefold() in {"contents", "table of contents", "illustrations", "transcriber notes", "transcriber's notes"}
        if not (heading and next_is_prose and not front_matter):
            return None, f"opening is only a heading/fragment ({first[:100]!r})", count
    if re.search(r"(?im)\b(?:ocr error|scanned page|page image|transcribed from scan)\b", body[:3000]):
        return None, "scan/OCR boilerplate in opening", count
    odd = len(re.findall(r"[^\w\s.,;:!?…’‘“”\"'()\[\]{}—–/\-]", body)) / max(1, len(body))
    if odd > 0.012:
        return None, f"unusual-character ratio {odd:.2%}, possible OCR noise", count

    record = {
        "title": title,
        "author": builder.canonical_author_display(author),
        "date": str(detail.get("preached_on") or source.get("edition_year") or "Not stated in the source edition"),
        "translator": str(variant.get("translator") or source.get("translator") or "Not separately identified in the source edition"),
        "editor": str(source.get("editor") or "Not stated in the source edition"),
        "source_edition": "; ".join(x for x in [
            str(source.get("collection") or detail.get("collection") or "").strip(),
            str(source.get("publisher") or "").strip(),
            str(source.get("edition_year") or "").strip(),
        ] if x),
        "source_url": source_url,
        "archive_url": str(detail.get("url") or item.get("url") or ""),
        "description": (
            f"A standalone {str(detail.get('kind') or item.get('kind') or 'sermon')} by "
            f"{builder.canonical_author_display(author)}. "
            f"From {str(detail.get('collection') or item.get('collection') or 'the sermon archive')}."
        ),
        "rights_notes": (
            f"The archive records the upstream edition as public domain: {license_text} "
            f"The archive's individual record provides the source credit: "
            f"{str(detail.get('url') or item.get('url') or '')}"
        ),
    }
    return record, body, count

def format_file(record: dict, body: str) -> str:
    source_edition = record["source_edition"] or "Public-domain sermon edition; full imprint not stated in the source record."
    values = {
        "Title": record["title"],
        "Author": record["author"],
        "Date": record["date"],
        "Translator": record["translator"],
        "Editor": record["editor"],
        "Source Edition": source_edition,
        "Source URL": record["source_url"],
        "Description": record["description"] + " Record and source attribution: " + record["archive_url"],
        "Rights Status": "public_domain",
        "Rights Notes": record["rights_notes"],
    }
    header = "\n".join(f"{k}: {values[k]}" for k in HEADERS)
    return header + "\n\n" + body + "\n"

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--inventory", required=True, type=Path)
    parser.add_argument("--target", type=int, default=201)
    parser.add_argument("--max-per-author", type=int, default=2)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()

    authors, titles = builder.load_inventory([args.inventory])
    raw_preachers = get_json(BASE + "/preachers")
    preachers = raw_preachers if isinstance(raw_preachers, list) else (
        raw_preachers.get("preachers") or raw_preachers.get("data") or []
    )
    new_preachers = []
    seen_author_keys = set()
    for p in preachers:
        if not isinstance(p, dict):
            continue
        author = str(p.get("name") or p.get("title") or "").strip()
        slug = str(p.get("slug") or p.get("id") or "").strip()
        if not author or not slug:
            continue
        canonical = builder.canonical_author_display(author)
        key = tuple(sorted(builder.canonical_author_tokens(canonical)))
        if not key or key in seen_author_keys:
            continue
        seen_author_keys.add(key)
        if builder.author_is_in_inventory(author, authors):
            continue
        new_preachers.append({"author": canonical, "slug": slug})

    print(f"PREACHERS: {len(preachers):,}; NEW AUTHOR IDENTITIES: {len(new_preachers):,}")

    def fetch_list(preacher: dict):
        try:
            data = get_json(BASE + "/sermons?preacher=" + requests.utils.quote(preacher["slug"]) + "&page=2")
            items = data.get("items") or []
            cleaned = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                if str(item.get("kind") or "").casefold() not in {"sermon", "homily"}:
                    continue
                if int(item.get("word_count") or 0) < MIN_WORDS:
                    continue
                if not item.get("api"):
                    continue
                cleaned.append(item)
            cleaned.sort(key=lambda x: int(x.get("word_count") or 0), reverse=True)
            return preacher, cleaned[:2], ""
        except Exception as exc:
            return preacher, [], f"{type(exc).__name__}: {exc}"

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        list_results = list(pool.map(fetch_list, new_preachers))

    list_errors = 0
    candidate_items = []
    for preacher, items, err in list_results:
        if err:
            list_errors += 1
        for rank, item in enumerate(items):
            candidate_items.append({
                "author": preacher["author"],
                "slug": preacher["slug"],
                "rank": rank,
                "item": item,
            })
    print(f"PREACHER LIST FAILURES: {list_errors}; SERMON CANDIDATES: {len(candidate_items):,}")

    def fetch_detail(candidate: dict):
        try:
            detail = get_json(candidate["item"]["api"], timeout=(8, 35))
            record, body_or_reason, count = validate_detail(detail, candidate["item"])
            if record is None:
                return candidate, None, body_or_reason, count
            return candidate, (record, body_or_reason, count), "", count
        except Exception as exc:
            return candidate, None, f"{type(exc).__name__}: {exc}", 0

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        detail_results = list(pool.map(fetch_detail, candidate_items))

    valid_by_author: dict[tuple[str, ...], list[tuple[dict, str, int]]] = defaultdict(list)
    failure_reasons: dict[str, int] = defaultdict(int)
    for candidate, result, reason, count in detail_results:
        if result is None:
            failure_reasons[reason.split("(")[0][:110]] += 1
            continue
        record, body, count = result
        key = tuple(sorted(builder.canonical_author_tokens(record["author"])))
        if builder.author_is_in_inventory(record["author"], authors):
            failure_reasons["author overlap after canonicalization"] += 1
            continue
        title_key = builder.normalize_title(record["title"])
        if title_key in titles:
            failure_reasons["title already in Scriptorium inventory"] += 1
            continue
        if any(builder.normalize_title(existing[0]["title"]) == title_key for existing in valid_by_author[key]):
            continue
        valid_by_author[key].append((record, body, count))

    # The first pass takes one text from as many new authors as possible.
    ordered = []
    for key, works in valid_by_author.items():
        works.sort(key=lambda x: (x[2], len(x[0]["title"])), reverse=True)
        ordered.append((key, works))
    ordered.sort(key=lambda x: x[0])

    selected: list[tuple[dict, str, int]] = []
    for _key, works in ordered:
        if works and len(selected) < args.target:
            selected.append(works[0])
    for _key, works in ordered:
        if len(selected) >= args.target:
            break
        for record, body, count in works[1:args.max_per_author]:
            selected.append((record, body, count))
            break

    if len(selected) < args.target:
        print(f"SHORTFALL: only {len(selected)} clean public-domain sermons passed all checks; target {args.target}.")
    print(f"DETAILS VALID: {sum(len(v) for v in valid_by_author.values()):,}; DISTINCT AUTHORS: {len(valid_by_author):,}")
    print(f"SUPPLEMENT ACCEPTED: {len(selected):,}; TARGET: {args.target:,}")
    print("REJECTION REASONS:", json.dumps(dict(sorted(failure_reasons.items(), key=lambda x:-x[1])), ensure_ascii=False))

    if not selected:
        raise RuntimeError("No sermons passed licensing and quality validation")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    used: set[str] = set()
    with zipfile.ZipFile(args.out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for record, body, count in selected:
            name = builder.safe_filename(record["author"], record["title"], used)
            zf.writestr(name, format_file(record, body).encode("utf-8"))

    with zipfile.ZipFile(args.out, "r") as zf:
        bad = zf.testzip()
        if bad:
            raise RuntimeError(f"ZIP CRC failure in {bad}")
        names = zf.namelist()
        if len(names) != len(selected):
            raise RuntimeError("ZIP count differs from accepted supplement count")
        for name in names:
            data = zf.read(name).decode("utf-8")
            if not all(re.search(rf"(?m)^{re.escape(h)}:", data) for h in HEADERS):
                raise RuntimeError(f"Missing importer headers: {name}")
            if not re.search(r"(?m)^Rights Status:\s*public_domain\s*$", data):
                raise RuntimeError(f"Non-public-domain rights status: {name}")
    print(f"ZIP_BYTES: {args.out.stat().st_size:,}")
    for record, _body, count in selected:
        print(f"INCLUDED: {record['author']} — {record['title']} ({count:,} words)")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
