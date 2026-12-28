# -*- coding: utf-8 -*-
"""市场配置的读取和本轮搜索词。

市场身份（代码/名称/语种/币种/状态/排序/启用）以主数据_市场表为唯一事实源，
读取走 master_data.load_all() 的 5 分钟缓存，飞书不可用时退回 yaml 文件头部身份兜底——
判型与搜索运行期间不对飞书做实时强依赖。yaml 文件只承载业务参数（搜索参数、词表、
域名名单），新增市场词表文件（{code}_market.yaml）放进来即被自动发现。

未指定市场时只读 tr_market.yaml。搜索计划不读 terms.handwritten（历史组合词存档）。
"""

import os
import random

import yaml

JUDGE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_MARKET = "TR"
DEFAULT_GOOGLE_DOMAIN = "google.com.tr"
SEARCH_ROUND_CAP = 25
RETAINED_TERM_GROUPS = ("english", "competitor_model", "native")

# 跨语言英文别名补充（习惯写法，不属于主数据事实）
_STATIC_ALIASES = {"TURKEY": "TR", "MEXICO": "MX"}
# yaml 头部兜底时的排序（与主数据种子一致）
_YAML_FALLBACK_ORDER = {"TR": 1, "MX": 2}


def _discover_market_files():
    """扫描判型目录下的 {code}_market.yaml，返回 {代码: 文件名}。

    新市场词表文件随代码部署放入即自动注册，不再改这里。TR/MX 兜底防止扫描失败。
    """
    found = {}
    try:
        for fname in sorted(os.listdir(JUDGE_DIR)):
            if fname.endswith("_market.yaml"):
                code = fname[:-len("_market.yaml")].upper()
                if code:
                    found[code] = fname
    except Exception:
        found = {}
    for code, fname in (("TR", "tr_market.yaml"), ("MX", "mx_market.yaml")):
        if code not in found and os.path.exists(os.path.join(JUDGE_DIR, fname)):
            found[code] = fname
    return found


_MARKET_FILES = _discover_market_files()


class SearchMarketError(ValueError):
    """勾选的市场不能开搜。不会改成土耳其。"""


class UnknownMarketError(ValueError):
    """配置页传入了认不出的市场。不会改成土耳其。"""


# ---------- 市场身份层：主数据_市场表驱动，yaml 头部兜底 ----------

def _master_market_rows():
    """主数据市场表行。读不到（飞书不可用且无缓存）返回 None，走 yaml 兜底。"""
    try:
        from app import master_data  # 惰性 import，避免启动顺序依赖
        data, _degraded = master_data.load_all()
    except Exception:
        return None
    rows = (data or {}).get("markets") or []
    return rows or None


def _yaml_identity():
    """从各市场 yaml 头部提取身份，作为主数据不可用时的兜底。"""
    out = {}
    for code, fname in _MARKET_FILES.items():
        try:
            with open(os.path.join(JUDGE_DIR, fname), encoding="utf-8") as handle:
                data = yaml.safe_load(handle) or {}
        except Exception:
            continue
        out[code] = {
            "code": code,
            "name": str(data.get("name") or code),
            "language": str(data.get("language") or ""),
            "currency": str(data.get("currency") or ""),
            "status": "已开通",
            "enabled": True,
            "order": _YAML_FALLBACK_ORDER.get(code, 99),
            "has_terms": True,
        }
    return out


def _identity_map():
    """市场身份快照：{代码: {code,name,language,currency,status,enabled,order,has_terms}}。

    主数据_市场表驱动；主数据不可用时退回 yaml 文件头部身份。has_terms 表示该市场
    是否已部署搜索词表文件（有身份没词表的市场可开通，但搜索/查看词表会被明确拒绝）。
    """
    rows = _master_market_rows()
    out = {}
    for r in rows or []:
        code = str(r.get("市场代码") or "").strip().upper()
        if not code or code in out:
            continue
        try:
            order = int(float(str(r.get("排序") or "99").strip() or 99))
        except (TypeError, ValueError):
            order = 99
        out[code] = {
            "code": code,
            "name": str(r.get("市场名称") or "").strip() or code,
            "language": str(r.get("语种") or "").strip(),
            "currency": str(r.get("币种") or "").strip(),
            "status": str(r.get("状态") or "").strip(),
            "enabled": str(r.get("启用") or "").strip() != "否",
            "order": order,
            "has_terms": code in _MARKET_FILES,
        }
    if out:
        return out
    return _yaml_identity()


def _aliases_map():
    """市场别名表：代码/中文名/英文别名 → 代码。主数据驱动，yaml 兜底。"""
    identity = _identity_map()
    aliases = {}
    for code in identity:
        aliases.setdefault(code, code)
    for code, info in identity.items():
        name = (info.get("name") or "").strip()
        if name:
            aliases.setdefault(name, code)
    for alias, code in _STATIC_ALIASES.items():
        if code in identity:
            aliases.setdefault(alias, code)
    return aliases


def normalize_market_code(code):
    """空值和认不出的代码都当作土耳其。全网搜索的复选框不要走这里。"""
    text = str(code or "").strip()
    if not text:
        return DEFAULT_MARKET
    aliases = _aliases_map()
    if text in aliases:
        return aliases[text]
    upper = text.upper()
    if upper in aliases:
        return aliases[upper]
    return DEFAULT_MARKET


def _known_market_code(code):
    """只认已开通且启用的市场。空值和认不出的代码返回空，不改成土耳其。"""
    text = str(code or "").strip()
    if not text:
        return ""
    aliases = _aliases_map()
    found = aliases.get(text) or aliases.get(text.upper())
    if not found:
        return ""
    if found not in configured_market_codes():
        return ""
    return found


def configured_market_codes():
    """已开通且启用的市场代码，按主数据「排序」字段排。主数据不可用时退回 yaml 清单。"""
    identity = _identity_map()
    codes = [c for c, i in identity.items() if i["enabled"] and i["status"] == "已开通"]
    if codes:
        return sorted(codes, key=lambda c: (identity[c]["order"], c))
    head = [c for c in ("TR", "MX") if c in _MARKET_FILES]
    tail = [c for c in _MARKET_FILES if c not in head]
    return head + tail


def configured_markets():
    """供页面画复选框。市场身份来自主数据_市场表；has_terms=已部署搜索词表。"""
    identity = _identity_map()
    items = []
    for code in configured_market_codes():
        info = identity.get(code) or {}
        items.append({
            "code": code,
            "name": info.get("name") or code,
            "has_terms": bool(_MARKET_FILES.get(code)),
        })
    return items


def view_market_code(code=None):
    """配置页查看用。没传市场时看土耳其。认不出就拒绝，不改成土耳其。"""
    if code is None:
        return DEFAULT_MARKET
    text = str(code).strip()
    if not text:
        return DEFAULT_MARKET
    found = _known_market_code(text)
    if not found:
        raise UnknownMarketError("无法识别的市场")
    return found


_TERM_CLASS_LABELS = {
    "english": "英文词",
    "competitor_model": "竞品型号",
    "native": "本地词",
    "slot": "造词",
}
_KEYWORD_CLASS_LABELS = {
    "vet_marker": "兽医标记",
    "device": "设备",
    "accessory": "配件",
    "consumable": "耗材",
    "pharma": "药品",
    "livestock": "畜牧",
    "clinic": "诊所",
    "platform": "平台",
    "china_overseas": "中国海外",
    "manufacturer_hard": "制造商硬词",
    "manufacturer_soft": "制造商软词",
    "gov_suffix": "政府后缀",
}
_DOMAIN_LIST_LABELS = (
    ("local_domains", "本地域名"),
    ("brand_domains", "品牌域名"),
    ("content_blacklist", "内容黑名单"),
    ("directories", "目录站"),
)


def search_term_rows(market_code):
    """本轮搜索真正会用的词。市场代码必须已经认过。"""
    rows = []
    for source, text in planned_search_terms(market_code):
        rows.append({
            "词条": text,
            "词类": _TERM_CLASS_LABELS.get(source, source),
            "备注": "",
            "启用": True,
        })
    return rows


def keyword_rows(keywords):
    """只展开这份词表里已有的词。空列表保持为空，不另找一份词表。"""
    rows = []
    if not isinstance(keywords, dict):
        return rows
    for key, words in keywords.items():
        if not isinstance(words, (list, tuple)):
            continue
        label = _KEYWORD_CLASS_LABELS.get(key, str(key))
        for word in words:
            text = " ".join(str(word or "").split())
            if not text:
                continue
            rows.append({"词条": text, "词类": label, "备注": "", "启用": True})
    return rows


def domain_rows(market):
    """本地域名、品牌域名、内容黑名单、目录站。空列表保持为空。"""
    rows = []
    source = market or {}
    for key, label in _DOMAIN_LIST_LABELS:
        items = source.get(key) or []
        if not isinstance(items, (list, tuple)):
            continue
        for item in items:
            text = str(item or "").strip()
            if not text:
                continue
            rows.append({"域名": text, "名单类型": label, "备注": "", "启用": True})
    return rows


def market_config_view(code=None):
    """规则配置中心查看一个市场正在使用的搜索词、判型词和域名。只读文件。"""
    key = view_market_code(code)
    if key not in _MARKET_FILES:
        identity = _identity_map()
        name = (identity.get(key) or {}).get("name") or key
        raise UnknownMarketError(
            f"「{name}」已开通但尚未配置搜索词表文件（{key.lower()}_market.yaml），没有可查看的词表")
    market = load_market(key)
    return {
        "code": key,
        "name": str((market or {}).get("name") or key),
        "markets": [m for m in configured_markets() if m.get("has_terms")],
        "search_terms": search_term_rows(key),
        "keywords": keyword_rows((market or {}).get("judge_keywords") or {}),
        "domains": domain_rows(market),
    }


def market_label(code):
    """进度文案用的市场名。认不出就返回空。优先主数据身份，无词表市场也能显示名。"""
    found = _known_market_code(code)
    if not found:
        return ""
    identity = _identity_map()
    name = (identity.get(found) or {}).get("name") or ""
    if name:
        return name
    data = load_market(found)
    return str((data or {}).get("name") or found)


def plan_search_markets(selected):
    """勾选了哪些市场就跑哪些，并按配置顺序排列。

    空选择、空代码、无法识别的代码都拒绝整次请求，不会变成土耳其。
    """
    if isinstance(selected, str):
        items = [selected]
    elif isinstance(selected, (list, tuple)):
        items = list(selected)
    else:
        raise SearchMarketError("请至少选择一个市场")
    if not items:
        raise SearchMarketError("请至少选择一个市场")
    texts = [str(item or "").strip() for item in items]
    if not any(texts):
        raise SearchMarketError("请至少选择一个市场")
    chosen = []
    for text in texts:
        code = _known_market_code(text)
        if not code:
            raise SearchMarketError(f"无法识别的市场「{text or '空'}」，本次搜索已取消")
        if code not in _MARKET_FILES:
            identity = _identity_map()
            name = (identity.get(code) or {}).get("name") or code
            raise SearchMarketError(
                f"市场「{name}」已开通但尚未配置搜索词表（缺 {code.lower()}_market.yaml），本次搜索已取消")
        if code not in chosen:
            chosen.append(code)
    if not chosen:
        raise SearchMarketError("请至少选择一个市场")
    return [code for code in configured_market_codes() if code in chosen]


def search_selection_key(codes):
    """30 秒缓存按这次勾选的组合区分。含土耳其也不等于只搜土耳其。"""
    return ",".join(plan_search_markets(codes))


def market_path(code=None):
    key = normalize_market_code(code)
    fname = _MARKET_FILES.get(key)
    if not fname:
        identity = _identity_map()
        name = (identity.get(key) or {}).get("name") or key
        raise SearchMarketError(
            f"市场「{name}」尚未配置搜索词表（缺 {key.lower()}_market.yaml）")
    return os.path.join(JUDGE_DIR, fname)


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

    先收下 english、competitor_model、native 里没被停用的手写词。
    剩余名额从 term_structure 的前缀 × 产品词 × 角色词里抽，空前缀不加词。
    deprecated_terms 和已选词都跳过。不使用 terms.handwritten。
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
    # 兼容旧键名 animal（role_combo 存档槽搜索不读，无需兼容）
    legacy_animal = term_groups.get("animal") or []
    if legacy_animal:
        merged = list(term_groups.get("native") or [])
        merged.extend(item for item in legacy_animal if item not in merged)
        term_groups["native"] = merged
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
