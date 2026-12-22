import re
from collections import Counter, defaultdict
from itertools import combinations

from sqlalchemy import bindparam, select, update

from .cnki_evidence import IDENTITY_ONLY
from .collectors.faculty import person_name
from .collectors.transfer import leading_affiliation, person_names
from .db import now, paper_faculty, patent_faculty, records
from .faculty_identity import canonical_faculty, faculty_groups, unique_faculty
from .paper_authors import MANUAL_EVIDENCE, UNIQUE_SCHOOL_NAME
from .paper_faculty import active_affiliations, link_overrides, plan_faculty_links
from .patent_identity import cn_grant_number, patent_search_numbers
from .store import norm


IPC = re.compile(r"(?<![A-Z0-9])([A-H][0-9]{2}[A-Z])\s*([0-9]*)\s*(?:/\s*([0-9]+))?", re.I)
# These topics bridge terminology across Chinese patent metadata and local papers in other languages.
TOPICS = {
    "gene_editing": r"基因编辑|碱基编辑|基因治疗|脱氨酶|gene editing|base edit|genome edit|deaminase|crispr",
    "drug_delivery": r"药物递[送释]|抗体偶联|前药|药物偶联|プロドラッグ|drug delivery|prodrug|drug conjugate",
    "wetland_ecology": r"红树林|碳通量|滨海湿地|湿地生态|生态系统碳|mangrove|carbon flux|coastal wetland",
    "terrestrial_invertebrates": r"鳞翅目|昆虫|寄生蜂|陆生无脊椎|lepidopter|insect|parasitoid|aerial invertebrate|soil macrofauna",
    "data_management": r"数据库|分布式数据|数据并行|算子下推|连接查询|query optimiz|distributed data|database system",
    "ferroelectric_devices": r"铁电|场效应晶体管|铁电存储|ferroelectric|field.effect transistor|fefet",
    "optical_guides": r"太赫兹|空芯光[纤纜]|波导|光谱测试|hollow (?:core |waveguide|fiber)|terahertz|waveguide",
    "photovoltaics": r"太阳能电池|光伏|钙钛矿电池|photovoltaic|solar cell",
    "power_storage": r"锂离子电池|钠离子电池|固态电解质|锂硫电池|lithium.ion batter|sodium.ion batter|solid electrolyte",
    "precision_magnetometry": r"磁场稳定|磁场噪声|冷原子|精密光谱|精密测量|magnetic field stabili|magnetometr",
    "optical_frequency_combs": r"光学频率梳|光频梳|精密光谱|optical frequency comb|precision spectroscopy",
    "giant_magnetoimpedance": r"巨磁阻抗|巨磁阻抗效应|\bgmi\b|giant magnetoimpedance",
    "hydrothermal_processing": r"水热处置|水热处理|超.*?临界水|亚临界水|hydrothermal|subcritical water|supercritical water",
}
TOPIC_PATTERNS = {name: re.compile(pattern, re.I) for name, pattern in TOPICS.items()}
LATIN = re.compile(r"\b[a-z][a-z0-9-]{5,}\b", re.I)
HAN = re.compile(r"[\u3400-\u9fff]{4,}")
STOP_TERMS = set("method system technology approach process devices research application development processing "
                 "proposes provides enables includes effective required existing obtained related structure method "
                 "according performance detecting materials scientific achieved thereof provided".split())


def topics(text):
    return {name for name, pattern in TOPIC_PATTERNS.items() if pattern.search(text)}


def terms(text):
    latin = {word.lower() for word in LATIN.findall(text)} - STOP_TERMS
    return latin | {part[i:i + 4] for part in HAN.findall(text) for i in range(len(part) - 3)}


def classification(value):
    matches = IPC.findall((value or "").upper())
    classes = {prefix for prefix, _, _ in matches}
    groups = {prefix + major + "/" + minor for prefix, major, minor in matches if major and minor}
    return classes, groups


def paper_evidence(conn):
    papers = records["papers"]
    paper_text = {row.id: " ".join(filter(None, (row[1].get("论文标题"), row[1].get("技术领域关键词"))))
                  for row in conn.execute(select(papers.c.id, papers.c["values"]))}
    writings = defaultdict(list)
    authors = defaultdict(dict)
    for paper_id, teacher, evidence in conn.execute(
            select(paper_faculty.c.paper_id, paper_faculty.c.faculty_id, paper_faculty.c.evidence)
            .where(paper_faculty.c.evidence.not_in((UNIQUE_SCHOOL_NAME, MANUAL_EVIDENCE, *IDENTITY_ONLY)))):
        writings[teacher].append(paper_text[paper_id])
        authors[paper_id][teacher] = evidence
    coworkers = Counter()
    for pairs in authors.values():
        for pair in combinations(sorted(pairs), 2):
            coworkers[pair] += 2 if any(pairs[i] != "name_unit" for i in pair) else 1
    return writings, {pair for pair, count in coworkers.items() if count >= 2}


def candidate_rows(inventors, names):
    return [(name, names.get(norm(person_name(name)), set())) for name in person_names(inventors)]


def scoped_candidates(candidates, unit, teacher_units, groups):
    result = {}
    for name, teachers in candidates:
        colocated = {teacher for teacher in teachers if teacher_units[teacher] == unit}
        if (faculty_id := unique_faculty(groups, colocated)) is not None:
            result[name] = faculty_id
    return result


def comparable_candidates(teachers, academic_teachers):
    return teachers & academic_teachers or teachers


def topic_evidence(profiles, frequencies, title, facts, teachers):
    limit = max(6, len(profiles) // 32)
    title_terms, work_terms = terms(title), terms(facts)
    main_topics = topics(title) or topics(facts)
    verified = set()
    for teacher in teachers:
        profile_topics, profile_terms = profiles[teacher]
        shared = {term for term in profile_terms & work_terms if frequencies[term] <= limit}
        title_hits = title_terms & shared
        if main_topics & profile_topics or len(title_hits) >= 2 or title_hits and len(shared) >= 5:
            verified.add(teacher)
    return verified


def scoped_portfolios(works, profiles, frequencies, coworkers):
    classes, groups, titles = defaultdict(Counter), defaultdict(set), defaultdict(list)
    for _, _, scoped, signature in works:
        if not scoped:
            continue
        title, facts, codes, subgroups = signature
        teachers = set(scoped.values())
        verified = topic_evidence(profiles, frequencies, title, facts, teachers)
        # Legacy affiliations could themselves have come from a bare name match.
        # Require a second, independent signal before using their patents as IPC evidence.
        for first, second in combinations(sorted(teachers), 2):
            if (first, second) in coworkers:
                verified.update((first, second))
        for teacher in verified:
            classes[teacher].update(codes)
            groups[teacher].update(subgroups)
            titles[teacher].append(title)
    return classes, groups, titles


def co_inventor_evidence(works, academic_teachers):
    # Every pair must have an independently assigned patent. Across units require scoped evidence
    # for both teachers from different patents, so an ambiguous record cannot confirm itself.
    witnessed = defaultdict(lambda: defaultdict(set))
    for row, candidates, scoped, _ in works:
        for teacher in set(scoped.values()):
            for name, matches in candidates:
                candidates_for_name = comparable_candidates(matches, academic_teachers)
                if len(candidates_for_name) == 1 and (other := next(iter(candidates_for_name))) != teacher:
                    witnessed[tuple(sorted((teacher, other)))][teacher].add(row["id"])
        for first, second in combinations(sorted(set(scoped.values())), 2):
            witnessed[first, second][first].add(row["id"])
            witnessed[first, second][second].add(row["id"])
    return witnessed


def inventor_links(candidates, scoped, academic_teachers, domains, coworkers, co_patents, patent_id, known_unit, groups):
    matched = {name: (teacher, "patent_unit") for name, teacher in scoped.items()}
    pending = []
    for name, matches in candidates:
        if name in scoped:
            continue
        pool = comparable_candidates(matches, academic_teachers)
        verified = pool & domains.keys()
        if (teacher := unique_faculty(groups, verified)) is not None:
            matched[name] = (teacher, domains[teacher])
        else:
            pending.append((name, pool))

    anchors = set(scoped.values()) if known_unit else {teacher for teacher, _ in matched.values()}
    for name, pool in pending:
        proof = {}
        for teacher in pool:
            for teammate in anchors - {teacher}:
                pair = tuple(sorted((teacher, teammate)))
                if pair in coworkers:
                    proof[teacher] = "coauthor"
                    break
                history = co_patents.get(pair, {})
                if all(history.get(member, set()) - {patent_id} for member in pair):
                    proof[teacher] = "co_inventors"
        if (teacher := unique_faculty(groups, proof.keys())) is not None:
            matched[name] = (teacher, proof[teacher])
    return matched


def profile_patents(text):
    numbers = {number for raw in patent_search_numbers(text) if (number := cn_grant_number(raw))}
    return norm(text), numbers


def independent_patent_evidence(works, achievements, profiles, frequencies, identities, academic_teachers, names):
    """Only direct evidence can seed a portfolio. Never recurse through inferred links."""
    evidence = defaultdict(dict)
    seeds = defaultdict(set)
    candidates = []
    titles = Counter(norm(signature[0]) for _, _, _, signature in works)
    for row, inventors, scoped, (title, facts, _, groups) in works:
        rid = row["id"]
        number = cn_grant_number(row["values"].get("专利号"))
        title_key = norm(title)
        inventors_here = {norm(name) for name, _ in inventors}
        verified = topic_evidence(profiles, frequencies, title, facts, set().union(*(ids for _, ids in inventors)))
        for name, teachers in inventors:
            # Manual exclusions must not turn a namesake into a unique match.
            teacher = unique_faculty(identities, names.get(norm(person_name(name)), set()))
            if teacher not in teachers or teacher not in academic_teachers or name in scoped:
                continue
            text, numbers = achievements[teacher]
            if number and number in numbers:
                evidence[rid][teacher] = "profile_patent_number"
            elif len(title_key) >= 14 and titles[title_key] == 1 and title_key in text:
                evidence[rid][teacher] = "profile_patent_title"
            if not groups:
                continue
            peers = {peer for peer in inventors_here if len(peer) >= 2 and peer != norm(name)}
            if not peers:
                continue
            if teacher in evidence[rid] or teacher in verified:
                for group in groups:
                    for peer in peers:
                        seeds[teacher, group, peer].add(title_key)
            else:
                candidates.append((rid, teacher, groups, peers, title_key))
    for rid, teacher, groups, peers, title_key in candidates:
        if any(seeds.get((teacher, group, peer), set()) - {title_key}
               for group in groups for peer in peers):
            evidence[rid][teacher] = "ipc_peer"
    return evidence


def link_faculty_patents(db, *, dry_run=False, patent_codes=None):
    patents = records["patents"]

    def plan(conn):
        record_ids = None
        if patent_codes is not None:
            codes = set(patent_codes)
            targets = dict(conn.execute(select(patents.c.record_code, patents.c.id).where(
                patents.c.record_code.in_(codes))).all())
            if not codes or codes - targets.keys():
                raise ValueError("请提供存在的专利编号")
            record_ids = set(targets.values())
        included, excluded = link_overrides(conn, "patents")
        if record_ids is not None:
            included = {pair: link for pair, link in included.items() if pair[0] in record_ids}
        valid, teacher_units, academic = active_affiliations(conn)
        groups_by_faculty = faculty_groups(conn)
        academic_teachers = {teacher for teacher, unit in teacher_units.items() if unit in academic}
        faculty = records["faculty"]
        writings, coworkers = paper_evidence(conn)
        names, own_text, achievements = defaultdict(set), {}, {}
        for teacher, profile in conn.execute(select(faculty.c.id, faculty.c["values"])):
            if teacher in teacher_units and (key := norm(person_name(profile.get("姓名")))):
                names[key].add(teacher)
                achievements[teacher] = profile_patents(profile.get("代表性成果") or "")
                own_text[teacher] = " ".join(filter(None, (
                    profile.get("研究方向关键词"), profile.get("研究方向详述"), *writings[teacher])))

        works = []
        for row in conn.execute(select(patents)).mappings():
            values = row["values"]
            title = values["专利名称"]
            facts = " ".join(filter(None, (title, values.get("技术摘要"), values.get("技术领域关键词"))))
            classes, groups = classification(values.get("技术领域关键词"))
            candidates = [(name, {t for t in teachers if (row["id"], t) not in excluded})
                          for name, teachers in candidate_rows(values.get("发明人"), names)]
            confirmed_unit = row["org_unit_id"] if row["org_unit_basis"] in {"source", "manual"} or (
                "@org_unit_id" in row["locked_fields"]) else None
            scoped = scoped_candidates(candidates, confirmed_unit, teacher_units, groups_by_faculty)
            works.append((dict(row) | {"confirmed_unit": confirmed_unit}, candidates, scoped,
                          (title, facts, classes, groups)))
        profiles = {}
        frequencies = Counter()
        for teacher in teacher_units:
            text = own_text.get(teacher, "")
            profiles[teacher] = topics(text), terms(text)
            frequencies.update(profiles[teacher][1])
        independent = independent_patent_evidence(works, achievements, profiles, frequencies,
                                                  groups_by_faculty, academic_teachers, names)
        ipc_classes, ipc_groups, portfolios = scoped_portfolios(works, profiles, frequencies, coworkers)
        for teacher, titles in portfolios.items():
            patent_text = " ".join(titles)
            previous_topics, previous_terms = profiles[teacher]
            patent_terms = terms(patent_text) - previous_terms
            profiles[teacher] = previous_topics | topics(patent_text), previous_terms | patent_terms
            frequencies.update(patent_terms)
        co_patents = co_inventor_evidence(works, academic_teachers)

        desired, updates = {}, {}
        legacy_candidates = {}
        before = filled = removed = 0
        for row, candidates, scoped, signature in works:
            patent_id, unit_id = row["id"], row["org_unit_id"]
            if record_ids is not None and patent_id not in record_ids:
                continue
            before += unit_id in valid
            title, facts, classes, groups = signature
            teachers = set().union(*(matches for _, matches in candidates)) - set(scoped.values())
            verified = topic_evidence(profiles, frequencies, title, facts, teachers)
            domains = dict.fromkeys(verified, "topic_match")
            for teacher in teachers - verified:
                if groups & ipc_groups[teacher] or any(ipc_classes[teacher][code] >= 2 for code in classes):
                    domains[teacher] = "ipc_match"
            matched = inventor_links(candidates, scoped, academic_teachers, domains,
                                     coworkers, co_patents, patent_id, row["confirmed_unit"] in valid, groups_by_faculty)
            # Apply after coworker matching so these links cannot propagate to further inventors.
            for name, teachers in candidates:
                for teacher in teachers & independent[patent_id].keys():
                    proof = independent[patent_id][teacher]
                    if name not in matched or proof.startswith("profile_patent_"):
                        matched[name] = teacher, proof
            matched = {name: pair for name, pair in matched.items() if (patent_id, pair[0]) not in excluded}
            seen_people = set()
            for name, (teacher, evidence) in matched.items():
                person = canonical_faculty(groups_by_faculty, teacher)
                if person in seen_people:
                    continue
                seen_people.add(person)
                desired.setdefault((patent_id, teacher), dict(patent_id=patent_id, faculty_id=teacher,
                    inventor_name=name, source_id=row["source_id"] or "", evidence=evidence))
            if row["org_unit_basis"] == "legacy" and unit_id in valid and "@org_unit_id" not in row["locked_fields"]:
                legacy_candidates[patent_id] = {teacher for name, teachers in candidates if name not in matched
                                                for teacher in teachers}
            if "@org_unit_id" not in row["locked_fields"] and (
                    row["org_unit_basis"] == "inferred" or unit_id not in valid):
                votes = [{teacher_units[matched[name][0]]} if name in matched else set() for name, _ in candidates]
                inferred = leading_affiliation(votes, academic)
                if inferred != unit_id:
                    updates[patent_id] = inferred
                    filled += unit_id not in valid and inferred in valid
                    removed += unit_id in valid and inferred not in valid
        legacy_retained = 0
        if legacy_candidates:
            for link in conn.execute(select(patent_faculty).where(
                    patent_faculty.c.patent_id.in_(legacy_candidates))).mappings():
                patent_id, teacher = link["patent_id"], link["faculty_id"]
                pair = patent_id, teacher
                if (pair not in desired and pair not in excluded and link["evidence"] != MANUAL_EVIDENCE
                        and teacher in legacy_candidates[patent_id]):
                    # Keep unresolved historical links without using their unit to establish new matches.
                    proof = link["evidence"].removeprefix("legacy:")
                    desired[patent_id, teacher] = dict(link, evidence="legacy:" + proof)
                    legacy_retained += 1
        desired.update(included)
        report, writes = plan_faculty_links(conn, patent_faculty, "patent_id", desired, dry_run, record_ids=record_ids)
        if updates:
            statement = update(patents).where(patents.c.id == bindparam("patent_id")).values(updated_at=now())
            writes.append((statement, [{"patent_id": patent_id, "org_unit_id": unit_id,
                                       "org_unit_basis": "inferred" if unit_id else None}
                                      for patent_id, unit_id in updates.items()]))
        return report | {"patents": len({patent for patent, _ in desired}), "legacy_retained": legacy_retained,
                         "affiliations": {"total": len(works) if record_ids is None else len(record_ids),
                                          "before": before, "filled": filled, "removed": removed,
                                          "after": before + filled - removed}}, writes

    return db.apply_research_plan(plan, dry_run=dry_run)
