#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次性：按本地排除规则回写商机线索表的「系统排除」。

只写算出非空原因的记录，空原因的记录不改。
不 import app.main，避免启动调度器；从 main.py 取出 _local_exclude_reason 再调用。

用法：
  python backend/scripts/backfill_exclusion.py --dry-run
  python backend/scripts/backfill_exclusion.py
"""

import argparse
import ast
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib import request as urlrequest
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[2]
TABLE_ID = "tblPZPhFWTeUSZRb"
TABLE_NAME = "商机线索"
BATCH_SIZE = 500
REASONS = (
    "rule:invalid_title",
    "rule:no_website",
    "rule:directory",
    "rule:manufacturer",
)


def load_env():
    env = {}
    for line in (ROOT / "backend" / ".env").read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def load_local_exclude_reason():
    source = (ROOT / "backend" / "app" / "main.py").read_text()
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "_local_exclude_reason":
            module = ast.Module(body=[node], type_ignores=[])
            ast.fix_missing_locations(module)
            namespace = {}
            exec(compile(module, str(ROOT / "backend" / "app" / "main.py"), "exec"), namespace)
            return namespace["_local_exclude_reason"]
    raise SystemExit("main.py 里没有找到 _local_exclude_reason")


def plain(value):
    if value is None:
        return ""
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("name") or ""))
            else:
                parts.append(str(item))
        return "".join(parts).strip()
    if isinstance(value, dict):
        return str(value.get("text") or value.get("name") or "").strip()
    return str(value).strip()


class Feishu:
    def __init__(self, env):
        self.app_token = env["FEISHU_APP_TOKEN"]
        self.token = ""
        self.token = self._tenant_token(env["FEISHU_APP_ID"], env["FEISHU_APP_SECRET"])

    def _call(self, method, path, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        req = urlrequest.Request(
            "https://open.feishu.cn/open-apis" + path,
            data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        try:
            with urlrequest.urlopen(req, timeout=60) as response:
                body = json.loads(response.read().decode())
        except HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:300]
            raise SystemExit(f"飞书接口失败 {method} {path}: HTTP {exc.code} {detail}")
        if body.get("code") != 0:
            raise SystemExit(f"飞书接口失败 {method} {path}: {body.get('code')} {body.get('msg')}")
        return body

    def _tenant_token(self, app_id, app_secret):
        body = self._call(
            "POST", "/auth/v3/tenant_access_token/internal",
            {"app_id": app_id, "app_secret": app_secret})
        token = body.get("tenant_access_token")
        if not token:
            raise SystemExit("没有拿到飞书 tenant_access_token")
        return token

    def confirm_table(self):
        body = self._call("GET", f"/bitable/v1/apps/{self.app_token}/tables?page_size=100")
        for item in (body.get("data") or {}).get("items") or []:
            if item.get("table_id") == TABLE_ID:
                if item.get("name") != TABLE_NAME:
                    raise SystemExit(
                        f"表 {TABLE_ID} 的名字是「{item.get('name')}」，不是「{TABLE_NAME}」，已停止")
                return
        raise SystemExit(f"当前多维表格里没有 {TABLE_ID}")

    def records(self):
        found = []
        page_token = None
        while True:
            query = "page_size=500"
            if page_token:
                query += "&page_token=" + page_token
            body = self._call(
                "GET",
                f"/bitable/v1/apps/{self.app_token}/tables/{TABLE_ID}/records?{query}")
            data = body.get("data") or {}
            found.extend(data.get("items") or [])
            if not data.get("has_more"):
                return found
            page_token = data.get("page_token")
            if not page_token:
                return found

    def write_exclusions(self, updates):
        written = 0
        path = f"/bitable/v1/apps/{self.app_token}/tables/{TABLE_ID}/records/batch_update"
        for start in range(0, len(updates), BATCH_SIZE):
            batch = updates[start:start + BATCH_SIZE]
            body = self._call("POST", path, {"records": batch})
            returned = len((body.get("data") or {}).get("records") or [])
            written += returned
            print(f"本批提交 {len(batch)} 条，接口返回 {returned} 条")
        return written


def lead_from_record(item):
    fields = item.get("fields") or {}
    return {
        "线索标题": plain(fields.get("线索标题")),
        "官网": plain(fields.get("官网")),
        "原文链接": plain(fields.get("原文链接")),
        "判型角色": plain(fields.get("判型角色")),
        "系统排除": plain(fields.get("系统排除")),
        "认领状态": plain(fields.get("认领状态")),
        "入池时间": plain(fields.get("入池时间")),
    }


def classify(records, exclude_reason):
    counts = {reason: 0 for reason in REASONS}
    unexpected = {}
    to_write = []
    already = 0
    for item in records:
        lead = lead_from_record(item)
        reason = exclude_reason(lead) or ""
        if reason:
            counts[reason] = counts.get(reason, 0) + 1
            if reason not in REASONS:
                unexpected[reason] = unexpected.get(reason, 0) + 1
            current = lead["系统排除"]
            if current == reason:
                already += 1
                continue
            record_id = item.get("record_id")
            if not record_id:
                continue
            to_write.append({
                "record_id": record_id,
                "fields": {"系统排除": reason},
            })
    return counts, unexpected, to_write, already


def public_pool_all_count(records):
    """与信号库「全部」相同：未认领、系统排除为空、入池 30 天内。"""
    now = datetime.now(timezone(timedelta(hours=8)))
    cutoff = (now - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    kept = 0
    for item in records:
        lead = lead_from_record(item)
        if lead["系统排除"]:
            continue
        if lead["认领状态"] != "未认领":
            continue
        if not lead["入池时间"] or lead["入池时间"] < cutoff:
            continue
        kept += 1
    return kept


def print_counts(total, counts, to_write, already, pool_count, dry_run):
    hit = sum(counts.values())
    print(f"共 {total} 条")
    for reason in REASONS:
        print(f"{reason} {counts.get(reason, 0)} 条")
    print(f"合计命中 {hit} 条")
    print(f"将写入 {len(to_write)} 条，已是该值跳过 {already} 条")
    label = "预计" if dry_run else "实际"
    print(f"信号库「全部」{label}还剩 {pool_count} 条")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    exclude_reason = load_local_exclude_reason()
    client = Feishu(load_env())
    client.confirm_table()
    records = client.records()
    counts, unexpected, to_write, already = classify(records, exclude_reason)
    if unexpected:
        print("出现规则以外的原因，已停止：")
        for reason, count in sorted(unexpected.items()):
            print(f"  {reason} {count} 条")
        return 1

    if args.dry_run:
        projected = []
        writing = {item["record_id"]: item["fields"]["系统排除"] for item in to_write}
        for item in records:
            fields = dict(item.get("fields") or {})
            record_id = item.get("record_id")
            if record_id in writing:
                fields["系统排除"] = writing[record_id]
            projected.append({"record_id": record_id, "fields": fields})
        print_counts(len(records), counts, to_write, already, public_pool_all_count(projected), True)
        print("dry-run，未写入")
        return 0

    if to_write:
        written = client.write_exclusions(to_write)
        print(f"已更新：{written} 条")
    else:
        print("没有需要写入的记录")

    after = client.records()
    after_counts, after_unexpected, after_write, after_already = classify(after, exclude_reason)
    if after_unexpected or after_write:
        print("回读后仍有未写上或规则以外的原因，已停止")
        print_counts(len(after), after_counts, after_write, after_already, public_pool_all_count(after), False)
        return 1
    print_counts(len(after), after_counts, after_write, after_already, public_pool_all_count(after), False)
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
