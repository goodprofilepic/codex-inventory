#!/usr/bin/env python3
"""Discover new-author Christian works from Project Gutenberg's bulk CSV catalog."""
from __future__ import annotations

import argparse
import csv
import gzip
import io
import json
import re
import sys
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import build_gutenberg_batch025 as builder

CATALOG_URL = "https://www.gutenberg.org/cache/epub/feeds/pg_catalog.csv.gz"

STRONG = (
    "christianity", "christian theology", "christian religion", "church history",
    "church of christ", "church fathers", "christian missions", "missionaries",
    "sermons", "bible", "biblical", "holy bible", "gospel", "christian ethics",
    "christian biography", "catholic church", "protestantism", "methodist",
    "baptist", "presbyterian", "quaker", "christian devotion", "christian prayer",
    "christian worship", "christian life", "life of christ", "religious life",
    "scripture", "apostolic", "evangelical", "reformation", "anglican",
    "episcopal church", "church of england", "church of ireland", "church polity",
    "church government", "ecclesiastical", "pastoral theology", "bible commentary",
    "commentary on the bible", "new testament", "old testament", "holy scripture",
    "catechism", "catechetical", "christian education", "christian literature",
    "christian service", "christian faith", "christian doctrine", "christian teaching",
    "sunday school", "bible class", "bible school", "missionary society",
    "home missions", "foreign missions", "holiness", "wesleyan", "lutheran",
    "congregational", "calvinist", "arminian", "church of scotland",
    "society of friends", "church of ireland",
)
TERMS = (
    "christian", "christ", "jesus", "church", "theolog", "religio", "bible",
    "biblical", "scripture", "mission", "sermon", "worship", "gospel",
    "salvation", "spiritual", "saint", "prayer", "clergy", "ecclesiastic",
    "apostol", "evangel", "catholic", "protestant", "methodist", "baptist",
    "presbyterian", "quaker", "puritan", "reformation", "communion",
    "atonement", "resurrection", "ministry", "divine", "sacred",
    "confession", "catechism", "homiletic", "devotion", "hymn", "hymns",
    "liturgy", "liturgical", "communion", "baptism", "sacrament", "epistle",
    "epistles", "psalm", "psalms", "prophets", "catechetical", "Sunday school",
    "religious tract", "missionary", "churchman", "churchmen", "clergy",
    "churches", "pastoral", "theological", "divinity", "doctrinal",
    "presbyterianism", "anglicanism", "episcopacy", "Christian worker",
    "Christian work", "Christian practice", "Christian experience",
)
FICTION = ("fiction", "novel", "short stories", "juvenile fiction", "romance fiction")

# Keep the Reading Room centered on Christian primary sources. These catalog
# matches are clearly secular/anti-Christian, non-Christian religious works,
# or general subjects rather than Christian writings.
EXCLUDED_AUTHORS = {
    "bernard shaw", "kersey graves", "annie besant", "edward carpenter",
    "arthur lillie", "jules michelet", "h g wells",
    "mikhail aleksandrovich bakunin", "t w doane", "george jones",
    "benjamin offen", "allan fea", "g w foote", "george w foote",
    "edward b aveling", "john addington symonds", "isaac landman",
    "thomas inman", "elizabeth cady stanton", "john e remsburg",
    "william denton", "george foot moore", "john lothrop motley",
    "brooks adams", "julius wellhausen", "r j creswell", "john alberger",
    "1836 1912 atticus",
}
EXCLUDED_TITLE_PARTS = (
    "lux mundi", # already represented in an earlier Reading Room batch
    "world's sixteen crucified saviors",
    "christianity: its evidences, its origin, its morality, its history",
    "pagan and christian creeds",
    "priests, women, and families",
    "god, the invisible king",
    "god and the state",
    "history of ancient america",
    "bible myths and their parallels",
    "a legacy to the friends of free discussion",
    "secret chambers and hiding places",
    "the history of the popes",
    "the standard oratorios",
    "the gospel of evolution",
    "renaissance in italy",
    "the religion of ancient palestine",
    "observations on the state of religion and literature in spain",
    "the bible: i. authenticity",
    "ancient faiths and modern",
    "the woman's bible",
    "usefulness of christianity in war",
    "essay on the antient and modern state of ireland",
    "stories of the prophets (before the exile)",
    "bell's cathedrals",
    "the fool: a play in four acts",
    "islam",
    "our churches and chapels",
    "monks popes and their political intrigues",
    "among the sioux",
    "the rise of the dutch republic",
    "prolegomena to the history of israel",
    "the emancipation of massachusetts",
    "the development of religious liberty in connecticut",
    "the clergyman s hand book of law",
    "buried cities and bible countries",
    "molly gavin s own cookbook",
    "the church of st bunco",
)

BAD_TYPES = {"sound", "dataset", "image", "other"}

def session() -> requests.Session:
    s = requests.Session()
    retry = Retry(total=4, connect=4, read=4, backoff_factor=1.0,
                  status_forcelist=(429, 500, 502, 503, 504),
                  allowed_methods=frozenset(["GET"]))
    s.mount("https://", HTTPAdapter(max_retries=retry))
    s.headers.update({"User-Agent": "ScriptoriumReadingRoomBatch029/1.0"})
    return s

def parse_author(raw: str) -> str | None:
    value = (raw or "").strip()
    if not value or value.casefold() in {"anonymous", "unknown", "various"}:
        return None
    value = re.sub(r"\s*\[[^\]]+\]\s*", " ", value).strip()
    canonical = builder.canonical_author_display(value)
    if len(builder.canonical_author_tokens(canonical)) < 2:
        return None
    return canonical

def catalog_matches(row: dict) -> tuple[float, dict] | None:
    if (row.get("Type") or "").strip().casefold() != "text":
        return None
    if (row.get("Language") or "").strip().casefold() != "en":
        return None
    title = (row.get("Title") or "").strip()
    if not title:
        return None

    author_field = (row.get("Authors") or "").strip()
    people = [parse_author(p) for p in author_field.split(";") if p.strip()]
    people = [p for p in people if p]
    if len(people) != 1:
        return None
    author = people[0]
    author_key = re.sub(r"[^a-z0-9]+", " ", author.casefold()).strip()
    title_key = re.sub(r"[^a-z0-9]+", " ", title.casefold()).strip()
    if author_key in {re.sub(r"[^a-z0-9]+", " ", x.casefold()).strip() for x in EXCLUDED_AUTHORS}:
        return None
    excluded_title_keys = (
        re.sub(r"[^a-z0-9]+", " ", term.casefold()).strip()
        for term in EXCLUDED_TITLE_PARTS
    )
    if any(term and term in title_key for term in excluded_title_keys):
        return None

    subjects = [x.strip() for x in (row.get("Subjects") or "").split(";") if x.strip()]
    shelves = [x.strip() for x in (row.get("Bookshelves") or "").split(";") if x.strip()]
    metadata = " ".join(subjects + shelves).casefold()
    combined = f"{title} {metadata}".casefold()
    strong_hits = sum(1 for term in STRONG if term in combined)
    term_hits = sum(1 for term in TERMS if term in combined)
    if strong_hits == 0 and term_hits < 3:
        return None
    # Keep this focused on primary Christian writings rather than novels or fiction.
    if any(term in metadata for term in FICTION):
        return None
    if not any(term in combined for term in (
        "christ", "jesus", "church", "bible", "scripture", "gospel",
        "mission", "saint", "catholic", "protestant", "methodist",
        "baptist", "presbyterian", "quaker", "apostol", "evangel",
    )):
        return None

    try:
        ebook_id = int((row.get("Text#") or "").strip())
    except ValueError:
        return None
    description_terms = (subjects + shelves)[:10]
    description = (
        f"A Christian primary-source work by {author}. "
        f"Project Gutenberg catalog subjects and shelves: "
        f"{'; '.join(description_terms) or 'Christian religious literature'}."
    )
    score = strong_hits * 6 + term_hits * 2
    work = {
        "id": ebook_id,
        "title": title,
        "author": author,
        "date": "Original publication date not stated in the Project Gutenberg catalog",
        "translator": "Not separately identified in the Project Gutenberg catalog record",
        "editor": "Not separately identified in the Project Gutenberg catalog record",
        "source_edition": (
            "Project Gutenberg English-language public-domain plain-text edition; "
            "bibliographic details are retained where identified in the source file."
        ),
        "description": description,
        "rights_notes": (
            "Project Gutenberg identifies this eBook as public domain in the United States. "
            "The source header and complete text are screened for scan/OCR provenance and quality."
        ),
    }
    return score, work

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--inventory", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--max-candidates", type=int, default=1300)
    parser.add_argument("--max-per-author", type=int, default=2)
    args = parser.parse_args()

    inventory_authors, inventory_titles = builder.load_inventory([args.inventory])

    # Index all author spellings, including inverted authority headings and
    # parenthetical aliases. The final builder applies the same equivalence rules.
    full_author_keys: set[tuple[str, ...]] = set()
    inventory_by_surname: dict[str, list[str]] = {}
    for known_name in inventory_authors:
        for person in builder.person_candidates(known_name):
            for variant in builder.canonical_author_variants(person):
                tokens = builder.canonical_author_tokens(variant)
                if tokens:
                    full_author_keys.add(tuple(sorted(tokens)))
                    surname, _initial = builder.identity(variant)
                    if surname:
                        inventory_by_surname.setdefault(surname, []).append(variant)

    def known_author(name: str) -> bool:
        for person in builder.person_candidates(name):
            for variant in builder.canonical_author_variants(person):
                tokens = builder.canonical_author_tokens(variant)
                if not tokens:
                    continue
                if tuple(sorted(tokens)) in full_author_keys:
                    return True
                surname, _initial = builder.identity(variant)
                for existing in inventory_by_surname.get(surname, []):
                    if builder.authors_equivalent(variant, existing):
                        return True
        return False

    print(f"Downloading the official Gutenberg catalog feed: {CATALOG_URL}")
    response = session().get(CATALOG_URL, timeout=(25, 180))
    response.raise_for_status()
    compressed = response.content
    catalog_text = gzip.decompress(compressed).decode("utf-8-sig", errors="strict")
    reader = csv.DictReader(io.StringIO(catalog_text))
    all_rows = 0
    text_rows = 0
    matched = 0
    ranked: list[tuple[float, dict]] = []
    seen_ids: set[int] = set()

    for row in reader:
        all_rows += 1
        if (row.get("Type") or "").strip().casefold() != "text":
            continue
        text_rows += 1
        found = catalog_matches(row)
        if not found:
            continue
        score, work = found
        if work["id"] in seen_ids:
            continue
        seen_ids.add(work["id"])
        if known_author(work["author"]):
            continue
        if builder.normalize_title(work["title"]) in inventory_titles:
            continue
        matched += 1
        ranked.append((score, work))

    ranked.sort(key=lambda x: (x[0], len(x[1]["title"])), reverse=True)

    # Prefer one work from each distinct new author; retain one backup candidate
    # for authors whose first catalog text later fails provenance or OCR checks.
    selected: list[dict] = []
    author_counts: dict[tuple[str, ...], int] = {}
    for allowed_per_author in range(1, args.max_per_author + 1):
        for _score, work in ranked:
            if len(selected) >= args.max_candidates:
                break
            key = tuple(sorted(builder.canonical_author_tokens(work["author"])))
            if not key:
                continue
            count = author_counts.get(key, 0)
            if count >= allowed_per_author or count != allowed_per_author - 1:
                continue
            selected.append(work)
            author_counts[key] = count + 1
        if len(selected) >= args.max_candidates:
            break

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(selected, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"CATALOG ROWS: {all_rows:,}")
    print(f"ENGLISH TEXT ROWS: {text_rows:,}")
    print(f"NEW-AUTHOR CHRISTIAN WORKS AFTER INVENTORY SCREEN: {matched:,}")
    print(f"SELECTED CANDIDATES: {len(selected):,}")
    print(f"DISTINCT AUTHORS SELECTED: {len(author_counts):,}")
    for work in selected[:60]:
        print(f"CANDIDATE: #{work['id']} — {work['title']} | {work['author']}")
    if len(selected) < 600:
        print("WARNING: Candidate pool is below the 600-book buffer for a 376-text target.")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
