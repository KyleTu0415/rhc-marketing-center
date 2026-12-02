#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用 tr_market.yaml 的有效搜索词，分批打本地 POST /api/leads/search，验证 SerpAPI。

不改接口。鉴权是登录接口返回的 token，请求头带 Authorization: Bearer。
登录接口同时会种 cookie rhc_auth_token，这里不走 cookie。

词表优先读仓库里的「商机信号测试/上系统_任务书/tr_market.yaml」。
本机没有这份飞书目录时，改读 backend/app/judge/tr_market.yaml。
只取 terms 下的有效词，不取 deprecated_terms。

每批最多 25 条。请求体 max_results 为 250。
服务端封顶同样是 250，去重后的原始结果到 500 条才停止继续翻词。
"""

import argparse
import json
import os
import time
from pathlib import Path
from urllib import request as urlrequest
from urllib.error import HTTPError, URLError

ROOT = Path(__file__).resolve().parents[2]
BASE = "http://127.0.0.1:8000"
BATCH_SIZE = 25
MAX_RESULTS = 250
POLL_SECONDS = 5
BUSY_SECONDS = 10
SEARCH_WAIT_SECONDS = 45 * 60
JUDGE_WAIT_SECONDS = 40 * 60
VERDICTS = ("直接相关", "待确认", "不相关")

TERM_CANDIDATES = (
    ROOT / "商机信号测试" / "上系统_任务书" / "tr_market.yaml",
    ROOT / "backend" / "app" / "judge" / "tr_market.yaml",
)


def load_env_file():
    env = {}
    path = ROOT / "backend" / ".env"
    if not path.exists():
        return env
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def admin_credentials(env_file):
    username = (os.getenv("RHC_ADMIN_USERNAME")
                or env_file.get("RHC_ADMIN_USERNAME")
                or "ella")
    password = (os.getenv("RHC_ADMIN_PASSWORD")
                or env_file.get("RHC_ADMIN_PASSWORD")
                or os.getenv("RHC_FALLBACK_ADMIN_PASSWORD")
                or env_file.get("RHC_FALLBACK_ADMIN_PASSWORD")
                or "")
    if not password:
        raise SystemExit(
            "没有管理员密码。请设置 RHC_ADMIN_PASSWORD，"
            "或在 backend/.env 里提供 RHC_FALLBACK_ADMIN_PASSWORD")
    return username, password


def load_terms():
    path = next((item for item in TERM_CANDIDATES if item.exists()), None)
    if path is None:
        raise SystemExit("找不到 tr_market.yaml。已查：\n" + "\n".join(str(p) for p in TERM_CANDIDATES))
    terms = []
    in_terms = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("terms:"):
            in_terms = True
            continue
        if in_terms and line and not line[0].isspace() and not line.startswith("#"):
            break
        if not in_terms:
            continue
        stripped = line.strip()
        if not stripped.startswith("- "):
            continue
        term = stripped[2:].strip().strip('"').strip("'")
        if term:
            terms.append(term)
    if not terms:
        raise SystemExit(f"{path} 的 terms 下没有有效词")
    print(f"词表：{path}")
    print(f"有效词：{len(terms)} 条")
    return terms


def chunks(items, size):
    return [items[start:start + size] for start in range(0, len(items), size)]


def request_json(method, path, token=None, payload=None, timeout=60):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urlrequest.Request(BASE + path, data=data, method=method)
    req.add_header("Accept", "application/json")
    if payload is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urlrequest.urlopen(req, timeout=timeout) as response:
            return getattr(response, "status", 200), json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = {"ok": False, "message": raw[:300]}
        return exc.code, body
    except URLError as exc:
        raise SystemExit(f"连不上 {BASE}：{exc.reason}") from exc


def login(username, password):
    code, body = request_json("POST", "/api/auth/login", payload={
        "username": username,
        "password": password,
    })
    if code != 200 or not body.get("ok") or not body.get("token"):
        raise SystemExit(f"登录失败：HTTP {code} {body.get('message') or body}")
    role = ((body.get("user") or {}).get("role") or "")
    if role != "admin":
        raise SystemExit(f"账号 {username} 的角色是 {role or '未知'}，自定义搜索词需要 admin")
    print(f"已登录：{username}（admin），使用 Bearer token")
    return body["token"]


def is_busy(code, body):
    status = str(body.get("status") or "")
    message = str(body.get("message") or "")
    return status == "busy" or "仍在进行" in message


def start_batch(token, queries):
    while True:
        code, body = request_json("POST", "/api/leads/search", token=token, payload={
            "queries": queries,
            "max_results": MAX_RESULTS,
        })
        if is_busy(code, body):
            print(f"  接口返回 busy，{BUSY_SECONDS} 秒后重试")
            time.sleep(BUSY_SECONDS)
            continue
        if code != 200 or not body.get("ok"):
            raise SystemExit(f"启动搜索失败：HTTP {code} {body.get('message') or body}")
        return body


def wait_until_finished(token):
    deadline = time.monotonic() + SEARCH_WAIT_SECONDS
    last_note = ""
    while time.monotonic() < deadline:
        code, body = request_json("GET", "/api/leads/search/status", token=token)
        if code != 200:
            raise SystemExit(f"查询搜索状态失败：HTTP {code} {body.get('message') or body}")
        status = body.get("status")
        if status == "finished":
            return body
        if status == "error":
            raise SystemExit(f"搜索失败：{body.get('message') or body.get('error') or body}")
        note = f"{status} {body.get('phase') or ''} {body.get('done_queries') or 0}/{body.get('total_queries') or 0}"
        if note != last_note:
            print(f"  进度：{note.strip()}")
            last_note = note
        time.sleep(POLL_SECONDS)
    raise SystemExit(f"等待搜索完成超过 {SEARCH_WAIT_SECONDS} 秒")


def run_batches(token, terms, skip_batches=0):
    groups = chunks(terms, BATCH_SIZE)
    if skip_batches < 0:
        raise SystemExit("--skip-batches 不能小于 0")
    if skip_batches >= len(groups):
        raise SystemExit(f"--skip-batches {skip_batches} 超过了总批数 {len(groups)}")
    rows = []
    for index, queries in enumerate(groups, start=1):
        if index <= skip_batches:
            continue
        print(f"第 {index} 批：提交 {len(queries)} 条")
        started = time.monotonic()
        start_batch(token, queries)
        result = wait_until_finished(token)
        elapsed = time.monotonic() - started
        stats = result.get("stats") or {}
        raw_count = int(stats.get("raw_count") or stats.get("raw_results") or 0)
        ran = int(stats.get("queries") or 0)
        row = {
            "batch": index,
            "requested": len(queries),
            "ran": ran,
            "raw_count": raw_count,
            "seconds": round(elapsed, 1),
            "search_aborted": bool(stats.get("search_aborted")),
        }
        rows.append(row)
        print(f"  完成：请求 {row['requested']} 条，实际搜了 {row['ran']} 条，"
              f"原始结果 {row['raw_count']} 条，耗时 {row['seconds']} 秒")
    return rows


def fetch_leads(token):
    code, body = request_json("GET", "/api/leads", token=token, timeout=120)
    if code != 200 or not body.get("ok"):
        raise SystemExit(f"读取商机线索失败：HTTP {code} {body.get('message') or body}")
    return body.get("items") or []


def wait_for_verdicts(token):
    """判型在搜索状态变成 finished 之后才在后台写回。等到每条都有判型，或超时。"""
    deadline = time.monotonic() + JUDGE_WAIT_SECONDS
    while True:
        items = fetch_leads(token)
        counts = {name: 0 for name in VERDICTS}
        pending = 0
        for item in items:
            verdict = str(item.get("判型结果") or "").strip()
            if verdict in counts:
                counts[verdict] += 1
            else:
                pending += 1
        print(f"线索 {len(items)} 条，判型：直接相关 {counts['直接相关']}，"
              f"待确认 {counts['待确认']}，不相关 {counts['不相关']}，未判型 {pending}")
        if pending == 0 or time.monotonic() >= deadline:
            return len(items), counts, pending
        time.sleep(POLL_SECONDS)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-batches", type=int, default=0,
                        help="跳过前几批。例如 1 表示只跑第二批和第三批")
    args = parser.parse_args()
    env_file = load_env_file()
    username, password = admin_credentials(env_file)
    terms = load_terms()
    token = login(username, password)
    rows = run_batches(token, terms, skip_batches=args.skip_batches)
    print("")
    print("各批结果：")
    total_raw = 0
    for row in rows:
        total_raw += row["raw_count"]
        print(f"  第 {row['batch']} 批：请求 {row['requested']} 词，"
              f"实际搜了 {row['ran']} 词，原始结果 {row['raw_count']} 条，"
              f"耗时 {row['seconds']} 秒")
    print(f"合计原始结果：{total_raw} 条")
    total, counts, pending = wait_for_verdicts(token)
    print(f"商机线索表：{total} 条")
    print(f"判型结果：直接相关 {counts['直接相关']}，"
          f"待确认 {counts['待确认']}，不相关 {counts['不相关']}")
    if pending:
        print(f"还有 {pending} 条没有判型结果，判型等待已到 {JUDGE_WAIT_SECONDS // 60} 分钟")


if __name__ == "__main__":
    main()
