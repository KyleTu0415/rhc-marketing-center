#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次性：把商机线索表里地区为空的记录写成「土耳其」。只改地区。"""

import json
import sys
from pathlib import Path
from urllib import request as urlrequest
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[2]
TABLE_ID = "tblPZPhFWTeUSZRb"
TABLE_NAME = "商机线索"
REGION = "土耳其"
BATCH_SIZE = 500


def load_env():
    env = {}
    for line in (ROOT / "backend" / ".env").read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        env[key.strip()] = value.strip().strip('"').strip("'")
    return env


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
                    raise SystemExit(f"表 {TABLE_ID} 的名字是「{item.get('name')}」，不是「{TABLE_NAME}」，已停止")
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

    def fill_region(self, record_ids):
        updated = 0
        path = f"/bitable/v1/apps/{self.app_token}/tables/{TABLE_ID}/records/batch_update"
        for start in range(0, len(record_ids), BATCH_SIZE):
            batch = record_ids[start:start + BATCH_SIZE]
            body = self._call("POST", path, {
                "records": [
                    {"record_id": record_id, "fields": {"地区": REGION}}
                    for record_id in batch
                ],
            })
            updated += len((body.get("data") or {}).get("records") or [])
            print(f"本批提交 {len(batch)} 条，接口返回 {len((body.get('data') or {}).get('records') or [])} 条")
        return updated


def empty_ids(records):
    ids = []
    for item in records:
        if not plain((item.get("fields") or {}).get("地区")):
            record_id = item.get("record_id")
            if record_id:
                ids.append(record_id)
    return ids


def main():
    client = Feishu(load_env())
    client.confirm_table()
    before = client.records()
    missing = empty_ids(before)
    print(f"更新前：共 {len(before)} 条，地区为空 {len(missing)} 条")
    if not missing:
        print("没有需要更新的记录")
        return
    updated = client.fill_region(missing)
    after = client.records()
    still_empty = len(empty_ids(after))
    filled = sum(1 for item in after if plain((item.get("fields") or {}).get("地区")) == REGION)
    print(f"已更新：{updated} 条")
    print(f"更新后：共 {len(after)} 条，地区为「{REGION}」{filled} 条，地区仍为空 {still_empty} 条")
    if still_empty:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
