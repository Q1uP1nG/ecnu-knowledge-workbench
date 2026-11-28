from collections import defaultdict

from sqlalchemy import delete, insert, select, update

from .db import faculty_people, faculty_person_profiles, org, records
from .errors import NotFound
from .store import norm


def faculty_groups(conn):
    grouped = defaultdict(set)
    for faculty, person in conn.execute(select(faculty_person_profiles)):
        grouped[person].add(faculty)
    return {faculty: frozenset(members) for members in grouped.values() for faculty in members}


def canonical_faculty(groups, faculty_id):
    return min(groups[faculty_id]) if faculty_id in groups else faculty_id


def unique_faculty(groups, ids):
    return min(ids) if ids and len({canonical_faculty(groups, faculty_id) for faculty_id in ids}) == 1 else None


def identity_candidates(db):
    faculty = records["faculty"]
    with db.engine.connect() as conn:
        groups = faculty_groups(conn)
        rows = conn.execute(select(faculty.c.id, faculty.c.org_unit_id, org.c.name, faculty.c.source_url,
            faculty.c["values"]["姓名"].as_string(), faculty.c["values"]["联系邮箱"].as_string())
            .join(org, org.c.id == faculty.c.org_unit_id).where(~org.c.archived)).all()
    candidates = defaultdict(list)
    for faculty_id, unit_id, unit, url, name, email in rows:
        if normalized := (email or "").strip().casefold():
            candidates[norm(name), normalized].append(
                dict(id=faculty_id, unit_id=unit_id, unit=unit, name=name, profile_url=url,
                     identity=canonical_faculty(groups, faculty_id)))
    return [dict(email=email, profiles=profiles) for (_, email), profiles in sorted(candidates.items())
            if len({row["unit_id"] for row in profiles}) > 1 and len({row["identity"] for row in profiles}) > 1]


def combine_memberships(conn, ids, *, create=True):
    table = faculty_person_profiles
    people = set(conn.scalars(select(table.c.person_id).where(table.c.faculty_id.in_(ids))))
    if not people and not create:
        return None
    person_id = min(people) if people else conn.execute(insert(faculty_people).values({})).inserted_primary_key[0]
    other_people = people - {person_id}
    if other_people:
        conn.execute(update(table).where(table.c.person_id.in_(other_people)).values(person_id=person_id))
        conn.execute(delete(faculty_people).where(faculty_people.c.id.in_(other_people)))
    members = set(conn.scalars(select(table.c.faculty_id).where(table.c.person_id == person_id)))
    if missing := set(ids) - members:
        conn.execute(insert(table), [dict(faculty_id=id, person_id=person_id) for id in sorted(missing)])
    return person_id, sorted(members | set(ids))


def confirm_identity(db, ids):
    if len(set(ids)) < 2 or min(ids) < 1:
        raise ValueError("请提供至少两个不同师资 ID")
    faculty = records["faculty"]
    with db.write() as conn:
        rows = dict(conn.execute(select(faculty.c.id, faculty.c["values"]["姓名"].as_string())
                                 .where(faculty.c.id.in_(ids))).all())
        if rows.keys() != set(ids):
            raise NotFound("有师资 ID 不存在")
        if len({norm(name) for name in rows.values()}) != 1 or not all(rows.values()):
            raise ValueError("仅可确认姓名一致且已经人工核对的师资档案")
        person_id, members = combine_memberships(conn, ids)
        from .research_refresh import request_refresh
        request_refresh(conn)
    return {"person_id": person_id, "profile_ids": members}


def detach_profile(db, faculty_id):
    table = faculty_person_profiles
    with db.write() as conn:
        person = conn.execute(delete(table).where(table.c.faculty_id == faculty_id)
                              .returning(table.c.person_id)).scalar_one_or_none()
        if person is None:
            raise NotFound("此档案没有已确认的共同身份")
        if not conn.scalar(select(table.c.faculty_id).where(table.c.person_id == person).limit(1)):
            conn.execute(delete(faculty_people).where(faculty_people.c.id == person))
        from .research_refresh import request_refresh
        request_refresh(conn)
    return {"detached": faculty_id, "person_id": person}
