"""Classify text inside faculty panels. Keep source wording, never infer achievements."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Sections:
    research: str
    results: str
    reasons: tuple[str, ...]


NUMBER = re.compile(r"^(?:[一二三四五六七八九十]+[、.．\s]|[（(][一二三四五六七八九十\d]+[）)]|\d{1,2}[、.．])\s*")
SEPARATOR = re.compile(r"[-=*—_·\s]{3,}")
BIO_ONLY = re.compile(
    r"(?:[\u3400-\u9fff·]{2,10}\s*[:：]\s*)?[男女]\s*[,，‚、]\s*"
    r"(?:(?:[\u3400-\u9fff]{0,5}博士|副?教授|研究员|博士生导师|硕士生导师|博导|硕导)[、,，‚。\s]*)+"
)
PANEL = {
    "research": r"(?:主要|目前)?(?:研究方向(?:包括)?|研究兴趣|研究领域|科研方向|研究经历)|科研工作简介|research (?:interests?|fields?|areas?)",
    "works": (r"(?:近期|主要|代表性|发表|出版|学术|科研)?(?:论文(?:、论著)?(?:、发明)?|论著|著作|成果|专著)|"
              r"(?:最近几年|近年来)(?:公开)?发表(?:的)?(?:部分|主要)?(?:研究成果|论文)(?:如下)?|"
              r"第一作者发表论文|(?:论文|教材)发表|(?:selected |recent )?publications?|achievements?"),
    "profile": (r"个人(?:简介|简历)|导师介绍|受?教育(?:背景|经历)|(?:教育(?:背景)?[和与及]|研究)?工作经历|"
                r"科研与学术经历|隶属单位|所属学会|业余写作爱好|学术兼职|社会兼职|实验室概况|实验室信息|education|employment|biography|professional affiliations?"),
    "recruit": (r"招生(?:信息|计划|期望|要求|和招聘信息)?|研究方向与报考匹配提示|博士后招聘(?:（长期有效）)?|团队合影|"
                r"候选人基本条件|应聘条件|申请材料|研究团队组成|(?:已?毕业)?(?:研究生|学生|生)去向|"
                r"在读研究生情况|希望招收的研究生|实验室学生毕业去向|期望学生|实验室在读研究生|open positions?|join us"),
    "teaching": r"主[讲授]课程|承担的主要课程|主讲过的本科生课程|开授课程|teaching",
    "contact": r"通[讯信]地址(?:及联系方式)?|联系方式|联系电话|办公地址|联系邮箱|contact information",
    "achievement": r"指导学生获奖情况|演出情况|荣誉奖励|主要课题|主持课题|承担项目|主持科研项目|科研项目|奖励情况|获奖情况",
}
HEADINGS = {kind: re.compile(pattern, re.I) for kind, pattern in PANEL.items()}
RECRUIT = re.compile(
    r"^(?:欢迎.{0,40}(?:加入我们|加入课题组|加入本|报考|合作、讨论)|(?:本?课题组|现拟)?(?:诚招|招收)(?:博士|硕士|研究生)|"
    r"请将个人简历|.{0,35}(?:学院|大学)招收博士研究生|.{0,40}(?:招博士研究生、博士后|课题组招聘))"
)
BIO_START = re.compile(
    r"^(?:[\u3400-\u9fff·]{2,8}\s*[,，‚：:]\s*[男女](?:[,，‚。]|$)|"
    r"[\u3400-\u9fff]{2,6}(?:博士[,，‚]\s*.{0,30}教授|教授现为)|"
    r"(?:19|20)\d{2}\s*年?\s*本科毕业于|现任.{0,40}教授.{0,15}主任)"
)
WORK_FACT = re.compile(r"发表|出版|主编教材|获.{0,22}奖|研究发现|专利|(?:主持|承担|申请).{0,50}(?:基金|项目|课题)|"
                       r"在研|结题|临床案例|成功申报|研究表明|编著|译著|证明了|首次发现|研制|开发了|提出了|实现了")
REFERENCE = re.compile(r"^(?:\[\s*\d+\s*\]|[（(]\d{1,3}[）)]|\d{1,3}\s*[.．、）)])\s*(?!\s*[12]\d{3}年).{3,}(?:19\d\d|20\d\d|《|出版社|doi:)", re.I)
HISTORY = re.compile(r"^(?:主要)?研究经历\s*[:：]\s*(.+)")
EXPLICIT_TOPIC = re.compile(r"(?:(?:主要)?研究(?:方向|领域|兴趣)(?:为|是|[:：])|(?:目前|现)?主要从事)[：:\s]*([^。！？\n]{3,200})")


def heading(text):
    parts = re.split(r"[：:]", text, maxsplit=1)
    head, value = parts[0], parts[-1] if len(parts) == 2 else ""
    if len(head) > 60:
        return "", text
    label = NUMBER.sub("", head.strip(" *")).strip(" *【】[]")
    label = re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", label)
    for kind, pattern in HEADINGS.items():
        if pattern.fullmatch(label):
            return kind, value.strip()
    return "", text


def citation(text):
    return bool(REFERENCE.match(text) or re.search(
        r"\bdoi\s*:|10\.\d{4,9}/|《[^》]{2,200}》.{0,60}(?:19|20)\d\d|"
        r"\b(?:journal|proceedings|vol\.|et al\.)\b.{0,160}(?:19|20)\d\d", text, re.I))


def bibliography_tail(lines):
    """Require multiple numbered references within the same publications panel."""
    start = None
    count = 0
    for i, line in enumerate(lines):
        if line.rstrip(":： ") in {"团队合影", "课题组成员", "联系方式", "Current Students"}:
            lines = lines[:i]
            break
        if (re.match(r"^(?:\[\d+\]|[（(]\d+[）)])", line) and REFERENCE.match(line)
                and (len(line) >= 65 or citation_identifier(line))):
            if start is None:
                start = i
            count += 1
    return lines[start:] if count >= 2 else []


def citation_identifier(line):
    return re.search(r"\bdoi\s*:|10\.\d{4,9}/|《[^》]+》", line, re.I)


def _topics(research, reasons):
    topics, fallback = [], []
    topic_lines = research.splitlines()
    moved = []
    state = "research"
    for line in topic_lines:
        kind, value = heading(line)
        if state == "recruit" and re.match(r"^(?:研究方向\d|•\s*\S)", line):
            state = "research"
        if kind == "research":
            if state != "research":
                state = "research"
                if not value:
                    continue
                line = value
        elif kind == "works" and re.match(r"https?:|Google Scholar", value, re.I):
            if state == "research":
                topics.append(line)
            continue
        elif kind or RECRUIT.match(line):
            state = kind or "recruit"
            reasons.add(state)
        if state == "research":
            topics.append(line)
        elif state == "profile" and (match := EXPLICIT_TOPIC.search(line)):
            fallback.append(match[1].strip())
        elif state in ("works", "achievement") and (kind != "works" or value) and not SEPARATOR.fullmatch(line):
            moved.append(line)
        elif state == "recruit" and (match := re.search(r"报考[，,]\s*(探索[^！!。]+)", line)):
            fallback.append(match[1])
    if reasons:
        topics = [line for line in topics if not SEPARATOR.fullmatch(line)]
    if topics and all(heading(x) == ("research", "") for x in topics):
        topics.clear()
    if not topics:
        topics.extend(fallback[:1])

    return topics, moved


def _results(results, topics, mixed, reasons):
    works = []
    state = "works"
    has_topics = bool(topics)
    lines = results.splitlines()
    for index, line in enumerate(lines):
        kind, value = heading(line)
        if mixed and re.match(r"^主要科研项目\s*[:：]", line):
            continue
        if re.match(r"^(?:博士后|[博硕]士研究生)\s*[:：]", line) and (
                state == "roster" or index + 1 < len(lines)
                and re.match(r"^[博硕]士研究生\s*[:：]", lines[index + 1])):
            state = "roster"
            reasons.add(state)
            continue
        if state == "roster":
            state = "works"
        if kind == "contact":
            reasons.add("contact")
            state = "contact"
            continue
        if state == "contact" and not kind:
            if re.search(r"地址|电话|邮箱|@|路\s*\d+\s*号", line) and not citation(line):
                continue
            state = "works"
        if kind in ("works", "achievement"):
            state = "works"
            if mixed and kind == "works" and value:
                line = value
        elif kind == "research":
            if HISTORY.match(line) and not mixed:
                works.append(line)
                continue
            if not topics and value:
                topics.append(value)
            if not value:
                state = "profile" if "研究经历" in line else "research"
            reasons.add("成果夹带方向")
            continue
        elif kind in ("profile", "teaching", "recruit"):
            state = kind
            reasons.add(kind)
            continue
        elif RECRUIT.match(line) and not WORK_FACT.search(line):
            reasons.add("recruit")
            continue
        elif index == 0 and BIO_START.match(line):
            state = "profile"
            reasons.add("profile")
        if state != "works":
            if (citation(line) and not BIO_START.match(line) and line.count("。") <= 1) or re.match(
                    r"^(?:出版著作|近年来在|数十篇主要学术论文|近年来，成功申报)", line):
                state = "works"
            elif state == "research" and not WORK_FACT.search(line):
                if not has_topics:
                    topics.append(line)
                continue
            else:
                for sentence in re.split(r"(?<=。)", line):
                    if WORK_FACT.search(sentence) or citation(sentence):
                        if re.match(r"^(?:19|20)\d{2}\s*年.{0,16}毕业", sentence):
                            fact = re.search(r"(?:主持|研究\s*[A-Z]|首次证明|开发了)", sentence)
                            if fact:
                                sentence = sentence[fact.start():]
                        works.append(sentence.strip())
                continue
        works.append(line)
    return works


def classify_sections(research, results, *, topic_hint=""):
    """Resolve the two fields together; never borrow a different teacher's page."""
    reasons = set()
    history = [m[1] for line in results.splitlines() if (m := HISTORY.match(line))]
    mixed = bool(history and any(heading(line)[0] == "works" for line in results.splitlines()))
    if mixed and (not research or BIO_ONLY.fullmatch(research)):
        research = "\n".join(history)
        reasons.add("研究经历归位")
    if HEADINGS["works"].fullmatch(research.strip(" ：:")):
        research = topic_hint
        reasons.add("成果标题误作方向")
    topics, moved = _topics(research, reasons)
    works = _results(results, topics, mixed, reasons)
    if results.casefold().strip(" :：") in {"academic achievement", "academic achievements", "publications"}:
        works = []
        reasons.add("成果仅含栏目标题")
    # The two panels often list the same paper with different venue formatting.
    normalized = re.sub(r"[\W_]+", "", results.casefold()) if moved else ""
    for line in moved:
        key = re.sub(r"[\W_]+", "", line.casefold())
        if key and line not in results and not (len(key) >= 60 and key[:60] in normalized):
            works.append(line)
    return Sections("\n".join(topics), "\n".join(works), tuple(sorted(reasons)))
