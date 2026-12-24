#!/usr/bin/env python3
"""Discover new-author Christian non-fiction from the Project Gutenberg catalog."""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from collections import defaultdict
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import build_gutenberg_batch025 as builder

TOPICS = [
    "Christianity", "theology", "church history", "missions", "missionaries",
    "sermons", "Bible", "Christian biography", "Christian life",
    "Catholic Church", "Protestantism", "Methodism", "Baptists",
    "Presbyterian Church", "Quakers", "Christian ethics",
]
SEARCHES = [
    "Christian doctrine", "Christian missions", "church history",
    "Christian devotional", "sermons Christianity", "Christian biography",
    "biblical commentary", "Christian apologetics", "Christian spirituality",
    "history of the Church", "Christian theology",
]
TERMS = (
    "christian", "christ", "jesus", "church", "theolog", "religio",
    "bible", "biblical", "scripture", "mission", "sermon", "worship",
    "gospel", "salvation", "spiritual", "saint", "prayer", "clergy",
    "ecclesiastic", "apostol", "evangel", "catholic", "protestant",
    "methodist", "baptist", "presbyterian", "quaker", "puritan",
    "reformation", "communion", "atonement", "resurrection", "ministry",
    "divine", "sacred", "confession", "catechism", "homiletic",
)
FICTION_MARKERS = ("fiction", "novel", "short stories", "juvenile fiction")

def get_session():
    s = requests.Session()
    retry = Retry(total=5, connect=5, read=5, backoff_factor=0.8,
                  status_forcelist=(429, 500, 502, 503, 504),
                  allowed_methods=frozenset(["GET"]))
    s.mount("https://", HTTPAdapter(max_retries=retry, pool_connections=8, pool_maxsize=8))
    s.headers.update({"User-Agent": "ScriptoriumBatch026/1.0 (catalog discovery)"})
    return s

def fetch_query(session, params, seen, failures):
    url = "https://gutendex.com/books/"
    page = 0
    while url and page < 5:
        page += 1
        try:
            response = session.get(url, params=params if page == 1 else None, timeout=(20, 60))
            response.raise_for_status()
            payload = response.json()
            for book in payload.get("results", []):
                seen.setdefault(book.get("id"), book)
            url = payload.get("next")
            time.sleep(0.12)
        except Exception as exc:
            failures.append(f"{params}: {type(exc).__name__}: {exc}")
            break

def relevance(book):
    title = (book.get("title") or "").casefold()
    subjects = [str(x) for x in (book.get("subjects") or [])]
    shelves = [str(x) for x in (book.get("bookshelves") or [])]
    metadata = " ".join(subjects + shelves).casefold()
    all_text = title + " " + metadata
    hits = sum(1 for term in TERMS if term in all_text)
    strong = any(term in metadata for term in (
        "christianity", "theology", "church history", "missionaries",
        "sermons", "bible", "church --", "catholic church", "methodist",
        "baptist", "presbyterian", "quakers", "protestantism",
    ))
    if not strong and hits < 2:
        return None
    if any(marker in metadata for marker in FICTION_MARKERS) and not strong:
        return None
    if len(subjects) == 0 and not any(term in title for term in ("christ", "church", "bible", "sermon", "mission")):
        return None
    return hits * 3 + (12 if strong else 0) + math.log10((book.get("download_count") or 0) + 1)

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--inventory", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--max-candidates", type=int, default=280)
    args = p.parse_args()

    inventory_authors, inventory_titles = builder.load_inventory([args.inventory])
    session = get_session()
    books = {}
    failures = []
    for topic in TOPICS:
        fetch_query(session, {"topic": topic, "languages": "en"}, books, failures)
    for query in SEARCHES:
        fetch_query(session, {"search": query, "languages": "en"}, books, failures)

    ranked = []
    for book in books.values():
        if not book or not book.get("id") or "en" not in (book.get("languages") or []):
            continue
        authors = book.get("authors") or []
        if len(authors) != 1:
            continue
        author = (authors[0].get("name") or "").strip()
        title = (book.get("title") or "").strip()
        if not author or not title or author.casefold() in {"anonymous", "unknown", "various"}:
            continue
        if builder.author_is_in_inventory(author, inventory_authors):
            continue
        if builder.normalize_title(title) in inventory_titles:
            continue
        formats = book.get("formats") or {}
        if not any(key.startswith("text/plain") and value and value.startswith("https://") for key, value in formats.items()):
            continue
        score = relevance(book)
        if score is None:
            continue
        subject_list = [str(x) for x in (book.get("subjects") or [])]
        shelf_list = [str(x) for x in (book.get("bookshelves") or [])]
        subj = "; ".join((subject_list + shelf_list)[:9])
        description = (
            f"An English-language Christian primary-source work by {author}. "
            f"Project Gutenberg catalog subjects: {subj or 'Christian religious literature'}."
        )
        record = {
            "id": int(book["id"]),
            "title": title,
            "author": author,
            "date": "Not stated in the Project Gutenberg catalog record",
            "translator": "Not separately identified in the Project Gutenberg catalog record",
            "editor": "Not separately identified in the Project Gutenberg catalog record",
            "source_edition": (
                "Project Gutenberg public-domain UTF-8 plain-text edition; "
                "bibliographic details are retained where present in the source file."
            ),
            "description": description,
            "rights_notes": (
                "Project Gutenberg identifies this eBook as public domain in the United States. "
                "This metadata records the source's stated status."
            ),
            "_score": score,
            "_downloads": int(book.get("download_count") or 0),
            "_subjects": subject_list[:8],
        }
        ranked.append(record)

    ranked.sort(key=lambda x: (x["_score"], x["_downloads"]), reverse=True)
    # First pass favors breadth: one work from each genuinely new author.
    selected = []
    selected_ids = set()
    selected_authors = defaultdict(int)
    for max_per_author in (1, 2, 3):
        for item in ranked:
            if len(selected) >= args.max_candidates:
                break
            if item["id"] in selected_ids or selected_authors[item["author"].casefold()] >= max_per_author:
                continue
            if selected_authors[item["author"].casefold()] != max_per_author - 1:
                continue
            selected.append(item)
            selected_ids.add(item["id"])
            selected_authors[item["author"].casefold()] += 1
        if len(selected) >= args.max_candidates:
            break

    for item in selected:
        item.pop("_score", None)
        item.pop("_downloads", None)
        item.pop("_subjects", None)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(selected, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"GUTENDEX BOOKS DISCOVERED: {len(books)}")
    print(f"RELEVANT, NEW-AUTHOR, PLAIN-TEXT CANDIDATES: {len(ranked)}")
    print(f"SELECTED: {len(selected)}; DISTINCT AUTHORS: {len(selected_authors)}")
    print("SAMPLE:")
    for item in selected[:35]:
        print(f"  #{item['id']} — {item['title']} | {item['author']}")
    if failures:
        print("QUERY FAILURES:")
        for failure in failures:
            print("  " + failure)

if __name__ == "__main__":
    main()
