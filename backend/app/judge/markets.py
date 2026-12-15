# -*- coding: utf-8 -*-
"""市场配置的读取和本轮搜索词。

未指定市场时只读 tr_market.yaml。搜索计划不读 terms.role_combo。
"""

import os
import random

import yaml

JUDGE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_MARKET = "TR"
DEFAULT_GOOGLE_DOMAIN = "google.com.tr"
SEARCH_ROUND_CAP = 25
RETAINED_TERM_GROUPS = ("english", "competitor_model", "animal")

_MARKET_FILES = {
    "TR": "tr_market.yaml",
    "MX": "mx_market.yaml",
}
_MARKET_ALIASES = {
    "TR": "TR",
    "TURKEY": "TR",
    "土耳其": "TR",
    "MX": "MX",
    "MEXICO": "MX",
    "墨西哥": "MX",
}


def normalize_market_code(code):
    """空值和认不出的代码都当作土耳其。"""
    text = str(code or "").strip()
    if not text:
        return DEFAULT_MARKET
    upper = text.upper()
    if upper in _MARKET_ALIASES:
        return _MARKET_ALIASES[upper]
    if text in _MARKET_ALIASES:
        return _MARKET_ALIASES[text]
    return DEFAULT_MARKET


def market_path(code=None):
    key = normalize_market_code(code)
    return os.path.join(JUDGE_DIR, _MARKET_FILES[key])


def load_market(code=None):
    """读取一份市场 yaml。未指定时只打开土耳其文件。"""
    with open(market_path(code), encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


def search_params(market):
    """SerpAPI 的 gl、hl、google_domain。缺 google_domain 时用 google.com.tr。"""
    search = (market or {}).get("search") or {}
    return {
        "gl": str(search.get("gl") or "tr"),
        "hl": str(search.get("hl") or "tr"),
        "google_domain": str(search.get("google_domain") or DEFAULT_GOOGLE_DOMAIN),
    }


def serp_query_params(query, locale, num=10, start=0):
    """拼 SerpAPI 查询参数。不含 api_key，调用方再补。"""
    locale = locale or {}
    return {
        "engine": "google",
        "q": query,
        "gl": locale.get("gl") or "tr",
        "hl": locale.get("hl") or "tr",
        "google_domain": locale.get("google_domain") or DEFAULT_GOOGLE_DOMAIN,
        "num": num,
        "start": start,
    }


def _term_key(text):
    return " ".join(str(text or "").strip().casefold().split())


def planned_search_terms(market_code=None, cap=SEARCH_ROUND_CAP, groups=RETAINED_TERM_GROUPS):
    """本轮最多 cap 条。

    先收下 english、competitor_model、animal 里没被停用的手写词。
    剩余名额从 term_structure 的前缀 × 产品词 × 角色词里抽，空前缀不加词。
    deprecated_terms 和已选词都跳过。不使用 terms.role_combo。
    返回 [(来源, 搜索词), ...]。
    """
    market = load_market(market_code)
    banned = set()
    for item in market.get("deprecated_terms") or []:
        key = _term_key(item)
        if key:
            banned.add(key)
    chosen = []
    seen = set()

    def take(source, text):
        cleaned = " ".join(str(text or "").split())
        key = _term_key(cleaned)
        if not key or key in banned or key in seen or len(chosen) >= cap:
            return False
        seen.add(key)
        chosen.append((source, cleaned))
        return True

    term_groups = market.get("terms") or {}
    for source in groups:
        for item in term_groups.get(source) or []:
            take(source, item)

    structure = market.get("term_structure") or {}
    prefixes = list(structure.get("prefix") if structure.get("prefix") is not None else [""])
    products = [str(item).strip() for item in (structure.get("product") or []) if str(item).strip()]
    roles = [str(item).strip() for item in (structure.get("role") or []) if str(item).strip()]
    combos = []
    for prefix in prefixes:
        prefix = str(prefix or "").strip()
        for product in products:
            for role in roles:
                text = " ".join(part for part in (prefix, product, role) if part)
                key = _term_key(text)
                if not key or key in banned or key in seen:
                    continue
                combos.append(text)
    random.shuffle(combos)
    room = cap - len(chosen)
    for text in combos[:room]:
        take("slot", text)
    random.shuffle(chosen)
    return chosen
