# -*- coding: utf-8 -*-
"""账号负责市场。只算该存什么、信号库该给谁、补判队列该收谁。不访问飞书，不写线索。"""

MARKET_FIELD = "负责市场"
MARKET_ORDER = ("TR", "MX")
MARKET_LABELS = {"TR": "土耳其", "MX": "墨西哥"}
COUNTRY_MARKET = {"Turkey": "TR", "Mexico": "MX"}
MARKET_COUNTRY = {code: name for name, code in COUNTRY_MARKET.items()}
# 地区字段的中英别名：Excel 导入手填「土耳其/墨西哥」等中文写法时同样命中市场代码。
COUNTRY_ALIASES = {
    "Turkey": "TR", "Türkiye": "TR", "土耳其": "TR",
    "Mexico": "MX", "墨西哥": "MX",
}
SIGNAL_VERDICTS = ("直接相关", "待确认", "不相关")
SIGNAL_CONFIDENCE = ("中", "高", "人工确认")
NON_SPECIFIC_REGIONS = ("", "未知", "欧洲", "阿拉伯语区", "东欧区")
DEFAULT_MARKETS = {"Sales_002": "TR", "Sales_003": "MX"}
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


def market_for_role(role, market, username=""):
    """任何角色都保留规范字符串。非法码先拒绝。"""
    del role, username
    return normalize_market_code(market)


def market_edit_guard(actor_role, fields):
    """系统管理员可改账号。管理员只能单独提交 market，多带别的字段就整次拒绝。"""
    role = _role_key(actor_role)
    present = set(fields or [])
    if role == "sysadmin":
        return {"ok": True, "message": ""}
    if role != "admin":
        return {"ok": False, "message": "仅系统管理员可修改账号"}
    if present != {"market"}:
        return {"ok": False, "message": "管理员只能单独修改负责市场"}
    return {"ok": True, "message": ""}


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


def claim_assignee(verdict, region, confidence, accounts, existing_claimer=""):
    """新判型这次要写入的结果、地区和置信，决定认领给谁。

    只有直接相关、置信为高、地区是 Turkey 或 Mexico 才分配。
    启用中且负责市场包含该码的账号正好一个，用其姓名，姓名空则用用户名。
    没有、多于一个、只有已停用，或已经有认领人，都返回空。
    """
    if str(existing_claimer or "").strip():
        return ""
    if str(verdict or "").strip() != "直接相关":
        return ""
    if str(confidence or "").strip() != "高":
        return ""
    code = COUNTRY_MARKET.get(str(region or "").strip())
    if not code:
        return ""
    holders = []
    for item in accounts or []:
        row = item or {}
        if row.get("enabled", True) is False:
            continue
        if code not in codes_in_stored(row.get("market")):
            continue
        holders.append(row)
    if len(holders) != 1:
        return ""
    holder = holders[0]
    return str(holder.get("name") or "").strip() or str(holder.get("username") or "").strip()


def country_of_region(region):
    """地区字段归一成国家名。中文英文写法都能识别（土耳其=Turkey、墨西哥=Mexico）。

    顺序：先整串命中；再对「A - B」「A B」两种分隔各拆一次、前后段分别识别
    （覆盖「土耳其 - 伊斯坦布尔」「Turkey - Istanbul」「其他 - 土耳其」）；
    都不命中时保持原行为——去掉「其他 - 」前缀只留后半段。
    """
    text = str(region or "").strip()
    hit = _match_country(text)
    if hit:
        return hit
    for sep in (" - ", " "):
        parts = text.split(sep, 1)
        if len(parts) == 2:
            for candidate in (parts[0].strip(), parts[1].strip()):
                hit = _match_country(candidate)
                if hit:
                    return hit
    parts = text.split(" - ", 1)
    if len(parts) == 2:
        return parts[1].strip()
    return text


def _match_country(text):
    """查中英别名表与标准国名。命中返回标准英文名，否则返回空。"""
    alias = COUNTRY_ALIASES.get(text)
    if alias:
        return MARKET_COUNTRY[alias]
    if text in COUNTRY_MARKET:
        return text
    return ""


def _lead_value(lead, key):
    return str((lead or {}).get(key) or "").strip()


def _open_unclaimed_lead(lead):
    """未认领、未被系统排除，且判型是直接相关、待确认或不相关。"""
    if _lead_value(lead, "系统排除"):
        return False
    if _lead_value(lead, "认领状态") != "未认领":
        return False
    if _lead_value(lead, "认领人"):
        return False
    return _lead_value(lead, "判型结果") in SIGNAL_VERDICTS


def is_file_import_lead(lead):
    return _lead_value(lead, "来源") == "文件导入"


def _open_imported_unclaimed(lead):
    """文件导入未认领记录：判型完成前也可以留在信号库。"""
    if _lead_value(lead, "系统排除"):
        return False
    if _lead_value(lead, "认领状态") != "未认领":
        return False
    if _lead_value(lead, "认领人"):
        return False
    verdict = _lead_value(lead, "判型结果")
    return (not verdict) or verdict in SIGNAL_VERDICTS


def import_hold_kind(lead):
    """文件导入的留置方式。sales 留给导入销售，admin 等管理员分配。"""
    if not is_file_import_lead(lead):
        return ""
    hold = _lead_value(lead, "导入归属")
    if hold and hold != "admin":
        return "sales"
    return "admin"


def import_hold_username(lead):
    if import_hold_kind(lead) != "sales":
        return ""
    return _lead_value(lead, "导入归属") or _lead_value(lead, "导入人")


def _enabled_market_holders(accounts, code):
    holders = []
    for item in accounts or []:
        row = item or {}
        if row.get("enabled", True) is False:
            continue
        if code not in codes_in_stored(row.get("market")):
            continue
        holders.append(row)
    return holders


def signal_library_owner(lead, accounts):
    """能进信号库时，返回那一个启用中负责人的用户名。否则返回空。"""
    if is_file_import_lead(lead):
        return import_hold_username(lead)
    if not _open_unclaimed_lead(lead):
        return ""
    if _lead_value(lead, "地区置信") not in SIGNAL_CONFIDENCE:
        return ""
    code = COUNTRY_MARKET.get(country_of_region((lead or {}).get("地区")))
    if not code:
        return ""
    holders = _enabled_market_holders(accounts, code)
    if len(holders) != 1:
        return ""
    return str(holders[0].get("username") or "").strip()


def _lead_market_code(lead):
    """线索地区能识别出的市场代码。识别不出返回空。"""
    return COUNTRY_MARKET.get(country_of_region((lead or {}).get("地区"))) or ""


def _manager_open_lead(lead):
    """管理员/系统管理员的开放信号判定：未认领未排除、判型完成、置信达标、市场可识别。

    不依赖市场是否有唯一启用负责人——销售离职或市场负责人空缺时线索不悬空，
    管理员可直接操作并在信号总表重新分配。置信门槛保留，低质线索不进信号库。
    """
    if not _open_unclaimed_lead(lead):
        return False
    if _lead_value(lead, "地区置信") not in SIGNAL_CONFIDENCE:
        return False
    return bool(_lead_market_code(lead))


def lead_in_signal_library(lead, accounts, username, role=""):
    """能认领或反馈时为真。

    管理员和系统管理员可操作全部开放信号（搜索线索与各类导入留置），不绑具体负责人；
    其他人：搜索线索须是该市场唯一启用负责人，sales 导入的留给导入人本人。
    """
    if _role_key(role) in ("admin", "sysadmin"):
        if is_file_import_lead(lead):
            return _open_imported_unclaimed(lead)
        return _manager_open_lead(lead)
    if is_file_import_lead(lead):
        if not _open_imported_unclaimed(lead):
            return False
        kind = import_hold_kind(lead)
        if kind == "sales":
            return import_hold_username(lead) == str(username or "").strip()
        return _lead_value(lead, "导入人") == str(username or "").strip()
    owner = signal_library_owner(lead, accounts)
    if not owner:
        return False
    return owner == str(username or "").strip()


def public_lead_view(lead, accounts, username, role=""):
    """信号库返回给页面的一条。管理员对已分配市场可操作，其他人只在自己是唯一启用负责人时为真。"""
    row = dict(lead or {})
    row["可操作"] = lead_in_signal_library(lead, accounts, username, role)
    return row


def lead_visible_in_signal_library(lead, accounts, username, role=""):
    """信号库能看见的范围。管理员和系统管理员看全部开放信号，其他人只看自己负责市场或自己导入的。"""
    if is_file_import_lead(lead):
        if not _open_imported_unclaimed(lead):
            return False
        kind = import_hold_kind(lead)
        role_key = _role_key(role)
        if kind == "admin":
            return role_key in ("sysadmin", "admin")
        if role_key in ("sysadmin", "admin"):
            return True
        return import_hold_username(lead) == str(username or "").strip()
    if _role_key(role) in ("sysadmin", "admin"):
        return _manager_open_lead(lead)
    owner = signal_library_owner(lead, accounts)
    if not owner:
        return False
    return owner == str(username or "").strip()


def lead_in_region_queue(lead, accounts):
    """进不了任何销售信号库、仍要人工补判的未认领线索。

    人工确认过的具体国家，如果没有唯一启用中负责人，离开队列，不进信号库。
    """
    if is_file_import_lead(lead):
        return False
    if not _open_unclaimed_lead(lead):
        return False
    if signal_library_owner(lead, accounts):
        return False
    confidence = _lead_value(lead, "地区置信")
    country = country_of_region((lead or {}).get("地区"))
    if confidence in ("", "低", "无"):
        return True
    if country in NON_SPECIFIC_REGIONS:
        return True
    return confidence in ("中", "高")


def region_skips_exclusion(region):
    """确认无效时，这些地区只移出线索表，不把域名写入排除名单。"""
    return country_of_region(region) in NON_SPECIFIC_REGIONS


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


def plan_account_update(account, accounts, changes, actor_role="sysadmin"):
    """算出这次要写入的字段。

    changes 里没有 market 时不改负责市场。
    改角色、改姓名、停用和启用都不清空负责市场。
    管理员只能单独提交 market，多带别的字段则整次拒绝。
    冲突或非法市场码时 ok 为假，fields 为空，调用方不要保存。
    """
    account = account or {}
    changes = dict(changes or {})
    old_market = str(account.get("market") or "").strip()
    old_canonical = normalize_market_code(",".join(codes_in_stored(old_market)))
    username = str(account.get("username") or "")
    gate = market_edit_guard(actor_role, changes.keys())
    if not gate["ok"]:
        return {"ok": False, "message": gate["message"], "fields": {}, "market": old_market}
    fields = {}
    if "name" in changes:
        fields["姓名"] = changes.get("name")
    if "role" in changes:
        fields["角色"] = str(changes.get("role") or "").strip().lower()
    if "enabled" in changes:
        fields["启用"] = "是" if changes.get("enabled") else "否"

    requested = None
    if "market" in changes:
        try:
            requested = normalize_market_code(changes.get("market"))
        except ValueError as exc:
            return {"ok": False, "message": str(exc), "fields": {}, "market": old_market}

    if requested is None:
        resulting = old_market
    else:
        resulting = requested
        if resulting != old_canonical:
            fields[MARKET_FIELD] = resulting
    message = occupied_message(accounts, username, fields.get(MARKET_FIELD, ""))
    if message:
        return {"ok": False, "message": message, "fields": {}, "market": old_market}
    return {"ok": True, "message": "", "fields": fields, "market": resulting}
