"""Offline catalogues for the read-only faculty publication preview."""
import gzip
import html
import re
from pathlib import Path

from bs4 import BeautifulSoup

import json
import unicodedata
from dataclasses import dataclass
from urllib.parse import urljoin

from app.store import doi_key

YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
CREDIT_SEPARATOR = re.compile(r"[,，、;；\n]+|\s+and\s+", re.I)


@dataclass(frozen=True)
class Work:
    title: str
    authors: tuple[str, ...]
    year: int | None
    venue: str
    url: str
    doi: str | None
    source: str
    alternate_years: tuple[int, ...] = ()
    local_id: int | None = None
    event_years: tuple[int, ...] = ()
    event_name: str = ""
    pages: str = ""


def normalize(text):
    return "".join(char for char in unicodedata.normalize("NFKC", text or "").casefold() if char.isalnum())


def years(text):
    return {int(match) for match in YEAR.findall(str(text or ""))}


def doi_from(value):
    return doi_key(value.rstrip(".,;") if isinstance(value, str) else value)


def credits(text):
    if re.fullmatch(r"[\u3400-\u9fff]+(?:\s+[\u3400-\u9fff]+)+", text or ""):
        parts = text.split()
        if any(len(part) == 1 for part in parts):
            return ("".join(parts),)
        return tuple(p.removesuffix("等") for p in parts)
    return tuple(part.strip() for part in CREDIT_SEPARATOR.split(text or "") if part.strip())


def publisher_works(body, url):
    soup = BeautifulSoup(body, "html.parser")
    tags = {}
    for node in soup.find_all("meta", attrs={"name": True, "content": True}):
        tag = node["name"].casefold()
        if tag.startswith("citation_") and (value := node["content"].strip()):
            tags.setdefault(tag, []).append(value)
    author_sets = [credits(value) for value in tags.get("citation_authors", [])]
    if not author_sets:
        author_sets = [tuple(tags.get("citation_author", []))]
    venues = tags.get("citation_journal_title") or tags.get("citation_conference_title") or []
    if not venues:
        return []
    printed = sorted(years(" ".join(tags.get("citation_publication_date", []) + tags.get("citation_date", []))))
    if not printed and (formatted := soup.select_one("p#cp-cont")):
        # Older issue pages may omit citation_date while showing the journal's formatted citation.
        cited_years = years(formatted.get_text(" ", strip=True))
        if len(cited_years) == 1:
            printed = list(cited_years)
    online = years(" ".join(tags.get("citation_online_date", []))) - set(printed)
    return [Work(title, author_sets[min(index, len(author_sets) - 1)], printed[0] if printed else None,
                 venues[min(index, len(venues) - 1)], url, doi_from((tags.get("citation_doi") or [None])[0]),
                 "publisher", tuple(sorted(online)))
            for index, title in enumerate(tags.get("citation_title", []))]


CONFIG = Path(__file__).resolve().parents[1] / "config/faculty_journals.json"


def rules():
    return json.loads(CONFIG.read_text(encoding="utf-8"))


def target(rule, year, issue, page):
    if not rule or year <= rule.get("volume_offset", 0) or not 1 <= issue <= rule["max_issue"]:
        return ""
    if rule["type"] == "article" and not page:
        return ""
    return rule["url"].format(year=year, issue=issue, page=page,
                              volume=year - rule.get("volume_offset", 0))


def volume_conflict(rule, year, group):
    if not rule or "volume_offset" not in rule:
        return False
    for row, *_ in group:
        raw = re.sub(r"\s+", "", unicodedata.normalize("NFKC", row["引文"]))
        volume = re.search(rf"{year}年?[,.:]?(\d{{1,3}})卷?(?:\(|第)", raw)
        if volume and int(volume[1]) != year - rule["volume_offset"]:
            return True
    return False


def parse_page(rule, venue, year, url, body):
    if rule["type"] == "article":
        return [w for w in publisher_works(body, url) if w.year == year and w.venue == venue]
    soup = BeautifulSoup(body, "html.parser")
    works = []
    for row in soup.select(rule["row"]):
        link, authors = row.select_one(rule["link"]), row.select_one(rule["author"])
        if not link or not authors:
            continue
        href = urljoin(url, link["href"])
        title = link.get_text(strip=True)
        if re.fullmatch(re.escape(url) + r"/\d+", href) and title and not title.startswith(f"《{venue}》"):
            works.append(Work(title, credits(authors.get_text(strip=True)), year, venue, href, None, "issue"))
    return works


def dblp_works(path: Path, prefixes):
    """Stream the DBLP XML dump without loading a DTD or expanding XML entities."""
    end = re.compile(rb"</(?:article|inproceedings|www|incollection|book|proceedings|phdthesis|mastersthesis|data|person)>")
    titles = re.compile(rb"<title>(.*?)</title>", re.S)
    def decode(value):
        return html.unescape(re.sub(r"<[^>]*>", "", value.decode(encoding)))

    with gzip.open(path) as source:
        header = source.peek(150)[:150]
        encoding = "latin1" if re.search(rb"encoding=['\"](?:ISO-8859-1|latin1)", header, re.I) else "utf-8"
        tail = b""
        while chunk := source.read(2**20):
            data = tail + chunk
            start = 0
            for match in end.finditer(data):
                pos, start = start, match.end()
                if match[0] not in (b"</article>", b"</inproceedings>"):
                    continue
                found = titles.search(data, pos, match.start())
                if not found:
                    continue
                title = decode(found[1]).rstrip(".")
                if normalize(title[:50])[:16] not in prefixes:
                    continue
                record = data[pos:match.start()]
                key = re.search(rb'\bkey="([^"]+)"', record)
                year = re.search(rb"<year>(\d{4})</year>", record)
                venue = re.search(rb"<(?:journal|booktitle)>(.*?)</", record)
                if not (key and year and venue) or b'publtype="withdrawn"' in record:
                    continue
                authors = tuple(re.sub(r" \d{4}$", "", decode(a))
                                for a in re.findall(rb"<author\b[^>]*>(.*?)</author>", record))
                doi = re.search(rb'<ee\b[^>]*>https?://(?:dx\.)?doi\.org/([^<]+)</ee>', record)
                yield Work(title, authors, int(year[1]), decode(venue[1]),
                           "https://dblp.org/rec/" + decode(key[1]),
                           doi_from("https://doi.org/" + decode(doi[1])) if doi else None, "dblp")
            tail = data[start:]
            if len(tail) > 16 * 1024 * 1024:
                raise ValueError("DBLP record exceeds size limit")
