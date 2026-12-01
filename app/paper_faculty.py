import gzip
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import cache

from pypinyin import lazy_pinyin
from sqlalchemy import bindparam, delete, distinct, func, select, update
from sqlalchemy.dialects.sqlite import insert

from .collectors.faculty import is_campus_url, norm, profile_key
from .collectors.lens_scholar import SOURCE_ID as LENS, ids, work_doi
from .collectors.openalex import match_affiliation_units, paper_unit_names
from .collectors.transfer import TEACHING_UNITS
from .db import (now, org, paper_authorship_evidence, paper_doi_conflicts, paper_faculty, paper_keys, paper_org,
                 patent_faculty, records, snapshots, tombstones)
from .errors import NotFound
from .faculty_identity import canonical_faculty, faculty_groups
from .paper_authors import AUTHOR_FIELDS, UNIQUE_SCHOOL_NAME, author_name_updates
from .paper_cnki import CNKI, cnki_links
from .paper_evidence import works_in_snapshot
from .store import doi_key

OPENALEX = "ecnu_openalex_papers"
ECNU = re.compile(r"east\s+china\s+normal\s+university|华东师范大学|\becnu\b", re.I)
EMAIL = re.compile(r"[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}", re.I)
ORCID = re.compile(r"\b\d{4}-\d{4}-\d{4}-\d{3}[\dX]\b", re.I)
PROFILE_ORCID = re.compile(rb"(?:https?://orcid\.org/|\bORCID\s*(?:iD)?\s*[:=]?\s*)(\d{4}-\d{4}-\d{4}-\d{3}[\dX])\b", re.I)
DOI = re.compile(r"""10\.\d{4,9}/[^\s<>"'，；。）、]+""", re.I)
RANK = {"orcid": 5, "email": 5, "profile_doi": 4, "author_id": 3,
        "profile_title": 3, "name_unit": 2, "cnki_unit": 2, "cnki_coauthors": 1, UNIQUE_SCHOOL_NAME: 0}


def name_keys(name):
    key = norm(name)
    if re.fullmatch(r"[\u3400-\u9fff]{2,4}", key):
        syllables = lazy_pinyin(key, v_to_u=True)
        n = 2 if key.startswith(("欧阳", "司马", "上官", "诸葛", "司徒", "公孙")) and len(key) >= 3 else 1
        return {key, norm("".join(syllables)), norm("".join(syllables[n:] + syllables[:n]))}
    if "," in name:
        last, first = name.split(",", 1)
        return {key, norm(first + last)} - {""}
    parts = name.split()
    if len(parts) == 2 and all(len(part) >= 2 and part.isalpha() for part in parts):
        return {key, norm(parts[1] + parts[0])}
    return {key} - {""}


def external_id(value):
    return str(value or "").rstrip("/").rsplit("/", 1)[-1]


@dataclass(frozen=True)
class Authorship:
    paper_id: int
    source_id: str
    name: str
    ref: str
    orcid: str
    affiliations: tuple[str, ...]
    doi: str | None


def affiliations(author, source, institution_id, ror_id):
    texts = []
    if source == OPENALEX:
        for item in author.get("affiliations") or []:
            text = item.get("raw_affiliation_string") or ""
            if institution_id in {external_id(value) for value in item.get("institution_ids") or []} or ECNU.search(text):
                texts.append(text)
        texts.extend(text for text in author.get("raw_affiliation_strings") or [] if ECNU.search(text))
        verified = any(external_id(item.get("id")) == institution_id for item in author.get("institutions") or [])
    else:
        verified = False
        for item in author.get("affiliations") or []:
            name = item.get("name") or ""
            original = item.get("name_original") or ""
            if (ECNU.search(name) or ECNU.search(original) or any(
                    ref.get("type") == "ror" and external_id(ref.get("value")) == ror_id for ref in item.get("ids") or [])):
                verified = True
                texts.append(original or name)
    if verified and not texts:
        return ("",)
    return tuple(dict.fromkeys(texts))


def profile_identifiers(conn, profiles, merged_profiles):
    by_faculty = defaultdict(set)
    merged_dois = defaultdict(set)
    seen = set()
    query = (select(snapshots.c.url, snapshots.c.request_url, snapshots.c.content_gzip)
             .where(snapshots.c.source_id == "ecnu_faculty", snapshots.c.http_status == 200)
             .order_by(snapshots.c.last_seen_at.desc(), snapshots.c.id.desc()))
    for url, request_url, compressed in conn.execute(query):
        keys = {profile_key(url), profile_key(request_url)} if request_url else {profile_key(url)}
        profile_keys = keys & profiles.keys()
        matched = set().union(*(profiles[key] for key in profile_keys))
        if len(matched) != 1:
            continue
        faculty_id = next(iter(matched))
        if profile_keys <= seen:
            continue
        seen.update(profile_keys)
        raw = gzip.decompress(compressed)
        by_faculty[faculty_id].update(item.decode().upper() for item in PROFILE_ORCID.findall(raw))
        if profile_keys & merged_profiles:
            for value in DOI.findall(raw.decode("utf-8", errors="replace")):
                if key := doi_key(value.rstrip(".,;:)]}")):
                    merged_dois[key].add(faculty_id)
    result = defaultdict(set)
    for faculty_id, found in by_faculty.items():
        if len(found) == 1:
            result[found.pop()].add(faculty_id)
    return result, merged_dois


def cached_authorships(conn, config):
    papers = records["papers"]
    by_key = defaultdict(set)
    corrected_dois = {}
    for key, paper_id in conn.execute(select(paper_keys).union_all(select(paper_doi_conflicts))):
        by_key[key].add(paper_id)
    for key, paper_id, values, locks in conn.execute(
            select(papers.c.unique_key, papers.c.id, papers.c["values"], papers.c.locked_fields)):
        by_key[key].add(paper_id)
        doi = doi_key(values.get("DOI/链接"))
        if doi:
            by_key[doi].add(paper_id)
        if "DOI/链接" in locks:
            corrected_dois[paper_id] = doi
    seen = set()
    institution = config["sources"][OPENALEX]["institution_id"]
    ror = config["sources"][LENS]["ror_id"]
    archive = paper_authorship_evidence
    query = select(snapshots.c.source_id, snapshots.c.content_gzip, snapshots.c.last_seen_at.label("seen_at"),
                   snapshots.c.id.label("snapshot_id")).where(
        snapshots.c.source_id.in_((OPENALEX, LENS)), snapshots.c.http_status == 200,
        snapshots.c.content_type.startswith("application/json")).union_all(
            select(archive.c.source_id, archive.c.content_gzip, archive.c.observed_at, archive.c.snapshot_id)).subquery()
    ordered = select(query.c.source_id, query.c.content_gzip).order_by(query.c.seen_at.desc(), query.c.snapshot_id.desc())
    for source, compressed in conn.execute(ordered):
        for work in works_in_snapshot(source, compressed):
            authors = work.get("authorships" if source == OPENALEX else "authors") or []
            if not authors:
                continue
            doi = doi_key(work.get("doi")) if source == OPENALEX else work_doi(work)
            work_key = ("openalex:" + external_id(work.get("id")).upper() if source == OPENALEX
                        else "lens_scholar:" + str(work.get("lens_id") or ""))
            work_matches = by_key.get(work_key, set())
            stable_id = next(iter(work_matches)) if len(work_matches) == 1 else None
            if stable_id in corrected_dois and doi != corrected_dois[stable_id]:
                doi = None
            matches = work_matches | by_key.get(doi, set())
            if len(matches) != 1:
                continue
            paper_id = next(iter(matches))
            if (source, paper_id) in seen:
                continue
            seen.add((source, paper_id))
            for author in authors:
                texts = affiliations(author, source, institution, ror)
                if not texts:
                    continue
                if source == OPENALEX:
                    profile = author.get("author") or {}
                    name = author.get("raw_author_name") or profile.get("display_name")
                    ref = external_id(profile.get("id"))
                    if not re.fullmatch(r"A[0-9]+", ref):
                        ref = ""
                    number = external_id(author.get("raw_orcid") or profile.get("orcid")).upper()
                else:
                    name = " ".join(filter(None, (author.get("first_name"), author.get("last_name"))))
                    number = next((external_id(value).upper() for value in ids(author, "orcid")), "")
                    ref = number if ORCID.fullmatch(number) else ""
                if name and norm(name):
                    yield Authorship(paper_id, source, name, ref, number, texts, doi)


def build_links(conn, db, education, education_papers, unit_names):
    groups = faculty_groups(conn)
    faculty = records["faculty"]
    names, emails, dois, profiles = (defaultdict(set) for _ in range(4))
    departments, chinese_names, education_publications = {}, {}, {}
    faculty_query = (select(faculty.c.id, faculty.c.source_url, faculty.c.org_unit_id, faculty.c["values"])
                     .join(org, org.c.id == faculty.c.org_unit_id).where(org.c.archived.is_(False)))
    for faculty_id, url, unit_id, values in conn.execute(faculty_query):
        name = values.get("姓名") or ""
        for key in name_keys(name):
            names[key].add(faculty_id)
        chinese_names[faculty_id] = bool(re.fullmatch(r"[\u3400-\u9fff]{2,4}", norm(name)))
        departments[faculty_id] = unit_id
        if education and unit_id == education[0]:
            education_publications[faculty_id] = norm(values.get("代表性成果"))
        for email in EMAIL.findall(values.get("联系邮箱") or ""):
            emails[email.lower()].add(faculty_id)
        for value in DOI.findall(values.get("代表性成果") or ""):
            if key := doi_key(value.rstrip(".,;:)]}")):
                dois[key].add(faculty_id)
        if is_campus_url(url):
            profiles[profile_key(url)].add(faculty_id)
    merged_profiles = set()
    for key, faculty_id in conn.execute(select(tombstones.c.key, faculty.c.id)
            .join(faculty, faculty.c.unique_key == tombstones.c.record_key)
            .where(tombstones.c.kind == "faculty", tombstones.c.key != tombstones.c.record_key)):
        if faculty_id in departments and is_campus_url(key):
            key = profile_key(key)
            profiles[key].add(faculty_id)
            merged_profiles.add(key)
    orcids, merged_dois = profile_identifiers(conn, profiles, merged_profiles)
    prior_dois = set(conn.execute(select(paper_faculty.c.paper_id, paper_faculty.c.faculty_id)
                                 .where(paper_faculty.c.evidence == "profile_doi")))
    papers = records["papers"]

    @cache
    def matched_units(text):
        return match_affiliation_units(text, unit_names)

    proposed = []
    anchors = defaultdict(set)
    name_units = defaultdict(set)
    for author in cached_authorships(conn, db.config):
        own_units = set().union(*(matched_units(text) for text in author.affiliations))
        if education and education[0] in own_units:
            education_papers.add(author.paper_id)
        author_keys = name_keys(author.name)
        candidates = set().union(*(names.get(key, set()) for key in author_keys))
        if not candidates:
            continue
        affiliations_emails = {email.lower() for text in author.affiliations for email in EMAIL.findall(text)}
        proofs = {
            "orcid": candidates & orcids.get(author.orcid, set()),
            "email": candidates & set().union(*(emails.get(email, set()) for email in affiliations_emails)),
            # A merged profile snapshot can corroborate an existing DOI link.
            "profile_doi": candidates & (dois.get(author.doi, set()) | {
                i for i in merged_dois.get(author.doi, ()) if (author.paper_id, i) in prior_dois}),
        }
        plausible = {i for i in candidates if departments[i] in own_units}
        # A Chinese-name author must agree in Chinese when the faculty name is also Chinese.
        if re.fullmatch(r"[\u3400-\u9fff]{2,4}", norm(author.name)):
            exact = names.get(norm(author.name), set())
            proofs = {key: {i for i in found if i in exact or not chinese_names[i]} for key, found in proofs.items()}
            plausible = {i for i in plausible if i in exact or not chinese_names[i]}
            candidates = {i for i in candidates if i in exact or not chinese_names[i]}
        if len(plausible) > 1 and education and education[0] in own_units and not any(proofs.values()):
            # A complete title on an official profile can distinguish authors with identical romanized names.
            title = norm(conn.scalar(select(papers.c["values"]["论文标题"].as_string())
                                     .where(papers.c.id == author.paper_id)))
            if len(title) >= 24:
                found = {i for i in plausible if title in education_publications.get(i, "")}
                if len(found) == 1:
                    proofs["profile_title"] = found
        direct = set().union(*proofs.values())
        candidate_profiles = candidates
        plausible_profiles = plausible
        direct_profiles = direct
        candidates = {canonical_faculty(groups, i) for i in candidates}
        plausible = {canonical_faculty(groups, i) for i in plausible}
        direct = {canonical_faculty(groups, i) for i in direct}
        identity = (author.source_id, author.ref) if author.ref else None
        if len(direct) > 1:
            if identity:
                anchors[identity].update(direct)
            continue
        if direct and not proofs["email"] and not proofs["orcid"] and own_units and not (direct & plausible):
            if not education or education[0] not in own_units or not any(
                    (author.paper_id, faculty_id) in prior_dois for faculty_id in direct_profiles):
                continue
        if identity:
            anchors[identity].update(direct)
            if len(plausible) == 1:
                name_units[identity].update(plausible)
        evidence = next((key for key, found in proofs.items() if found), None)
        proposed.append((author, identity, evidence, direct, plausible, candidates, own_units,
                         candidate_profiles, plausible_profiles, direct_profiles))

    links = {}
    for author, identity, evidence, direct, plausible, candidates, own_units, profiles, scoped, proven in proposed:
        prior = anchors.get(identity, set())
        if direct:
            person = next(iter(direct))
        elif len(prior) == 1 and name_units.get(identity, set()) <= prior and prior <= candidates and (
                not own_units or prior <= plausible):
            person, evidence = next(iter(prior)), "author_id"
        elif len(plausible) == 1 and (not prior or plausible == prior):
            person, evidence = next(iter(plausible)), "name_unit"
        elif not own_units and len(candidates) == 1 and prior <= candidates:
            person, evidence = next(iter(candidates)), UNIQUE_SCHOOL_NAME
        else:
            continue
        members = groups.get(person, {person})
        faculty_id = min((scoped & members) or (proven & members) or (profiles & members))
        key = author.paper_id, person
        if key not in links or RANK[evidence] > RANK[links[key]["evidence"]]:
            links[key] = dict(paper_id=author.paper_id, faculty_id=faculty_id, author_name=author.name,
                              source_id=author.source_id, author_ref=author.ref, evidence=evidence)
    verified = {(link["paper_id"], link["faculty_id"]): link for link in links.values()
                if link["evidence"] != UNIQUE_SCHOOL_NAME}
    cnki = cnki_links(conn, verified, groups, education, education_papers)
    cnki_people = {(paper_id, canonical_faculty(groups, faculty_id)) for paper_id, faculty_id in cnki}
    fallback = {(link["paper_id"], link["faculty_id"]): link for key, link in links.items()
                if link["evidence"] == UNIQUE_SCHOOL_NAME and key not in cnki_people}
    return verified | cnki | fallback


def sync_faculty_links(conn, table, key, desired, dry_run, *, record_ids=None):
    exists = conn.exec_driver_sql(f"PRAGMA table_info({table.name})").first() is not None
    query = select(table) if record_ids is None else select(table).where(table.c[key].in_(record_ids))
    existing = {(row[key], row["faculty_id"]): dict(row)
                for row in conn.execute(query).mappings()} if exists else {}
    added = desired.keys() - existing.keys()
    removed = existing.keys() - desired.keys()
    changed = {pair for pair in existing.keys() & desired.keys() if existing[pair] != desired[pair]}
    if not dry_run:
        if removed or changed:
            statement = delete(table).where(table.c[key] == bindparam("old_record_id"),
                                            table.c.faculty_id == bindparam("old_faculty_id"))
            conn.execute(statement, [{"old_record_id": record, "old_faculty_id": faculty}
                                     for record, faculty in sorted(removed | changed)])
        if added or changed:
            conn.execute(table.insert(), [desired[pair] for pair in sorted(added | changed)])
    return {"dry_run": dry_run, "links": len(desired),
            "faculty": len({faculty for _, faculty in desired}), "added": len(added), "removed": len(removed),
            "updated": len(changed), "by_evidence": dict(Counter(row["evidence"] for row in desired.values()))}


def active_affiliations(conn):
    all_units = dict(conn.execute(select(org.c.id, org.c.type).where(
        org.c.archived.is_(False), org.c.type != "学校")).all())
    faculty = records["faculty"]
    teacher_units = dict(conn.execute(select(faculty.c.id, faculty.c.org_unit_id).where(
        faculty.c.org_unit_id.in_(all_units))).all())
    academic = {unit_id for unit_id, kind in all_units.items() if kind in TEACHING_UNITS}
    return set(all_units), teacher_units, academic


def infer_paper_affiliations(conn, links, dry_run, education_id=None, education_papers=()):
    table = records["papers"]
    valid, teacher_units, academic = active_affiliations(conn)
    direct = set()
    inferred = set()
    education_existing = set()
    for paper_id, unit_id, basis in conn.execute(select(paper_org)):
        if basis == "inferred":
            inferred.add((paper_id, unit_id))
        elif unit_id in valid:
            direct.add(paper_id)
            if unit_id == education_id:
                education_existing.add(paper_id)
    missing = set()
    education_additions = set()
    total = 0
    for paper_id, unit_id, locks in conn.execute(select(table.c.id, table.c.org_unit_id, table.c.locked_fields)):
        total += 1
        if unit_id in valid:
            direct.add(paper_id)
        if paper_id in education_papers and paper_id not in education_existing and "@org_unit_id" not in locks:
            education_additions.add(paper_id)
        if paper_id not in direct and "@org_unit_id" not in locks:
            missing.add(paper_id)
    missing -= education_additions
    matches = defaultdict(set)
    for paper_id, faculty_id in links:
        if paper_id in missing and (unit_id := teacher_units.get(faculty_id)):
            matches[paper_id].add(unit_id)
    desired = {(paper_id, unit_id) for paper_id, units in matches.items() for unit_id in (units & academic or units)}
    additions, removals = desired - inferred, inferred - desired
    if not dry_run and (additions or removals or education_additions):
        stamp = now()
        if removals:
            conn.execute(delete(paper_org).where(paper_org.c.paper_id == bindparam("old_paper_id"),
                paper_org.c.unit_id == bindparam("old_unit_id"), paper_org.c.basis == "inferred"),
                [{"old_paper_id": paper, "old_unit_id": unit} for paper, unit in sorted(removals)])
        if additions:
            conn.execute(insert(paper_org).on_conflict_do_nothing(),
                         [dict(paper_id=paper, unit_id=unit, basis="inferred") for paper, unit in sorted(additions)])
        if education_additions:
            conn.execute(insert(paper_org).on_conflict_do_nothing(),
                         [dict(paper_id=paper, unit_id=education_id, basis="source")
                          for paper in sorted(education_additions)])
        for paper_id in {paper for paper, _ in additions | removals} | education_additions:
            conn.execute(update(table).where(table.c.id == paper_id).values(updated_at=stamp))
    before = direct | {paper for paper, unit in inferred if unit in valid}
    after = direct | matches.keys() | education_additions
    return {"total": total, "before": len(before), "filled": len(after - before), "after": len(after),
            "inferred_added": len(additions), "inferred_removed": len(removals),
            "education_source_added": len(education_additions)}


def link_faculty_papers(db, *, dry_run=False):
    with (db.engine.connect() if dry_run else db.write()) as conn:
        unit_names = paper_unit_names(db)
        education = next((unit for unit in unit_names if unit[2]), None)
        education_papers = set()
        desired = build_links(conn, db, education, education_papers, unit_names)
        report = sync_faculty_links(conn, paper_faculty, "paper_id", desired, dry_run)
        verified = {key: row for key, row in desired.items() if row["evidence"] != UNIQUE_SCHOOL_NAME}
        report["affiliations"] = infer_paper_affiliations(conn, verified, dry_run, education[0] if education else None,
                                                       education_papers)
        report["author_names"] = sync_paper_author_names(conn, verified, dry_run)
        cnki = [(paper, faculty) for (paper, faculty), row in verified.items() if row["source_id"] == CNKI]
        report["cnki"] = {"links": len(cnki), "papers": len({paper for paper, _ in cnki}),
                          "faculty": len({faculty for _, faculty in cnki})}
    return report | {"papers": len({paper for paper, _ in desired})}


def sync_paper_author_names(conn, links, dry_run):
    faculty, papers = records["faculty"], records["papers"]
    names = dict(conn.execute(select(faculty.c.id, faculty.c["values"]["姓名"].as_string())).all())
    linked = defaultdict(list)
    for (paper_id, faculty_id), row in links.items():
        linked[paper_id].append((faculty_id, row["author_name"], names.get(faculty_id)))
    counts = dict.fromkeys(AUTHOR_FIELDS, 0)
    stats = Counter()
    changes = []
    for paper_id, values, locks in conn.execute(select(papers.c.id, papers.c["values"], papers.c.locked_fields)):
        if paper_id not in linked:
            continue
        revisions, skipped = author_name_updates(values, locks, linked[paper_id])
        stats.update(skipped)
        if skipped["ambiguous_items"]:
            stats["ambiguous_papers"] += 1
        if revisions:
            for field in revisions:
                counts[field] += 1
            changes.append({"paper_id": paper_id, "new_values": values | revisions})
    if changes and not dry_run:
        statement = update(papers).where(papers.c.id == bindparam("paper_id")).values(
            values=bindparam("new_values", type_=papers.c["values"].type), updated_at=now())
        conn.execute(statement, changes)
    return {"updated": len(changes), "fields": counts,
            **{key: stats[key] for key in ("ambiguous_items", "ambiguous_papers", "locked_items")}}


def related_records(db, kind, record_id, limit, offset, target=None):
    target_kind = (target or "papers") if kind == "faculty" else "faculty"
    work_kind = target_kind if kind == "faculty" else kind
    patent = work_kind == "patents"
    links = patent_faculty if patent else paper_faculty
    work_key = "patent_id" if patent else "paper_id"
    table, target = records[kind], records[target_kind]
    source_key, target_key = ("faculty_id", work_key) if kind == "faculty" else (work_key, "faculty_id")
    with db.engine.connect() as conn:
        if conn.scalar(select(table.c.id).where(table.c.id == record_id)) is None:
            raise NotFound("记录不存在")
        match = links.c[source_key] == record_id
        if kind == "faculty":
            member_ids = faculty_groups(conn).get(record_id, (record_id,))
            grouped = select(links.c[work_key], func.min(links.c.faculty_id).label("faculty_id")).where(
                links.c.faculty_id.in_(member_ids)).group_by(links.c[work_key]).subquery()
            match = links.c.faculty_id == grouped.c.faculty_id
            link_rows = links.join(grouped, (links.c[work_key] == grouped.c[work_key]) & match)
        else:
            link_rows = links
        total = conn.scalar(select(func.count(distinct(links.c[target_key]))).select_from(link_rows).where(match))
        title, detail = {"faculty": ("姓名", "所属学院/系"), "papers": ("论文标题", "发表年份"),
                         "patents": ("专利名称", "授权年份")}[target_kind]
        credited = links.c.inventor_name if patent else links.c.author_name
        cols = [target.c.id, target.c.record_code, target.c["values"][title].as_string().label("title"),
                target.c["values"][detail].as_string().label("detail"),
                credited.label("author_name"), links.c.evidence, links.c.source_id]
        order = (cols[2], target.c.id) if target_kind == "faculty" else (cols[3].desc(), target.c.id.desc())
        items = conn.execute(select(*cols).select_from(link_rows.join(target, links.c[target_key] == target.c.id))
                             .where(match).order_by(*order).limit(limit).offset(offset)).mappings()
        return {"kind": target_kind, "total": total, "items": [dict(row) for row in items]}
