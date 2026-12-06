# -*- coding: utf-8 -*-
"""抓取承诺：对方明确拒绝的站不爬。

有反爬机制的和付费墙的网站，坚决不爬。这是对客户的承诺，不是技术选择。

前两类是对方拒绝，一次都不重试，不换 UA，不走代理，不绕：
  反爬拦截：403、429、Cloudflare 或验证页、robots.txt 明确 Disallow
  需要登录或付费：401、重定向到登录页、订阅或付费提示

第三类是技术故障，可以重试、可以修：
  连接超时、DNS 解析失败、SSL 证书错误、正文编码乱码
这类不在这里拦截，交给原来的异常。
"""

import re
import threading
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

# 状态码可以是 200。正文里命中任意一条，就按反爬拒绝，不重试。
_BODY_REFUSAL_MARKS = (
    "403 error",
    "access denied",
    "forbidden",
    "you are limited to visit",
    "just a moment",
    "checking your browser",
    "enable javascript and cookies",
)
_BODY_REFUSAL_DETAIL = "正文命中拒绝特征"

_LOGIN_PATH_RE = re.compile(
    r"/(?:login|log-in|signin|sign-in|sign_in|uye-giris|uyegiris|giris|auth/login|account/login)(?:/|$)",
    re.I,
)

# 只认「内容被挡住」的句子，不认导航栏上的登录按钮。
_PAYWALL_MARKS = (
    "subscribe to continue",
    "subscription required",
    "subscribers only",
    "members only",
    "sign in to continue",
    "log in to continue",
    "log in to read",
    "abonelere özel",
    "bu içerik ücretlidir",
    "paywall",
)

_robots_cache = {}
_robots_lock = threading.Lock()


class FetchRefusal(Exception):
    """对方拒绝。调用方不得重试、不得换地址再绕。"""

    def __init__(self, kind, detail):
        self.kind = kind
        self.detail = detail
        if kind == "antibot":
            self.evidence = "反爬拦截，未抓取：%s" % detail
        elif kind == "login":
            self.evidence = "需登录，未抓取：%s" % detail
        else:
            raise ValueError("未知拒绝类型：%s" % kind)
        super().__init__(self.evidence)


def _is_robots_url(url):
    path = (urlparse(url).path or "").rstrip("/").lower()
    return path == "/robots.txt"


def _visible_text(html):
    text = re.sub(r"<script\b[^>]*>.*?</script>", " ", html or "", flags=re.I | re.S)
    text = re.sub(r"<style\b[^>]*>.*?</style>", " ", text, flags=re.I | re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip().lower()


def challenge_detail(html):
    """对方拒绝的正文。不是拒绝页返回空串。

    状态码可以伪装成 200。正文命中拒绝特征就按反爬，不再往下判。
    """
    low = (html or "").lower()
    if not low:
        return ""
    visible = _visible_text(html)
    for phrase in _BODY_REFUSAL_MARKS:
        if phrase in visible:
            return _BODY_REFUSAL_DETAIL
    if "cf-browser-verification" in low or "cf-challenge" in low or "attention required" in low:
        return "Cloudflare 验证页"
    return ""


def _visible_head(html):
    text = re.sub(r"<script\b[^>]*>.*?</script>", " ", html or "", flags=re.I | re.S)
    text = re.sub(r"<style\b[^>]*>.*?</style>", " ", text, flags=re.I | re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip().lower()
    return text[:600]


def login_detail(html, final_url, original_url):
    """登录墙或付费墙。普通页面导航里的登录链接不算。"""
    final_path = urlparse(final_url or "").path or ""
    original_path = urlparse(original_url or "").path or ""
    if _LOGIN_PATH_RE.search(final_path) and final_path != original_path:
        return "重定向到登录页"
    if _LOGIN_PATH_RE.search(final_path) and _LOGIN_PATH_RE.search(original_path):
        return "重定向到登录页"
    title = ""
    match = re.search(r"<title\b[^>]*>(.*?)</title>", html or "", flags=re.I | re.S)
    if match:
        title = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", match.group(1))).strip().lower()
    head = title + " " + _visible_head(html)
    for phrase in _PAYWALL_MARKS:
        if phrase in head:
            return "订阅或付费提示"
    return ""


def refusal_from_status(code, body):
    """HTTP 状态对应的拒绝。技术类状态返回 None，由调用方继续抛原来的错误。"""
    if code == 401:
        return FetchRefusal("login", "HTTP 401")
    if code == 402:
        return FetchRefusal("login", "订阅或付费提示")
    if code in (403, 429):
        detail = challenge_detail(body)
        if detail:
            return FetchRefusal("antibot", detail)
        return FetchRefusal("antibot", "HTTP %s" % code)
    return None


def _robots_parser(opener, url, timeout):
    """读一次 robots.txt。明确 Disallow 才拒绝。读不到且不是对方拒绝，就当没有禁令。"""
    parts = urlparse(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    key = parts.scheme + "://" + parts.netloc.lower()
    with _robots_lock:
        cached = _robots_cache.get(key)
    if cached is not None:
        return cached
    robots_url = key + "/robots.txt"
    parser = None
    try:
        with opener.open(robots_url, timeout=timeout) as response:
            raw = response.read(200_000)
        text = raw.decode("utf-8", "ignore")
        if challenge_detail(text):
            raise FetchRefusal("antibot", challenge_detail(text))
        parser = RobotFileParser()
        parser.parse(text.splitlines())
    except FetchRefusal:
        raise
    except HTTPError as exc:
        refusal = refusal_from_status(exc.code, _error_body(exc))
        if refusal:
            raise refusal
        parser = None
    except URLError:
        parser = None
    except Exception:
        parser = None
    with _robots_lock:
        _robots_cache[key] = parser
    return parser


def robots_refusal(opener, url, timeout):
    """robots.txt 明确 Disallow 才返回拒绝。"""
    if _is_robots_url(url):
        return None
    parser = _robots_parser(opener, url, timeout)
    if parser is None:
        return None
    try:
        allowed = parser.can_fetch("*", url)
    except Exception:
        return None
    if allowed:
        return None
    return FetchRefusal("antibot", "robots.txt Disallow")


def _error_body(exc):
    try:
        return exc.read().decode("utf-8", "ignore")
    except Exception:
        return ""


def fetch_once(opener, url, timeout):
    """只请求一次。拒绝直接抛 FetchRefusal，技术故障原样抛出。"""
    blocked = robots_refusal(opener, url, timeout)
    if blocked:
        raise blocked
    try:
        with opener.open(url, timeout=timeout) as response:
            ctype = response.headers.get("Content-Type", "")
            final_url = response.geturl()
            if "text/html" not in ctype and "application/xhtml" not in ctype and \
               "text/plain" not in ctype and not str(final_url).endswith((".html", ".htm", "/")):
                return final_url, ""
            raw = response.read(2_000_000)
    except HTTPError as exc:
        refusal = refusal_from_status(exc.code, _error_body(exc))
        if refusal:
            raise refusal
        raise
    enc = "utf-8"
    match = re.search(r"charset=([\w-]+)", ctype, re.I)
    if match:
        enc = match.group(1)
    html = raw.decode(enc, "ignore")
    detail = challenge_detail(html)
    if detail:
        raise FetchRefusal("antibot", detail)
    detail = login_detail(html, final_url, url)
    if detail:
        raise FetchRefusal("login", detail)
    return final_url, html
