import gzip
import re
from collections import Counter, defaultdict
from itertools import combinations

from sqlalchemy import or_, select

from .collectors.transfer import TEACHING_UNITS
from .db import digest, org, paper_faculty, paper_org, patent_faculty, records, snapshots
from .paper_authors import HAN_NAME, name_key


CNKI = "cnki_manual_export"
CNKI_KEY = "cnki:title:"
SCHOOL = "华东师范大学"
NAME_SPLIT = re.compile(r"[;,；，、]")


def cnki_originals(conn):
    originals = {}
    query = (select(snapshots.c.content_gzip).where(snapshots.c.source_id == CNKI,
                                                   snapshots.c.content_type == "text/plain")
             .order_by(snapshots.c.last_seen_at, snapshots.c.id))
    for compressed in conn.scalars(query):
        text = gzip.decompress(compressed).decode("utf-8-sig")
        for block in re.split(r"(?m)^SrcDatabase-[^:\r\n]+:", text)[1:]:
            fields = dict(re.findall(r"(?m)^(Title|Author|Organ)-[^:\r\n]+:[\t ]*([^\r\n]+)", block))
            if fields.get("Title") and fields.get("Author"):
                key = CNKI_KEY + digest(name_key(fields["Title"]))
                originals[key] = fields["Author"], fields.get("Organ", "")
    return originals


def collaboration_graph(conn, links):
    works = defaultdict(set)
    for paper_id, faculty_id in links:
        works[("paper", paper_id)].add(faculty_id)
    for patent_id, faculty_id in conn.execute(select(patent_faculty.c.patent_id, patent_faculty.c.faculty_id)
                                             .where(patent_faculty.c.evidence == "patent_unit")):
        works[("patent", patent_id)].add(faculty_id)
    neighbors = defaultdict(set)
    for ids in works.values():
        for left, right in combinations(ids, 2):
            neighbors[left].add(right)
            neighbors[right].add(left)
    return neighbors


def network_candidate(candidates, author, departments, neighbors):
    peers = {next(iter(matches)) for other, matches in candidates.items() if other != author and len(matches) == 1}
    corroborated = {faculty_id for faculty_id in candidates[author]
                    if sum(departments[peer] == departments[faculty_id] for peer in peers & neighbors[faculty_id]) >= 2}
    return next(iter(corroborated)) if len(corroborated) == 1 else None


def cnki_links(conn, verified):
    faculty, papers = records["faculty"], records["papers"]
    query = select(papers.c.id, papers.c.unique_key, papers.c.org_unit_id, papers.c.locked_fields,
                   papers.c["values"]["作者"].as_string()).where(
        or_(papers.c.source_id == CNKI, papers.c.unique_key.startswith(CNKI_KEY)))
    papers_to_link = conn.execute(query).all()
    if not papers_to_link:
        return {}

    unit_types = dict(conn.execute(select(org.c.id, org.c.type).where(~org.c.archived, org.c.enabled)).all())
    units = defaultdict(set)
    for unit_id, name in conn.execute(select(org.c.id, org.c.name)):
        if unit_types.get(unit_id) in TEACHING_UNITS:
            units[name_key(name.removeprefix(SCHOOL))].add(unit_id)

    by_name, departments, teacher_names = defaultdict(set), {}, {}
    for faculty_id, unit_id, name in conn.execute(select(faculty.c.id, faculty.c.org_unit_id,
                                                        faculty.c["values"]["姓名"].as_string())):
        if name and HAN_NAME.fullmatch(name := name.strip()) and unit_types.get(unit_id) in TEACHING_UNITS:
            by_name[name].add(faculty_id)
            departments[faculty_id], teacher_names[faculty_id] = unit_id, name

    paper_ids = {paper_id for paper_id, *_ in papers_to_link}
    unit_links = defaultdict(set)
    for paper_id, unit_id in conn.execute(select(paper_org.c.paper_id, paper_org.c.unit_id)
                                         .where(paper_org.c.paper_id.in_(paper_ids))):
        if unit_types.get(unit_id) in TEACHING_UNITS:
            unit_links[paper_id].add(unit_id)
    previously_inferred = set(conn.scalars(select(paper_faculty.c.paper_id)
                                          .where(paper_faculty.c.evidence == "cnki_coauthors")))
    verified_names = defaultdict(set)
    for (paper_id, faculty_id), link in verified.items():
        if paper_id in paper_ids and (name := teacher_names.get(faculty_id)):
            verified_names[paper_id].update((name, link["author_name"]))

    originals = cnki_originals(conn)
    neighbors = collaboration_graph(conn, verified)
    links = {}
    for paper_id, key, unit_id, locks, stored_authors in papers_to_link:
        authors, affiliations = originals.get(key, (stored_authors, ""))
        names = chinese_author_names(authors)
        candidates = {name: by_name[name] for name in names}
        scopes = unit_links[paper_id] | ({unit_id} if unit_types.get(unit_id) in TEACHING_UNITS else set())
        if "@org_unit_id" not in locks:
            if key in originals:
                # A previous inferred unit cannot become fresh affiliation evidence.
                source_units = set().union(*(units[name_key(text.strip().removeprefix(SCHOOL))]
                                             for text in NAME_SPLIT.split(affiliations) if text.strip().startswith(SCHOOL)))
                scopes &= source_units
            elif paper_id in previously_inferred:
                scopes = set()
        for name in names:
            if name in verified_names[paper_id]:
                continue
            if scopes:
                scoped = {faculty_id for faculty_id in candidates[name] if departments[faculty_id] in scopes}
                faculty_id = next(iter(scoped)) if len(scoped) == 1 else None
                evidence = "cnki_unit"
            else:
                faculty_id = network_candidate(candidates, name, departments, neighbors)
                evidence = "cnki_coauthors"
            if faculty_id is not None and (paper_id, faculty_id) not in verified:
                links[paper_id, faculty_id] = dict(paper_id=paper_id, faculty_id=faculty_id,
                    source_id=CNKI, author_name=name, author_ref="", evidence=evidence)
    return links


def chinese_author_names(text):
    if not isinstance(text, str):
        return set()
    counts = Counter(raw.strip() for raw in NAME_SPLIT.split(text) if HAN_NAME.fullmatch(raw.strip()))
    return {name for name, count in counts.items() if count == 1}
