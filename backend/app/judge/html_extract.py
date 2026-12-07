# -*- coding: utf-8 -*-
"""把原始 HTML 转成 Judge.judge() 要的单页结构。

提取规则与任务书改动一一致，只用正则，不引入 HTML 解析库。
"""

import html as html_lib
import re
from urllib.parse import urlparse

_SCRIPT_RE = re.compile(r"<script\b[^>]*>.*?</script>", re.I | re.S)
_STYLE_RE = re.compile(r"<style\b[^>]*>.*?</style>", re.I | re.S)
_TAG_RE = re.compile(r"<[^>]+>", re.S)
_TITLE_RE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.I | re.S)
_META_RE = re.compile(r"<meta\b[^>]*>", re.I)
_WS_RE = re.compile(r"\s+")

_HOME_PATHS = ("", "/", "/index.html", "/index.php")
_TEXT_LIMIT = 15000


def _collapse(text):
    return _WS_RE.sub(" ", text or "").strip()


def _html_to_text(raw):
    """五步：去 script/style、去标签、解码实体、压空白、截断 15000 字。"""
    text = _SCRIPT_RE.sub(" ", raw or "")
    text = _STYLE_RE.sub(" ", text)
    text = _TAG_RE.sub(" ", text)
    text = html_lib.unescape(text)
    text = _collapse(text)
    return text[:_TEXT_LIMIT]


def _page_level(url):
    path = (urlparse(url or "").path or "").rstrip("/").lower()
    if path in ("", "/index.html", "/index.php"):
        return "home"
    # /tr、/en、/ar 这类两位语言路径是首页的语言版本，不当产品页
    bare = path[1:] if path.startswith("/") else path
    if re.fullmatch(r"[a-z]{2}", bare):
        return "home"
    return "product"


def _title(raw):
    match = _TITLE_RE.search(raw or "")
    if not match:
        return ""
    inner = _TAG_RE.sub(" ", match.group(1))
    return _collapse(html_lib.unescape(inner))


def _meta_content(tag):
    content = re.search(
        r"""\bcontent\s*=\s*(['"])(.*?)\1""", tag, re.I | re.S)
    if content:
        return _collapse(html_lib.unescape(content.group(2)))
    bare = re.search(r"""\bcontent\s*=\s*([^\s>]+)""", tag, re.I)
    if bare:
        return _collapse(html_lib.unescape(bare.group(1)))
    return ""


def _meta_description(raw):
    for tag in _META_RE.findall(raw or ""):
        name = re.search(r"""\bname\s*=\s*(['"])description\1""", tag, re.I)
        if not name:
            name = re.search(r"""\bname\s*=\s*description\b""", tag, re.I)
        if not name:
            continue
        text = _meta_content(tag)
        if text:
            return text
    return ""


def _meta_site_name(raw):
    """去标签之前读 og:site_name。property 和 name 两种写法都认。"""
    for tag in _META_RE.findall(raw or ""):
        keyed = re.search(
            r"""\b(?:property|name)\s*=\s*(['"])og:site_name\1""", tag, re.I)
        if not keyed:
            keyed = re.search(
                r"""\b(?:property|name)\s*=\s*og:site_name\b""", tag, re.I)
        if not keyed:
            continue
        text = _meta_content(tag)
        if text:
            return text
    return ""


_PRODUCT_PATH_RE = re.compile(
    r"(product|products|urun|ürün|katalog|catalog|kategori|category|shop|cihaz)",
    re.I,
)


def find_product_links(raw_html, page_url, limit=4):
    """从首页 HTML 里找同站产品页链接，最多 limit 条。"""
    from urllib.parse import urljoin

    base = urlparse(page_url or "")
    host = (base.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    seen = set()
    found = []
    for match in re.finditer(r"""href\s*=\s*['"]([^'"]+)['"]""", raw_html or "", re.I):
        href = (match.group(1) or "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        abs_url = urljoin(page_url, href).split("#", 1)[0]
        parsed = urlparse(abs_url)
        if parsed.scheme not in ("http", "https"):
            continue
        other = (parsed.netloc or "").lower()
        if other.startswith("www."):
            other = other[4:]
        if other != host:
            continue
        if _page_level(abs_url) == "home":
            continue
        path = parsed.path or ""
        if not _PRODUCT_PATH_RE.search(path):
            continue
        key = abs_url.rstrip("/")
        if key in seen:
            continue
        seen.add(key)
        found.append(abs_url)
        if len(found) >= limit:
            break
    return found


def _script_chars(raw):
    """script 标签内部的字数。用来认出只有脚本壳的页面。"""
    total = 0
    for block in re.findall(r"<script\b[^>]*>(.*?)</script>", raw or "", re.I | re.S):
        total += len(block.strip())
    return total


def html_to_judge_page(html, url):
    """HTML 转成一页。返回 level、title、meta、text、script_chars、site_name。"""
    raw = html or ""
    return {
        "level": _page_level(url),
        "title": _title(raw),
        "meta": _meta_description(raw),
        "site_name": _meta_site_name(raw),
        "text": _html_to_text(raw),
        "script_chars": _script_chars(raw),
    }
