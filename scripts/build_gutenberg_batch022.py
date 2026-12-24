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

def person_candidates(name: str) -> list[str]:
    # A work attributed to multiple named authors is blocked if either author
    # already appears in the Library; this avoids accidental author repeats.
    pieces = re.split(r"\s+(?:and|&)\s+", name or "", flags=re.I)
    return [p.strip(" ,;") for p in pieces if p.strip(" ,;")]

def identity(name: str) -> tuple[str, str]:
    raw = ascii_fold(name or "").strip()
    if "," in raw:
        first_piece, rest = raw.split(",", 1)
        surname_tokens = name_parts(first_piece)
        given_tokens = name_parts(rest)
    else:
        tokens = name_parts(raw)
        surname_tokens = tokens[-2:] if len(tokens) >= 2 and tokens[-1] in {"gould"} else tokens[-1:]
        given_tokens = tokens[:-len(surname_tokens)] if surname_tokens else []
    surname = " ".join(surname_tokens)
    first = given_tokens[0] if given_tokens else ""
    return surname, first[:1]

def authors_equivalent(a: str, b: str) -> bool:
    ap, bp = name_parts(a), name_parts(b)
    if not ap or not bp:
        return False
    if ap == bp or sorted(ap) == sorted(bp):
        return True
    asur, afirst = identity(a)
    bsur, bfirst = identity(b)
    if asur and bsur and asur == bsur and afirst and bfirst and afirst == bfirst:
        return True
    # Initials may be expanded or contracted in authority exports.
    if asur and bsur and asur == bsur:
        a_initials = [x[0] for x in ap[:-1] if x]
        b_initials = [x[0] for x in bp[:-1] if x]
        if a_initials and b_initials and a_initials[0] == b_initials[0]:
            return True
    return False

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

def extract_gutenberg_body(raw: str) -> str:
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

    text = raw[start.end():end.start()].replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\x0c", "\n\n")
    text = re.sub(r"(?<=\w)-\s*\n\s*(?=[a-z])", "", text)
    lines = [re.sub(r"[ \t]+$", "", line) for line in text.split("\n")]

    # Remove obvious isolated page numbers, while preserving numbered sections.
    cleaned_lines = []
    for i, line in enumerate(lines):
        if re.fullmatch(r"\s*\d{1,4}\s*", line):
            prev_blank = i == 0 or not lines[i - 1].strip()
            next_blank = i == len(lines) - 1 or not lines[i + 1].strip()
            if prev_blank or next_blank:
                continue
        cleaned_lines.append(line)
    text = "\n".join(cleaned_lines)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()

    # Prefer the first substantial prose paragraph after the contents page(s).
    # This retains an immediately preceding Preface/Introduction/Chapter heading.
    blocks = [re.sub(r"[ \t]*\n[ \t]*", " ", b).strip()
              for b in re.split(r"\n\s*\n", text)]
    blocks = [b for b in blocks if b]
    if not blocks:
        raise ValueError("No body text remains after Gutenberg wrapper removal")

    contents_positions = [
        i for i, b in enumerate(blocks[:60])
        if re.fullmatch(r"(?:TABLE OF )?CONTENTS\.?", b.strip(), re.I)
    ]
    search_from = contents_positions[-1] + 1 if contents_positions else 0

    body_start = None
    for i in range(search_from, len(blocks)):
        b = blocks[i]
        if boilerplate(b):
            continue
        words = block_words(b)
        if len(b) >= 130 and words >= 22:
            body_start = i
            break

    if body_start is None:
        # Some short sermons begin with a Bible quotation and then the sermon.
        # Use the first substantial block, but never include the Gutenberg title page.
        for i, b in enumerate(blocks):
            if not boilerplate(b) and len(b) >= 95 and block_words(b) >= 16:
                body_start = i
                break

    if body_start is None:
        raise ValueError("Could not identify the start of the actual book text")

    # Retain a nearby section heading immediately before the first body paragraph.
    if body_start > 0 and is_heading(blocks[body_start - 1]):
        body_start -= 1

    body_blocks = blocks[body_start:]
    body_blocks = [b for b in body_blocks if not boilerplate(b)]

    # Drop a terminal index only when it is clearly a back-of-book index.
    index_positions = [
        i for i, b in enumerate(body_blocks)
        if i > max(8, int(len(body_blocks) * 0.75))
        and re.fullmatch(r"(?:GENERAL )?INDEX\.?", b.strip(), re.I)
    ]
    if index_positions:
        body_blocks = body_blocks[:index_positions[-1]]

    # Remove leftover web/eBook notices and isolated production lines.
    body = "\n\n".join(body_blocks)
    body = re.sub(r"(?im)^\s*(?:www\.)?gutenberg\.org\S*\s*$", "", body)
    body = re.sub(r"(?im)^\s*(?:produced by|transcribed by)\s+.{0,120}$", "", body)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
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
    parser.add_argument("--inventory", action="append", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--minimum-words", type=int, default=1200)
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
    failed = []
    for index, work in enumerate(eligible, 1):
        print(f"[{index}/{len(eligible)}] Fetching #{work['id']} — {work['title']} ({work['author']})")
        try:
            raw, source_url = download_text(session, int(work["id"]))
            body = clean_prose(extract_gutenberg_body(raw))
            words = block_words(body)
            if words < args.minimum_words:
                raise ValueError(f"only {words:,} body words; minimum is {args.minimum_words:,}")
            # Never accept text with a Gutenberg wrapper still embedded in the body.
            lowered = body.casefold()
            if "start of the project gutenberg ebook" in lowered or "end of the project gutenberg ebook" in lowered:
                raise ValueError("Gutenberg wrapper marker remains inside the extracted body")
            if "holypig.com" in lowered or "ebook" in lowered and "www.gutenberg.org" in lowered:
                raise ValueError("Detected unrelated eBook/site boilerplate in the body")
            accepted.append((work, source_url, body, words))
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
    print("\n=== BATCH 022 BUILD REPORT ===")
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
