"""Additional CNKI identity evidence. Never use it to infer an affiliation."""
import re
from functools import lru_cache
from urllib.parse import urlsplit

from .faculty_identity import unique_faculty
from .paper_authors import name_key


PROFILE = "cnki_profile"
UNIT = "cnki_alias"
APPOINTMENT = "cnki_appointment"
IDENTITY_ONLY = (PROFILE, UNIT, APPOINTMENT)

# https://zhwx.ecnu.edu.cn/8d/d1/c28386a429521/page.htm
# https://www.ecnu.edu.cn/info/1183/71363.htm (华师〔2025〕26号)
UNIT_NAMES = {
    "中文系": "中国语言文学系",
    "物理与电子科学学院": "物理学院",
    "通信与电子工程学院": "信息与电子工程学院（集成电路科学与工程学院）",
}

# Bind secondary appointments to a specific profile AND name, never an entire department.
APPOINTMENTS = {
    ("faculty.ecnu.edu.cn/_s19/qwp/main.psp", "齐卫平", "马克思主义学院"):
        "https://mks.ecnu.edu.cn/24/99/c45991a664729/page.htm",
    ("faculty.ecnu.edu.cn/_s5/jyh/main.psp", "姜宇辉", "政治与国际关系学院"):
        "https://polis.ecnu.edu.cn/t/95",
    ("www.philo.ecnu.edu.cn/aa/dc/c37148a436956/page.htm", "杨国荣", "中国现代思想文化研究所"):
        "https://www.philo.ecnu.edu.cn/aa/dc/c37148a436956/page.htm",
    ("faculty.ecnu.edu.cn/_s33/cg2/main.psp", "曾刚", "中国现代城市研究中心"):
        "https://zyxy.ecnu.edu.cn/89/7f/c36124a428415/page.htm",
}


def publication_match(text, title, venue):
    # Search within one field. Do not join fragments across unrelated citations.
    if len(title) < 10 or len(venue) < 3:
        return False
    start = text.find(title)
    while start >= 0:
        end = start + len(title)
        if venue in text[end:end + 55]:
            return True
        start = text.find(title, end)
    return False


def unit_evidence(name, url, department, units):
    for unit in units:
        for part in re.split(r"[暨/／]", unit):
            if part == department or UNIT_NAMES.get(part) == department:
                return UNIT
            # Nested department or research centre, not arbitrary substring matching.
            if department and part.startswith(department) and part.endswith(("系", "研究所", "中心", "实验室", "委员会")):
                return UNIT
    if url:
        try:
            profile = urlsplit(url)
        except ValueError:
            return None
        if any((profile.netloc + profile.path, name, unit) in APPOINTMENTS for unit in units):
            return APPOINTMENT
    return None


def identity_matcher(profiles, groups):
    @lru_cache(maxsize=None)
    def texts(i):
        return tuple(name_key(field or "") for field in profiles[i][1:])

    def match(name, ids, eligible, title, venue, units, departments):
        title, venue = name_key(title or ""), name_key(venue or "")
        hits = {i for i in ids if any(publication_match(text, title, venue) for text in texts(i))}
        if hits:
            if unique_faculty(groups, hits) is not None:
                return unique_faculty(groups, hits & eligible), PROFILE
            return None, None
        if units and unique_faculty(groups, ids) is not None:
            for i in sorted(eligible):
                evidence = unit_evidence(name, profiles[i][0], departments[i], units)
                if evidence:
                    return i, evidence
        return None, None

    return match
