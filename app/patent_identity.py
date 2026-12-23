import re
import unicodedata


def patent_number_text(number):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(number or ""))).upper()


def patent_number_key(number):
    value = patent_number_text(number)
    value = re.sub(r"^(?:ZL|CN)(?=\d)", "", value)
    return re.sub(r"(?<=\d)[ABCUYS]\d?$", "", value) if re.fullmatch(r"\d{6,11}[ABCUYS]\d?", value) else value


def patent_key(name, number):
    if number := patent_number_key(number):
        return "patent:" + number
    return "title:" + re.sub(r"\W+", "", unicodedata.normalize("NFKC", name)).casefold()


def patent_lookup_keys(keys):
    result = {key: None for key in keys if key}
    for key in tuple(result):
        if re.fullmatch(r"patent:20\d{2}[12389]\d{7}\.[0-9X]", key):
            result[key.split(".")[0]] = None
    return tuple(result)


APPLICATION_NUMBER = re.compile(r"(?:CN|ZL)?(\d{4}[12389]\d{7})(?:\.([0-9X]))?")
SEARCH_NUMBER = re.compile(
    r"(?<![A-Z0-9.])(?:[A-Z]{2})?[A-Z]?\d{6,14}(?:\.[0-9X]|[A-Z]\d{0,2})?(?![A-Z0-9.])"
)
PUBLICATION_NUMBER = re.compile(r"([A-Z]{2})?([A-Z]?\d{6,14})([A-Z]\d{0,2})?")


def application_parts(number):
    return APPLICATION_NUMBER.fullmatch(patent_number_text(number))


def complete_cn_application_number(number, application_date=""):
    bare = patent_number_text(number)
    parts = application_parts(bare)
    if not parts or parts[2] or bare.startswith("ZL"):
        return None
    stem = parts[1]
    year = int(stem[:4])
    if not stem.isascii() or year < 2003 or (year == 2003 and not ("2003-10-01" <= application_date <= "2003-12-31")):
        return None
    remainder = sum(int(digit) * (index % 8 + 2) for index, digit in enumerate(stem)) % 11
    return f"CN{stem}.{'0123456789X'[remainder]}"


def cn_grant_number(application, application_date=""):
    """Format a verified modern application only after the caller establishes grant evidence."""
    parts = application_parts(application)
    if not parts or not parts[2]:
        return None
    expected = complete_cn_application_number(parts[1], application_date or "")
    if expected and expected.endswith("." + parts[2]):
        return "ZL" + expected[2:]
    return None


def patent_search_numbers(query):
    compact = patent_number_text(query)
    if SEARCH_NUMBER.fullmatch(compact):
        return (compact,)
    return tuple(dict.fromkeys(patent_number_text(match[0])
                               for match in SEARCH_NUMBER.finditer(unicodedata.normalize("NFKC", query).upper())))
