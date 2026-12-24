#!/usr/bin/env python3
"""Parallel Gutendex discovery for a large, new-author Christian text batch."""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import re
import sys
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import build_gutenberg_batch025 as builder

TOPICS = [
    "Christianity", "Christian theology", "church history", "Christian missions",
    "missionaries", "sermons", "Bible", "Christian biography", "Christian life",
    "Catholic Church", "Protestantism", "Methodism", "Baptists",
    "Presbyterian Church", "Quakers", "Christian ethics", "Christian devotion",
]
SEARCHES = [
    "Christian doctrine", "Christian missions", "history of the Christian church",
    "Christian devotional", "sermons Christianity", "Christian biography",
    "biblical commentary", "Christian apologetics", "Christian spirituality",
    "history of the Church", "Christian theology", "Christian ethics",
    "missionary biography", "Christian prayer", "Christian evidences",
    "church fathers Christianity", "Bible exposition",
]
TERMS = (
    "christian", "christ", "jesus", "church", "theolog", "religio", "bible",
    "biblical", "scripture", "mission", "sermon", "worship", "gospel",
    "salvation", "spiritual", "saint", "prayer", "clergy", "ecclesiastic",
    "apostol", "evangel", "catholic", "protestant", "methodist", "baptist",
    "presbyterian", "quaker", "puritan", "reformation", "communion",
    "atonement", "resurrection", "ministry", "divine", "sacred",
    "confession", "catechism", "homiletic", "religious life", "devotion",
)
STRONG = (
    "christianity", "theology", "church history", "missionaries", "missions",
    "sermons", "bible", "biblical", "catholic church", "methodist",
    "baptist", "presbyterian", "protestantism", "christian ethics",
    "christian biography", "christian life", "christian devotion",
    "christian spirituality", "church fathers",
)
FICTION = ("fiction", "novel", "short stories", "juvenile fiction", "romance fiction")

def fetch_page(query: tuple[str, str]) -> tuple[list[dict], str | None]:
    kind, value = query
    params = {"languages": "en", kind: value}
    url = "https://gutendex.com/books/"
    books: list[dict] = []
    try:
        for page in range(2):
            response = requests.get(url, params=params if page == 0 else None,
                                    timeout=(12, 35),
                                    headers={"User-Agent": "ScriptoriumReadingRoom/Batch027"})
            response.raise_for_status()
            payload = response.json()
            books.extend(payload.get("results", []))
            url = payload.get("next")
            if not url:
                break
        return books, None
    except Exception as exc:
        return books, f"{kind}={value}: {type(exc).__name__}: {exc}"

def score_book(book: dict) -> float | None:
    title = (book.get("title") or "").casefold()
    subjects = [str(v) for v in (book.get("subjects") or [])]
    shelves = [str(v) for v in (book.get("bookshelves") or [])]
    metadata = " ".join(subjects + shelves).casefold()
    all_text = f"{title} {metadata}"
    strong_hits = sum(1 for term in STRONG if term in metadata)
    term_hits = sum(1 for term in TERMS if term in all_text)
    if strong_hits == 0 and term_hits < 2:
        return None
    if any(term in metadata for term in FICTION):
        return None
    # Reject books that are only generically about "religion" unless Christian
    # terminology appears in the title or the catalog subject metadata.
    christian_context = any(term in all_text for term in (
        "christ", "jesus", "church", "bible", "scripture", "gospel",
        "mission", "saint", "catholic", "protestant", "methodist",
        "baptist", "presbyterian", "quaker", "apostol", "evangel",
    ))
    if not christian_context:
        return None
    downloads = int(book.get("download_count") or 0)
    return strong_hits * 5 + term_hits * 2 + math.log10(downloads + 1)

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--inventory", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--max-candidates", type=int, default=450)
    parser.add_argument("--workers", type=int, default=10)
    args = parser.parse_args()

    inventory_authors, inventory_titles = builder.load_inventory([args.inventory])
    # Precompute identity keys once. The builder's conservative equivalence
    # rule is full-name/token-order matching or surname + first initial.
    full_author_keys: set[tuple[str, ...]] = set()
    surname_initial_keys: set[tuple[str, str]] = set()
    for known_name in inventory_authors:
        for person in builder.person_candidates(known_name):
            parts = builder.name_parts(person)
            if parts:
                full_author_keys.add(tuple(parts))
                full_author_keys.add(tuple(sorted(parts)))
            surname, initial = builder.identity(person)
            if surname and initial:
                surname_initial_keys.add((surname, initial))

    def known_author(name: str) -> bool:
        for person in builder.person_candidates(name):
            parts = builder.name_parts(person)
            if parts and (tuple(parts) in full_author_keys or tuple(sorted(parts)) in full_author_keys):
                return True
            surname, initial = builder.identity(person)
            if surname and initial and (surname, initial) in surname_initial_keys:
                return True
        return False

    queries = [("topic", x) for x in TOPICS] + [("search", x) for x in SEARCHES]

    by_id: dict[int, dict] = {}
    failures: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(fetch_page, q) for q in queries]
        for future in concurrent.futures.as_completed(futures):
            page_books, error = future.result()
            if error:
                failures.append(error)
            for book in page_books:
                if book.get("id"):
                    by_id.setdefault(int(book["id"]), book)

    ranked: list[tuple[float, dict]] = []
    for book in by_id.values():
        if "en" not in (book.get("languages") or []):
            continue
        authors = book.get("authors") or []
        if len(authors) != 1:
            continue
        author = (authors[0].get("name") or "").strip()
        title = (book.get("title") or "").strip()
        if not author or not title or author.casefold() in {"anonymous", "unknown", "various"}:
            continue
        if known_author(author):
            continue
        if builder.normalize_title(title) in inventory_titles:
            continue
        formats = book.get("formats") or {}
        if not any(k.startswith("text/plain") and v and v.startswith("https://")
                   for k, v in formats.items()):
            continue
        score = score_book(book)
        if score is None:
            continue
        subjects = [str(v) for v in (book.get("subjects") or [])]
        shelves = [str(v) for v in (book.get("bookshelves") or [])]
        catalog_terms = "; ".join((subjects + shelves)[:10])
        work = {
            "id": int(book["id"]),
            "title": title,
            "author": author,
            "date": "Original publication date not stated in the Project Gutenberg catalog record",
            "translator": "Not separately identified in the Project Gutenberg catalog record",
            "editor": "Not separately identified in the Project Gutenberg catalog record",
            "source_edition": (
                "Project Gutenberg English-language public-domain plain-text edition; "
                "bibliographic details are retained where identified in the source file."
            ),
            "description": (
                f"A Christian primary-source work by {author}. Catalog subjects and shelves: "
                f"{catalog_terms or 'Christian religious literature'}."
            ),
            "rights_notes": (
                "Project Gutenberg identifies this eBook as public domain in the United States. "
                "The source transcription is accepted only after its source header and text "
                "pass the Batch 027 scan/OCR and content-quality checks."
            ),
            "_score": score,
            "_downloads": int(book.get("download_count") or 0),
        }
        ranked.append((score, work))

    ranked.sort(key=lambda pair: (pair[0], pair[1]["_downloads"]), reverse=True)
    selected: list[dict] = []
    seen_ids: set[int] = set()
    author_counts: dict[str, int] = {}
    # Prefer a broad set of fresh writers first, then permit up to three works
    # from an author only after the one-work pass is exhausted.
    for allowed_per_author in (1, 2, 3):
        for _score, work in ranked:
            if len(selected) >= args.max_candidates:
                break
            author_key = work["author"].casefold()
            count = author_counts.get(author_key, 0)
            if work["id"] in seen_ids or count >= allowed_per_author or count != allowed_per_author - 1:
                continue
            selected.append(work)
            seen_ids.add(work["id"])
            author_counts[author_key] = count + 1
        if len(selected) >= args.max_candidates:
            break

    for work in selected:
        work.pop("_score", None)
        work.pop("_downloads", None)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(selected, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"GUTENDEX UNIQUE BOOKS: {len(by_id):,}")
    print(f"NEW-AUTHOR CHRISTIAN PLAIN-TEXT CANDIDATES: {len(ranked):,}")
    print(f"SELECTED CANDIDATES: {len(selected):,}")
    print(f"DISTINCT AUTHORS: {len(author_counts):,}")
    for work in selected[:60]:
        print(f"CANDIDATE: #{work['id']} — {work['title']} | {work['author']}")
    if failures:
        print(f"QUERY FAILURES: {len(failures)}")
        for item in failures[:20]:
            print("QUERY WARNING: " + item)
    if len(selected) < 220:
        print("WARNING: Candidate pool is below the 220-book buffer for a 188-text target.")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
