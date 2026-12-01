# -*- coding: utf-8 -*-
"""一次性导入：把仓库根目录 seed_judge_config.json 写入五张判型配置表。

幂等：已存在的记录按主键跳过。
    判型词表、搜索词表：词条 + 词类
    域名名单：域名 + 名单类型
    判型角色：角色编号
    判型规则：规则编号

用法（在仓库根目录，需已配置飞书环境变量）：
    python scripts/seed_judge_config.py --dry-run
    python scripts/seed_judge_config.py
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SEED_PATH = os.path.join(ROOT, "seed_judge_config.json")
BATCH_SIZE = 500

# 导入顺序：角色在规则前面
TABLE_SPECS = [
    ("判型词表", "judge_keywords_table_id", "JUDGE_KEYWORDS_FIELDS", ("词条", "词类")),
    ("搜索词表", "judge_terms_table_id", "JUDGE_TERMS_FIELDS", ("词条", "词类")),
    ("域名名单", "judge_domains_table_id", "JUDGE_DOMAINS_FIELDS", ("域名", "名单类型")),
    ("判型角色", "judge_roles_table_id", "JUDGE_ROLES_FIELDS", ("角色编号",)),
    ("判型规则", "judge_rules_table_id", "JUDGE_RULES_FIELDS", ("规则编号",)),
]


def _load_env():
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    env_path = os.path.join(ROOT, "backend", ".env")
    if os.path.isfile(env_path):
        load_dotenv(env_path)


def _load_seed():
    with open(SEED_PATH, encoding="utf-8") as f:
        data = json.load(f)
    tables = data.get("tables") or {}
    missing = [name for name, *_rest in TABLE_SPECS if name not in tables]
    if missing:
        raise SystemExit(f"[seed] JSON 缺少表：{', '.join(missing)}")
    return data, tables


def _check_options(table_name, rows, schema):
    allowed = {}
    for fdef in schema:
        if fdef.get("type") == 3:
            allowed[fdef["field_name"]] = {o["name"] for o in fdef["property"]["options"]}
    bad = []
    for idx, row in enumerate(rows, start=1):
        for field, opts in allowed.items():
            if row.get(field) not in opts:
                bad.append(f"第{idx}条 {field}={row.get(field)!r}")
    if bad:
        preview = "；".join(bad[:8])
        raise SystemExit(f"[seed] {table_name} 有单选值不在 schema 里：{preview}")


def _row_key(row, key_fields, tv):
    return tuple(tv(row.get(field)).strip() for field in key_fields)


def _label(row, key_fields):
    return " / ".join(str(row.get(field, "")) for field in key_fields)


def _to_record(row, schema):
    fields = {}
    for fdef in schema:
        name = fdef["field_name"]
        if name not in row:
            continue
        val = row[name]
        typ = fdef["type"]
        if typ == 7:
            fields[name] = bool(val)
        elif typ == 2:
            if val is None or val == "":
                continue
            fields[name] = int(val)
        else:
            if val is None:
                continue
            text = str(val)
            if text == "":
                continue
            fields[name] = text
    return {"fields": fields}


def _existing_keys(tid, key_fields, feishu_api, app_token, tv):
    keys = set()
    page_token = None
    while True:
        path = f"/bitable/v1/apps/{app_token}/tables/{tid}/records?page_size=100"
        if page_token:
            path += f"&page_token={page_token}"
        resp = feishu_api("GET", path)
        if resp.get("code") not in (0, None):
            raise RuntimeError(f"读取已有记录失败: {resp.get('code')} {resp.get('msg')}")
        data = resp.get("data") or {}
        for item in data.get("items") or []:
            keys.add(_row_key(item.get("fields") or {}, key_fields, tv))
        if not data.get("has_more"):
            break
        page_token = data.get("page_token")
        if not page_token:
            break
    return keys


def _batch_create(tid, records, feishu_api, app_token):
    resp = feishu_api(
        "POST",
        f"/bitable/v1/apps/{app_token}/tables/{tid}/records/batch_create",
        {"records": records},
        timeout=60,
    )
    if resp.get("code") not in (0, None):
        raise RuntimeError(f"batch_create 失败: {resp.get('code')} {resp.get('msg')}")
    return resp


def main():
    dry_run = "--dry-run" in sys.argv
    _load_env()
    from app.main import FEISHU_ATK, _feishu_api, _tv
    from app import business

    if not FEISHU_ATK:
        raise SystemExit("[seed] FEISHU_APP_TOKEN 未配置")

    data, tables = _load_seed()
    tag = "[seed][dry-run]" if dry_run else "[seed]"
    print(f"{tag} 来源 seed_judge_config.json "
          f"market={data.get('market')} version={data.get('rules_version')}")

    summaries = []
    for table_name, id_fn_name, fields_name, key_fields in TABLE_SPECS:
        rows = tables[table_name]
        schema = getattr(business, fields_name)
        _check_options(table_name, rows, schema)
        id_fn = getattr(business, id_fn_name)
        tid = id_fn(create_if_missing=not dry_run)
        if not tid:
            existing = set()
            print(f"{tag} {table_name} 表不存在，本次不建表")
        else:
            existing = _existing_keys(tid, key_fields, _feishu_api, FEISHU_ATK, _tv)
        pending = []
        skipped = 0
        seen = set(existing)
        for row in rows:
            key = _row_key(row, key_fields, _tv)
            label = _label(row, key_fields)
            if not all(key):
                raise SystemExit(f"[seed] {table_name} 主键为空：{label}")
            if key in seen:
                skipped += 1
                print(f"{tag} 跳过 {table_name} {label}")
                continue
            seen.add(key)
            pending.append(row)
        created = 0
        if pending and not dry_run:
            for offset in range(0, len(pending), BATCH_SIZE):
                chunk = pending[offset:offset + BATCH_SIZE]
                _batch_create(
                    tid,
                    [_to_record(row, schema) for row in chunk],
                    _feishu_api,
                    FEISHU_ATK,
                )
                for row in chunk:
                    created += 1
                    print(f"{tag} 新建 {table_name} {_label(row, key_fields)}")
        elif pending:
            for row in pending:
                created += 1
                print(f"{tag} 新建 {table_name} {_label(row, key_fields)}")
        line = f"{tag} 汇总 {table_name} table_id={tid or '-'} 新建 {created} 跳过 {skipped}"
        print(line)
        summaries.append({
            "table": table_name,
            "table_id": tid or "",
            "created": created,
            "skipped": skipped,
            "source": len(rows),
        })
    print(f"{tag} 完成")
    return summaries


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[seed] 失败: {exc}")
        sys.exit(1)
