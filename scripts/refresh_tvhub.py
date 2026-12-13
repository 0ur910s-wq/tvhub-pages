#!/usr/bin/env python3
"""Refresh TV Hub public snapshots that the private-source workflow does not cover yet.

Runs in GitHub Actions (full internet access; skai.gr / megatv.com are not
reachable from every network). Tasks:
  1. SKAI: refresh episode snapshots for the existing SKAI shows
     (official season page + ajax pagination), merging with previous data.
  2. MEGA current series: discover the official program pages for the
     current fiction titles, collect episodes, write snapshots and add
     catalog entries to the built bundle if missing.
  3. ERT classics: refresh the "Παλιές Αγαπημένες Σειρές" and
     "Κλασσικές Παιδικές Σειρές" snapshots from the public ERTFLIX API
     and add catalog entries to the built bundle if missing.

Only public episode metadata and official links are stored. Existing data
is never deleted: a failed fetch keeps the previous snapshot untouched.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "channel-episodes"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; TVHub episode index/1.0)",
           "Accept-Language": "el,en;q=0.8"}
TIMEOUT = 30
CHECKED_AT = datetime.now(timezone.utc).isoformat(timespec="seconds")
TODAY = datetime.now(timezone.utc).strftime("%d/%m/%Y")

MEGA_CURRENT = [
    ("Νταντά της γειτονιάς", ["ntanta"]),
    ("Κάμπινγκ", ["kampigk", "camping", "kampink"]),
    ("Σύγκρουση", ["sygkrousi", "sigkrousi", "sygkrous"]),
    ("Δύο Μαύρα Πουκάμισα", ["poukamisa", "poukamissa"]),
]


def get(url):
    try:
        r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
        r.raise_for_status()
        return r
    except requests.RequestException as exc:
        print(f"WARN fetch {url}: {exc}", file=sys.stderr)
        return None


def soup_for(url):
    r = get(url)
    return BeautifulSoup(r.text, "html.parser") if r else None


def write_snapshot(path: Path, snapshot: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")


def key_for(url: str) -> str:
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]


DATE_RE = re.compile(r"(?<!\d)(\d{1,2}[./-]\d{1,2}[./-]20\d{2})(?!\d)")
ISO_DATE_RE = re.compile(r"(?<!\d)(20\d{2}-\d{2}-\d{2})(?!\d)")


def episode_item(title, url):
    title = re.sub(r"\s+", " ", title or "").strip()
    if not title:
        title = urlparse(url).path.rstrip("/").split("/")[-1].replace("-", " ")
    item = {"title": title, "url": url, "publishedAt": None}
    m = DATE_RE.search(f"{title} {url}")
    if m:
        item["dateLabel"] = "Ημερομηνία στο επίσημο listing"
        item["dateText"] = m.group(1).replace(".", "/").replace("-", "/")
    else:
        m = ISO_DATE_RE.search(url)
        if m:
            y, mo, d = m.group(1).split("-")
            item["dateLabel"] = "Ημερομηνία στο επίσημο listing"
            item["dateText"] = f"{d}/{mo}/{y}"
    return item


def anchors(soup, base_url, predicate):
    found = []
    for a in soup.select("a[href]"):
        href = urljoin(base_url, a.get("href", ""))
        if predicate(href):
            title = a.get_text(" ", strip=True) or a.get("title", "") or a.get("aria-label", "")
            found.append(episode_item(title, href))
    return found


def dedupe(items):
    seen, out = set(), []
    for it in items:
        if it["url"] not in seen:
            seen.add(it["url"])
            out.append(it)
    return out


# ---------------------------------------------------------------- SKAI
def refresh_skai() -> None:
    for path in sorted((DATA / "skai").glob("*.json")):
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        url = old.get("sourceUrl", "")
        page = soup_for(url)
        if page is None:
            print(f"SKAI keep previous (unreachable): {url}")
            continue
        collected = anchors(page, url, lambda h: "/tv/episode/" in urlparse(h).path)
        control = page.select_one(".more_episodes_show")
        if control:
            m = re.search(r"(\d+)", control.get("name2", ""))
            full_pages = int(control.get("name", "0") or 0)
            if m:
                show_id = m.group(1)
                for page_num in range(1, min(full_pages + 1, 60) + 1):
                    ajax = f"https://www.skai.gr/tv/ajaxshowsepisode/{show_id}/{page_num}"
                    r = get(ajax)
                    if not r or not r.text.strip():
                        break
                    items = anchors(BeautifulSoup(r.text, "html.parser"), ajax,
                                    lambda h: "/tv/episode/" in urlparse(h).path)
                    if not items:
                        break
                    collected.extend(items)
        collected = dedupe(collected)
        if not collected:
            print(f"SKAI keep previous (no episodes found): {url}")
            continue
        merged = dedupe(collected + old.get("episodes", []))
        write_snapshot(path, {
            "sourceUrl": url, "episodeListUrl": url, "checkedAt": CHECKED_AT,
            "coverageNote": f"{len(merged)} καταχωρίσεις που επέστρεψε η επίσημη λίστα",
            "episodes": merged,
        })
        print(f"SKAI {url}: {len(old.get('episodes', []))} -> {len(merged)} episodes")


# ---------------------------------------------------------------- MEGA
def mega_episode_cards(soup, program_page=False):
    if program_page:
        cards = soup.select(".list--videos article.card--video")
    else:
        content = soup.select_one(".list__content")
        cards = content.select("article") if content else []
    out = []
    for card in cards:
        a = card.select_one('.card__title a[href*="/tvshows/"]')
        if not a:
            continue
        title = " ".join(a.get_text(" ", strip=True).split()).rstrip(" -–—")
        url = urljoin("https://www.megatv.com", a.get("href", ""))
        if title:
            out.append(episode_item(title, url))
    return dedupe(out)


def mega_discover(title, slugs):
    """Find the official /ekpompes/<id>/<slug>/ page for a current series."""
    candidates = []
    for start in ("https://www.megatv.com/ekpompes/",
                   f"https://www.megatv.com/?s={quote(title)}"):
        page = soup_for(start)
        if page is None:
            continue
        for a in page.select("a[href*='/ekpompes/']"):
            href = urljoin(start, a.get("href", ""))
            if re.search(r"/ekpompes/\d+/", href):
                candidates.append((a.get_text(" ", strip=True), href))
    for text, href in candidates:
        if title.casefold() in text.casefold() or any(s in href for s in slugs):
            return href
    return None


def refresh_mega_current(new_entries):
    for title, slugs in MEGA_CURRENT:
        program_url = mega_discover(title, slugs)
        if not program_url:
            print(f"MEGA current not found: {title}")
            continue
        page = soup_for(program_url)
        if page is None:
            print(f"MEGA current unreachable: {title} {program_url}")
            continue
        link = next((a for a in page.select('a[href*="/episodes?"][href*="id=S"]')
                     if "tvshows" in str(a.get("href", ""))), None)
        list_url = urljoin(program_url, link.get("href")) if link else program_url
        episodes = []
        if link:
            page_url, visited = list_url, set()
            for _ in range(100):
                if not page_url or page_url in visited:
                    break
                visited.add(page_url)
                listing = soup_for(page_url)
                if listing is None:
                    break
                episodes.extend(mega_episode_cards(listing))
                nxt = None
                for a in listing.select('a[href*="/episodes/page/"]'):
                    label = " ".join(a.get_text(" ", strip=True).casefold().split())
                    if "next" in label or "επόμενη" in label or "next" in " ".join(a.get("class", [])).casefold():
                        nxt = urljoin(page_url, a.get("href", ""))
                        break
                page_url = nxt
        else:
            episodes = mega_episode_cards(page, program_page=True)
        episodes = dedupe(episodes)
        if not episodes:
            print(f"MEGA current no episodes parsed: {title} {program_url}")
            continue
        og = page.find("meta", attrs={"property": "og:image"})
        desc = page.find("meta", attrs={"property": "og:description"})
        key = key_for(program_url)
        write_snapshot(DATA / "mega" / f"{key}.json", {
            "programTitle": title, "programUrl": program_url,
            "sourceUrl": list_url, "episodeListUrl": list_url,
            "checkedAt": CHECKED_AT,
            "coverageNote": f"{len(episodes)} καταχωρίσεις που επέστρεψε η επίσημη λίστα",
            "episodes": episodes,
        })
        new_entries.append({
            "title": title, "channel": "mega", "category": "Σειρές",
            "url": program_url,
            "description": (desc.get("content", "").strip() if desc else "")
                           or "Τρέχουσα σειρά του MEGA με επεισόδια στο megatv.com.",
            "snapshot": f"data/channel-episodes/mega/{key}.json",
            "image": og.get("content") if og else None,
        })
        print(f"MEGA current {title}: {len(episodes)} episodes ({program_url})")


# ---------------------------------------------------------------- ERT
def refresh_ert_classics(new_entries):
    series = []
    for tpl in ("Series%20Guest", "Home%20Guest"):
        r = get(f"https://live.ertflix.gr/api/template?template={tpl}&lang=el_GR")
        if not r:
            continue
        for rail in r.json().get("rails", []):
            if rail.get("title") in ("Παλιές Αγαπημένες Σειρές", "Κλασσικές Παιδικές Σειρές"):
                for c in rail.get("items", []):
                    if c["id"] not in [s["id"] for s in series]:
                        series.append(c)
    for c in series:
        url = f"https://live.ertflix.gr/details/{c['id']}"
        r = get(f"https://live.ertflix.gr/api/details?contentId={c['id']}&lang=el_GR")
        if not r:
            print(f"ERT classics unreachable: {c['title']}")
            continue
        d = r.json()
        episodes = [{"title": ep.get("title") or f"Επεισόδιο {i + 1}",
                     "url": f"https://live.ertflix.gr/details/{ep['id']}",
                     "publishedAt": None}
                    for i, ep in enumerate(d.get("episodes", [])) if ep.get("id")]
        if not episodes:
            print(f"ERT classics no episodes: {c['title']}")
            continue
        key = key_for(url)
        write_snapshot(DATA / "ert-classics" / f"{key}.json", {
            "sourceUrl": url, "episodeListUrl": url, "checkedAt": CHECKED_AT,
            "coverageNote": f"{len(episodes)} καταχωρίσεις που επέστρεψε η επίσημη λίστα",
            "episodes": episodes,
        })
        poster = d.get("poster") or c.get("image")
        new_entries.append({
            "title": d.get("title") or c["title"], "channel": "ert",
            "category": "Παλιές σειρές", "url": url,
            "description": " ".join((d.get("description") or "").split())[:220]
                           or "Παλιά αγαπημένη σειρά της ΕΡΤ στο ERTFLIX.",
            "snapshot": f"data/channel-episodes/ert-classics/{key}.json",
            "image": ("https://live.ertflix.gr" + poster)
                     if poster and poster.startswith("/") else poster,
        })
        print(f"ERT classics {c['title']}: {len(episodes)} episodes")


# ---------------------------------------------------------------- bundle
def patch_bundle(entries):
    bundles = sorted((ROOT / "assets").glob("index-*.js"))
    if not bundles:
        print("WARN no bundle found", file=sys.stderr)
        return
    path = bundles[0]
    s = path.read_text(encoding="utf-8")
    rows, jv, vv = [], [], []
    for e in entries:
        if e["url"] in s:
            continue
        rows.append(json.dumps([e["title"], e["channel"], e["category"],
                                e["url"], e["description"]], ensure_ascii=False))
        jv.append(f"{json.dumps(e['url'], ensure_ascii=False)}:"
                  f"{{snapshotUrl:{json.dumps(e['snapshot'])},"
                  f"episodeListUrl:{json.dumps(e['url'], ensure_ascii=False)}}}")
        if e.get("image"):
            vv.append(f"{json.dumps(e['title'], ensure_ascii=False)}:"
                      f"{json.dumps(e['image'], ensure_ascii=False)}")
    if rows:
        i = s.find("Gm=[")
        j, depth, instr, esc = i + 3, 0, False, False
        while j < len(s):
            ch = s[j]
            if instr:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    instr = False
            else:
                if ch == '"':
                    instr = True
                elif ch == "[":
                    depth += 1
                elif ch == "]":
                    depth -= 1
                    if depth == 0:
                        break
            j += 1
        s = s[:j] + "," + ",".join(rows) + s[j:]
        s = s.replace("Jv={", "Jv={" + ",".join(jv) + ",", 1)
        if vv:
            s = s.replace("Vv={", "Vv={" + ",".join(vv) + ",", 1)
        print(f"Bundle: added {len(rows)} catalog entries")
    s = re.sub(r"Επεισόδια \d{2}/\d{2}/\d{4}", f"Επεισόδια {TODAY}", s)
    path.write_text(s, encoding="utf-8")


def main():
    entries = []
    refresh_skai()
    refresh_mega_current(entries)
    refresh_ert_classics(entries)
    patch_bundle(entries)
    print("Done.")


if __name__ == "__main__":
    main()
