# -*- coding: utf-8 -*-
"""账号负责市场。只算该存什么，不访问飞书，不认领线索。"""

MARKET_FIELD = "负责市场"
MARKET_ORDER = ("TR", "MX")
MARKET_LABELS = {"TR": "土耳其", "MX": "墨西哥"}
DEFAULT_MARKETS = {"Sales_002": "TR", "Sales_003": "MX"}
SALES_001 = "Sales_001"
ROLE_GROUP_ORDER = ("admin", "sales", "sysadmin")
ADMIN_USERNAME_FIRST = ("Admin_001", "Admin_002", "Admin_003")


def _market_parts(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return str(value).split(",")


def codes_in_stored(value):
    """从已保存的文本里取出 TR、MX。不改原字符串，也无法识别的片段忽略。"""
    found = []
    for part in _market_parts(value):
        token = str(part or "").strip().upper()
        if token in MARKET_ORDER and token not in found:
            found.append(token)
    return [code for code in MARKET_ORDER if code in found]


def normalize_market_code(value):
    """收成空、TR、MX 或 TR,MX。顺序固定，去掉重复和空格。有无法识别的代码就拒绝。"""
    found = []
    for part in _market_parts(value):
        token = str(part or "").strip().upper()
        if not token:
            continue
        if token not in MARKET_ORDER:
            shown = str(part).strip()
            raise ValueError(f"负责市场只允许空、TR、MX，不能填写「{shown}」")
        if token not in found:
            found.append(token)
    return ",".join(code for code in MARKET_ORDER if code in found)


def _role_key(role):
    key = str(role or "").strip().lower()
    if key == "viewer":
        return "admin"
    return key


def can_hold_market(username, role):
    """业务员可以负责市场。用户名正好是 Sales_001 且角色仍是管理员时也可以。"""
    role_key = _role_key(role)
    if role_key == "sales":
        return True
    return str(username or "") == SALES_001 and role_key == "admin"


def market_for_role(role, market, username=""):
    """能负责市场的账号保留规范字符串。其他角色存成空。非法码先拒绝。"""
    code = normalize_market_code(market)
    if not can_hold_market(username, role):
        return ""
    return code


def sort_accounts(accounts):
    """先按管理员、业务员、系统管理员分组，同组按用户名排序，不看姓名。"""
    rows = [dict(item or {}) for item in accounts or []]
    rows.sort(key=_account_sort_key)
    return rows


def _account_sort_key(account):
    account = account or {}
    role_key = _role_key(account.get("role"))
    if role_key not in ROLE_GROUP_ORDER:
        role_key = "sales"
    group = ROLE_GROUP_ORDER.index(role_key)
    username = str(account.get("username") or "").casefold()
    pin = len(ADMIN_USERNAME_FIRST)
    if role_key == "admin":
        for index, name in enumerate(ADMIN_USERNAME_FIRST):
            if username == name.casefold():
                pin = index
                break
    return (group, pin, username)


def occupied_message(accounts, username, market_value):
    """每个国家同一时间只能在一个用户名上，已停用的也算占用。空市场不冲突。"""
    wanted = codes_in_stored(market_value)
    if not wanted:
        return ""
    owner = str(username or "")
    messages = []
    for code in wanted:
        for item in accounts or []:
            other = str((item or {}).get("username") or "")
            if not other or other == owner:
                continue
            if code in codes_in_stored((item or {}).get("market")):
                messages.append(f"{MARKET_LABELS[code]}已被用户名 {other} 占用")
                break
    return "；".join(messages)


def locked_markets(accounts, username):
    """别的用户名已经占着的国家。自己占着的不算锁，已停用的也算锁。"""
    owner = str(username or "")
    locked = []
    for code in MARKET_ORDER:
        for item in accounts or []:
            other = str((item or {}).get("username") or "")
            if not other or other == owner:
                continue
            if code in codes_in_stored((item or {}).get("market")):
                locked.append(code)
                break
    return locked


def apply_default_markets(accounts):
    """只给角色为业务员、市场仍为空的 Sales_002、Sales_003 填默认值。已有值不覆盖。"""
    taken = set()
    for item in accounts or []:
        taken.update(codes_in_stored((item or {}).get("market")))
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
            chosen = market_for_role(role_key, changes.get("market"), username)
        except ValueError as exc:
            return {"ok": False, "message": str(exc), "market": ""}
    else:
        chosen = ""
        if role_key == "sales":
            provisional = [dict(item or {}) for item in accounts or []]
            provisional.append({"username": username, "role": role_key, "market": ""})
            for row in apply_default_markets(provisional):
                if str(row.get("username") or "") == str(username or ""):
                    chosen = normalize_market_code(row.get("market"))
                    break
    message = occupied_message(accounts, username, chosen)
    if message:
        return {"ok": False, "message": message, "market": ""}
    return {"ok": True, "message": "", "market": chosen}


def plan_account_update(account, accounts, changes):
    """算出这次要写入的字段。

    changes 里没有 market 时不改负责市场。
    只有 enabled 时不写负责市场。
    角色改成不能负责市场的角色时清空负责市场。
    Sales_001 仍是管理员时，改姓名不清空。
    冲突或非法市场码时 ok 为假，fields 为空，调用方不要保存。
    """
    account = account or {}
    changes = dict(changes or {})
    old_market = str(account.get("market") or "").strip()
    old_canonical = normalize_market_code(",".join(codes_in_stored(old_market)))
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

    if not can_hold_market(username, new_role):
        resulting = ""
        if old_canonical and ("role" in changes or "market" in changes):
            fields[MARKET_FIELD] = ""
    elif requested is None:
        resulting = old_market
    else:
        resulting = requested
        if resulting != old_canonical:
            fields[MARKET_FIELD] = resulting
    message = occupied_message(accounts, username, fields.get(MARKET_FIELD, ""))
    if message:
        return {"ok": False, "message": message, "fields": {}, "market": old_market}
    return {"ok": True, "message": "", "fields": fields, "market": resulting}
