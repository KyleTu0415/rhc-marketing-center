#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用页面 og:site_name 修正商机线索里不含空格的连写公司名。

--dry-run 只抓页面并打印，不写飞书。
不加这个参数时，对判断命中的记录逐条更新「公司/机构」。
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib import request as urlrequest

import requests

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

load_dotenv(BACKEND / ".env")

from backend.app.judge.html_extract import html_to_judge_page
from backend.app.main import _company_fix_for_site_name, _folded_company_name

TABLE_ID = "tblPZPhFWTeUSZRb"
TABLE_NAME = "商机线索"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def plain(value):
    if value is None:
        return ""
    if isinstance(value, list):
        return "".join(plain(item) for item in value).strip()
    if isinstance(value, dict):
        return str(value.get("link") or value.get("text") or value.get("name") or "").strip()
    return str(value).strip()


def is_glued_name(name):
    """和今天数过的 82 条同一口径：不含空格，长度大于 10。"""
    return " " not in name and len(name) > 10


class Feishu:
    def __init__(self):
        self.app_token = os.environ["FEISHU_APP_TOKEN"]
        self.table_id = TABLE_ID
        self.token = ""
        self.token = self._tenant_token(os.environ["FEISHU_APP_ID"], os.environ["FEISHU_APP_SECRET"])

    def _call(self, method, path, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        req = urlrequest.Request(
            "https://open.feishu.cn/open-apis" + path,
            data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("Authorization", "Bearer " + self.token)
        try:
            with urlrequest.urlopen(req, timeout=60) as response:
                body = json.loads(response.read().decode())
        except HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:300]
            raise RuntimeError(f"飞书接口失败 {method} {path}: HTTP {exc.code} {detail}")
        if body.get("code") != 0:
            raise RuntimeError(f"飞书接口失败 {method} {path}: {body.get('code')} {body.get('msg')}")
        return body

    def _tenant_token(self, app_id, app_secret):
        body = self._call(
            "POST", "/auth/v3/tenant_access_token/internal",
            {"app_id": app_id, "app_secret": app_secret})
        token = body.get("tenant_access_token")
        if not token:
            raise RuntimeError("没有拿到飞书 tenant_access_token")
        return token

    def confirm_table(self):
        body = self._call("GET", f"/bitable/v1/apps/{self.app_token}/tables?page_size=100")
        for item in (body.get("data") or {}).get("items") or []:
            if item.get("table_id") == self.table_id:
                if item.get("name") != TABLE_NAME:
                    raise SystemExit(f"表 {self.table_id} 的名字是「{item.get('name')}」，不是「{TABLE_NAME}」，已停止")
                return
        raise SystemExit(f"当前多维表格里没有 {self.table_id}")

    def records(self):
        found = []
        page_token = None
        while True:
            query = "page_size=500"
            if page_token:
                query += "&page_token=" + page_token
            body = self._call(
                "GET",
                f"/bitable/v1/apps/{self.app_token}/tables/{self.table_id}/records?{query}")
            data = body.get("data") or {}
            found.extend(data.get("items") or [])
            if not data.get("has_more"):
                return found
            page_token = data.get("page_token")
            if not page_token:
                return found

    def update_company(self, record_id, name):
        self._call(
            "PUT",
            f"/bitable/v1/apps/{self.app_token}/tables/{self.table_id}/records/{record_id}",
            {"fields": {"公司/机构": name}})


def page_url(fields):
    site = plain(fields.get("官网"))
    if site:
        return site
    return plain(fields.get("原文链接"))


def fetch_html(url):
    response = requests.get(
        url,
        headers={"User-Agent": UA, "Accept": "text/html,application/xhtml+xml"},
        timeout=15,
        allow_redirects=True,
    )
    response.raise_for_status()
    ctype = response.headers.get("Content-Type", "") or ""
    charset = ""
    for part in ctype.split(";"):
        part = part.strip()
        if part.lower().startswith("charset="):
            charset = part.split("=", 1)[1].strip(" \"'")
            break
    return response.content.decode(charset or "utf-8", "replace")


def candidates(records):
    rows = []
    for item in records:
        fields = item.get("fields") or {}
        company = plain(fields.get("公司/机构"))
        if not is_glued_name(company):
            continue
        record_id = item.get("record_id") or ""
        if not record_id:
            continue
        rows.append({
            "record_id": record_id,
            "company": company,
            "url": page_url(fields),
        })
    return rows


def short_error(exc):
    text = str(exc).strip() or type(exc).__name__
    return text.splitlines()[0][:180]


def run(dry_run, limit):
    client = Feishu()
    client.confirm_table()
    rows = candidates(client.records())
    total_matched = len(rows)
    if limit is not None:
        rows = rows[:limit]
    print(f"表「{TABLE_NAME}」连写名 {total_matched} 条，本次处理 {len(rows)} 条")
    if dry_run:
        print("dry-run，不写表")
    fixed = []
    empty_site = []
    fetch_failed = []
    missed = []
    write_failed = []
    for index, row in enumerate(rows):
        if index:
            time.sleep(1)
        company = row["company"]
        url = row["url"]
        print(f"[{index + 1}/{len(rows)}] {company}", file=sys.stderr, flush=True)
        if not url:
            fetch_failed.append((company, "没有官网或原文链接"))
            continue
        try:
            html = fetch_html(url)
        except Exception as exc:
            fetch_failed.append((company, short_error(exc)))
            continue
        site_name = (html_to_judge_page(html, url).get("site_name") or "").strip()
        if not site_name:
            empty_site.append(company)
            continue
        new_name = _company_fix_for_site_name(company, site_name)
        if not new_name:
            missed.append((company, site_name, _folded_company_name(company), _folded_company_name(site_name)))
            continue
        if dry_run:
            fixed.append((company, new_name))
            continue
        try:
            client.update_company(row["record_id"], new_name)
        except Exception as exc:
            write_failed.append((company, new_name, short_error(exc)))
            continue
        fixed.append((company, new_name))

    print(f"\n修正成功 {len(fixed)}")
    for company, new_name in fixed:
        print(f"  {company} → {new_name}")
    print(f"\nsite_name 为空 {len(empty_site)}")
    for company in empty_site:
        print(f"  {company}")
    print(f"\n抓取失败 {len(fetch_failed)}")
    for company, reason in fetch_failed:
        print(f"  {company} | {reason}")
    print(f"\n判断不命中 {len(missed)}")
    for company, site_name, left, right in missed:
        print(f"  {company} | {site_name} | {left} ≠ {right}")
    if write_failed:
        print(f"\n写表失败 {len(write_failed)}")
        for company, new_name, reason in write_failed:
            print(f"  {company} → {new_name} | {reason}")
    accounted = len(fixed) + len(empty_site) + len(fetch_failed) + len(missed) + len(write_failed)
    print(f"\n四组合计 {len(fixed) + len(empty_site) + len(fetch_failed) + len(missed)}，加上写表失败 {len(write_failed)}，共 {accounted} / 本次 {len(rows)}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="只打印，不写飞书")
    parser.add_argument("--limit", type=int, default=None, help="只处理前 N 条")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        raise SystemExit("--limit 要大于 0")
    run(args.dry_run, args.limit)


if __name__ == "__main__":
    main()
