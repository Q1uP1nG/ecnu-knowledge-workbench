import gzip
import json
import re
import unicodedata
from collections import defaultdict
from copy import copy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import islice
from urllib.parse import parse_qs, urlencode, urlsplit

from bs4 import BeautifulSoup
from sqlalchemy import func, select

from ..attachments import Original
from ..db import digest, faculty_keyword_states, faculty_profile_checks, logs, now, org, records, runs, snapshots, tombstones
from ..errors import Cancelled
from ..faculty_sections import bibliography_tail, classify_sections, heading
from ..store import FACULTY_DETAIL_FIELDS, Entry, Unit, append_notes, descendants, norm, sync_units, units
from .base import BaseCollector, FetchError, clean, link, preferred, public_url, text_of

SCHOOL = "华东师范大学"
ROOT_KEY = "ecnu"
RANK_LEVELS = (
    ("助教",),
    ("助理教授", "助理研究员", "讲师", "工程师", "实验师"),
    ("青年研究员", "副教授", "副研究员", "高级工程师", "高级实验师"),
    ("教授", "研究员"),
    ("讲席教授", "特聘教授"),
)
RANK_WEIGHT = {rank: level for level, ranks in enumerate(RANK_LEVELS) for rank in ranks}
RANK = re.compile("|".join(sorted(RANK_WEIGHT, key=len, reverse=True)))
SUPPLEMENT_RANK = re.compile(r"紫江特聘教授|文科资深教授|" + RANK.pattern)
PAGE_CHROME = (
    "header, nav, footer, aside, script, style, [role=navigation], .navbar, .navigation, "
    ".site-header, .site-footer, #header, #footer, #nav, .nav, .menu, .wp-menu, .breadcrumb, .sidebar"
)
CHINESE_NAME = r"[\u3400-\u9fff·]{2,8}"
LATIN_NAME = r"[A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ .’'\-]*"
RANK_LABEL = re.compile(r"^(?:专业技术职务|职称)\s*[：:]\s*")
OTHER_ROLES = re.compile(r"社会兼职|学术兼职|科研项目|代表性成果|学术成果|荣誉及奖励")
INCIDENTAL_RANK = re.compile(
    r"(?:曾任|曾兼任)[^，,。；;]{0,28}$|(?:兼职|客座|访问|外国人|博士后|责任|实习)\s*$"
)
EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", re.ASCII)
OBFUSCATED_EMAIL = re.compile(
    r"(?:电子邮箱|邮箱|E-?mail)\s*[：:]\s*([\w.+-]+)\s*[#＃]\s*([\w.-]+\.[A-Za-z]{2,})", re.I | re.ASCII
)
RESEARCH = re.compile(r"研究方向|研究领域|研究兴趣|Research (?:Interests?|Areas?)|^专业方向[：:]?$", re.I)
RESULTS = re.compile(r"代表性成果|代表性论文|代表论文|代表著作|科研成果|学术成果|Selected Publications|^主要成果[：:]?$", re.I)
RESEARCH_LABEL = r"(?:主要)?(?:研究方向|研究领域|研究兴趣|专业方向|科研方向|学术专长)|Research (?:Interests?|Areas?)"
RESULTS_LABEL = (r"(?:主要|近期|代表性|学术|发表|期刊|会议)?(?:论文|成果|论著|著作)|科研成果|"
                 r"(?:近年来的)?主要学术(?:研究成果|论文(?:如下)?)|"
                 r"著作及部分参考|古籍整理著作|编著或教材|所著论述|报刊及媒体论文|"
                 r"专著(?:与参编著作、教材|和译著)?|译著|著作书籍|计算机会议论文|近期发表|学术发表|"
                 r"(?:(?:selected|recent) )?publications")
INLINE_RESEARCH = re.compile(rf"^(?:{RESEARCH_LABEL})\s*[：:]\s*(\S.*)$", re.I)
INLINE_RESULTS = re.compile(rf"^(?:{RESULTS_LABEL})\s*[：:]\s*(\S.*)$", re.I)
STANDALONE_RESEARCH = re.compile(rf"(?:{RESEARCH_LABEL})", re.I)
STANDALONE_RESULTS = re.compile(rf"(?:{RESULTS_LABEL})", re.I)
BLOCK_HEADING = re.compile(r"^h[1-6]$")
RESULTS_EVIDENCE = re.compile(
    r"(?:19|20)\d{2}|《[^》]{2,}》|doi\s*:|\b(?:journal|proceedings|vol\.|pp\.)|"
    r"出版社|出版|发表|卷[，,]|第\s*\d+\s*期", re.I
)
OTHER_SECTION_HEADING = re.compile(
    r"(?:个人简介|教育经历|工作经历|社会兼职|学术兼职|教学(?:工作|经历)|招生(?:与培养|招聘|信息|要求)?|"
    r"联系方式|(?:团队|实验室|课题组)成员|新闻动态|新闻|"
    r"news(?: and highlights)?|(?:current |former |group )?(?:students|members)|"
    r"teaching(?: experience)?|contact(?: information)?)",
    re.I,
)
RESEARCH_END_HEADING = re.compile(
    r"(?:(?:近期|主要|部分|课题组)?(?:代表性)?(?:学术|期刊|科研|研究)?(?:成果|论文|文章)(?:列表|清单)?|"
    r"(?:list of )?(?:(?:selected|research|recent) )?publications?|"
    r"科研项目|项目主持|荣誉(?:及奖励)?|获奖情况|(?:academic )?awards(?: and distinctions)?|"
    r"(?:组内|课题组)研究进展|课题组[^。！？]{1,24}代表性(?:论文|文章)|"
    r"[^。！？]{1,28}[（(]节选[）)])",
    re.I,
)
OTHER_SECTION_PREFIX = re.compile(r"^(?:学习和工作经历|教育经历|工作经历|联系方式)\s*[：:]")
SECTION_BOUNDARY = re.compile(
    r"(?:教育背景|教育(?:与)?工作经历|工作与研究经历|学术经历|学术兼职|社会兼职|个人资料|基本情况|开设课程|"
    r"开授课程|教授课程|所教课程|主讲课程|教学|主要教学活动|科研项目|研究项目|主持(?:科研)?项目|"
    r"主持并参加的各类科研项目|参与项目|在研项目|项目经历|"
    r"(?:主持|参与|科研|主要)(?:科研)?课题|荣誉(?:与获奖|及奖励)|科研获奖|学术荣誉|获奖情况|实验室信息|"
    r"招生信息|加入我们|联系方式|(?:联系|电子)?邮箱|Email|联系电话|办公地址|研究标签)", re.I
)
PROFILE_NONRESEARCH = re.compile(
    r"^(?:(?:19|20)\d{2}(?:\s*[.．年]\s*\d{1,2}\s*月?)?\s*[-－—–至~～]|"
    r"教育\s*(?:与\s*)?工\s*作\s*经\s*历|\[?\d{1,3}[.．、）)\]]\s*[A-Z][A-Za-z .-]{3,},|"
    r"(?:主持|参与).{0,32}(?:项目|课题|基金)|[\u3400-\u9fff]{2,35}(?:学会|协会|研究会).{0,18}(?:理事|委员|会长|秘书长))"
)
PROJECT_ONLY = re.compile(r"^(?:\d+[、.．]\s*)?(?:主持|参与|承担|(?:国家|国)社科|教育部项目).{0,60}(?:项目|课题|基金)")
RECRUITMENT_LINE = re.compile(
    r"^(?:(?:updated|更新)\s*20\d{2}\s*[：:]\s*)?"
    r"(?:招收\s*(?:20\d{2}\s*级\s*)?(?:本科生|硕士生|博士生|研究生)|欢迎[^。！？]{0,55}(?:报考|申请)|非常欢迎)",
    re.I,
)
GENERATED_RESEARCH_DETAIL = re.compile(r"^\s*本地关联(?:论文和专利|论文|专利)(?:涉及|包括)")


@dataclass
class ProfileBatch:
    limit: int | None = None
    attempted: int = 0
    failed: int = 0
    truncated: bool = False
    directory_page_failed: bool = False


def balanced_brackets(text):
    stack, remove = [], set()
    pairs = {")": "(", "）": "（"}
    for index, char in enumerate(text):
        if char in pairs.values():
            stack.append((index, char))
        elif char in pairs:
            if stack and stack[-1][1] == pairs[char]:
                stack.pop()
            else:
                remove.add(index)
    remove.update(index for index, _ in stack)
    return "".join(char for index, char in enumerate(text) if index not in remove)


def profile_key(url):
    parsed = urlsplit(url)
    if parsed.hostname == "faculty.ecnu.edu.cn":
        path = re.sub(r"/list\.psp$", "/main.psp", parsed.path)
        return f"https://{parsed.hostname}{path}"
    return url


def is_campus_url(url):
    try:
        target = urlsplit(url)
        host = target.hostname or ""
        return (target.scheme in {"http", "https"} and target.username is None
                and target.port != 0 and bool(re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)*ecnu\.edu\.cn", host)))
    except ValueError:
        return False


def person_name(value):
    name = clean(value)
    match = re.fullmatch(
        rf"({CHINESE_NAME})\s*(?:[（(]\s*(?:{CHINESE_NAME}|{LATIN_NAME})\s*[）)]|[,，/／]\s*{LATIN_NAME})", name)
    if not match:
        match = re.fullmatch(rf"({LATIN_NAME})\s*[（(]\s*{CHINESE_NAME}\s*[）)]", name)
    return match[1].strip() if match else re.sub(
        rf"^({CHINESE_NAME})[\s,，、]+(?:博士生导师|硕士生导师|{RANK.pattern}).*$", r"\1", name)


def same_profile(candidate, incoming):
    email = clean(incoming.get("联系邮箱")).casefold()
    if email and email == clean(candidate.get("联系邮箱")).casefold():
        return True
    research = clean("；".join((incoming.get("研究方向详述") or "").splitlines()))
    previous = clean("；".join((candidate.get("研究方向详述") or "").splitlines()))
    return len(research) >= 28 and (research == previous or
                                    len(previous) == 200 and research.startswith(previous))


def profile_affiliations(soup, parent, aliases):
    """Read declared departments and current posts, excluding navigation and past appointments."""
    evidence = set()
    prefixes = (norm(SCHOOL + parent), norm(SCHOOL), norm(parent), "eastchinanormaluniversity")

    def match(value, *, current_post=False):
        value = norm(value)
        for prefix in prefixes:
            if value.startswith(prefix):
                value = value.removeprefix(prefix)
                break
        for unit_id, names in aliases.items():
            if value in names or current_post and any(value.startswith(name) for name in names):
                evidence.add(unit_id)

    for node in soup.select("li, p, tr, dt, .tip"):
        if node.name == "dt":
            value = text_of(node) + "：" + text_of(node.find_next_sibling("dd"))
        else:
            value = text_of(node)
        if node.name != "dt" and node.select_one("li, p, tr"):
            continue
        label = re.match(r"^(?:部门|所属单位|工作单位|所属学院|所属院系|所在院系|直属机构)(?:\s*[:：]\s*|\s+)(.+)$", value)
        if label or "tip" in node.get("class", ()):
            for part in re.split(r"[、,，;；/／]", label[1] if label else value):
                match(part)

    for heading in soup.select("h2, h3, h4"):
        label = text_of(heading)
        if label not in {"工作经历", "任职经历", "个人简介"}:
            continue
        section = heading.find_parent(class_="post")
        body = section.select_one(".con") if section else heading.find_next_sibling()
        if body is None:
            continue
        for paragraph in body.find_all(["p", "li", "tr"], recursive=False) or [body]:
            for line in re.split(r"[。；;]", text_of(paragraph)):
                school, _, job = line.partition(SCHOOL)
                if not job or not re.search(r"教授|研究员|任教|教师|学者|讲师|高工|主任", job):
                    continue
                current = re.search(r"至今|迄今|现任|现为|现在|目前", line)
                undated = not re.search(r"\d{4}|曾任|曾在|毕业|就读", school)
                if current or (undated and (label != "个人简介" or len(school) <= 16)):
                    match(SCHOOL + job, current_post=True)
    return evidence


def profile_rank(body, name):
    for item in body.select("li"):
        value = text_of(item)
        if RANK_LABEL.match(value) and (rank := RANK.search(RANK_LABEL.sub("", value))):
            return rank.group()
    # Some departmental pages introduce the teacher and title before the biography.
    first_lines = (text_of(node) for node in body.select("p,h1,h2,h3,h4"))
    for line in islice(filter(None, first_lines), 2):
        label = line.rstrip("。 ")
        if len(label) <= 45 and (label.startswith(SCHOOL) or name and label.startswith(name) or RANK.fullmatch(label)):
            if rank := RANK.search(label):
                return rank.group()
    overview = OTHER_ROLES.split(text_of(body)[:1100], maxsplit=1)[0]
    ranks = (match.group() for match in RANK.finditer(overview)
             if not INCIDENTAL_RANK.search(overview[max(0, match.start() - 36):match.start()]))
    return max(ranks, key=RANK_WEIGHT.get, default=None)


def supplement_rank(body, name, stated_role):
    if match := SUPPLEMENT_RANK.search(stated_role):
        return match.group()
    ranks = set()
    for line in islice(filter(None, (text_of(node) for node in body.select("li,p,h1,h2,h3,h4"))), 12):
        for sentence in re.split(r"[。；;]", line):
            value = sentence.strip()
            if SUPPLEMENT_RANK.fullmatch(value):
                ranks.add(value)
                continue
            if not (RANK_LABEL.match(value) or value.startswith(name) or
                    (SCHOOL in value and (len(value) <= 65 or re.search(r"至今|迄今|现任", value)))):
                continue
            for match in SUPPLEMENT_RANK.finditer(value):
                if (not INCIDENTAL_RANK.search(value[:match.start()])
                        and not value[match.end():].startswith(("课", "过", "了", "的"))):
                    ranks.add(match.group())
    return next(iter(ranks)) if len(ranks) == 1 else None


def split_keyword_terms(text):
    text = balanced_brackets(text)
    depth = start = 0
    for index, char in enumerate(text):
        if char in "(（":
            depth += 1
        elif char in ")）":
            depth -= 1
        if depth or char in "()（）":
            continue
        if char in "、，,；;‚\n":
            yield text[start:index]
            start = index + 1
    yield text[start:]


def keyword_key(term):
    return " ".join(unicodedata.normalize("NFKC", term).casefold().split())


BIOGRAPHICAL_KEYWORD = re.compile(
    r"(?:(?:(?:文学|理学|工学|法学|教育学|医学|管理学|经济学|历史学|哲学|农学|艺术学)"
    r")?(?:博士|硕士|学士)|(?:博士|硕士)生导师|博导|硕导|(?:讲席|特聘|副|助理)?教授|"
    r"(?:高级|青年|副|助理)?研究员|讲师|博士后)"
)
TOPIC_FRAGMENT = re.compile(r"^(?:[a-z0-9][a-z0-9 &/+.-]*-(?:based|driven)?|optimization|analysis|modeling|研究|方法)$", re.I)


def is_biographical_keyword(term):
    return bool(BIOGRAPHICAL_KEYWORD.fullmatch(keyword_key(term)))


def is_research_keyword(term):
    return not (is_biographical_keyword(term) or TOPIC_FRAGMENT.fullmatch(keyword_key(term)))


def clean_faculty_keywords(value, name, *, model_output=False):
    if not isinstance(value, str):
        return value
    terms = list(split_keyword_terms(value))
    name_key = keyword_key(name or "")
    drop_name = model_output or len(name_key) >= 3 or any(is_biographical_keyword(term) for term in terms)
    keep = [term.strip() for term in terms if is_research_keyword(term)
            and not (drop_name and name_key and keyword_key(term) == name_key)]
    return (",".join(filter(None, keep)) or None) if len(keep) != len(terms) else value


def is_generated_research_detail(text):
    return bool(GENERATED_RESEARCH_DETAIL.match(text))


def subsection_text(nodes, *, research):
    parts = []
    seen = set()
    for node in nodes:
        text = text_of(node)
        if not text:
            continue
        label = text.strip("：: ")
        if OTHER_SECTION_HEADING.fullmatch(label) or OTHER_SECTION_PREFIX.match(text) or (
                research and (RESEARCH_END_HEADING.fullmatch(label) or RECRUITMENT_LINE.match(text))):
            break
        if text not in seen:
            seen.add(text)
            parts.append(text)
    return parts


def panel_text(blocks, *, research):
    """Handle nonstandard panels without widening extraction beyond the panel."""
    parts = subsection_text(blocks, research=research)
    if not parts:
        lines = list(dict.fromkeys(filter(None, map(text_of, blocks))))
        if not lines:
            return []
        if research and RECRUITMENT_LINE.match(lines[0]):
            return classify_sections("\n".join(lines), "").research.splitlines()
        if not research:
            if lines[0].casefold().strip(":： ") in {"news", "新闻", "新闻动态"}:
                return bibliography_tail(lines)
            if heading(lines[0])[0] == "profile":
                return classify_sections("", "\n".join(lines)).results.splitlines()
    return parts


def section_label(text):
    label = re.sub(r"^(?:[一二三四五六七八九十]+[、.．]|\d{1,2}[、.．]|[（(][一二三四五六七八九十\d]+[）)])\s*",
                   "", text.strip(" \t：:【】")).strip()
    label = re.sub(r"\s*[（(][^（）()]{1,20}(?:作者|节选|部分)[）)]$", "", label)
    return re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", label)


def adjacent_section(node, *, research):
    parts = []
    for sibling in node.find_next_siblings():
        if BLOCK_HEADING.fullmatch(sibling.name) and (research or not text_of(sibling).startswith("《")):
            break
        for block in sibling.select("li, p") or [sibling]:
            text = text_of(block)
            label = section_label(text)
            label_prefix = section_label(re.split(r"[：:]", text, maxsplit=1)[0])
            if (SECTION_BOUNDARY.fullmatch(label_prefix) or OTHER_SECTION_HEADING.fullmatch(label_prefix)
                    or STANDALONE_RESEARCH.fullmatch(label_prefix)):
                return list(dict.fromkeys(parts))
            if research and (STANDALONE_RESULTS.fullmatch(label_prefix) or RESEARCH_END_HEADING.fullmatch(label)
                             or RECRUITMENT_LINE.match(text) or PROFILE_NONRESEARCH.match(text)
                             or RESULTS_EVIDENCE.search(text) and "《" in text):
                return list(dict.fromkeys(parts))
            if text and not STANDALONE_RESULTS.fullmatch(label):
                parts.append(text)
    return list(dict.fromkeys(parts))


def expanded_sections(body, *, want_research, want_results):
    research, inline_paragraph, results = "", "", {}
    for node in body.select("h1, h2, h3, h4, h5, h6, p, dt, td"):
        if node.find(["p", "td", "dt"], recursive=True):
            continue
        text = text_of(node)
        label = section_label(text)
        if want_research and not research:
            if match := INLINE_RESEARCH.fullmatch(text):
                if node.name == "p":
                    inline_paragraph = inline_paragraph or match[1]
                else:
                    research = match[1]
            elif STANDALONE_RESEARCH.fullmatch(label):
                parts = adjacent_section(node, research=True)
                if parts:
                    research = "\n".join(parts)
        if want_results:
            if match := INLINE_RESULTS.fullmatch(text):
                parts = [match[1], *adjacent_section(node, research=False)]
            elif STANDALONE_RESULTS.fullmatch(label):
                parts = adjacent_section(node, research=False)
            else:
                continue
            if any(RESULTS_EVIDENCE.search(part) and not PROJECT_ONLY.match(part) for part in parts):
                for part in parts:
                    inline = INLINE_RESULTS.fullmatch(part)
                    results.setdefault(inline[1] if inline else part, part)
    return research or inline_paragraph, "\n".join(results.values())


def unit_type(name, group=""):
    if name.endswith("学部"):
        return "学部"
    if group == "书院" or name.endswith("书院"):
        return "书院"
    if name.endswith(("系", "教学部")):
        return "系"
    if name.endswith(("研究院", "研究所", "实验室", "研究中心")):
        return "研究机构"
    return "学院" if "学院" in name else "直属单位"


def return_fields(names):
    return json.dumps([{"field": name, "name": name} for name in names.split()])


class FacultyCollector(BaseCollector):
    SUPPLEMENT_CACHE = "application/x-ecnu-faculty-supplement+json"

    @property
    def selectors(self):
        return self.config["selectors"]

    def directory_api(self, data, referer):
        cache_options = ({"cache_if": self.cacheable_teacher_directory}
                         if data.get("pageEvent") == "dataSearchByPageIndex" else {})
        response = self.fetch(self.config["faculty_query"], data=data, headers={
            "Referer": referer, "Origin": "https://faculty.ecnu.edu.cn", "X-Requested-With": "XMLHttpRequest",
        }, **cache_options)
        payload = json.loads(response)
        if not isinstance(payload.get("data"), list):
            raise ValueError("教师主页系统响应缺少 data 列表")
        return payload

    def teacher_directory_has_shells_only(self, items):
        for row in items:
            if not isinstance(row, dict):
                continue
            if isinstance(row.get("title"), str) and clean(row["title"]):
                return False
            value = row.get("cnUrl")
            if isinstance(value, str) and clean(value):
                try:
                    if link(self.config["faculty_unit"], value, "faculty.ecnu.edu.cn"):
                        return False
                except ValueError:
                    continue
        return bool(items)

    def cacheable_teacher_directory(self, body):
        try:
            items = json.loads(body).get("data")
        except (ValueError, AttributeError):
            return False
        return isinstance(items, list) and not self.teacher_directory_has_shells_only(items)

    def official_units(self, soup):
        found = defaultdict(dict)
        for block in soup.select(self.selectors["groups"]):
            group = text_of(block.select_one(self.selectors["group_name"]))
            for anchor in block.select(self.selectors["unit_link"]):
                name = text_of(anchor)
                if name:
                    website = link(self.config["org_url"], anchor.get("href"))
                    found[name].setdefault(website or group, (website, group))
        if not found:
            raise ValueError("院系设置页没有匹配到组织节点")
        parents = defaultdict(list)
        for parent, children in self.config["parents"].items():
            if parent not in found:
                continue
            for name in children:
                parents[name].append(parent)
                if name not in found:
                    found[name][parent] = ("", parent)
        result = {}
        for name, locations in found.items():
            for identity, (website, group) in locations.items():
                choices = parents[name]
                parent = group if group in choices else choices[0] if len(choices) == len(locations) == 1 else None
                if parent is None and len(locations) > 1 and len(found.get(group, ())) == 1 and group != name:
                    parent = group
                if len(locations) == 1:
                    website = self.config.get("website_overrides", {}).get(name, website)
                parent_key = f"ecnu:{parent}" if parent and len(found[parent]) == 1 else ROOT_KEY
                if len(locations) > 1 or parent_key != ROOT_KEY:
                    key = "ecnu:org:" + digest([parent_key, name, identity if len(locations) > 1 else ""])
                else:
                    key = f"ecnu:{name}"
                result[key] = Unit(key, name, unit_type(name, group), parent_key, website)
        return result

    def discover(self):
        official = self.official_units(self.html(self.config["org_url"]))
        by_name = defaultdict(list)
        for unit in official.values():
            by_name[unit.name].append(unit)
        alternatives = {norm(name): name for name in by_name}
        for children in self.config["parents"].values():
            for name, aliases in children.items():
                alternatives.update({norm(alias): name for alias in aliases})
        for name, aliases in self.config.get("faculty_aliases", {}).items():
            alternatives.update({norm(alias): name for alias in aliases})
        websites = self.config.get("website_overrides", {})
        directory_ids = set()
        try:
            for page in range(1, 101):
                params = {
                    "siteId": 2, "pageIndex": page, "rows": 100, "articleType": 0,
                    "isShowDepart": 0, "isDepartUrl": 0, "departmentSearch": 1, "parentDepartId": 0,
                    "orgClassification": 1,
                    "returnInfos": return_fields("collegeId collegeName collegeEnName url count fullDepartName departCategoryId orgType"),
                }
                payload = self.directory_api(params, self.config["faculty_directory"])
                if page == 1 and not payload["data"]:
                    self.html(self.config["faculty_directory"])
                    payload = self.directory_api(params, self.config["faculty_directory"])
                    if not payload["data"]:
                        raise ValueError("公开教师目录列表为空")
                for item in payload["data"]:
                    label = clean(item.get("fullDepartName") or item.get("collegeName"))
                    directory_id = str(item.get("collegeId") or "")
                    if not label or not directory_id or directory_id in directory_ids:
                        continue
                    directory_ids.add(directory_id)
                    short = clean(item.get("collegeName"))
                    name = (alternatives.get(norm(label)) or alternatives.get(norm(short))
                            or alternatives.get(norm(label.split("、")[0])) or short or label)
                    label_key, name_key = norm(label), norm(name)
                    parents = [unit for unit in official.values() if unit.name != name
                               and label_key.startswith(norm(unit.name) + name_key)]
                    parent = parents[0] if len(parents) == 1 else None
                    candidates = by_name[name]
                    if parent is not None:
                        candidates = [unit for unit in candidates if unit.parent_key == parent.key]
                    elif len(candidates) > 1:
                        candidates = [unit for unit in candidates if unit.parent_key in official
                                      and norm(official[unit.parent_key].name) in label_key]
                    if len(candidates) == 1:
                        unit = candidates[0]
                    else:
                        key = f"ecnu:directory:{directory_id}"
                        unit = Unit(key, name, unit_type(name), parent.key if parent else ROOT_KEY,
                                    websites.get(name, ""))
                        official[key] = unit
                    if item.get("count") and not unit.faculty_url:
                        query = urlencode({"wp_tw_orgId": directory_id, "wp_tw_orgName": label,
                                          "wp_tw_displayStyle": 1, "wp_tw_complete": 0,
                                          "wp_tw_language": 1, "wp_tw_teachStatus": 1, "wp_tw_deptTecOrder": 1})
                        unit.faculty_url = f'{self.config["faculty_unit"]}?{query}'
                if not payload["data"] or page * 100 >= int(payload.get("total") or 0):
                    break
        except Cancelled:
            raise
        except Exception as exc:
            self.ctx.failure(f"教师主页目录读取失败：{exc}", self.config["faculty_directory"])
        internal = set(map(norm, self.config.get("affiliation_aliases", {}).get("教育学部", ())))
        result = [Unit(ROOT_KEY, SCHOOL, "学校", website_url="https://www.ecnu.edu.cn/")]
        for unit in sorted(official.values(), key=lambda item: item.parent_key != ROOT_KEY):
            if norm(unit.name) in internal:
                continue
            site = self.config.get("department_sources", {}).get(unit.name)
            if site and len(by_name[unit.name]) <= 1:
                unit.faculty_url = site["url"]
            result.append(unit)
        return result

    def collect(self):
        self.unavailable = defaultdict(lambda: defaultdict(set))
        if self.options.get("supplement_only"):
            rows = units(self.ctx.db)
            replay = self.options.get("replay_cache", False)
            if not replay:
                self.cached_campus_failures(rows)
            self.collect_supplements(rows, replay=replay)
            return
        if self.options.get("replay_cache"):
            self.replay()
            return
        only = self.options.get("unit_ids") or []
        if not only or not units(self.ctx.db):
            found = self.discover()
            self.ctx.log("info", f"发现 {len(found) - 1} 个院系或机构节点", self.config["org_url"])
            if not self.ctx.dry_run:
                sync_units(self.ctx.db, found, guard=self.ctx.active)
        rows = units(self.ctx.db)
        if not rows and self.ctx.dry_run:
            key_ids = {item.key: index + 1 for index, item in enumerate(found)}
            rows = [{"id": key_ids[item.key], "name": item.name, "type": item.type, "parent_id": key_ids.get(item.parent_key),
                     "faculty_url": item.faculty_url, "enabled": True} for item in found]
        roots = only or [row["id"] for row in rows if row["parent_id"] is None]
        allowed = set().union(*(descendants(rows, root, respect_enabled=True) for root in roots))
        targets = [row for row in rows if row["id"] in allowed and row["faculty_url"]]
        if only and not targets:
            self.ctx.log("warning", "所选节点及其启用子节点没有配置教师主页目录")
        if not only and not targets:
            raise ValueError("没有可采集的院系教师目录")
        max_units = self.options.get("max_units") or len(targets)
        last = dict(self.ctx.previous_cursor.get("faculty_units") or {})
        retries = dict(self.ctx.previous_cursor.get("faculty_unit_retries") or {})
        if not last:
            faculty = records["faculty"]
            with self.ctx.db.engine.connect() as conn:
                for unit_id, stamp in conn.execute(select(faculty.c.org_unit_id, func.max(faculty.c.updated_at))
                        .where(faculty.c.source_id == self.ctx.source_id, faculty.c.org_unit_id.is_not(None))
                        .group_by(faculty.c.org_unit_id)):
                    last[str(unit_id)] = stamp
        eligible = targets
        if not only and self.ctx.mode == "incremental":
            stamp = now()
            eligible = [unit for unit in targets if retries.get(str(unit["id"]), {}).get("after", "") <= stamp]
            eligible.sort(key=lambda unit: (str(unit["id"]) not in retries,
                                            last.get(str(unit["id"]), ""), unit["id"]))
        batch = eligible[:max_units]
        if len(batch) < len(targets):
            self.ctx.partial = True
        for unit in batch:
            key = str(unit["id"])
            try:
                details = self.collect_unit(unit)
            except Cancelled:
                raise
            except Exception as exc:
                self.ctx.failure(f'{unit["name"]}：{exc}', unit["faculty_url"])
                retry = True
            else:
                self.ctx.partial |= details.truncated
                all_details_failed = details.attempted > 0 and details.attempted == details.failed
                retry = details.directory_page_failed or all_details_failed
                if all_details_failed:
                    self.ctx.log("warning", f'{unit["name"]}：本批 {details.attempted} 个教师详情均失败，将退避重试',
                                 unit["faculty_url"])
            if retry:
                failures = retries.get(key, {}).get("failures", 0) + 1
                retry_at = datetime.now(timezone.utc) + timedelta(hours=2 ** min(failures - 1, 7))
                retries[key] = {"failures": failures, "after": retry_at.isoformat(timespec="microseconds")}
            else:
                retries.pop(key, None)
            last[key] = now()
            self.ctx.checkpoint("faculty_units", last, faculty_unit_retries=retries)
        supplemental = [row for row in rows if row["id"] in allowed and
                        (row in batch or not row["faculty_url"] and (not only or row["id"] in only))]
        self.collect_supplements(supplemental)

    def cached_campus_failures(self, rows):
        names = {norm(unit["name"]): unit for unit in rows}
        with self.ctx.db.engine.connect() as conn:
            failed_urls = set(conn.scalars(select(logs.c.url).join(runs, runs.c.id == logs.c.run_id).where(
                runs.c.source_id == self.ctx.source_id, logs.c.message.startswith("教师主页解析失败"))))
        if not failed_urls:
            return
        for url, raw in self.cached(""):
            if url != self.config["faculty_query"]:
                continue
            for row in json.loads(raw).get("data") or []:
                target = link(self.config["faculty_unit"], row.get("cnUrl"), "faculty.ecnu.edu.cn")
                if target in failed_urls and (unit := names.get(norm(row.get("department")))):
                    self.failed_campus_profile(unit, row, target)

    def collect_college_roster(self, unit, site, batch):
        listing = site["url"]
        host = urlsplit(listing).hostname

        def allowed(url):
            return is_campus_url(url) and urlsplit(url).hostname in {host, "faculty.ecnu.edu.cn"}

        self.ctx.log("info", f'读取 {unit["name"]} 学院官网名录', listing)
        raw, final = self.fetch_campus_page(listing, allowed=allowed)
        cards = BeautifulSoup(raw, "lxml").select(site["roster_cards"])
        entries = {}
        for card in cards:
            anchor = card.select_one("p a[href]")
            if not anchor or not re.match(r"^姓名\s*[：:]", text_of(card.select_one("p"))):
                continue
            name = re.sub(r"\s*[（(]兼(?:职)?[）)]\s*$", "", text_of(anchor))
            name = self.supplement_name(site.get("roster_names", {}).get(name, name))
            if not name:
                continue
            text = text_of(card)
            email = EMAIL.search(text)
            role = re.search(r"职称\s*[：:]\s*([^$]+)", text)
            rank = clean(role[1]) if role else None
            profile = link(final, anchor["href"])
            if profile == final or not allowed(profile):
                profile = ""
            entries.setdefault(norm(name), []).append((name, email[0].lower() if email else "", rank, profile))
        if not entries:
            raise ValueError("学院官网未识别到教师名录")

        table = records["faculty"]
        stored_names, stored_emails = defaultdict(list), defaultdict(set)
        with self.ctx.db.engine.connect() as conn:
            for row in conn.execute(select(table.c.id, table.c.org_unit_id, table.c.unique_key,
                                           table.c.source_url, table.c["values"], table.c.locked_fields)).mappings():
                stored_names[norm(row["values"].get("姓名"))].append(row)
                email = clean(row["values"].get("联系邮箱")).casefold()
                if email:
                    stored_emails[email].add(row["id"])
        original = Original("page_html", listing, "学院教师名录.html", raw)
        recent = self.recent_profiles(profile for candidates in entries.values() for _, _, _, profile in candidates if profile)
        covered, unavailable = set(), 0
        reviewed = 0
        for key, candidates in entries.items():
            self.ctx.heartbeat()
            matches = stored_names.get(key, ())
            if len(candidates) != 1 or len(matches) > 1 or matches and matches[0]["org_unit_id"] != unit["id"]:
                covered.add(key)
                continue
            name, email, rank, profile = candidates[0]
            existing = matches[0] if matches else None
            if stored_emails.get(email, set()) - ({existing["id"]} if existing else set()):
                covered.add(key)
                continue
            if not existing and not (email or profile):
                continue
            values = {"姓名": name, "所属学院/系": unit["name"], "联系邮箱": email or None, "职称": rank}
            previous = existing["values"] if existing else {}
            locks = existing["locked_fields"] if existing else ()
            need_detail = profile and profile_key(profile) not in recent and any(
                not previous.get(field) and field not in locks for field in ("研究方向详述", "代表性成果"))
            if existing and not need_detail and not any(
                    values[field] and not previous.get(field) and field not in locks for field in ("联系邮箱", "职称")):
                covered.add(key)
                self.ctx.count("skipped")
                continue
            if batch.limit is not None and batch.attempted >= batch.limit:
                batch.truncated = True
                break
            batch.attempted += 1
            originals, checked, detail_source = (original,), (), None
            verified_url = ""
            if need_detail:
                try:
                    detail, target = self.fetch_campus_page(profile, allowed=allowed)
                    parsed = self.supplement_values(unit, {"title": name}, detail, site)
                    if parsed and target != final:
                        verified_url = target
                        values = {**parsed, **{field: value for field, value in values.items() if value}}
                        originals += (Original("page_html", target, f"{name}.html", detail),)
                        checked = tuple(dict.fromkeys(map(profile_key, (profile, target))))
                        if values.get("研究方向详述"):
                            detail_source = (target, values["研究方向详述"])
                except (FetchError, ValueError):
                    unavailable += 1
            if not existing and not (email or verified_url):
                continue
            source = (existing["source_url"] if existing else "") or verified_url or listing
            identity = existing["unique_key"] if existing else (
                profile_key(verified_url) if verified_url else f"{listing}#teacher-{digest(email)}")
            self.ctx.emit(Entry("faculty", identity, values, source, org_id=unit["id"], attachments=originals,
                                faculty_supplement=True, faculty_roster=True, allow_new_faculty=True,
                                checked_profile_keys=checked, faculty_research_source=detail_source))
            covered.add(key)
            reviewed += 1
        self.ctx.log("info", f'{unit["name"]} 学院官网名录 {len(entries)} 人，本轮核对 {reviewed} 人'
                     f'，主页不可用 {unavailable} 人', listing)
        return covered | {norm(alias) for alias, name in site.get("roster_names", {}).items() if norm(name) in covered}

    def collect_supplements(self, rows, *, replay=False):
        configured = self.config.get("supplement_sources", {})
        only = self.options.get("unit_ids") or []
        allowed = set().union(*(descendants(rows, root, respect_enabled=True) for root in only)) if only else None
        for unit in rows:
            if not unit["enabled"] or unit["name"] not in configured or allowed is not None and unit["id"] not in allowed:
                continue
            site = configured[unit["name"]]
            if roster := site.get("active_roster"):
                try:
                    if replay:
                        self.replay_supplement(unit, roster)
                    else:
                        self.collect_supplement(unit, roster)
                except (FetchError, ValueError) as exc:
                    self.ctx.failure(f'{unit["name"]} 在职名录：{exc}', roster["url"])
            try:
                if site.get("table_rows"):
                    pages = (self.supplement_html([site["url"]]) if replay else
                             [(site["url"], self.fetch_campus_page(site["url"])[0])])
                    for url, raw in pages:
                        if url == site["url"]:
                            self.supplement_table(unit, site, raw)
                            break
                elif replay:
                    self.replay_supplement(unit, site)
                else:
                    self.collect_supplement(unit, site)
            except Cancelled:
                raise
            except (FetchError, ValueError) as exc:
                self.ctx.failure(f'{unit["name"]} 二级官网：{exc}', site["url"])

    def supplement_table(self, unit, site, raw):
        missing = self.supplement_candidates(unit["id"])
        rows = BeautifulSoup(raw, "lxml").select(site["table_rows"])
        if not rows:
            raise ValueError("未命中已验证的师资名录表格")
        cap = self.options.get("max_teachers_per_unit") or float("inf")
        candidates = defaultdict(list)
        seen = set()
        for row in rows:
            cells = [text_of(cell) for cell in row.find_all("td", recursive=False)]
            if len(cells) != len(site["table_fields"]):
                continue
            fields = {field: value for field, value in zip(site["table_fields"], cells) if field}
            name = self.supplement_name(fields["姓名"])
            key = norm(name)
            if key in missing:
                candidates[key].append((name, fields))
        for key, options in candidates.items():
            if len(options) != 1:
                continue
            if len(seen) >= cap:
                self.ctx.partial = True
                break
            seen.add(key)
            name, fields = options[0]
            title, email = RANK.search(fields["职称"]), EMAIL.search(fields["联系邮箱"])
            research = classify_sections(fields["研究方向详述"].strip("—-"), "").research
            values = {"姓名": name, "所属学院/系": unit["name"], "职称": title.group() if title else None,
                      "研究方向详述": research, "联系邮箱": email.group() if email else None}
            if any(values.get(field) for field in FACULTY_DETAIL_FIELDS):
                url = site["url"]
                original = Original("page_html", url, "在职教师名录.html", raw)
                self.ctx.emit(Entry("faculty", profile_key(url), values, url, org_id=unit["id"],
                                    attachments=(original,), faculty_supplement=True,
                                    faculty_research_source=(url, research) if research else None))
        self.ctx.log("info", f'{unit["name"]} 二级表格匹配 {len(seen)} 人', site["url"])

    def supplement_candidates(self, unit_id):
        table = records["faculty"]
        with self.ctx.db.engine.connect() as conn:
            matches = defaultdict(list)
            for values, locks in conn.execute(select(table.c["values"], table.c.locked_fields).where(
                    table.c.org_unit_id == unit_id)):
                matches[norm(values.get("姓名"))].append((values, locks))
        return {key for key, rows in matches.items() if len(rows) == 1
                and any(not rows[0][0].get(field) and field not in rows[0][1] for field in FACULTY_DETAIL_FIELDS)}

    @staticmethod
    def supplement_name(title):
        value = re.sub(r"[（(][^（）()]{0,22}(?:教授|讲师|研究员|博导|硕导)[^（）()]{0,22}[）)]$", "", clean(title))
        return person_name(re.sub(r"\s*(?:" + RANK.pattern + r")\s*$", "", value)).strip("*＊ ")

    @staticmethod
    def supplement_profile_allowed(url, listing, site):
        if not url or not is_campus_url(url):
            return False
        host = urlsplit(url).hostname
        allowed = {urlsplit(listing).hostname, *site.get("profile_hosts", [])}
        return (host != "sso.ecnu.edu.cn" and (site.get("subjects") or host != "faculty.ecnu.edu.cn") and
                host.removeprefix("www.") in {value.removeprefix("www.") for value in allowed if value})

    def collect_supplement(self, unit, site):
        missing = self.supplement_candidates(unit["id"])
        unavailable = self.unavailable[unit["id"]]
        subjects = set(site.get("subjects", ()))
        if not subjects and not missing and not unavailable:
            self.ctx.log("info", f'{unit["name"]} 没有可唯一匹配的待补教师', site["url"])
            return
        initial_urls = [site["url"], *site.get("urls", [])]
        seen_pages, evidence = set(), []
        limit = self.options.get("max_teachers_per_unit") or float("inf")
        matched = defaultdict(dict)
        for initial in initial_urls:
            for listing, candidates in self.department_pages(initial, site, seen_pages):
                for candidate in candidates:
                    name = self.supplement_name(candidate["title"])
                    key = norm(name)
                    url = link(listing, candidate["cnUrl"])
                    if (not key or (not subjects and key not in missing and len(unavailable.get(key, ())) != 1) or
                            not self.supplement_profile_allowed(url, listing, site)):
                        continue
                    matched[key][url] = (name, listing, candidate.get("subject"), candidate.get("career"))
        recent = self.recent_profiles(url for candidates in matched.values() for url in candidates)
        attempts = 0
        for key, candidates in matched.items():
            if len(candidates) != 1:
                continue
            (url, (name, listing, subject, career)), = candidates.items()
            if profile_key(url) in recent:
                continue
            if attempts >= limit:
                self.ctx.partial = True
                break
            attempts += 1
            try:
                if subjects:
                    raw, final = self.fetch_campus_page(url, allowed=lambda target: self.supplement_profile_allowed(target, listing, site))
                else:
                    raw, final = self.fetch_campus_page(url)
                if not self.supplement_profile_allowed(final, listing, site):
                    continue
                possible = unavailable.get(key, set())
                item = {"title": name, "url": final, "campus": next(iter(possible)) if len(possible) == 1 else ""}
                if subjects:
                    item.update(subject=subject if subject in subjects else "", rank=clean(career))
                if self.emit_supplement(unit, item, raw, site, requested_url=url):
                    evidence.append(item)
                elif subjects and final != url:
                    self.ctx.count("skipped")
                    self.ctx.log("warning", f'{unit["name"]} 跳转后的主页未能核实教师姓名：{final}', url)
            except Cancelled:
                raise
            except (FetchError, ValueError) as exc:
                if subjects and (getattr(exc, "status", None) in {404, 410} or isinstance(exc, ValueError)):
                    self.ctx.count("skipped")
                    self.ctx.log("warning", f'{unit["name"]} 跳过不可用教师主页：{exc}', url)
                else:
                    self.ctx.failure(f'{unit["name"]} 二级教师详情：{exc}', url)
        if evidence:
            self.snapshot(site["url"], digest(["faculty-supplement", unit["name"]]),
                          json.dumps(evidence, ensure_ascii=False).encode(), self.SUPPLEMENT_CACHE, 200)
        self.ctx.log("info", f'{unit["name"]} 二级教师详情有效样本 {len(evidence)} 人', site["url"])

    def replay_supplement(self, unit, site):
        entries = {}
        for url, raw in self.cached(self.SUPPLEMENT_CACHE):
            if url == site["url"]:
                entries.update((item["url"], item) for item in json.loads(raw))
        for url, raw in self.supplement_html(entries):
            self.emit_supplement(unit, entries[url], raw, site)

    def supplement_html(self, urls):
        if not urls:
            return
        query = (select(snapshots.c.url, snapshots.c.content_gzip).where(
            snapshots.c.source_id == self.ctx.source_id, snapshots.c.http_status == 200,
            snapshots.c.content_type.startswith("text/html"), snapshots.c.url.in_(urls))
            .order_by(snapshots.c.last_seen_at.desc(), snapshots.c.id.desc()))
        seen = set()
        with self.ctx.db.engine.connect() as conn:
            for url, raw in conn.execute(query):
                if url not in seen:
                    seen.add(url)
                    yield url, gzip.decompress(raw)

    def emit_supplement(self, unit, item, raw, site, *, requested_url=None):
        values = self.supplement_values(unit, item, raw, site)
        if values is None:
            return False
        name = item["title"]
        campus, url = item["campus"], item["url"]
        original = Original("page_html", url, f"{name}.html", raw)
        checked = tuple(dict.fromkeys(map(profile_key, (requested_url, url)))) if requested_url else ()
        roster = bool(site.get("subjects"))
        self.ctx.emit(Entry("faculty", profile_key(campus or url), values, campus or url, org_id=unit["id"],
                            aliases=(profile_key(url),), attachments=(original,), faculty_supplement=True,
                            allow_new_faculty=bool(campus) or roster, checked_profile_keys=checked, faculty_roster=roster,
                            faculty_research_source=(url, values["研究方向详述"]) if values.get("研究方向详述") else None))
        return True

    def supplement_values(self, unit, item, raw, site):
        page = copy(BeautifulSoup(raw, "lxml"))
        name = item["title"]
        roster = bool(site.get("subjects"))
        if roster and not any(norm(self.supplement_name(text_of(node))) == norm(name) for node in
                             page.select(self.selectors["name"] + ", .arti_title, .news_title, title")):
            return None
        for node in page.select(PAGE_CHROME):
            if node.parent is not None:
                node.decompose()
        heading = preferred(page, site.get("name", ".arti_title, .teacher-name, .news_title, h1, .tec_name"))
        body = preferred(page, site.get("profile", self.selectors["profile"]))
        if body is None:
            if site.get("profile"):
                return None
            body = page
        if not roster and norm(name) not in norm(text_of(heading) + " " + text_of(body)[:500]):
            return None
        role = text_of(preferred(page, site["title"])) if site.get("title") else text_of(
            preferred(body, self.selectors["title"]))
        rank = supplement_rank(body, name, role)
        if roster and not rank and SUPPLEMENT_RANK.fullmatch(item.get("rank", "")):
            rank = item["rank"]
        if not rank and site.get("named_title"):
            pattern = re.compile(r"我院\s*" + re.escape(name) + r"\s*(" + SUPPLEMENT_RANK.pattern + r")")
            mentions = {m[1] for node in page.select(site["named_title"]) if (m := pattern.search(text_of(node)))}
            rank = next(iter(mentions)) if len(mentions) == 1 else None
        values = self.profile_values(body, {"title": name}, unit["name"], department=True,
                                     supplement=True, rank_override=rank)
        values["姓名"] = self.supplement_name(values["姓名"])
        if roster and item.get("subject") in site["subjects"]:
            values["备注"] = append_notes(values.get("备注"), f'学部学科：{item["subject"]}')
        if norm(values["姓名"]) == norm(name) and (any(values.get(field) for field in FACULTY_DETAIL_FIELDS) or
                                                roster and values.get("备注")):
            return values

    def replay(self):
        table = records["faculty"]
        college_rosters = {site["url"] for site in self.config.get("department_sources", {}).values()
                           if site.get("roster_cards")}
        profiles = {}
        with self.ctx.db.engine.connect() as conn:
            for row in conn.execute(select(table).where(table.c.source_id == self.ctx.source_id)).mappings():
                url = row["source_url"] or row["unique_key"]
                if url in college_rosters:
                    continue
                profiles[url] = row
                profiles.setdefault(profile_key(url), row)
        api_ranks = {self.config["faculty_query"]: ("career", ())}
        for site in self.config.get("department_sources", {}).values():
            api = site.get("api", {})
            if api.get("rank_field"):
                api_ranks[api["url"]] = (api["rank_field"], site.get("https_hosts", ()))
        careers, pages = {}, {}
        for url, request_url, raw in self.cached("", with_request_url=True):
            if url in college_rosters or request_url in college_rosters:
                continue
            directory = api_ranks.get(url) or api_ranks.get(request_url)
            if directory:
                rank_field, https_hosts = directory
                try:
                    items = json.loads(raw).get("data") or []
                except (ValueError, AttributeError):
                    continue
                for item in items:
                    career = clean(item.get(rank_field))
                    target = link(url, item.get("cnUrl") or item.get("url"))
                    if career and RANK.search(career) and target:
                        if target.startswith("http://") and urlsplit(target).hostname in https_hosts:
                            target = target.replace("http://", "https://", 1)
                        careers.setdefault(profile_key(target), career)
            elif urlsplit(url).hostname != "sso.ecnu.edu.cn":
                row = profiles.get(url) or profiles.get(request_url) or profiles.get(profile_key(url))
                if row:
                    pages.setdefault(row["id"], (row, raw))
        parsed = 0
        for row, raw in pages.values():
            self.ctx.heartbeat()
            url = row["source_url"] or row["unique_key"]
            old = row["values"]
            try:
                values = self.profile_values(BeautifulSoup(raw, "lxml"), {
                    "title": old.get("姓名"), "career": careers.get(profile_key(url))}, old.get("所属学院/系"))
                for field in values:
                    if not values[field] and old.get(field):
                        values[field] = old[field]
                self.emit_profile(values, url, row["org_unit_id"], raw, match_alias=False)
                parsed += 1
            except Cancelled:
                raise
            except Exception as exc:
                self.ctx.failure(f"教师快照解析失败：{exc}", url)
        self.ctx.log("info", f"本地教师快照重解析 · {parsed} 人")

    def collect_unit(self, unit):
        directory_url = unit["faculty_url"]
        if not is_campus_url(directory_url):
            raise ValueError("教师目录须使用华东师范大学校内公开 HTTP 或 HTTPS 地址")
        target = urlsplit(directory_url)
        directory_id = (parse_qs(target.query).get("wp_tw_orgId", [""])[0]
                        if target.hostname == "faculty.ecnu.edu.cn" else "")
        cap = self.options.get("max_teachers_per_unit") or None
        department = self.config.get("department_sources", {}).get(unit["name"])
        if department and department.get("roster_cards") and (
                directory_url == department["url"] or directory_id == department["campus_org_id"]):
            batch = ProfileBatch(cap)
            campus_id = department["campus_org_id"]
            campus_url = directory_url if directory_id else f'{self.config["faculty_unit"]}?{urlencode({"wp_tw_orgId": campus_id})}'
            try:
                covered = self.collect_college_roster(unit, department, batch)
            except (FetchError, ValueError) as exc:
                self.ctx.log("warning", f'{unit["name"]} 学院官网名录不可用，改查学校目录：{exc}', department["url"])
                covered = set()
            else:
                if batch.truncated or self.ctx.mode != "full":
                    return batch
                self.ctx.log("info", f'{unit["name"]} 补查学校师资目录', campus_url)
            return self.collect_faculty_directory(unit, campus_url, campus_id, batch, covered=covered)
        self.ctx.log("info", f'读取 {unit["name"]} 师资目录', directory_url)
        if department and directory_url == department["url"]:
            return self.collect_department(unit, department, cap)
        batch = ProfileBatch(cap)
        if not directory_id:
            if target.hostname != "faculty.ecnu.edu.cn":
                return self.collect_campus_directory(unit, directory_url, batch)
            soup = self.html(directory_url)
            urls = dict.fromkeys(link(directory_url, a.get("href"), "faculty.ecnu.edu.cn")
                                 for a in soup.select(self.selectors["teacher_link"]))
            return self.profiles(unit, [{"cnUrl": url} for url in filter(None, urls)], batch=batch)
        return self.collect_faculty_directory(unit, directory_url, directory_id, batch)

    def collect_faculty_directory(self, unit, directory_url, directory_id, batch, *, covered=()):
        size = 52
        for page in range(1, 501):
            conditions = [{"field": field, "value": value, "judge": judge} for field, value, judge in
                          (("language", 1, "="), ("ownDepartment", directory_id, "="),
                           ("title", "", "like"), ("published", 1, "="))]
            params = {
                "siteId": directory_id, "pageIndex": page, "rows": size, "conditions": json.dumps(conditions),
                "orders": "", "articleType": 1, "level": 1, "deptTecOrder": "1_1",
                "pageEvent": "dataSearchByPageIndex",
                "returnInfos": return_fields("title career visitCount headerPic cnUrl department publishStatus"),
            }
            page_label = f'{unit["name"]} 师资目录第 {page} 页'
            for attempt in range(3):
                payload = self.directory_api(params, directory_url)
                items = payload["data"]
                if not self.teacher_directory_has_shells_only(items):
                    candidates = [row for row in items if norm(row.get("title")) not in covered] if covered else items
                    self.profiles(unit, candidates, batch=batch)
                    break
                if attempt == 0:
                    self.ctx.log("warning", f"{page_label}返回空壳条目（共 {len(items)} 条），将重试当前页", directory_url)
                if attempt < 2:
                    self.ctx.wait(attempt + 1)
                    self.ctx.heartbeat()
            else:
                self.ctx.failure(f"{page_label}多次返回缺少主页地址和姓名的空壳条目（共 {len(items)} 条），已跳过该页",
                                 directory_url)
                batch.directory_page_failed = True
            total = payload.get("total")
            last_page = page * size >= int(total) if total not in (None, "") else len(items) < size
            if batch.truncated or not items or last_page:
                return batch
        raise ValueError("师资目录超过分页保护上限")

    def fetch_campus_page(self, url, *, allowed=is_campus_url):
        visited = set()
        while allowed(url) and url not in visited and len(visited) < 5:
            visited.add(url)
            try:
                return self.fetch(url, follow_redirects=False), url
            except FetchError as exc:
                if exc.status not in {301, 302, 303, 307, 308} or not getattr(self, "response_location", None):
                    raise
                target = link(url, self.response_location)
                if not allowed(target):
                    break
                if urlsplit(url).scheme == "https" and urlsplit(target).scheme != "https":
                    raise ValueError("校内页面跳转降级为非 HTTPS")
                url = target
        raise ValueError("校内页面跳转离开校内域名或超过保护上限")

    def collect_campus_directory(self, unit, url, batch):
        raw, directory_url = self.fetch_campus_page(url)
        soup = BeautifulSoup(raw, "lxml")
        items = {}
        for anchor in soup.select(self.selectors["teacher_link"] + ', .wp_articlecontent a[href*="/page.htm"]'):
            target = link(directory_url, anchor.get("href"))
            if not target or target == directory_url or not is_campus_url(target):
                continue
            if urlsplit(target).path.endswith("/list.htm") and not anchor.find_parent(class_="wp_articlecontent"):
                continue
            items.setdefault(profile_key(target), {"cnUrl": target, "title": text_of(anchor)})
        if not items:
            raise ValueError("未在自定义院系目录匹配到教师主页，请核对目录内容或配置链接选择器")
        return self.profiles(unit, items.values(), department=True, batch=batch, campus_only=True)

    def collect_department(self, unit, config, cap):
        seen_pages, seen_profiles = set(), set()
        batch = ProfileBatch(cap)
        for initial in dict.fromkeys((config["url"], *config.get("urls", []))):
            for source, candidates in self.department_pages(initial, config, seen_pages):
                host = urlsplit(source).hostname
                rows = []
                for item in candidates:
                    target = link(source, item["cnUrl"])
                    if urlsplit(target).hostname not in {host, "faculty.ecnu.edu.cn", *config.get("profile_hosts", [])}:
                        continue
                    if target.startswith("http://") and urlsplit(target).hostname in config.get("https_hosts", []):
                        target = target.replace("http://", "https://", 1)
                    identity = profile_key(target)
                    if identity not in seen_profiles:
                        rows.append(item | {"cnUrl": target})
                        seen_profiles.add(identity)
                self.profiles(unit, rows, department=True, batch=batch)
                if batch.truncated:
                    return batch
        if not seen_profiles:
            raise ValueError("未在院系官网名录匹配到教师主页")
        return batch

    def department_pages(self, initial, config, seen_pages):
        if initial in seen_pages:
            return
        first_page = None
        if config.get("api"):
            api = config["api"]
            raw = self.fetch(initial)
            first_page = BeautifulSoup(raw, "lxml")
            if first_page.select_one(api["marker"]):
                yield from self.department_api_pages(initial, api, raw)
                return
        url = initial
        host = urlsplit(initial).hostname
        https_redirect_host = config.get("pagination_https_redirect_host")
        chain = set()
        while url and url not in chain and len(chain) < 50:
            if url in seen_pages:
                return
            chain.add(url)
            seen_pages.add(url)
            if url == initial:
                page = first_page if first_page is not None else self.html(url)
            elif https_redirect_host and host == https_redirect_host:
                try:
                    page = BeautifulSoup(self.fetch(url, https_redirect_host=host), "lxml")
                except FetchError as exc:
                    page_label = public_url(url)
                    if self.upgraded_redirect_url:
                        page_label += f" → {self.upgraded_redirect_url}"
                    raise FetchError(f"分页 {page_label}：{exc}", exc.status) from exc
            else:
                page = self.html(url)
            rows = []
            for anchor in page.select(config["links"]):
                name = anchor.select_one(config["link_name"]) if config.get("link_name") else anchor
                photo = anchor.select_one("img[alt]")
                rows.append({"cnUrl": anchor.get("href"), "title": text_of(name) or clean(anchor.get("title"))
                             or (clean(photo.get("alt")) if photo else "")})
            yield url, rows
            following = page.select_one(config["next_page"]) if config.get("next_page") else None
            url = link(url, following.get("href"), host) if following else ""
        if url:
            raise ValueError("院系网站名录分页循环或超过页数上限")

    def department_api_pages(self, initial, api, raw):
        match = re.search(rb"columnId=(\d+)", raw)
        if not match:
            raise ValueError("名录 DOM 没有公开栏目编号")
        size = 50
        orders = api.get("orders") or [{"field": api["order"], "type": api.get("direction", "desc")}]
        subject = api.get("subject_field")
        for number in range(1, 51):
            payload = json.loads(self.fetch(api["url"], data={
                "siteId": api["site_id"], "columnId": match[1].decode(),
                "pageIndex": number, "rows": size,
                "orders": json.dumps(orders),
                "conditions": json.dumps([{"field": "scope", "value": api.get("scope", 1), "judge": "="}]),
                "returnInfos": return_fields("title f3 publishTime" + (f" {subject}" if subject else "")),
            }, headers={"Referer": initial, "X-Requested-With": "XMLHttpRequest"}))
            items = payload.get("data")
            if not isinstance(items, list):
                raise ValueError("名录接口未返回教师列表")
            yield initial, [{"cnUrl": item.get("url"), "title": item.get("title"),
                             "career": item.get(api.get("rank_field")), "subject": item.get(subject)} for item in items]
            if not items or number * size >= int(payload.get("total") or 0):
                return
        raise ValueError("院系网站名录超过接口分页上限")

    def canonical_unit(self, unit, url):
        faculty = records["faculty"]
        with self.ctx.db.engine.connect() as conn:
            prior = conn.execute(select(org.c.id, org.c.parent_id, org.c.name, org.c.faculty_url)
                .join(faculty, faculty.c.org_unit_id == org.c.id).where(
                    faculty.c.unique_key == profile_key(url), org.c.archived.is_(False))).mappings().one_or_none()
        if not prior or prior["id"] == unit["id"]:
            return unit
        hints = self.config.get("directory_hints", {})
        sites = self.config.get("department_sources", {})
        if prior["parent_id"] == unit["id"] or (prior["name"] in sites and hints.get(prior["name"]) == unit["name"]):
            return prior
        return unit

    def affiliation_candidates(self, unit):
        scope = self.config.get("parents", {}).get(unit["name"], {})
        hints = self.config.get("directory_hints", {})
        children, hinted, aliases = {}, {}, {}
        for child in units(self.ctx.db):
            if not child["enabled"] or child["type"] not in {"学院", "系"}:
                continue
            name = child["name"]
            if unit.get("type") == "学部" and child["parent_id"] == unit["id"]:
                children[child["id"]] = child
            elif hints.get(name) == unit["name"]:
                hinted[child["id"]] = child
            else:
                continue
            aliases[child["id"]] = {norm(label) for label in (name, *scope.get(name, ()),
                *self.config.get("faculty_aliases", {}).get(name, ()), *self.config.get("affiliation_aliases", {}).get(name, ()))}
        return children, hinted, aliases

    def recent_profiles(self, urls):
        days = self.options.get("skip_recent_days", 0)
        if not days or self.ctx.mode != "incremental":
            return set()
        keys = {profile_key(url) for url in urls if url}
        if not keys:
            return set()
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="microseconds")
        with self.ctx.db.engine.connect() as conn:
            query = select(faculty_profile_checks.c.profile_key).where(
                faculty_profile_checks.c.profile_key.in_(keys), faculty_profile_checks.c.checked_at > cutoff)
            if getattr(self.ctx, "keyword_model", None):
                query = query.where(~select(faculty_keyword_states.c.faculty_id).where(
                    faculty_keyword_states.c.faculty_id == faculty_profile_checks.c.faculty_id,
                    faculty_keyword_states.c.pending.is_(True)).exists())
            return set(conn.scalars(query))

    def profiles(self, unit, items, *, department=False, batch=None, campus_only=False):
        if batch is None:
            batch = ProfileBatch()
        targets = [(row, link(self.config["faculty_unit"], row.get("cnUrl"),
                             None if department else "faculty.ecnu.edu.cn")) for row in items]
        recent = self.recent_profiles(url for _, url in targets)
        children, hinted, aliases = self.affiliation_candidates(unit) if not department else ({}, {}, {})
        for row, url in targets:
            if not url:
                self.ctx.failure("师资目录条目缺少教师主页地址")
                continue
            if profile_key(url) in recent:
                self.ctx.count("skipped")
                continue
            if batch.limit is not None and batch.attempted >= batch.limit:
                batch.truncated = True
                break
            batch.attempted += 1
            try:
                requested_url = url
                if campus_only:
                    raw, response_url = self.fetch_campus_page(url)
                else:
                    raw = self.fetch(url)
                    response_url = getattr(self, "response_url", url)
                target = unit if department else self.canonical_unit(unit, url)
                if urlsplit(response_url).hostname == "sso.ecnu.edu.cn":
                    if not department:
                        self.failed_campus_profile(unit, row, url)
                    name = person_name(row.get("title"))
                    rank = RANK.search(clean(row.get("career")))
                    self.ctx.log("info", "公开名录可见，教师详情需要登录", url)
                    self.emit_profile({"姓名": name, "职称": rank.group() if rank else None,
                                       "所属学院/系": target["name"]}, url, target["id"], None,
                                      hinted=hinted if target["id"] == unit["id"] else {})
                    continue
                soup = BeautifulSoup(raw, "lxml")
                verified = aliases and any(norm(person_name(text_of(node))) == norm(person_name(row.get("title")))
                                           for node in soup.select(self.selectors["name"]))
                declared = profile_affiliations(soup, unit["name"], aliases) if verified else set()
                if target["id"] == unit["id"] and len(declared) == 1:
                    target = children.get(next(iter(declared)), target)
                if campus_only:
                    url = response_url
                if department and urlsplit(url).path == "/_redirect":
                    if urlsplit(response_url).hostname not in {urlsplit(url).hostname, "faculty.ecnu.edu.cn"}:
                        raise ValueError("院系名录跳转到未配置的教师主页域名")
                    url = response_url
                values = self.profile_values(soup, row, target["name"], department=department)
                # The roster supplies a fallback name. It alone does not verify the detail page.
                name = norm(values.get("姓名"))
                checked = ()
                if name and name in norm(text_of(soup)):
                    checked = tuple(dict.fromkeys(map(profile_key, (requested_url, response_url))))
                self.emit_profile(values, url, target["id"], raw, checked_profile_keys=checked,
                                  hinted=hinted if target["id"] == unit["id"] else {}, declared=declared)
            except Cancelled:
                raise
            except Exception as exc:
                if not department:
                    self.failed_campus_profile(unit, row, url)
                batch.failed += 1
                self.ctx.failure(f"教师主页解析失败：{exc}", url)
        return batch

    def failed_campus_profile(self, unit, row, url):
        if hasattr(self, "unavailable") and urlsplit(url).hostname == "faculty.ecnu.edu.cn":
            name = norm(self.supplement_name(row.get("title")))
            if name:
                self.unavailable[unit["id"]][name].add(url)

    def emit_profile(self, values, url, unit_id, raw, *, match_alias=True, checked_profile_keys=(), hinted=None, declared=()):
        key, primary_url = profile_key(url), url
        detail = values.get("研究方向详述")
        if match_alias and unit_id:
            table = records["faculty"]
            with self.ctx.db.engine.connect() as conn:
                known = conn.execute(select(table).where(table.c.unique_key == key)).mappings().one_or_none()
                if known and "@org_unit_id" in known["locked_fields"]:
                    unit_id = known["org_unit_id"]
                    values["所属学院/系"] = known["values"].get("所属学院/系")
                if not known and (raw or hinted) and not conn.scalar(select(tombstones.c.key).where(
                        tombstones.c.kind == "faculty", tombstones.c.key == key)):
                    peers = conn.execute(select(table).where(table.c.org_unit_id.in_((unit_id, *(hinted or {}))),
                        table.c.source_id == self.ctx.source_id, table.c["values"]["姓名"].as_string() == values["姓名"])).mappings().all()
                    candidates = [row for row in peers if row["org_unit_id"] == unit_id and same_profile(row["values"], values)]
                    if not candidates and hinted:
                        shell = not any(values.get(field) for field in FACULTY_DETAIL_FIELDS)
                        email = clean(values.get("联系邮箱")).casefold()
                        candidates = [row for row in peers if row["org_unit_id"] in hinted and (
                            email and email == clean(row["values"].get("联系邮箱")).casefold() or
                            shell and not declared or set(declared) == {row["org_unit_id"]})]
                    if len(candidates) == 1:
                        existing = candidates[0]
                        unit_id = existing["org_unit_id"]
                        key, primary_url = existing["unique_key"], existing["source_url"] or primary_url
                        values = {**values, **{field: value for field, value in existing["values"].items()
                                              if value and field != "研究方向关键词"}}
                        if unit_id in (hinted or {}):
                            values["所属学院/系"] = existing["values"].get("所属学院/系") or hinted[unit_id]["name"]
        original = Original("page_html", url, f'{values["姓名"]}.html', raw, fetchable=raw is not None)
        self.ctx.emit(Entry("faculty", key, values, primary_url, org_id=unit_id, attachments=(original,),
                            checked_profile_keys=checked_profile_keys,
                            faculty_research_source=(url, detail) if raw and detail else None))

    def profile_values(self, soup, row, unit_name, department=False, *, supplement=False, rank_override=None):
        body = soup if supplement else preferred(soup, self.selectors["profile"]) or soup
        name = clean(row.get("title")) or text_of(preferred(soup, self.selectors["name"]))
        rank = clean(row.get("career"))
        node_rank = text_of(preferred(soup, self.selectors["title"]))
        match = RANK.search(rank) or RANK.search(node_rank)
        if department and not supplement:
            title = text_of(preferred(soup, ".arti_title, .teacher-name, .news_title"))
            if title and re.fullmatch(r"[\u3400-\u9fffA-Za-z·\s（）()]{2,28}", title):
                name = title
            match = match or RANK.search(name)
        name = person_name(name)
        if department:
            name = re.sub(r"\s*(?:文科资深|兼职)?(?:特聘教授|助理教授|副教授|教授|助理研究员|副研究员|研究员)\s*$", "", name)
            name = re.sub(r"\s+", "", name.strip("*＊ ")) if re.search(r"[\u3400-\u9fff]", name) else name
            if len(name) < 2:
                raise ValueError("名录未提供可核对的教师姓名")
        stated_role = rank or node_rank
        rank = rank_override if supplement else match.group() if match else profile_rank(body, name)
        title_note = None if rank or not stated_role else f"主页职务：{stated_role}"
        email_node = body.select_one(self.selectors["email"])
        email = EMAIL.search(email_node.get("href", "")) if email_node else None
        if not email:
            contact_text = text_of(body)
            obfuscated = OBFUSCATED_EMAIL.search(contact_text)
            email = EMAIL.fullmatch("@".join(obfuscated.groups())) if obfuscated else EMAIL.search(contact_text)
        research, results = self.section_values(body)
        return {
            "姓名": name, "职称": rank, "所属学院/系": unit_name, "研究方向详述": research or None,
            "代表性成果": results or None, "联系邮箱": email.group() if email else None,
        } | ({"备注": title_note} if title_note else {})

    def section_values(self, body):
        research, results, hint = "", "", ""
        for node in body.select(self.selectors["research_head"]):
            label = text_of(node)
            is_research, is_results = bool(RESEARCH.search(label)), bool(RESULTS.search(label))
            if len(label) > 30 or not (is_research or is_results):
                continue
            blocks = []
            # Bilingual section headers contain a subtitle, not the field value.
            header = node.find_parent("header")
            anchor = header if header and header.parent.name == "section" else node
            for sibling in anchor.next_siblings:
                if not getattr(sibling, "name", None):
                    continue
                if sibling.name in {"h1", "h2", "h3", "h4", "h5", "h6"} or set(sibling.get("class", [])) & {"tit", "title", "col_title"}:
                    break
                children = "li, p, h3, h4" if anchor is not node else "li, p"
                blocks.extend(sibling.select(children) or [sibling])
            if not any(text_of(block) for block in blocks) and node.parent:
                adjacent = node.parent.find_next_sibling()
                if adjacent and len(text_of(adjacent)) > len(label):
                    blocks = adjacent.select("li, p") or [adjacent]
                    if is_research and not research:
                        for block in adjacent.select("h1, h2, h3, h4, h5, h6"):
                            match = re.fullmatch(r"(?:主要)?研究(?:方向|领域|兴趣)\s*(?:为|是|[:：])\s*(.+)", text_of(block))
                            if match:
                                hint = match[1].strip(" 。")
                                break
            parts = panel_text(blocks, research=is_research)
            if parts and is_research and not research:
                research = "\n".join(parts)
            if parts and is_results and not results:
                entries = [part for part in dict.fromkeys(parts)
                           if part in {"通讯地址及联系方式", "通信地址及联系方式"}
                           or not re.fullmatch(r"[\u3400-\u9fff]{2,12}[：:]?", part)]
                results = "\n".join(entries)
        research = research or hint
        if not research or not results:
            extra_research, extra_results = expanded_sections(body, want_research=not research, want_results=not results)
            research, results = research or extra_research, results or extra_results
        if not research:
            for item in body.select("p, li"):
                text = text_of(item)
                match = re.search(r"(?:主要)?(?:研究方向|研究领域|研究兴趣)\s*(?:[：:]|为)\s*([^。]+)", text)
                if match:
                    research = match.group(1)
                    break
        sections = classify_sections(research or hint, results, topic_hint=hint)
        return sections.research, sections.results
