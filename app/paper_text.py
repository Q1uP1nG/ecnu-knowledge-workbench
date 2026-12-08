import html
import re


TAG_NAME = (r"(?:(?:jats|mml|mathml):[a-z][\w.-]*|(?:[\w.-]+:)?(?:AbstractText|Abstract|CopyrightInformation|p|div|span|br|i|b|em|"
            r"strong|italic|bold|underline|sub|sup|title|sec|label|section|content|abstract-sec|"
            r"inline-formula|disp-formula|tex-math|math|mrow|mi|mo|mn|msup|msub|semantics|annotation|"
            r"alternatives|xref|ext-link|sc|scp|smallcaps|inf|formula|graphic|hr))")
TAG = re.compile(rf"</?{TAG_NAME}(?=\s|/?>)(?:\s[^<>]*?)?\s*/?>", re.I)
BLOCK = re.compile(r"</?(?:[\w.-]+:)?(?:AbstractText|p|div|br|title|sec|section|abstract-sec)\b", re.I)
COPYRIGHT = re.compile(r"<(?:[\w.-]+:)?CopyrightInformation\b[^>]*>.*?</(?:[\w.-]+:)?CopyrightInformation\s*>",
                       re.I | re.S)
AFFILIATION_SUP = re.compile(r"<(?:[\w.-]+:)?sup\b[^>]*>\s*\d[\d\s,;*†‡]*</(?:[\w.-]+:)?sup\s*>", re.I)
SCRIPT = re.compile(r"<(?:[\w.-]+:)?(sup|sub)\b[^>]*>([^<>]*(?:(?!</?(?:[\w.-]+:)?(?:sup|sub)\b)<[^<>]*>[^<>]*)*)"
                    r"</(?:[\w.-]+:)?\1\s*>", re.I)
AUTHOR_SEPARATORS = re.compile(r"[,，;；、\n]+")
PAPER_TEXT_FIELDS = ("论文标题", "技术摘要", "作者", "第一作者", "通讯作者/联系人")
CNKI_SOURCE = "cnki_manual_export"


def decode_entities(value):
    while (decoded := html.unescape(value)) != value:
        value = decoded
    return value


def script_text(match):
    content = " ".join(TAG.sub("", match[2]).split())
    if not content:
        return ""
    if not re.fullmatch(r"[-+−]?\d+|[A-Za-z]", content):
        content = f"({content})"
    return ("^" if match[1].lower() == "sup" else "_") + content


def clean_paper_text(value, *, author=False, preserve_scripts=True):
    if not isinstance(value, str):
        return None
    value = COPYRIGHT.sub("", decode_entities(value))
    if author:
        value = AFFILIATION_SUP.sub("", value)
    elif preserve_scripts:
        while (rendered := SCRIPT.sub(script_text, value)) != value:
            value = rendered
    value = TAG.sub(lambda match: " " if BLOCK.match(match[0]) else "", value)
    return " ".join(value.split()) or None


def authors_in_credit(value):
    if not (name := clean_paper_text(value, author=True)):
        return ()
    raw = decode_entities(value)
    parts = tuple(part for field in AUTHOR_SEPARATORS.split(name) if (part := field.strip()))
    # A structured single name can be written as "Surname, Given". Split bundled
    # credits only when the markup or the names themselves show separate authors.
    if len(parts) > 1 and TAG.search(raw) and (
            AFFILIATION_SUP.search(raw) or re.search(r"[;；、]", raw)
            or all(" " in part or re.fullmatch(r"[\u3400-\u9fff]{2,5}", part) for part in parts)):
        return parts
    return (name,)


def first_cnki_author(value):
    if not isinstance(value, str):
        return None
    separator = r"[;；、\n]+" if re.search(r"[;；、\n]", value) else r"[,，]+"
    return next((name for part in re.split(separator, value) if (name := clean_paper_text(part, author=True))), None)


def paper_text_changes(values):
    changes = {}
    for index, field in enumerate(PAPER_TEXT_FIELDS):
        old = values.get(field)
        if not isinstance(old, str):
            continue
        decoded = decode_entities(old)
        if decoded == old and not TAG.search(decoded):
            continue
        if index < 2:
            new = clean_paper_text(old)
        else:
            names = authors_in_credit(old)
            new = (names[0] if field == "第一作者" else ",".join(names)) if names else None
        if new != old:
            changes[field] = new
    return changes
