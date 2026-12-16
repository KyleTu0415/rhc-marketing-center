# -*- coding: utf-8 -*-
"""账号负责市场。只算该存什么，不访问飞书，不认领线索。"""

MARKET_FIELD = "负责市场"
ALLOWED_MARKETS = ("", "TR", "MX")
MARKET_LABELS = {"TR": "土耳其", "MX": "墨西哥"}
DEFAULT_MARKETS = {"Sales_002": "TR", "Sales_003": "MX"}


def normalize_market_code(value):
    """只接受空、TR、MX。大小写和首尾空白不算另一种码。"""
    text = str(value or "").strip().upper()
    if text in ALLOWED_MARKETS:
        return text
    shown = str(value).strip()
    raise ValueError(f"负责市场只允许空、TR、MX，不能填写「{shown}」")


def market_for_role(role, market):
    """业务员保留市场码。系统管理员、管理员和其他角色存成空。非法码先拒绝。"""
    code = normalize_market_code(market)
    if str(role or "").strip().lower() != "sales":
        return ""
    return code


def _stored_code(value):
    text = str(value or "").strip()
    upper = text.upper()
    if upper in ("TR", "MX"):
        return upper
    return text


def occupied_message(accounts, username, market_code):
    """同一个 TR 或 MX 只能在一个用户名上，已停用的也算占用。空市场不冲突。"""
    if market_code not in ("TR", "MX"):
        return ""
    owner = str(username or "")
    for item in accounts or []:
        other = str((item or {}).get("username") or "")
        if not other or other == owner:
            continue
        if _stored_code((item or {}).get("market")) == market_code:
            label = MARKET_LABELS[market_code]
            return f"{label}已被用户名 {other} 占用"
    return ""


def apply_default_markets(accounts):
    """只给角色为业务员、市场仍为空的 Sales_002、Sales_003 填默认值。已有值不覆盖。"""
    taken = set()
    for item in accounts or []:
        code = _stored_code((item or {}).get("market"))
        if code in ("TR", "MX"):
            taken.add(code)
    result = []
    for item in accounts or []:
        row = dict(item or {})
        username = str(row.get("username") or "")
        role = str(row.get("role") or "").strip().lower()
        current = str(row.get("market") or "").strip()
        code = DEFAULT_MARKETS.get(username)
        if role == "sales" and code and not current and code not in taken:
            row["market"] = code
            taken.add(code)
        result.append(row)
    return result


def accounts_from_read(records):
    """读取只带回已保存的负责市场，不补默认值，也不改已有账号。"""
    result = []
    for item in records or []:
        row = dict(item or {})
        row["market"] = str(row.get("market") or "").strip()
        result.append(row)
    return result


def plan_account_create(accounts, username, role, changes):
    """新建账号的负责市场。不传 market 时，空的 Sales_002、Sales_003 仍按用户名填。"""
    changes = dict(changes or {})
    role_key = str(role or "").strip().lower()
    if "market" in changes:
        try:
            chosen = market_for_role(role_key, changes.get("market"))
        except ValueError as exc:
            return {"ok": False, "message": str(exc), "market": ""}
    else:
        chosen = ""
        if role_key == "sales":
            provisional = [dict(item or {}) for item in accounts or []]
            provisional.append({"username": username, "role": role_key, "market": ""})
            for row in apply_default_markets(provisional):
                if str(row.get("username") or "") == str(username or ""):
                    chosen = _stored_code(row.get("market"))
                    break
    message = occupied_message(accounts, username, chosen)
    if message:
        return {"ok": False, "message": message, "market": ""}
    return {"ok": True, "message": "", "market": chosen}


def plan_account_update(account, accounts, changes):
    """算出这次要写入的字段。

    changes 里没有 market 时不改负责市场。
    只有 enabled 时不写负责市场。
    角色改成非业务员时清空负责市场。
    冲突或非法市场码时 ok 为假，fields 为空，调用方不要保存。
    """
    account = account or {}
    changes = dict(changes or {})
    old_market = _stored_code(account.get("market"))
    old_role = str(account.get("role") or "").strip().lower()
    username = str(account.get("username") or "")
    fields = {}
    new_role = old_role
    if "name" in changes:
        fields["姓名"] = changes.get("name")
    if "role" in changes:
        new_role = str(changes.get("role") or "").strip().lower()
        fields["角色"] = new_role
    if "enabled" in changes:
        fields["启用"] = "是" if changes.get("enabled") else "否"

    requested = None
    if "market" in changes:
        try:
            requested = normalize_market_code(changes.get("market"))
        except ValueError as exc:
            return {"ok": False, "message": str(exc), "fields": {}, "market": old_market}

    if new_role != "sales":
        resulting = ""
        if old_market and ("role" in changes or "market" in changes):
            fields[MARKET_FIELD] = ""
    elif requested is None:
        resulting = old_market
    else:
        resulting = requested
        if resulting != old_market:
            fields[MARKET_FIELD] = resulting
    message = occupied_message(accounts, username, fields.get(MARKET_FIELD, ""))
    if message:
        return {"ok": False, "message": message, "fields": {}, "market": old_market}
    return {"ok": True, "message": "", "fields": fields, "market": resulting}
