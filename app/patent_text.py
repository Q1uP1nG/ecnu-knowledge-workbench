"""Patent bibliography checks. Never infer a missing name or chemical index."""
import re
import unicodedata

from .patent_inventors import clean_inventors


FIELDS = ("专利名称", "技术摘要", "发明人")
_SCRIPT = re.compile(r"<(sub|sup)>\s*([^<>]+?)\s*</\1>", re.I)
_DIGITS = "0123456789+-=()"
_MAP = {"sub": str.maketrans(_DIGITS, "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎"),
        "sup": str.maketrans(_DIGITS, "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾")}
_CORRUPT = re.compile(r"�|#imgabs\d+#|</?(?:sub|sup|img)\b|(?:SEQ[？?]ID|CCTCC[？?]No)", re.I)
_MISSING = re.compile(r"^(?:种|本(?:发明|实用新型)(?:公开|提供|涉及|提出)(?:了)?种)(?!植|子|质|群|养|类|苗|畜|猪|鸡|业|源|皮|菌|间|内|属|名)")


def patent_text(value):
    if not isinstance(value, str):
        return value

    def script(match):
        tag, text = match[1].lower(), match[2]
        if all(ch in _DIGITS for ch in text):
            return text.translate(_MAP[tag])
        return ("_" if tag == "sub" else "^") + "(" + text + ")"

    value = re.sub(r"&lt;(/?su[bp])&gt;", r"<\1>", value, flags=re.I)
    return _SCRIPT.sub(script, value)


def suspect_fields(values):
    issues = set()
    for field in FIELDS:
        text = str(values.get(field) or "").strip()
        if _CORRUPT.search(text) or (field != "发明人" and _MISSING.match(text)):
            issues.add(field)
    return issues


def protect_text(previous, incoming):
    """Keep intact fields while allowing status, documents and other updates."""
    bad = suspect_fields(incoming)
    for field in bad:
        incoming.pop(field)
    for field in FIELDS:
        old, new = previous.get(field), incoming.get(field)
        if not old or not new or old == new:
            continue
        if field == "发明人" and clean_inventors(old) == new:
            continue
        before, after = (re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(x)))
                         for x in (old, new))
        if (before == after or ("C-H" in before and before.replace("C-H", "c-h") == after)) and not _SCRIPT.search(str(old)):
            incoming.pop(field)
        elif field == "发明人" and sorted(re.split("[、;]", before)) == sorted(re.split("[、;]", after)):
            incoming.pop(field)
        elif len(before) > len(after) and not suspect_fields({field: old}):
            # Lens snapshots can lose every 一 and entire formula indices.
            it = iter(re.sub("[‐‑-]", "", before))
            if all(ch in it for ch in re.sub("[‐‑-]", "", after)):
                incoming.pop(field)
