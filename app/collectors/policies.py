import gzip
import hashlib
import json
import re
import unicodedata
import zlib
from pathlib import Path
from calendar import monthrange
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from functools import partial
from html import escape
from itertools import chain
from types import SimpleNamespace
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from sqlalchemy import select

from ..attachments import Original, archive_matches, clean_filename, original_path
from ..db import attachments, digest, policy_keys, records, snapshots
from ..errors import Cancelled
from ..network import host_allowed
from ..policy_documents import document_lines, has_policy_title, is_policy_document, reflow_pdf
from ..policy_calendar import (CALENDAR_DETAIL_PREFIX, CALENDAR_PAGE, CALENDAR_SOURCE, CLOUD_DETAIL, CLOUD_MOBILE,
                               MINISTRY_NOTICE, OPC_URL, cached_cloud_pages, calendar_notice, cloud_response, is_calendar_policy_link)
from ..policy_identity import (CLOUD_POLICY_PREFIX, COURSE_PROJECT, LEARNING_FORMAT, LEARNING_RECAP, WECHAT_ACCOUNT_SUFFIX, is_learning_activity,
                               is_base_designation, is_policy_navigation, learning_title_candidate, own_document_number, policy_aliases,
                               cloud_title_key, wechat_article_url, wechat_batch, wechat_non_policy)
from ..policy_ocr import OCRNoText, OCRResult, recognize_image, recognize_pdf_page
from ..schema import LEARNING_ACTIVITY, OFFICIAL_REGISTRATION_CLOSED
from ..store import Entry, local_date
from . import industry_wechat, startup_sh
from .base import FetchError, clean, link, text_of
from .js_browser import StartupReturnError
from .notices import NoticeCollector, archived_originals, first_nonempty, notice_date

DOCUMENT_CACHE_VERSION = "policy-document-v1"
LEYE_HOST = "site.maybe88.com"
SH_DISTRICT = re.compile(r"黄浦|徐汇|长宁|静安|普陀|虹口|杨浦|闵行|宝山|嘉定|浦东(?:新)?|金山|松江|青浦|奉贤|崇明")
OTHER_REGION = re.compile(
    r"北京|天津|重庆|河北|山西|辽宁|吉林|黑龙江|江苏|浙江|安徽|福建|江西|山东|河南|湖北|湖南|广东|海南|四川|贵州|云南|"
    r"陕西|甘肃|青海|台湾|内蒙古|广西|西藏|宁夏|新疆|香港|澳门|深圳|广州|杭州|宁波|温州|嘉兴|绍兴|金华|南京|苏州|"
    r"无锡|常州|南通|昆山|扬州|合肥|武汉|成都|西安|长沙|厦门|福州|青岛|济南|哈尔滨|沈阳|长春|大连|郑州|"
    r"石家庄|太原|南昌|海口|昆明|贵阳|兰州|西宁|南宁|银川|乌鲁木齐|呼和浩特|拉萨|佛山|东莞|珠海")
NAMED_REGION = rf"(?:上海|{OTHER_REGION.pattern})[省市]"
REGION_LIST = re.compile(rf"{NAMED_REGION}(?:[、或和及]{NAMED_REGION})+")


def outside_policy_area(text, district):
    # Match a jurisdiction or competition branch, not a venue or a university name.
    for match in SH_DISTRICT.finditer(text):
        if match[0] + "区" != district and re.match(r"区|[\s|｜】）)]|(?:分)?赛区|选拔赛|创业|创新|科委|人社", text[match.end():]):
            return True
    for match in OTHER_REGION.finditer(text):
        if re.match(r"省|市|自治区|特别行政区|[\s|｜】）)]|(?:分)?赛区|选拔赛|创新|创业|科委|人社", text[match.end():]):
            return True
    return False


def industry_region(album, title, lines, department):
    source = next((m[1] for line in reversed(lines) if (m := re.fullmatch(r"政策来源[：:]\s*(.+)", line))), "")
    # A topical album may mix municipal, national and district issuers, including short names like 上海金山.
    if (outside_policy_area(f"{source} {department} ", "普陀区")
            or any(name != "普陀" for name in SH_DISTRICT.findall(source))
            or industry_wechat.OTHER_ZONE.search(source + department)
            or any(re.match(r"各省[、（(]|各省市、自治区", line) for line in lines[:3])
            or re.match(r"工信部|科技部|国家发展改革委|工业和信息化部|国务院", source or department)
            or re.match(r"工业和信息化部|国务院|国家发展改革委", industry_wechat.CATEGORY.sub("", title))):
        return ""
    if "普陀" in title or "普陀" in source or "普陀区" in department or album == "普陀区":
        return "普陀区"
    if album == "上海市" or "上海" in title or source.startswith("上海") or department.startswith("上海市"):
        return "上海市"
    return ""


def policy_year(published, title):
    if published and (match := re.match(r"((?:19|20)\d{2})", published)):
        return int(match[1])
    if match := re.search(r"(?<!\d)(20\d{2})(?:年度?|(?=全国|上海|普陀|[“‘]))", title):
        return int(match[1])
    return None


WECHAT_IMPORT_TYPE = "text/html; workbench=wechat-import"
WECHAT_CREATE_TIME = re.compile(r"""\bvar\s+create_time\s*=\s*["']([1-9]\d{9})["']\s*\*\s*1\s*;""")
AMOUNT = re.compile(r"\d[\d,]*(?:\.\d+)?(?:\s*[-~—至]\s*\d+(?:\.\d+)?)?\s*(?:亿元|万元|元|万(?![家名人个项户所次件])|[%％]|个月)")
BENEFIT = re.compile(
    r"贷款金额(?:原则上)?最高(?:为|不超过)\s*\d|(?:特|一|二|三)等奖(?:税后)?不低于\s*\d|"
    r"给予|可获|享受|扶持|资助|补助|补贴|奖励|奖金|贴息|免租|减免|报销|申领|"
    r"予以.{0,10}(?:支持|资助|补贴|奖励)|"
    r"支持(?:额|经费|标准|强度|资金)|(?:资金|财政|经费)支持|资金兑付|立项资金|"
    r"(?:每家企业|每个团队)每年使用额度"
)
PRIZE_POOL = re.compile(r"总奖金池?|奖金池(?:总额)?|奖池总额|奖金总额|总奖金额")
FUND_THRESHOLD = re.compile(
    r"(?:营业收入|营收|注册资本|设备原值|仪器设备|研发费用|研发投入|占比).{0,15}(?:不低于|不少于|不超过)|"
    r"申报条件|认定条件|指标要求|应具备|应当具备|须具备|经费总额|资助项目总|拨款总|共同资助|首批拨款|"
    r"参赛作品总数|当年参评机构的|限期整改"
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
APPLICATION_TIME_HEADING = re.compile(
    r"^(?:(?:[^，。；：:]{1,12}分赛区)?(?:初赛)?报名|(?:网上|线上|在线|线下)?(?:申报|申请|报名|受理)(?:受理)?|"
    r"(?:申报材料|申请材料|资料)(?:提交|报送))(?:时间|时限|期限)\s*[：:]?"
)
PERSONAL_SUBMISSION = re.compile(r"^个人填(?:写|报)[、，,]单位审核推荐\s*[（(]")
RELATIVE_APPLICATION_END = re.compile(r"(?:即日起|本(?:指南|通知)(?:发布|印发)日)\s*[至到]\s*$")
APPLICATION_STAGE = re.compile(r"(?:项目征集|(?:项目|参赛)?报名(?:阶段)?)")
DIRECT_APPLICATION_CUTOFF = re.compile(r"^(?:网络|网上|线上|在线)?(?:申报|报名|申请)(?:受理)?截止(?:时间|日期)?\s*(?:为|至|[：:])?\s*")
OPAQUE_POLICY_DOCUMENT = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.pdf", re.I)
TIME_CUTOFF = re.compile(
    r"(?<!\d)(?<!\d[:：])(?:(20\d{2})\s*[-./年]\s*)?(\d{1,2})\s*[-./月]\s*"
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
    r"火炬统计|专家招募|公开招聘|白名单|年检|系统维护|维护公告|"
    r"征求意见稿|征求.{0,8}(?:公众|社会|意见)|关于废止|喜报|斩获佳绩|圆满落幕|圆满收官|晋级.{0,12}名单|"
    r"入选.{0,25}年度成长之星.{0,4}发布|"
    r"历届获奖.{0,20}跟踪回访|"
    r"(?:成功|顺利|圆满)举办|获.{0,40}(?:优胜奖|立项支持)|开通.{0,12}专区|"
    r"(?:举行|举办).{0,50}(?:决赛|颁奖仪式)$|(?:决赛|颁奖仪式).{0,20}(?:举行|举办|落幕|结束)$|"
    r"(?:获奖|授奖|联合发起高校|推荐参赛).{0,8}名单|"
    r"(?:口号|会徽|吉祥物|主题歌|宣传内容).{0,16}征集|"
    r"征集.{0,40}(?:相关工作情况|工作开展情况)(?:的)?(?:通知|公告)$|"
    r"召开.{0,30}(?:大会|会议)|项目立项的通知|下达.{0,30}(?:经费|资金).{0,8}通知|"
    r"^样例新闻[-—:：]|^测试新闻"
)
TRAINING_ONLY = re.compile(r"创始人研修班|政策专题培训|政策.{0,8}(?:宣讲会|培训会)")
LEARNING_DETAILS = re.compile(
    r"^(?:(?:活动|讲座|课程|上课|培训|开课)(?:时间|日期|地点|地址|对象|形式|内容|安排|主题)|"
    r"(?:活动|讲座|课程|培训)?(?:报名|注册)(?:时间|时段|方式|入口|链接|截止(?:时间|日期)?)(?:为)?|"
    r"时间|地点|招募对象|申请材料|师资团队|主讲(?:人|嘉宾)?|授课(?:教师|老师)|费用)"
    r"\s*(?:[：:]\s*|(?=\d|$))"
)
LEARNING_REGISTRATION = re.compile(r"(?:报名|注册)(?:截止(?:时间|日期)?|时间|时段)")
HAIJU_APPLICATION = re.compile(r"报名|申报|征集|招募参赛|参赛(?:指南|通知|邀请)|赛事(?:章程|规程)")
HAIJU_AUDIENCE = re.compile(r"观众(?:报名|招募)|招募.{0,8}观众")
PDF_BOX = ".pdf-box .pdf-content a.Gover-file0301[href]"
POLICY_PDF_COVERS = {
    "rsj.sh.gov.cn": "#main .col-md-3 a[title$='.pdf' i][href]",
    "sipa.sh.gov.cn": "#ivs_content > a[title$='.pdf' i][href]",
    "sdb.sh.gov.cn": ".pdf-cont a[href$='.pdf' i]",
    "sww.sh.gov.cn": ".pdf-cover .download[onclick]",
    "sheitc.sh.gov.cn": ".secondary-wrap .pdf-cover .wjxz a[href]",
    "shanghai.gov.cn": PDF_BOX,
    "fgw.sh.gov.cn": PDF_BOX,
    "shpt.gov.cn": PDF_BOX,
}
POLICY_DOCUMENT_LINKS = {
    **POLICY_PDF_COVERS,
    "sipa.sh.gov.cn": ".be-relevant a[href], " + POLICY_PDF_COVERS["sipa.sh.gov.cn"],
    "shanghai.gov.cn": ".gaoj-list a[href^='/cmsres/'], " + PDF_BOX,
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
    r"(?:" + PUBLISHER.pattern + r"|中国青年创青春大赛组委会|东华大学(?:教务处|[\u4e00-\u9fff]{2,12}学院)|"
    r"(?:上海市)?普陀区就业促进中心|(?:上海市?|普陀区)[\u4e00-\u9fff]{1,24}?"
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
    r"创业星|女性创新创业|女性创业|女大学生创新创业|擂台赛|奖评选"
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
    host = urlsplit(url).hostname or ""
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
            latest_submission = bool(re.search(
                r"(?:最迟(?:不得)?(?:晚于|迟于|于)|最晚(?:不得)?(?:晚于|迟于|于)|不得(?:晚于|迟于))\s*$", before
            ) and (online or submit and (under_application_heading or re.search(
                r"(?:申报|申请|报名|参赛)(?:材料|(?:汇总)?表|书)|征集表", after
            ))))
            if not since_now and not latest_submission and not re.match(
                r"\s*(?:[（(](?:周|星期)[一二三四五六日天][）)])?\s*(?:上午|下午|中午)?\s*"
                r"(?:\d{1,2}[:：]\d{2}|\d{1,2}[时点](?:\d{1,2}分?)?)?\s*(?:前|之前)", after
            ):
                continue
            if (stamps := dates_in(match[0], published)) and (not since_now or not published or stamps[0] >= published):
                yield "", stamps[0]


def explicit_application_period(text, published):
    text = text.strip(" ：:（(、")
    matches = list(TIME_CUTOFF.finditer(text))
    if not matches:
        return "", ""
    before = text[:matches[0].start()]
    if len(matches) == 2 and not before and re.fullmatch(
        r"\s*(?:\d{1,2}[:：]\d{2})?\s*(?:至|到|[-－—–~～])\s*", text[matches[0].end():matches[1].start()]
    ):
        stamps = dates_in(text, published)
        if len(stamps) == 2 and stamps[0] <= stamps[1]:
            return stamps[0], stamps[1]
    if len(matches) == 1 and RELATIVE_APPLICATION_END.fullmatch(before.removeprefix("为").strip()):
        stamps = dates_in(text, published)
        if stamps and (matches[0][1] or not published or stamps[0] >= published):
            return "", stamps[0]
    return "", ""


def labeled_application_windows(lines, published):
    for index, line in enumerate(lines):
        for part in re.split(r"[。；;]", line):
            heading = policy_heading(part.strip())[1]
            marker = APPLICATION_TIME_HEADING.match(heading) or PERSONAL_SUBMISSION.match(heading)
            if not marker:
                continue
            window = heading[marker.end():].strip()
            quote = part.strip()
            if not window and index + 1 < len(lines):
                window = lines[index + 1]
                quote += "\n" + window
            start, end = explicit_application_period(window, published)
            if end:
                yield start, end, quote


def ocr_application_window(results, published, minimum, *, evidence=None):
    windows = {}
    for label, result in results:
        # Preserve line breaks at uncertain words so a label cannot borrow a date across them.
        lines = [line if score >= max(0.95, minimum) else "" for line, score in
                 zip(result.lines, result.line_confidences)]
        for start, end, quote in labeled_application_windows(lines, published):
            windows.setdefault((start, end), (label, quote))
        for index, line in enumerate(lines):
            if marker := DIRECT_APPLICATION_CUTOFF.match(policy_heading(line)[1]):
                value = policy_heading(line)[1][marker.end():]
                if (stamp := TIME_CUTOFF.match(value)) and (dates := dates_in(stamp[0], published)):
                    windows.setdefault(("", dates[0]), (label, line))
            if not line or not (start_end := explicit_application_period(line, published))[1]:
                continue
            nearby = range(max(0, index - 2), min(len(lines), index + 3))
            if any(APPLICATION_STAGE.fullmatch(lines[pos]) and all(lines[min(pos, index):max(pos, index) + 1])
                   for pos in nearby) or (
                index > 0 and re.fullmatch(r"报名方式[：:]?", lines[index - 1])
                and re.search(r"完成报名|报名参赛|扫码报名", "".join(lines[index:index + 2]))
            ):
                windows.setdefault(start_end, (label, "\n".join(filter(None, lines[nearby.start:nearby.stop]))))
    ends = {end for _, end in windows}
    starts = {start for start, _ in windows if start}
    if len(ends) == 1:
        end = ends.pop()
        if evidence is not None:
            location, quote = next(iter(windows.values()))
            evidence["申报截止时间"] = {"值": end, "来源": location, "原句": quote}
        return next(iter(starts)) if len(starts) == 1 else "", end
    if len(ends) > 1 and evidence is not None:
        evidence["日期冲突"] = True
    return "", ""


def track_deadlines(lines, published):
    tracks = {}
    for line in lines:
        if "报名截止" not in line:
            continue
        for part in re.split(r"(?<=[。；;])", line):
            part = part.strip()
            match = re.fullmatch(r"([^：:，。；]{1,24}(?:专项|赛道))\s*[：:]\s*报名截止(?:时间|日期)?"
                                 r"(?:延长至|调整为|为|至|[：:])?\s*(.+)", policy_heading(part)[1])
            if match and len(stamps := dates_in(match[2], published)) == 1:
                if match[1] in tracks:
                    return {}
                tracks[match[1]] = (stamps[0], part)
    return tracks if len(tracks) > 1 else {}


def track_summary(summary, tracks):
    lines = [line for _, line in tracks.values()]
    if all(line in summary for line in lines):
        return summary
    intro = "\n".join(line for line in summary.splitlines() if line not in lines).strip()
    return (intro + "\n\n各专项或赛道报名期限（截止时间栏列最晚日期）：\n" + "\n".join(lines)).strip()


AGE_CALCULATION = r"年龄(?:的)?(?:计算|核算|认定)(?:时间|日期)?"
ELIGIBILITY_DATE = re.compile(
    rf"日(?:期间|内)实施|日(?:之)?前登记在(?:申请人|本人)名下|{AGE_CALCULATION}|"
    r"(?:申报|申请)项目(?:的)?(?:完成|完工|竣工|实施|执行|建设)(?:时间|日期|期限)"
)
ONGOING_APPLICATION = re.compile(
    r"(?:申报|申请|报名|受理|申领|征集)(?:时间|期限|日期|窗口)?\s*(?:为|实行|采取|采用|[：:])?\s*"
    r"(?:长期|常年|全年常态化)(?:有效|开放|受理|开展|征集|申报|$)"
    r"|(?<!超)(?:长期|常年|全年常态化)(?:开放|接受|开展(?:多渠道)?|滚动|组织|可|均可)?"
    r"(?:受理|申报|申请|报名|申领|(?:项目)?征集)")


def cutoff(lines, published, title="", *, use_headline=True):
    dates = [end for _, end, _ in labeled_application_windows(lines, published)]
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
        if ("榜题征集" in title and re.fullmatch(r"如何参与出题[？?]", line)
                and index + 1 < len(lines) and "榜单选题申报表" in lines[index + 1]):
            expression = re.split(r"[，,。]", lines[index + 1], maxsplit=1)[0]
            if (end := explicit_application_period(expression, published)[1]):
                dates.append(end)
        if index + 1 < len(lines) and APPLICATION_TIME_HEADING.fullmatch(policy_heading(line.strip())[1]):
            dates.extend(end for _, end in submission_windows(lines[index + 1], published, under_application_heading=True))
        for sentence in re.split(r"[。；;]", line):
            if re.match(r"\s*(?:各区|各县|各投促中心)", sentence) or "转报" in sentence:
                continue
            match = re.search(r"(?:于|在)(.{0,35}?日)(?:前|之前)[，,]\s*.{0,35}?(?:提交|报送).{0,12}(?:申报|申请|报名).{0,8}(?:材料|表)", sentence)
            if match and (stamps := dates_in(match[1], published)):
                dates.append(stamps[-1])
        # Keep the age reference with its date when a comma precedes “截至”.
        line = re.sub(rf"({AGE_CALCULATION})\s*[，,]\s*(?=截[至止])", r"\1", line)
        for clause in re.split(r"[。；;，,]", line):
            if ELIGIBILITY_DATE.search(clause):
                continue
            if ONGOING_APPLICATION.search(clause.strip()):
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
            if (not stamps and index + 1 < len(lines)
                    and re.search(r"(?:时间|日期|期限|截止|截至)\s*[：:]?\s*$", clause)):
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
    if dates or long_term:
        if len(set(dates)) > 1 and (tracks := track_deadlines(lines, published)):
            if set(dates) == {stamp for stamp, _ in tracks.values()}:
                return max(dates)
        return min(dates, default="长期")
    if not use_headline:
        return ""
    headline = re.search(r"(?:^|[|｜]\s*)即日起至\s*(.{1,20}?日)(?=\s*[，,：:]|.{0,70}报名)", title)
    if headline and "大赛" in title and re.search(r"开始报名|开启报名|报名开启", title):
        return explicit_application_period("即日起至" + headline[1], published)[1]
    return ""


def policy_heading(line):
    patterns = (r"^第[一二三四五六七八九十百\d]+[章节]\s*", r"^(?:第[一二三四五六七八九十百\d]+条|[一二三四五六七八九十]+(?:[、.]|$))\s*",
                r"^[（(](?:[一二三四五六七八九十]+|\d{1,2})[）)]\s*", r"^\d+[、.．]\s*")
    for level, pattern in enumerate(patterns):
        if match := re.match(pattern, line):
            heading = line[match.end():]
            return level, re.sub(r"^[（(]([^（）()]{2,20})[）)]", r"\1：", heading)
    return None, line


def application_start(lines, published, expiry):
    starts = {start for start, end, _ in labeled_application_windows(lines, published) if start and end == expiry}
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
            if not marker or re.search(r"截止|截至|停止", marker[0]) or ELIGIBILITY_DATE.search(marker[0]):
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


def policy_extension(lines, title):
    # 延期通知常附修订前的办法全文，原条款中的日期不应覆盖延期决定。
    for line in lines:
        if "有效期延长" not in line:
            continue
        for sentence in re.split(r"(?<=[。；;])", line):
            match = re.match(
                r"\s*(?:经评估[，,]\s*)?(?:(《[^》]+(?:办法|规定|细则|意见|政策|措施)(?:（试行）)?》)"
                r"(?:[（(][^）)]+[）)])?|本(?:办法|规定|细则|意见|政策|措施))"
                r"\s*继续(?:施行|执行|实施)[，,]\s*有效期延长(?:至|到)\s*(20\d{2}年\d{1,2}月\d{1,2}日)", sentence)
            if not match or (match[1] and "《" in title and match[1] not in title):
                continue
            if stamps := dates_in(match[2], ""):
                return stamps[0], sentence.strip()
    return None


def policy_validity(lines, published, expiry, *, as_of=None, title=""):
    today = as_of or local_date()
    if extension := policy_extension(lines, title):
        if published and published > today:
            return None
        return "结束" if extension[0] < today else "有效"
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
            clause = re.sub(r"^本(?:实施办法|行动方案)", "本办法", clause)
            if period_context and clause.startswith("文件有效期"):
                clause = clause[2:]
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
    if (end and end < today) or (not end and not long_term and expiry and expiry != "长期" and expiry < today):
        return "结束"
    if (start and start > today) or (published and published > today):
        return None
    if expiry or start or end or long_term:
        return "有效"
    return None


def extract_support_tags(lines):
    lines = [piece for line in lines for piece in re.split(r"(?<=[。；;])(?=[一二三四五六七八九十]+[、.])", line)]
    labels = re.compile(
        r"^(?:[\u4e00-\u9fff]{0,16})?(?:(?:支持|申报|申请|参赛|扶持|资助|申领)(?:对象|范围|条件|要求)|"
        r"适用范围|参赛人员条件|培训对象|企业参评要求|申报(?:企业|单位|主体)应具备的条件|条件标准(?=[：:]|$))[：:为]?"
    )
    stop = re.compile(r"(?:申报|申请|报名|提交)(?:时间|日期|流程|方式|程序|材料)|联系方式|管理部门|资助标准|扶持方式|"
                      r"奖励政策|激励政策|赛程安排|参与方式|咨询电话|组织架构")
    excluded = re.compile(r"不适用|不予支持|不支持|不属于.{0,8}(?:对象|范围)|排除对象")
    candidates = []
    for index, line in enumerate(lines):
        level, heading = policy_heading(line)
        if re.match(r"^\d{1,2}\s+培训对象", heading):
            level, heading = 1, heading.split(maxsplit=1)[1]
        if re.match(r"^(?:点击|长按|扫码|扫描).{0,20}(?:查看|了解)", heading):
            continue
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
        if remainder and not re.fullmatch(r"(?:[和及与、/]+(?:申报|申请|支持|扶持|资助|补贴|补助|参赛)?(?:条件|对象|范围|要求|方式|材料|标准|金额|额度))+", remainder):
            return heading
        found = []
        for following in lines[index + 1:]:
            next_level, next_heading = policy_heading(following)
            if "培训对象" in heading and re.match(r"^(?:\d{1,2}\s+|(?:课程|培训)(?:时间|安排|地点|地址))", next_heading):
                break
            numbered_item = level == 3 and re.match(r"^[（(]\d{1,2}[）)]", following)
            if not numbered_item and next_level is not None and next_level <= (1 if level is None else level):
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
        if re.match(r"参加.{0,140}赛事中获奖的创业(?:团队|组织)", text):
            return text
    applicants = [match[1] for line in lines if (match := re.match(
        r"^(符合条件的(?:个人|企业))请?前往.{1,40}提出申请", policy_heading(line)[1]))]
    if applicants:
        return "、".join(dict.fromkeys(applicants))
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
            eligible = [part for part in parts if not FUND_THRESHOLD.search(part) and not PRIZE_POOL.search(part)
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
    return distinct_rewards("；".join(found).replace("：；", "："))


def distinct_rewards(amounts):
    if "奖励内容：" not in amounts:
        return amounts
    parts = amounts.split("；")
    labeled = {part.removeprefix("奖励内容：") for part in parts if part.startswith("奖励内容：")}
    return "；".join(part for part in parts if part not in labeled)


def extraction_evidence(lines, values, published, source, pages=(), *, dates_only=False, as_of=None):
    evidence = {}
    title = values.get("政策名称") or ""
    deadline = values.get("申报截止时间")
    validity = values.get("政策有效性")
    amounts = values.get("资助金额/力度")
    page_ends = []
    page_parts = []
    for page in pages:
        text = "".join("".join(page).split())
        page_parts.append(text)
        page_ends.append((page_ends[-1] if page_ends else 0) + len(text))
    document = "".join(page_parts)

    def save(field, quote, label):
        location = source
        if document:
            positions = set()
            for fragment in quote.splitlines():
                text = "".join(fragment.split())
                offset = document.find(text)
                if text and offset >= 0:
                    positions.update(i for i, (start, end) in enumerate(zip([0, *page_ends], page_ends), 1)
                                     if offset < end and start < offset + len(text))
            if positions:
                location += " 第" + "、".join(map(str, sorted(positions))) + "页"
        evidence[field] = {"值": values[field], "来源": location, "原句": label + quote}

    def matches_deadline(parts):
        return cutoff(parts, published, title, use_headline=False) == deadline

    if validity and (extension := policy_extension(lines, title)):
        save("政策有效性", extension[1], "")
    if deadline and (tracks := track_deadlines(lines, published)) and max(d for d, _ in tracks.values()) == deadline:
        save("申报截止时间", "\n".join(line for _, line in tracks.values()), "")
    for i, line in enumerate(lines):
        if deadline and "申报截止时间" not in evidence and re.search(
                r"报名|申报|申请|截止|受理|征集|申领|提交|填报|参赛|参与出题|个人填写", line):
            sentences = [part.strip() for part in re.split(r"(?<=[。；;！？!?])", line) if part.strip()]
            for sentence in sentences:
                if matches_deadline([sentence]):
                    save("申报截止时间", sentence, "")
                    break
            if ("申报截止时间" not in evidence and i + 1 < len(lines)
                    and not matches_deadline([lines[i + 1]]) and matches_deadline(lines[i:i + 2])):
                save("申报截止时间", "\n".join(lines[i:i + 2]), "")
        if validity and "政策有效性" not in evidence and re.search(r"(?:本办法|本政策|本通知|实施期限|执行期限|起止时间|有效期|长期有效)", line):
            window = lines[i:i + 1]
            current = policy_validity(window, published, "", as_of=as_of, title=title)
            if not current and i + 1 < len(lines):
                window = lines[i:i + 2]
                current = policy_validity(window, published, "", as_of=as_of, title=title)
            if current == validity:
                save("政策有效性", "\n".join(window), "")
    if deadline and "申报截止时间" not in evidence and cutoff([], published, title) == deadline:
        save("申报截止时间", title, "标题：")
    if (validity and "政策有效性" not in evidence and "申报截止时间" in evidence
            and policy_validity([], published, deadline, as_of=as_of) == validity):
        date_quote = evidence["申报截止时间"]
        evidence["政策有效性"] = {"值": validity, "来源": date_quote["来源"], "原句": "按申报截止日推定：" + date_quote["原句"]}
    if amounts and not dates_only:
        fragments = list(dict.fromkeys(part.strip() for line in lines for part in re.split(r"(?<=[。；;！？!?])", line)
                                      if (found := extract_fund_tags([part])) and found in amounts))
        if fragments:
            save("资助金额/力度", "\n".join(fragments), "")
    return evidence


def compact_summary(summary):
    intro, separator, sections = summary.partition("\n\n")
    if not separator or "申报条件指标要求：" not in sections:
        return summary
    if len(intro) >= 32 and intro in sections.splitlines():
        intro = ""
    blocks = sections.split("\n\n")
    for i, block in enumerate(blocks):
        label, _, content = block.partition("\n")
        if not content or label.rstrip("：") not in CONTEST_SECTIONS:
            continue
        pattern = CONTEST_SECTIONS[label.rstrip("：")]
        requirements = blocks[0].splitlines()
        for j, line in enumerate(requirements):
            if pattern.fullmatch(line) and set(content.splitlines()).issubset(requirements[j + 1:]):
                requirements[j] = "\n" + label + "\n" + line
                blocks[0] = "\n".join(requirements)
                blocks[i] = ""
                break
    return "\n\n".join(filter(None, [intro, *blocks]))


def refresh_validity(values, locked, as_of):
    """按本次查询日期复算有明确依据的自动值，返回是否还需回查原件。"""
    if locked.intersection({"政策有效性", "政策发布时间"}) or values.get("政策类型") == LEARNING_ACTIVITY:
        return False
    title = values["政策名称"]
    published = values.get("政策发布时间") or ""
    evidence = values.get("_policy_evidence") or {}
    period = evidence.get("政策有效性")
    if period and period["值"] == values.get("政策有效性"):
        quote = period["原句"]
        if quote.startswith("按申报截止日推定："):
            deadline = values.get("申报截止时间")
            if "申报截止时间" in locked or not deadline or evidence.get("申报截止时间", {}).get("值") != deadline:
                return False
            current = policy_validity([], published, deadline, as_of=as_of)
        else:
            current = policy_validity(quote.splitlines(), published, "", as_of=as_of, title=title)
        if current and current != period["值"]:
            values["政策有效性"] = current
            values["_policy_evidence"] = evidence | {"政策有效性": period | {"值": current}}
        return "延长" in title and "有效期" in title and not policy_extension(quote.splitlines(), title)
    return (not values.get("申报截止时间") and not values.get("申报开始时间")
            and bool(re.search(r"有效期|办法|行动方案|指引|细则|规定", title)))


def archived_policy_values(db, conn, row, as_of):
    """补充旧记录的展示字段。只读取本条记录已校验的归档页，不执行采集或写库。"""
    values = dict(row["values"])
    locked = set(row.get("locked_fields") or ())
    if "政策摘要" not in locked and values.get("政策摘要"):
        values["政策摘要"] = compact_summary(values["政策摘要"])
    amount = values.get("资助金额/力度")
    if amount and "资助金额/力度" not in locked and (cleaned := distinct_rewards(amount)) != amount:
        values["资助金额/力度"] = cleaned
        old = values.get("_policy_evidence", {})
        if old.get("资助金额/力度", {}).get("值") == amount:
            values["_policy_evidence"] = old | {"资助金额/力度": old["资助金额/力度"] | {"值": cleaned}}
    title = values.get("政策名称") or ""
    deadline = values.get("申报截止时间")
    if "政策名称" in locked or not title or not row.get("source_url"):
        return values
    if (values.get("政策类型") == "大赛政策" and "政策类型" not in locked
            and "颠覆性技术创新" in title and not re.search(CONTEST_KEYWORDS, title)):
        values["政策类型"] = policy_type(title)
        if "分类" not in locked and values.get("分类") == "大赛政策":
            values["分类"] = values["政策类型"]
    check_period = refresh_validity(values, locked, as_of)
    evidence = values.get("_policy_evidence") or {}
    old_cutoff = evidence.get("申报截止时间") or {}
    sentence = old_cutoff.get("原句") or ""
    recheck_deadline = (deadline and deadline == old_cutoff.get("值")
                        and not locked.intersection({"申报截止时间", "政策发布时间"})
                        and (ELIGIBILITY_DATE.search(sentence)
                             or deadline == "长期" and sentence and cutoff(sentence.splitlines(), "") != "长期"))
    prize_pool = (values.get("政策类型") == "大赛政策" and PRIZE_POOL.search(amount or "")
                  and not locked.intersection({"资助金额/力度", "政策摘要"}))
    course = (values.get("政策类型") == LEARNING_ACTIVITY and COURSE_PROJECT.search(title) and not learning_title_candidate(title)
              and not deadline and not locked.intersection({"政策类型", "申报截止时间", "政策发布时间"}))
    contest = (values.get("政策类型") == "大赛政策" and re.search(r"延长报名|报名(?:时间|截止)|报名延期", title)
               and not locked.intersection({"申报截止时间", "政策发布时间", "政策摘要"}))
    quote = deadline and "申报截止时间" not in evidence and "申报截止时间" not in locked
    host = urlsplit(row["source_url"]).hostname
    signature = not values.get("发布部门") and "发布部门" not in locked and host in {
        "jw.dhu.edu.cn", "cqc-admin.yeeol.com"}
    training = values.get("政策类型") == LEARNING_ACTIVITY and "培训时间" in (values.get("政策摘要") or "")
    audience = "支持对象" not in locked and (
        (host == LEYE_HOST or training) and not values.get("支持对象")
        or values.get("支持对象") == "参赛对象及条件"
        or host == "mp.weixin.qq.com" and (values.get("支持对象") or "").startswith("乐业上海 • 政策"))
    funds = "资助金额/力度" not in locked and (
        host == LEYE_HOST and not amount and "担保贷款" in title
        or amount and "奖金" in amount and amount.endswith("："))
    bad_summary = "政策摘要" not in locked and is_summary_label(values.get("政策摘要") or "")
    pending_contest = values.get("政策类型") == "大赛政策" and not deadline and "政策摘要" not in locked
    if not (course or contest or quote or signature or check_period or prize_pool or recheck_deadline
            or audience or funds or bad_summary or pending_contest or training):
        return values
    file = conn.execute(select(attachments.c.relative_path, attachments.c.sha256, attachments.c.filename).where(
        attachments.c.kind == "policies", attachments.c.record_id == row["id"],
        attachments.c.source_url == row["source_url"], attachments.c.role.in_(("page_html", "policy_reprint", "contest_reprint")),
        attachments.c.fetch_status == "downloaded").order_by(attachments.c.id.desc()).limit(1)).first()
    if not file or not file.sha256:
        return values
    published = values.get("政策发布时间") or ""
    try:
        path = original_path(db, file.relative_path)
        if not path or path.stat().st_size > db.config["attachments"]["max_bytes"]:
            return values
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != file.sha256:
            return values
        collector = PolicyCollector(SimpleNamespace(db=db, config=db.config["sources"]["shanghai_policies"], options={}))
        heading, article, _, _ = collector.parts(row["source_url"], raw, published)
        article = article.select_one(".news_text") or article
        lines = policy_lines(article)
        if resolve_title(heading, article, lines) != title:
            return values
    except (ValueError, OSError):
        return values
    if signature and (department := publisher(lines, title)):
        values["发布部门"] = department
    if audience and (people := extract_support_tags(lines)):
        values["支持对象"] = people
    if training and "政策摘要" not in locked:
        summary = values["政策摘要"]
        for item in learning_agenda(lines):
            first, separator, _ = item.partition("\n")
            if separator and item not in summary:
                summary = summary.replace(first, item, 1)
        values["政策摘要"] = summary
    if funds and (updated := extract_fund_tags(lines)):
        values["资助金额/力度"] = updated
    if bad_summary:
        values["政策摘要"] = build_summary(policy_outline(article, lines)[1], lines, title)
    if pending_contest:
        values["政策摘要"] = registration_summary(values.get("政策摘要") or "", lines)
    if check_period and (validity := policy_validity(lines, published, "", as_of=as_of, title=title)):
        values["政策有效性"] = validity
    if prize_pool and (awards := [line for line in lines if PRIZE_POOL.search(line) and AMOUNT.search(line)]):
        values["资助金额/力度"] = extract_fund_tags(lines) or None
        summary = values.get("政策摘要") or ""
        if missing := [line for line in awards if line not in summary]:
            values["政策摘要"] = (summary + "\n\n赛事奖励与扶持：\n" + "\n".join(missing)).strip()
    tracks = track_deadlines(lines, published) if contest else {}
    if course or tracks:
        end = cutoff(lines, published, title)
        if course:
            values["政策类型"] = policy_type(title)
            if "分类" not in locked and values.get("分类") == LEARNING_ACTIVITY:
                values["分类"] = values["政策类型"]
        dates = {d for d, _ in tracks.values()}
        if dates and (end != max(dates) or deadline and deadline not in dates):
            return values
        if dates:
            values["政策摘要"] = track_summary(values.get("政策摘要") or "", tracks)
        if end:
            values["申报截止时间"] = end
            if "政策有效性" not in locked:
                values["政策有效性"] = policy_validity(lines, published, end, as_of=as_of, title=title)
    if recheck_deadline:
        end = cutoff(lines, published, title)
        values["申报截止时间"] = end or None
        if end != deadline and "政策摘要" not in locked:
            suffix = f"\n\n申报截止日：{deadline}。"
            summary = values.get("政策摘要") or ""
            if summary.endswith(suffix):
                values["政策摘要"] = summary.removesuffix(suffix) + (f"\n\n申报截止日：{end}。" if end and end != "长期" else "")
        if "申报开始时间" not in locked and (not values.get("申报开始时间")
                or values["申报开始时间"] in dates_in(sentence, published)):
            values["申报开始时间"] = application_start(lines, published, end) or None
        evidence = dict(evidence)
        evidence.pop("申报截止时间", None)
        if "政策有效性" not in locked and evidence.get("政策有效性", {}).get("原句", "").startswith("按申报截止日推定："):
            values["政策有效性"] = policy_validity(lines, published, end, as_of=as_of, title=title)
            evidence.pop("政策有效性")
    if quote or course or tracks or check_period or prize_pool or funds or recheck_deadline:
        quotes = extraction_evidence(lines, values, published, file.filename, dates_only=not (prize_pool or funds), as_of=as_of)
        values["_policy_evidence"] = evidence | quotes
    return values


def policy_type(title):
    if re.search(CONTEST_KEYWORDS, title):
        return "大赛政策"
    if re.search(r"人才|专家|博士后|创业培训|创业见习|继续教育|技能提升", title):
        return "人才政策"
    if re.search(r"资质|认定|科技型中小企业评价|创新型、专精特新|高新技术企业|小巨人|企业技术中心", title):
        return "资质认定"
    return "扶持政策"


def learning_agenda(lines):
    details = []
    headings = [re.sub(r"^(时|地)\s+(间|点)(?=\s*[：:]|$)", r"\1\2", policy_heading(line)[1]) for line in lines]
    for index, heading in enumerate(headings):
        match = LEARNING_DETAILS.match(heading)
        if not match:
            continue
        next_index = index + 1
        if match.end() == len(heading):
            if next_index == len(lines) or LEARNING_DETAILS.match(headings[next_index]):
                continue
            heading = heading.rstrip("：: ") + "：" + headings[next_index]
            next_index += 1
        if re.match(r"^(?:培训|上课|课程)(?:时间|日期)", heading):
            for following in headings[next_index:]:
                if not re.match(r"^(?:20\d{2}年)?\d{1,2}月\d{1,2}日", following):
                    break
                heading += "\n" + following
        details.append(heading)
    return list(dict.fromkeys(details))


def learning_registration(agenda):
    return [item[match.start():] for item in agenda if (match := LEARNING_REGISTRATION.search(item))]


def is_selection_result(title, lines):
    if "关于设立" in title and is_base_designation(title, "\n".join(lines)):
        return True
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


def is_summary_label(line):
    if "\n" in line:
        return False
    return (re.search(r"\.(?:docx?|xlsx?|pdf|zip|rar|pptx?|wps)$", line, re.I)
            or re.fullmatch(r"《[^》]+》已经市政府同意，现印发给你们，请认真按照执行。?", line)
            or re.fullmatch(r"(?:中共)?上海市[^，。；：]{2,40}(?:局|办公室|委员会|政府)", line)
            or len(line) <= 42 and HEADING.match(line) and not re.search(r"[，。；：:]", line))


def build_summary(raw_summary, lines, title):
    if raw_summary:
        return raw_summary.strip()
    fallback = ""
    for line in lines:
        if (len(line) < 20 or line == title or f"《{line}》" in title or line.startswith(("http", "附件"))
                or line.endswith(("：", ":")) or is_summary_label(line)):
            continue
        if not line.startswith(("各有关", "各区", "各高校", "各单位", "为深入", "近期，", "日前，")) and not HEADING.match(line):
            return line.strip()
        fallback = fallback or line
    return (fallback or next((line for line in lines if "现印发给你们" in line), title)).strip()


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
            match = re.match(r"^(?:征集范围|参赛范围|(?:(?:初创|成长)(?:企业)?|(?:国有企业)?创新|企业|创业|团队|创客)组)"
                             r"(?:\s*[：:]\s*|$)", heading)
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
    "赛事奖励与扶持": re.compile(r"^(?:大赛(?:奖项|扶持措施)|奖项(?:设置|安排|名额)?|奖励(?:政策|标准|设置|办法|机制|措施)?|奖金(?:设置|及奖项)|"
                                  r"赛事(?:奖励|权益|支持)|参赛权益|激励(?:措施|政策)|扶持(?:政策|措施|支持)|"
                                  r"支持(?:政策|措施)|奖励与(?:支持|服务)|政策支持(?:与赛事服务)?|赋能举措|"
                                  r"参与大赛[，,]\s*您将有机会获得)(?:\s*[：:]\s*|$)"),
}
CONTEST_SECTION_END = re.compile(
    r"^(?:参赛(?:条件|对象|要求|资格|流程|方式)|报名(?:方式|时间|须知|要求|条件|流程|渠道)|征集范围|"
    r"(?:赛事|赛程|时间|组织)安排|赛事流程|评审|联系方式|咨询|其他事项|附件)"
)


def registration_summary(summary, lines):
    for heading, detail in zip(lines, lines[1:]):
        if re.fullmatch(r"(?:参赛)?报名阶段[：:]?", policy_heading(heading)[1]):
            match = re.fullmatch(r"时间[：:]\s*((?:20\d{2}年)?\d{1,2}月[上中下]旬(?:[至—-](?:20\d{2}年)?\d{1,2}月[上中下]旬)?)。?", detail)
            if match and match[1] not in summary:
                return f"{summary}\n\n报名时间：{match[1]}".strip()
    return summary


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
            elif (PRIZE_POOL.search(heading) and AMOUNT.search(heading)
                  or re.match(r"^(?:进入决赛|获奖项目|对.{0,20}(?:获奖|晋级|入围)).{0,38}(?:奖励|奖金|扶持|支持|资助)", heading)):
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
                  and item.filename.lower().endswith((".pdf", ".doc", ".docx"))]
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


def reprint_copy_key(url, title, lines, published):
    keys = policy_aliases(url, title, lines, published)
    document = next((key for key in keys if key.startswith("policy-url:")), "")
    body = next((key for key in keys if key.startswith("policy-body:")), "")
    if document and body:
        return "policy-reprint-copy:" + digest([document, body])
    return ""


def signed_cloud_copy(url, title, full_title, article, content, published):
    """Recognize an omitted issuer only for the same document and signed text."""
    issuer = full_title.removesuffix(title)
    if not title.startswith("关于") or issuer == full_title or not SIGNED_PUBLISHER.fullmatch(issuer):
        return ""
    lines = policy_lines(article)
    if publisher(lines) != issuer:
        return ""
    copy = policy_lines(BeautifulSoup(content, "lxml"))
    official_text = re.sub(r"\s+", "", "".join(lines))
    copy_text = re.sub(r"\s+", "", "".join(copy))
    # The cloud feed sometimes decodes the '+' in 互联网+ as a space.
    if copy_text not in (official_text, official_text.replace("互联网+", "互联网")):
        return ""
    return reprint_copy_key(url, title, copy, original_date(copy, published))


DECORATIVE_IMAGE = re.compile(r"(?:报名|注册|联系|咨询|入群|关注|微信|公众号|附件下载|下载附件)?二维码|"
                              r"(?:长按|扫码)(?:识别|关注|报名|进群)|(?:公众号|机构|网站|园区)?(?:头像|标识|logo)|"
                              r"(?:顶部|底部|网站|宣传|广告)横幅|分享图标|装饰图|分隔线|(?:活动|会议|参赛|现场)(?:合影|照片)", re.I)


def policy_images(url, article, title):
    images = {}
    wechat = bool(wechat_article_url(url))
    footer = False
    for node in article.find_all(["img", "p"] if wechat else ["img"]):
        if node.name == "p":
            if images and re.fullmatch(r"(?:图文)?来源\s*[：:]\s*[^。；]{1,40}", text_of(node)):
                footer = True
            continue
        target = link(url, node.get("data-src") or node.get("src"))
        if not target or re.search(r"logo|icon|qrcode|qr_code|share|avatar", urlsplit(target).path, re.I):
            continue
        labels = (clean(node.get(attr)).replace(" ", "") for attr in ("alt", "title", "aria-label"))
        if node.find_parent("footer") or any(DECORATIVE_IMAGE.fullmatch(label) for label in labels if label):
            continue
        width, height = str(node.get("width") or ""), str(node.get("height") or "")
        if wechat:
            width = str(node.get("data-w") or width)
            ratio = str(node.get("data-ratio") or "")
            if width.isdigit() and re.fullmatch(r"\d+(?:\.\d+)?", ratio):
                actual_height = int(width) * float(ratio)
                if actual_height < 150 or (footer and float(ratio) < 2):
                    continue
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



class PolicyCollector(NoticeCollector):
    cap_option = "max_policies"
    record_kinds = ("policies",)

    def __init__(self, context):
        super().__init__(context)
        self.startup_events = {}
        self.industry_posts = {}
        self.dipa_primary_pages = {}
        self._calendar_documents = {}
        self._missing_originals = None
        self._deferred_originals = set()

    def in_scope(self, title, published="", *, metadata=None, lines=(), url=""):
        scope = self.config.get("collection_scope")
        if not scope:
            return True
        year = policy_year(published, title)
        if year and year < scope["from_year"]:
            return False
        info = metadata or {}
        district = scope["district"]
        area = str(info.get("area") or info.get("areaFilter") or "").strip()
        if area and (re.search(r"[省市区县]$", area) or OTHER_REGION.fullmatch(area) or SH_DISTRICT.fullmatch(area)) and (
                area not in ("上海市", district, "上海市" + district, district.removesuffix("区"))):
            return False
        if urlsplit(url).hostname == WUHAN_POLICY_HOST:
            return False
        if outside_policy_area(title + "\n" + str(info.get("department") or ""), district):
            return False
        # An event venue in a separate clause does not restrict applicants' registration.
        for line in (part.strip() for text in lines for part in re.split(r"[，,。；;]", text)):
            if (re.search(r"(?:须|应(?!用)|限|仅|注册地|注册登记地|工商注册|纳税地|注册在|注册于|面向).{0,18}(?:区|市|省)(?:内|注册|登记|辖区|的企业|范围|$)"
                          r"|在.{2,12}[区市省](?:内|依法)?(?:注册|登记)", line)
                    or re.fullmatch(r".{2,22}(?:人民政府|科学技术委员会|科学技术局|人力资源和社会保障局)", line)):
                # Joint calls may explicitly accept entities registered in Shanghai and other provinces.
                eligible = REGION_LIST.sub(lambda m: "上海市" if "上海市" in m[0] else m[0], line)
                if outside_policy_area(eligible, district):
                    # A citywide call can route different districts to different submission offices.
                    if (re.search(r"报(?:送)?(?:至)?.{2,10}区受理点", line)
                            and any("市级受理点" in part for part in lines)):
                        continue
                    return False
        return True

    def listing_links(self, url, page, listing):
        for target, published in super().listing_links(url, page, listing):
            if listing.get("type") == "leye_putuo":
                if target.split("?")[0] != url.split("?")[0] or not re.fullmatch(r"id=\d+", urlsplit(target).query):
                    continue
            yield target, published

    def wechat_html(self, url, identity):
        # Public articles often include the entire body before any client scripts run.
        try:
            raw = self.fetch(url, follow_redirects=False, cache_response=False, fail_fast_connect=True)
        except FetchError as exc:
            if exc.status in {403, 404, 410, 429}:
                raise
            reason = str(exc)
        else:
            page = BeautifulSoup(raw, "lxml")
            canonical = page.select_one('head meta[property="og:url"]') or page.select_one('head link[rel="canonical"]')
            address = (canonical.get("content") or canonical.get("href")) if canonical else ""
            if (wechat_article_url(address, include_checksum=False) == identity
                    and wechat_article_url(self.response_url, include_checksum=False) == identity
                    and text_of(page.select_one("#activity-name"))
                    and text_of(page.select_one("#js_name"))
                    and first_nonempty(page, "#js_content", allow_images=True) is not None):
                self.ctx.log("info", "已从原链接读取并核实微信公开文章", url)
                return raw
            reason = "未核实原文章地址、标题、公众号或正文"
        self.ctx.heartbeat()
        self.ctx.log("info", f"微信原链接直读未成功（{reason}），尝试浏览器加载", url)
        try:
            return self._js_browser().fetch_html(url).encode("utf-8")
        except RuntimeError as exc:
            raise RuntimeError(f"原链接直读失败（{reason}），{exc}") from exc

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
        wechat = wechat_article_url(url, include_checksum=False)
        if url == OPC_URL:
            raw = self._js_browser().fetch_html(url).encode("utf-8")
        elif wechat:
            raw = self.wechat_html(url, wechat)
        elif url.startswith(startup_sh.SITE + "/cyds/"):
            browser = self._js_browser()
            capture = partial(startup_sh.capture_topics, self) if url in self.startup_events else None
            try:
                raw = browser.fetch_html(url, capture=capture).encode("utf-8")
            except StartupReturnError:
                self.ctx.heartbeat()
                self.ctx.log("warning", "赛事官网回调未返回原详情页，重新打开详情页一次", url)
                browser.close()
                raw = browser.fetch_html(url, capture=capture).encode("utf-8")
        else:
            return super().article_html(url)
        if wechat in self.industry_posts:
            self.snapshot(url, digest(["rendered", wechat]), raw, industry_wechat.SNAPSHOT_TYPE, 200)
        elif "wechat_links" not in self.options:
            self.snapshot(url, digest(["rendered", url]), raw, "text/html", 200)
        return raw

    def detail_selectors(self, url):
        selectors = super().detail_selectors(url)
        host = urlsplit(url).hostname or ""
        if host == LEYE_HOST:
            return selectors | {"title": ".panel-heading .panel-title", "article": ".panel-body",
                                "published": ".panel-heading .publish-time"}
        if links := POLICY_DOCUMENT_LINKS.get(host.removeprefix("www.")):
            selectors = selectors | {"document_attachments": links}
        if host in {"sipa.sh.gov.cn", "sww.sh.gov.cn", "www.shanghai.gov.cn"}:
            selectors = selectors | {
                "title_exclude": ".dropdown, .dropdown-menu, #ivs_title > small, #ivs_title > p, #ivs_title #myList, #ivs_title .zihao",
            }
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
        if wechat_article_url(url):
            title, article, published, originals = super().parts(url, raw, listing_date, selectors=selectors | {
                "title": "#activity-name", "article": "#js_content", "published": "#publish_time",
            })
            document = article.find_parent("html")
            if document and text_of(document.select_one("#js_name")) == industry_wechat.ACCOUNT:
                industry_wechat.clean_body(article)
                originals = archived_originals(url, title, article, raw, selectors["attachment"])
                identity = (industry_wechat.short_link_identity(document) if urlsplit(url).path.startswith("/s/")
                            else wechat_article_url(url, include_checksum=False))
                if identity:
                    originals = (replace(originals[0], identity_url=identity), *originals[1:])
            if not published and document:
                stamps = {match[1] for script in document.select("script:not([src])")
                          for match in WECHAT_CREATE_TIME.finditer(script.string or "")}
                if len(stamps) == 1:
                    published = datetime.fromtimestamp(int(stamps.pop()), ZoneInfo("Asia/Shanghai")).date().isoformat()
            return title, article, published, originals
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
        if "wechat_links" in self.options:
            self.collect_wechat(wechat_batch(self.options["wechat_links"]))
            return
        attempted = super().collect()
        cloud_cfg = self.config.get("ssme_cloud") or {}
        if not self.options.get("replay_cache") and cloud_cfg.get("enabled"):
            self.collect_ssme_cloud(cloud_cfg, attempted=attempted)
            if cloud_cfg.get("calendar_url") and not self.options.get(self.cap_option):
                self.collect_public_calendar()
            if self._deferred_originals:
                self.ctx.log("info", f"企业服务云及月历跳过 {len(self._deferred_originals)} 个近期失效的原文地址"
                             "（24 小时内返回过 404，全量采集可立即重试）")
        self.supplement_documents()

    def collect_public_calendar(self):
        month = local_date()[:7]
        table = records["policies"]
        with self.ctx.db.engine.connect() as conn:
            existing = list(conn.execute(select(table.c.source_url, table.c["values"]).where(
                ~table.c.unique_key.startswith("policy-calendar:"))))
        known = {url.replace("https://www.", "https://", 1) for url, _ in existing if url}
        for kind in ("政策", "活动"):
            self.collect_calendar_section(kind, month, existing, known)

    def collect_calendar_section(self, kind, month, existing, known):
        endpoint = self.config["ssme_cloud"]["calendar_url"]
        seen = set()
        seen_pages = set()
        limit = self.options.get("policy_page_limit") or 50
        for page in range(1, limit + 1):
            try:
                raw = self.fetch(endpoint, params=dict(title="", type=kind, startTime="", endTime="",
                    tagIds="", pageSize=999, pageNum=page, asc="", desc="endTime", key="", display="true"),
                    cache_response=False)
                data = json.loads(raw)
                result = data["result"]
                items, total = result["list"], int(result["pagedInfo"]["total"])
                size = int(result["pagedInfo"].get("pageSize", 999))
                if data["status"] != 200 or not isinstance(items, list) or (not items and total) or size <= 0:
                    raise ValueError("月历列表格式异常")
            except Cancelled:
                raise
            except (ValueError, TypeError, KeyError, FetchError) as exc:
                self.ctx.failure(f"企业服务月历{kind}读取失败：{exc}", endpoint)
                return
            page_key = digest([i.get("id") for i in items if isinstance(i, dict)])
            if page_key in seen_pages:
                self.ctx.partial = True
                self.ctx.log("warning", f"企业服务月历{kind}分页返回重复内容，已停止该栏目", endpoint)
                break
            seen_pages.add(page_key)
            for item in items:
                self.ctx.heartbeat()
                try:
                    if not isinstance(item, dict) or item.get("type") != kind or item.get("display") is not True:
                        continue
                    number = str(item["id"])
                    title = clean(item["title"])
                    if not number.isdigit() or not title or number in seen:
                        continue
                    tags = {tag["tagName"] for group in item.get("tagList") or [] for tag in group["tagList"]}
                    areas = {tag["tagName"] for group in item.get("tagList") or [] if group["type"] == "举办地区"
                             for tag in group["tagList"]}
                    if areas - {"市级", "上海市", "普陀区"}:
                        continue
                    start, end = (date.fromisoformat(item[field][:10]).isoformat() for field in ("startTime", "endTime"))
                    if start > end or not self.in_scope(title, start):
                        continue
                    enroll = ("", "")
                    if kind == "活动":
                        enroll = tuple(date.fromisoformat(item[f][:10]).isoformat()
                                       if item.get(f) and not item[f].startswith("0000-") else ""
                                       for f in ("enrollStartTime", "enrollEndTime"))
                    if not (start[:7] <= month <= end[:7]
                            or (enroll[0] or enroll[1])[:7] <= month <= (enroll[1] or enroll[0])[:7]
                            or "全年申报" in tags and start[:4] <= month[:4] <= end[:4]):
                        continue
                    seen.add(number)
                    if kind == "活动" or tags & {"预测", "全年申报"}:
                        self.ctx.emit(self.calendar_section_card(item, title, tags, start, end, enroll))
                        continue
                    target = (item.get("link") or "").strip()
                    if target == OPC_URL:
                        for url, values in existing:
                            if url == target and values.get("申报截止时间") == end and not values.get("申报开始时间"):
                                self.ctx.emit(Entry("policies", target, {
                                    "政策名称": values["政策名称"], "申报开始时间": start,
                                }, target, policy_document_update=True, policy_reprint=True))
                    if target and target.replace("https://www.", "https://", 1) in known:
                        continue
                    if any(len(title) >= 6 and title in v.get("政策名称", "") and v.get("申报截止时间") == end
                           for _, v in existing):
                        continue
                    for entry in self.calendar_entries(number, title, target, start, end, tags, item):
                        values = entry.values
                        if (values.get("申报截止时间") or end) == end and (values.get("申报开始时间") or start) == start:
                            if not values.get("申报截止时间"):
                                evidence = {"值": end, "来源": CALENDAR_PAGE, "原句": f"{title}：{start} 至 {end}"}
                                entry = replace(entry, policy_evidence=(entry.policy_evidence or {}) | {"申报截止时间": evidence})
                            values.update({"申报开始时间": start, "申报截止时间": end})
                        self.ctx.emit(entry)
                        if target:
                            known.add(target.replace("https://www.", "https://", 1))
                except Cancelled:
                    raise
                except Exception as exc:
                    self.ctx.failure(f"企业服务月历条目 {item.get('id', '')} 采集失败：{exc}", endpoint)
            if page * size >= total:
                break
        else:
            self.ctx.partial = True
            self.ctx.log("warning", f"企业服务月历{kind}达到本次 {limit} 页上限，仍有后续页面", endpoint)
        self.ctx.log("info", f"企业服务月历 {month} · {kind} {len(seen)} 项（含已收录）", CALENDAR_PAGE)

    def calendar_section_card(self, item, title, tags, start, end, enroll):
        activity = item["type"] == "活动"
        forecast = "预测" in tags
        number = str(item["id"])
        source = CALENDAR_DETAIL_PREFIX + number
        section = "益企活动" if activity else "政策申报"
        if forecast:
            section += " · 预测"
        elif not activity:
            section += " · 全年申报"
        lines = [section, title]
        if activity:
            lines.append(f"活动时间：{item['startTime'][:16]} 至 {item['endTime'][:16]}")
            start, end = enroll
            if start or end:
                lines.append(f"报名时间：{start or '未注明'} 至 {end or '未注明'}")
            if item.get("address"):
                lines.append("活动地点：" + clean(item["address"]))
        else:
            lines.append(f"月历时间：{start} 至 {end}")
        if forecast or ("全年申报" in tags and re.search(r"分批|截止|月(?:申报|申请|受理)", title)):
            lines.append("预测时间仅供参考，以正式通知为准。" if forecast else "分批受理，以各批通知为准。")
            start = end = ""
        for field, label in (("link", "原文"), ("signupLink", "报名链接")):
            url = (item.get(field) or "").strip()
            if url.startswith(("https://", "http://")):
                lines.append(label + "：" + url)
        return self.calendar_card(item, title, tags, source, start, end, "\n".join(lines),
                                  section, activity=activity)

    def calendar_document(self, doc_id):
        # The same lookup supplies both extraction and the archived calendar card.
        if doc_id not in self._calendar_documents:
            self._calendar_documents[doc_id] = None
            raw = self.fetch(self.config["ssme_cloud"]["url"], json_body={"id": doc_id}, cache_response=False)
            rows = cloud_response(raw)["dataList"]
            if len(rows) == 1 and isinstance(rows[0], dict) and rows[0].get("id") == doc_id:
                self._calendar_documents[doc_id] = rows[0]
        return self._calendar_documents[doc_id]

    def calendar_entries(self, number, title, target, start, end, tags, item=None):
        detail = CLOUD_DETAIL.fullmatch(target)
        files = []
        failure = ""
        try:
            if detail and not target.startswith(CLOUD_MOBILE):
                if row := self.calendar_document(detail[1]):
                    if not self.in_scope(row.get("name") or "", str(row.get("publishTime") or ""), metadata=row):
                        return
                    entries = list(self.cloud_entries(row, "calendar")) if title in row.get("name", "") else []
                    if entries:
                        yield from entries
                        return
            elif MINISTRY_NOTICE.fullmatch(target):
                raw = self.fetch(target, follow_redirects=False, cache_response=False)
                doc = BeautifulSoup(raw, "lxml")
                for anchor in doc.select("a[href]"):
                    name = text_of(anchor)
                    if (name.endswith(".pdf") and title.split("（")[0] in name
                            and re.fullmatch(r"/portal/news/downloadFile\?id=\d+&linkId=" + target.split("=")[1], anchor["href"])):
                        files.append(Original("policy_attachment", link(target, anchor["href"]), clean_filename(name)))
            elif (re.fullmatch(r"https://(?:www\.)?(?:shanghai\.gov\.cn|[a-z]+\.sh\.gov\.cn)/[\w./-]+", target)
                  and not self.recent_missing_original(target)):
                raw = self.fetch(target, follow_redirects=False, cache_if=lambda _: False)
                entries = list(self.entries(target, raw, ""))
                if entries and title.strip("“”") in entries[0].values["政策名称"]:
                    yield from entries
                    return
        except (FetchError, ValueError) as exc:
            failure = str(exc)
        # Card dates describe the application window, never the publication date.
        parts = urlsplit(target)
        source = target if parts.scheme == "https" and parts.netloc == parts.hostname and host_allowed(
            parts.hostname or "", self.http["source_hosts"][self.ctx.source_id]) else CALENDAR_PAGE
        period = f"月历申报时间：{start} 至 {end}"
        summary = f"{title}。{period}。申报条件及材料请核对原文。"
        item = item or dict(id=number, type="政策", link=target)
        card = self.calendar_card(item, title, tags, source, start, end, summary, "月历卡片，原文待核对", files)
        if failure:
            if "<h2>关联文件正文</h2>".encode() in card.attachments[0].content:
                self.ctx.log("info", f"月历《{title}》原站未取得（{failure}），已归档服务云关联正文", target)
            else:
                self.ctx.log("warning", f"月历《{title}》原站未取得（{failure}），未找到服务云关联正文", target)
        yield card

    def calendar_archive(self, item, title, tags, summary, source, key, start, end):
        cfg = self.config["ssme_cloud"]
        number = str(item["id"])
        page = CALENDAR_DETAIL_PREFIX + number
        parts = ['<!doctype html><html lang="zh-CN"><meta charset="utf-8">',
                 '<meta name="viewport" content="width=device-width, initial-scale=1">',
                 '<style>body{max-width:48rem;margin:2rem auto;padding:0 1rem;line-height:1.8;'
                 'overflow-wrap:anywhere;color:#203449}a,h2{color:#165796}p{white-space:pre-wrap}</style>',
                 f'<title>{escape(title)}</title><body><h1>{escape(title)}</h1>',
                 f'<p>上海市企业服务云 · 益企政策服务月历　{escape("、".join(sorted(tags)))}</p>']
        for line in summary.splitlines():
            if line != title and not line.startswith(("原文：", "报名链接：")):
                parts.append(f"<p>{escape(line)}</p>")

        def body(raw, heading):
            doc = BeautifulSoup(str(raw or ""), "lxml")
            for node in doc.select("style,script,iframe,template"):
                node.decompose()
            text = doc.get_text("\n", strip=True)
            if text:
                parts.append(f"<h2>{heading}</h2><p>{escape(text)}</p>")
            return bool(text)

        try:
            endpoint = cfg["calendar_url"].rsplit("/", 1)[0] + "/" + number
            data = json.loads(self.fetch(endpoint, cache_response=False))
            detail = data.get("result") if isinstance(data, dict) and data.get("status") == 200 else None
            if (isinstance(detail, dict) and str(detail.get("id")) == number and detail.get("display") is True
                    and detail.get("type") == item["type"] and clean(detail.get("title") or "") == title
                    and all(not item.get(k) or item[k] == detail.get(k) for k in ("startTime", "endTime"))):
                item = item | {k: v for k, v in detail.items() if v}
        except (FetchError, ValueError) as exc:
            self.ctx.log("warning", f"月历《{title}》详情读取失败：{exc}", page)
        for field, label in (("organizer", "主办单位"), ("infoSource", "信息来源"),
                             ("contacts", "联系人"), ("contactMode", "联系方式"), ("address", "地点")):
            value = str(item.get(field) or "").strip()
            if value and value not in summary:
                parts.append(f"<p>{label}：{escape(value)}</p>")
        full = body(item.get("description"), "月历详情")
        target = (item.get("link") or "").strip()
        notice = None
        if item["type"] == "政策" and (not target or source == target):
            with self.ctx.db.engine.connect() as conn:
                notice = calendar_notice(conn, cfg["url"], title, start, end, target)
            if notice:
                target = CLOUD_MOBILE + str(notice["id"])
        linked_policy = item["type"] == "政策" and is_calendar_policy_link(target)
        primary = target if linked_policy else (page if source == CALENDAR_PAGE else source)
        links = [(page, "查看月历时间卡片" if linked_policy else "查看月历详情"),
                 (target or source, "月历关联页面"), (item.get("signupLink"), "报名入口")]
        if linked_policy:
            parts.append(f'<p><a href="{escape(target)}">查看关联政策详情</a></p>')
        match = CLOUD_DETAIL.fullmatch(target)
        if match:
            try:
                if row := notice or self.calendar_document(match[1]):
                    parts.append('<h2>月历关联文件</h2><p>仅供参考，申报时间及条件以本期正式通知为准。</p>')
                    for field in ("name", "publishTime", "department"):
                        if row.get(field):
                            parts.append(f"<p>{escape(str(row[field]))}</p>")
                    full |= body(row.get("content"), "关联文件正文")
                    links.append((row.get("originalURL"), "查看关联文件原文"))
                    for key, label in (("contentAttachment", "关联正文文件"), ("attachments", "关联附件")):
                        for file in row.get(key) or ():
                            if isinstance(file, dict):
                                name = file.get("fileName") or file.get("name") or ""
                                links.append((file.get("filePath") or file.get("url"), f"{label}（在线） {name}"))
            except (FetchError, ValueError) as exc:
                self.ctx.log("warning", f"月历《{title}》关联文件读取失败：{exc}", target)
        if not full:
            # Never downgrade a matching archived detail to a list card on a temporary outage.
            table = records["policies"]
            with self.ctx.db.engine.connect() as conn:
                previous = conn.execute(select(attachments.c.relative_path, attachments.c.sha256, table.c["values"])
                    .join(table, table.c.id == attachments.c.record_id).where(
                        table.c.unique_key == key, attachments.c.kind == "policies",
                        attachments.c.identity == f"policy_reprint:{source}")).first()
            if previous and previous[2].get("政策摘要") == summary and previous[2].get("政策名称") == title:
                path = original_path(self.ctx.db, previous.relative_path)
                if archive_matches(path, previous.sha256):
                    old = path.read_bytes()
                    if any(marker.encode() in old for marker in ("<h2>月历详情", "<h2>关联文件正文")):
                        return old, primary
            parts.append("<p>未取得详细正文，请核对页面链接或随附文件。</p>")
        seen = {target} if linked_policy else set()
        for url, label in links:
            url = str(url or "").strip()
            if url not in seen and re.fullmatch(r'https?://[^\s<>"\\]+', url):
                parts.append(f'<p><a href="{escape(url)}">{escape(label)}</a></p>')
                seen.add(url)
        return "\n".join(parts + ["</body></html>"]).encode(), primary

    def calendar_card(self, item, title, tags, source, start, end, summary, status, files=(), *, activity=False):
        number = str(item["id"])
        key = ("policy-calendar:activity:" if activity else "policy-calendar:") + number
        name = clean_filename(title + "-企业服务月历.html")
        html, primary = self.calendar_archive(item, title, tags, summary, source, key, start, end)
        # Keep the calendar identity so refreshing a legacy card replaces its single HTML file.
        card = Original("policy_reprint", primary, name, html, identity_url=source)
        return Entry("policies", key, {
            "政策名称": title, "政策类型": LEARNING_ACTIVITY if activity else policy_type(title),
            "所属区域": "普陀区" if "普陀区" in tags else "上海市",
            "政策摘要": summary, "申报开始时间": start, "申报截止时间": end,
            "政策有效性": policy_validity([], "", end, title=title) if end and not activity else None,
            "来源": CALENDAR_SOURCE, "政策附件": "、".join(f.filename for f in files) or "无",
            "标题": title, "标签": "、".join(sorted(tags)), "上传人": "公开来源采集", "状态": status,
            "文件信息": f"{name}（HTML，{len(html)} 字节）",
        }, primary, attachments=(card, *files), policy_reprint=True,
            policy_evidence={"申报截止时间": {"值": end, "来源": name, "原句": f"{start} 至 {end}"}} if end else {})

    def collect_wechat(self, candidates):
        seen_urls, accepted = set(), set()
        try:
            for line, url in candidates:
                self.ctx.heartbeat()
                if not url:
                    self.ctx.failure(f"第 {line} 行含无效链接，请使用公开的微信文章地址")
                    continue
                identity = wechat_article_url(url, include_checksum=False)
                if url in seen_urls or identity in accepted:
                    self.ctx.count("skipped")
                    self.ctx.log("info", f"第 {line} 行重复链接，已跳过", url)
                    continue
                seen_urls.add(url)
                try:
                    raw = self.article_html(url)
                    entry = next(self.entries(url, raw, "", metadata={"manual_wechat": True}), None)
                    if entry is None:
                        self.ctx.count("skipped")
                        self.ctx.log("info", f"第 {line} 行已读取文章，未通过政策或创业创新活动筛选，已跳过", url)
                        continue
                    keys = {entry.key, *entry.aliases}
                    if accepted & keys:
                        self.ctx.count("skipped")
                        self.ctx.log("info", f"第 {line} 行文章已在本批导入，已跳过", url)
                        continue
                    self.snapshot(url, digest([WECHAT_IMPORT_TYPE, identity]), raw, WECHAT_IMPORT_TYPE, 200)
                    self.ctx.emit(entry)
                    accepted.update(keys)
                    self.supplement_documents()
                except Cancelled:
                    raise
                except Exception as exc:
                    self.ctx.failure(f"第 {line} 行微信文章导入失败：{exc}", url)
                finally:
                    self._document_pages.clear()
                    self._requirement_pages.clear()
        finally:
            self.close()

    def supplement_documents(self):
        self.reparse_documents()
        for url, (entry, attachment, note) in self._requirement_pages.items():
            self.ctx.heartbeat()
            archived = self.archived_document(entry, attachment)
            if archived is None:
                continue
            path, filename, sha256 = archived
            try:
                lines, _ = self.read_document(url, path, filename, sha256)
                details = application_requirements(lines)
            except ValueError as exc:
                self.ctx.log("warning", f"申报条件附件无法解析：{exc}", url)
                continue
            if details:
                summary = entry.values["政策摘要"].replace(note, details, 1)
                self.ctx.emit(replace(entry, values={"政策名称": entry.values["政策名称"], "政策摘要": summary},
                                      attachments=(), policy_document_update=True))

    def reparse_documents(self):
        for url, (raw, published, metadata, draft, replace_body) in tuple(self._document_pages.items()):
            self.ctx.heartbeat()
            originals, title = draft.attachments, draft.values["政策名称"]
            candidates = [item for item in originals[1:] if is_policy_document(item.filename, title)]
            if not replace_body and len(candidates) > 1:
                guides = [item for item in candidates if re.search(r"申报指南\s*\.", item.filename)]
                if len(guides) == 1:
                    candidates = guides
            if not candidates and replace_body:
                candidates = [item for item in originals[1:] if item.role == "policy_attachment"
                              and OPAQUE_POLICY_DOCUMENT.fullmatch(item.filename)]
            if len(candidates) > 1:
                continue
            config = self.config.get("ocr") or {}
            enabled = config.get("enabled", True)
            minimum = float(config.get("min_confidence", 0.8))
            results = []
            unreadable = ""
            pages = []

            def scan_page(path, index):
                nonlocal unreadable
                label = f"第 {index + 1} 页"
                try:
                    result = self.cached_ocr(url, path, sha256, label, minimum, page=index)
                except OCRNoText as exc:
                    unreadable = str(exc)
                    return ()
                if result is None:
                    return ()
                results.append((label, result))
                return result.lines

            try:
                if candidates:
                    original = candidates[0]
                    archived = self.archived_document(draft, original)
                    if archived is None:
                        continue
                    path, filename, sha256 = archived
                    lines, pages = self.read_document(url, path, filename, sha256, ocr=scan_page if enabled else None,
                                                     max_ocr_pages=int(config.get("max_pdf_pages", 20)))
                    if OPAQUE_POLICY_DOCUMENT.fullmatch(original.filename) and not has_policy_title(lines, title):
                        continue
                elif enabled:
                    images = [item for item in originals[1:] if item.role == "page_image"]
                    if not images:
                        continue
                    if len(images) > int(config.get("max_images", 20)):
                        raise ValueError("正文图片超过 OCR 数量上限，保留待补全文")
                    seen_hashes = set()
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
                    if not results:
                        raise ValueError("正文图片未识别到足够文字，保留待补全文")
                    lines = ocr_document_lines(results)
                else:
                    continue
                if unreadable:
                    raise OCRNoText(unreadable)
                if warning := next((message for _, result in results if (message := result.warning(minimum))), ""):
                    raise ValueError(warning)
                if not replace_body:
                    context_date = draft.values["政策发布时间"] or published
                    date_lines = learning_registration(learning_agenda(lines)) if draft.values["政策类型"] == LEARNING_ACTIVITY else lines
                    deadline = cutoff(date_lines, context_date, title)
                    if deadline:
                        entry = self.with_document_window(draft, lines, application_start(date_lines, context_date, deadline), deadline)
                        quotes = extraction_evidence(date_lines, entry.values, context_date, filename, pages, dates_only=True)
                        if draft.values.get("政策有效性") and (draft.policy_evidence or {}).get("政策有效性"):
                            quotes.pop("政策有效性", None)
                        entry = replace(entry, policy_evidence=(draft.policy_evidence or {}) | quotes)
                        self.ctx.emit(replace(entry, attachments=(), policy_document_update=True))
                    continue
                for entry in self.entries(url, raw, published, metadata=metadata, document_text=lines):
                    location = filename if candidates else "正文图片 OCR"
                    entry = replace(entry, policy_evidence=extraction_evidence(lines, entry.values,
                                    entry.values["政策发布时间"] or published, location, pages))
                    archived = tuple(replace(item, fetchable=False) for item in entry.attachments)
                    if results:
                        archived = (*archived, ocr_original(url, title, lines, results, minimum))
                        if not entry.values["申报截止时间"]:
                            context_date = entry.values["政策发布时间"] or published
                            quotes = {}
                            start, deadline = ocr_application_window(results, context_date, minimum, evidence=quotes)
                            if deadline:
                                entry = self.with_document_window(entry, lines, start, deadline)
                                if candidates:
                                    quotes["申报截止时间"]["来源"] = filename + " " + quotes["申报截止时间"]["来源"]
                                entry = replace(entry, policy_evidence=(entry.policy_evidence or {}) | quotes)
                            elif quotes.get("日期冲突"):
                                entry = replace(entry, values=entry.values | {"状态": entry.values["状态"] + " · OCR申报日期冲突"})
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
                message = f"《{title}》{exc}"
                if results:
                    review = ocr_original(url, title, (), results, minimum, str(exc))
                    if wechat_article_url(url) and any(result.warning(minimum) for _, result in results):
                        draft = replace(draft, values=draft.values | {"状态": draft.values["状态"] + " · OCR置信度不足"})
                    context_date = draft.values["政策发布时间"] or published
                    if not draft.values["申报截止时间"] and not (
                        candidates and OPAQUE_POLICY_DOCUMENT.fullmatch(candidates[0].filename)
                    ):
                        quotes = {}
                        start, deadline = ocr_application_window(results, context_date, minimum, evidence=quotes)
                        if deadline:
                            entry = self.with_document_window(draft, (), start, deadline)
                            if candidates:
                                quotes["申报截止时间"]["来源"] = filename + " " + quotes["申报截止时间"]["来源"]
                            entry = replace(entry, policy_evidence=(draft.policy_evidence or {}) | quotes)
                            self.ctx.emit(replace(entry, attachments=(review,), policy_document_update=True))
                            self.ctx.log("warning", f"{message}。已提取申报截止日 {deadline}，其余内容待核对", url)
                            continue
                        if quotes.get("日期冲突"):
                            draft = replace(draft, values=draft.values | {"状态": draft.values["状态"] + " · OCR申报日期冲突"})
                    self.ctx.emit(replace(draft, attachments=(review,), policy_document_update=True))
                self.ctx.log("warning", message, url)

    @staticmethod
    def with_document_window(entry, lines, start, deadline):
        start = start or entry.values["申报开始时间"] or ""
        values = entry.values | {"申报开始时间": start if deadline == "长期" or start <= deadline else "", "申报截止时间": deadline,
                                 "政策有效性": entry.values["政策有效性"] or
                                 policy_validity(lines, entry.values["政策发布时间"], deadline, title=entry.values["政策名称"])}
        if values["政策类型"] == LEARNING_ACTIVITY:
            values["政策有效性"] = None
        return replace(entry, values=values)

    def read_document(self, url, path, filename, sha256, *, ocr=None, max_ocr_pages=20):
        mime = "application/x-workbench-policy-document+json"
        native = digest([DOCUMENT_CACHE_VERSION, sha256, Path(filename).suffix.lower()])
        text_only = digest([native, "without-ocr"])
        keys = [native] if ocr else [native, text_only]
        if sha256:
            with self.ctx.db.engine.connect() as conn:
                data = conn.scalar(select(snapshots.c.content_gzip).where(snapshots.c.source_id == self.ctx.source_id,
                    snapshots.c.request_key.in_(keys), snapshots.c.content_type == mime).order_by(snapshots.c.id.desc()).limit(1))
            if data is not None:
                return json.loads(gzip.decompress(data))
        pages = []
        used_ocr = False
        def scan(file, index):
            nonlocal used_ocr
            used_ocr = True
            return ocr(file, index)
        lines = document_lines(path, filename, ocr=scan if ocr else None, max_ocr_pages=max_ocr_pages, page_text=pages)
        if sha256 and not used_ocr:
            key = text_only if not ocr and Path(filename).suffix.lower() == ".pdf" else native
            self.snapshot(url, key, json.dumps([lines, pages], ensure_ascii=False).encode(), mime, 200)
        return lines, pages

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
        if row is not None:
            path = original_path(self.ctx.db, row.relative_path)
            mirror = (self.config.get("attachment_mirrors") or {}).get(original.url, {})
            expected = original.expected_sha256 or mirror.get("sha256")
            if archive_matches(path, row.sha256, expected):
                return path, row.filename, row.sha256
        return None

    def _missing_original_urls(self, since=None):
        query = select(snapshots.c.request_url, snapshots.c.http_status).where(
            snapshots.c.source_id == self.ctx.source_id, snapshots.c.http_status.in_((200, 404))
        ).order_by(snapshots.c.last_seen_at, snapshots.c.id)
        if since:
            query = query.where(snapshots.c.last_seen_at >= since)
        with self.ctx.db.engine.connect() as conn:
            return {key for key, status in dict(conn.execute(query).all()).items() if status == 404}

    def recent_missing_original(self, url):
        if not url or getattr(self.ctx, "mode", None) != "incremental":
            return False
        if self._missing_originals is None:
            since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
            self._missing_originals = self._missing_original_urls(since)
        if url in self._missing_originals:
            self._deferred_originals.add(url)
            return True
        return False

    def _resolve_ssme_page(self, orig_url, fallback_url, allowed_hosts):
        if not orig_url:
            return fallback_url, None
        host = (urlsplit(orig_url).hostname or "").lower()
        if not host_allowed(host, allowed_hosts):
            return fallback_url, None
        self.response_url = orig_url
        raw = self.fetch(orig_url, cache_response=True)
        if "页面不存在" in raw.decode("utf-8", errors="ignore")[:2000]:
            raise FetchError("页面不存在", 404)
        return self.response_url, raw

    def _with_cloud_snapshot(self, entry, original, code, published, content):
        """Keep the working cloud link and attach only a corroborated, same-issue government page."""
        if not published or not (urlsplit(original).hostname or "").endswith(".gov.cn"):
            return entry
        query = select(snapshots.c.content_gzip, snapshots.c.content_hash, snapshots.c.last_seen_at).where(
            snapshots.c.source_id == self.ctx.source_id, snapshots.c.http_status == 200,
            snapshots.c.request_url == original, snapshots.c.url == original,
            snapshots.c.content_type.startswith("text/html")
        ).order_by(snapshots.c.last_seen_at.desc(), snapshots.c.id.desc()).limit(1)
        with self.ctx.db.engine.connect() as conn:
            saved = conn.execute(query).first()
        if not saved:
            return entry
        title = entry.values["政策名称"]
        try:
            raw = gzip.decompress(saved.content_gzip)
            if hashlib.sha256(raw).hexdigest() != saved.content_hash:
                return entry
            heading, article, stamp, _ = self.parts(original, raw, "")
        except (OSError, EOFError, zlib.error, ValueError):
            return entry
        if stamp != published or cloud_title_key(heading) != cloud_title_key(title):
            return entry
        lines = policy_lines(article)
        copy = policy_lines(BeautifulSoup(content, "lxml"))
        if not lines or not copy:
            return entry
        name = clean_filename(f"{title}-原站快照-{saved.last_seen_at[:10]}.html")
        snapshot = Original("page_html", original, name, raw)
        if re.sub(r"\s+", "", "".join(lines)) != re.sub(r"\s+", "", "".join(copy)):
            # Different content is never resolved by recency or title similarity.
            checked = self.config["ssme_cloud"].get("verified_deadline_snapshots", {}).get(code, {})
            if (checked.get("original_sha256") != saved.content_hash
                    or checked.get("reprint_sha256") != hashlib.sha256(content.encode()).hexdigest()):
                self.ctx.log("warning", f"《{title}》原站快照与服务云正文不同，保留转载待核对", original)
                return entry
            end = cutoff(lines, published, title)
            if not end:
                return entry
            entry = self.with_document_window(entry, lines, application_start(lines, published, end), end)
            evidence = extraction_evidence(lines, entry.values, published, name, dates_only=True)
            entry = replace(entry, policy_evidence=(entry.policy_evidence or {}) | evidence)
            self.ctx.log("info", f"《{title}》按已核对的原站快照修正申报截止日为 {end}", original)
        return replace(entry, attachments=(*entry.attachments, snapshot))

    def cloud_entries(self, item, listing_type, *, replay_urls=None, replay_pages=None, missing_urls=()):
        title = clean(item.get("name") or item.get("title") or "")
        published = str(item.get("publishTime") or "")[:10]
        if not self.in_scope(title, published, metadata=item):
            return
        if not title or not self.matches(title, {"type": listing_type, "require_relevance": listing_type != "calendar"}):
            return
        content = item.get("content")
        content = content if isinstance(content, str) else ""
        original = clean(item.get("originalURL") or "")
        has_content = bool(BeautifulSoup(content, "lxml").get_text(strip=True))
        if not has_content and not original:
            return
        raw_code = item.get("code")
        code = str(raw_code).strip() if isinstance(raw_code, (str, int)) and not isinstance(raw_code, bool) else ""
        fallback = CLOUD_POLICY_PREFIX + quote(code, safe="") if code else ""
        verified = (self.config.get("ssme_cloud") or {}).get("verified_originals", {}).get(code)
        if verified and (replay_urls is None or verified in (replay_pages or {})):
            original = verified
        allowed_hosts = self.http["source_hosts"].get(self.ctx.source_id, ())
        allowed_original = bool(original) and host_allowed((urlsplit(original).hostname or "").lower(), allowed_hosts)
        if not fallback and not allowed_original:
            raise ValueError("企业服务云政策缺少可用来源标识")
        missing = False
        failure = ""
        if fallback and has_content and original == "https://www.sast.gov.cn/content.html":
            self.ctx.log("info", f"市科协链接缺少文章编号，采用服务云转载：{title}", fallback)
            url, original_raw = fallback, None
        elif fallback and has_content and (original in missing_urls if replay_urls is not None
                                          else self.recent_missing_original(original)):
            missing = allowed_original
            url, original_raw = fallback, None
        elif replay_urls is None:
            try:
                url, original_raw = self._resolve_ssme_page(original, fallback, allowed_hosts)
            except FetchError as exc:
                if not fallback or not has_content:
                    raise
                missing = exc.status == 404
                failure = f"HTTP {exc.status}" if exc.status else str(exc)
                url, original_raw = fallback, None
        elif allowed_original and (original in replay_urls or original in (replay_pages or {}) or not fallback):
            url, original_raw = (replay_pages or {}).get(original, (original, None))
        else:
            url = fallback
            original_raw = None
        if not url:
            raise ValueError("企业服务云政策缺少可用来源标识")
        preferred = []
        title_conflict = False
        copy_key = ""
        if original_raw:
            try:
                original_title, article, original_published, _ = self.parts(url, original_raw, published)
                same_title = cloud_title_key(original_title) == cloud_title_key(title)
                if not same_title and has_content:
                    copy_key = signed_cloud_copy(original, title, original_title, article, content, published)
                if same_title or copy_key:
                    preferred = list(self.entries(url, original_raw, published, metadata=item | {
                        "policy_reprint": False, "matched_cloud_article": bool(same_title and code and wechat_article_url(original)),
                    }))
                    if not preferred:
                        lines = policy_lines(article)
                        if not self.in_scope(original_title, original_date(lines, original_published), lines=lines, url=url):
                            return
                else:
                    self.ctx.log("warning", f"原文标题与服务云记录不一致，保留服务云正文待核对：{title}（原文：{original_title}）", url)
                    title_conflict = True
                    url = fallback
            except ValueError:
                reason = "原公众号已迁移" if (wechat_article_url(url) and "公众号已迁移".encode() in original_raw) else "原文页面无法提取政策正文"
                self.ctx.log("warning", f"《{title}》{reason}，使用服务云转载内容" if has_content else f"《{title}》{reason}", url)
        if not url:
            raise ValueError("企业服务云政策的原文不匹配，且缺少可用来源标识")
        entries = preferred
        if not preferred:
            if not has_content:
                return
            wrapped = (f'<meta charset="utf-8"><h1 class="title-info">{escape(title)}</h1>'
                       f'<div class="titles">{escape(published)}</div>'
                       f'<article class="wp_articlecontent">{content}</article>').encode()
            entries = self.entries(fallback or url, wrapped, published, metadata=item | {
                "policy_reprint": True, "policy_title_conflict": title_conflict,
            })
        for entry in entries:
            if missing:
                restored = self._with_cloud_snapshot(entry, original, code, published, content)
                if restored is not entry:
                    self.ctx.log("info", f"《{title}》原文 HTTP 404，已配对原站历史快照并保留服务云链接", original)
                    failure = ""
                entry = restored
            if failure:
                self.ctx.log("warning", f"《{title}》政策原文请求失败（{failure}），使用服务云转载内容", original)
            aliases = entry.aliases
            if preferred and copy_key:
                aliases = (*aliases, copy_key)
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
            target = wechat_article_url(value)
            if not target:
                self.ctx.failure("乐业普陀需要填写公开的微信文章链接")
            elif target not in seen_wechat:
                seen_wechat.add(target)
                yield target, ""
        if self.config.get("startup_sh"):
            yield from self.startup_articles()
        for target, published in super().articles():
            if self.in_scope("", published, url=target):
                yield target, published
        if cfg := self.config.get("cqc_news"):
            yield from self.cqc_articles(cfg)
        if albums := self.config.get("industry_wechat_albums"):
            yield from industry_wechat.articles(self, albums)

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
        page_limit = self.options.get("policy_page_limit") or (
            self.config.get("page_limit", 5) if self.options.get(self.cap_option) else self.config.get("full_page_limit", 10))
        try:
            for page in range(1, page_limit + 1):
                request = {"page": page, "limit": 20, "categoryCode": "NoticeAnnouncement", "includeChildren": False,
                           "orderItemList": [{"column": "SORT", "asc": False}, {"column": "PUBLISH_DATE", "asc": False}]}
                data = startup_sh.public_data(self.fetch(startup_sh.ANNOUNCEMENTS, json_body=request))
                for url, title, published in startup_sh.announcements(data):
                    if url not in seen and self.in_scope(title, published) and self.matches_startup_notice(title):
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
                if url not in self.startup_events and not NON_POLICY.search(title) and self.in_scope(title, str(year)):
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
        missing = self._missing_original_urls()
        for url, requested, raw in self.cached("text/html", with_request_url=True,
                                               exclude=(industry_wechat.SNAPSHOT_TYPE, WECHAT_IMPORT_TYPE)):
            latest = pages.setdefault(url, raw)
            request_pages.setdefault(requested, (url, latest))
        self.dipa_primary_pages = request_pages
        table = records["policies"]
        with self.ctx.db.engine.connect() as conn:
            known_urls = set(conn.scalars(select(table.c.source_url).where(table.c.source_id == self.ctx.source_id)))
            manual_wechat = {wechat_article_url(url, include_checksum=False) for url in conn.scalars(
                select(snapshots.c.url).where(snapshots.c.source_id == self.ctx.source_id,
                                             snapshots.c.http_status == 200, snapshots.c.content_type == WECHAT_IMPORT_TYPE))} - {""}
        seen = set()
        verified_pages = set()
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
            if endpoint == industry_wechat.ENDPOINT:
                try:
                    industry_wechat.replay_page(self, url, raw)
                except (ValueError, TypeError, AttributeError) as exc:
                    self.ctx.failure(f"上海产业政策服务合集快照解析失败：{exc}", url)
                continue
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
                    for entry in self.cloud_entries(item, category, replay_urls=known_urls, replay_pages=request_pages,
                                                    missing_urls=missing):
                        key = str(item.get("code") or entry.url)
                        if key not in seen:
                            self.ctx.emit(entry)
                            seen.add(key)
                            if not entry.policy_reprint:
                                verified_pages.add(entry.url)
                except (ValueError, TypeError, AttributeError) as exc:
                    self.ctx.failure(f"企业服务云政策快照解析失败：{exc}", url)
        self.ctx.log("info", f"企业服务云快照重解析 · {len(seen)} 篇")
        # Resolve cloud aliases before a standalone HTML replay can create a second record.
        super().replay((url, raw) for url, raw in pages.items() if url not in verified_pages and url not in missing)
        wechat_urls = manual_wechat | self.industry_posts.keys() | ({wechat_article_url(url, include_checksum=False)
                                       for url in (*self.leye_putuo_articles(), *known_urls)} - {""})
        # Stream all WeChat variants in recency order, including manual imports and rotated checksums.
        events = ((url, raw, None) for url, raw in pages.items()
                  if url == OPC_URL or url in startup_dates or url in self.startup_events)
        articles = ((row.url, raw, row.content_type) for row, raw in self._cached_responses(
            snapshots.c.url.startswith("https://mp.weixin.qq.com/s") & snapshots.c.content_type.startswith("text/html")))
        processed = set()
        for url, raw, mime in chain(events, articles):
            identity = wechat_article_url(url, include_checksum=False)
            if mime and (identity not in wechat_urls or identity in processed):
                continue
            self.ctx.heartbeat()
            try:
                manual = identity in manual_wechat and mime != industry_wechat.SNAPSHOT_TYPE
                metadata = {"manual_wechat": True} if manual else None
                for entry in self.entries(url, raw, startup_dates.get(url, ""), metadata=metadata):
                    if identity:
                        canonical = entry.attachments[0].identity_url or identity
                        if canonical in processed:
                            continue
                        processed.update((identity, canonical))
                    self.ctx.emit(replace(entry, attachments=self.replay_attachments(entry.attachments)))
            except (ValueError, RuntimeError) as exc:
                self.ctx.failure(f"赛事官网或公众号快照解析失败：{exc}", url)

    def collect_ssme_cloud(self, cfg, *, attempted=0):
        api_url = cfg["url"]
        page_size = int(cfg.get("page_size", 20))
        max_pages = self.options.get("policy_page_limit") or int(cfg.get("max_pages", 5))
        from_year = self.config.get("collection_scope", {}).get("from_year")
        refresh_pages = int(self.config.get("page_limit", 5))
        known = None
        areas = cfg.get("areas") or ["上海市"]
        categories = cfg.get("categories") or ["申报通知", "政策法规"]
        cap = self.options.get(self.cap_option) or 0
        seen_urls = set()
        emitted = attempted

        for area in areas:
            for cat in categories:
                listing_type = "guidance" if cat == "政策法规" else "application"
                seen_pages = set()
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
                    data_list = info["dataList"]
                    if not data_list:
                        break
                    page_key = digest(data_list)
                    if page_key in seen_pages:
                        self.ctx.partial = True
                        self.ctx.log("warning", f"企业服务云{area}·{cat}分页返回重复内容，已停止该栏目", api_url)
                        break
                    seen_pages.add(page_key)
                    # The feed is newest first. A mixed or undated page cannot prove the year boundary.
                    if from_year and all(isinstance(item, dict) and
                                         (year := policy_year(str(item.get("publishTime") or ""), "")) and year < from_year
                                         for item in data_list):
                        break
                    if page_num > refresh_pages and known is None and getattr(self.ctx, "mode", None) == "incremental":
                        with self.ctx.db.engine.connect() as conn:
                            known = set(conn.scalars(select(policy_keys.c.key).where(
                                policy_keys.c.key.startswith("policy-cloud:"))))
                    for item in data_list:
                        if cap and emitted >= cap:
                            self.ctx.partial = True
                            return
                        try:
                            if not isinstance(item, dict):
                                raise ValueError("服务云记录格式有误")
                            if (known and page_num > refresh_pages and not item.get("attachments")
                                    and "policy-cloud:" + str(item.get("code") or "").strip() in known):
                                continue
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
                    if not has_more:
                        break
                    if page_num == max_pages:
                        self.ctx.partial = True
                        self.ctx.log("info", f"企业服务云{area}·{cat}达到 {max_pages} 页上限，后续页面未采集", api_url)

        if not cap and self.options.get("download_attachments") and not self.ctx.dry_run:
            self.restore_cloud_attachments(api_url, seen_urls)

    def restore_cloud_attachments(self, api_url, seen_urls):
        # A policy can move off the last listing page before a new parser sees its files.
        table = records["policies"]
        existing = select(attachments.c.record_id).where(
            attachments.c.kind == "policies", attachments.c.role == "policy_attachment")
        query = select(table.c.source_url, table.c["values"], table.c.evidence_date, table.c.locked_fields).where(
            table.c.source_id == self.ctx.source_id, table.c.source_url.startswith(CLOUD_POLICY_PREFIX),
            table.c.unique_key == table.c.source_url, ~table.c.id.in_(existing))
        with self.ctx.db.engine.connect() as conn:
            pending = {url: (values, date) for url, values, date, locked in conn.execute(query)
                       if url not in seen_urls and not locked and values.get("政策附件") in (None, "", "无")}
            if not pending:
                return
            matches = []
            for items in cached_cloud_pages(conn, api_url):
                self.ctx.heartbeat()
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    url = CLOUD_POLICY_PREFIX + quote(str(item.get("code") or "").strip(), safe="")
                    prior = pending.pop(url, None)
                    if prior and item.get("attachments"):
                        matches.append((url, item, prior))
                if not pending:
                    break
        for url, item, (values, published) in matches:
            category = "guidance" if item.get("newsCategory") == "政策法规" else "application"
            try:
                for entry in self.cloud_entries(item, category, replay_urls=set()):
                    if (entry.key != url or not published or published != entry.evidence_date
                            or values.get("政策名称") != entry.values.get("政策名称")):
                        continue
                    documents = tuple(replace(a, fetchable=True) for a in entry.attachments
                                      if a.role == "policy_attachment")
                    if documents:
                        self.ctx.emit(Entry("policies", url, {
                            "政策名称": values["政策名称"], "政策附件": entry.values["政策附件"],
                        }, url, evidence_date=published, attachments=documents, policy_reprint=True))
            except (TypeError, ValueError) as exc:
                self.ctx.log("warning", f"服务云历史附件无法补提：{exc}", url)

    def matches(self, title, listing):
        kind = listing.get("type", "guidance")
        if NON_POLICY.search(title) or not self.in_scope(title):
            return False
        if kind == "leye_putuo":
            return bool(title)
        if (urlsplit(listing.get("url", "")).hostname == "www.sh-italent.com"
                and (not HAIJU_APPLICATION.search(title) or HAIJU_AUDIENCE.search(title))):
            return False
        if EXCLUDE_TOPICS.search(title):
            return False
        if LEARNING_FORMAT.search(title) and LEARNING_RECAP.search(title):
            return False
        learning_candidate = listing.get("include_learning") and learning_title_candidate(title)
        if listing.get("title_keywords") and not any(word in title for word in listing["title_keywords"]) and not (
            learning_candidate
        ):
            return False
        if learning_candidate or is_learning_activity(title):
            return True
        if TRAINING_ONLY.search(title):
            return False
        if listing.get("require_notice") and not re.search(
            r"通知|申报|申请|征集|报名|申领|招募|发布|启幕|开启|来啦|来战|揭榜|赛事及权益说明|赛事章程|正式启动", title
        ):
            return False
        if "颠覆性技术创新" in title or re.search(CONTEST_KEYWORDS, title):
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


    def opc_entry(self, raw):
        page = BeautifulSoup(raw, "lxml")
        title = text_of(page.title)
        top = text_of(page.select_one("#top"))
        about = text_of(page.select_one("#about"))
        tracks = text_of(page.select_one("#tracks"))
        awards = text_of(page.select_one("#awards"))
        deadline = notice_date(top.partition("报名截止")[-1]) if "报名截止" in top else ""
        if "OPC" not in title or "大赛" not in title or not all((deadline, about, tracks, awards)):
            raise ValueError("OPC 赛事主页未显示完整赛道、奖项或报名截止日期")
        audience = about.partition("谁可以报名？")[-1].split("查看完整参赛条件")[0].strip()
        filename = clean_filename(title + ".html")
        summary = f"申报条件指标要求：{audience}\n{tracks}\n{awards}"
        files = archived_originals(OPC_URL, title, page, raw, "#guide a[href], #about a[href]")
        return Entry("policies", OPC_URL, {
            "政策名称": title, "政策类型": "大赛政策", "所属区域": "上海市", "政策摘要": summary,
            "支持对象": audience, "资助金额/力度": awards, "申报截止时间": deadline,
            "来源": "OPC大赛官网", "政策附件": "、".join(a.filename for a in files[1:]) or "无",
            "标题": title, "分类": "大赛政策", "标签": "上海市", "上传人": "公开来源采集", "状态": "已采集",
            "文件信息": f"{filename}（HTML，{len(raw)} 字节）",
        }, OPC_URL, attachments=files, policy_evidence={
            "申报截止时间": {"值": deadline, "来源": filename, "原句": "报名截止" + top.partition("报名截止")[2][:24]}})

    def entries(self, url, raw, listing_date, *, metadata=None, document_text=None):
        if url == OPC_URL:
            yield self.opc_entry(raw)
            return
        cqc = self.config.get("cqc_news") or {}
        if url.split("?", 1)[0] == cqc.get("detail_url") and document_text is None:
            yield from self.cqc_entries(url, raw)
            return
        yield from self.html_entries(url, raw, listing_date, metadata=metadata, document_text=document_text)

    def html_entries(self, url, raw, listing_date, *, metadata=None, document_text=None):
        title, article, published, originals = self.parts(url, raw, listing_date)
        files = metadata.get("attachments") if isinstance(metadata, dict) else None
        if isinstance(files, list) and files and (len(originals) == 1 or metadata.get("policy_reprint")):
            # Cloud copies use filePath/fileName. Keep their labels out of the policy body.
            links = BeautifulSoup("", "lxml")
            for file in files:
                if not isinstance(file, dict):
                    continue
                target = file.get("url") or file.get("filePath")
                if isinstance(target, str) and target.strip():
                    name = file.get("name") or file.get("fileName") or "附件"
                    links.append(links.new_tag("a", href=target, title=str(name)))
            known = {item.url for item in originals}
            extra = archived_originals(url, title, links, raw, "a[href]")[1:]
            originals = (*originals, *(item for item in extra if item.url not in known))
        leye = urlsplit(url).hostname == LEYE_HOST
        if (urlsplit(url).hostname == "www.sh-italent.com"
                and not self.matches(title, {"url": url, "type": "application", "title_keywords": ("海聚英才", "海聚大赛")})):
            return
        document = article.find_parent("html")
        copy_marker = document.select_one('meta[name="policy-reprint"]') if document else None
        if metadata is None and urlsplit(url).hostname == "shpolicy.ssme.sh.gov.cn" and copy_marker:
            metadata = {"policy_reprint": True, "policy_title_conflict": copy_marker.get("content") == "disputed"}
        reprint = isinstance(metadata, dict) and metadata.get("policy_reprint") is True
        wechat = wechat_article_url(url, include_checksum=False)
        album_post = self.industry_posts.get(wechat)
        account = ""
        if wechat:
            manual_wechat = bool(metadata and metadata.get("manual_wechat"))
            if manual_wechat:
                album_post = None
            account = text_of(document.select_one("#js_name")) if document else ""
            if article.get("id") != "js_content" or not account:
                raise ValueError("未读到公开微信文章正文或公众号名称，页面可能要求验证")
            if album_post:
                album, listed_title, published = album_post
                if account != industry_wechat.ACCOUNT or cloud_title_key(title) != cloud_title_key(listed_title):
                    raise ValueError("上海产业政策服务推文的账号或标题与合集不一致")
                if not industry_wechat.CATEGORY.match(title) or industry_wechat.OTHER_ZONE.search(title):
                    return
            elif not manual_wechat and not (metadata and metadata.get("matched_cloud_article")) and account != "乐业普陀":
                raise ValueError("未读到乐业普陀公开原文，页面可能要求验证或属于其他公众号")
        article = article.select_one(".news_text") or article
        lines = document_text or policy_lines(article)
        images = () if document_text else policy_images(url, article, title)
        if not lines and not images and len(originals) == 1:
            return
        title = resolve_title(title, article, lines)
        learning = is_learning_activity(title, lines)
        if (title in GENERIC_TITLES or (not album_post and (NON_POLICY.search(title) or EXCLUDE_TOPICS.search(title)))
                or is_selection_result(title, lines) or wechat and wechat_non_policy(title, lines)
                or LEARNING_FORMAT.search(title) and LEARNING_RECAP.search(title)):
            return
        if not learning and (learning_title_candidate(title) or TRAINING_ONLY.search(title)):
            return
        if wechat and not album_post and not learning and not any(
                self.matches(title, {"type": kind, "require_relevance": not manual_wechat})
                for kind in ("guidance", "application", "talent")):
            return
        verified = self.config.get("verified_attachments", {}).get(url)
        if verified and verified["title"] != title:
            verified = None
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
            # Alternate links stay outside the article so replay preserves the original attachment keys.
            mirrors = self.config.get("attachment_mirrors", {})
            replacements = {mirrors[f.url]["url"]: f.filename for f in originals[1:] if f.url in mirrors}
            if verified:
                replacements.update((f["url"], f["filename"]) for f in verified["files"])
            if replacements:
                links = "".join(f'<p><a href="{escape(href)}">{escape(name)}</a></p>'
                                for href, name in replacements.items())
                reference += f"<aside><strong>已核对的官方附件</strong>{links}如文末下载入口失效，请使用以上链接。</aside>"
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
        if not wechat or document_text or not published:
            published = original_date(lines, published, include_cover=bool(document_text))
        event = self.startup_events.get(url)
        date_context = f"{event[1]}-01-01" if event else published
        if not self.in_scope(title, date_context, metadata=metadata, lines=lines, url=url):
            return
        agenda = learning_agenda(lines) if learning else []
        date_lines = learning_registration(agenda) if learning else lines
        expiry = cutoff(date_lines, date_context, title)
        start = application_start(date_lines, date_context, expiry)
        advertised_deadline = ""
        if event and (registration := article.select_one("[data-startup-registration]")):
            advertised = registration["data-startup-registration"]
            stamps = dates_in(advertised, date_context)
            if len(stamps) == 2 and stamps[0] <= stamps[1]:
                start, expiry = stamps
                advertised_deadline = advertised
            elif len(stamps) == 1 and re.search(r"(?:截止(?:时间)?\s*[：:]?|至|到|[-－—–~～])\s*$",
                                                  advertised[:TIME_CUTOFF.search(advertised).start()]):
                start, expiry = "", stamps[0]
                advertised_deadline = advertised
        validity = None if learning else policy_validity(lines, published, expiry, title=title)
        fallback_dept, fallback_region = source_fallback(url)
        if wechat and account != "乐业普陀":
            fallback_region = ""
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
        if not department and urlsplit(url).hostname in {"stcsm.sh.gov.cn", "www.sheitc.sh.gov.cn", "sheitc.sh.gov.cn", "rsj.sh.gov.cn"}:
            department = fallback_dept
        if not department and url.startswith(startup_sh.SITE + "/cyds/") and url not in self.startup_events:
            department = fallback_dept
        if album_post:
            region = industry_region(album, title, lines, department)
            if not region:
                return
        elif "普陀" in title or "普陀区" in department:
            region = "普陀区"
        elif re.search(r"国务院|全国|(?:组织)?申报国家", title) or department in {"国务院办公厅", "国务院", "工业和信息化部", "科学技术部", "科技部", "教育部", "共青团中央"}:
            region = "国家部委"
        elif "上海" in title or department.startswith("上海市") or any("上海市" in line for line in lines[:4]):
            region = "上海市"
        elif re.search(r"国家|全国", title):
            region = "国家部委"
        else:
            region = fallback_region

        support_text = extract_support_tags(lines)
        fund_text = extract_fund_tags(lines)
        kind = "大赛政策" if url in self.startup_events else policy_type(title)
        if learning:
            kind = LEARNING_ACTIVITY
        outline_article = article
        if document_text:
            outline_article = BeautifulSoup("<div>" + "".join(f"<p>{escape(line)}</p>" for line in lines) + "</div>", "lxml").div
        outline, raw_summary = policy_outline(outline_article, lines)
        summary_lines = industry_wechat.summary_lines(title, lines) if account == industry_wechat.ACCOUNT else lines
        summary = build_summary(raw_summary, summary_lines, title)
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
        if leye and lines and not (attachment_only or pointer_only):
            # These short guides use numbered fragments, often with no introductory paragraph.
            summary = "\n".join(line for line in lines if line != title)
            if any(re.match(r"^(?:\d+[、.．]\s*)?申请(?:对象|条件)", line) for line in lines):
                summary = "申报条件指标要求：\n" + summary
        elif not (attachment_only or pointer_only):
            details = "\n".join(filter(None, (application_requirements(lines, contest=kind == "大赛政策"), note)))
            if details:
                summary += f"\n\n申报条件指标要求：\n{details}"
            if kind == "大赛政策":
                if not expiry:
                    summary = registration_summary(summary, lines)
                if (tracks := track_deadlines(lines, date_context)) and expiry == max(d for d, _ in tracks.values()):
                    summary = track_summary(summary, tracks)
                for section in contest_sections(lines):
                    summary += f"\n\n{section}"
            if wechat and not learning and expiry and expiry != "长期" and not cutoff(summary.splitlines(), date_context, title):
                summary += f"\n\n申报截止日：{expiry}。"
        if learning:
            for anchor in article.select("a[href]"):
                if re.fullmatch(r"(?:点击|点此|立即|在线)?(?:报名|注册)(?:入口|链接)?", text_of(anchor)):
                    if target := link(url, anchor.get("href")):
                        agenda.append("报名链接：" + target)
                        break
            if agenda:
                summary += "\n\n课程与报名信息：\n" + "\n".join(agenda[:12])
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
        if any("扫码下载附件" in line or account == industry_wechat.ACCOUNT and re.search(r"扫描(?:上方|下方)?二维码下载", line)
               for line in lines):
            names.append("见原文附件清单（二维码）")
        if verified:
            files = {item.url: item for item in originals if item.role == "policy_attachment"}
            for item in verified["files"]:
                for included in item.get("includes", ()):
                    if included in files and not self.options.get("download_cached_attachments"):
                        files[included] = replace(files[included], fetchable=False)
                files[item["url"]] = Original("policy_attachment", item["url"], item["filename"],
                                               expected_sha256=item["sha256"])
            originals = (*[item for item in originals if item.role != "policy_attachment"],
                         *files.values())
            if (landing := verified.get("landing")) and not any(item.role == "attachment_hint" and item.url == landing
                                                              for item in originals):
                originals = (*originals, Original("attachment_hint", landing, "见附件发布页", fetchable=False))
            names = [item.filename for item in files.values()]

        disputed = reprint and metadata.get("policy_title_conflict")
        key = f"policy-reprint-conflict:{url}" if disputed else url
        aliases = () if disputed else policy_aliases(url, title, lines, date_context)
        if wechat and originals[0].identity_url and originals[0].identity_url not in aliases:
            aliases = (*aliases, originals[0].identity_url)
        if wechat and document and (canonical := document.select_one("head link[rel=canonical], head meta[property='og:url']")):
            target = wechat_article_url(canonical.get("href") or canonical.get("content"), include_checksum=False)
            if target and target not in aliases:
                aliases = (*aliases, target)
        source_url = originals[0].url
        if source_url != url:
            aliases = (*aliases, source_url)
        if disputed and original_link:
            if copy_key := reprint_copy_key(original_link, title, lines, date_context):
                aliases = (copy_key,)
        source = source_doc_name(lines, title)
        state = "待补全文" if attachment_only or pointer_only else "已采集"
        if reprint:
            source, state = "企业服务云转载 · " + source, REPRINT_STATUS
        elif contest_repost:
            source, state = "赛事平台转载 · " + source, "赛事转载，原文待核对"
        elif wechat:
            source = account + WECHAT_ACCOUNT_SUFFIX
            department = department or source
        elif leye:
            source = "乐业普陀微信公众号"
            department = department or source
            region = "普陀区" if "区级" in title or "普陀区" in title else "上海市"
        if event and not expiry and article.get("data-registration-closed") == "true":
            state += " · " + OFFICIAL_REGISTRATION_CLOSED
        entry = Entry("policies", key, {
            "政策名称": title, "政策类型": kind, "发布部门": department, "所属区域": region,
            "政策摘要": compact_summary(summary), "支持对象": support_text,
            "资助金额/力度": fund_text, "政策发布时间": published,
            "申报开始时间": start,
            "申报截止时间": expiry, "政策有效性": validity,
            "来源": source, "政策附件": "、".join(names) or "无",
            "原文目录": outline, "标题": title, "分类": kind, "标签": region,
            "文件信息": f"{originals[0].filename}（HTML，{len(originals[0].content)} 字节）",
            "上传人": "公开来源采集", "状态": state,
        }, source_url, evidence_date=published, attachments=originals, aliases=aliases,
           policy_reprint=account == industry_wechat.ACCOUNT or reprint or contest_repost)
        date_attachment = (not document_text and not expiry and len(lines) <= 25
                           and re.search(r"申报|评选|报名|参赛|征集", title)
                           and any(is_policy_document(item.filename, title) for item in originals[1:]))
        if not document_text:
            entry = replace(entry, policy_evidence=extraction_evidence(date_lines if learning else lines,
                            entry.values, date_context, "服务云转载" if reprint else originals[0].filename))
            if advertised_deadline:
                entry.policy_evidence["申报截止时间"] = {"值": expiry, "来源": originals[0].filename,
                                                       "原句": "官网报名时间：" + advertised_deadline}
        if (attachment_only or date_attachment) and hasattr(self, "_document_pages"):
            self._document_pages[url] = (raw, listing_date, metadata, entry, attachment_only)
        if not document_text and not (attachment_only or pointer_only) and attachment and hasattr(self, "_requirement_pages"):
            self._requirement_pages[url] = (entry, attachment, note)
        yield entry
