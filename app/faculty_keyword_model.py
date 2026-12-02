import json
import os
import re
import time
import unicodedata
from functools import cache
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .collectors.faculty import balanced_brackets, is_campus_url, is_generated_research_detail, keyword_key, split_keyword_terms


MODEL = "deepseek-flash"
HOST = "api.deepseek.com"
ENDPOINT = f"https://{HOST}/chat/completions"
TIMEOUT = 20
MAX_RESPONSE_BYTES = 65_536
REDACTED = "[已隐去]"
CONTACT_LABEL = re.compile(
    r"^\s*(?:联系方式|联系(?:电话|邮箱|地址)|手机(?:号码)?|座机|电话|邮箱|电子邮件|办公(?:地址|地点)|"
    r"传真|微信|QQ|e-?mail|tel(?:ephone)?|phone|fax)\s*[:：]", re.I,
)
CONTACT_TEXT = re.compile(
    r"https?://[^\s，；。、]+|[\w.+-]+[@＠][\w.-]+\.[a-z]{2,}|"
    r"(?<![0-9])(?:[+＋]?86[-\s]?)?1[3-9]\d(?:[-\s]?\d){8}(?![0-9])|"
    r"(?<![0-9])(?:[（(]0\d{2,3}[）)]\s*|0\d{2,3}[-\s])\d{7,8}(?![0-9])", re.I,
)
OBFUSCATED_CONTACT = re.compile(r"[\[(]\s*(?:at|dot|艾特)\s*[\])]", re.I)
BARE_LINK = re.compile(
    r"(?<![\w.])(?:[a-z][a-z0-9-]*\.)+(?:edu\.cn|com|org|net|cn|io|edu)"
    r"(?=[:/\s)\]。；，,]|$)(?::\d+)?(?:/[^\s；。，、]+)?", re.I,
)
FRAGMENT = re.compile(r"^(?:[a-z0-9][a-z0-9 &/+.-]*-(?:based|driven)?|optimization|analysis|modeling|研究|方法)$", re.I)


@cache
def prompt_v3():
    return Path(__file__).with_name("faculty_keyword_prompt_v3.txt").read_text(encoding="utf-8").strip()


def deepseek_keyword_key():
    dedicated = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if dedicated:
        return dedicated
    base = os.environ.get("LLM_API_BASE", "").strip().rstrip("/")
    model = os.environ.get("LLM_MODEL", "").strip()
    if base in {f"https://{HOST}", f"https://{HOST}/v1"} and model == MODEL:
        return os.environ.get("LLM_API_KEY", "").strip()
    return ""


def public_research_source(values, source_url):
    detail = str(values.get("研究方向详述") or "").strip()
    if not detail or not is_campus_url(source_url) or urlsplit(source_url).port not in (None, 80, 443):
        return None
    if is_generated_research_detail(detail):
        return None
    safe_lines = []
    for raw in detail.splitlines():
        normalized = unicodedata.normalize("NFKC", raw)
        if CONTACT_LABEL.match(normalized) or OBFUSCATED_CONTACT.search(normalized):
            continue
        safe_lines.append(BARE_LINK.sub(REDACTED, CONTACT_TEXT.sub(REDACTED, raw)))
    sanitized = "\n".join(safe_lines)
    for field in ("姓名", "联系邮箱"):
        value = str(values.get(field) or "").strip()
        if len(value) >= 2:
            variants = {value, *(part.strip() for part in re.split(r"[()（）/／,，]", value))}
            for variant in sorted(variants, key=len, reverse=True):
                if len(variant) >= 2:
                    sanitized = re.sub(re.escape(variant), REDACTED, sanitized, flags=re.I)
    sanitized = sanitized.strip()
    return sanitized if len(sanitized) <= 6000 and sanitized.replace(REDACTED, "").strip() else None


def serialize_keyword_terms(terms):
    labels = {}
    for term in terms:
        label = " ".join(term.split())
        if list(split_keyword_terms(label)) != [label]:
            label = f"（{label}）"
        labels.setdefault(keyword_key(term), label)
    return ",".join(labels.values()) or None


def validate_topics(source, content):
    result = json.loads(content)
    if not isinstance(result, dict) or result.keys() != {"topics"}:
        raise ValueError("模型主题结构无效")
    topics = result["topics"]
    if not isinstance(topics, list) or len(topics) > 12:
        raise ValueError("模型主题结构无效")
    accepted = []
    for topic in topics:
        if not isinstance(topic, dict) or topic.keys() != {"term", "evidence"}:
            continue
        term, quote = topic["term"], topic["evidence"]
        if not isinstance(term, str) or not isinstance(quote, str) or term != term.strip() or not 2 <= len(term) <= 60:
            continue
        if not quote or term not in quote or quote not in source or REDACTED in term or balanced_brackets(term) != term:
            continue
        if not FRAGMENT.fullmatch(keyword_key(term)):
            accepted.append(term)
    return serialize_keyword_terms(accepted)


class KeywordProviderError(ValueError):
    pass


class KeywordModel:
    def __init__(self, client, key):
        self.client = client
        self.key = key

    def extract(self, source):
        payload = {"model": MODEL, "thinking": {"type": "disabled"}, "temperature": 0, "max_tokens": 900,
                   "response_format": {"type": "json_object"}, "messages": [
                       {"role": "system", "content": prompt_v3()},
                       {"role": "user", "content": json.dumps({"研究方向详述": source}, ensure_ascii=False)},
                   ]}
        deadline = time.monotonic() + TIMEOUT
        try:
            with self.client.stream("POST", ENDPOINT, json=payload,
                                    headers={"Authorization": f"Bearer {self.key}"}, timeout=TIMEOUT) as response:
                response.raise_for_status()
                raw = bytearray()
                for chunk in response.iter_bytes(8_192):
                    if time.monotonic() > deadline or len(raw) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise KeywordProviderError("DeepSeek 关键词响应超时或过大")
                    raw.extend(chunk)
        except httpx.HTTPStatusError as exc:
            raise KeywordProviderError(f"DeepSeek 关键词请求失败（HTTP {exc.response.status_code}）") from None
        except httpx.RequestError:
            raise KeywordProviderError("DeepSeek 关键词服务连接失败或超时") from None
        try:
            choice = json.loads(raw)["choices"][0]
            if choice.get("finish_reason") != "stop":
                return None
            return validate_topics(source, choice["message"]["content"])
        except (AttributeError, KeyError, IndexError, TypeError, ValueError):
            return None
