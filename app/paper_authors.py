import re
import unicodedata
from collections import Counter, defaultdict

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from .db import paper_faculty, paper_source_authors, records


AUTHOR_FIELDS = ("作者", "第一作者", "通讯作者/联系人")
UNIQUE_SCHOOL_NAME = "unique_school_name"
MANUAL_EVIDENCE = "manual"
HAN_NAME = re.compile(r"[\u3400-\u9fff]{2,4}")
SEPARATOR = re.compile(r"([,，、;；])")
WESTERN_WORDS = re.compile(r"[A-Za-zÀ-ž.'’\-‐‑– ]+")


def name_key(value):
    return "".join(char for char in unicodedata.normalize("NFKC", value).casefold() if char.isalnum())


def display_keys(value):
    keys = {name_key(value)} - {""}
    if re.search(r"[A-Za-z]", value):
        chinese = "".join(re.findall(r"[\u3400-\u9fff]", value))
        if HAN_NAME.fullmatch(chinese):
            keys.add(chinese)
        latin = re.sub(r"[\u3400-\u9fff]", "", value).strip()
        keys.add(name_key(latin))
        if len(parts := re.split("[,，]", latin)) == 2 and all(name_key(part) for part in parts):
            keys.add(name_key(parts[1] + parts[0]))
    return keys


def linked_author_names(conn, paper_id=None):
    faculty = records["faculty"]
    query = select(paper_faculty.c.paper_id, paper_faculty.c.faculty_id, paper_faculty.c.author_name,
                   faculty.c["values"]["姓名"].as_string()).select_from(paper_faculty).join(
                       faculty, faculty.c.id == paper_faculty.c.faculty_id).where(
                           paper_faculty.c.evidence.not_in((UNIQUE_SCHOOL_NAME, MANUAL_EVIDENCE)))
    if paper_id is not None:
        query = query.where(paper_faculty.c.paper_id == paper_id)
    return conn.execute(query)


def remember_source_authors(conn, paper_id, fields):
    table = paper_source_authors
    previous = conn.scalar(select(table.c.fields).where(table.c.paper_id == paper_id)) or {}
    merged = previous | fields
    if merged != previous:
        stmt = insert(table).values(paper_id=paper_id, fields=merged)
        conn.execute(stmt.on_conflict_do_update(index_elements=["paper_id"], set_={"fields": stmt.excluded.fields}))


def authors_by_key(linked):
    aliases, replacements = defaultdict(set), {}
    for faculty_id, credited, stored in linked:
        # Faculty profiles with a foreign or mixed display name keep that display name.
        if stored and HAN_NAME.fullmatch(stored.strip()):
            replacements[faculty_id] = stored.strip()
        for variant in (credited, stored):
            if variant:
                for key in display_keys(variant):
                    aliases[key].add(faculty_id)
    return aliases, replacements


def author_spans(text, aliases, *, single=False):
    if not isinstance(text, str) or not text:
        return []
    if single:
        return [(text, "", set().union(*(aliases.get(key, ()) for key in display_keys(text))))]

    parts = SEPARATOR.split(text) + [""]
    result = []
    index = 0
    while index < len(parts):
        content, separator = parts[index:index + 2]
        candidates = set().union(*(aliases.get(key, ()) for key in display_keys(content)))
        if (index + 3 < len(parts) and separator in {",", "，"} and not candidates
                and WESTERN_WORDS.fullmatch(content.strip())
                and WESTERN_WORDS.fullmatch(parts[index + 2].strip())
                and not any(aliases.get(key) for key in display_keys(parts[index + 2]))):
            pair = content + separator + parts[index + 2]
            if inverted := set().union(*(aliases.get(key, ()) for key in display_keys(pair))):
                content, separator, candidates = pair, parts[index + 3], inverted
                index += 2
        result.append((content, separator, candidates))
        index += 2
    return result


def author_name_updates(values, locks, linked):
    aliases, replacements = authors_by_key(linked)
    if not replacements:
        return {}, Counter()
    spans = {field: author_spans(values.get(field), aliases, single=field == "第一作者") for field in AUTHOR_FIELDS}
    repeated = Counter(candidate for _, _, matches in spans["作者"] for candidate in matches)
    ambiguous = {candidate for candidate, count in repeated.items() if count > 1}
    revisions, skipped = {}, Counter()
    for field, entries in spans.items():
        rendered = []
        field_repeated = Counter(candidate for _, _, matches in entries for candidate in matches)
        for raw, separator, matches in entries:
            target = matches & replacements.keys()
            name = raw.strip()
            if target and not HAN_NAME.fullmatch(name_key(name)):
                if len(matches) != 1 or ambiguous & matches or any(field_repeated[item] > 1 for item in matches):
                    skipped["ambiguous_items"] += 1
                elif field in locks:
                    skipped["locked_items"] += 1
                else:
                    canonical = replacements[next(iter(target))]
                    raw = raw[:len(raw) - len(raw.lstrip())] + canonical + raw[len(raw.rstrip()):]
            rendered.append(raw + separator)
        output = "".join(rendered)
        if entries and output != values.get(field):
            revisions[field] = output
    return revisions, skipped
