#!/usr/bin/env python3
"""Build an upload-ready Gutenberg batch for Scriptorium Reading Room.

Only complete Gutenberg plain-text books are accepted. Inventory screening is
author-first (to prioritize new writers) and title-second. ZIP contents are
individual TXT files with the ten importer metadata fields embedded at top.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
import unicodedata
import zipfile
from pathlib import Path
from typing import Iterable

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

HEADERS = [
    "Title", "Author", "Date", "Translator", "Editor", "Source Edition",
    "Source URL", "Description", "Rights Status", "Rights Notes",
]
RIGHTS_STATUS = "public_domain"
RIGHTS_NOTES = (
    "Project Gutenberg identifies this eBook as public domain in the United States. "
    "The source edition and any translator/editor credits are identified above."
)

def ascii_fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(ch for ch in s if not unicodedata.combining(ch))

def name_parts(name: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", ascii_fold(name).casefold())

# Gutenberg's creator field is frequently an authority heading rather than a
# reader-facing name: "Brown, John, 1610?-1679", "William, 1494?-1536 Tyndale",
# or "Campion, Edmund, Saint". Normalize dates, titles, and inversion once so
# both discovery and the final builder use the same identity rules.
_GIVEN_NAME_HINTS = {
    "aaron","abraham","adam","adelaide","agnes","alan","albert","alexander",
    "alfred","alice","amanda","amelia","andrew","anna","anne","anthony",
    "arthur","augustine","barbara","basil","benedict","benjamin","bernard",
    "bridget","catherine","charles","christopher","clara","daniel","david",
    "dorothy","edmund","edward","elizabeth","ellen","emily","esther","eugene",
    "eusebius","francis","frederick","george","gerald","gregory","hannah",
    "harriet","harry","henry","herbert","hugh","isaac","isabella","james",
    "jane","janet","jean","jerome","jesse","joan","john","jonathan","joseph",
    "joshua","judith","julia","julian","justin","laura","lawrence","leonard",
    "louis","lucy","lydia","margaret","maria","mark","martin","mary","matthew",
    "michael","nicholas","oliver","oscar","patrick","paul","peter","philip",
    "quentin","ralph","raymond","rebecca","richard","robert","roger","samuel",
    "sarah","simon","stephen","susan","thomas","timothy","william","wilson",
}
_HONORIFIC_TOKENS = {
    "saint","st","rev","reverend","revd","dr","doctor","prof","professor",
    "sir","dame","bishop","archbishop","cardinal","pope","pastor","elder",
    "father","fr","brother","sister","canon","deacon","venerable","blessed",
    "right","very","honourable","honorable","lady","lord","captain","colonel",
    "general","president","hon","the",
}
_DATE_PATTERNS = (
    re.compile(r"(?i)\b(?:circa|ca\.?|fl\.?|active|born|died|b\.?|d\.?)\s*\d{3,4}\??\s*(?:[-–—/]\s*\d{3,4}\??)?"),
    re.compile(r"\(?\s*\d{3,4}\??\s*[-–—]\s*\d{3,4}\??\s*\)?"),
    re.compile(r"\b\d{3,4}\??\b"),
)

def canonical_author_display(name: str) -> str:
    value = (name or "").strip()
    value = re.sub(r"\[[^\]]*\]", " ", value)
    value = re.sub(r"\([^)]*\)", " ", value)
    for pattern in _DATE_PATTERNS:
        value = pattern.sub(" ", value)
    chunks = []
    for chunk in value.split(","):
        raw_tokens = re.findall(r"[^\W_]+(?:['’.-][^\W_]+)*", chunk, flags=re.UNICODE)
        tokens = [t for t in raw_tokens if ascii_fold(t).casefold().strip(".") not in _HONORIFIC_TOKENS]
        if tokens:
            chunks.append(tokens)
    if not chunks:
        return ""
    if len(chunks) > 1:
        first = chunks[0]
        rest = [token for chunk in chunks[1:] for token in chunk]
        first_key = ascii_fold(first[0]).casefold().strip(".")
        tokens = first + rest if first_key in _GIVEN_NAME_HINTS else rest + first
    else:
        tokens = chunks[0]
    formatted = []
    for token in tokens:
        plain = ascii_fold(token).casefold()
        formatted.append(plain.upper() + "." if len(plain) == 1 and plain.isalpha() else token)
    return re.sub(r"\s+", " ", " ".join(formatted)).strip(" ,;.")

def canonical_author_tokens(name: str) -> list[str]:
    return name_parts(canonical_author_display(name))

def canonical_author_variants(name: str) -> list[str]:
    # Parentheses often preserve a catalog alias (e.g. Bar Hebraeus /
    # Gregory John Bar-Hebraeus). Compare both forms to avoid re-imports.
    variants = [canonical_author_display(re.sub(r"\\([^)]*\\)", " ", name or ""))]
    for alias in re.findall(r"\\(([^)]*)\\)", name or ""):
        clean = canonical_author_display(alias)
        if len(name_parts(clean)) >= 2:
            variants.append(clean)
    return list(dict.fromkeys(x for x in variants if x))

def person_candidates(name: str) -> list[str]:
    # Block a work when any named contributor has already appeared.
    pieces = re.split(r"\s+(?:and|&)\s+", name or "", flags=re.I)
    return [p.strip(" ,;") for p in pieces if p.strip(" ,;")]

def identity(name: str) -> tuple[str, str]:
    tokens = canonical_author_tokens(name)
    if not tokens:
        return "", ""
    particles = {"de","del","della","di","du","la","le","van","von","da","dos","das"}
    surname_start = len(tokens) - 1
    while surname_start > 0 and tokens[surname_start - 1] in particles:
        surname_start -= 1
    return " ".join(tokens[surname_start:]), tokens[0][:1]

def _authors_equivalent_primary(a: str, b: str) -> bool:
    ap, bp = canonical_author_tokens(a), canonical_author_tokens(b)
    if not ap or not bp:
        return False
    if ap == bp or sorted(ap) == sorted(bp):
        return True
    asur, afirst = identity(a)
    bsur, bfirst = identity(b)
    if not asur or asur != bsur or not afirst or afirst != bfirst:
        return False
    if len(ap[0]) > 1 and len(bp[0]) > 1 and ap[0] != bp[0]:
        return False
    a_middle = [x[0] for x in ap[1:-1]]
    b_middle = [x[0] for x in bp[1:-1]]
    if a_middle and b_middle and a_middle != b_middle:
        return False
    return True

def authors_equivalent(a: str, b: str) -> bool:
    return any(
        _authors_equivalent_primary(av, bv)
        for av in canonical_author_variants(a)
        for bv in canonical_author_variants(b)
    )

def normalize_title(title: str) -> str:
    return " ".join(name_parts(title))

def load_inventory(paths: list[Path]) -> tuple[list[str], set[str]]:
    authors: list[str] = []
    titles: set[str] = set()
    for path in paths:
        if not path.is_file():
            raise FileNotFoundError(f"Inventory file missing: {path}")
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh, delimiter=";")
            if not reader.fieldnames or "author" not in reader.fieldnames or "title" not in reader.fieldnames:
                raise ValueError(f"Unexpected inventory headers in {path}: {reader.fieldnames}")
            count = 0
            for row in reader:
                author = (row.get("author") or "").strip()
                title = (row.get("title") or "").strip()
                if author:
                    authors.append(author)
                if title:
                    titles.add(normalize_title(title))
                count += 1
            print(f"INVENTORY {path.name}: {count:,} records")
    return authors, titles

def author_is_in_inventory(author: str, inventory_authors: list[str]) -> str | None:
    for candidate in person_candidates(author):
        for existing in inventory_authors:
            if authors_equivalent(candidate, existing):
                return existing
    return None

def get_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=5, connect=5, read=5, backoff_factor=1.1,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET"]),
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=8, pool_maxsize=8)
    session.mount("https://", adapter)
    session.headers.update({
        "User-Agent": "ScriptoriumReadingRoomBatch/1.0 (public-domain text acquisition; contact: gutenberg.org)",
        "Accept": "text/plain,*/*;q=0.8",
    })
    return session

def download_text(session: requests.Session, ebook_id: int) -> tuple[str, str]:
    urls = [
        f"https://www.gutenberg.org/cache/epub/{ebook_id}/pg{ebook_id}.txt",
        f"https://www.gutenberg.org/files/{ebook_id}/{ebook_id}-8.txt",
        f"https://www.gutenberg.org/files/{ebook_id}/{ebook_id}.txt",
        f"https://www.gutenberg.org/cache/epub/{ebook_id}/pg{ebook_id}.txt.utf8",
    ]
    errors = []
    for url in urls:
        try:
            response = session.get(url, timeout=(20, 90))
            if response.status_code == 404:
                errors.append(f"404 {url}")
                continue
            response.raise_for_status()
            response.encoding = response.apparent_encoding or "utf-8"
            text = response.text.lstrip("\ufeff")
            if len(text) < 3000:
                errors.append(f"too short ({len(text)} chars) {url}")
                continue
            return text, url
        except requests.RequestException as exc:
            errors.append(f"{url}: {exc}")
    raise RuntimeError("Could not fetch eBook text: " + " | ".join(errors[-3:]))

def block_words(block: str) -> int:
    return len(re.findall(r"\b[\w’'-]+\b", block, flags=re.UNICODE))

def is_heading(block: str) -> bool:
    s = re.sub(r"\s+", " ", block.strip())
    if len(s) > 110 or block_words(s) > 16:
        return False
    return bool(re.match(
        r"^(?:PREFACE|PREFATORY(?:\s+NOTE)?|INTRODUCTION|"
        r"TO\s+THE\s+READER|DEDICATION|PROLOGUE|"
        r"CHAPTER\s+(?:[IVXLCDM]+|\d+|[A-Z]+)|"
        r"BOOK\s+(?:[IVXLCDM]+|\d+)|PART\s+(?:[IVXLCDM]+|\d+)|"
        r"SERMON\s+(?:[IVXLCDM]+|\d+)|"
        r"THE\s+(?:FIRST|SECOND|THIRD)\s+(?:BOOK|SERMON|PART))\b",
        s, re.I
    ) or (s.isupper() and 1 <= block_words(s) <= 10))

def boilerplate(block: str) -> bool:
    s = block.strip().casefold()
    bad = (
        "project gutenberg", "www.gutenberg.org", "ebook", "e-book",
        "produced by", "transcribed by", "distributed proofreaders",
        "online distributed proofreading team", "copyright notice",
        "all rights reserved", "license included with this ebook",
        "this ebook is for the use of anyone anywhere",
        "updated editions will replace the previous one",
    )
    return any(x in s for x in bad)

def extract_gutenberg_body(raw: str, work: dict | None = None) -> str:
    start = re.search(
        r"\*{3}\s*START OF (?:THE|THIS) PROJECT GUTENBERG EBOOK\b.*?\*{3}",
        raw, re.I | re.S
    )
    end_matches = list(re.finditer(
        r"\*{3}\s*END OF (?:THE|THIS) PROJECT GUTENBERG EBOOK\b.*?\*{3}",
        raw, re.I | re.S
    ))
    if not start or not end_matches:
        raise ValueError("Project Gutenberg start/end delimiters are missing")
    end = end_matches[-1]
    if end.start() <= start.end():
        raise ValueError("Invalid Gutenberg delimiter order")

    source_header = raw[:start.start()].casefold()
    scan_markers = (
        "ocr",
        "optical character recognition",
        "transcribed from scan",
        "transcribed from a scan",
        "text generated from scanned images",
        "proofread from page images",
        "based on page images",
        "page images provided",
        "this file was produced from images",
        "produced from images generously made available",
        "scanned by ",
        "scanned from images",
        "text created from scanned images",
    )
    if any(marker in source_header for marker in scan_markers):
        raise ValueError("Rejected source explicitly identifies image-scanned/OCR production")

    text = raw[start.end():end.start()].replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\x0c", "\n\n")
    text = re.sub(r"(?<=\w)-\s*\n\s*(?=[a-z])", "", text)
    lines = [re.sub(r"[ \t]+$", "", line) for line in text.split("\n")]

    def is_noise(line: str) -> bool:
        s = line.strip().casefold()
        if not s:
            return False
        noise = (
            "project gutenberg", "www.gutenberg.org", "produced by",
            "transcribed by", "transcribed from", "ebook", "e-book",
            "distributed proofreading", "proofreading team",
            "publisher's catalogue", "publisher's catalog", "catalogue of books",
            "books by the same author", "list of works by", "also by the author",
            "this ebook is for the use of", "all rights reserved",
            "license included with this ebook", "updated editions will replace",
        )
        return any(x in s for x in noise)

    def is_page_line(line: str) -> bool:
        s = re.sub(r"\s+", " ", line.strip())
        if not s:
            return False
        if re.fullmatch(r"(?:PAGE|PAGES|PLATE|ILLUSTRATION)\.?", s, re.I):
            return True
        if re.fullmatch(r"\d{1,5}", s):
            return True
        if re.fullmatch(r"[.\-_*·•\s]{3,}\d{1,5}", s):
            return True
        if len(s) <= 120 and re.search(r"(?:\.{2,}|·{2,}|—{2,})\s*\d{1,5}$", s):
            return True
        if len(s) <= 100 and re.search(r"\s+\d{1,4}$", s) and len(s.split()) <= 12:
            return True
        return False

    def is_heading(line: str) -> bool:
        s = re.sub(r"\s+", " ", line.strip()).strip(" .—-")
        if not s or len(s) > 140 or len(re.findall(r"\b[\w’'-]+\b", s)) > 18:
            return False
        simple = {
            "PREFACE", "PREFACE BY THE EDITOR", "PREFACE BY THE AUTHOR",
            "PREFATORY NOTE", "PREFATORY REMARKS", "PREFATORY",
            "INTRODUCTION", "FOREWORD", "DEDICATION", "TO THE READER",
            "PROLOGUE", "PRELUDE", "THE FIRST CHAPTER", "THE FIRST BOOK",
            "THE FIRST SERMON",
        }
        if s.upper() in simple:
            return True
        # Require a real section marker and number: words like "part" or
        # "chapter" at the start of an ordinary sentence are not headings.
        if re.fullmatch(
            r"(?:CHAPTER|BOOK|PART|SERIES|VOLUME|LECTURE|SERMON|"
            r"DISCOURSE|SECTION|TRACT|LETTER)\s+"
            r"(?:[IVXLCDM]+|[0-9]+)(?:\s*[-.:—–].{0,100})?",
            s, re.I
        ):
            return True
        return s.isupper() and 1 <= len(s.split()) <= 14

    def has_prose_after(index: int, limit: int) -> bool:
        """Reject contents entries by requiring an actual prose paragraph after a heading."""
        collected = []
        paragraphs_seen = 0
        j = index + 1
        current = []
        while j < limit and paragraphs_seen < 6 and sum(map(len, collected)) < 900:
            line = lines[j].strip()
            j += 1
            if not line:
                if current:
                    collected.append(" ".join(current))
                    current = []
                    paragraphs_seen += 1
                continue
            if is_noise(line):
                continue
            if is_page_line(line):
                # A PAGE marker or a page number immediately after an entry is a ToC cue.
                if not collected and not current:
                    return False
                continue
            if len(line) <= 100 and is_heading(line) and not current:
                # A second heading before any prose means this is a contents
                # entry, not the beginning of a real section.
                return False
            if re.fullmatch(r"[\W\d_]{1,20}", line):
                continue
            current.append(line)
            if len(" ".join(current)) > 1000:
                collected.append(" ".join(current))
                current = []
                paragraphs_seen += 1
        if current:
            collected.append(" ".join(current))
        prose = " ".join(collected)
        words = len(re.findall(r"\b[\w’'-]+\b", prose))
        long_lines = sum(1 for item in collected if len(item) >= 70)
        return len(prose) >= 180 and words >= 28 and long_lines >= 1

    def find_heading(start_at: int, stop_at: int) -> int | None:
        for i in range(max(0, start_at), min(stop_at, len(lines))):
            line = lines[i].strip()
            if not line or is_noise(line) or is_page_line(line):
                continue
            if is_heading(line) and line.casefold().strip(" .") not in {
                "contents", "table of contents", "illustrations", "list of illustrations"
            } and has_prose_after(i, stop_at):
                return i
        return None

    def find_first_prose(start_at: int, stop_at: int) -> int | None:
        i = max(0, start_at)
        while i < min(stop_at, len(lines)):
            line = lines[i].strip()
            if not line or is_noise(line) or is_page_line(line):
                i += 1
                continue
            if is_heading(line):
                i += 1
                continue
            # Look for a normal narrative paragraph. Skip title-page and contents fragments.
            paragraph = []
            j = i
            while j < min(stop_at, len(lines)) and lines[j].strip() and len(paragraph) < 12:
                candidate = lines[j].strip()
                if is_noise(candidate) or is_page_line(candidate):
                    break
                paragraph.append(candidate)
                j += 1
            joined = " ".join(paragraph)
            words = len(re.findall(r"\b[\w’'-]+\b", joined))
            if len(joined) >= 250 and words >= 40 and any(len(x) >= 55 for x in paragraph):
                return i
            i = max(i + 1, j + 1)
        return None

    # Find early contents headings and bypass them rather than treating their entries as prose.
    contents_match = None
    for i, line in enumerate(lines[:max(80, int(len(lines) * 0.35))]):
        s = re.sub(r"\s+", " ", line.strip()).strip(" .—-")
        if re.fullmatch(
            r"(?:(?:TABLE|GENERAL|BRIEF)\s+OF\s+)?CONTENTS(?:\s+(?:VOLUME|VOL\.?|BOOK|PART)\s+[IVXLCDM0-9]+)?",
            s, re.I
        ):
            contents_match = i
            break

    body_parts = []
    if contents_match is not None:
        # Keep a genuine preface/intro that occurs before the contents.
        before = find_heading(0, contents_match)
        if before is None:
            before = find_first_prose(0, contents_match)

        # Skip all the contents entries and find the first real section after them.
        after = find_heading(contents_match + 1, len(lines))
        if after is None:
            after = find_first_prose(contents_match + 1, len(lines))

        if before is not None:
            prefix = "\n".join(lines[before:contents_match]).strip()
            if prefix:
                body_parts.append(prefix)
        if after is not None:
            suffix = "\n".join(lines[after:]).strip()
            if suffix:
                body_parts.append(suffix)
        if not body_parts:
            raise ValueError("Could not distinguish actual prose from the opening contents/title matter")
    else:
        first = find_heading(0, len(lines))
        if first is None:
            first = find_first_prose(0, len(lines))
        if first is None:
            raise ValueError("Could not identify the start of the actual book text")
        body_parts.append("\n".join(lines[first:]).strip())

    body = "\n\n".join(body_parts)
    blocks = [re.sub(r"[ \t]*\n[ \t]*", " ", b).strip()
              for b in re.split(r"\n\s*\n", body)]
    blocks = [b for b in blocks if b and not is_noise(b)]
    body = "\n\n".join(blocks)

    # Remove a terminal back-of-book index only when it is clearly an index.
    body_blocks = body.split("\n\n")
    index_positions = [
        i for i, b in enumerate(body_blocks)
        if i > max(8, int(len(body_blocks) * 0.82))
        and re.fullmatch(r"(?:GENERAL )?INDEX\.?", b.strip(), re.I)
    ]
    if index_positions:
        body_blocks = body_blocks[:index_positions[-1]]
    body = "\n\n".join(body_blocks)
    body = re.sub(r"(?im)^\s*(?:www\.)?gutenberg\.org\S*\s*$", "", body)
    body = re.sub(r"(?im)^\s*(?:produced by|transcribed by|transcribed from)\s+.{0,180}$", "", body)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    if len(body) < 3000:
        raise ValueError(f"Body appears too short after front-matter cleanup ({len(body)} characters)")
    return body

def clean_prose(body: str) -> str:
    # Preserve paragraph breaks; collapse only hard-wrapped lines within each
    # paragraph. Verse/stanza blocks with many short lines keep their lineation.
    output = []
    for block in re.split(r"\n\s*\n", body):
        lines = [re.sub(r"\s+", " ", x).strip() for x in block.splitlines() if x.strip()]
        if not lines:
            continue
        if len(lines) >= 3 and sum(map(len, lines)) / len(lines) < 58:
            output.append("\n".join(lines))
        else:
            output.append(" ".join(lines))
    body = "\n\n".join(output)
    body = body.replace("â€™", "’").replace("â€œ", "“").replace("â€", "”")
    # Gutenberg's underscore and asterisk pairs are plain-text emphasis markup,
    # not part of the work's wording. Strip the wrappers for clean importer text.
    body = re.sub(r"(?<!\w)_{1,2}([^_\n]+?)_{1,2}(?!\w)", r"\1", body)
    body = body.replace("_", "")
    body = re.sub(r"(?<!\w)\*([^*\n]+)\*(?!\w)", r"\1", body)
    body = re.sub(r" {2,}", " ", body)
    body = re.sub(r"\n{3,}", "\n\n", body)
    return body.strip()

def safe_filename(author: str, title: str, used: set[str]) -> str:
    value = ascii_fold(f"{author} - {title}")
    value = re.sub(r"[^A-Za-z0-9()' -]+", "", value)
    value = re.sub(r"\s+", " ", value).strip(" .-")[:150].rstrip(" .-")
    base = value or "Untitled Work"
    name = base + ".txt"
    n = 2
    while name.casefold() in used:
        name = f"{base} ({n}).txt"
        n += 1
    used.add(name.casefold())
    return name

def header(work: dict, source_url: str) -> str:
    values = {
        "Title": work["title"],
        "Author": work["author"],
        "Date": work.get("date") or "Not stated in the source edition",
        "Translator": work.get("translator") or "Not applicable; original English text",
        "Editor": work.get("editor") or "Not stated in the source edition",
        "Source Edition": work.get("source_edition") or "Project Gutenberg public-domain edition; original imprint not stated in the source record.",
        "Source URL": source_url,
        "Description": work["description"],
        "Rights Status": RIGHTS_STATUS,
        "Rights Notes": work.get("rights_notes") or RIGHTS_NOTES,
    }
    return "\n".join(f"{key}: {values[key]}" for key in HEADERS) + "\n\n"

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-list", required=True, type=Path)
    parser.add_argument("--inventory", action="append", default=[], type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--minimum-words", type=int, default=1200)
    parser.add_argument("--max-accepted", type=int, default=None,
                        help="Stop after this many complete texts pass all validation checks")
    args = parser.parse_args()

    works = json.loads(args.work_list.read_text(encoding="utf-8"))
    inventory_authors, inventory_titles = load_inventory(args.inventory)
    print(f"INVENTORY AUTHORS: {len(inventory_authors):,}; DISTINCT TITLES: {len(inventory_titles):,}")

    eligible = []
    excluded_authors = []
    excluded_titles = []
    seen_ids = set()
    for work in works:
        if work["id"] in seen_ids:
            continue
        seen_ids.add(work["id"])
        duplicate_author = author_is_in_inventory(work["author"], inventory_authors)
        if duplicate_author:
            excluded_authors.append((work["author"], work["title"], duplicate_author))
            continue
        if normalize_title(work["title"]) in inventory_titles:
            excluded_titles.append((work["author"], work["title"]))
            continue
        eligible.append(work)

    print(f"CANDIDATES: {len(works)}; NEW-AUTHOR CANDIDATES: {len(eligible)}")
    for author, title, match in excluded_authors:
        print(f"SKIP EXISTING AUTHOR: {author} — {title} (inventory: {match})")
    for author, title in excluded_titles:
        print(f"SKIP EXISTING TITLE: {author} — {title}")

    session = get_session()
    accepted: list[tuple[dict, str, str, int]] = []
    accepted_author_keys: set[tuple[str, ...]] = set()
    failed = []
    for index, work in enumerate(eligible, 1):
        if args.max_accepted is not None and len(accepted) >= args.max_accepted:
            print(f"REACHED ACCEPTED-TEXT TARGET: {args.max_accepted:,}; stopping further downloads")
            break
        author_key = tuple(sorted(canonical_author_tokens(work["author"])))
        if author_key in accepted_author_keys:
            print(f"SKIP SAME AUTHOR ALREADY ACCEPTED: {work['author']} — {work['title']}")
            continue
        print(f"[{index}/{len(eligible)}] Fetching #{work['id']} — {work['title']} ({work['author']})")
        try:
            raw, source_url = download_text(session, int(work["id"]))
            body = clean_prose(extract_gutenberg_body(raw, work))
            words = block_words(body)
            if body[:500].strip().casefold().startswith(("contents", "table of contents", "illustrations", "list of illustrations")):
                raise ValueError("Opening text is still a contents/illustrations page")
            if "\ufffd" in body or "\x00" in body:
                raise ValueError("Text contains replacement or null characters")
            if "_" in body:
                raise ValueError("Plain-text emphasis underscores remain after cleanup")
            first_line = next((line.strip() for line in body.splitlines() if line.strip()), "")
            normalized_first_line = re.sub(
                r"^[^A-Za-z0-9]+|[^A-Za-z0-9]+$", "", first_line
            ).strip()
            heading_ok = bool(re.fullmatch(
                r"(?:PREFACE(?: BY THE (?:EDITOR|AUTHOR))?|PREFATORY NOTE|INTRODUCTION|"
                r"FOREWORD|DEDICATION|TO THE READER|PROLOGUE|PRELUDE|"
                r"INTRODUCTORY NOTE|CHAPTER(?: [IVXLCDM0-9]+)?|BOOK(?: [IVXLCDM0-9]+)?|"
                r"SERMON(?: [IVXLCDM0-9]+)?|A SERMON|TRANSUBSTANTIATION)",
                normalized_first_line, re.I
            ))
            # Short uppercase section titles (e.g. "GOD'S WORLD") are valid
            # first headings, but reject isolated title-page names and boilerplate.
            excluded_stub_headings = {
                "ETC", "LIFE", "JAMES ALBERT", "WORDSWORTH",
                "TRANSCRIBER'S NOTES", "TRANSCRIBER'S NOTE",
            }
            upper_heading_ok = (
                normalized_first_line.isupper()
                and 2 <= len(normalized_first_line.split()) <= 14
                and normalized_first_line not in excluded_stub_headings
            )
            if first_line and len(first_line.split()) < 3 and not (heading_ok or upper_heading_ok):
                raise ValueError(f"Opening begins with a fragment/title stub: {first_line!r}")
            opening_letters = re.search(r"[A-Za-z]", body[:300])
            if opening_letters and opening_letters.group(0).islower():
                raise ValueError("Opening begins mid-sentence or with lowercase prose")
            if re.search(r"(?im)^\s*(?:start|end) of (?:the )?project gutenberg", body[:1200]):
                raise ValueError("Gutenberg wrapper text remains at the opening")
            odd = len(re.findall(r"[^\w\s.,;:!?…’‘“”\"'()\[\]{}—–\-/]", body)) / max(1, len(body))
            if odd > 0.012:
                raise ValueError(f"Suspicious punctuation/encoding ratio ({odd:.2%}); possible OCR damage")
            if words < args.minimum_words:
                raise ValueError(f"only {words:,} body words; minimum is {args.minimum_words:,}")
            # Never accept text with a Gutenberg wrapper still embedded in the body.
            lowered = body.casefold()
            if "start of the project gutenberg ebook" in lowered or "end of the project gutenberg ebook" in lowered:
                raise ValueError("Gutenberg wrapper marker remains inside the extracted body")
            if "holypig.com" in lowered or "ebook" in lowered and "www.gutenberg.org" in lowered:
                raise ValueError("Detected unrelated eBook/site boilerplate in the body")
            accepted.append((work, source_url, body, words))
            accepted_author_keys.add(author_key)
            print(f"  ACCEPTED: {words:,} words; {len(body):,} characters")
        except Exception as exc:
            failed.append((work["author"], work["title"], str(exc)))
            print(f"  REJECTED: {exc}")
        time.sleep(0.45)

    if not accepted:
        raise RuntimeError("No complete texts passed validation; refusing to create an empty ZIP")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    used_names: set[str] = set()
    with zipfile.ZipFile(args.out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for work, source_url, body, words in accepted:
            filename = safe_filename(work["author"], work["title"], used_names)
            content = header(work, source_url) + body + "\n"
            archive.writestr(filename, content.encode("utf-8"))

    # Re-open and validate the finished ZIP. Only TXT entries are permitted.
    with zipfile.ZipFile(args.out, "r") as archive:
        bad = archive.testzip()
        if bad:
            raise RuntimeError(f"ZIP CRC test failed: {bad}")
        names = archive.namelist()
        if len(names) != len(accepted) or any(not name.endswith(".txt") for name in names):
            raise RuntimeError("ZIP contains an unexpected file count or non-TXT entry")
        for name in names:
            data = archive.read(name).decode("utf-8")
            if not all(re.search(rf"(?m)^{re.escape(field)}:", data) for field in HEADERS):
                raise RuntimeError(f"Importer metadata header missing from {name}")
            if len(data) < 4000:
                raise RuntimeError(f"Suspiciously small TXT file: {name}")

    total_words = sum(item[3] for item in accepted)
    print("\n=== BATCH 025 BUILD REPORT ===")
    print(f"Accepted full texts: {len(accepted)}")
    print(f"Rejected / unavailable: {len(failed)}")
    print(f"Total body words: {total_words:,}")
    print(f"ZIP bytes: {args.out.stat().st_size:,}")
    print(f"ZIP path: {args.out}")
    for work, _url, _body, words in accepted:
        print(f"INCLUDED: {work['author']} — {work['title']} ({words:,} words)")
    for author, title, reason in failed:
        print(f"FAILED: {author} — {title}: {reason}")
    return 0

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        raise
