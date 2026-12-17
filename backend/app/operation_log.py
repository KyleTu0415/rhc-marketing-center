# -*- coding: utf-8 -*-
"""用户操作日志的字段和摘要。不访问网络，也不写飞书。"""

from datetime import datetime, timedelta, timezone

LOG_TABLE = "用户操作日志"
LOG_COLUMNS = ("时间", "操作人", "用户名", "动作", "对象", "摘要")
LOG_FIELDS = [{"field_name": name, "type": 1} for name in LOG_COLUMNS]
LOG_LIMIT = 200
_CST = timezone(timedelta(hours=8))


def operation_stamp(now=None) -> str:
    """东八区，精确到分钟。"""
    if now is None:
        current = datetime.now(_CST)
    elif now.tzinfo is None:
        current = now.replace(tzinfo=_CST)
    else:
        current = now.astimezone(_CST)
    return current.strftime("%Y-%m-%d %H:%M")


def build_operation_record(user_info, action, target="", summary="", now=None) -> dict:
    """只产出六个文本字段。登录信息里的密码不会进入任何字段。"""
    info = user_info or {}
    name = str(info.get("name") or "").strip()
    username = str(info.get("username") or "").strip()
    return {
        "时间": operation_stamp(now),
        "操作人": name or username,
        "用户名": username,
        "动作": str(action or "").strip(),
        "对象": str(target or "").strip(),
        "摘要": str(summary or "").strip(),
    }


def search_log_summary(markets, queries=None, password=None, mail_body=None) -> str:
    """摘要只留市场组合。搜索词、密码、邮箱正文直接丢掉。"""
    del queries, password, mail_body
    if isinstance(markets, str):
        parts = [part.strip() for part in markets.split(",") if part.strip()]
    else:
        parts = [str(part or "").strip() for part in (markets or []) if str(part or "").strip()]
    return ",".join(parts)


def confirm_invalid_summary(blacklisted) -> str:
    if blacklisted:
        return "已把域名写入排除名单"
    return "没有把域名写入排除名单"


def account_operation_entries(before_market, before_enabled, written_fields, enabled_sent):
    """账号保存成功后要记的条目。只改姓名、密码或角色时返回空。"""
    fields = written_fields or {}
    entries = []
    if "负责市场" in fields:
        entries.append(("修改负责市场", str(fields.get("负责市场") or "").strip()))
    if enabled_sent is not None and bool(enabled_sent) != bool(before_enabled):
        entries.append(("启用" if enabled_sent else "停用", ""))
    return entries


def public_operation_row(raw) -> dict:
    row = raw or {}
    return {key: str(row.get(key) or "").strip() for key in LOG_COLUMNS}


def sort_operation_logs(rows, limit=LOG_LIMIT):
    ordered = sorted(
        (public_operation_row(row) for row in (rows or [])),
        key=lambda row: row.get("时间") or "",
        reverse=True,
    )
    return ordered[:limit]
