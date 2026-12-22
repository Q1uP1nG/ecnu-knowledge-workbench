"""Conservative Chinese/romanized inventor matching for patent bibliographies."""
import re
import unicodedata
from collections import defaultdict

from pypinyin import lazy_pinyin


def _aliases(name):
    parts = lazy_pinyin(name, v_to_u=True)
    split = 2 if len(name) > 2 and name.startswith(("欧阳", "司马", "上官", "诸葛", "司徒", "公孙")) else 1
    surname, given = "".join(parts[:split]), "".join(parts[split:])
    return {surname + given, given + surname}


def analyze_inventors(value):
    """Return display text and whether a possible alias still needs review.

    Full pinyin alone is ambiguous. Require a one-to-one repeated pair layout
    or two matching ordered language blocks. Keep unmatched names verbatim.
    """
    if not isinstance(value, str) or not re.search(r"[A-Za-zＡ-Ｚａ-ｚ]", value) or not re.search(r"[㐀-鿿]", value):
        return value, False
    names = [s.strip() for s in re.split(r"[、;；\n]+", value) if s.strip()]
    aliases, latin = defaultdict(list), defaultdict(list)
    for i, name in enumerate(names):
        text = unicodedata.normalize("NFKC", name).strip()
        if re.fullmatch(r"[㐀-鿿]{2,4}", text):
            for alias in _aliases(text):
                aliases[alias].append(i)
        elif re.fullmatch(r"[a-zA-Z]+(?:[ ,'-]+[a-zA-Z]+)+", text):
            latin[re.sub("[ ,'-]", "", text.lower())].append(i)
    hits = aliases.keys() & latin.keys()
    if not hits:
        return value, False
    pairs = {latin[a][0]: aliases[a][0] for a in hits if len(aliases[a]) == len(latin[a]) == 1}
    if len(pairs) != len(hits) or len(set(pairs.values())) != len(pairs):
        return value, True
    remove = set()
    for i, j in pairs.items():
        if abs(i - j) == 1 and (pairs.get(i - 2) == j - 2 or pairs.get(i + 2) == j + 2):
            remove.add(i)
    n = len(pairs)
    if n >= 2 and len(names) == 2 * n and (all(pairs.get(i) == i + n for i in range(n))
                                          or all(pairs.get(i + n) == i for i in range(n))):
        remove.update(pairs)
    if not remove:
        return value, True
    return "、".join(name for i, name in enumerate(names) if i not in remove), len(remove) != n


def clean_inventors(value):
    return analyze_inventors(value)[0]
