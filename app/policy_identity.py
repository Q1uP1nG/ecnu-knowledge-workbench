import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .db import digest

CLOUD_POLICY_PREFIX = "https://shpolicy.ssme.sh.gov.cn/knowledge/#/home?code="


def cloud_title_key(title):
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", title))
    text = text.removeprefix("【通知】").replace("“", "").replace("”", "")
    # 服务云在市科委的这一系列通知中省略了“建设”。保留发文机关、年度和具体项目。
    if re.fullmatch(r"上海市科学技术委员会关于发布20\d{2}年度创新生态计划国际科技合作项目申报指南的通知", text):
        text = text.replace("创新生态计划", "创新生态建设计划")
    return re.sub(r"创[?•·]在上海(?=国际创新创业大赛)", "创·在上海", text)


WECHAT_PUBLIC_HOST = "mp.weixin.qq.com"
WECHAT_ACCOUNT_SUFFIX = "微信公众号"
INDUSTRY_ACCOUNT = "上海产业政策服务"
WECHAT_BATCH_LIMIT = 50
WECHAT_PASTE_LIMIT = 60000
WECHAT_LINK = re.compile(r"""https?://[^\s<>"',;，。；、！？）（【】《》“”‘’\[\]()]+""", re.I)
LEARNING_FORMAT = re.compile(r"讲座|讲堂|讲坛|公开课|公益课|直播课|微课|课程|培训|研修班|训练营|工作坊|宣讲会|沙龙|开课|开讲")
LEARNING_TOPIC = re.compile(r"创业|创新|科创|双创|创客|创始人|孵化|成果转化|技术转移|\b(?:GYB|SYB|IYB)\b", re.I)
LEARNING_RECAP = re.compile(r"回顾|活动纪实|已举办|成功举行|圆满结束|顺利完成")
LEARNING_PAST = re.compile(r"(?:成功|圆满|顺利)(?:举办|举行)|(?:近日|日前|当天|当日)[^。；]{0,55}(?:举办|举行|开班)|"
                           r"(?:举办了|举行了).{0,30}(?:讲座|课程|培训|研修班)")
LEARNING_UPCOMING = re.compile(r"预告|定于|将于|即将|招募|(?:开始|开启|欢迎|即日起)报名|报名(?:截止|时间|方式)")
COURSE_PROJECT = re.compile(r"征集[^。；]{0,60}科目课程|课程开发项目")
LEARNING_POLICY = re.compile(
    COURSE_PROJECT.pattern + r"|"
    r"培训(?:补贴|资助)|培训机构(?:认定|名单|招募|遴选)|课程(?:建设项目|教材遴选|师资遴选)|"
    r"(?:讲座|课程)[^。；]{0,10}(?:选题|目录|清单|指导基地)|管理办法|实施意见|工作指引|扶持政策|专项资金"
)


def learning_title_candidate(title):
    if LEARNING_RECAP.search(title):
        return False
    policy = LEARNING_POLICY.search(title)
    return bool(LEARNING_FORMAT.search(title, policy.end() if policy else 0))


def is_learning_recap(intro):
    return bool(LEARNING_PAST.search(intro) and not LEARNING_UPCOMING.search(intro))


def is_learning_activity(title, lines=()):
    intro = "\n".join((title, *lines[:12]))
    return bool(learning_title_candidate(title) and LEARNING_TOPIC.search(intro) and not is_learning_recap(intro))


def wechat_article_url(value, *, include_checksum=True):
    if not isinstance(value, str):
        return ""
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return ""
    if parsed.scheme != "https" or parsed.netloc.lower() != WECHAT_PUBLIC_HOST:
        return ""
    root = "https://" + WECHAT_PUBLIC_HOST + parsed.path
    if re.fullmatch(r"/s/[\w-]+", parsed.path, re.ASCII):
        return root
    required = ("__biz", "mid", "idx", "sn")
    params = [(key, val) for key, val in parse_qsl(parsed.query) if key in required or key == "chksm"]
    fields = dict(params)
    if parsed.path != "/s" or len(params) != len(fields) or not all(fields.get(key) for key in required):
        return ""
    keys = (*required, "chksm") if include_checksum and "chksm" in fields else required
    return root + "?" + urlencode([(key, fields[key]) for key in keys])


def wechat_batch(text):
    if not isinstance(text, str) or len(text) > WECHAT_PASTE_LIMIT:
        raise ValueError("微信链接文本最多 60,000 字符")
    candidates = [(index, wechat_article_url(raw.rstrip(",;.!?")))
                  for index, line in enumerate(text.splitlines(), 1) if line.strip()
                  for raw in (WECHAT_LINK.findall(line) or ("",))]
    if not candidates:
        raise ValueError("请粘贴至少一条微信文章链接")
    if len(candidates) > WECHAT_BATCH_LIMIT:
        raise ValueError(f"每次最多提交 {WECHAT_BATCH_LIMIT} 条链接或非空输入行")
    return candidates


def is_base_designation(title, text):
    return bool(re.search(r"关于设立第[一二三四五六七八九十\d]+批.{1,32}基地的通知$", title)
                and (re.search(r"经专家评(?:议|审).{0,65}决定.{0,70}设立", text) or "基地名单" in text)
                and not re.search(r"申报(?:截止|时间|条件)|(?:开展|启动|组织).{0,30}(?:申报|征集)|面向.{0,25}招募", text))


def wechat_non_policy(title, lines):
    intro = "\n".join(lines[:8])
    results_title = re.search(r"^公示[\s|｜:：]|(?:补贴公示|补贴名单|公示名单)(?:[（(].{1,30}[）)])?$", title)
    if (results_title and re.search(r"经(?:初步)?审核|审核通过|符合发放|现将[^。；]{0,45}名单予以公示", intro)
            and re.search(r"公示|接受社会监督", intro)
            and not re.search(r"现(?:组织|面向|启动|开始|开展).{0,28}(?:申报|申请|申领)", intro)):
        return True
    return bool(not is_learning_activity(title, lines) and re.search(r"创业指导专家.{0,12}面对面.{0,24}报名", title)
                and re.search(r"活动.{0,35}(?:旨在|主题)|(?:志愿者日|创业咨询)活动", intro)
                and not re.search(r"(?:补贴|资助|创业项目)(?:申报|申请)|立项申报", intro))


def is_policy_navigation(text):
    return (text in {"打印本页", "关闭窗口", "打印", "关闭", "分享：", "分享:", "政策解读", "新闻标签：", "新闻标签:"}
            or text.startswith(("图解：", "图解:"))
            or text.startswith("《") and text.endswith("》政策解读")
            or bool(re.fullmatch(r".{0,30}发表于\s*20\d{2}[./-]\d{1,2}[./-]\d{1,2}\s*[|｜]\s*点击数\s*\d+", text)))


def canonical_policy_url(url):
    if wechat := wechat_article_url(url, include_checksum=False):
        return wechat
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host == "shanghai.gov.cn" and (match := re.search(r"[0-9a-f]{32}", parsed.path)):
        return "policy-url:shanghai.gov.cn:" + match[0]
    if host == "shpt.gov.cn" and (match := re.search(r"/(\d{5,})\.html$", parsed.path)):
        return "policy-url:shpt.gov.cn:" + match[1]
    return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path, parsed.query, parsed.fragment))


def own_document_number(lines):
    for index, line in enumerate(lines[:12]):
        number = re.sub(r"^(?:发文字号|文号)[：:]\s*", "", line).strip()
        if re.fullmatch(r"[\u4e00-\u9fff]{1,12}〔20\d{2}〕\d+号", number):
            if any(re.match(r"根据|依据|按照|参照", previous) for previous in lines[max(0, index - 2):index]):
                continue
            return number
    return ""


def policy_aliases(url, title, lines, published):
    aliases = [url, canonical_policy_url(url)]
    if number := own_document_number(lines):
        aliases.append("policy-doc:" + number)
    text = "".join(line for line in lines if not is_policy_navigation(line))
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
    if len(text) >= 120:
        aliases.append("policy-body:" + digest([unicodedata.normalize("NFKC", title), published[:4], text]))
    return tuple(dict.fromkeys(aliases))
