# -*- coding: utf-8 -*-
"""主数据管理：产品分类、市场清单、通用字典。

单一数据源原则：全系统所有数据标准（分类/市场/币种/单位/判定枚举/判型角色）
都从这三张飞书表取值。读取走 5 分钟缓存；写入方（管理员界面）负责失效缓存。

主数据只管「基准字典」，不管业务逻辑：判型规则、搜索词表、跟进阈值
仍留在各自的五表体系里，不进主数据。
"""

import threading
import time

# ---------- 表结构 ----------

CATEGORIES_TABLE = "主数据_产品分类"
MARKETS_TABLE = "主数据_市场"
DICT_TABLE = "主数据_字典"

CATEGORIES_SCHEMA = [
    {"field_name": "一级分类", "type": 1},
    {"field_name": "二级类型", "type": 1},
    {"field_name": "英文名称", "type": 1},
    {"field_name": "排序", "type": 1},
    {"field_name": "启用", "type": 1},
]
MARKETS_SCHEMA = [
    {"field_name": "市场代码", "type": 1},
    {"field_name": "市场名称", "type": 1},
    {"field_name": "语种", "type": 1},
    {"field_name": "币种", "type": 1},
    {"field_name": "状态", "type": 1},
    {"field_name": "排序", "type": 1},
    {"field_name": "启用", "type": 1},
]
DICT_SCHEMA = [
    {"field_name": "字典类型", "type": 1},
    {"field_name": "值代码", "type": 1},
    {"field_name": "值名称", "type": 1},
    {"field_name": "英文名称", "type": 1},
    {"field_name": "排序", "type": 1},
    {"field_name": "启用", "type": 1},
    {"field_name": "备注", "type": 1},
]

TABLES = [
    (CATEGORIES_TABLE, CATEGORIES_SCHEMA),
    (MARKETS_TABLE, MARKETS_SCHEMA),
    (DICT_TABLE, DICT_SCHEMA),
]

# ---------- 种子数据（首次建表时写入；表已有数据不覆盖） ----------

SEED_CATEGORIES = [
    # 一级行（二级类型为空，排序为大类间顺序）
    ("动物麻醉解决方案", "", "", "1", "是"),
    ("动物麻醉解决方案", "动物麻醉工作站", "Animal Anesthesia Workstation", "1", "是"),
    ("麻醉设备", "", "", "2", "是"),
    ("麻醉设备", "麻醉机", "Anesthesia Machine", "1", "是"),
    ("麻醉设备", "麻醉呼吸机", "Anesthesia Ventilator", "2", "是"),
    ("呼吸治疗设备", "", "", "3", "是"),
    ("呼吸治疗设备", "动物呼吸机", "Animal Ventilator", "1", "是"),
    ("配套设备", "", "", "4", "是"),
    ("配套设备", "配套设备", "External Accessories", "1", "是"),
]

SEED_MARKETS = [
    ("TR", "土耳其", "土耳其语", "TRY", "已开通", "1", "是"),
    ("MX", "墨西哥", "西班牙语", "MXN", "已开通", "2", "是"),
    ("CO", "哥伦比亚", "西班牙语", "COP", "待开通", "3", "是"),
    ("CL", "智利", "西班牙语", "CLP", "待开通", "4", "是"),
    ("AR", "阿根廷", "西班牙语", "ARS", "待开通", "5", "是"),
    ("PE", "秘鲁", "西班牙语", "PEN", "待开通", "6", "是"),
    ("EC", "厄瓜多尔", "西班牙语", "USD", "待开通", "7", "是"),
]

SEED_DICTS = [
    # 币种
    ("币种", "USD", "美元", "USD Dollar", "1", "是", ""),
    ("币种", "TRY", "土耳其里拉", "Turkish Lira", "2", "是", ""),
    ("币种", "MXN", "墨西哥比索", "Mexican Peso", "3", "是", ""),
    ("币种", "EUR", "欧元", "Euro", "4", "是", ""),
    ("币种", "COP", "哥伦比亚比索", "Colombian Peso", "5", "是", ""),
    ("币种", "CLP", "智利比索", "Chilean Peso", "6", "是", ""),
    ("币种", "ARS", "阿根廷比索", "Argentine Peso", "7", "是", ""),
    ("币种", "PEN", "秘鲁索尔", "Peruvian Sol", "8", "是", ""),
    # 计量单位
    ("计量单位", "台", "台", "Unit", "1", "是", "整机设备"),
    ("计量单位", "set", "套", "Set", "2", "是", "成套配件"),
    ("计量单位", "pcs", "件", "Piece", "3", "是", "单件配件"),
    ("计量单位", "kg", "千克", "Kilogram", "4", "是", "重量"),
    ("计量单位", "L", "升", "Litre", "5", "是", "容量"),
    ("计量单位", "L/min", "升每分钟", "Litre per minute", "6", "是", "流量"),
    # 信号判定枚举
    ("信号判定", "直接相关", "直接相关", "", "1", "是", "可开发"),
    ("信号判定", "待确认", "待确认", "", "2", "是", "进复核队列"),
    ("信号判定", "不相关", "不相关", "", "3", "是", "不跟"),
    # 判型词类（判型词表用；与 config.html 前端选项兜底一致）
    ("判型词类", "vet-mark", "兽医标记", "", "1", "是", ""),
    ("判型词类", "equipment", "设备", "", "2", "是", ""),
    ("判型词类", "accessory", "配件", "", "3", "是", ""),
    ("判型词类", "consumable", "耗材", "", "4", "是", ""),
    ("判型词类", "medicine", "药品", "", "5", "是", ""),
    ("判型词类", "livestock", "畜牧", "", "6", "是", ""),
    ("判型词类", "clinic", "诊所", "", "7", "是", ""),
    ("判型词类", "platform", "平台", "", "8", "是", ""),
    ("判型词类", "cn-overseas", "中国海外", "", "9", "是", ""),
    ("判型词类", "manufacturer", "制造商", "", "10", "是", ""),
    # 搜索词类（搜索词表用）
    ("搜索词类", "role-combo", "角色组合", "", "1", "是", ""),
    ("搜索词类", "en-word", "英文词", "", "2", "是", ""),
    ("搜索词类", "competitor-model", "竞品型号", "", "3", "是", ""),
    ("搜索词类", "animal", "动物", "", "4", "是", ""),
    # 域名名单类型（域名名单用）
    ("域名名单类型", "local-domain", "本地域名", "", "1", "是", ""),
    ("域名名单类型", "brand-domain", "品牌域名", "", "2", "是", ""),
    ("域名名单类型", "content-blacklist", "内容黑名单", "", "3", "是", ""),
    ("域名名单类型", "catalog-site", "目录站", "", "4", "是", ""),
    # 表格字段（表格识别表头目标字段；与 main.py VALID_HEADER_TARGETS 对齐）
    ("表格字段", "company", "公司名", "", "1", "是", "导入表头识别目标"),
    ("表格字段", "website", "官网", "", "2", "是", ""),
    ("表格字段", "region", "地区", "", "3", "是", ""),
    ("表格字段", "email", "邮箱", "", "4", "是", ""),
    ("表格字段", "phone", "电话", "", "5", "是", ""),
    ("表格字段", "linkedin", "LinkedIn", "", "6", "是", ""),
    ("表格字段", "decision_maker", "决策人", "", "7", "是", ""),
]

# ---------- 兜底常量（飞书不可用时接口降级用，与种子一致） ----------

FALLBACK = {
    "categories": [
        {"一级分类": c[0], "二级类型": c[1], "英文名称": c[2], "排序": c[3], "启用": c[4]}
        for c in SEED_CATEGORIES
    ],
    "markets": [
        {"市场代码": m[0], "市场名称": m[1], "语种": m[2], "币种": m[3], "状态": m[4], "排序": m[5], "启用": m[6]}
        for m in SEED_MARKETS
    ],
    "dicts": [
        {"字典类型": d[0], "值代码": d[1], "值名称": d[2], "英文名称": d[3], "排序": d[4], "启用": d[5], "备注": d[6]}
        for d in SEED_DICTS
    ],
}

# ---------- 运行时注入（main.py 在启动时调用 init） ----------

_feishu_api = None
_ensure_named_table = None
_atk = ""
_injected = False

_lock = threading.Lock()
_cache = {"data": None, "at": 0.0}
_TTL = 300.0  # 5 分钟


def init(feishu_api, ensure_named_table, atk):
    """main.py 注入飞书调用能力。失败不抛异常，读接口自动走兜底。"""
    global _feishu_api, _ensure_named_table, _atk, _injected
    _feishu_api = feishu_api
    _ensure_named_table = ensure_named_table
    _atk = atk
    _injected = True


def _tv(v):
    if v is None:
        return ""
    if isinstance(v, list):
        return ", ".join(str(x.get("text", x) if isinstance(x, dict) else x) for x in v)
    if isinstance(v, dict):
        return v.get("text", str(v))
    return str(v)


def _fetch_rows(tid, text_columns):
    rows = []
    page_token = None
    while True:
        path = f"/bitable/v1/apps/{_atk}/tables/{tid}/records?page_size=500"
        if page_token:
            path += f"&page_token={page_token}"
        resp = _feishu_api("GET", path, timeout=20)
        data = resp.get("data") or {}
        for item in data.get("items") or []:
            fields = item.get("fields") or {}
            row = {"record_id": item.get("record_id") or ""}
            for key in text_columns:
                row[key] = _tv(fields.get(key)).strip()
            rows.append(row)
        if not data.get("has_more"):
            break
        page_token = data.get("page_token")
        if not page_token:
            break
    return rows


def ensure_and_seed():
    """建表 + 空表写种子 + 分类表结构修复。幂等。返回 (categories, markets, dicts)。"""
    tids = {}
    for name, schema in TABLES:
        tids[name] = _ensure_named_table(name, schema)
    result = {}
    for name, seed in ((CATEGORIES_TABLE, SEED_CATEGORIES), (MARKETS_TABLE, SEED_MARKETS), (DICT_TABLE, SEED_DICTS)):
        tid = tids[name]
        schema = dict(TABLES)[name]
        cols = [f["field_name"] for f in schema]
        rows = _fetch_rows(tid, cols)
        if not rows:
            for values in seed:
                payload = {"fields": {col: val for col, val in zip(cols, values)}}
                _feishu_api("POST", f"/bitable/v1/apps/{_atk}/tables/{tid}/records", payload)
            rows = _fetch_rows(tid, cols)
        elif name == DICT_TABLE:
            # 字典表按组补缺：种子行「值代码或值名称」任一在同组已出现即视为已有，不补。
            # （值代码被管理员改过时，值名称仍在——不误回补；滚动部署并发双写由下面去重复核兜底）
            have = set()
            for r in rows:
                g = str(r.get("字典类型") or "").strip()
                have.add((g, str(r.get("值代码") or "").strip()))
                have.add((g, str(r.get("值名称") or "").strip()))
            added = False
            for values in seed:
                if (values[0], values[1]) in have or (values[0], values[2]) in have:
                    continue
                if values[0] == "判型角色":
                    continue
                payload = {"fields": {col: val for col, val in zip(cols, values)}}
                _feishu_api("POST", f"/bitable/v1/apps/{_atk}/tables/{tid}/records", payload)
                added = True
            if added:
                rows = _fetch_rows(tid, cols)
                # 去重复核：同组「值名称+值代码」完全一致的行只留最早一条（防部署竞态双写）
                seen = {}
                for r in rows:
                    key = (str(r.get("字典类型") or "").strip(),
                           str(r.get("值代码") or "").strip(),
                           str(r.get("值名称") or "").strip())
                    if not key[2] and not key[1]:
                        continue
                    if key in seen:
                        try:
                            _feishu_api("DELETE", f"/bitable/v1/apps/{_atk}/tables/{tid}/records/{r.get('record_id')}")
                        except Exception as e:
                            print(f"[master-data] 去重删除失败: {e}")
                    else:
                        seen[key] = r
        if name == CATEGORIES_TABLE:
            _repair_categories(tid, cols)
            rows = _fetch_rows(tid, cols)
        key = {"主数据_产品分类": "categories", "主数据_市场": "markets", "主数据_字典": "dicts"}[name]
        result[key] = rows
    return result


def _repair_categories(tid, cols):
    """分类表结构修复（幂等）：
    1) 一级分类若缺「二级类型为空」的一级行，则补建，排序取现有最大一级排序后依次追加；
    2) 二级行排序按父分类内现值顺序重编号为 1..n，只写有变化的行。
    判级规则：二级类型为空 = 一级行；「二级类型==一级分类」（如配套设备）= 二级行。
    """
    rows = _fetch_rows(tid, cols)

    def _n(r):
        try:
            return int(float(r.get("排序") or 0))
        except (TypeError, ValueError):
            return 0

    # 1) 补缺失的一级行
    order = []
    for r in rows:
        cat = str(r.get("一级分类") or "").strip()
        if cat and cat not in order:
            order.append(cat)
    have_primary = {str(r.get("一级分类") or "").strip() for r in rows if not str(r.get("二级类型") or "").strip()}
    base = max([_n(r) for r in rows if not str(r.get("二级类型") or "").strip()] or [0])
    for cat in order:
        if cat in have_primary:
            continue
        base += 1
        _feishu_api("POST", f"/bitable/v1/apps/{_atk}/tables/{tid}/records",
                    {"fields": {"一级分类": cat, "二级类型": "", "英文名称": "", "排序": str(base), "启用": "是"}})

    # 2) 二级排序组内重编号
    rows = _fetch_rows(tid, cols)
    groups = {}
    for r in rows:
        cat = str(r.get("一级分类") or "").strip()
        sub = str(r.get("二级类型") or "").strip()
        if cat and sub:
            groups.setdefault(cat, []).append(r)
    for cat, subs in groups.items():
        subs.sort(key=_n)
        for i, r in enumerate(subs, 1):
            if _n(r) != i:
                _feishu_api("PUT", f"/bitable/v1/apps/{_atk}/tables/{tid}/records/{r.get('record_id')}",
                            {"fields": {"排序": str(i)}})


def load_all(force=False):
    """读三表，带 5 分钟 TTL 缓存。飞书不可用时返回兜底并标记 degraded。"""
    now = time.time()
    with _lock:
        if not force and _cache["data"] and now - _cache["at"] < _TTL:
            cached = _cache["data"]
            return cached, cached.get("_degraded", False)
    if not _injected:
        return dict(FALLBACK), True
    try:
        rows = ensure_and_seed()
    except Exception as e:
        print(f"[master-data] 飞书读取失败，降级兜底: {e}")
        with _lock:
            _cache["data"] = dict(FALLBACK)
            _cache["at"] = now
        return dict(FALLBACK), True
    data = {
        "categories": rows.get("categories") or [],
        "markets": rows.get("markets") or [],
        "dicts": rows.get("dicts") or [],
    }
    with _lock:
        _cache["data"] = data
        _cache["at"] = now
    return data, False


def invalidate():
    with _lock:
        _cache["at"] = 0.0


def refresh_market_runtime():
    """把已启用市场同步进 account_market 模块的运行时常量。

    让「负责市场」的校验、排序、标签全部以主数据为准——加新市场不用改代码。
    """
    try:
        from app import account_market
    except Exception:
        return
    data, _ = load_all()
    enabled = [m for m in data["markets"] if (m.get("启用") or "").strip() != "否"]
    codes = []
    labels = {}
    order_rank = []
    for m in enabled:
        code = (m.get("市场代码") or "").strip().upper()
        if code and code not in codes:
            codes.append(code)
            labels[code] = (m.get("市场名称") or code).strip()
            try:
                order_rank.append((int(float(m.get("排序") or 99)), code))
            except ValueError:
                order_rank.append((99, code))
    codes = [c for _, c in sorted(order_rank)]
    if codes:
        account_market.MARKET_ORDER = tuple(codes)
        account_market.MARKET_LABELS = labels
    return codes, labels


def _dedupe(rows, key_field, text_columns):
    """读出的行转字段列表（去 record_id），按 key 去重保序。"""
    seen = set()
    out = []
    for r in rows:
        item = {k: r.get(k, "") for k in text_columns}
        if r.get("record_id"):
            item["record_id"] = r.get("record_id")
        key = (item.get(key_field) or "").strip()
        if key_field == "一级分类":
            key = key + "|" + (item.get("二级类型") or "").strip()
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def snapshot():
    """对外统一快照：分类树 + 市场清单 + 字典分组（已启用优先展示）。"""
    data, degraded = load_all()
    categories = _dedupe(data.get("categories") or [], "一级分类",
                         ["一级分类", "二级类型", "英文名称", "排序", "启用"])
    markets = _dedupe(data.get("markets") or [], "市场代码",
                       ["市场代码", "市场名称", "语种", "币种", "状态", "排序", "启用"])
    dicts = _dedupe(data.get("dicts") or [], "值代码",
                    ["字典类型", "值代码", "值名称", "英文名称", "排序", "启用", "备注"])

    def _rank(item):
        try:
            return int(float(item.get("排序") or 99))
        except ValueError:
            return 99

    categories.sort(key=_rank)
    markets.sort(key=_rank)
    # 字典按类型分组再组内排序
    dict_groups = {}
    for item in sorted(dicts, key=_rank):
        group = (item.get("字典类型") or "").strip() or "未分组"
        dict_groups.setdefault(group, []).append(item)
    ordered_groups = []
    for group in ("币种", "计量单位", "信号判定", "表格字段"):
        if group in dict_groups:
            ordered_groups.append({"type": group, "items": dict_groups.pop(group)})
    dict_groups.pop("判型角色", None)  # 判型角色由判型配置页签管理，不在通用字典展示
    for group, items in dict_groups.items():
        ordered_groups.append({"type": group, "items": items})
    return {
        "categories": categories,
        "markets": markets,
        "dictGroups": ordered_groups,
        "degraded": degraded,
    }
