import html
import re

from bs4 import BeautifulSoup, Comment, Tag


TAG_NAME = (r"(?:(?:jats|mml|mathml):[a-z][\w.-]*|(?:[\w.-]+:)?(?:AbstractText|Abstract|CopyrightInformation|p|div|span|br|i|b|em|"
            r"strong|italic|bold|underline|sub|sup|title|sec|label|section|content|abstract-sec|"
            r"inline-formula|disp-formula|tex-math|math|mrow|mi|mo|mn|msup|msub|msubsup|semantics|annotation|"
            r"alternatives|xref|ext-link|sc|scp|smallcaps|inf|formula|graphic|hr))")
TAG = re.compile(rf"</?{TAG_NAME}(?=\s|/?>)(?:\s[^<>]*?)?\s*/?>", re.I)
BLOCK = re.compile(r"</?(?:[\w.-]+:)?(?:AbstractText|p|div|br|title|sec|section|abstract-sec)\b", re.I)
COPYRIGHT = re.compile(r"<(?:[\w.-]+:)?CopyrightInformation\b[^>]*>.*?</(?:[\w.-]+:)?CopyrightInformation\s*>",
                       re.I | re.S)
AFFILIATION_SUP = re.compile(r"<(?:[\w.-]+:)?sup\b[^>]*>\s*\d[\d\s,;*†‡]*</(?:[\w.-]+:)?sup\s*>", re.I)
SCRIPT = re.compile(r"<(?:[\w.-]+:)?(sup|sub)\b[^>]*>([^<>]*(?:(?!</?(?:[\w.-]+:)?(?:sup|sub)\b)<[^<>]*>[^<>]*)*)"
                    r"</(?:[\w.-]+:)?\1\s*>", re.I)
MATHML_SCRIPTS = {"msub": "_", "msup": "^", "msubsup": "_^"}
MATHML_SCRIPT = re.compile(r"<(?:[\w.-]+:)?(?:msub|msup|msubsup)(?=[\s/>])", re.I)
MATHML_BOUNDARY = re.compile(r"<(/?)(?:[\w.-]+:)?(math|semantics|msub|msup|msubsup)(?=[\s/>])"
                             r'''(?:[^<>"']|"[^"]*"|'[^']*')*>''', re.I)
MATHML_ATOM = re.compile(r"[^\W_]+(?:\.\d+)?")
MATHML_SIMPLE_SCRIPT = re.compile(r"[-+−]?\d+(?:\.\d+)?|[^\W\d_]")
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


def mathml_text(fragment):
    soup = BeautifulSoup(fragment, "html.parser")
    nodes = soup.find_all(True)
    rendered = {}
    for node in reversed(nodes):
        name = node.name.rsplit(":", 1)[-1]
        if name in {"annotation", "annotation-xml"}:
            rendered[id(node)] = ("", False)
            continue
        children = [child for child in node.children if not isinstance(child, Comment)]
        elements = [rendered[id(child)] for child in children if isinstance(child, Tag)]
        direct = any(str(child).strip() for child in children if not isinstance(child, Tag))
        scripts = MATHML_SCRIPTS.get(name)
        if scripts and not direct and len(elements) == len(scripts) + 1 and all(part for part, _ in elements):
            base, atom = elements[0]
            result = base if atom else f"({base})"
            for marker, (operand, _) in zip(scripts, elements[1:]):
                result += marker + (operand if MATHML_SIMPLE_SCRIPT.fullmatch(operand) else f"({operand})")
            rendered[id(node)] = (result, False)
        elif not scripts and not direct and len(visible := [item for item in elements if item[0]]) == 1:
            rendered[id(node)] = visible[0]
        else:
            parts = (rendered[id(child)][0] if isinstance(child, Tag) else str(child)
                     for child in children)
            result = "".join(part for part in parts if part.strip()).strip()
            rendered[id(node)] = (result, not elements and bool(MATHML_ATOM.fullmatch(result)))
    return rendered[id(nodes[0])][0] if nodes else None


def escape_mathml_scripts(value):
    # Work on complete fragments. The regular text cleaner still handles the surrounding prose.
    parts, stack = [], []
    cursor = 0
    for token in MATHML_BOUNDARY.finditer(value):
        closing, name = token[1], token[2].lower()
        if not closing:
            if not token[0].endswith("/>"):
                stack.append((name, token.start()))
        elif stack and stack[-1][0] == name:
            _, start = stack.pop()
            if not stack:
                fragment = value[start:token.end()]
                if MATHML_SCRIPT.search(fragment) and (text := mathml_text(fragment)):
                    parts.extend((value[cursor:start], html.escape(text, quote=False)))
                    cursor = token.end()
        else:
            stack.clear()
    if not parts:
        return value, False
    return "".join((*parts, value[cursor:])), True


def clean_paper_text(value, *, author=False, preserve_scripts=True, preserve_mathml=True):
    if not isinstance(value, str):
        return None
    escaped = False
    if not author and preserve_scripts and preserve_mathml:
        while not MATHML_SCRIPT.search(value) and re.search(r"&(?:amp;)*lt;(?:[\w.-]+:)?m(?:ath|sub|sup)", value):
            value = html.unescape(value)
        if MATHML_SCRIPT.search(value):
            value, escaped = escape_mathml_scripts(value)
    value = COPYRIGHT.sub("", value if escaped else decode_entities(value))
    if author:
        value = AFFILIATION_SUP.sub("", value)
    elif preserve_scripts:
        if not escaped and preserve_mathml and MATHML_SCRIPT.search(value):
            value, escaped = escape_mathml_scripts(value)
        while (rendered := SCRIPT.sub(script_text, value)) != value:
            value = rendered
    value = TAG.sub(lambda match: " " if BLOCK.match(match[0]) else "", value)
    if escaped:
        value = html.unescape(value)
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
        if decoded == old and not (TAG.search(decoded) or index < 2 and MATHML_SCRIPT.search(decoded)):
            continue
        if index < 2:
            new = clean_paper_text(old)
        else:
            names = authors_in_credit(old)
            new = (names[0] if field == "第一作者" else ",".join(names)) if names else None
        if new != old:
            changes[field] = new
    return changes
