#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把土耳其市场总表「筛选结果总览」导入商机线索表。

Excel 实际列名和任务书不完全一致，映射关系保持不变：
  域名 -> 官网、线索标题
  判定 -> 判型结果
  角色 -> 判型角色
  官网能看到什么 -> 判型证据
表里没有「国家/地区」列，地区留空。
线索表里没有「入库时间」，写入真实字段「入池时间」。

用法：
  python backend/scripts/import_initial_leads.py --dry-run
  python backend/scripts/import_initial_leads.py --excel /path/to.xlsx
"""

import argparse
import json
import os
import re
import sys
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib import request as urlrequest
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[2]
SHEET_NAME = "筛选结果总览"
EXCEL_NAME = "商机信号测试_土耳其市场总表_V3.0.xlsx"
NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
VERDICTS = {"直接相关", "待确认", "不相关"}
ROLES = {
    "兽用设备经销商", "兽用设备制造商", "非兽用设备商", "物资与耗材商", "药品商",
    "医疗机构", "平台与目录站", "中国厂商海外站", "无法辨析",
}

COLUMN_ALIASES = {
    "域名": ("域名",),
    "判型结果": ("判型结果", "判定"),
    "判型角色": ("判型角色", "角色"),
    "判型证据": ("判型证据", "官网能看到什么"),
    "地区": ("国家/地区", "国家", "地区"),
}


def load_env():
    env = {}
    for line in (ROOT / "backend" / ".env").read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def find_excel(explicit):
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise SystemExit(f"找不到 Excel：{path}")
        return path
    candidates = [
        Path.cwd() / EXCEL_NAME,
        ROOT / EXCEL_NAME,
        Path.home() / "Desktop" / EXCEL_NAME,
        Path.home() / "Downloads" / EXCEL_NAME,
    ]
    for path in candidates:
        if path.is_file():
            return path
    raise SystemExit("找不到 Excel。请用 --excel 指定「商机信号测试_土耳其市场总表_V3.0.xlsx」的路径")


def _shared_strings(book):
    if "xl/sharedStrings.xml" not in book.namelist():
        return []
    root = ET.fromstring(book.read("xl/sharedStrings.xml"))
    values = []
    for item in root.findall("m:si", NS):
        texts = [node.text or "" for node in item.iter(
            "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t")]
        values.append("".join(texts))
    return values


def _sheet_path(book):
    workbook = ET.fromstring(book.read("xl/workbook.xml"))
    rels = ET.fromstring(book.read("xl/_rels/workbook.xml.rels"))
    rid_to_target = {rel.attrib.get("Id"): rel.attrib.get("Target") for rel in rels}
    for sheet in workbook.findall("m:sheets/m:sheet", NS):
        if sheet.attrib.get("name") != SHEET_NAME:
            continue
        rid = sheet.attrib.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
        target = rid_to_target[rid]
        return target if target.startswith("xl/") else "xl/" + target
    raise SystemExit(f"Excel 里没有「{SHEET_NAME}」")


def _cell_text(cell, shared):
    kind = cell.attrib.get("t")
    value = cell.find("m:v", NS)
    if value is None or value.text is None:
        return ""
    if kind == "s":
        return shared[int(value.text)]
    return value.text


def read_rows(path):
    with zipfile.ZipFile(path) as book:
        shared = _shared_strings(book)
        root = ET.fromstring(book.read(_sheet_path(book)))
    rows = []
    for row in root.findall("m:sheetData/m:row", NS):
        values = {}
        for cell in row.findall("m:c", NS):
            ref = cell.attrib.get("r", "")
            column = "".join(ch for ch in ref if ch.isalpha())
            values[column] = _cell_text(cell, shared).strip()
        rows.append(values)
    header_index = None
    for index, row in enumerate(rows):
        if "域名" in row.values() and ("判定" in row.values() or "判型结果" in row.values()):
            header_index = index
            break
    if header_index is None:
        raise SystemExit("「筛选结果总览」里没有找到表头行")
    header = {column: name for column, name in rows[header_index].items() if name}
    name_to_column = {}
    for target, aliases in COLUMN_ALIASES.items():
        for column, name in header.items():
            if name in aliases:
                name_to_column[target] = column
                break
    if "域名" not in name_to_column or "判型结果" not in name_to_column:
        raise SystemExit(f"表头缺少域名或判定列：{list(header.values())}")
    records = []
    for row in rows[header_index + 1:]:
        domain = row.get(name_to_column["域名"], "").strip().lower()
        verdict = row.get(name_to_column.get("判型结果", ""), "").strip()
        # 判定是三档之一才算数据行。没有点号的「域名待补（公司名）」也要导入，
        # 底部统计行的判定列是「判否」或数字，不会进来。
        if verdict not in VERDICTS or not domain:
            continue
        role = row.get(name_to_column.get("判型角色", ""), "").strip()
        if role not in ROLES:
            role = "无法辨析"
        region = row.get(name_to_column.get("地区", ""), "").strip() if "地区" in name_to_column else ""
        evidence = row.get(name_to_column.get("判型证据", ""), "").strip()
        records.append({
            "域名": domain,
            "判型结果": verdict,
            "判型角色": role,
            "判型证据": evidence,
            "地区": region,
        })
    return records


def site_key(value):
    text = (value or "").strip().lower()
    text = re.sub(r"^https?://", "", text)
    text = text.split("/")[0]
    if text.startswith("www."):
        text = text[4:]
    return text.rstrip(".")


class Feishu:
    def __init__(self, env):
        self.app_token = env["FEISHU_APP_TOKEN"]
        self.token = ""
        self.token = self._tenant_token(env["FEISHU_APP_ID"], env["FEISHU_APP_SECRET"])
        self.table_id = self._leads_table(env)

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
        # tenant token endpoint returns the token at top level and code 0
        token = body.get("tenant_access_token")
        if not token:
            raise SystemExit("没有拿到飞书 tenant_access_token")
        return token

    def _leads_table(self, env):
        configured = (env.get("FEISHU_LEADS_TABLE_ID") or "").strip()
        if configured:
            return configured
        body = self._call("GET", f"/bitable/v1/apps/{self.app_token}/tables?page_size=100")
        for item in (body.get("data") or {}).get("items") or []:
            if item.get("name") == "商机线索":
                return item.get("table_id")
        raise SystemExit("当前多维表格里没有「商机线索」")

    def existing_sites(self):
        found = set()
        page_token = None
        while True:
            query = "page_size=500"
            if page_token:
                query += "&page_token=" + page_token
            body = self._call(
                "GET",
                f"/bitable/v1/apps/{self.app_token}/tables/{self.table_id}/records?{query}")
            data = body.get("data") or {}
            for item in data.get("items") or []:
                fields = item.get("fields") or {}
                found.add(site_key(_plain(fields.get("官网"))))
            if not data.get("has_more"):
                return found
            page_token = data.get("page_token")
            if not page_token:
                return found

    def create(self, records):
        created = 0
        for start in range(0, len(records), 100):
            batch = records[start:start + 100]
            body = self._call(
                "POST",
                f"/bitable/v1/apps/{self.app_token}/tables/{self.table_id}/records/batch_create",
                {"records": [{"fields": fields} for fields in batch]})
            created += len((body.get("data") or {}).get("records") or [])
        return created


def _plain(value):
    if value is None:
        return ""
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("name") or ""))
            else:
                parts.append(str(item))
        return "".join(parts)
    if isinstance(value, dict):
        return str(value.get("text") or value.get("name") or "")
    return str(value)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--excel", default="", help="总表路径。不传则在当前目录、仓库根目录、桌面、下载目录里找")
    parser.add_argument("--dry-run", action="store_true", help="只统计要导入和要跳过的数量，不写飞书")
    args = parser.parse_args()
    excel = find_excel(args.excel)
    rows = read_rows(excel)
    print(f"Excel：{excel}")
    print(f"筛选结果总览可导入行：{len(rows)}")
    client = Feishu(load_env())
    existing = client.existing_sites()
    fresh = []
    skipped = 0
    seen = set()
    for row in rows:
        key = site_key(row["域名"])
        if not key or key in existing or key in seen:
            skipped += 1
            continue
        seen.add(key)
        fresh.append(row)
    print(f"将导入：{len(fresh)}")
    print(f"将跳过：{skipped}")
    if args.dry_run:
        print("dry-run，未写入")
        return
    now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    payload = []
    for row in fresh:
        payload.append({
            "线索标题": row["域名"],
            "官网": row["域名"],
            "公司/机构": "",
            "摘要": "",
            "来源": "初始导入",
            "地区": row["地区"],
            "认领状态": "未认领",
            "认领人": "",
            "认领时间": "",
            "状态": "跟进中",
            "入池时间": now,
            "判型结果": row["判型结果"],
            "判型角色": row["判型角色"],
            "判型证据": row["判型证据"][:2000],
        })
    created = client.create(payload)
    print(f"已写入：{created}")


if __name__ == "__main__":
    sys.exit(main() or 0)
