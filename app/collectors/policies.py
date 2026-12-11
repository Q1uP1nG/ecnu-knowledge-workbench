import gzip
import json
import re
import unicodedata
from calendar import monthrange
from dataclasses import replace
from datetime import date, datetime, timedelta
from html import escape
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from sqlalchemy import select

from ..attachments import Original, clean_filename, original_path
from ..db import attachments, digest, policy_keys, records, snapshots
from ..errors import Cancelled
from ..network import host_allowed
from ..policy_documents import document_lines, is_policy_document, reflow_pdf
from ..policy_identity import is_policy_navigation, own_document_number, policy_aliases
from ..policy_ocr import OCRNoText, OCRResult, recognize_image, recognize_pdf_page
from ..schema import OFFICIAL_REGISTRATION_CLOSED
from ..store import Entry, local_date
from . import startup_sh
from .base import FetchError, clean, link, text_of
from .js_browser import StartupReturnError
from .notices import NoticeCollector, notice_date

AMOUNT = re.compile(r"\d[\d,]*(?:\.\d+)?(?:\s*[-~—至]\s*\d+(?:\.\d+)?)?\s*(?:亿元|万元|元|万(?![家名人个项户所次件])|[%％]|个月)")
BENEFIT = re.compile(
    r"给予|可获|享受|扶持|资助|补助|补贴|奖励|奖金|贴息|免租|减免|报销|申领|"
    r"予以.{0,10}(?:支持|资助|补贴|奖励)|"
    r"支持(?:额|经费|标准|强度|资金)|(?:资金|财政|经费)支持|资金兑付|立项资金|"
    r"(?:每家企业|每个团队)每年使用额度"
)
FUND_THRESHOLD = re.compile(
    r"(?:营业收入|营收|注册资本|设备原值|仪器设备|研发费用|研发投入|占比).{0,15}(?:不低于|不少于|不超过)|"
    r"申报条件|认定条件|指标要求|应具备|应当具备|须具备|经费总额|资助项目总|拨款总|共同资助|首批拨款|"
    r"总奖金额|总奖金池|参赛作品总数|当年参评机构的|限期整改"
)
DEADLINE = re.compile(
    r"(?:申报|申请|报名|填报|申领|征集|参赛|受理).{0,35}(?:截止|截至|时间|日期|期限|起止|开放|前提交|前报送|止)|"
    r"(?:提交|报送)(?:申报|申请|报名)材料(?:的)?(?:时间|日期|期限)|"
    r"(?:于|在).{0,30}前.{0,10}(?:(?:提交|报送).{0,12}(?:申报|申请|报名)|完成.{0,8}(?:申报|申请|报名))|"
    r"评价系统.{0,35}开放"
)
APPLICATION_WINDOW_LABEL = re.compile(
    r"^(?:(?:线上|网上|在线|线下)?(?:申报|报名|申请|受理)|揭榜报名|作品申报|纸质(?:申报)?材料(?:提交|报送))\s*[：:（(]"
)
APPLICATION_TIME_HEADING = re.compile(r"(?:申报|申请|报名|受理)(?:时间|期限)\s*[：:]?")
TIME_CUTOFF = re.compile(
    r"(?<!\d)(?:(20\d{2})\s*[-./年]\s*)?(\d{1,2})\s*[-./月]\s*"
    r"(?:(\d{1,2})(?!\d)(?:日|号)?|(底|末)(?!\d))"
)
ANNUAL_APPLICATION = re.compile(
    r"(20\d{2})\s*年?\s*(?:至|到|[-—–])\s*(20\d{2})\s*年\s*[，,]?\s*"
    r"每年\s*((?:(?:提交|报送)(?:申报|申请|报名)材料|(?:申报|申请|报名|受理))[^。；;，,]*)"
)
REVIEW_DEADLINE_ACTOR = re.compile(
    r"^(?:(?:线上|线下)?申报[：:]\s*)?(?:请)?(?:推荐单位(?:应|须|请)|各投促中心|"
    r"各(?:区|县|地区)(?:投促分中心|发展改革委|知识产权局|人力资源社会保障局|.{0,12}主管部门))"
)
SUBMISSION_SENTENCE_BREAK = re.compile(r"[。；;！？!?]|[，,](?=\s*(?:各(?:地区|区)?投促(?:分)?中心|推荐单位(?:应|须|请)))")
NON_POLICY = re.compile(
    r"政策月报|入选名单|遴选结果|拟认定|拟入库|拟支持|拟立项|名单公示|公布.{0,30}(?:名单|结果)|"
    r"火炬统计|专家招募|公开招聘|白名单|创始人研修班|年检|系统维护|维护公告|"
    r"征求意见稿|征求.{0,8}(?:公众|社会|意见)|关于废止|喜报|斩获佳绩|圆满落幕|圆满收官|晋级.{0,12}名单|"
    r"入选.{0,25}年度成长之星.{0,4}发布|"
    r"历届获奖.{0,20}跟踪回访|"
    r"(?:成功|顺利|圆满)举办|获.{0,40}(?:优胜奖|立项支持)|开通.{0,12}专区|"
    r"(?:举行|举办).{0,50}(?:决赛|颁奖仪式)$|(?:决赛|颁奖仪式).{0,20}(?:举行|举办|落幕|结束)$|"
    r"(?:获奖|授奖|联合发起高校|推荐参赛).{0,8}名单|"
    r"(?:口号|会徽|吉祥物|主题歌|宣传内容).{0,16}征集|"
    r"征集.{0,40}(?:相关工作情况|工作开展情况)(?:的)?(?:通知|公告)$|"
    r"召开.{0,30}(?:大会|会议)|项目立项的通知|下达.{0,30}(?:经费|资金).{0,8}通知|"
    r"政策专题培训|政策.{0,8}(?:宣讲会|培训会)|^样例新闻[-—:：]|^测试新闻"
)
HAIJU_APPLICATION = re.compile(r"报名|申报|征集|招募参赛|参赛(?:指南|通知|邀请)|赛事(?:章程|规程)")
HAIJU_AUDIENCE = re.compile(r"观众(?:报名|招募)|招募.{0,8}观众")
POLICY_DOCUMENT_LINKS = {
    "rsj.sh.gov.cn": "#main .col-md-3 a[title$='.pdf' i][href]",
    "sheitc.sh.gov.cn": ".secondary-wrap .pdf-cover .wjxz a[href]",
    "fgw.sh.gov.cn": ".pdf-box .pdf-content a.Gover-file0301[href]",
    "shpt.gov.cn": ".pdf-box .pdf-content a.Gover-file0301[href]",
    "jrj.sh.gov.cn": "#xgfj a[href]",
    "jtw.sh.gov.cn": ".xgfj-upload .xgfj-upload-btn a[href]",
}

HEADING = re.compile(r"^(?:[一二三四五六七八九十]+[、.]|（[一二三四五六七八九十]+）|第[一二三四五六七八九十]+[条章节])")
SECTION_LABEL = re.compile(
    r"(?:(?:扶持|支持|资助|申报|申领|参评|适用|发放|培训|报名|参赛)(?:对象|范围|方式|要求|条件|流程|时间|材料)|"
    r"招募对象|参加见习条件|赛事设置|赛道设置|奖项设置|奖励政策|激励政策|SYB培训介绍|课程安排|培训基本情况|培训报名方式|"
    r"资金内容|资金管理原则|资金申报重点|资金申报条件|资金评审程序|申报受理方式)"
)
SUMMARY_SECTIONS = re.compile(
    r"扶持范围|扶持方式|支持范围|支持方式|申报条件|适用范围|发放对象|参评要求|"
    r"赛道设置|参赛条件|参赛对象|奖项设置|奖励政策|激励政策|招募对象|参加见习条件|赛事设置|资金内容"
)
PUBLISHER = re.compile(
    r"((?:上海市|普陀区|上海市普陀区)(?:科学技术委员会|科学技术和信息化委员会|经济和信息化委员会|"
    r"商务委员会|发展和改革委员会|文化和旅游局|人力资源和社会保障局|市场监督管理局|"
    r"财政局|文物局|教育委员会|知识产权局|数据局|卫生健康委员会|税务局|金融工作办公室|地方金融管理局|"
    r"住房保障和房屋管理局|投资促进办公室|人民政府(?:办公厅|办公室)?|"
    r"文化创意产业推进领导小组办公室|海聚英才发展促进会|科技成果转化促进会|教育发展基金会|"
    r"科学技术协会|促进科技成果转化基金会)|"
    r"华东师范大学(?:国家大学)?科技园|华东师范大学科学技术处|国务院办公厅|国务院|"
    r"工业和信息化部|科学技术部|科技部|教育部|共青团中央|中共上海市委宣传部|"
    r"国家金融监督管理总局|上海金融监管局|上海海关|国家税务总局上海市税务局)"
)
SIGNED_PUBLISHER = re.compile(
    r"(?:" + PUBLISHER.pattern + r"|(?:上海市?|普陀区)[\u4e00-\u9fff]{1,24}?"
    r"(?:委员会|办公室|管理局|监管局|协会|基金会|促进会|政府|局))"
    r"(?=[、，,;；和及\s]|上海|普陀区|中共|国家|国务院|工业|科学技术部|科技部|教育部|共青团|$)"
)

HOST_SOURCE_FALLBACK = {
    "kjy.ecnu.edu.cn": ("华东师范大学国家大学科技园", "上海市"),
    "kjc.ecnu.edu.cn": ("华东师范大学科学技术处", "上海市"),
    "stcsm.sh.gov.cn": ("上海市科学技术委员会", "上海市"),
    "sheitc.sh.gov.cn": ("上海市经济和信息化委员会", "上海市"),
    "rsj.sh.gov.cn": ("上海市人力资源和社会保障局", "上海市"),
    "shpt.gov.cn": ("普陀区人民政府", "普陀区"),
    "shanghai.gov.cn": ("上海市人民政府", "上海市"),
    "shpolicy.ssme.sh.gov.cn": ("上海市企业服务云", "上海市"),
    "sh.gov.cn": ("上海市人民政府", "上海市"),
    "dipa.cn": ("全国颠覆性技术创新大赛组委会", "国家部委"),
    "cnmaker.org.cn": ("创客中国创新创业大赛组委会", "国家部委"),
    "tiaozhanbei.net": ("挑战杯竞赛组委会", "国家部委"),
    "chuangt.sjtu.edu.cn": ("上海市女大学生创新创业大赛组委会", "上海市"),
    "fwh.shnu.edu.cn": ("上海市女大学生创新创业大赛组委会", "上海市"),
    "dhu.edu.cn": ("上海市女大学生创新创业大赛组委会", "上海市"),
    "yeeol.com": ("中国青年创青春大赛组委会", "国家部委"),
    "cqu.edu.cn": ("中国青年创青春大赛组委会", "国家部委"),
    "startup-sh.cn": ("“创·在上海”国际创新创业大赛组委会", "上海市"),
    "mp.weixin.qq.com": ("乐业普陀微信公众号", "普陀区"),
}

CONTEST_KEYWORDS = (
    r"大赛|竞赛|挑战杯|创青春|创客(?:中国|上海)|创[·•・]?在上海|海聚英才|中国创翼|创赢未来|"
    r"颠覆性技术创新|创业星|女性创新创业|女性创业|女大学生创新创业|擂台赛|奖评选"
)

EXCLUDE_TOPICS = re.compile(
    r"农民收入|乡村振兴|农业农村|畜牧|渔业|粮食|耕地|养老机构|殡葬|义务教育|中小学|幼儿园|"
    r"物业管理|食品安全|交通运输|住房保障|公积金|计划生育|文物保护|气象|消防安全|防汛"
)

RELEVANT_TOPICS = re.compile(
    r"科技|创新|创业|企业|产业|研发|专利|知识产权|转化|融资|金融|人才|孵化|园区|"
    r"数字化|人工智能|AI|生物医药|集成电路|软件|智能制造|绿色低碳|高新技术|专精特新|"
    r"小巨人|服务券|创新券|大赛|竞赛|见习|补贴|贴息|税|实验室|技术中心"
)

GENERIC_TITLES = {"创客中国", "全国颠覆性技术创新", "上海普陀", "人事人才", "通知告示"}
DIPA_HOSTS = {"dipa.cn", "www.dipa.cn"}
WUHAN_POLICY_HOST = "kjj.wuhan.gov.cn"
SHEITC_HOSTS = {"sheitc.sh.gov.cn", "www.sheitc.sh.gov.cn"}
REPRINT_STATUS = "服务云转载，原文待核对"


def source_fallback(url):
    host = (urlparse(url).hostname or "").lower()
    for domain, info in HOST_SOURCE_FALLBACK.items():
        if host == domain or host.endswith("." + domain):
            return info
    return "华东师范大学国家大学科技园", ""


def resolve_title(title, article, lines):
    title = re.sub(r"\s+20\d{2}-\d{2}-\d{2}\s+来源：.*$", "", title).strip()
    if title not in GENERIC_TITLES and len(title) >= 5:
        return title
    for node in article.select("h1, h2, h3, .title, .news-title, .detail-title"):
        candidate = text_of(node)
        if candidate and candidate not in GENERIC_TITLES and len(candidate) >= 6:
            return candidate
    for line in lines[:5]:
        if line not in GENERIC_TITLES and 6 <= len(line) <= 80 and not line.endswith(("：", ":")):
            return line
    return title


def _safe_date(year, month, day):
    try:
        return date(int(year), int(month), int(day)).isoformat()
    except ValueError:
        return ""


def policy_lines(article):
    body = BeautifulSoup(str(article), "lxml")
    for anchor in body.select("a[href]"):
        label = text_of(anchor)
        if label in {"打印本页", "关闭窗口", "打印", "关闭"} or label.startswith(("图解：", "图解:")) or label.endswith("政策解读"):
            anchor.decompose()
    for br in body.find_all("br"):
        br.replace_with("\n")
    lines, headers = [], {}
    for node in body.select("p,li,h2,h3,h4,div,tr"):
        if node.find_parent(["table", "li"]) and node.name != "tr":
            continue
        if node.name == "div" and node.find(["p", "div", "table", "ul", "ol", "h2", "h3", "h4"]):
            continue
        if node.name == "tr":
            cells = [clean(cell.get_text()) for cell in node.find_all(["td", "th"], recursive=False)]
            table = node.find_parent("table")
            if not cells or table is None:
                continue
            labels = [bool(re.fullmatch(
                r"(?:20\d{2}年)?[\u4e00-\u9fff/（）()]{0,14}"
                r"(?:对象|标准|时间|日期|期限|项目|名称|金额|序号|类别|要求|电话|联系人)", re.sub(r"\s+", "", cell))) for cell in cells]
            if len(cells) == 2 and labels[0] and not labels[1]:
                lines.append("：".join(cells))
                continue
            if node.find("th") or node.find_parent("thead") or id(table) not in headers and all(labels):
                headers[id(table)] = cells
                continue
            labels = headers.get(id(table), [])
            if len(cells) == len(labels):
                lines.extend(f"{label}：{value}" for label, value in zip(labels, cells) if value)
            else:
                lines.append("：".join(cells))
        else:
            lines.extend(part for text in node.get_text().splitlines() if (part := clean(text)))
    if lines:
        return [line for line in lines if not is_policy_navigation(line)]
    fallback = text_of(body)
    return [] if is_policy_navigation(fallback) else [fallback]


def dates_in(text, published):
    found = []
    year = published[:4] if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", published) else ""
    for match in TIME_CUTOFF.finditer(text):
        explicit_year, month, day, month_end = match.groups()
        year = explicit_year or year
        if not year:
            continue
        if not explicit_year and found and int(month) < int(found[-1][5:7]):
            year = str(int(year) + 1)
        try:
            day = monthrange(int(year), int(month))[1] if month_end else day
        except ValueError:
            continue
        if stamp := _safe_date(year, month, day):
            found.append(stamp)
    return found


def submission_windows(line, published, *, under_application_heading=False):
    for sentence in SUBMISSION_SENTENCE_BREAK.split(line):
        sentence = policy_heading(sentence.strip())[1]
        if REVIEW_DEADLINE_ACTOR.match(sentence):
            continue
        if re.search(r"转报|审核推荐|预审推荐|推荐单位(?:应|须|请)|参会报名|报名参会|宣介会报名|会议报名", sentence):
            continue
        matches = list(TIME_CUTOFF.finditer(sentence))
        for index, match in enumerate(matches):
            before = sentence[:match.start()]
            end = matches[index + 1].start() if index + 1 < len(matches) else len(sentence)
            after = sentence[match.end():end]
            if re.search(r"审核截止|参赛资格确认|材料补正|完成验收|经费决算|总结报告", before[-45:] + after):
                continue
            if re.search(r"(?:进行|严格)审核", before[-50:]):
                continue
            online = re.search(r"(?:进行|完成|在线|网上|线上|注册)\s*(?:申报|申请|报名|填报)(?!单位|条件|人)", after)
            submit = re.search(r"提交|上传|报送|邮寄|发送|发至|递交|函报|送至|递送", after)
            evidence = under_application_heading or re.search(
                r"(?:申报|申请|报名|参赛)(?:材料|(?:汇总)?表|书|单位|企业|团队)|征集表", before[-150:] + after
            )
            if not (online or submit and evidence):
                continue
            if index:
                first = matches[index - 1]
                if re.search(r"(?:申报|申请|参赛)(?:单位|企业|人|团队).{0,30}(?:于|在)\s*$", sentence[:first.start()]) and re.fullmatch(
                    r"\s*(?:至|到|[-—–~～])\s*", sentence[first.end():match.start()]
                ):
                    stamps = dates_in(sentence[first.start():match.end()], published)
                    if len(stamps) == 2 and stamps[0] <= stamps[1]:
                        yield stamps[0], stamps[1]
                        continue
            since_now = bool(re.search(r"即日起\s*[至到]\s*$", before))
            if not since_now and not re.match(
                r"\s*(?:[（(](?:周|星期)[一二三四五六日天][）)])?\s*(?:上午|下午|中午)?\s*"
                r"(?:\d{1,2}[:：]\d{2}|\d{1,2}[时点](?:\d{1,2}分?)?)?\s*(?:前|之前)", after
            ):
                continue
            if (stamps := dates_in(match[0], published)) and (not since_now or not published or stamps[0] >= published):
                yield "", stamps[0]


def cutoff(lines, published, title=""):
    dates = []
    annual_deadlines = []
    today = local_date()
    long_term = False
    for index, line in enumerate(lines):
        if related := re.match(r"^(?:注\s*[：:]\s*)?(?:(?:意向|有意)(?:参与|参加)|直通(?:上海)?)[“\"‘]([^”\"’]+)[”\"’]", line):
            if related[1] not in title:
                continue
        line = "".join(sentence for sentence in re.split(r"(?<=[。；;！？!?])", line)
                       if not REVIEW_DEADLINE_ACTOR.match(policy_heading(sentence.strip())[1]))
        for annual in ANNUAL_APPLICATION.finditer(line):
            first_year, last_year = map(int, annual.group(1, 2))
            window = annual[3]
            if first_year <= last_year and (stamps := dates_in(window, f"{first_year}-01-01")):
                explicit_cutoff = len(stamps) == 1 and re.search(r"截止|截至|日\s*(?:前|为止)", window)
                if (len(stamps) == 2 or explicit_cutoff) and stamps[-1][:4] == str(first_year):
                    for year in range(first_year, last_year + 1):
                        if stamp := _safe_date(year, stamps[-1][5:7], stamps[-1][8:10]):
                            annual_deadlines.append(stamp)
        line = ANNUAL_APPLICATION.sub("", line)
        dates.extend(end for _, end in submission_windows(line, published))
        if index + 1 < len(lines) and APPLICATION_TIME_HEADING.fullmatch(policy_heading(line.strip())[1]):
            dates.extend(end for _, end in submission_windows(lines[index + 1], published, under_application_heading=True))
        for sentence in re.split(r"[。；;]", line):
            if re.match(r"\s*(?:各区|各县|各投促中心)", sentence) or "转报" in sentence:
                continue
            match = re.search(r"(?:于|在)(.{0,35}?日)(?:前|之前)[，,]\s*.{0,35}?(?:提交|报送).{0,12}(?:申报|申请|报名).{0,8}(?:材料|表)", sentence)
            if match and (stamps := dates_in(match[1], published)):
                dates.append(stamps[-1])
        for clause in re.split(r"[。；;，,]", line):
            if re.search(r"(?:申报|申请|报名|受理|申领|征集).{0,12}(?:长期|常年|全年常态化)|"
                         r"(?:长期|常年|全年常态化).{0,8}(?:受理|申报|申请|报名)", clause):
                long_term = True
            if re.search(r"验收|有效期|执行期限|项目建设|公示|复核|总结|转报|举报|拨付|参会|宣介会|宣讲会|培训|讲座|参赛资格确认", clause):
                continue
            if "审核" in clause and not re.search(r"(?:申报|申请)(?:单位|企业|人).{0,12}审核提交", clause):
                continue
            stamps = dates_in(clause, published)
            timing_label = APPLICATION_WINDOW_LABEL.match(policy_heading(clause.strip())[1])
            if not DEADLINE.search(clause) and not (timing_label and len(stamps) >= 2) and not (
                re.search(r"申报|申请|报名|申领|征集|大赛", title)
                and re.match(r"\s*(?:征集\s*)?(?:截止|截至)(?:时间|日期)?", clause)
            ):
                continue
            if not stamps and len(clause) <= 60 and index + 1 < len(lines):
                following = lines[index + 1]
                if re.match(r"\s*(?:20\d{2}|\d{1,2}\s*月)", following):
                    stamps = dates_in(following, published)
            if stamps:
                if len(stamps) == 1 and not re.search(r"截止|截至", clause) and (
                    re.search(r"开始|起始|启动|开放(?:时间|日期)", clause) or re.search(r"截止|截至", line)
                ):
                    continue
                dates.append(stamps[-1])
    if annual_deadlines:
        eligible = [stamp for stamp in (*dates, *annual_deadlines) if stamp >= today]
        return min(eligible) if eligible else max((*dates, *annual_deadlines))
    return min(dates, default="长期" if long_term else "")


def policy_heading(line):
    patterns = (r"^第[一二三四五六七八九十百\d]+[章节]\s*", r"^(?:第[一二三四五六七八九十百\d]+条|[一二三四五六七八九十]+(?:[、.]|$))\s*",
                r"^[（(](?:[一二三四五六七八九十]+|\d{1,2})[）)]\s*", r"^\d+[、.．]\s*")
    for level, pattern in enumerate(patterns):
        if match := re.match(pattern, line):
            heading = line[match.end():]
            return level, re.sub(r"^[（(]([^（）()]{2,20})[）)]", r"\1：", heading)
    return None, line


def application_start(lines, published, expiry):
    starts = set()
    for index, line in enumerate(lines):
        starts.update(start for start, end in submission_windows(line, published) if start and end == expiry)
        for sentence in re.split(r"[。；;！？!?]", line):
            sentence = policy_heading(sentence.strip())[1]
            if REVIEW_DEADLINE_ACTOR.match(sentence) or ANNUAL_APPLICATION.search(sentence) or re.search(
                r"转报|审核推荐|内部审核|参会报名|报名参会|会议报名|宣讲会|验收", sentence
            ):
                continue
            marker = APPLICATION_WINDOW_LABEL.match(sentence) or re.search(
                r"(?:申报|申请|报名|填报|申领|受理)(?:[：:]|.{0,12}?(?:时间|日期|期限|起止|起始|开始|启动|开放))",
                sentence
            )
            if not marker or re.search(r"截止|截至|停止", marker[0]):
                continue
            window = sentence[marker.end():]
            if not window.strip(" ：:") and index + 1 < len(lines):
                window = lines[index + 1]
            matches = list(TIME_CUTOFF.finditer(window))
            stamps = dates_in(window, published)
            if len(matches) == len(stamps) == 2 and stamps[-1] == expiry:
                separator = window[matches[0].end():matches[1].start()]
                if stamps[0] <= expiry and re.search(r"至|到|[-—–~～]|截止|截至", separator):
                    starts.add(stamps[0])
            elif len(matches) == len(stamps) == 1 and re.search(r"起始|开始|启动|开放", marker[0]):
                if not re.search(r"截止|截至|停止", sentence) and (not expiry or expiry == "长期" or stamps[0] <= expiry):
                    starts.add(stamps[0])
    return next(iter(starts)) if len(starts) == 1 else ""


def policy_validity(lines, published, expiry):
    today = local_date()
    start, end, long_term = "", "", False
    period_context = None
    for index, line in enumerate(lines):
        if re.fullmatch(r"(?:[一二三四五六七八九十\d]+[、.．]\s*)?(?:政策)?(?:实施期限|执行期限|起止时间)[：:]?", line):
            if index + 1 < len(lines) and (stamps := dates_in(lines[index + 1], published)):
                if len(stamps) == 2:
                    start, end = stamps
        for clause in re.split(r"[。；;，,]", line):
            clause = policy_heading(clause.strip())[1]
            if not clause:
                continue
            if re.match(r"(?:原|旧|此前|根据|依据|参照)", clause):
                period_context = False
                continue
            if re.search(r"(?:证书|资质|资格|许可证|执照|合同|项目).{0,12}(?:有效期|自|于)", clause):
                period_context = False
                continue
            if re.search(r"本(?:通知|政策|办法|意见|措施|指引|细则|规定)", clause):
                period_context = True
            elif re.match(r"(?:有效期|(?:并)?(?:自|于))", clause) and period_context is not False:
                period_context = True
            else:
                period_context = False
                continue
            if match := re.match(r"(?:本(?:通知|政策|办法|意见|措施|指引|细则|规定))?有效期(?:为)?\s*(20\d{2}.+)",
                                 policy_heading(clause.strip())[1]):
                if len(stamps := dates_in(match[1], published)) == 2:
                    start, end = stamps
            if match := re.search(r"(?:自|于)\s*(20\d{2}.+?日)(?:起)?(?:正式|开始)?(?:施行|实施|执行|生效)", clause):
                stamps = dates_in(match[1], published)
                if stamps:
                    start = stamps[0]
            duration = re.search(r"(?:^|[，,])\s*(?:本(?:通知|政策|办法|意见|措施|指引|细则|规定))?"
                                 r"有效期(?:为)?\s*(\d{1,2}|[一二三四五六七八九十两])\s*年(?!\s*\d)", clause)
            if start and duration:
                first = date.fromisoformat(start)
                years = int(duration[1]) if duration[1].isdigit() else "一二三四五六七八九十".find(duration[1]) + 1
                if duration[1] == "两":
                    years = 2
                if anniversary := _safe_date(first.year + years, first.month, first.day):
                    end = (date.fromisoformat(anniversary) - timedelta(days=1)).isoformat()
            if match := re.search(r"有效期(?:延长)?(?:至|到|截止至)\s*(20\d{2}.+)", clause):
                if stamps := dates_in(match[1], published):
                    end = stamps[0]
            if re.search(r"本(?:政策|办法|意见|措施|指引|细则|规定).{0,12}长期有效", clause):
                long_term = True
    if (end and end < today) or (not end and expiry and expiry != "长期" and expiry < today):
        return "结束"
    if (start and start > today) or (published and published > today):
        return None
    if expiry or start or end or long_term:
        return "有效"
    return None


def extract_support_tags(lines, title=""):
    lines = [piece for line in lines for piece in re.split(r"(?<=[。；;])(?=[一二三四五六七八九十]+[、.])", line)]
    labels = re.compile(
        r"^(?:[\u4e00-\u9fff]{0,16})?(?:(?:支持|申报|申请|参赛|扶持|资助|申领)(?:对象|范围|条件|要求)|"
        r"适用范围|企业参评要求|申报(?:企业|单位|主体)应具备的条件|条件标准(?=[：:]|$))[：:为]?"
    )
    stop = re.compile(r"(?:申报|申请|报名|提交)(?:时间|日期|流程|方式|程序|材料)|联系方式|管理部门|资助标准|扶持方式|"
                      r"奖励政策|激励政策|赛程安排|参与方式|咨询电话|组织架构")
    excluded = re.compile(r"不适用|不予支持|不支持|不属于.{0,8}(?:对象|范围)|排除对象")
    candidates = []
    for index, line in enumerate(lines):
        level, heading = policy_heading(line)
        match = labels.match(heading)
        if not match or excluded.search(heading):
            continue
        priority = (0 if "对象" in match[0] else 1 if "适用" in match[0] else
                    2 if "条件" in match[0] or "参评" in match[0] else 3 if "要求" in match[0] else 4)
        candidates.append((priority, index, level, heading, match))
    ranked = []
    for priority, index, level, heading, match in candidates:
        if level is not None and re.search(r"对象|条件|要求", match[0]):
            end = next((i for i in range(index + 1, len(lines))
                        if policy_heading(lines[i])[0] is not None and policy_heading(lines[i])[0] <= level), len(lines))
            children = [child[0] for child in candidates if index < child[1] < end
                        and child[2] is not None and child[2] > level and child[0] < priority]
            if len(children) > 1:
                priority = min(children)
        ranked.append((priority, index, level, heading, match))
    for priority, index, level, heading, match in sorted(ranked, key=lambda item: item[:2]):
        remainder = heading[match.end():].strip(" ：:")
        if remainder and not re.fullmatch(r"(?:[和及与、/]+(?:申报|申请|支持|扶持|资助|补贴|补助)(?:条件|对象|范围|要求|方式|材料|标准|金额|额度))+", remainder):
            return heading
        found = []
        for following in lines[index + 1:]:
            next_level, next_heading = policy_heading(following)
            if next_level is not None and next_level <= (1 if level is None else level):
                break
            if stop.match(next_heading) or excluded.search(next_heading) or following in {"打印本页", "关闭窗口", "扫码关注我们"}:
                break
            found.append(following)
        if found:
            text = "\n".join(found)
            if ("材料" in heading or "详见附件" in text) and not re.search(r"法人|注册|信用|应具备|应符合|须满足", text):
                continue
            if priority == 4:
                return next((part for part in found if policy_heading(part)[0] is None), found[0])
            return text
    for line in lines:
        _, text = policy_heading(line)
        if excluded.search(text):
            continue
        if re.match(r"本(?:办法|政策|意见|措施|项目|指引).{0,8}(?:适用|面向)", text):
            if re.search(r"企业|机构|团队|人才|人员|个人|高校|学校|毕业生|法人|大学生|社会组织", text) and "监督管理" not in text:
                return text
        if re.match(r"(?:项目)?(?:申报|申请)(?:单位|主体|企业|人).{0,8}(?:应(?:当)?是|须为|为)", text):
            return text
    voucher_objects = [line for line in lines if re.match(r"领用(?:创新券|服务券)的(?:企业|团队)[，,]", line)
                       and re.search(r"应当是|须为|应为", line)]
    return "；".join(voucher_objects)


def extract_fund_tags(lines):
    found = []
    for line in lines:
        for clause in re.split(r"[。；;！!？?]", line):
            if history := re.search(r"(?:历届|往届|(?:大赛|赛事)至今|至今.{0,10}届|累计兑现|已累计发放|已举办.{0,8}届)", clause):
                restart = re.search(r"[，,]\s*(?=本届|本年度|本次|本批|今年)", clause[history.end():])
                if not restart:
                    continue
                clause = clause[history.end() + restart.end():]
            clause = re.sub(r"(?<=\d),(?=\d{3}(?:\D|$))", "", clause)
            parts = [part.strip() for part in re.split(r"[，,]", clause) if part.strip()]
            eligible = [part for part in parts if not FUND_THRESHOLD.search(part)
                        and not re.search(r"不予|不再|不得|不享受|取消|停止|追回|追缴", part)]
            amounts = [match for part in eligible for match in AMOUNT.finditer(part)]
            ratio = any(re.search(r"\d+(?:\.\d+)?\s*[:：]\s*\d+(?:\.\d+)?\s*(?:的)?配套", part) for part in eligible)
            if not any(BENEFIT.search(part) for part in eligible) or not (amounts or ratio):
                continue
            if amounts and all(match[0].endswith("个月") for match in amounts) and not any(
                re.search(r"免租|贴息|补贴期限|补助期限|租金减免", part) for part in eligible
            ):
                continue
            phrase = "，".join(eligible)
            if phrase and phrase not in found:
                found.append(phrase)
    return "；".join(found)


def policy_type(title):
    if re.search(CONTEST_KEYWORDS, title):
        return "大赛政策"
    if re.search(r"人才|专家|博士后|创业培训|创业见习|继续教育|技能提升", title):
        return "人才政策"
    if re.search(r"资质|认定|科技型中小企业评价|创新型、专精特新|高新技术企业|小巨人|企业技术中心", title):
        return "资质认定"
    return "扶持政策"


def is_selection_result(title, lines):
    if not re.search(r"关于(?:确定|公布).{0,65}(?:项目|基地|名单)的(?:通知|公告)$", title):
        return False
    intro = "".join(lines[:8])
    return bool(re.search(r"确定.{0,45}列入|经(?:专家评议|专家评审|评审遴选).{0,40}(?:确定|入选|列入)", intro)
                and not re.search(r"(?:现|将|拟)(?:组织)?开展.{0,30}(?:补充|下一批).{0,10}申报", intro))


def source_doc_name(lines, title):
    if number := own_document_number(lines):
        return f"{number} {title}"
    return title


def title_publisher(title):
    title = title.replace("上海市经济信息化委", "上海市经济和信息化委员会")
    title = title.replace("上海市发展改革委", "上海市发展和改革委员会").replace("上海市科委", "上海市科学技术委员会")
    abbreviations = {"市发展改革委": "上海市发展和改革委员会", "市科委": "上海市科学技术委员会",
                     "市地方金融管理局": "上海市地方金融管理局", "市委宣传部": "中共上海市委宣传部",
                     "市商务委": "上海市商务委员会", "市文化旅游局": "上海市文化和旅游局",
                     "市市场监管局": "上海市市场监督管理局"}
    title = re.sub(r"(?<!上海)(?:" + "|".join(abbreviations) + ")", lambda match: abbreviations[match[0]], title)
    prefix = re.split(r"关于|印发|发布", title, maxsplit=1)[0]
    names = [match[0] for match in SIGNED_PUBLISHER.finditer(prefix)]
    if names and not SIGNED_PUBLISHER.sub("", prefix).strip(" 、，,和及"):
        return "、".join(dict.fromkeys(names))
    return ""


def publisher(lines, title=""):
    named = title_publisher(title)
    for index in range(len(lines) - 1, -1, -1):
        if not re.fullmatch(r"20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日", lines[index]):
            continue
        signed = []
        for line in reversed(lines[max(0, index - 10):index]):
            if signed and re.fullmatch(r"[（(].{2,30}(?:办公室|委员会)[）)]", line):
                continue
            names = [match[0] for match in SIGNED_PUBLISHER.finditer(line)]
            residue = SIGNED_PUBLISHER.sub("", line).strip(" 、，,;；\t和及")
            if names and not residue:
                signed[0:0] = names
            else:
                break
        if signed:
            title_names = named.split("、") if named else []
            if len(title_names) > 1 and set(signed).issubset(title_names):
                return named
            return "、".join(dict.fromkeys(signed))
    if named:
        return named
    for index, line in enumerate(lines[:8]):
        if line.endswith("文件") and SIGNED_PUBLISHER.fullmatch(line[:-2]) and own_document_number(lines[index + 1:index + 3]):
            return line[:-2]
    for line in lines[:8]:
        if re.search(r"根据|依据|按照", line):
            continue
        if match := re.search(r"(" + PUBLISHER.pattern + r"(?:[、，和及 ]+" + PUBLISHER.pattern
                              + r")*)\s*(?:联合开展|联合发布|联合印发|研究制定|研究制订)", line):
            return "、".join(dict.fromkeys(PUBLISHER.findall(match[1])))
    if any(line.startswith("国办发〔") for line in lines[:8]):
        return "国务院办公厅"
    return ""


def original_date(lines, published, *, include_cover=False):
    number = own_document_number(lines)
    for index, line in enumerate(lines[:16]):
        if not re.fullmatch(r"20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日", line):
            continue
        previous = lines[index - 1] if index else ""
        signed = bool(SIGNED_PUBLISHER.search(previous)) and not SIGNED_PUBLISHER.sub("", previous).strip(" 、，,和及")
        joint_signature = index >= 2 and SIGNED_PUBLISHER.fullmatch(lines[index - 2])
        disclosure = index + 1 < len(lines) and re.fullmatch(r"[（(]此件(?:主动)?公开(?:发布)?[）)]", lines[index + 1])
        if (signed and (include_cover or number or joint_signature)) or (disclosure and number):
            if (stamp := notice_date(line)) and (not published or stamp <= published):
                return stamp
    for index in range(len(lines) - 1, max(0, len(lines) - 12), -1):
        line = lines[index]
        if re.fullmatch(r"20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日", line):
            stamp = notice_date(line)
            if stamp and (not published or stamp <= published):
                return stamp
    return published


def policy_outline(article, lines):
    headings = {line for line in lines if len(line) <= 42 and HEADING.search(line)}
    for node in article.select("h2,h3,h4,p,strong,b"):
        label = text_of(node)
        if not label or node.find_parent(["table", "li"]):
            continue
        if node.name in {"h2", "h3", "h4"} and 2 <= len(label) <= 42:
            headings.add(label)
        elif node.name in {"strong", "b"} and (SECTION_LABEL.fullmatch(label) or HEADING.search(label)) and len(label) <= 42:
            headings.add(label)
    ordered = [line for line in lines if line in headings]
    extracts = []
    for index, line in enumerate(lines[:-1]):
        if line not in headings or not SUMMARY_SECTIONS.search(line):
            continue
        following = lines[index + 1]
        if following in headings or len(following) < 15:
            continue
        extracts.append(f"{line}：{following}")
    summary = "；".join(extracts[:2]) if extracts else ""
    return " / ".join(ordered[:12]) or None, summary


def build_summary(raw_summary, lines, title):
    core = raw_summary
    if not core:
        for line in lines:
            if (len(line) >= 20 and line != title
                    and not line.startswith(("http", "附件", "各有关", "各区", "各高校", "各单位", "为深入", "近期，", "日前，"))
                    and not line.endswith(("：", ":"))
                    and not HEADING.fullmatch(line)):
                core = line
                break
    if not core:
        for line in lines:
            if len(line) >= 20 and line != title and not line.startswith(("http", "附件")) and not line.endswith(("：", ":")):
                core = line
                break
    return (core or title).strip()


APPLICATION_REQUIREMENT = re.compile(
    r"^(?:(?:项目|企业|单位|资金|专项)?(?:申报|申请|认定|报名|参赛|参评|申领)(?:企业|单位|主体)?"
    r"(?:应具备的|基本)?(?:条件|资格|指标要求|要求)|参赛(?:对象|人员)|(?:基本|资格)条件|条件标准|指标要求)"
    r"(?:(?:及|和|与)?(?:指标要求|要求|条件))?\s*(?:[：:]\s*|$)"
)
APPLICATION_SECTION_END = re.compile(
    r"^(?:(?:申报|申请|报名|提交|受理|认定)(?:时间|流程|程序|方式|材料)|"
    r"联系方式|咨询电话|资助标准|扶持方式|支持内容|奖励政策|其他事项|申报附件|附件清单)"
)


CONTEST_RUN_IN_HEADING = re.compile(
    r"^(?:参赛(?:条件|要求|资格|对象)(?:(?:及|和|与)(?:条件|要求))?|赛道(?:设置|划分)|奖项设置|大赛扶持措施)"
)


def contest_heading(line):
    level, heading = policy_heading(line)
    if level is not None and (match := CONTEST_RUN_IN_HEADING.match(heading)):
        tail = heading[match.end():]
        if tail and re.match(r"[\u4e00-\u9fff]", tail):
            heading = match[0] + "：" + tail
    return level, heading


def application_requirements(lines, *, contest=False):
    sections = []
    current = None
    level = None
    for line in lines:
        next_level, heading = contest_heading(line) if contest else policy_heading(line)
        match = APPLICATION_REQUIREMENT.match(heading)
        if not match and contest:
            match = re.match(r"^(?:征集范围|参赛范围|(?:初创企业|成长企业|企业|创业|团队|创客)组)(?:\s*[：:]\s*|$)", heading)
        if match:
            current = []
            sections.append((match[0].rstrip("：: "), current))
            level = next_level
            if detail := heading[match.end():].strip():
                current.append(detail)
            continue
        if current is not None and (APPLICATION_SECTION_END.match(heading) or
                                    next_level is not None and next_level <= (level if level is not None else 1)):
            current = None
        if current is not None:
            current.append(line)
            continue
        for sentence in re.split(r"(?<=。)", heading):
            if re.match(r"^(?:申报|申请)(?:企业|单位|主体)(?:应|须|需)", sentence) and re.search(
                r"(?:不低于|不少于|不超过|达到|满)\s*\d|\d+(?:\.\d+)?(?:分|%|％|年)(?:及)?(?:以上|以下)", sentence
            ):
                sections.append(("", [sentence]))
    return "\n".join(dict.fromkeys(
        (f"{label}：\n" if label else "") + "\n".join(items) for label, items in sections if items
    ))


CONTEST_SECTIONS = {
    "赛道与组别": re.compile(r"^(?:赛道(?:设置|划分|设计|安排)?|赛题设置(?:（[^）]+）)?|赛制(?:安排|设置)?|(?:赛事|比赛)(?:设置|分组)|"
                              r"组别(?:设置|划分)?|参赛组别)(?:\s*[：:—–]\s*|$)"),
    "赛事奖励与扶持": re.compile(r"^(?:大赛(?:奖项|扶持措施)|奖项(?:设置|安排|名额)?|奖励(?:政策|标准|设置|办法|机制|措施)?|奖金设置|"
                                  r"赛事(?:奖励|权益|支持)|参赛权益|激励(?:措施|政策)|扶持(?:政策|措施|支持)|"
                                  r"支持(?:政策|措施)|奖励与(?:支持|服务)|政策支持(?:与赛事服务)?|赋能举措|"
                                  r"参与大赛[，,]\s*您将有机会获得)(?:\s*[：:]\s*|$)"),
}
CONTEST_SECTION_END = re.compile(
    r"^(?:参赛(?:条件|对象|要求|资格|流程|方式)|报名(?:方式|时间|须知|要求|条件|流程|渠道)|征集范围|"
    r"(?:赛事|赛程|时间|组织)安排|赛事流程|评审|联系方式|咨询|其他事项|附件)"
)


def contest_sections(lines):
    sections = {label: [] for label in CONTEST_SECTIONS}
    current = None
    level = None
    for line in lines:
        next_level, heading = contest_heading(line)
        for label, pattern in CONTEST_SECTIONS.items():
            if match := pattern.match(heading):
                current, level = label, next_level
                if detail := heading[match.end():].strip():
                    sections[current].append(detail)
                break
        else:
            if current is not None and (CONTEST_SECTION_END.match(heading) or
                                        next_level is not None and level is not None and next_level <= level):
                current = None
            if current is not None:
                sections[current].append(line)
            elif re.search(r"(?:设立?|划分为?).{0,100}赛道|赛道(?:分别)?(?:包括|分为|设置)|赛道设计|^参赛对象.*赛道", heading):
                sections["赛道与组别"].append(line)
            elif re.match(r"^(?:进入决赛|获奖项目|对.{0,20}(?:获奖|晋级|入围)).{0,38}(?:奖励|奖金|扶持|支持|资助)", heading):
                sections["赛事奖励与扶持"].append(line)
    return [f"{label}：\n" + "\n".join(dict.fromkeys(items)) for label, items in sections.items() if items]


def referenced_requirements(lines, originals):
    numbers = set(re.findall(r"(?:申报条件|指标要求).{0,16}?(?:详见|见)\s*附件\s*([0-9一二三四五六七八九十]+)",
                             "\n".join(lines)))
    if len(numbers) != 1:
        return None, ""
    number = numbers.pop()
    candidates = [item for item in originals if item.role == "policy_attachment"
                  and re.match(rf"^附件\s*{number}(?![0-9一二三四五六七八九十])", item.filename)
                  and item.filename.lower().endswith((".pdf", ".docx"))]
    return (candidates[0] if len(candidates) == 1 else None), f"原文注明详见附件{number}。"


ATTACHMENT_PAGE_LABEL = re.compile(r"附件下载\s*[，,]?\s*(?:请(?:点击|关注|查看)|详见|见)?\s*[：:]")


def attachment_page_hints(url, lines, originals):
    seen = {item.url for item in originals}
    for index, line in enumerate(lines):
        label = ATTACHMENT_PAGE_LABEL.search(line)
        if label is None:
            continue
        reference = line[label.end():].strip()
        if not reference:
            nearby = lines[index + 1:index + 3]
            if nearby and re.fullmatch(r"[\u4e00-\u9fff]{1,28}(?:官网|政府网站)[：:]?", nearby[0]):
                nearby = nearby[1:]
            reference = next(iter(nearby), "")
        if not re.fullmatch(r"https?://[^\s<>'\"，；]+", reference):
            continue
        try:
            target = link(url, reference.rstrip("。；"))
        except ValueError:
            continue
        if target not in seen and urlsplit(target).path.lower().endswith((".html", ".htm", ".shtml")):
            seen.add(target)
            yield Original("attachment_hint", target, "见原发布页附件", fetchable=False)


def dipa_wuhan_reference(url, article):
    if article is None:
        return ""
    lines = policy_lines(article)
    if not any(line.startswith("本文转载自") and re.search(r"武汉市(?:科技|科学技术)", line) for line in lines[:4]):
        return ""
    return next((hint.url for hint in attachment_page_hints(url, lines, ())
                 if urlsplit(hint.url).hostname == WUHAN_POLICY_HOST), "")


def cloud_response(raw):
    payload = json.loads(raw)
    data = payload.get("data") if isinstance(payload, dict) else None
    info = data.get("respData") if isinstance(data, dict) else None
    if not isinstance(info, dict) or info.get("dataList") is not None and not isinstance(info["dataList"], list):
        raise ValueError("企业服务云响应格式有误")
    return info | {"dataList": info.get("dataList") or []}


DECORATIVE_IMAGE = re.compile(r"(?:报名|注册|联系|咨询|入群|关注|微信|公众号|附件下载|下载附件)?二维码|"
                              r"(?:长按|扫码)(?:识别|关注|报名|进群)|(?:公众号|机构|网站|园区)?(?:头像|标识|logo)|"
                              r"(?:顶部|底部|网站|宣传|广告)横幅|分享图标|装饰图|分隔线|(?:活动|会议|参赛|现场)(?:合影|照片)", re.I)


def policy_images(url, article, title):
    images = {}
    for node in article.select("img[src],img[data-src]"):
        target = link(url, node.get("data-src") or node.get("src"))
        if not target or re.search(r"logo|icon|qrcode|qr_code|share|avatar", urlsplit(target).path, re.I):
            continue
        labels = (clean(node.get(attr)).replace(" ", "") for attr in ("alt", "title", "aria-label"))
        if node.find_parent("footer") or any(DECORATIVE_IMAGE.fullmatch(label) for label in labels if label):
            continue
        width, height = str(node.get("width") or ""), str(node.get("height") or "")
        if width.isdigit() and int(width) < 300 or height.isdigit() and int(height) < 150:
            continue
        extension = re.search(r"\.(?:png|jpe?g|gif|webp)$", urlsplit(target).path, re.I)
        filename = clean_filename(f"{title}-正文图片-{len(images) + 1}" + (extension[0] if extension else ".png"))
        images.setdefault(target, Original("page_image", target, filename))
    return tuple(images.values())


def ocr_document_lines(results):
    pieces = []
    for _, result in results:
        lines = list(result.lines)
        labels = set()
        for index, line in enumerate(lines):
            if not re.fullmatch(r"资金\s*\d+(?:\.\d+)?\s*(?:亿元|万元|元)", line):
                continue
            adjacent = {i for i in (index - 1, index + 1) if 0 <= i < len(lines) and lines[i] == "立项资金"}
            tier = (index > 0 and re.match(r"^[A-Z]档[：:]", lines[index - 1])
                    and "立项资金" in lines[max(0, index - 5):index])
            if adjacent or tier:
                lines[index] = "立项" + line
                labels.update(adjacent)
        pieces.extend(line for index, line in enumerate(lines) if index not in labels)
    return reflow_pdf("\n".join(pieces))


def ocr_original(url, title, lines, results, minimum=0.8, notice=""):
    metrics = "".join(f"<li>{escape(name)}：平均置信度 {result.confidence:.1%}，最低 {result.minimum_confidence:.1%}</li>"
                      for name, result in results)
    raw_text = []
    for name, result in results:
        annotated = [f"[低置信 {score:.0%}] {line}" if score < minimum else line
                     for line, score in zip(result.lines, result.line_confidences)] if result.line_confidences else result.lines
        raw_text.append(name + "\n" + "\n".join(annotated))
    warning = f"<p>{escape(notice)}。以下内容仅供人工核对。</p>" if notice else ""
    formatted = f"<h2>整理后的正文</h2><pre>{escape(chr(10).join(lines))}</pre>" if lines else ""
    content = (f'<html><head><meta charset="utf-8"><title>{escape(title)} OCR识别结果</title></head><body>'
               '<p>OCR识别结果待人工核对，金额、日期和资格条件请对照关联原件。</p>'
               f'{warning}<ul>{metrics}</ul><h2>识别原始行</h2><pre>{escape(chr(10).join(raw_text))}</pre>'
               f'{formatted}</body></html>').encode()
    return Original("policy_ocr", url, clean_filename(f"{title}-OCR识别结果.html"), content)



def leye_putuo_url(value):
    if not isinstance(value, str):
        return ""
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return ""
    if parsed.scheme != "https" or parsed.netloc != "mp.weixin.qq.com":
        return ""
    root = "https://mp.weixin.qq.com" + parsed.path
    if re.fullmatch(r"/s/[\w-]+", parsed.path, re.ASCII):
        return root
    params = dict(parse_qsl(parsed.query))
    required = ("__biz", "mid", "idx", "sn")
    if parsed.path == "/s" and all(params.get(key) for key in required):
        return root + "?" + urlencode([(key, params[key]) for key in (*required, "chksm") if key in params])
    return ""


class PolicyCollector(NoticeCollector):
    cap_option = "max_policies"
    record_kinds = ("policies",)

    def __init__(self, context):
        super().__init__(context)
        self.startup_events = {}
        self.dipa_primary_pages = {}

    def article_html(self, url):
        if urlsplit(url).hostname in DIPA_HOSTS:
            # Only the listing navigation needs rendering. Detail responses already include the article.
            raw = self.fetch(url, follow_redirects=False)
            article = BeautifulSoup(raw, "lxml").select_one(".gp-article .gp-content")
            if primary := dipa_wuhan_reference(url, article):
                try:
                    self.response_url = primary
                    original = self.fetch(primary)
                    self.dipa_primary_pages[primary] = (self.response_url, original)
                except FetchError:
                    self.ctx.log("warning", "原发布页未能读取，保留赛事转载和附件入口", primary)
            return raw
        if leye_putuo_url(url) or url.startswith(startup_sh.SITE + "/cyds/"):
            browser = self._js_browser()
            try:
                html = browser.fetch_html(url)
            except StartupReturnError:
                self.ctx.heartbeat()
                self.ctx.log("warning", "赛事官网回调未返回原详情页，重新打开详情页一次", url)
                browser.close()
                html = browser.fetch_html(url)
            raw = html.encode("utf-8")
            self.snapshot(url, digest(["rendered", url]), raw, "text/html", 200)
            return raw
        return super().article_html(url)

    def detail_selectors(self, url):
        selectors = super().detail_selectors(url)
        host = urlsplit(url).hostname or ""
        if links := POLICY_DOCUMENT_LINKS.get(host.removeprefix("www.")):
            selectors = selectors | {"document_attachments": links}
        if host in DIPA_HOSTS:
            return selectors | {
                "title": ".gp-article .gp-title", "article": ".gp-article .gp-content",
                "published": ".gp-article .gp-info", "article_exclude": ".adjacent, .article-bt",
            }
        if host == WUHAN_POLICY_HOST:
            return selectors | {"title": ".news_point .art_title h4", "article": ".news_point .art_content",
                                "published": ".news_point .art_title .info"}
        if host in SHEITC_HOSTS:
            return selectors | {
                "title": ".text-tit .flex-tit, .text-tit > div[title]:first-child, " + selectors["title"],
                "article": ".secondary-wrap .text-main, " + selectors["article"],
                "published": ".text-tit #ivs_date, " + selectors["published"],
                "article_exclude": ".Message-consultation, .tac:has(> a.back)",
            }
        if host == "www.sh-italent.com":
            return selectors | {"title": ".news-details-title", "article": ".news-details-write"}
        return selectors

    def parts(self, url, raw, listing_date):
        selectors = self.config["selectors"]
        if url in self.startup_events:
            soup = BeautifulSoup(raw, "lxml")
            return startup_sh.professional_parts(url, raw, soup, self.startup_events[url], selectors["attachment"])
        if url.startswith(startup_sh.SITE + "/cyds/article?"):
            return super().parts(url, raw, listing_date, selectors=selectors | {"title": "h1", "article": "article .prose, article"})
        if leye_putuo_url(url):
            return super().parts(url, raw, listing_date, selectors=selectors | {
                "title": "#activity-name", "article": "#js_content", "published": "#publish_time",
            })
        title, article, published, originals = super().parts(url, raw, listing_date)
        if urlsplit(url).hostname in DIPA_HOSTS and (primary := dipa_wuhan_reference(url, article)):
            target, content = self.dipa_primary_pages.get(primary, ("", None))
            if content and urlsplit(target).hostname == WUHAN_POLICY_HOST:
                try:
                    heading, body, date, files = super().parts(target, content, "")
                except ValueError:
                    pass
                else:
                    expected = re.sub(r"^【[^】]{1,12}】\s*", "", title)
                    normalize = lambda value: re.sub(r"\s+", "", unicodedata.normalize("NFKC", value))
                    if normalize(heading) == normalize(expected):
                        repost = replace(originals[0], role="contest_reprint", filename=clean_filename(f"{title}-赛事转载.html"))
                        return title, body, date or published, (*files, *originals[1:], repost)
        return title, article, published, originals

    def collect(self):
        self._document_pages = {}
        self._requirement_pages = {}
        attempted = super().collect()
        cloud_cfg = self.config.get("ssme_cloud") or {}
        if not self.options.get("replay_cache") and cloud_cfg.get("enabled"):
            self.collect_ssme_cloud(cloud_cfg, attempted=attempted)
        self.reparse_documents()
        for url, (entry, attachment, note) in self._requirement_pages.items():
            self.ctx.heartbeat()
            archived = self.archived_document(entry, attachment)
            if archived is None:
                continue
            path, filename, _ = archived
            try:
                details = application_requirements(document_lines(path, filename))
            except ValueError as exc:
                self.ctx.log("warning", f"申报条件附件无法解析：{exc}", url)
                continue
            if details:
                summary = entry.values["政策摘要"].replace(note, details, 1)
                originals = tuple(replace(item, fetchable=False) for item in entry.attachments)
                self.ctx.emit(replace(entry, values=entry.values | {"政策摘要": summary},
                                      attachments=originals, policy_document_update=True))

    def reparse_documents(self):
        for url, (raw, published, metadata, draft) in tuple(self._document_pages.items()):
            self.ctx.heartbeat()
            originals, title = draft.attachments, draft.values["政策名称"]
            candidates = [item for item in originals[1:] if is_policy_document(item.filename, title)]
            if len(candidates) > 1:
                continue
            config = self.config.get("ocr") or {}
            enabled = config.get("enabled", True)
            minimum = float(config.get("min_confidence", 0.8))
            results = []

            def scan_page(path, index):
                label = f"第 {index + 1} 页"
                result = self.cached_ocr(url, path, sha256, label, minimum, page=index)
                results.append((label, result))
                return result.lines

            try:
                if candidates:
                    original = candidates[0]
                    archived = self.archived_document(draft, original)
                    if archived is None:
                        continue
                    path, filename, sha256 = archived
                    lines = document_lines(path, filename, ocr=scan_page if enabled else None,
                                           max_ocr_pages=int(config.get("max_pdf_pages", 20)))
                elif enabled:
                    images = [item for item in originals[1:] if item.role == "page_image"]
                    if not images:
                        continue
                    if len(images) > int(config.get("max_images", 20)):
                        raise ValueError("正文图片超过 OCR 数量上限，保留待补全文")
                    seen_hashes = set()
                    unreadable = ""
                    for image in images:
                        self.ctx.heartbeat()
                        archived = self.archived_document(draft, image)
                        if archived is None:
                            raise ValueError("正文图片尚未完整归档，保留待补全文")
                        path, _, image_sha256 = archived
                        if image_sha256:
                            if image_sha256 in seen_hashes:
                                continue
                            seen_hashes.add(image_sha256)
                        try:
                            result = self.cached_ocr(url, path, image_sha256, image.filename, minimum)
                        except OCRNoText as exc:
                            unreadable = str(exc)
                            continue
                        if result is not None:
                            results.append((image.filename, result))
                    if unreadable:
                        raise OCRNoText(unreadable)
                    if not results:
                        raise ValueError("正文图片未识别到足够文字，保留待补全文")
                    lines = ocr_document_lines(results)
                else:
                    continue
                if warning := next((message for _, result in results if (message := result.warning(minimum))), ""):
                    raise ValueError(warning)
                for entry in self.entries(url, raw, published, metadata=metadata, document_text=lines):
                    archived = tuple(replace(item, fetchable=False) for item in entry.attachments)
                    if results:
                        archived = (*archived, ocr_original(url, title, lines, results, minimum))
                        if not entry.policy_reprint:
                            tail = entry.values["状态"].partition(" · ")[2]
                            status = f"OCR待核对 · {tail}" if tail else "OCR待核对"
                            entry = replace(entry, values=entry.values | {"状态": status})
                        self.ctx.log("info", f"本地 OCR 补全 {len(results)} 页或图片，提取结果待核对", url)
                    table = records["policies"]
                    with self.ctx.db.engine.connect() as conn:
                        target = conn.scalar(select(table.c.id).where(table.c.unique_key == entry.key))
                        conflicts = set(conn.scalars(select(policy_keys.c.record_id).where(
                            policy_keys.c.key.in_(entry.aliases), policy_keys.c.record_id != target))) if target else set()
                    if conflicts:
                        self.ctx.log("warning", "附件文号或正文与旧记录重复，仅补全当前来源，保留全部条目和原件供核对", url)
                        entry = replace(entry, values=entry.values | {"状态": f'{entry.values["状态"]} · 疑似重复待核对'})
                    self.ctx.emit(replace(entry, attachments=archived, policy_document_update=True))
            except ValueError as exc:
                self.ctx.log("warning", str(exc), url)
                if results:
                    review = ocr_original(url, title, (), results, minimum, str(exc))
                    self.ctx.emit(replace(draft, attachments=(review,), policy_document_update=True))

    def cached_ocr(self, url, path, sha256, label, minimum, *, page=None):
        if not 0 < minimum <= 1:
            raise ValueError("OCR 最低置信度须在 0 到 1 之间")
        key = digest(["policy-ocr-v1", sha256, page])
        mime = "application/x-workbench-policy-ocr+json"
        if sha256:
            with self.ctx.db.engine.connect() as conn:
                cached = conn.scalar(select(snapshots.c.content_gzip).where(snapshots.c.source_id == self.ctx.source_id,
                    snapshots.c.request_key == key, snapshots.c.content_type == mime).order_by(snapshots.c.id.desc()).limit(1))
            if cached is not None:
                payload = json.loads(gzip.decompress(cached))
                if isinstance(payload, str):
                    raise OCRNoText(payload)
                if payload is None:
                    return None
                lines, average, lowest, scores = payload
                return OCRResult(tuple(lines), average, lowest, tuple(scores))
        self.ctx.log("info", f"开始本地 OCR · {label}", url)
        options = {"heartbeat": self.ctx.heartbeat, "min_confidence": minimum, "keep_low_confidence": True}
        try:
            result = recognize_image(path, **options) if page is None else recognize_pdf_page(path, page, **options)
        except OCRNoText as exc:
            if sha256:
                self.snapshot(url, key, json.dumps(str(exc), ensure_ascii=False).encode(), mime, 200)
            raise
        if sha256:
            data = (result.lines, result.confidence, result.minimum_confidence, result.line_confidences) if result is not None else None
            self.snapshot(url, key, json.dumps(data, ensure_ascii=False).encode(), mime, 200)
        return result

    def archived_document(self, entry, original):
        table = records["policies"]
        with self.ctx.db.engine.connect() as conn:
            record_id = conn.scalar(select(table.c.id).where(table.c.unique_key == entry.key))
            if record_id is None:
                record_id = conn.scalar(select(policy_keys.c.record_id).where(policy_keys.c.key == entry.key))
            if record_id is None:
                return None
            row = conn.execute(select(attachments.c.relative_path, attachments.c.filename, attachments.c.sha256)
                .where(attachments.c.kind == "policies", attachments.c.record_id == record_id,
                       attachments.c.identity == f"{original.role}:{original.url}",
                       attachments.c.fetch_status == "downloaded")).one_or_none()
        if row is not None and (path := original_path(self.ctx.db, row.relative_path)):
            return path, row.filename, row.sha256
        return None

    def _resolve_ssme_page(self, orig_url, fallback_url, allowed_hosts):
        if not orig_url:
            return fallback_url, None
        host = (urlsplit(orig_url).hostname or "").lower()
        if not host_allowed(host, allowed_hosts):
            return fallback_url, None
        try:
            self.response_url = orig_url
            raw = self.fetch(orig_url, cache_response=True)
            text = raw.decode("utf-8", errors="ignore")[:2000]
            return (fallback_url, None) if "页面不存在" in text else (self.response_url, raw)
        except FetchError as exc:
            reason = f"HTTP {exc.status}" if exc.status else str(exc)
            self.ctx.log("warning", f"政策原文请求失败（{reason}），使用服务云转载内容", orig_url)
            return fallback_url, None

    def cloud_entries(self, item, listing_type, *, replay_urls=None, replay_pages=None):
        title = clean(item.get("name") or item.get("title") or "")
        if not title or not self.matches(title, {"type": listing_type, "require_relevance": True}):
            return
        content = item.get("content")
        content = content if isinstance(content, str) else ""
        original = clean(item.get("originalURL") or "")
        has_content = bool(BeautifulSoup(content, "lxml").get_text(strip=True))
        if not has_content and not original:
            return
        raw_code = item.get("code")
        code = str(raw_code).strip() if isinstance(raw_code, (str, int)) and not isinstance(raw_code, bool) else ""
        fallback = f"https://shpolicy.ssme.sh.gov.cn/knowledge/#/home?code={quote(code, safe='')}" if code else ""
        allowed_hosts = self.http["source_hosts"].get(self.ctx.source_id, ())
        allowed_original = bool(original) and host_allowed((urlsplit(original).hostname or "").lower(), allowed_hosts)
        if not fallback and not allowed_original:
            raise ValueError("企业服务云政策缺少可用来源标识")
        if replay_urls is None:
            url, original_raw = self._resolve_ssme_page(original, fallback, allowed_hosts)
        elif allowed_original and (original in replay_urls or original in (replay_pages or {}) or not fallback):
            url, original_raw = (replay_pages or {}).get(original, (original, None))
        else:
            url = fallback
            original_raw = None
        if not url:
            raise ValueError("企业服务云政策缺少可用来源标识")
        published = str(item.get("publishTime") or "")[:10]
        preferred = []
        title_conflict = False
        if original_raw:
            try:
                original_title, _, _, _ = self.parts(url, original_raw, published)
                normalize = lambda value: re.sub(r"\s+", "", unicodedata.normalize("NFKC", value))
                if normalize(original_title) == normalize(title):
                    preferred = list(self.entries(url, original_raw, published, metadata=item | {"policy_reprint": False}))
                else:
                    self.ctx.log("warning", "原文标题与服务云记录不一致，保留服务云正文待核对", url)
                    title_conflict = True
                    url = fallback
            except ValueError:
                self.ctx.log("warning", "原文页面无法提取政策正文，使用服务云转载内容", url)
        if not url:
            raise ValueError("企业服务云政策的原文不匹配，且缺少可用来源标识")
        entries = preferred
        if not preferred:
            if not has_content:
                return
            files = item.get("attachments")
            files = files if isinstance(files, list) else ()
            attachment_links = "".join(f'<a href="{escape(str(file["url"]))}">{escape(str(file.get("name") or "附件"))}</a>'
                                       for file in files if isinstance(file, dict) and file.get("url"))
            wrapped = (f'<meta charset="utf-8"><h1 class="title-info">{escape(title)}</h1>'
                       f'<div class="titles">{escape(published)}</div>'
                       f'<article class="wp_articlecontent">{content}{attachment_links}</article>').encode()
            entries = self.entries(fallback or url, wrapped, published, metadata=item | {
                "policy_reprint": True, "policy_title_conflict": title_conflict,
            })
        for entry in entries:
            aliases = entry.aliases
            if code and not title_conflict:
                aliases = (*aliases, "policy-cloud:" + code)
            if preferred and original != entry.url:
                aliases = (*aliases, original)
            originals = entry.attachments
            if replay_urls is not None:
                originals = self.replay_attachments(originals)
            yield replace(entry, aliases=aliases, attachments=originals, policy_document_update=True)

    def cqc_entries(self, url, raw):
        payload = json.loads(raw)
        item = payload.get("data") if isinstance(payload, dict) and payload.get("code") == 1 else None
        if not isinstance(item, dict):
            raise ValueError("创青春公告详情格式异常")
        title, body = item.get("title"), item.get("content")
        if not isinstance(title, str) or not isinstance(body, str) or not body.strip():
            return
        if "创青春" not in title or not self.matches(title, {"type": "application", "require_notice": True}):
            return
        stamp = str(item.get("publish_time") or "")
        published = datetime.fromtimestamp(int(stamp), ZoneInfo("Asia/Shanghai")).date().isoformat() if re.fullmatch(r"\d{10}", stamp) else ""
        wrapped = (f'<meta charset="utf-8"><h1 class="title-info">{escape(title)}</h1>'
                   f'<article class="wp_articlecontent">{body}</article>').encode()
        yield from self.html_entries(url, wrapped, published)

    def articles(self):
        seen_wechat = set()
        for value in self.leye_putuo_articles():
            target = leye_putuo_url(value)
            if not target:
                self.ctx.failure("乐业普陀需要填写公开的微信文章链接")
            elif target not in seen_wechat:
                seen_wechat.add(target)
                yield target, ""
        if self.config.get("startup_sh"):
            yield from self.startup_articles()
        yield from super().articles()
        if cfg := self.config.get("cqc_news"):
            yield from self.cqc_articles(cfg)

    def leye_putuo_articles(self):
        links = self.config.get("leye_putuo_articles") or ()
        if not isinstance(links, (list, tuple)):
            self.ctx.failure("乐业普陀文章链接须填写为列表")
            return ()
        return links

    def matches_startup_notice(self, title):
        return (not re.search(r"征集.{0,60}(?:分赛点|赛点承办单位)|分赛点(?:申报|遴选|招募)", title)
                and self.matches(title, {"type": "application", "require_notice": True}))

    def startup_articles(self):
        seen = set()
        page_limit = (self.config.get("page_limit", 5) if self.options.get(self.cap_option)
                      else self.config.get("full_page_limit", 10))
        try:
            for page in range(1, page_limit + 1):
                request = {"page": page, "limit": 20, "categoryCode": "NoticeAnnouncement", "includeChildren": False,
                           "orderItemList": [{"column": "SORT", "asc": False}, {"column": "PUBLISH_DATE", "asc": False}]}
                data = startup_sh.public_data(self.fetch(startup_sh.ANNOUNCEMENTS, json_body=request))
                for url, title, published in startup_sh.announcements(data):
                    if url not in seen and self.matches_startup_notice(title):
                        seen.add(url)
                        yield url, published
                if page * request["limit"] >= data["total"] or not data["list"]:
                    break
            else:
                self.ctx.partial = True
                self.ctx.log("info", "创·在上海官网公告达到采集页数上限", startup_sh.ANNOUNCEMENTS)
        except (ValueError, RuntimeError) as exc:
            self.ctx.failure(f"创·在上海官网公告发现失败：{exc}", startup_sh.ANNOUNCEMENTS)

        try:
            data = startup_sh.public_data(self.fetch(startup_sh.PROFESSIONAL))
            for url, title, year, detail in startup_sh.professional_events(data):
                if url not in self.startup_events and not NON_POLICY.search(title):
                    self.startup_events[url] = (title, year, detail)
                    yield url, ""
        except (ValueError, RuntimeError) as exc:
            self.ctx.failure(f"创·在上海官网专业赛发现失败：{exc}", startup_sh.PROFESSIONAL)

    def cqc_articles(self, cfg):
        try:
            raw = self.fetch(cfg["list_url"], params={"user_id": cfg["author_group"], "search": ""})
            payload = json.loads(raw)
            items = payload.get("data") if isinstance(payload, dict) and payload.get("code") == 1 else None
            if not isinstance(items, list):
                raise ValueError("创青春公告列表格式异常")
        except (ValueError, RuntimeError) as exc:
            self.ctx.failure(f"创青春公告发现失败：{exc}", cfg["list_url"])
            return
        seen = set()
        for item in items:
            if not isinstance(item, dict) or not isinstance(title := item.get("title"), str):
                continue
            if "创青春" not in title or not self.matches(title, {"type": "application", "require_notice": True}):
                continue
            item_id = str(item.get("id") or "")
            if not re.fullmatch(r"\d{1,16}", item_id) or item_id in seen:
                continue
            seen.add(item_id)
            yield f'{cfg["detail_url"]}?id={item_id}', ""

    def replay(self):
        pages, request_pages = {}, {}
        for url, requested, raw in self.cached("text/html", with_request_url=True):
            pages.setdefault(url, raw)
            request_pages.setdefault(requested, (url, raw))
        self.dipa_primary_pages = request_pages
        super().replay(pages.items())
        table = records["policies"]
        with self.ctx.db.engine.connect() as conn:
            known_urls = set(conn.scalars(select(table.c.source_url).where(table.c.source_id == self.ctx.source_id)))
        seen = set()
        cqc = self.config.get("cqc_news") or {}
        startup_dates = {}
        for url, raw in self.cached("application/json"):
            self.ctx.heartbeat()
            if url in {startup_sh.ANNOUNCEMENTS, startup_sh.PROFESSIONAL}:
                try:
                    data = startup_sh.public_data(raw)
                    if url == startup_sh.ANNOUNCEMENTS:
                        for target, _, published in startup_sh.announcements(data):
                            startup_dates.setdefault(target, published)
                    else:
                        for target, title, year, detail in startup_sh.professional_events(data):
                            self.startup_events.setdefault(target, (title, year, detail))
                except ValueError as exc:
                    self.ctx.failure(f"创·在上海官网快照解析失败：{exc}", url)
                continue
            endpoint = url.split("?", 1)[0]
            if cqc and endpoint in {cqc["list_url"], cqc["detail_url"]}:
                if endpoint == cqc["detail_url"]:
                    try:
                        for entry in self.cqc_entries(url, raw):
                            self.ctx.emit(replace(entry, attachments=self.replay_attachments(entry.attachments)))
                    except (ValueError, RuntimeError) as exc:
                        self.ctx.failure(f"创青春公告快照解析失败：{exc}", url)
                continue
            try:
                info = cloud_response(raw)
            except ValueError as exc:
                self.ctx.failure(f"企业服务云快照解析失败：{exc}", url)
                continue
            for item in info.get("dataList", []):
                try:
                    category = "guidance" if item.get("newsCategory") == "政策法规" else "application"
                    for entry in self.cloud_entries(item, category, replay_urls=known_urls, replay_pages=request_pages):
                        key = str(item.get("code") or entry.url)
                        if key not in seen:
                            self.ctx.emit(entry)
                            seen.add(key)
                except (ValueError, TypeError, AttributeError) as exc:
                    self.ctx.failure(f"企业服务云政策快照解析失败：{exc}", url)
        self.ctx.log("info", f"企业服务云快照重解析 · {len(seen)} 篇")
        wechat_urls = {leye_putuo_url(url) for url in (*self.leye_putuo_articles(), *known_urls)} - {""}
        for url, raw in pages.items():
            if url not in startup_dates and url not in self.startup_events and url not in wechat_urls:
                continue
            self.ctx.heartbeat()
            try:
                for entry in self.entries(url, raw, startup_dates.get(url, "")):
                    self.ctx.emit(replace(entry, attachments=self.replay_attachments(entry.attachments)))
            except (ValueError, RuntimeError) as exc:
                self.ctx.failure(f"赛事官网或公众号快照解析失败：{exc}", url)

    def collect_ssme_cloud(self, cfg, *, attempted=0):
        api_url = cfg["url"]
        page_size = int(cfg.get("page_size", 20))
        max_pages = int(cfg.get("max_pages", 5))
        areas = cfg.get("areas") or ["上海市"]
        categories = cfg.get("categories") or ["申报通知", "政策法规"]
        cap = self.options.get(self.cap_option) or 0
        seen_urls = set()
        emitted = attempted

        for area in areas:
            for cat in categories:
                listing_type = "guidance" if cat == "政策法规" else "application"
                for page_num in range(1, max_pages + 1):
                    if cap and emitted >= cap:
                        self.ctx.partial = True
                        return
                    self.ctx.heartbeat()
                    try:
                        raw_resp = self.fetch(
                            api_url,
                            json_body={
                                "pageNum": page_num,
                                "pageSize": page_size,
                                "newsCategory": cat,
                                "area": area,
                                "name": None,
                                "department": None,
                            },
                            cache_response=True,
                        )
                        info = cloud_response(raw_resp)
                    except Cancelled:
                        raise
                    except Exception as exc:
                        self.ctx.failure(f"企业服务云接口请求失败：{exc}", api_url)
                        break
                    data_list = info.get("dataList") or []
                    if not data_list:
                        break
                    for item in data_list:
                        if cap and emitted >= cap:
                            self.ctx.partial = True
                            return
                        try:
                            for entry in self.cloud_entries(item, listing_type):
                                if entry.url not in seen_urls:
                                    self.ctx.emit(entry)
                                    seen_urls.add(entry.url)
                                    emitted += 1
                        except Cancelled:
                            raise
                        except Exception as exc:
                            self.ctx.failure(f"企业服务云政策解析失败：{exc}", api_url)
                    if len(data_list) < page_size:
                        break
                    total = info.get("total")
                    has_more = not str(total).isdigit() or int(total) <= 0 or page_num * page_size < int(total)
                    if page_num == max_pages and has_more:
                        self.ctx.partial = True
                        self.ctx.log("info", f"企业服务云{area}·{cat}达到 {max_pages} 页上限，后续页面未采集", api_url)

    def matches(self, title, listing):
        kind = listing.get("type", "guidance")
        if NON_POLICY.search(title):
            return False
        if (urlsplit(listing.get("url", "")).hostname == "www.sh-italent.com"
                and (not HAIJU_APPLICATION.search(title) or HAIJU_AUDIENCE.search(title))):
            return False
        if EXCLUDE_TOPICS.search(title):
            return False
        if listing.get("title_keywords") and not any(word in title for word in listing["title_keywords"]):
            return False
        if listing.get("require_notice") and not re.search(
            r"通知|申报|申请|征集|报名|申领|招募|发布|启幕|开启|来啦|来战|揭榜|赛事及权益说明|赛事章程|正式启动", title
        ):
            return False
        if re.search(CONTEST_KEYWORDS, title):
            return True
        if listing.get("require_relevance") and not RELEVANT_TOPICS.search(title):
            return False
        if kind == "guidance":
            return bool(re.search(
                r"实施意见|实施办法|管理办法|若干措施|扶持政策|行动方案|工作指引|服务指引|政策指引|政策措施|项目指南|申报指南|政策",
                title,
            ))
        if kind == "talent":
            return bool(re.search(
                r"人才|高层次|专家|博士后|创业培训|创业见习|技能提升|继续教育|补贴|扶持|资助|申报|管理办法",
                title,
            ))
        return bool(re.search(
            r"申报|申领|资助|补贴|扶持|征集|重点专项|科技型中小企业评价|高新技术企业认定|发展扶持专项",
            title,
        ))


    def entries(self, url, raw, listing_date, *, metadata=None, document_text=None):
        cqc = self.config.get("cqc_news") or {}
        if url.split("?", 1)[0] == cqc.get("detail_url") and document_text is None:
            yield from self.cqc_entries(url, raw)
            return
        yield from self.html_entries(url, raw, listing_date, metadata=metadata, document_text=document_text)

    def html_entries(self, url, raw, listing_date, *, metadata=None, document_text=None):
        title, article, published, originals = self.parts(url, raw, listing_date)
        if (urlsplit(url).hostname == "www.sh-italent.com"
                and not self.matches(title, {"url": url, "type": "application", "title_keywords": ("海聚英才", "海聚大赛")})):
            return
        document = article.find_parent("html")
        copy_marker = document.select_one('meta[name="policy-reprint"]') if document else None
        if metadata is None and urlsplit(url).hostname == "shpolicy.ssme.sh.gov.cn" and copy_marker:
            metadata = {"policy_reprint": True, "policy_title_conflict": copy_marker.get("content") == "disputed"}
        reprint = isinstance(metadata, dict) and metadata.get("policy_reprint") is True
        wechat = bool(leye_putuo_url(url))
        if wechat:
            if article.get("id") != "js_content" or document is None or text_of(document.select_one("#js_name")) != "乐业普陀":
                raise ValueError("未读到乐业普陀公开原文，页面可能要求验证或属于其他公众号")
            if not any(self.matches(title, {"type": kind, "require_relevance": True})
                       for kind in ("guidance", "application", "talent")):
                return
        article = article.select_one(".news_text") or article
        lines = document_text or policy_lines(article)
        images = () if document_text else policy_images(url, article, title)
        if not lines and not images and len(originals) == 1:
            return
        title = resolve_title(title, article, lines)
        if title in GENERIC_TITLES or NON_POLICY.search(title) or EXCLUDE_TOPICS.search(title) or is_selection_result(title, lines):
            return
        if reprint:
            source = metadata.get("originalURL")
            original_link = link(url, source) if isinstance(source, str) and source.startswith(("http://", "https://")) else ""
            reference = f"<p>服务云登记的原文地址（待核对）：{escape(original_link)}</p>" if original_link else ""
            hint = metadata.get("department")
            old_hint = document.select_one('meta[name="policy-department"]') if document else None
            department_meta = hint if isinstance(hint, str) else old_hint.get("content", "") if old_hint else ""
            copy_type = "disputed" if metadata.get("policy_title_conflict") else "reprint"
            page_lines = policy_lines(article) if document_text else lines
            safe_text = "".join(f"<p>{escape(line)}</p>" for line in page_lines)
            safe_files = "".join(f'<a href="{escape(file.url)}">{escape(file.filename)}</a> ' for file in originals[1:])
            archived = ('<!doctype html><meta charset="utf-8">'
                        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; base-uri \'none\'; form-action \'none\'">'
                        f'<meta name="policy-department" content="{escape(department_meta)}">'
                        f'<meta name="policy-reprint" content="{copy_type}">'
                        f'<title>{escape(title)}</title><h1>{escape(title)}</h1><p>{REPRINT_STATUS}</p>{reference}'
                        f'<article class="wp_articlecontent">{safe_text}{safe_files}</article>').encode()
            copy = replace(originals[0], role="policy_reprint", filename=clean_filename(f"{title}-服务云转载.html"), content=archived)
            originals = (copy, *originals[1:])
        if url.startswith(startup_sh.SITE + "/cyds/article?") and not self.matches_startup_notice(title):
            return
        published = original_date(lines, published, include_cover=bool(document_text))
        event = self.startup_events.get(url)
        date_context = f"{event[1]}-01-01" if event else published
        expiry = cutoff(lines, date_context, title)
        start = application_start(lines, date_context, expiry)
        if event and (registration := article.select_one("[data-startup-registration]")):
            advertised = registration["data-startup-registration"]
            stamps = dates_in(advertised, date_context)
            if len(stamps) == 2 and stamps[0] <= stamps[1]:
                start, expiry = stamps
            elif len(stamps) == 1 and re.search(r"(?:截止(?:时间)?\s*[：:]?|至|到|[-－—–~～])\s*$",
                                                  advertised[:TIME_CUTOFF.search(advertised).start()]):
                start, expiry = "", stamps[0]
        validity = policy_validity(lines, published, expiry)
        fallback_dept, fallback_region = source_fallback(url)
        department = publisher(lines, title)
        hint = metadata.get("department") if isinstance(metadata, dict) else None
        document = article.find_parent("html")
        archived_hint = document.select_one('head meta[name="policy-department"]') if document else None
        if hint is None and archived_hint:
            hint = archived_hint.get("content")
        if not department and isinstance(hint, str):
            candidate = clean(hint)
            residue = SIGNED_PUBLISHER.sub("", candidate).strip(" 、，,;；\t和及")
            if not residue:
                department = "、".join(match[0] for match in SIGNED_PUBLISHER.finditer(candidate))
        if not department and (urlparse(url).hostname or "") in {"stcsm.sh.gov.cn", "www.sheitc.sh.gov.cn", "sheitc.sh.gov.cn", "rsj.sh.gov.cn"}:
            department = fallback_dept
        if not department and url.startswith(startup_sh.SITE + "/cyds/") and url not in self.startup_events:
            department = fallback_dept
        if "普陀" in title or "普陀区" in department:
            region = "普陀区"
        elif re.search(r"国务院|全国|(?:组织)?申报国家", title) or department in {"国务院办公厅", "国务院", "工业和信息化部", "科学技术部", "科技部", "教育部", "共青团中央"}:
            region = "国家部委"
        elif "上海" in title or department.startswith("上海市") or any("上海市" in line for line in lines[:4]):
            region = "上海市"
        elif re.search(r"国家|全国", title):
            region = "国家部委"
        else:
            region = fallback_region

        support_text = extract_support_tags(lines, title)
        fund_text = extract_fund_tags(lines)
        kind = "大赛政策" if url in self.startup_events else policy_type(title)
        outline_article = article
        if document_text:
            outline_article = BeautifulSoup("<div>" + "".join(f"<p>{escape(line)}</p>" for line in lines) + "</div>", "lxml").div
        outline, raw_summary = policy_outline(outline_article, lines)
        summary = build_summary(raw_summary, lines, title)
        introduction_only = (len(lines) <= 2 and bool(images) and
                             bool(re.search(r"〔20\d{2}〕\d+号.{0,35}(?:公开发布|正式实施|正式施行)",
                                            "".join(lines))))
        attachment_only = not document_text and (
            introduction_only or not any(len(line) >= 30 and not re.search(r"\.(?:pdf|docx?|xlsx?|zip|7z)$", line, re.I)
                                         for line in lines) and (len(originals) > 1 or bool(images)))
        if attachment_only:
            if not introduction_only:
                summary = "正文见原文图片或附件，待补充核对政策内容。"
            if (self.config.get("ocr") or {}).get("enabled", True):
                if len(images) <= int((self.config.get("ocr") or {}).get("max_images", 20)):
                    originals = (*originals, *images)
                else:
                    self.ctx.log("warning", "正文图片超过 OCR 数量上限，保留待补全文", url)
        pointer_pattern = re.compile(r"详情请点击官网|原文请见|详情请见")
        pointer_only = any(pointer_pattern.search(line) for line in lines) and not any(
            len(line) >= 30 and line != title and not pointer_pattern.search(line) for line in lines
        )
        if pointer_only:
            summary = "此页仅提供原文链接，需核对链接中的政策正文。"
        attachment, note = referenced_requirements(lines, originals)
        if not (attachment_only or pointer_only):
            details = "\n".join(filter(None, (application_requirements(lines, contest=kind == "大赛政策"), note)))
            if details:
                summary += f"\n\n申报条件指标要求：\n{details}"
            if kind == "大赛政策":
                for section in contest_sections(lines):
                    summary += f"\n\n{section}"
        names = [x.filename for x in originals[1:] if x.role == "policy_attachment"]
        hints = tuple(attachment_page_hints(url, lines, originals))
        contest_repost = bool(hints) and urlsplit(url).hostname in DIPA_HOSTS and any(
            line.startswith("本文转载自") for line in lines[:4]
        )
        if hints:
            originals = (*originals, *hints)
            names.append(hints[0].filename)
        if contest_repost:
            summary += "\n\n附件和申报安排请核对原发布页。"
            repost = replace(originals[0], role="contest_reprint", filename=clean_filename(f"{title}-赛事转载.html"))
            originals = (repost, *originals[1:])
        names += [a.get_text(" ", strip=True) + "（小程序）"
                  for a in article.select("a[data-miniprogram-path]") if a.get_text(strip=True)]
        if any("扫码下载附件" in line for line in lines):
            names.append("见原文附件清单（二维码）")

        disputed = reprint and metadata.get("policy_title_conflict")
        key = f"policy-reprint-conflict:{url}" if disputed else url
        aliases = () if disputed else policy_aliases(url, title, lines, date_context)
        source_url = originals[0].url
        if source_url != url:
            aliases = (*aliases, source_url)
        if disputed and original_link:
            source_keys = policy_aliases(original_link, title, lines, date_context)
            document_key = next((alias for alias in source_keys if alias.startswith("policy-url:")), "")
            body_key = next((alias for alias in source_keys if alias.startswith("policy-body:")), "")
            if document_key and body_key:
                aliases = ("policy-reprint-copy:" + digest([document_key, body_key]),)
        source = source_doc_name(lines, title)
        state = "待补全文" if attachment_only or pointer_only else "已采集"
        if reprint:
            source, state = "企业服务云转载 · " + source, REPRINT_STATUS
        elif contest_repost:
            source, state = "赛事平台转载 · " + source, "赛事转载，原文待核对"
        elif wechat:
            source = "乐业普陀微信公众号"
        if event and not expiry and article.get("data-registration-closed") == "true":
            state += " · " + OFFICIAL_REGISTRATION_CLOSED
        entry = Entry("policies", key, {
            "政策名称": title, "政策类型": kind, "发布部门": department, "所属区域": region,
            "政策摘要": summary, "支持对象": support_text,
            "资助金额/力度": fund_text, "政策发布时间": published,
            "申报开始时间": start,
            "申报截止时间": expiry, "政策有效性": validity,
            "来源": source, "政策附件": "、".join(names) or "无",
            "原文目录": outline, "标题": title, "分类": kind, "标签": region,
            "文件信息": f"{originals[0].filename}（HTML，{len(originals[0].content)} 字节）",
            "上传人": "公开来源采集", "状态": state,
        }, source_url, evidence_date=published, attachments=originals, aliases=aliases, policy_reprint=reprint or contest_repost)
        if attachment_only and hasattr(self, "_document_pages"):
            self._document_pages[url] = (raw, listing_date, metadata, entry)
        if not document_text and not (attachment_only or pointer_only) and attachment and hasattr(self, "_requirement_pages"):
            self._requirement_pages[url] = (entry, attachment, note)
        yield entry
