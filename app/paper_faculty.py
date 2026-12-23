import gzip
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import cache

from pypinyin import lazy_pinyin
from sqlalchemy import and_, bindparam, case, delete, distinct, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert

from .collectors.faculty import is_campus_url, norm, profile_key
from .collectors.lens_scholar import SOURCE_ID as LENS, credited_names, ids, work_doi
from .collectors.openalex import authorship_names, match_affiliation_units, paper_author_fields, paper_unit_names
from .collectors.transfer import TEACHING_UNITS, person_names
from .db import (attachments, now, org, paper_authorship_evidence, paper_authorship_latest,
                 paper_doi_conflicts, paper_faculty, paper_keys, paper_org, paper_org_sources,
                 paper_source_authors, patent_faculty, records, request_refresh, research_link_overrides, snapshots,
                 tombstones)
from .errors import NotFound
from .faculty_identity import canonical_faculty, faculty_groups
from .cnki_evidence import APPOINTMENT, IDENTITY_ONLY, PROFILE, UNIT
from .paper_authors import AUTHOR_FIELDS, MANUAL_EVIDENCE, UNIQUE_SCHOOL_NAME, author_name_updates
from .paper_cnki import CNKI, CNKI_KEY, cnki_links, cnki_originals
from .paper_text import paper_text_changes
from .paper_evidence import DOI, PROFILE_ORCID, works_in_snapshot
from .store import Conflict, doi_key

OPENALEX = "ecnu_openalex_papers"
ECNU = re.compile(r"east\s+china\s+normal\s+university|华东师范大学|\becnu\b", re.I)
EMAIL = re.compile(r"[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}", re.I)
ORCID = re.compile(r"\b\d{4}-\d{4}-\d{4}-\d{3}[\dX]\b", re.I)
RANK = {PROFILE: 3, UNIT: 2, APPOINTMENT: 2,
        MANUAL_EVIDENCE: 6, "orcid": 5, "email": 5, "profile_doi": 4, "author_id": 3,
        "profile_title": 3, "name_unit": 2, "cnki_unit": 2, "cnki_coauthors": 1, UNIQUE_SCHOOL_NAME: 0}
LINK_TABLES = {"papers": (paper_faculty, "paper_id"), "patents": (patent_faculty, "patent_id")}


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


def cached_authorships(conn, config, source_authors=None):
    papers = records["papers"]
    by_key = defaultdict(set)
    corrected_dois = {}
    paper_sources = {}
    for key, paper_id in conn.execute(select(paper_keys).union_all(select(paper_doi_conflicts))):
        by_key[key].add(paper_id)
    for key, paper_id, values, locks, source in conn.execute(
            select(papers.c.unique_key, papers.c.id, papers.c["values"], papers.c.locked_fields, papers.c.source_id)):
        by_key[key].add(paper_id)
        if source_authors is not None and paper_id not in source_authors:
            paper_sources[paper_id] = source
        doi = doi_key(values.get("DOI/链接"))
        if doi:
            by_key[doi].add(paper_id)
        if "DOI/链接" in locks:
            corrected_dois[paper_id] = doi
    seen = set()
    institution = config["sources"][OPENALEX]["institution_id"]
    ror = config["sources"][LENS]["ror_id"]
    archive = paper_authorship_latest
    query = select(snapshots.c.source_id, snapshots.c.content_gzip, snapshots.c.last_seen_at.label("seen_at"),
                   snapshots.c.id.label("snapshot_id"), snapshots.c.request_key.label("work_key"),
                   snapshots.c.request_key.label("evidence_doi"), snapshots.c.authorship_indexed.label("indexed")).where(
        snapshots.c.source_id.in_((OPENALEX, LENS)), snapshots.c.http_status == 200,
        snapshots.c.authorship_indexed.is_(False),
        snapshots.c.content_type.startswith("application/json")).union_all(
            select(archive.c.source_id, archive.c.content_gzip, archive.c.observed_at, archive.c.snapshot_id,
                   archive.c.work_key, archive.c.doi, (archive.c.work_key.is_not(None)))).subquery()
    ordered = select(query.c.source_id, query.c.content_gzip, query.c.snapshot_id, query.c.work_key,
                     query.c.evidence_doi, query.c.indexed).order_by(
        query.c.seen_at.desc(), query.c.snapshot_id.desc())
    for source, compressed, snapshot_id, key, doi, indexed in conn.execute(ordered):
        if indexed:
            prefix = "openalex:" if source == OPENALEX else "lens_scholar:"
            if doi not in by_key and prefix + key not in by_key and prefix + key.lower() not in by_key:
                continue
        for work in works_in_snapshot(source, compressed, snapshot_id):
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
            if paper_sources.get(paper_id) == source:
                if source == OPENALEX:
                    credited = paper_author_fields(work)
                else:
                    names = credited_names(work)
                    credited = {"作者": ", ".join(filter(None, names)), "第一作者": names[0] if names else None}
                original = {field: credited[field] for field in AUTHOR_FIELDS if credited.get(field)}
                if original:
                    source_authors[paper_id] = original
            for author in authors:
                texts = affiliations(author, source, institution, ror)
                if not texts:
                    continue
                if source == OPENALEX:
                    profile = author.get("author") or {}
                    names = authorship_names(author, prefer_raw=True)
                    if len(names) != 1:
                        for name in names:
                            yield Authorship(paper_id, source, name, "", "", texts, doi)
                        continue
                    name = names[0]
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


def build_links(conn, db, education, education_papers, unit_names, excluded=(), source_authors=None):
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
    for author in cached_authorships(conn, db.config, source_authors):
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
        if (author.paper_id, faculty_id) in excluded:
            continue
        key = author.paper_id, person
        if key not in links or RANK[evidence] > RANK[links[key]["evidence"]]:
            links[key] = dict(paper_id=author.paper_id, faculty_id=faculty_id, author_name=author.name,
                              source_id=author.source_id, author_ref=author.ref, evidence=evidence)
    verified = {(link["paper_id"], link["faculty_id"]): link for link in links.values()
                if link["evidence"] != UNIQUE_SCHOOL_NAME}
    cnki = cnki_links(conn, verified, groups, education, education_papers, excluded)
    cnki_people = {(paper_id, canonical_faculty(groups, faculty_id)) for paper_id, faculty_id in cnki}
    fallback = {(link["paper_id"], link["faculty_id"]): link for key, link in links.items()
                if link["evidence"] == UNIQUE_SCHOOL_NAME and key not in cnki_people}
    return verified | cnki | fallback


def relation_work_kind(kind, target):
    work_kind = target if kind == "faculty" else kind if target == "faculty" else None
    if work_kind not in LINK_TABLES:
        raise ValueError("仅支持师资与论文或专利之间的关联")
    return work_kind


def relation_pair(kind, record_id, target, target_id):
    work_kind = relation_work_kind(kind, target)
    return (work_kind, target_id, record_id) if kind == "faculty" else (work_kind, record_id, target_id)


def require_relation_record(conn, kind, record_id, created_at=None):
    table = records[kind]
    row = conn.execute(select(table.c["values"], table.c.created_at).where(table.c.id == record_id)).one_or_none()
    if row is None:
        raise NotFound("关联记录不存在")
    if created_at is not None and row.created_at != created_at:
        raise Conflict("关联档案已变化，请重新打开档案后操作")
    return row[0]


def manual_link(work_kind, record_id, faculty_id, name):
    data = {"faculty_id": faculty_id, "source_id": "manual", "evidence": MANUAL_EVIDENCE}
    if work_kind == "papers":
        return dict(data, paper_id=record_id, author_name=name, author_ref="")
    return dict(data, patent_id=record_id, inventor_name=name)


def write_manual_link(conn, work_kind, record_id, faculty_id, name):
    table, key = LINK_TABLES[work_kind]
    if name is None:
        conn.execute(delete(table).where(table.c[key] == record_id, table.c.faculty_id == faculty_id))
    else:
        data = manual_link(work_kind, record_id, faculty_id, name)
        conn.execute(insert(table).values(data).on_conflict_do_update(
            index_elements=[key, "faculty_id"],
            set_={column: value for column, value in data.items() if column not in {key, "faculty_id"}}))


def change_relation(db, kind, record_id, target, target_id, *, include, source_created_at, target_created_at):
    work_kind, work_id, faculty_id = relation_pair(kind, record_id, target, target_id)
    action = "include" if include else "exclude"
    with db.write() as conn:
        source = require_relation_record(conn, kind, record_id, source_created_at)
        other = require_relation_record(conn, target, target_id, target_created_at)
        faculty = source if kind == "faculty" else other
        changes = {"action": action, "updated_at": now()}
        conn.execute(insert(research_link_overrides).values(
            target_kind=work_kind, record_id=work_id, faculty_id=faculty_id, **changes
        ).on_conflict_do_update(index_elements=["target_kind", "record_id", "faculty_id"], set_=changes))
        write_manual_link(conn, work_kind, work_id, faculty_id, (faculty.get("姓名") or "") if include else None)
        request_refresh(conn, retry=True)
    return {"target": target, "target_id": target_id, "evidence": MANUAL_EVIDENCE}


def clear_relation_override(conn, kind, record_id, target, target_id, *, source_created_at, target_created_at):
    work_kind, work_id, faculty_id = relation_pair(kind, record_id, target, target_id)
    require_relation_record(conn, kind, record_id, source_created_at)
    require_relation_record(conn, target, target_id, target_created_at)
    table = research_link_overrides
    if not conn.execute(delete(table).where(table.c.target_kind == work_kind,
                        table.c.record_id == work_id, table.c.faculty_id == faculty_id)).rowcount:
        raise NotFound("人工决定不存在")
    request_refresh(conn, retry=True)


def paper_source_keys(conn, work):
    keys = set(conn.scalars(select(paper_keys.c.key).where(paper_keys.c.record_id == work["id"])))
    keys.add(work["unique_key"])
    doi = doi_key(work["values"].get("DOI/链接"))
    if doi in keys and not conn.scalar(select(1).where(paper_doi_conflicts.c.key == doi).limit(1)):
        return keys, doi
    return keys, None


def find_source_work(conn, keys, doi, source):
    prefix, id_field = ("openalex:", "id") if source == OPENALEX else ("lens_scholar:", "lens_id")
    stable = {key[len(prefix):].upper() for key in keys if key.startswith(prefix)}
    lookup = stable or ({doi} if doi else set())
    if not lookup:
        return None

    def matches(work):
        if stable:
            return external_id(work.get(id_field)).upper() in stable
        return (doi_key(work.get("doi")) if source == OPENALEX else work_doi(work)) == doi

    latest, archive = paper_authorship_latest, paper_authorship_evidence
    match_latest = latest.c.work_key.in_(stable) if stable else latest.c.doi == doi
    indexed = select(latest.c.content_gzip, latest.c.observed_at, latest.c.snapshot_id).where(
        latest.c.source_id == source, match_latest)
    archived = select(archive.c.content_gzip, archive.c.observed_at, archive.c.snapshot_id).where(
        archive.c.source_id == source, archive.c.work_key.in_(lookup))
    raw = select(snapshots.c.content_gzip, snapshots.c.last_seen_at, snapshots.c.id).where(
        snapshots.c.source_id == source, snapshots.c.http_status == 200, snapshots.c.authorship_indexed.is_(False),
        snapshots.c.content_type.startswith("application/json"))
    evidence = indexed.union_all(archived, raw).subquery()
    query = select(evidence.c.content_gzip, evidence.c.snapshot_id).order_by(
        evidence.c.observed_at.desc(), evidence.c.snapshot_id.desc())
    for compressed, snapshot_id in conn.execute(query):
        if work := next((work for work in works_in_snapshot(source, compressed, snapshot_id) if matches(work)), None):
            return work
    return None


def source_author(work, source, name, ref):
    people = []
    for author in work.get("authorships" if source == OPENALEX else "authors") or []:
        rows = author.get("affiliations") or []
        if source == OPENALEX:
            identity = author.get("author") or {}
            displayed = author.get("raw_author_name") or identity.get("display_name")
            reference = external_id(identity.get("id"))
            texts = [row.get("raw_affiliation_string") for row in rows] + (author.get("raw_affiliation_strings") or [])
        else:
            displayed = " ".join(filter(None, (author.get("first_name"), author.get("last_name"))))
            reference = next((external_id(value).upper() for value in ids(author, "orcid")), "")
            texts = [row.get("name_original") or row.get("name") for row in rows]
        people.append((displayed, reference, texts))
    exact = [person for person in people if ref and person[1] == ref]
    candidates = exact or [person for person in people if norm(person[0]) == norm(name) and (not ref or not person[1])]
    if len(candidates) == 1:
        displayed, _, texts = candidates[0]
        return displayed, list(dict.fromkeys(text.strip() for text in texts if isinstance(text, str) and text.strip()))
    return None, []


def paper_link_evidence(conn, work, link):
    source, credited = link["source_id"], link["author_name"]
    keys, doi = paper_source_keys(conn, work)
    if source == CNKI or (source == "manual" and work["source_id"] == CNKI):
        originals = cnki_originals(conn)
        if original := next((originals[key] for key in sorted(keys) if key.startswith(CNKI_KEY) and key in originals), None):
            name = next((name for name in person_names(original[0]) if norm(name) == norm(credited)), None)
            units = [unit.strip() for unit in re.split(r"[;；]", original[1]) if unit.strip()]
            return name or (credited if source != "manual" else None), units, "work" if units else None
    source_ids = (source,) if source in (OPENALEX, LENS) else ()
    if source == "manual":
        source_ids = tuple(dict.fromkeys(s for s in (work["source_id"], OPENALEX, LENS) if s in (OPENALEX, LENS)))
    for source_id in source_ids:
        if raw := find_source_work(conn, keys, doi, source_id):
            name, units = source_author(raw, source_id, credited, link["author_ref"])
            if name or source != "manual":
                return name or credited, units, "author" if units else None
    # Paper-level source units are useful when an author-level original is unavailable.
    units = list(conn.scalars(select(org.c.name).join(paper_org, paper_org.c.unit_id == org.c.id).where(
        paper_org.c.paper_id == work["id"], paper_org.c.basis == "source").order_by(org.c.name)))
    name = credited if source != "manual" else next((name for name in person_names(
        work["values"].get("作者"), work["values"].get("第一作者")) if norm(name) == norm(credited)), None)
    return name, units, "work" if units else None


def relation_evidence(db, kind, record_id, target, target_id):
    work_kind, work_id, faculty_id = relation_pair(kind, record_id, target, target_id)
    links, work_key = LINK_TABLES[work_kind]
    table, faculty = records[work_kind], records["faculty"]
    overrides = research_link_overrides
    profile = (faculty.c["values"]["姓名"].as_string().label("name"), org.c.name.label("unit_name"),
               faculty.c["values"]["职称"].as_string().label("title"), overrides.c.updated_at)
    query = (select(links, *profile).select_from(links.join(faculty, links.c.faculty_id == faculty.c.id)
             .outerjoin(org, org.c.id == faculty.c.org_unit_id)
             .outerjoin(overrides, and_(overrides.c.target_kind == work_kind, overrides.c.record_id == links.c[work_key],
                                        overrides.c.faculty_id == links.c.faculty_id, overrides.c.action == "include")))
             .where(links.c[work_key] == work_id, links.c.faculty_id == faculty_id))
    with db.engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")
        link = conn.execute(query).mappings().one_or_none()
        if link is None:
            raise NotFound("科研关联不存在")
        work = conn.execute(select(table).where(table.c.id == work_id)).mappings().one()
        if work_kind == "papers":
            name, units, scope = paper_link_evidence(conn, work, link)
        else:
            names = person_names(work["values"].get("发明人"))
            credited = link["inventor_name"]
            name = (next((name for name in names if norm(name) == norm(credited)), None)
                    if link["evidence"] == MANUAL_EVIDENCE else credited)
            unit = conn.scalar(select(org.c.name).where(org.c.id == work["org_unit_id"])) if work["org_unit_basis"] == "source" else None
            units, scope = ([unit], "work") if unit else ([], None)
        originals = conn.execute(select(attachments.c.id, attachments.c.filename, attachments.c.fetch_status).where(
            attachments.c.kind == work_kind, attachments.c.record_id == work_id, attachments.c.relative_path.is_not(None),
            attachments.c.fetch_status.in_(("downloaded", "manual"))).order_by(attachments.c.id)).mappings()
        return {"author_name": name, "source_id": link["source_id"], "affiliations": units, "affiliation_scope": scope,
                "faculty": {"id": faculty_id, **{key: link[key] for key in ("name", "unit_name", "title")}},
                "evidence": link["evidence"], "updated_at": link["updated_at"],
                "work": {"source_url": work["source_url"], "attachments": [dict(row) for row in originals]}}


def link_overrides(conn, work_kind, record_ids=None):
    if conn.exec_driver_sql("PRAGMA table_info(research_link_overrides)").first() is None:
        return {}, set()
    table, faculty, work = research_link_overrides, records["faculty"], records[work_kind]
    query = (select(table.c.record_id, table.c.faculty_id, table.c.action, faculty.c["values"]["姓名"].as_string())
             .select_from(table)
             .join(faculty, faculty.c.id == table.c.faculty_id).join(work, work.c.id == table.c.record_id)
             .where(table.c.target_kind == work_kind))
    if record_ids is not None:
        query = query.where(table.c.record_id.in_(record_ids))
    included, excluded = {}, set()
    for record_id, faculty_id, action, name in conn.execute(query):
        if action == "include":
            included[record_id, faculty_id] = manual_link(work_kind, record_id, faculty_id, name or "")
        else:
            excluded.add((record_id, faculty_id))
    return included, excluded


def plan_faculty_links(conn, table, key, desired, dry_run, *, record_ids=None):
    exists = conn.exec_driver_sql(f"PRAGMA table_info({table.name})").first() is not None
    query = select(table) if record_ids is None else select(table).where(table.c[key].in_(record_ids))
    existing = {(row[key], row["faculty_id"]): dict(row)
                for row in conn.execute(query).mappings()} if exists else {}
    added = desired.keys() - existing.keys()
    removed = existing.keys() - desired.keys()
    changed = {pair for pair in existing.keys() & desired.keys() if existing[pair] != desired[pair]}
    writes = []
    if removed or changed:
        statement = delete(table).where(table.c[key] == bindparam("old_record_id"),
                                        table.c.faculty_id == bindparam("old_faculty_id"))
        writes.append((statement, [{"old_record_id": record, "old_faculty_id": faculty}
                                   for record, faculty in sorted(removed | changed)]))
    if added or changed:
        writes.append((table.insert(), [desired[pair] for pair in sorted(added | changed)]))
    return {"dry_run": dry_run, "links": len(desired),
            "faculty": len({faculty for _, faculty in desired}), "added": len(added), "removed": len(removed),
            "updated": len(changed), "by_evidence": dict(Counter(row["evidence"] for row in desired.values()))}, writes


def active_affiliations(conn):
    all_units = dict(conn.execute(select(org.c.id, org.c.type).where(
        org.c.archived.is_(False), org.c.type != "学校")).all())
    faculty = records["faculty"]
    teacher_units = dict(conn.execute(select(faculty.c.id, faculty.c.org_unit_id).where(
        faculty.c.org_unit_id.in_(all_units))).all())
    academic = {unit_id for unit_id, kind in all_units.items() if kind in TEACHING_UNITS}
    return set(all_units), teacher_units, academic


def plan_paper_affiliations(conn, links, education_id=None, education_papers=()):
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
    writes = []
    if additions or removals or education_additions:
        stamp = now()
        if removals:
            writes.append((delete(paper_org).where(paper_org.c.paper_id == bindparam("old_paper_id"),
                paper_org.c.unit_id == bindparam("old_unit_id"), paper_org.c.basis == "inferred"),
                [{"old_paper_id": paper, "old_unit_id": unit} for paper, unit in sorted(removals)]))
        if additions:
            writes.append((insert(paper_org).on_conflict_do_nothing(),
                          [dict(paper_id=paper, unit_id=unit, basis="inferred") for paper, unit in sorted(additions)]))
        if education_additions:
            origins = {(paper, link["source_id"]) for (paper, _), link in links.items()
                       if paper in education_additions and link["source_id"] in (OPENALEX, LENS, CNKI)}
            if origins:
                writes.append((insert(paper_org_sources).on_conflict_do_nothing(),
                               [dict(paper_id=p, source_id=s, unit_id=education_id) for p, s in sorted(origins)]))
            writes.append((insert(paper_org).on_conflict_do_nothing(),
                         [dict(paper_id=paper, unit_id=education_id, basis="source")
                          for paper in sorted(education_additions)]))
        paper_ids = {paper for paper, _ in additions | removals} | education_additions
        writes.append((update(table).where(table.c.id == bindparam("paper_id")).values(updated_at=stamp),
                       [{"paper_id": paper_id} for paper_id in sorted(paper_ids)]))
    before = direct | {paper for paper, unit in inferred if unit in valid}
    after = direct | matches.keys() | education_additions
    return {"total": total, "before": len(before), "filled": len(after - before), "after": len(after),
            "inferred_added": len(additions), "inferred_removed": len(removals),
            "education_source_added": len(education_additions)}, writes


def link_faculty_papers(db, *, dry_run=False):
    def plan(conn):
        unit_names = paper_unit_names(db, conn)
        education = next((unit for unit in unit_names if unit[2]), None)
        education_papers = set()
        included, excluded = link_overrides(conn, "papers")
        saved_authors = dict(conn.execute(select(paper_source_authors)).all())
        source_authors = saved_authors.copy()
        automatic = build_links(conn, db, education, education_papers, unit_names, excluded, source_authors)
        automatic = {key: row for key, row in automatic.items() if key not in excluded}
        desired = automatic | included
        report, writes = plan_faculty_links(conn, paper_faculty, "paper_id", desired, dry_run)
        verified = {key: row for key, row in automatic.items() if row["evidence"] != UNIQUE_SCHOOL_NAME}
        report["affiliations"], affiliation_writes = plan_paper_affiliations(
            conn, {k: v for k, v in verified.items() if v["evidence"] not in IDENTITY_ONLY},
            education[0] if education else None, education_papers)
        report["author_names"], author_writes = plan_paper_author_names(conn, verified, saved_authors, source_authors)
        cnki = [(paper, faculty) for (paper, faculty), row in verified.items() if row["source_id"] == CNKI]
        report["cnki"] = {"links": len(cnki), "papers": len({paper for paper, _ in cnki}),
                          "faculty": len({faculty for _, faculty in cnki})}
        return report | {"papers": len({paper for paper, _ in desired})}, writes + affiliation_writes + author_writes

    return db.apply_research_plan(plan, dry_run=dry_run)


def plan_paper_author_names(conn, links, saved_authors, source_authors):
    faculty, papers = records["faculty"], records["papers"]
    names = dict(conn.execute(select(faculty.c.id, faculty.c["values"]["姓名"].as_string())).all())
    linked = defaultdict(list)
    for (paper_id, faculty_id), row in links.items():
        linked[paper_id].append((faculty_id, row["author_name"], names.get(faculty_id)))
    counts = dict.fromkeys(AUTHOR_FIELDS, 0)
    stats = Counter()
    changes = []
    backfill = []
    for paper_id, values, locks in conn.execute(select(papers.c.id, papers.c["values"], papers.c.locked_fields)):
        if paper_id not in linked and paper_id not in source_authors:
            continue
        original = source_authors.get(paper_id, {})
        if paper_id not in saved_authors:
            # A legacy snapshot can restore a populated field. It must not introduce an absent one.
            original = {field: value for field, value in original.items() if values.get(field)}
        clean_original = original | paper_text_changes(original)
        baseline = values | {field: value for field, value in clean_original.items() if field not in locks}
        rendered, skipped = author_name_updates(baseline, locks, linked[paper_id])
        display = baseline | rendered
        revisions = {field: display[field] for field in AUTHOR_FIELDS
                     if field in display and display[field] != values.get(field)}
        if paper_id not in saved_authors:
            original = {field: values[field] for field in rendered if field in values} | original
            if original:
                backfill.append({"paper_id": paper_id, "fields": original})
        stats.update(skipped)
        if skipped["ambiguous_items"]:
            stats["ambiguous_papers"] += 1
        if revisions:
            for field in revisions:
                counts[field] += 1
            changes.append({"paper_id": paper_id, "new_values": revisions})
    writes = []
    if backfill:
        writes.append((insert(paper_source_authors), backfill))
    if changes:
        statement = update(papers).where(papers.c.id == bindparam("paper_id")).values(
            values=func.json_patch(papers.c["values"], bindparam("new_values", type_=papers.c["values"].type)), updated_at=now())
        writes.append((statement, changes))
    return {"updated": len(changes), "fields": counts,
            **{key: stats[key] for key in ("ambiguous_items", "ambiguous_papers", "locked_items")}}, writes


def mark_related_candidates(db, target, items, kind, record_id):
    work_kind = relation_work_kind(kind, target)
    links, work_key = LINK_TABLES[work_kind]
    candidates = [item["id"] for item in items]
    with db.engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")
        require_relation_record(conn, kind, record_id)
        created = conn.scalar(select(records[kind].c.created_at).where(records[kind].c.id == record_id))
        groups = faculty_groups(conn)
        if kind == "faculty":
            members = groups.get(record_id, (record_id,))
            query = select(links.c[work_key]).where(links.c.faculty_id.in_(members), links.c[work_key].in_(candidates))
            linked = set(conn.scalars(query))
        else:
            linked_profiles = conn.scalars(select(links.c.faculty_id).where(links.c[work_key] == record_id))
            linked = {member for profile in linked_profiles for member in groups.get(profile, (profile,))}
    for item in items:
        item["already_related"] = item["id"] in linked
    return created


def excluded_relations(conn, kind, target_kind, work_kind, record_id, limit, offset):
    table, target = research_link_overrides, records[target_kind]
    match = [table.c.action == "exclude", table.c.target_kind == work_kind]
    if kind == "faculty":
        member_ids = faculty_groups(conn).get(record_id, (record_id,))
        match.append(table.c.faculty_id.in_(member_ids))
        faculty = records["faculty"]
        rows = table.join(target, target.c.id == table.c.record_id).join(faculty, faculty.c.id == table.c.faculty_id)
    else:
        match.append(table.c.record_id == record_id)
        rows = table.join(target, target.c.id == table.c.faculty_id)
        faculty = target
    if target_kind == "faculty":
        rows = rows.outerjoin(org, target.c.org_unit_id == org.c.id)
        title, detail = "姓名", "所属学院/系"
        cols = [func.coalesce(org.c.name, target.c["values"][detail].as_string()).label("detail"),
                target.c["values"]["职称"].as_string().label("qualification")]
    else:
        title, detail, author = (("论文标题", "发表年份", "第一作者") if target_kind == "papers"
                                 else ("专利名称", "授权年份", "发明人"))
        credited = target.c["values"][author].as_string()
        if target_kind == "papers":
            credited = func.coalesce(func.nullif(credited, ""), target.c["values"]["作者"].as_string())
        cols = [target.c["values"][detail].as_string().label("detail"),
                credited.label("author_name")]
    total = conn.scalar(select(func.count()).select_from(rows).where(*match))
    items = conn.execute(select(target.c.id, target.c["values"][title].as_string().label("title"), target.c.created_at,
        faculty.c.created_at.label("faculty_created_at"), table.c.faculty_id, table.c.updated_at, *cols).select_from(rows).where(*match)
        .order_by(table.c.updated_at.desc(), target.c.id, table.c.faculty_id).limit(limit).offset(offset)).mappings()
    return {"kind": target_kind, "total": total, "items": [dict(row) for row in items]}


def related_records(db, kind, record_id, limit, offset, target=None, *, excluded=False):
    target_kind = (target or "papers") if kind == "faculty" else "faculty"
    work_kind = target_kind if kind == "faculty" else kind
    patent = work_kind == "patents"
    links, work_key = LINK_TABLES[work_kind]
    table, target = records[kind], records[target_kind]
    source_key, target_key = ("faculty_id", work_key) if kind == "faculty" else (work_key, "faculty_id")
    with db.engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")
        created_at = conn.scalar(select(table.c.created_at).where(table.c.id == record_id))
        if created_at is None:
            raise NotFound("记录不存在")
        if excluded:
            return excluded_relations(conn, kind, target_kind, work_kind, record_id, limit, offset) | {
                "source_created_at": created_at}
        match = links.c[source_key] == record_id
        if kind == "faculty":
            member_ids = faculty_groups(conn).get(record_id, (record_id,))
            preferred = func.coalesce(
                func.min(case((links.c.evidence == MANUAL_EVIDENCE, links.c.faculty_id))),
                func.min(links.c.faculty_id))
            grouped = select(links.c[work_key], preferred.label("faculty_id")).where(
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
                credited.label("author_name"), links.c.evidence, links.c.source_id, links.c.faculty_id,
                target.c.created_at]
        order = (cols[2], target.c.id) if target_kind == "faculty" else (cols[3].desc(), target.c.id.desc())
        rows = link_rows.join(target, links.c[target_key] == target.c.id)
        if kind == "faculty":
            rows = rows.join(table, table.c.id == links.c.faculty_id)
        cols.append((table if kind == "faculty" else target).c.created_at.label("faculty_created_at"))
        items = conn.execute(select(*cols).select_from(rows)
                             .where(match).order_by(*order).limit(limit).offset(offset)).mappings()
        return {"kind": target_kind, "total": total, "items": [dict(row) for row in items], "source_created_at": created_at}
