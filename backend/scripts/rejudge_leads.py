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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="只统计，不写回飞书")
    args = parser.parse_args()

    from app import main as app_main

    leads = app_main._fetch_leads(force_refresh=True)
    total = len(leads)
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
            if done % 25 == 0 or done == total:
                print(f"已判 {done}/{total}", flush=True)

        app_main._write_judge_fields = capture
        app_main._apply_judge_role_exclusion = lambda *a, **k: None
        app_main.judge_new_leads(leads)
        summarize(rows, total, time.perf_counter() - started, dry_run=True)
        return

    app_main.judge_new_leads(leads)
    fresh = app_main._fetch_leads(force_refresh=True)
    written = [(item.get("判型结果") or "", item.get("判型证据") or "") for item in fresh]
    summarize(written, len(fresh), time.perf_counter() - started, dry_run=False)


if __name__ == "__main__":
    main()
