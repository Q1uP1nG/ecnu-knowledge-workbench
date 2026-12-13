"""Discover and verify papers from selected faculty profiles. Writes a JSON preview only."""

import argparse
import json
import re
import sqlite3
import sys
import unicodedata
from collections import Counter
from contextlib import closing
from dataclasses import asdict
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

import httpx
import yaml
from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.collectors.openalex import authorship_names
from app.db import CONFIG, digest
from app.network import CheckedHTTPTransport, GuardedClient, private_networks_for, ReadBudget, ResponseTooLarge, checked_addresses
from app.paper_evidence import DOI
from app.paper_faculty import name_keys
from app.paper_text import clean_paper_text
from scripts.faculty_catalogues import Work, credits, doi_from, normalize, years, publisher_works, rules, target, parse_page, dblp_works


ITEM = re.compile(r"(?m)^[ \t]*(?:\[(\d{1,3})\]|(\d{1,3})[ \t]*(?:、|．|[.)](?=[^\d\r\n])))\s*")
YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
CONFERENCE_YEAR = re.compile(r"\b[A-Z][A-Z0-9]{1,12}\s*['’](\d{2})(?!\d)", re.I)
PROCEEDINGS_YEAR = re.compile(r"\([A-Z][A-Z0-9-]+\s+((?:19|20)\d{2})\)")
PAGE_RANGE = re.compile(r"(?<!\d)(\d{1,6})\s*[-–—−]\s*(\d{1,6})(?!\d)")
VENUE_LEAD = re.compile(r"^(?:the\s+)?(?:\d+(?:st|nd|rd|th)\s+)?(?:international\s+)?"
                        r"(?:conference|congress|symposium|workshop|proceedings|journal|vol\.?|pp\.?)\b", re.I)
VENUE_TAIL = re.compile(r"\s+(?:journal of|proceedings of|vol\.|pp\.)\s*", re.I)
VOLUME = re.compile(r"\bvol\.?\s*(\d+)|(\d+)\s*卷", re.I)
ISSUE = re.compile(r"\bno\.?\s*(\d+)|第\s*(\d+)\s*期", re.I)
YEAR_ISSUE = re.compile(r"\b((?:19|20)\d{2})\s*/\s*(\d{1,2})(?!\d)")
JOCA_ARCHIVE = "https://www.joca.cn/CN/article/showOldVolumn.do"
JOS_ROOT = "https://www.jos.org.cn/"
ORDINALS = dict(zip(("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth"),
                    ("1st", "2nd", "3rd", "4th", "5th", "6th", "7th", "8th", "9th", "10th")))
ORDINAL = re.compile(r"\b(?:" + "|".join(ORDINALS) + r")\b", re.I)
CJK = re.compile(r"[\u3400-\u9fff]")
CITATION_SEPARATOR = re.compile(r"[,，‚；;]+")
CROSSREF = "https://api.crossref.org/works"
OPENALEX = "https://api.openalex.org/works"
PAPER_TYPES = {"journal-article", "proceedings-article", "posted-content", "article", "review",
               "preprint", "conference-paper"}
HTTP_CONFIG = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))["http"]
RESULTS = "代表性成果"


def split_citations(text):
    matches = list(ITEM.finditer(text))
    if not matches:
        return [(i, line.strip()) for i, line in enumerate((line for line in text.splitlines() if line.strip()), 1)]
    prefix = [(0, line.strip()) for line in text[:matches[0].start()].splitlines()
              if YEAR.search(line) or DOI.search(line) or "[J]" in line]
    return prefix + [(int(match[1] or match[2]), " ".join(text[match.end():end].split()))
            for match, end in zip(matches, [m.start() for m in matches[1:]] + [len(text)])
            if text[match.end():end].strip()]


def cites_year(citation, paper_years):
    stated_years = years(citation)
    if stated_years:
        return bool(stated_years.intersection(paper_years))
    short_years = set(CONFERENCE_YEAR.findall(citation))
    return any(f"{year % 100:02d}" in short_years for year in paper_years if year is not None)


def conference_key(text):
    text = ORDINAL.sub(lambda match: ORDINALS[match[0].casefold()], text)
    return normalize(YEAR.sub("", re.sub(r"\([^)]*\)\s*$", "", text)))


def cites_event(citation, work):
    event = conference_key(work.event_name)
    return len(event) >= 20 and event in conference_key(citation)


def same_author_list(citation, authors):
    text = normalize(citation)
    spellings = [name_keys(author) for author in authors]
    return len(spellings) >= 2 and all(any(len(key) >= 3 and key in text for key in options) for options in spellings)


def title_clauses(citation):
    for part in CITATION_SEPARATOR.split(citation):
        clause = VENUE_TAIL.split(part.strip(), maxsplit=1)[0]
        if len(normalize(clause)) >= 7 and not VENUE_LEAD.match(clause):
            yield clause


def matches(citation, work, faculty_keys, *, approximate=False):
    title = searchable_title(work)
    if not title:
        return False
    if not any(faculty_keys.intersection(name_keys(author)) for author in work.authors):
        return False
    year_match = cites_year(citation, (work.year, *work.alternate_years))
    if not year_match and not (cites_year(citation, work.event_years) and cites_event(citation, work)):
        return False
    if title in normalize(citation):
        return True
    if CJK.search(title):
        return False
    clauses = [clause for clause in map(normalize, title_clauses(citation))
               if 0.8 * len(title) <= len(clause) <= 1.2 * len(title)]
    if approximate:
        return any(SequenceMatcher(None, title, clause).ratio() >= 0.9 for clause in clauses)
    if (not work.doi or not cites_event(citation, work) or not same_author_list(citation, work.authors)
            or not set(PAGE_RANGE.findall(work.pages)).intersection(PAGE_RANGE.findall(unicodedata.normalize("NFKC", citation)))):
        return False
    for clause in clauses:
        edits = SequenceMatcher(None, title, clause).get_opcodes()
        if sum(max(b - a, d - c) for op, a, b, c, d in edits if op != "equal") == 1:
            return True
    return False


def contains_title(citation, work):
    title = searchable_title(work)
    return bool(title and title in normalize(citation))


def searchable_title(work):
    title = normalize(work.title)
    return title if len(title) >= (7 if CJK.search(title) else 16) else ""


def read_inventory(path, faculty_ids):
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        return inventory_from_connection(conn, faculty_ids)


def inventory_from_connection(conn, faculty_ids):
    profiles = []
    for ident in faculty_ids:
        row = conn.execute('SELECT source_url, "values" FROM kb_faculty WHERE id=?', (ident,)).fetchone()
        if row is None:
            raise ValueError(f"师资编号 {ident} 不存在")
        raw = json.loads(row[1])
        profile_ids = [item[0] for item in conn.execute(
            """SELECT sibling.faculty_id FROM faculty_person_profiles own
               JOIN faculty_person_profiles sibling USING (person_id) WHERE own.faculty_id=?""", (ident,))]
        profile_ids = profile_ids or [ident]
        placeholders = ",".join("?" for _ in profile_ids)
        linked = set(row[0] for row in conn.execute(
            f"SELECT DISTINCT paper_id FROM paper_faculty_links WHERE faculty_id IN ({placeholders})", profile_ids))
        excluded = set(row[0] for row in conn.execute(
            f"""SELECT DISTINCT record_id FROM research_link_overrides WHERE target_kind='papers'
                AND action='exclude' AND faculty_id IN ({placeholders})""", profile_ids))
        profiles.append((ident, raw["姓名"], row[0], raw.get(RESULTS) or "", linked, excluded))

    papers, keys = {}, {}
    for ident, source, url, content in conn.execute('SELECT id, source_id, source_url, "values" FROM kb_papers'):
        values = json.loads(content)
        doi = doi_from(values.get("DOI/链接"))
        year = years(values.get("发表年份"))
        author_names = tuple(dict.fromkeys(name for field in ("作者", "第一作者", "通讯作者/联系人")
                                           for name in credits(values.get(field))))
        papers[ident] = Work(values["论文标题"], author_names, min(year, default=None),
                             values.get("发表期刊/会议") or "", url or values.get("DOI/链接") or "",
                             doi, source or "library", local_id=ident)
        if doi:
            keys.setdefault(doi, set()).add(ident)
    for key, ident in conn.execute("SELECT key, record_id FROM paper_keys WHERE key LIKE 'doi:%'"):
        if ident in papers:
            keys.setdefault(key, set()).add(ident)
    return profiles, papers, keys


def crossref_year(value):
    parts = (value or {}).get("date-parts") or []
    return parts[0][0] if parts and parts[0] and type(parts[0][0]) is int else None


def crossref_work(item):
    titles = item.get("title") or []
    doi = doi_from(item.get("DOI"))
    if not titles or not doi or item.get("type") not in PAPER_TYPES:
        return None
    found = list(dict.fromkeys(year for field in ("issued", "published-print", "published-online", "published")
                              if (year := crossref_year(item.get(field))) is not None))
    venues = item.get("container-title") or [""]
    event_name = ""
    event_years = set()
    if item["type"] == "proceedings-article":
        event = item.get("event") or {}
        event_name = event.get("name") or venues[-1]
        event_years = {year for field in ("start", "end") if (year := crossref_year(event.get(field))) is not None}
        if not event_years:
            event_years = {int(year) for venue in venues for year in PROCEEDINGS_YEAR.findall(venue)}
    authors = tuple(" ".join(name for name in (author.get("given"), author.get("family")) if name)
                    for author in item.get("author") or [])
    return Work(clean_paper_text(titles[0]) or titles[0], authors, found[0] if found else None,
                venues[0], "https://doi.org/" + doi[4:], doi, "crossref", tuple(found[1:]),
                event_years=tuple(sorted(event_years)), event_name=event_name, pages=item.get("page") or "")


def openalex_work(item):
    title = clean_paper_text(item.get("title"))
    doi = doi_from(item.get("doi"))
    location = (item.get("primary_location") or {}).get("source") or {}
    if not title or not doi or item.get("type") not in PAPER_TYPES:
        return None
    authors = tuple(name for author in item.get("authorships") or [] for name in authorship_names(author))
    return Work(title, authors, item.get("publication_year"), location.get("display_name") or "",
                "https://doi.org/" + doi[4:], doi, "openalex")


def query_title(citation):
    sanitized = re.sub(r"https?://\S+|\S+@\S+|(?<!\d)1[3-9]\d{9}(?!\d)", " ", citation)
    return max(title_clauses(sanitized), key=len, default="")[:300]


class Discovery:
    def __init__(self, client, *, europe_pmc=False, dblp=None):
        self.client = client
        self.europe_pmc = europe_pmc
        self.dblp = dblp
        self.requests = Counter()
        self.journal_indexes = {}

    def fetch(self, url, source, params=None):
        self.requests[source] += 1
        budget = ReadBudget(20, 3 * 1024 * 1024)
        request = self.client.build_request("GET", url, params=params)
        with closing(budget.send(self.client, request)) as response:
            response.raise_for_status()
            return b"".join(budget.chunks(response))

    def publisher(self, url):
        value = urlsplit(url)
        if value.scheme != "https" or not value.hostname or value.username or value.password or value.port not in (None, 443):
            raise ValueError("期刊题录链接必须是公开 HTTPS 地址")
        checked_addresses(value.hostname, 443, private_networks_for(value.hostname, HTTP_CONFIG))
        return publisher_works(self.fetch(url, "publisher"), url)

    def journal_index(self, url):
        if url not in self.journal_indexes:
            self.journal_indexes[url] = BeautifulSoup(self.fetch(url, "journal_index"), "html.parser")
        return self.journal_indexes[url]

    def journal(self, citation, faculty_keys):
        clean = unicodedata.normalize("NFKC", citation)
        # Look up the printed volume, issue and first page from a journal reference.
        geo = re.search(r"(?:^|[.,。》])地理学报[,.:]((?:19|20)\d{2}),(\d{1,3})\((\d{1,2})\):(\d{1,5})[-–—]",
                        re.sub(r"\s+", "", clean))
        if geo:
            year, volume, number, page = map(int, geo.groups())
            rule = rules()["地理学报"]
            url = target(rule, year, number, page)
            if url and volume == year - rule["volume_offset"] and page > 0:
                yield from self.publisher(url)
            return
        found_years = years(clean)
        if len(found_years) != 1:
            return
        year = found_years.pop()
        issue = ISSUE.search(clean)
        year_issue = YEAR_ISSUE.search(clean)
        if "探索与争鸣" in clean:
            ref = re.search(rf"{year}\s*(?:年\s*第?|\(|/)\s*(\d{{1,2}})(?:期|\)|\b)", clean)
            rule = rules()["探索与争鸣"]
            if ref and (url := target(rule, year, int(ref[1]), 0)):
                if url not in self.journal_indexes:
                    self.journal_indexes[url] = parse_page(rule, "探索与争鸣", year, url, self.fetch(url, "tsyzm"))
                yield from self.journal_indexes[url]
            return
        number = int(issue[1] or issue[2]) if issue else int(year_issue[2]) if year_issue else None
        if number is None:
            return

        if "华东师范大学学报" in clean and ("自然科学版" in clean or "理科版" in clean) and issue:
            if page := re.match(r"\s*[:,]\s*(\d{1,6})", clean[issue.end():]):
                url = f"https://xblk.ecnu.edu.cn/CN/Y{year}/V{year}/I{number}/{page[1]}"
                yield from self.publisher(url)
        elif re.search(r"软件学报|\bJournal of Software\b", clean, re.I):
            if volume := VOLUME.search(clean):
                url = f"{JOS_ROOT}jos/article/issue/{year}_{int(volume[1] or volume[2])}_{number}"
                issue_page = self.journal_index(url)
                for link in journal_article_links(issue_page, url, clean, faculty_keys, software=True):
                    yield from self.publisher(link)
        elif re.search(r"[,，]\s*计算机应用\s*(?:[,，]|$)", clean):
            archive = self.journal_index(JOCA_ARCHIVE)
            if url := joca_issue_url(archive, year, number):
                for link in journal_article_links(self.journal_index(url), url, clean, faculty_keys):
                    yield from self.publisher(link)

    def crossref(self, citation, dois):
        if dois:
            for doi in sorted(dois):
                try:
                    payload = json.loads(self.fetch(f"{CROSSREF}/{quote(doi[4:], safe='/')}", "crossref"))
                except httpx.HTTPStatusError as error:
                    if error.response.status_code == 404:
                        continue
                    raise
                if work := crossref_work(payload["message"]):
                    yield work
            return
        payload = json.loads(self.fetch(CROSSREF, "crossref", {"query.bibliographic": query_title(citation), "rows": 5}))
        for item in payload["message"]["items"]:
            if work := crossref_work(item):
                yield work

    def pubmed(self, citation, dois):
        if dois or not years(citation):
            return
        # Use a short title phrase for discovery only. Verification uses the complete record.
        parts = re.split(r"[,，‚;；]|[.!?]\s+|\((?:19|20)\d{2}\)", citation)
        phrases = [re.findall(r"[A-Za-z0-9]+", p) for p in parts
                   if not CJK.search(p) and not VENUE_LEAD.match(p.strip()) and "@" not in p]
        words = max(phrases, key=lambda w: sum(len(x) for x in w if len(x) > 2), default=[])
        if sum(len(x) >= 3 for x in words) < 3:
            return
        phrase = " ".join(words[:10])[:140]
        params = {"query": f'SRC:MED AND TITLE:"{phrase}"', "format": "json",
                  "resultType": "core", "pageSize": 2}
        data = json.loads(self.fetch("https://www.ebi.ac.uk/europepmc/webservices/rest/search",
                                     "europe_pmc", params))
        for item in data["resultList"]["result"]:
            pmid = str(item.get("pmid", ""))
            if item.get("source") != "MED" or not pmid.isdecimal() or not item.get("title"):
                continue
            authors = tuple(f"{a['firstName']} {a['lastName']}" for a in
                            (item.get("authorList") or {}).get("author", [])
                            if a.get("firstName") and a.get("lastName"))
            journal = (item.get("journalInfo") or {}).get("journal") or {}
            if not YEAR.fullmatch(str(item.get("pubYear", ""))):
                continue
            yield Work(clean_paper_text(item["title"]), authors, int(item["pubYear"]),
                       journal.get("title") or "", f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                       doi_from(item.get("doi")), "europe_pmc")

    def openalex(self, citation, dois):
        params = {"select": "title,doi,publication_year,type,authorships,primary_location", "per_page": 5}
        if dois:
            params["filter"] = "doi:" + "|".join(doi[4:] for doi in sorted(dois))
        else:
            params["search"] = query_title(citation)
        payload = json.loads(self.fetch(OPENALEX, "openalex", params))
        for item in payload["results"]:
            if work := openalex_work(item):
                yield work


def joca_issue_url(archive, year, number):
    for row in archive.select("tr"):
        header = row.find("th", recursive=False)
        if header is None or years(header.get_text(" ", strip=True)) != {year}:
            continue
        rows = [row]
        following = row.find_next_sibling("tr")
        while following and not following.find("th", recursive=False):
            rows.append(following)
            following = following.find_next_sibling("tr")
        for issue_row in rows:
            for anchor in issue_row.select("a[href]"):
                label = ISSUE.search(anchor.get_text(" ", strip=True))
                if label and int(label[1] or label[2]) == number:
                    url = urljoin(JOCA_ARCHIVE, anchor["href"])
                    parts = urlsplit(url)
                    if (parts.scheme == "https" and parts.netloc == "www.joca.cn" and not (parts.fragment or parts.query)
                            and re.fullmatch(r"/CN/volumn/volumn_\d+\.shtml", parts.path)):
                        return url
    return None


def journal_article_links(issue_page, issue_url, citation, faculty_keys, *, software=False):
    normalized = normalize(citation)
    exact, by_author = [], []
    for anchor in issue_page.select(".article_title a[href]" if software else "a[href]"):
        url = urljoin(JOS_ROOT if software else issue_url, anchor["href"])
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.netloc != urlsplit(issue_url).netloc
                or parts.fragment or parts.query):
            continue
        pattern = (r"/jos/article/abstract/\d+" if software else
                   r"/CN/(?:Y\d{4}/V\d+/I\d+/\d+|abstract/abstract\d+\.shtml)")
        if not re.fullmatch(pattern, parts.path):
            continue
        title = normalize(anchor.get_text(" ", strip=True))
        if len(title) >= (7 if CJK.search(title) else 16) and title in normalized:
            exact.append(url)
        elif software and (row := anchor.find_parent("li", class_="article_line")):
            context = normalize(row.get_text(" ", strip=True))
            if any(key in context for key in faculty_keys):
                by_author.append(url)
    return list(dict.fromkeys(exact or by_author))[:4]


def unique_works(items):
    by_identity = {}
    for work in items:
        by_identity.setdefault(work.local_id or work.doi or work.url, work)
    return list(by_identity.values())


def local_result(works, citation, faculty_keys, linked, excluded):
    if len(works) != 1:
        return "review", "库内有多个候选题录", works
    work = works[0]
    if work.local_id in linked and work.local_id in excluded:
        return "review", "同一师资分组同时存在关联和人工排除", works
    if work.local_id in excluded:
        return "excluded", "已有人工排除决定", works
    exact = normalize(work.title) in {normalize(part) for part in CITATION_SEPARATOR.split(citation)}
    if work.local_id in linked and (work.doi and work.doi in {doi_from(v) for v in DOI.findall(citation)}
                                    or exact and any(name_keys(a) & faculty_keys for a in work.authors)):
        return "linked", "档案已有关系", works
    if not matches(citation, work, faculty_keys):
        return "review", "库内题录存在歧义或未通过作者、题名和年份核对", works
    return "existing", "库内题录通过作者、题名和年份核对", works


def inspect_citation(citation, faculty_keys, papers, keys, titles, publishers, discovery, linked, excluded):
    dois = {key for value in DOI.findall(citation) if (key := doi_from(value))}
    doi_ids = set().union(*(keys.get(doi, set()) for doi in dois))
    normalized = normalize(citation)
    local_ids = doi_ids | {ident for ident, title in titles.items() if title in normalized}
    if local_ids:
        candidates = [papers[ident] for ident in sorted(local_ids)]
        if dois and (not doi_ids or len(dois) > 1):
            return "review", "主页 DOI 与库内候选标识需要核对", candidates
        return local_result(candidates, citation, faculty_keys, linked, excluded)

    retrieved = [work for work in publishers if contains_title(citation, work)]
    errors = []
    def confirmed_works():
        return [work for work in retrieved if (not dois or work.doi in dois) and matches(citation, work, faculty_keys)]

    if not confirmed_works():
        lookups = ((discovery.crossref, dois), (discovery.journal, faculty_keys), (discovery.openalex, dois))
        if discovery.europe_pmc:
            lookups += ((discovery.pubmed, dois),)
        for search, argument in lookups:
            try:
                retrieved.extend(search(citation, argument))
            except (httpx.HTTPError, ResponseTooLarge, OSError, ValueError, KeyError, TypeError) as error:
                status = f"HTTP {error.response.status_code}" if isinstance(error, httpx.HTTPStatusError) else type(error).__name__
                errors.append(f"{search.__name__} {status}")
            if confirmed_works():
                break

    confirmed = unique_works(confirmed_works())
    if len(confirmed) == 1 and len(dois) <= 1:
        work = confirmed[0]
        equivalent = set(keys.get(work.doi, ()))
        equivalent.update(ident for ident, paper in papers.items()
                          if normalize(paper.title) == normalize(work.title) or paper.url == work.url)
        if equivalent:
            return local_result([papers[ident] for ident in sorted(equivalent)], citation, faculty_keys, linked, excluded)
        if not contains_title(citation, work):
            return "ready", "题名相差一个字符，会议、作者、年份和起止页一致", confirmed
        if not cites_year(citation, (work.year, *work.alternate_years)):
            return "ready", "题名和教师署名一致，题录的会议年与主页相符", confirmed
        return "ready", "外部题录通过作者、题名和年份核对", confirmed

    similar = unique_works(confirmed + [work for work in retrieved if contains_title(citation, work)
                          or matches(citation, work, faculty_keys, approximate=True) or work.doi in dois])
    if similar or errors:
        return "review", "，".join(["可核对的题录尚未唯一确认", *errors]), similar
    return "not_found", "当前查询未返回可核对的题录", []


def collect(path, faculty_ids, publisher_urls, discovery, *, author_aliases=None):
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True, timeout=30)) as conn:
        conn.execute("BEGIN")
        profiles, papers, keys = inventory_from_connection(conn, faculty_ids)
        blocked = {k for k, in conn.execute("SELECT key FROM record_tombstones WHERE kind='papers'")}
        blocked.update(k for k, in conn.execute("SELECT key FROM paper_doi_conflicts"))
    titles = {ident: title for ident, work in papers.items() if (title := searchable_title(work))}
    publishers, publisher_errors = [], []
    if discovery.dblp:
        texts = [normalize(c) for _, _, _, raw, _, _ in profiles for _, c in split_citations(raw)]
        prefixes = {t[i:i+16] for t in texts for i in range(len(t)-15)}
        for work in dblp_works(discovery.dblp, prefixes):
            title = searchable_title(work)
            if title and any(title in t for t in texts):
                publishers.append(work)
    for url in publisher_urls:
        try:
            works = discovery.publisher(url)
            if not works:
                publisher_errors.append({"url": url, "error": "未读取到期刊题录"})
            publishers.extend(works)
        except (httpx.HTTPError, OSError, ValueError) as error:
            status = f"HTTP {error.response.status_code}" if isinstance(error, httpx.HTTPStatusError) else type(error).__name__
            publisher_errors.append({"url": url, "error": status})

    output = {"count": {}, "requests": {}, "publisher_errors": publisher_errors, "profiles": []}
    counts = Counter()
    for ident, name, url, text, linked, excluded in profiles:
        aliases = (author_aliases or {}).get(ident, [])
        faculty_keys = name_keys(name).union(*(name_keys(alias) for alias in aliases))
        results = []
        for index, citation in split_citations(text):
            status, reason, candidates = inspect_citation(
                citation, faculty_keys, papers, keys, titles, publishers, discovery, linked, excluded)
            identities = {doi_from(v) for v in DOI.findall(citation)}
            for candidate in candidates:
                identities.update((candidate.doi, "cnki:title:" + digest(normalize(candidate.title))))
            if blocked.intersection(identities):
                status, reason = "review", "存在删除记录或 DOI 冲突"
            results.append({"index": index, "citation": citation, "status": status, "reason": reason,
                            "candidates": [asdict(candidate) for candidate in candidates]})
            counts[status] += 1
        output["profiles"].append({"faculty_id": ident, "name": name, "profile_url": url,
                                   "author_aliases": aliases, "results": results})
    output["count"] = dict(counts)
    output["requests"] = dict(discovery.requests)
    return output


def main():
    parser = argparse.ArgumentParser(description="教师主页成果补采预检，按师资编号生成候选题录和关联清单")
    parser.add_argument("--db", required=True, type=Path, help="读取指定的工作台 SQLite 数据库")
    parser.add_argument("--faculty-id", required=True, type=int, action="append", help="师资编号，可重复指定")
    parser.add_argument("--author-alias", action="append", default=[], metavar="ID=NAME", help="经核实的署名，可重复指定")
    parser.add_argument("--publisher-url", action="append", default=[], help="已知期刊题录页，可重复指定")
    parser.add_argument("--output", type=Path, help="新建 JSON 结果文件，省略时输出到终端")
    parser.add_argument("--europe-pmc", action="store_true", help="常规来源未确认时通过 Europe PMC 查 PubMed 题录")
    parser.add_argument("--dblp", type=Path, help="本地 DBLP 官方 dblp.xml.gz 文件")
    args = parser.parse_args()
    if args.output and args.output.exists():
        parser.error("输出文件已存在，请使用新文件名")
    faculty_ids = list(dict.fromkeys(args.faculty_id))
    aliases = {}
    for argument in args.author_alias:
        ident, _, alias = argument.partition("=")
        if not ident.isascii() or not ident.isdecimal() or int(ident) not in faculty_ids or not alias.strip():
            parser.error("--author-alias 须写为已选师资编号=经核实的署名")
        aliases.setdefault(int(ident), []).append(alias.strip())
    try:
        with GuardedClient(transport=CheckedHTTPTransport(HTTP_CONFIG), trust_env=False, timeout=12, headers={"User-Agent": "JIANXI-Faculty-Publications/1.0"}) as client:
            discovery = Discovery(client, europe_pmc=args.europe_pmc, dblp=args.dblp)
            result = collect(args.db, faculty_ids, args.publisher_url, discovery, author_aliases=aliases)
        text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
        if args.output:
            with args.output.open("x", encoding="utf-8") as output:
                output.write(text)
        else:
            sys.stdout.write(text)
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f"补采失败：{error}\n")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
