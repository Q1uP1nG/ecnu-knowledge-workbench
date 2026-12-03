import json
import re
from datetime import date
from html import escape
from urllib.parse import urlparse, urlsplit

from bs4 import BeautifulSoup

from ..network import host_allowed
from ..store import Entry, local_date
from .base import clean, text_of
from .notices import NoticeCollector, article_lines, notice_date

SUPPORT_PATTERNS = [
    ("高新技术企业", re.compile(r"高新技术企业|高企")),
    ("专精特新中小企业", re.compile(r"专精特新")),
    ("科技型中小企业", re.compile(r"科技型中小企业|中小微科技企业|创新型中小企业")),
    ("中小微企业", re.compile(r"中小微企业|中小企业|小微企业")),
    ("初创企业", re.compile(r"初创企业|初创型企业|创业企业|初创期")),
    ("重点/龙头企业", re.compile(r"龙头企业|重点企业|链主企业|科技小巨人")),
    ("外资研发/企业", re.compile(r"外资企业|外商投资")),
    ("高校及科研院所", re.compile(r"高等院校|高校|科研院所|科研机构|研发机构")),
    ("创新联合体", re.compile(r"创新联合体")),
    ("孵化器/众创空间", re.compile(r"孵化器|众创空间|科技园|孵化载体")),
    ("研发平台/企业技术中心", re.compile(r"企业技术中心|研发平台|重点实验室|新型研发机构")),
    ("创业团队/创客", re.compile(r"创业团队|创客团队|创新团队|参赛团队|项目团队")),
    ("在校大学生/毕业生", re.compile(r"大学生|高校毕业生|在校生|女大学生|青年创业")),
    ("高层次人才/专家", re.compile(r"高层次人才|领军人才|科技人才|专家|青年英才")),
    ("博士后", re.compile(r"博士后")),
    ("在沪注册主体", re.compile(r"在本市(?:登记)?注册|在沪注册|上海市注册")),
    ("普陀区注册企业", re.compile(r"(?:注册|税务登记)在普陀区|普陀区.{0,6}企业")),
]

FUND_PHRASE = re.compile(
    r"(?:(?:最高|不超过|给予|资助|扶持|补贴|奖励|奖金|经费|资金|拨款|贴息|免租|可达|不少于|不低于|按.{0,12}的)"
    r"[^。；，,\n]{0,22}?"
    r"\d[\d.,]*(?:\s*[-~—至]\s*\d[\d.,]*)?\s*(?:万元|亿元|元|[%％]|个月))"
)

DEADLINE = re.compile(
    r"(?:申报|申请|报名|填报|提交|报送|推荐|受理|申领|征集|评选|开展|网上申报|项目申报).{0,22}"
    r"(?:截止|截至|时间|日期|期限|起止|开放|前完成|前提交|前报送|前受理|止)|"
    r"(?:截止|截至)(?:时间|日期)?[：:为]?|有效期至|起至\s*20\d{2}|评价系统.{0,35}开放"
)
TIME_CUTOFF = re.compile(r"(?<!\d)(?:(20\d{2})\s*[-./年]\s*)?(\d{1,2})\s*[-./月]\s*(\d{1,2})(?=[日号]|\D|$)")
BEFORE_DATE = re.compile(r"(?:于|在)?\s*(?:(20\d{2})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]\s*(?:前|之前|截止|止)")
VALID_YEARS = re.compile(r"自\s*(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日起.{0,20}有效期\s*(\d+)\s*年")
DOC_NUMBER = re.compile(r"[（(]([^（）()\n]{2,12}〔20\d{2}〕\d+号)[)）]")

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
    r"财政局|文物局|教育委员会|知识产权局|人民政府|文化创意产业推进领导小组办公室|海聚英才发展促进会)|"
    r"华东师范大学(?:国家大学)?科技园|华东师范大学科学技术处|工业和信息化部|科学技术部|共青团中央)"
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
}

CONTEST_KEYWORDS = (
    r"大赛|竞赛|挑战杯|创青春|创客中国|创[·•]在上海|海聚英才|中国创翼|"
    r"颠覆性技术创新|创业星|女性创新创业|女性创业|女大学生创新创业|奖评选"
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


def cutoff(lines, published, title=""):
    dates = []
    for index, line in enumerate(lines):
        for clause in re.split(r"[。；;]", line):
            if re.search(r"长期(?:有效|受理|开放)|常年受理", clause) and DEADLINE.search(clause):
                return "长期"
            if m := VALID_YEARS.search(clause):
                if stamp := _safe_date(int(m.group(1)) + int(m.group(4)), m.group(2), m.group(3)):
                    dates.append(((str(int(m.group(1)) + int(m.group(4))), m.group(2), m.group(3)), clause))
                    continue
            if DEADLINE.search(clause):
                if not re.search(r"审核|名单|报送.{0,6}总结|公示|复核", clause) or re.search(
                    r"(?:申请人|企业|申报单位|参赛).{0,15}(?:提交|填报|报名)|截取.{0,6}受理", clause
                ):
                    dates.extend((match.groups(), clause) for match in TIME_CUTOFF.finditer(clause))
                    if not TIME_CUTOFF.search(clause) and len(clause) <= 36 and index + 1 < len(lines):
                        dates.extend((match.groups(), lines[index + 1]) for match in TIME_CUTOFF.finditer(lines[index + 1]))
            elif m := BEFORE_DATE.search(clause):
                if not re.search(r"公示|总结|拨付", clause):
                    dates.append((m.groups(), clause))
    for (year, month, day), clause in reversed(dates):
        year = year or (re.search(r"20\d{2}", clause) or [published[:4]])[0]
        if year and (stamp := _safe_date(year, month, day)):
            return stamp
    if any(re.search(r"(?:本政策|本办法|本意见|本措施).{0,12}长期有效", line) for line in lines):
        return "长期"
    # 仅对申报/征集/竞赛类通知按标题单年份推测是否已过期，避免误杀跨年有效的实施意见/管理办法
    is_notice = bool(re.search(r"申报|申领|征集|评选|大赛|竞赛|报名|通知|指南", title))
    is_normative = bool(re.search(r"实施意见|实施办法|管理办法|若干措施|行动方案", title))
    if is_notice and not is_normative:
        years = [int(y) for y in re.findall(r"(20\d{2})", title)]
        if years:
            max_year = max(years)
            if max_year < int(local_date()[:4]):
                return f"{max_year}-12-31"
    return ""


def extract_support_tags(lines, title=""):
    text = title + "\n" + "\n".join(lines)
    tags = [label for label, pattern in SUPPORT_PATTERNS if pattern.search(text)]
    return "、".join(tags[:5])


def extract_fund_tags(lines):
    found = []
    for line in lines:
        for clause in re.split(r"[。；]", line):
            for m in FUND_PHRASE.finditer(clause):
                phrase = re.sub(r"\s+", "", m.group(0))
                if phrase not in found:
                    found.append(phrase)
                if len(found) >= 3:
                    return "、".join(found)
    return "、".join(found)


def policy_type(title):
    if re.search(r"实施意见|实施办法|管理办法|若干措施|行动方案", title):
        return "扶持政策"
    if re.search(CONTEST_KEYWORDS, title):
        return "大赛政策"
    if re.search(r"人才|专家|博士后|创业培训|创业见习|继续教育|技能提升", title):
        return "人才政策"
    if re.search(r"资质|认定|科技型中小企业评价|创新型、专精特新|高新技术企业|小巨人", title):
        return "资质认定"
    return "扶持政策"


def source_doc_name(lines, title):
    for line in lines[:8]:
        if m := DOC_NUMBER.search(line):
            return f"{m.group(1)} {title}"[:120]
    return title


def publisher(lines, title=""):
    signed = []
    for line in reversed(lines):
        if match := PUBLISHER.fullmatch(line):
            signed.append(match[1])
        elif signed:
            return "、".join(reversed(signed))
    if signed:
        return "、".join(reversed(signed))
    for line in lines:
        if match := re.search(PUBLISHER.pattern + r".{0,12}(?:印发|发布|联合发文|牵头|主办)", line):
            return match[1]
    joined = "\n".join(lines[:5]) + "\n" + title
    if re.search(r"普科合|普陀区", joined):
        return "普陀区科学技术委员会"
    if "沪科" in joined:
        return "上海市科学技术委员会"
    if "沪人社" in joined:
        return "上海市人力资源和社会保障局"
    return ""


def original_date(lines, published):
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


def build_summary(raw_summary, support_text, fund_text, expiry, lines, title):
    core = raw_summary
    if not core:
        for line in lines:
            if (len(line) >= 20
                    and not line.startswith(("http", "附件", "各有关", "各区", "各高校", "各单位", "为深入", "近期，", "日前，"))
                    and not line.endswith(("：", ":"))
                    and not HEADING.fullmatch(line)):
                core = line
                break
    if not core:
        for line in lines:
            if len(line) >= 20 and not line.startswith(("http", "附件")) and not line.endswith(("：", ":")):
                core = line
                break
    core = (core or title).strip()
    tags = []
    if support_text:
        tags.append("支持对象：" + support_text)
    if fund_text:
        tags.append("资助力度：" + fund_text)
    if expiry:
        tags.append("截止：" + expiry)
    if not tags:
        return core[:200]
    suffix = "（" + "；".join(tags) + "）"
    if len(suffix) >= 150:
        return core[:80] + " " + suffix[:118]
    head_len = max(60, 200 - len(suffix) - 1)
    return (core[:head_len] + " " + suffix)[:200]



class PolicyCollector(NoticeCollector):
    cap_option = "max_policies"
    record_kinds = ("policies",)

    def collect(self):
        super().collect()
        cloud_cfg = self.config.get("ssme_cloud") or {}
        if not self.options.get("replay_cache") and cloud_cfg.get("enabled"):
            self.collect_ssme_cloud(cloud_cfg)

    def _resolve_ssme_url(self, orig_url, fallback_url, allowed_hosts):
        if not orig_url:
            return fallback_url
        host = (urlsplit(orig_url).hostname or "").lower()
        if not host_allowed(host, allowed_hosts):
            return fallback_url
        try:
            raw = self.fetch(orig_url, cache_response=False)
            text = raw.decode("utf-8", errors="ignore")[:2000]
            return fallback_url if "页面不存在" in text else orig_url
        except Exception:
            return fallback_url

    def collect_ssme_cloud(self, cfg):
        api_url = cfg["url"]
        page_size = int(cfg.get("page_size", 20))
        max_pages = int(cfg.get("max_pages", 5))
        areas = cfg.get("areas") or ["上海市"]
        categories = cfg.get("categories") or ["申报通知", "政策法规"]
        cap = self.options.get(self.cap_option) or 0
        allowed_hosts = self.http["source_hosts"].get(self.ctx.source_id, ())
        seen_urls = set()
        emitted = 0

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
                        payload = json.loads(raw_resp)
                    except Exception as exc:
                        self.ctx.failure(f"企业服务云接口请求失败：{exc}", api_url)
                        break
                    data_list = ((payload.get("data") or {}).get("respData") or {}).get("dataList") or []
                    if not data_list:
                        break
                    for item in data_list:
                        if cap and emitted >= cap:
                            self.ctx.partial = True
                            return
                        title = clean(item.get("name") or item.get("title") or "")
                        if not title or not self.matches(title, {"type": listing_type, "require_relevance": True}):
                            continue
                        html_content = item.get("content") or ""
                        if not BeautifulSoup(html_content, "lxml").get_text(strip=True):
                            continue
                        orig_url = clean(item.get("originalURL") or "")
                        fallback_url = f"https://shpolicy.ssme.sh.gov.cn/knowledge/#/home?code={item.get('code', '')}"
                        url = self._resolve_ssme_url(orig_url, fallback_url, allowed_hosts)
                        if url in seen_urls:
                            continue
                        seen_urls.add(url)
                        published = str(item.get("publishTime") or "")[:10]
                        att_links = ""
                        if isinstance(item.get("attachments"), list):
                            for att in item["attachments"]:
                                if isinstance(att, dict) and att.get("url"):
                                    att_links += f'<a href="{escape(str(att["url"]))}">{escape(str(att.get("name") or "附件"))}</a>'
                        wrapped = (
                            f"<html><head><title>{escape(title)}</title></head><body>"
                            f"<h1 class='title-info'>{escape(title)}</h1>"
                            f"<div class='titles'>{escape(published)}</div>"
                            f"<div class='wp_articlecontent'>{html_content}{att_links}</div>"
                            f"</body></html>"
                        ).encode("utf-8")
                        try:
                            for entry in self.entries(url, wrapped, published):
                                self.ctx.emit(entry)
                                emitted += 1
                        except Exception as exc:
                            self.ctx.failure(f"企业服务云政策解析失败：{exc}", url)
                    if len(data_list) < page_size:
                        break

    def matches(self, title, listing):
        kind = listing.get("type", "guidance")
        if re.search(r"政策月报|入选名单|遴选结果|拟认定|拟入库|拟支持|拟立项名单|名单公示|火炬统计|专家招募|公开招聘|白名单|创始人研修班|年检|系统维护|维护公告", title):
            return False
        if EXCLUDE_TOPICS.search(title):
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
            r"申报|申领|资助|补贴|扶持|征集|立项|重点专项|科技型中小企业评价|发展扶持专项",
            title,
        ))


    def entries(self, url, raw, listing_date):
        title, article, published, originals = self.parts(url, raw, listing_date)
        lines = article_lines(article)
        title = resolve_title(title, article, lines)
        if title in GENERIC_TITLES or re.search(r"系统维护|维护公告", title) or EXCLUDE_TOPICS.search(title):
            return
        published = original_date(lines, published)
        expiry = cutoff(lines, published, title)
        validity = "结束" if (expiry and expiry != "长期" and expiry < local_date()) else "有效"
        if validity == "结束" and url not in getattr(self, "_keep_expired_urls", ()):
            self.ctx.log("info", f"已截止政策跳过（截止 {expiry}）：{title}", url)
            self.ctx.count("skipped")
            return
        fallback_dept, fallback_region = source_fallback(url)
        department = publisher(lines, title) or fallback_dept
        if "普陀" in title or "普陀区" in department:
            region = "普陀区"
        elif "上海" in title or department.startswith("上海市") or any("上海市" in line for line in lines[:4]):
            region = "上海市"
        elif re.search(r"国家|全国", title):
            region = "国家部委"
        else:
            region = fallback_region

        support_text = extract_support_tags(lines, title)
        fund_text = extract_fund_tags(lines)
        outline, raw_summary = policy_outline(article, lines)
        summary = build_summary(raw_summary, support_text, fund_text, expiry, lines, title)
        kind = policy_type(title)
        names = [x.filename for x in originals[1:]]
        names += [a.get_text(" ", strip=True) + "（小程序）"
                  for a in article.select("a[data-miniprogram-path]") if a.get_text(strip=True)]
        if not names and any("扫码下载附件" in line for line in lines):
            names.append("见原文附件清单（二维码）")

        yield Entry("policies", url, {
            "政策名称": title, "政策类型": kind, "发布部门": department, "所属区域": region,
            "政策摘要": summary, "支持对象": support_text,
            "资助金额/力度": fund_text, "政策发布时间": published,
            "申报截止时间": expiry, "政策有效性": validity,
            "来源": source_doc_name(lines, title), "政策附件": "、".join(names) or "无",
            "原文目录": outline, "标题": title, "分类": kind, "标签": region,
            "文件信息": f"{originals[0].filename}（HTML，{len(raw)} 字节）",
            "上传人": "公开来源采集", "状态": "已采集",
        }, url, evidence_date=published, attachments=originals)
