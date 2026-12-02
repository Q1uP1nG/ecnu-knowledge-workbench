import re
import unicodedata
from datetime import date, datetime

from .patent_identity import patent_key, patent_number_text


APPLICATION_PUBLICATION = "application_publication"
GRANT_ANNOUNCEMENT = "grant_announcement"
PUBLICATION = "publication"
STAGE_ORDER = {PUBLICATION: 0, APPLICATION_PUBLICATION: 1, GRANT_ANNOUNCEMENT: 2}
DOCUMENT_NUMBER = re.compile(r"(?P<country>[A-Z]{2})?(?P<number>[A-Z]?\d+(?:[./,-]\d+)*)(?P<kind>[A-Z]\d{0,2})?")
DATE = re.compile(r"(\d{4})([-/.])(\d{1,2})\2(\d{1,2})")
CHINESE_DATE = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日?")


def patent_date(value):
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or "")))
    if match := DATE.fullmatch(text):
        parts = match.group(1, 3, 4)
    elif match := CHINESE_DATE.fullmatch(text):
        parts = match.groups()
    else:
        return ""
    try:
        return date(*map(int, parts)).isoformat()
    except ValueError:
        return ""


def publication_stage(kind_code, jurisdiction=""):
    if kind_code.startswith("A"):
        return APPLICATION_PUBLICATION
    if kind_code.startswith(("B", "C", "U", "S", "Y")) or (jurisdiction == "CN" and kind_code.startswith("D")):
        return GRANT_ANNOUNCEMENT
    return PUBLICATION


def publication_document(number, *, jurisdiction="", kind_code="", stage=None, pub_date=""):
    match = DOCUMENT_NUMBER.fullmatch(patent_number_text(number))
    if not match or match["country"] == "ZL":
        return None
    country = str(jurisdiction or "").strip().upper()
    kind = str(kind_code or "").strip().upper()
    # A number that already includes a country or kind must agree with the separate source metadata.
    if (not re.fullmatch(r"(?:[A-Z]{2})?", country) or not re.fullmatch(r"(?:[A-Z]\d{0,2})?", kind)
            or country and match["country"] and country != match["country"]
            or kind and match["kind"] and kind != match["kind"]):
        return None
    doc_number = match["number"]
    country = country or match["country"] or ""
    kind = kind or match["kind"] or ""
    return {"jurisdiction": country, "doc_number": doc_number, "kind_code": kind,
            "full_number": country + doc_number + kind, "stage": stage or publication_stage(kind, country),
            "pub_date": patent_date(pub_date), "normalized_key": patent_key("", country + doc_number)}


def publication_summary(documents):
    selected = max(documents, key=lambda doc: (STAGE_ORDER[doc["stage"]], doc["pub_date"], doc["full_number"]),
                   default=None)
    return {"公开/公告号": selected["full_number"] if selected else "",
            "公开/公告日": selected["pub_date"] if selected else ""}
