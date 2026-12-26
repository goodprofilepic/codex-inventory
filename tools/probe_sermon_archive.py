#!/usr/bin/env python3
import csv
import json
import re
import sys
from html import unescape
from pathlib import Path
import requests

sys.path.insert(0, "scripts")
import build_gutenberg_batch025 as builder

BASE = "https://thesermonarchive.org/wp-json/tsa/v1"

def get_json(url, timeout=(8, 25)):
    r = requests.get(url, timeout=timeout, headers={"User-Agent":"ScriptoriumResearch/1.0"})
    r.raise_for_status()
    return r.json()

def scrape_preachers_page():
    url = "https://thesermonarchive.org/preachers/"
    r = requests.get(url, timeout=(8, 25), headers={"User-Agent":"ScriptoriumResearch/1.0"})
    r.raise_for_status()
    pattern = re.compile(r"""<a[^>]+href=["']/?preachers/([^"']+?)/?["'][^>]*>(.*?)</a>""", re.I | re.S)
    found = {}
    for slug, label in pattern.findall(r.text):
        name = re.sub(r"<[^>]+>", " ", label)
        name = re.sub(r"\\s+", " ", unescape(name)).strip()
        if name and name.casefold() not in {"preachers"}:
            found[slug.strip("/")] = name
    return [{"name": name, "slug": slug} for slug, name in found.items()]

def main():
    authors, titles = builder.load_inventory([Path("batch029/inventory.csv")])
    try:
        raw = get_json(BASE + "/preachers")
        print("API_TYPE:", type(raw).__name__)
        if isinstance(raw, dict):
            print("API_KEYS:", list(raw.keys()))
            entries = raw.get("preachers") or raw.get("data") or raw.get("items") or raw.get("results") or []
        elif isinstance(raw, list):
            entries = raw
        else:
            entries = []
    except Exception as exc:
        print("API_PREACHERS_FAILED:", type(exc).__name__, str(exc)[:400])
        entries = scrape_preachers_page()
        print("PREACHERS_SOURCE: static HTML listing")
    print("PREACHERS_RETURNED:", len(entries))
    print("SAMPLE_JSON:", json.dumps(entries[:3], ensure_ascii=False)[:3500])

    new = []
    existing = []
    for p in entries:
        if not isinstance(p, dict):
            continue
        name = str(p.get("name") or p.get("title") or p.get("preacher") or "").strip()
        slug = str(p.get("slug") or p.get("id") or "").strip()
        if not name or not slug:
            continue
        if builder.author_is_in_inventory(name, authors):
            existing.append((name, slug))
        else:
            new.append((name, slug))
    print("NEW_AUTHORS:", len(new))
    print("EXISTING_AUTHORS:", len(existing))
    for name, slug in new:
        print(f"NEW_PREACHER: {name} | {slug}")
    print("EXISTING_SAMPLE:", existing[:80])

    # Probe the public read-only sermon list schema without selecting text yet.
    for name, slug in new[:1]:
        try:
            sample = get_json(BASE + "/sermons?preacher=" + requests.utils.quote(slug) + "&page=1", timeout=(5,10))
            if isinstance(sample, dict):
                items = sample.get("items") or []
                print(f"SERMON_SCHEMA {slug}: keys={list(sample.keys())}; total={sample.get('total')}; sample={json.dumps(items[:2],ensure_ascii=False)[:1800]}")
                for item in items[:1]:
                    api = item.get("api")
                    if not api:
                        continue
                    detail = get_json(api, timeout=(5,10))
                    print(f"SERMON_DETAIL {slug}/{item.get('title','')}: keys={list(detail.keys()) if isinstance(detail,dict) else type(detail).__name__}")
                    if isinstance(detail, dict):
                        for key in ("title","preacher","source","collection","preached_on","language","word_count","cleanup_level","texts","refs"):
                            if key in detail:
                                value = detail[key]
                                rendered = value if isinstance(value,str) else json.dumps(value,ensure_ascii=False)
                                print(f"DETAIL_FIELD {key}: {rendered[:1800]}")
                        texts = detail.get("texts")
                        if isinstance(texts, dict):
                            for lang, item in texts.items():
                                rendered = item if isinstance(item,str) else json.dumps(item,ensure_ascii=False)
                                print(f"TEXT_VARIANT {lang}: {rendered[:1400]}")
                        elif isinstance(texts, list):
                            for item in texts[:2]:
                                rendered = item if isinstance(item,str) else json.dumps(item,ensure_ascii=False)
                                print(f"TEXT_VARIANT: {rendered[:1400]}")
            else:
                print(f"SERMON_SCHEMA {slug}: type={type(sample).__name__}; sample={json.dumps(sample,ensure_ascii=False)[:1800]}")
        except Exception as e:
            print("SERMON_PROBE_ERROR:",slug,type(e).__name__,str(e)[:400])
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
