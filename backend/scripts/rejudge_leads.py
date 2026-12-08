#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把商机线索表里的线索全部重判。

--dry-run 只抓页面、跑现有判型并打印统计，不写回飞书。
不加这个参数时，调用 _judge_one_lead() 覆盖旧的判型字段。
"""

import argparse
import os
import sys
import threading
import time
from collections import Counter
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
os.chdir(BACKEND)

from dotenv import load_dotenv

load_dotenv(BACKEND / ".env")

PENDING_GROUPS = (
    "官网抓取失败：403",
    "官网抓取失败：timeout",
    "官网抓取失败：SSL 握手超时",
    "官网抓取失败：404",
    "正文不足",
    "其他原因",
)


def pending_bucket(evidence: str) -> str:
    text = evidence or ""
    low = text.lower()
    if "官网抓取失败" in text:
        if "handshake" in low or "_ssl.c" in low:
            return "官网抓取失败：SSL 握手超时"
        if "403" in text:
            return "官网抓取失败：403"
        if "404" in text:
            return "官网抓取失败：404"
        if "timed out" in low or "timeout" in low:
            return "官网抓取失败：timeout"
        return "其他原因"
    if "有效正文" in text or "内容为空" in text:
        return "正文不足"
    return "其他原因"


def summarize(rows, total, elapsed, dry_run):
    verdicts = Counter(verdict or "空" for verdict, _evidence in rows)
    pending = [evidence for verdict, evidence in rows if verdict == "待确认"]
    buckets = Counter(pending_bucket(evidence) for evidence in pending)
    print(f"模式: {'dry-run，未写回' if dry_run else '已写回'}")
    print(f"总数: {total}")
    print(f"已判: {len(rows)}")
    for name in ("直接相关", "待确认", "不相关"):
        print(f"{name}: {verdicts.get(name, 0)}")
    other_verdicts = {k: v for k, v in verdicts.items() if k not in ("直接相关", "待确认", "不相关")}
    if other_verdicts:
        print(f"其他判型: {other_verdicts}")
    print("待确认分组:")
    for name in PENDING_GROUPS:
        print(f"  {name}: {buckets.get(name, 0)}")
    print(f"耗时: {elapsed:.1f} 秒")


def _wanted_companies(raw: str) -> set:
    return {part.strip().casefold() for part in (raw or "").split(",") if part.strip()}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="只统计，不写回飞书")
    parser.add_argument("--companies", default="", help="逗号分隔的公司名，精确匹配「公司/机构」")
    args = parser.parse_args()

    from app import main as app_main

    leads = app_main._fetch_leads(force_refresh=True)
    fetched = len(leads)
    names_by_id = {}
    if args.companies:
        wanted = _wanted_companies(args.companies)
        matched = []
        seen = set()
        for rec in leads:
            name = app_main._stored_company_name(rec).strip()
            key = name.casefold()
            if key not in wanted:
                continue
            matched.append(rec)
            seen.add(key)
            record_id = str(rec.get("record_id") or rec.get("_record_id") or "").strip()
            if record_id:
                names_by_id[record_id] = name
        leads = matched
        missing = sorted(wanted - seen)
        if missing:
            print(f"未匹配公司名: {', '.join(missing)}", flush=True)
    total = len(leads)
    if args.companies:
        print(f"读到 {fetched} 条，公司名过滤后 {total} 条，开始重判", flush=True)
    else:
        print(f"读到 {total} 条，开始重判", flush=True)
    rows = []
    lock = threading.Lock()
    started = time.perf_counter()

    if args.dry_run:
        def capture(record_id, verdict, role, evidence, site="", current_site="", company=""):
            if verdict not in app_main._JUDGE_VERDICTS:
                verdict = "待确认"
            with lock:
                rows.append((verdict, evidence or ""))
                done = len(rows)
            if args.companies:
                reason = app_main._local_exclude_reason({
                    "线索标题": "已入库",
                    "官网": site or "https://kept.local",
                    "判型角色": role,
                })
                print(
                    "%s | 判型结果=%s | 判型角色=%s | 判型证据=%s | 系统排除=%s"
                    % (names_by_id.get(record_id, record_id), verdict, role, evidence or "", reason or "空"),
                    flush=True,
                )
            if done % 25 == 0 or done == total:
                print(f"已判 {done}/{total}", flush=True)

        app_main._write_judge_fields = capture
        app_main._apply_judge_role_exclusion = lambda *a, **k: None
        app_main.judge_new_leads(leads)
        summarize(rows, total, time.perf_counter() - started, dry_run=True)
        return

    app_main.judge_new_leads(leads)
    fresh = app_main._fetch_leads(force_refresh=True)
    if args.companies:
        keep = set(names_by_id)
        fresh = [item for item in fresh if str(item.get("record_id") or "") in keep]
    written = [(item.get("判型结果") or "", item.get("判型证据") or "") for item in fresh]
    summarize(written, len(fresh), time.perf_counter() - started, dry_run=False)


if __name__ == "__main__":
    main()
