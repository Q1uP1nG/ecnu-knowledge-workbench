import re
import unicodedata
from urllib.parse import urlsplit, urlunsplit

from .db import digest


def is_policy_navigation(text):
    return (text in {"打印本页", "关闭窗口", "打印", "关闭", "分享：", "分享:", "政策解读", "新闻标签：", "新闻标签:"}
            or text.startswith(("图解：", "图解:"))
            or text.startswith("《") and text.endswith("》政策解读")
            or bool(re.fullmatch(r".{0,30}发表于\s*20\d{2}[./-]\d{1,2}[./-]\d{1,2}\s*[|｜]\s*点击数\s*\d+", text)))


def canonical_policy_url(url):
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
