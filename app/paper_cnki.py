import gzip
import re
from collections import Counter, defaultdict
from itertools import combinations

from sqlalchemy import or_, select

from .collectors.transfer import TEACHING_UNITS
from .cnki_evidence import identity_matcher
from .db import digest, org, paper_org, patent_faculty, records, snapshots
from .faculty_identity import unique_faculty
from .paper_authors import HAN_NAME, name_key
from .paper_text import CNKI_SOURCE, first_cnki_author
from .store import education_affiliation


CNKI = CNKI_SOURCE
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
            fields = {key: value.strip() for key, value in re.findall(
                r"(?ms)^(Title|Author|Organ)-[^:\r\n]+:[\t ]*(.*?)(?=^[A-Za-z]+-[^:\r\n]+:|\Z)", block)}
            if fields.get("Title") and fields.get("Author"):
                key = CNKI_KEY + digest(name_key(fields["Title"]))
                originals[key] = fields["Author"], fields.get("Organ", "")
    return originals


def cnki_first_author(values, original=None):
    if values.get("第一作者"):
        return None
    return (first_cnki_author(original[0]) if original else None) or first_cnki_author(values.get("作者"))


def collaboration_graph(conn, links):
    works = defaultdict(set)
    for paper_id, faculty_id in links:
        works[("paper", paper_id)].add(faculty_id)
    patents = records["patents"]
    for patent_id, faculty_id in conn.execute(select(patent_faculty.c.patent_id, patent_faculty.c.faculty_id)
            .join(patents, patents.c.id == patent_faculty.c.patent_id)
            .where(patent_faculty.c.evidence == "patent_unit", patents.c.org_unit_basis.in_(("source", "manual")))):
        works[("patent", patent_id)].add(faculty_id)
    neighbors = defaultdict(set)
    for ids in works.values():
        for left, right in combinations(ids, 2):
            neighbors[left].add(right)
            neighbors[right].add(left)
    return neighbors


def network_candidate(candidates, author, departments, neighbors, groups):
    peers = {peer for other, matches in candidates.items()
             if other != author and (peer := unique_faculty(groups, matches)) is not None}
    corroborated = {faculty_id for faculty_id in candidates[author]
                    if sum(departments[peer] == departments[faculty_id] for peer in peers & neighbors[faculty_id]) >= 2}
    return unique_faculty(groups, corroborated)


def cnki_links(conn, verified, groups, education, education_papers, excluded=()):
    faculty, papers = records["faculty"], records["papers"]
    query = select(papers.c.id, papers.c.unique_key, papers.c.org_unit_id, papers.c.locked_fields,
                   papers.c["values"]["作者"].as_string(), papers.c["values"]["论文标题"].as_string(),
                   papers.c["values"]["发表期刊/会议"].as_string()).where(
        or_(papers.c.source_id == CNKI, papers.c.unique_key.startswith(CNKI_KEY)))
    papers_to_link = conn.execute(query).all()
    if not papers_to_link:
        return {}

    unit_types = dict(conn.execute(select(org.c.id, org.c.type).where(~org.c.archived, org.c.enabled)).all())
    units = defaultdict(set)
    unit_names = {}
    for unit_id, name in conn.execute(select(org.c.id, org.c.name)):
        if unit_types.get(unit_id) in TEACHING_UNITS:
            unit_names[unit_id] = name.removeprefix(SCHOOL)
            units[name_key(name.removeprefix(SCHOOL))].add(unit_id)

    by_name, departments, teacher_names = defaultdict(set), {}, {}
    all_names, profiles = defaultdict(set), {}
    for faculty_id, unit_id, name, url, works, research in conn.execute(select(
            faculty.c.id, faculty.c.org_unit_id, faculty.c["values"]["姓名"].as_string(),
            faculty.c.source_url, faculty.c["values"]["代表性成果"].as_string(),
            faculty.c["values"]["研究方向详述"].as_string())):
        if name:
            all_names[name.strip()].add(faculty_id)
            profiles[faculty_id] = url, works, research
        if name and HAN_NAME.fullmatch(name := name.strip()) and unit_types.get(unit_id) in TEACHING_UNITS:
            by_name[name].add(faculty_id)
            departments[faculty_id], teacher_names[faculty_id] = unit_id, name

    match = identity_matcher(profiles, groups)
    department_names = {i: unit_names[u] for i, u in departments.items()}
    paper_ids = {paper_id for paper_id, *_ in papers_to_link}
    unit_links, legacy_links = defaultdict(set), defaultdict(set)
    for paper_id, unit_id, basis in conn.execute(select(paper_org)
            .where(paper_org.c.paper_id.in_(paper_ids), paper_org.c.basis != "inferred")):
        if unit_types.get(unit_id) in TEACHING_UNITS:
            (legacy_links if basis == "legacy" else unit_links)[paper_id].add(unit_id)
    verified_names = defaultdict(set)
    for (paper_id, faculty_id), link in verified.items():
        if paper_id in paper_ids and (name := teacher_names.get(faculty_id)):
            verified_names[paper_id].update((name, link["author_name"]))

    originals = cnki_originals(conn)
    neighbors = collaboration_graph(conn, verified)
    links = {}
    for paper_id, key, unit_id, locks, stored_authors, title, venue in papers_to_link:
        authors, affiliations = originals.get(key, (stored_authors, ""))
        names = chinese_author_names(authors)
        raw_units = [s.strip() for s in NAME_SPLIT.split(affiliations) if s.strip()]
        local_units = []
        if (authors and authors.strip(";； ") in names
                and authors.strip(";； ") == (stored_authors or "").strip(";； ") and raw_units
                and all(s.startswith(SCHOOL) and "附属" not in s for s in raw_units)):
            local_units = [s.removeprefix(SCHOOL) for s in raw_units]
        candidates = {name: by_name[name] for name in names}
        scalar_unit = {unit_id} if unit_types.get(unit_id) in TEACHING_UNITS else set()
        scopes = unit_links[paper_id]
        if "@org_unit_id" in locks:
            scopes = scopes | legacy_links[paper_id] | scalar_unit
        elif key in originals:
            source_units = set().union(*(units[name_key(text.strip().removeprefix(SCHOOL))]
                                         for text in NAME_SPLIT.split(affiliations) if text.strip().startswith(SCHOOL)))
            scopes = (scopes | legacy_links[paper_id] | scalar_unit) & source_units
            if education and education[0] in unit_types and education_affiliation(affiliations, education[1]):
                scopes.add(education[0])
                education_papers.add(paper_id)
        for name in names:
            if name in verified_names[paper_id]:
                continue
            if scopes:
                scoped = {faculty_id for faculty_id in candidates[name] if departments[faculty_id] in scopes}
                faculty_id = unique_faculty(groups, scoped)
                evidence = "cnki_unit"
            else:
                faculty_id = network_candidate(candidates, name, departments, neighbors, groups)
                evidence = "cnki_coauthors"
            if (faculty_id is None and candidates[name] and key in originals
                    and not {"@org_unit_id", "作者", "论文标题"}.intersection(locks)
                    and key == CNKI_KEY + digest(name_key(title or ""))
                    and name in chinese_author_names(stored_authors)
                    and not any((paper_id, i) in excluded for i in all_names[name])):
                faculty_id, evidence = match(name, all_names[name], candidates[name],
                                             title, venue, local_units, department_names)
            if faculty_id is not None and (paper_id, faculty_id) not in verified:
                links[paper_id, faculty_id] = dict(paper_id=paper_id, faculty_id=faculty_id,
                    source_id=CNKI, author_name=name, author_ref="", evidence=evidence)
    return links


def chinese_author_names(text):
    if not isinstance(text, str):
        return set()
    counts = Counter(raw.strip() for raw in NAME_SPLIT.split(text) if HAN_NAME.fullmatch(raw.strip()))
    return {name for name, count in counts.items() if count == 1}
