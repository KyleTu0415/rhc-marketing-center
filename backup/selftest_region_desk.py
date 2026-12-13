# -*- coding: utf-8 -*-
"""补判队列与破坏性接口自测。牺牲记录测完删除。"""
import json
import os
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from dotenv import load_dotenv

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(ROOT, "backend", ".env"))
BASE = "http://127.0.0.1:8000"
PROD = "tblPZPhFWTeUSZRb"


def call(method, path, token="", payload=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = json.dumps(payload).encode() if payload is not None else None
    req = Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=40) as resp:
            return resp.status, json.loads(resp.read().decode())
    except HTTPError as err:
        raw = err.read().decode()
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = {"message": raw}
        return err.code, body


def feishu_token():
    req = Request(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        data=json.dumps({
            "app_id": os.environ["FEISHU_APP_ID"],
            "app_secret": os.environ["FEISHU_APP_SECRET"],
        }).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(req, timeout=20) as resp:
        return json.loads(resp.read())["tenant_access_token"]


def feishu(method, path, access, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = Request(
        "https://open.feishu.cn/open-apis" + path,
        data=data,
        headers={"Authorization": "Bearer " + access, "Content-Type": "application/json"},
        method=method,
    )
    with urlopen(req, timeout=40) as resp:
        body = json.loads(resp.read())
    if body.get("code") not in (0, None):
        raise RuntimeError(body.get("msg") or "feishu")
    return body


def tv(value):
    if value is None:
        return ""
    if isinstance(value, dict):
        return str(value.get("text") or value.get("name") or "")
    return str(value)


def login(access, app, username):
    tid = ""
    tables = feishu("GET", f"/bitable/v1/apps/{app}/tables?page_size=100", access).get("data") or {}
    for table in tables.get("items") or []:
        if table.get("name") == "系统账号":
            tid = table.get("table_id") or ""
    rows = feishu("GET", f"/bitable/v1/apps/{app}/tables/{tid}/records?page_size=100", access)
    password = ""
    for item in (rows.get("data") or {}).get("items") or []:
        fields = item.get("fields") or {}
        if tv(fields.get("用户名")).strip() == username:
            password = tv(fields.get("密码"))
    status, body = call("POST", "/api/auth/login", payload={"username": username, "password": password})
    return status, body


def delete_record(access, app, tid, rid):
    if not rid:
        return
    try:
        feishu("POST", f"/bitable/v1/apps/{app}/tables/{tid}/records/batch_delete", access, {"records": [rid]})
    except Exception as exc:
        print("DELETE_SKIP", type(exc).__name__)


def main():
    access = feishu_token()
    app = os.environ["FEISHU_APP_TOKEN"]
    staging = os.environ["FEISHU_LEADS_TABLE_ID"]
    status, ella = login(access, app, "Ella")
    print("LOGIN_ELLA", status, ella.get("ok"), (ella.get("user") or {}).get("review_desk"))
    token = ella.get("token") or ""
    status, sales = login(access, app, "Sales")
    sales_token = sales.get("token") or ""
    status, denied = call("GET", "/api/leads/region-queue", sales_token)
    print("SALES_QUEUE", status)
    status, queue = call("GET", "/api/leads/region-queue", token)
    items = queue.get("items") or []
    print("QUEUE", status, queue.get("remaining"), queue.get("today_done"), len(queue.get("countries") or []))
    print("TOP5")
    for row in items[:5]:
        print(row.get("地区置信"), row.get("入池时间"), row.get("域名"), row.get("判型结果"))
    now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    created = feishu("POST", f"/bitable/v1/apps/{app}/tables/{PROD}/records", access, {"fields": {
        "线索标题": "自测牺牲-补判",
        "认领状态": "未认领",
        "地区": "其他 - 未知",
        "地区置信": "中",
        "判型结果": "待确认",
        "原文链接": "https://sacrifice-region-test.example/",
        "入池时间": now,
    }})
    rid = ((created.get("data") or {}).get("record") or {}).get("record_id") or ""
    print("CREATED", bool(rid))
    stage_created = feishu("POST", f"/bitable/v1/apps/{app}/tables/{staging}/records", access, {"fields": {
        "线索标题": "自测牺牲-暂存拒绝",
        "认领状态": "未认领",
        "地区": "其他 - 未知",
        "反馈结果": "无效",
        "原文链接": "https://sacrifice-staging-block.example/",
    }})
    stage_rid = ((stage_created.get("data") or {}).get("record") or {}).get("record_id") or ""
    try:
        status, again = call("GET", "/api/leads/region-queue", token)
        hit = [row for row in (again.get("items") or []) if row.get("record_id") == rid]
        print("QUEUE_PLUS", again.get("remaining"), len(hit), (hit[:1] or [{}])[0].get("地区置信"))
        status, blocked = call("POST", f"/api/leads/{stage_rid}/region-confirm", token, {"country": "Turkey"})
        print("STAGING_CONFIRM_BLOCK", status, blocked.get("message"))
        status, confirmed = call("POST", f"/api/leads/{rid}/region-confirm", token, {"country": "Turkey"})
        got = feishu("GET", f"/bitable/v1/apps/{app}/tables/{PROD}/records/{rid}", access)
        fields = ((got.get("data") or {}).get("record") or {}).get("fields") or {}
        print(
            "CONFIRM", status, confirmed.get("ok"),
            tv(fields.get("地区")), tv(fields.get("地区置信")),
            tv(fields.get("确认人")), tv(fields.get("人工确认时间")),
            tv(fields.get("认领状态")),
        )
        status, after = call("GET", "/api/leads/region-queue", token)
        still = [row for row in (after.get("items") or []) if row.get("record_id") == rid]
        print("QUEUE_BACK", after.get("remaining"), after.get("today_done"), len(still))
        status, again_confirm = call("POST", f"/api/leads/{rid}/region-confirm", token, {"country": "UK"})
        print("REPEAT", status, again_confirm.get("message"))
        feishu("PUT", f"/bitable/v1/apps/{app}/tables/{PROD}/records/{rid}", access, {"fields": {
            "反馈结果": "无效", "审核状态": "", "反馈销售": "Ella",
        }})
        status, invalid = call("POST", f"/api/leads/{rid}/feedback-review", token, {"action": "确认无效"})
        print("INVALID", status, invalid.get("ok"), invalid.get("domain"))
        status, stage_invalid = call("POST", f"/api/leads/{stage_rid}/feedback-review", token, {"action": "确认无效"})
        print("STAGING_INVALID_BLOCK", status, stage_invalid.get("message"))
        gone = False
        try:
            feishu("GET", f"/bitable/v1/apps/{app}/tables/{PROD}/records/{rid}", access)
        except RuntimeError as exc:
            gone = "RecordIdNotFound" in str(exc) or "not found" in str(exc).lower()
        print("LEAD_GONE", gone)
        rid = "" if gone else rid
    finally:
        delete_record(access, app, PROD, rid)
        delete_record(access, app, staging, stage_rid)
        tables = feishu("GET", f"/bitable/v1/apps/{app}/tables?page_size=100", access).get("data") or {}
        named = {table.get("name"): table.get("table_id") for table in tables.get("items") or []}
        for table_name, domain_field, reason_field, reason_value in (
            ("无效沉淀池", "域名", "来源", "人工确认"),
            ("排除名单", "域名", "原因", "人工确认"),
        ):
            tid = named.get(table_name) or ""
            if not tid:
                continue
            rows = []
            page = None
            while True:
                path = f"/bitable/v1/apps/{app}/tables/{tid}/records?page_size=500"
                if page:
                    path += "&page_token=" + page
                data = feishu("GET", path, access).get("data") or {}
                rows.extend(data.get("items") or [])
                if not data.get("has_more"):
                    break
                page = data.get("page_token")
            drop = []
            for row in rows:
                fields = row.get("fields") or {}
                if tv(fields.get(domain_field)) == "sacrifice-region-test.example" and tv(fields.get(reason_field)) == reason_value:
                    drop.append(row.get("record_id"))
            if drop:
                delete_record(access, app, tid, drop[0])
            print("CLEAN_" + table_name, len(drop))
        print("DONE")


if __name__ == "__main__":
    main()
