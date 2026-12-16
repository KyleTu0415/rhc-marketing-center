# -*- coding: utf-8 -*-
"""从官网 HTML 提取国家指纹。空串表示没识别到。

取信顺序：html lang、meta 地理、footer 国名、正文区号、联系页路径。
语言和区号冲突时信区号：多语言切换会改 lang，电话国家码不会。
"""

import re

# 电话国家码。main._country_from_phone 引用这一份。最长前缀优先。
CALLING_CODE_COUNTRY = {
    "90": "Turkey",
    "52": "Mexico",
    "55": "Brazil",
    "54": "Argentina",
    "44": "UK",
    "49": "Germany",
    "33": "France",
    "39": "Italy",
    "34": "Spain",
    "7": "Russia",
    "91": "India",
    "48": "Poland",
    "20": "Egypt",
    "27": "South Africa",
    "971": "United Arab Emirates",
    "966": "Saudi Arabia",
    "57": "Colombia",
    "56": "Chile",
    "234": "Nigeria",
    "254": "Kenya",
    "233": "Ghana",
    "255": "Tanzania",
    "31": "Netherlands",
    "40": "Romania",
    "420": "Czech Republic",
    "36": "Hungary",
    "380": "Ukraine",
    "66": "Thailand",
    "84": "Vietnam",
    "63": "Philippines",
    "62": "Indonesia",
    "60": "Malaysia",
    "95": "Myanmar",
}

# html lang 主语言。en、es 不映射。ar / ru 不是单一国家。
# es-MX 在 _from_lang 里单独记为 Mexico，不从这里用前两位 es 推出 Spain。
_LANG_MARKET = {
    "tr": "Turkey",
    "de": "Germany",
    "fr": "France",
    "it": "Italy",
    "pt": "Portugal",
    "pl": "Poland",
    "ar": "阿拉伯语区",
    "nl": "Netherlands",
    "ru": "东欧区",
}

# geo.region / og:locale 的国家码。AR 在这里是阿根廷，不是阿拉伯语。
_ISO_COUNTRY = {
    "TR": "Turkey",
    "DE": "Germany",
    "ES": "Spain",
    "FR": "France",
    "IT": "Italy",
    "PT": "Portugal",
    "PL": "Poland",
    "NL": "Netherlands",
    "RU": "Russia",
    "BR": "Brazil",
    "AR": "Argentina",
    "CO": "Colombia",
    "CL": "Chile",
    "NG": "Nigeria",
    "KE": "Kenya",
    "ZA": "South Africa",
    "EG": "Egypt",
    "GH": "Ghana",
    "TZ": "Tanzania",
    "GB": "UK",
    "UK": "UK",
    "RO": "Romania",
    "CZ": "Czech Republic",
    "HU": "Hungary",
    "UA": "Ukraine",
    "TH": "Thailand",
    "VN": "Vietnam",
    "PH": "Philippines",
    "ID": "Indonesia",
    "MY": "Malaysia",
    "MM": "Myanmar",
    "MX": "Mexico",
    "IN": "India",
    "AE": "United Arab Emirates",
    "SA": "Saudi Arabia",
    "US": "United States",
    "CA": "Canada",
    "AU": "Australia",
    "NZ": "New Zealand",
}

# 搜索词表里的英文国名，外加地址里常见的同义写法。城市词以后再补。
_COUNTRY_NAMES = (
    ("United Arab Emirates", "United Arab Emirates"),
    ("Czech Republic", "Czech Republic"),
    ("South Africa", "South Africa"),
    ("United Kingdom", "UK"),
    ("Netherlands", "Netherlands"),
    ("Philippines", "Philippines"),
    ("Argentina", "Argentina"),
    ("Australia", "Australia"),
    ("Indonesia", "Indonesia"),
    ("Colombia", "Colombia"),
    ("Germany", "Germany"),
    ("Hungary", "Hungary"),
    ("Malaysia", "Malaysia"),
    ("Myanmar", "Myanmar"),
    ("Nigeria", "Nigeria"),
    ("Romania", "Romania"),
    ("Tanzania", "Tanzania"),
    ("Thailand", "Thailand"),
    ("Ukraine", "Ukraine"),
    ("Vietnam", "Vietnam"),
    ("Brazil", "Brazil"),
    ("Canada", "Canada"),
    ("Chile", "Chile"),
    ("Egypt", "Egypt"),
    ("France", "France"),
    ("Ghana", "Ghana"),
    ("India", "India"),
    ("Italy", "Italy"),
    ("Kenya", "Kenya"),
    ("México", "Mexico"),
    ("Mexico", "Mexico"),
    ("Poland", "Poland"),
    ("Portugal", "Portugal"),
    ("Russia", "Russia"),
    ("Spain", "Spain"),
    ("Turkey", "Turkey"),
    ("UK", "UK"),
)

# 现有联系页路径里，能单独指出语言的几条。/contact、/about、/contacto 不加。
# contacto 在墨西哥网站里也用，不能据此写成 Spain。
_PATH_RULES = (
    ("contactez-nous", "France"),
    ("impressum", "Germany"),
    ("contatti", "Italy"),
    ("kontakt", "Germany"),
)

_HTML_OPEN_RE = re.compile(r"<html\b([^>]*)>", re.I)
_LANG_ATTR_RE = re.compile(r"""\blang\s*=\s*['"]?([A-Za-z]{2})""", re.I)
_META_RE = re.compile(r"<meta\b[^>]*>", re.I)
_ATTR_RE = re.compile(
    r"""\b(name|property|content)\s*=\s*(['"])(.*?)\2""",
    re.I | re.S,
)
_FOOTER_RE = re.compile(r"<footer\b[^>]*>(.*?)</footer>", re.I | re.S)
_ADDRESS_RE = re.compile(r"<address\b[^>]*>(.*?)</address>", re.I | re.S)
_TEL_RE = re.compile(r"""href\s*=\s*['"]tel:([^'"]+)""", re.I)
_PATH_RE = re.compile(
    r"(?<![A-Za-z])("
    + "|".join(re.escape(token) for token, _country in _PATH_RULES)
    + r")(?![A-Za-z])",
    re.I,
)
_COUNTRY_RE = re.compile(
    r"\b(" + "|".join(re.escape(name) for name, _canon in _COUNTRY_NAMES) + r")\b",
    re.I,
)
_COUNTRY_CANON = {name.casefold(): canon for name, canon in _COUNTRY_NAMES}


def _calling_country(raw):
    """电话国家码。逻辑与 main._country_from_phone 相同，最长前缀优先。"""
    text = str(raw or "")
    if not text.strip():
        return ""
    codes = sorted(CALLING_CODE_COUNTRY, key=len, reverse=True)
    for part in re.split(r"[;；]", text):
        compact = re.sub(r"[^\d+]", "", part)
        plus = compact.find("+")
        if plus < 0:
            continue
        digits = re.sub(r"\D", "", compact[plus + 1:])
        if not digits:
            continue
        for code in codes:
            if digits.startswith(code):
                return CALLING_CODE_COUNTRY[code]
    return ""


def _strip_markup(html):
    text = re.sub(r"(?is)<script\b[^>]*>.*?</script>", " ", html or "")
    text = re.sub(r"(?is)<style\b[^>]*>.*?</style>", " ", text)
    text = re.sub(r"(?is)<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _from_lang(html):
    match = _HTML_OPEN_RE.search(html or "")
    if not match:
        return ""
    lang = re.search(
        r"""\blang\s*=\s*['"]?([A-Za-z]{2,3}(?:[-_][A-Za-z]{2})?)""",
        match.group(1) or "",
        re.I,
    )
    if not lang:
        return ""
    token = lang.group(1).casefold().replace("-", "_")
    # en_US 是 CMS 默认语言，不代表注册地。
    if token == "en_us":
        return ""
    # es-MX 是墨西哥。单独的 es、es-ES 和 en 一样，语言本身不写国家。
    if token == "es_mx":
        return "Mexico"
    if token in ("es", "es_es"):
        return ""
    return _LANG_MARKET.get(token[:2], "")


def _meta_attr(tag, key):
    for name, _quote, value in _ATTR_RE.findall(tag or ""):
        if name.casefold() == key:
            return re.sub(r"\s+", " ", value).strip()
    return ""


def _from_iso(token):
    code = re.match(r"([A-Za-z]{2})", token or "")
    if not code:
        return ""
    return _ISO_COUNTRY.get(code.group(1).upper(), "")


def _from_meta(html):
    region = ""
    place = ""
    locale = ""
    for tag in _META_RE.findall(html or ""):
        name = (_meta_attr(tag, "name") or _meta_attr(tag, "property")).casefold()
        content = _meta_attr(tag, "content")
        if not content:
            continue
        if name == "geo.region" and not region:
            region = _from_iso(content)
        elif name == "geo.placename" and not place:
            found = _COUNTRY_RE.search(content)
            if found:
                place = _COUNTRY_CANON.get(found.group(1).casefold(), "")
        elif name == "og:locale" and not locale:
            token = content.casefold().replace("-", "_")
            # en_US 是 CMS 默认 locale，视为没有这条证据。
            # es、es-ES 同样不写国家。es-MX 继续走后面的国家码。
            if token in ("en_us", "es", "es_es") or token.startswith(("en_us_", "es_es_")):
                continue
            parts = re.split(r"[_-]", content)
            if len(parts) >= 2:
                locale = _from_iso(parts[1])
            if not locale and parts:
                locale = _LANG_MARKET.get(parts[0].casefold(), "")
    return region or place or locale


def _from_footer(html, whole_if_bare):
    """有 footer/address 才扫国名。纯文本（判型证据）没有这些标签，整段都扫。"""
    chunks = _FOOTER_RE.findall(html or "") + _ADDRESS_RE.findall(html or "")
    if chunks:
        text = _strip_markup(" ".join(chunks))
    elif whole_if_bare:
        text = _strip_markup(html or "")
    else:
        return ""
    found = _COUNTRY_RE.search(text)
    if not found:
        return ""
    return _COUNTRY_CANON.get(found.group(1).casefold(), "")


def _from_phone(html):
    raw = html or ""
    tels = _TEL_RE.findall(raw)
    visible = _strip_markup(raw)
    blob = " ; ".join(tels + [visible])
    return _calling_country(blob)


def _from_path(url):
    match = _PATH_RE.search(url or "")
    if not match:
        return ""
    token = match.group(1).casefold()
    for name, country in _PATH_RULES:
        if name == token:
            return country
    return ""


def collect_fingerprint_hits(html, url="", allow_lang=True):
    """每一路各自的国家。空串表示这路没有。取信顺序不在这里决定。"""
    html = html or ""
    url = url or ""
    return {
        "lang": _from_lang(html) if allow_lang else "",
        "meta": _from_meta(html),
        "footer": _from_footer(html, whole_if_bare=not allow_lang),
        "phone": _from_phone(html),
        "path": _from_path(url if url else html),
    }


def _fingerprint_choice(hits):
    """指纹内部的取信顺序。语言和区号冲突时不信语言。"""
    hits = hits or {}
    lang = hits.get("lang") or ""
    meta = hits.get("meta") or ""
    footer = hits.get("footer") or ""
    phone = hits.get("phone") or ""
    path = hits.get("path") or ""
    if phone and lang and phone != lang:
        chain = (("meta", meta), ("footer", footer), ("phone", phone), ("path", path))
    else:
        chain = (
            ("lang", lang),
            ("meta", meta),
            ("footer", footer),
            ("phone", phone),
            ("path", path),
        )
    for source, country in chain:
        if country:
            return country, source
    return "", ""


def resolve_country_fingerprints(html, url="", allow_lang=True):
    """返回 (国家, 命中路)。命中路是 lang / meta / footer / phone / path。"""
    return _fingerprint_choice(collect_fingerprint_hits(html, url, allow_lang=allow_lang))


def _extract_country_fingerprints(html, url=""):
    """按优先级返回国家。空串表示没识别到。"""
    country, _source = resolve_country_fingerprints(html, url, allow_lang=True)
    return country


# 不是单一国家。写出这些，或什么都没写出时，置信为无。
_NON_SPECIFIC_COUNTRY = frozenset({"欧洲", "阿拉伯语区", "东欧区"})
_UNKNOWN_COUNTRY = frozenset({"", "未知", "其他", "unknown", "n/a", "-"})
_COUNTRY_ALIAS = {"united kingdom": "UK", "uk": "UK"}
_CONFIDENCE_LEVELS = frozenset({"高", "中", "低", "无"})
_MANUAL_CONFIDENCE = "人工确认"


def _canon_country(value):
    text = str(value or "").strip()
    if not text:
        return ""
    return _COUNTRY_ALIAS.get(text.casefold(), text)


def _is_specific_country(value):
    text = _canon_country(value)
    if text.casefold() in _UNKNOWN_COUNTRY:
        return False
    return text not in _NON_SPECIFIC_COUNTRY


def _points_at(chosen, *values):
    target = _canon_country(chosen)
    if not target:
        return False
    return any(_canon_country(value) == target for value in values if value)


def turkish_mark_country(text, marks):
    """判型证据里的土耳其语特征。认到则国家为 Turkey。"""
    folded = str(text or "").casefold()
    if not folded:
        return ""
    for mark in marks or ():
        token = str(mark or "").casefold()
        if token and token in folded:
            return "Turkey"
    return ""


def assess_region(hits=None, lead_phone="", domain="", tr_mark=""):
    """国家仍按指纹、电话国家码、域名后缀、土耳其语证据这个顺序。

    置信只统计指向这个国家的依据。电话只算一路，页脚和 meta 只算一路，
    页面语言和土耳其语证据只算一路。软依据不能把中抬成高。
    """
    hits = hits or {}
    lang = hits.get("lang") or ""
    meta = hits.get("meta") or ""
    footer = hits.get("footer") or ""
    html_phone = hits.get("phone") or ""
    url_path = hits.get("path") or ""
    lead_phone = str(lead_phone or "").strip()
    domain = str(domain or "").strip()
    tr_mark = str(tr_mark or "").strip()
    fingerprint_country, _source = _fingerprint_choice({
        "lang": lang,
        "meta": meta,
        "footer": footer,
        "phone": html_phone,
        "path": url_path,
    })
    if fingerprint_country:
        chosen = fingerprint_country
    elif lead_phone:
        chosen = lead_phone
    elif domain:
        chosen = domain
    elif tr_mark:
        chosen = tr_mark
    else:
        chosen = ""
    return {
        "chosen": chosen,
        "confidence": _confidence_for(
            chosen, lang, meta, footer, html_phone, url_path, lead_phone, domain, tr_mark,
        ),
    }


def _confidence_for(chosen, lang, meta, footer, html_phone, url_path, lead_phone, domain, tr_mark):
    if not _is_specific_country(chosen):
        return "无"
    hard = 0
    if _points_at(chosen, html_phone, lead_phone):
        hard += 1
    if _points_at(chosen, domain):
        hard += 1
    if _points_at(chosen, meta, footer):
        hard += 1
    if _points_at(chosen, url_path):
        hard += 1
    if hard >= 2:
        return "高"
    if hard == 1:
        return "中"
    if _points_at(chosen, lang, tr_mark):
        return "低"
    return "无"


def region_fields_if_allowed(existing_confidence, needs_country, chosen, confidence, collected):
    """已是人工确认时，地区和地区置信都不返回。没收集依据时不写置信。"""
    if str(existing_confidence or "").strip() == _MANUAL_CONFIDENCE:
        return {}
    fields = {}
    country = str(chosen or "").strip()
    if needs_country and country:
        fields["地区"] = country
    if collected:
        level = confidence if confidence in _CONFIDENCE_LEVELS else "无"
        fields["地区置信"] = level
    return fields
