"""
RHC 业务表底座 —— 客户档案 / 邮件记录 / PI订单（复用订单表）/ 系统配置

数据源：飞书多维表格 RHC_产品数据库 base。
- 客户档案：复用现有「客户表」（tblssVBrZu8VyF2n），幂等补字段
  （分级/来源线索/客户状态/创建时间）；邮箱复用现有「邮箱」字段，
  地区复用现有「国家/地区」字段，备注复用现有「备注」字段。
- PI 订单：复用现有「订单表」（tbl5ftcUigUYS4Oi），幂等补字段
  （币种/PI状态/关联客户）。订单表当前状态为履约 9 节点语义，
  PI 阶段（草稿/已发送/已确认）用独立「PI状态」字段表达，
  已成交/已取消写入「当前状态」单选，兼容 dashboard 订单分布。
- 邮件记录：base 中不存在，幂等新建「邮件记录」表。
- 系统配置：base 中不存在，幂等新建「系统配置」表（key/value 两列）。

所有表名/table_id 优先按名称查找，找不到再用内置 table_id 常量兜底。
零新依赖：smtplib/imaplib/ssl 均标准库。
"""
import html as html_lib
import json
import os
import re
import time
import smtplib
import imaplib
import email
from email.header import decode_header, make_header
from email.utils import parseaddr

from app.mail_address import (
    associate_by_sender,
    customer_email_from_lead,
    inbox_recipient_field,
    index_contact_emails,
    index_sent_recipients,
    known_message_plan,
    matching_customer,
    merge_email_index,
    outbound_stored_recipient,
)
from app.inbox_ops import (
    DELETED_IDS_KEY,
    cleanup_candidates,
    mail_kind,
    remember_message_id,
    should_skip_sync,
)
from datetime import datetime, timezone, timedelta

from app.main import _feishu_api, _tv  # 复用统一飞书请求与字段归一化

CST = timezone(timedelta(hours=8))

# 现有表（盘点确认，按名查找优先；常量仅兜底）
CUSTOMERS_TABLE_NAME = "客户表"
ORDERS_TABLE_NAME = "订单表"
MAILS_TABLE_NAME = "邮件记录"
CONFIG_TABLE_NAME = "系统配置"
JUDGE_KEYWORDS_TABLE_NAME = "判型词表"
JUDGE_TERMS_TABLE_NAME = "搜索词表"
JUDGE_DOMAINS_TABLE_NAME = "域名名单"
JUDGE_ROLES_TABLE_NAME = "判型角色"
JUDGE_RULES_TABLE_NAME = "判型规则"

_tid_cache = {}

# 内存缓存（短 TTL，与线索表模式一致）
_cust_cache = {"data": None, "ts": 0.0}
_mail_cache = {"data": None, "ts": 0.0}
_pi_cache = {"data": None, "ts": 0.0}
_cache_ttl = 20

# 邮箱配置默认值（QQ 邮箱提示，值留空）
EMAIL_CONFIG_DEFAULTS = {
    "email_address": "",
    "smtp_host": "smtp.qq.com",
    "smtp_port": "465",
    "imap_host": "imap.qq.com",
    "imap_port": "993",
    "email_auth_code": "",
}
SENSITIVE_CONFIG_KEYS = {"email_auth_code"}
# 个人邮箱凭证在系统账号行。这四个键仍是全员共用的服务器参数。
MAIL_SERVER_KEYS = ("smtp_host", "smtp_port", "imap_host", "imap_port")
# 系统配置里的同名键只留作回滚备份，配置接口与收件同步都不再读写。
FROZEN_MAILBOX_KEYS = ("email_address", "email_auth_code")
# 跟进规则默认值。配置表缺键、空值、0、负数或非数字时回退到这里。
FOLLOWUP_CONFIG_DEFAULTS = {
    "followup_reply_hours": "24",
    "followup_nudge_days": "25",
    "followup_idle_days": "90",
    "followup_redormant_days": "15",
}


def _find_table_id(name, fallback_tid=None):
    """按表名查找 table_id（缓存）；找不到返回 fallback_tid。"""
    if name in _tid_cache:
        return _tid_cache[name]
    from app.main import FEISHU_ATK
    resp = _feishu_api("GET", f"/bitable/v1/apps/{FEISHU_ATK}/tables?page_size=100")
    tid = None
    for t in resp.get("data", {}).get("items", []):
        _tid_cache[t.get("name")] = t.get("table_id")
        if t.get("name") == name:
            tid = t.get("table_id")
    if not tid:
        tid = fallback_tid
        if tid:
            _tid_cache[name] = tid
    return tid


def _ensure_fields(tid, schema):
    """幂等补字段：schema = [{'field_name','type','property'?}, ...]。
    已存在字段跳过；单选缺选项则 PUT 补齐。内部吞异常不阻断读流程。"""
    from app.main import FEISHU_ATK
    try:
        resp = _feishu_api(
            "GET", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/fields?page_size=100")
        existing = {f.get("field_name", ""): f for f in resp.get("data", {}).get("items", [])}
        for fdef in schema:
            name = fdef["field_name"]
            cur = existing.get(name)
            if not cur:
                _feishu_api("POST",
                            f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/fields", fdef)
                print(f"[business] 表 {tid} 补字段「{name}」")
                continue
            if fdef.get("type") == 3 and fdef.get("property", {}).get("options"):
                want = {o["name"] for o in fdef["property"]["options"]}
                have = {o.get("name", "") for o in
                        (cur.get("property") or {}).get("options", [])}
                missing = want - have
                if missing:
                    merged = list((cur.get("property") or {}).get("options", [])) + \
                             [{"name": n} for n in sorted(missing)]
                    _feishu_api(
                        "PUT",
                        f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/fields/{cur.get('field_id')}",
                        {"field_name": name, "type": 3,
                         "property": {"options": merged}})
                    print(f"[business] 表 {tid} 单选「{name}」补选项：{sorted(missing)}")
    except Exception as e:
        print(f"[business] 字段补齐检查失败（忽略）: {e}")


def _create_table(name, fields):
    """新建飞书表，返回 table_id。"""
    # select 字段 options 为空时（运行时动态字典接管校验），建表仍带兜底选项，
    # 保证飞书表格侧手动编辑不因空选项卡死；运行期合法范围见 _judge_select_options。
    fields = [dict(f) for f in fields]
    for f in fields:
        prop = f.get("property") or {}
        opts = prop.get("options") or []
        name_ = str(f.get("field_name") or "")
        if (f.get("type") == 3 or prop) and not opts and name_ in _JUDGE_SELECT_FALLBACK:
            f["property"] = dict(prop, options=[{"name": v} for v in _JUDGE_SELECT_FALLBACK.get(name_, [])])
    from app.main import FEISHU_ATK
    _tid_cache.pop(name, None)
    resp = _feishu_api("POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables",
                       {"table": {"name": name, "default_view_name": "列表",
                                  "fields": fields}})
    tid = resp.get("data", {}).get("table_id")
    if not tid:
        raise RuntimeError(f"创建「{name}」表失败: {resp}")
    print(f"[business] 已创建飞书表「{name}」: {tid}")
    return tid


# ============================================================
# 表初始化（幂等）
# ============================================================

# 客户表：复用现有字段 + 幂等补 4 个新字段
CUSTOMER_FIELDS_SCHEMA = [
    {"field_name": "分级", "type": 3,
     "property": {"options": [{"name": n} for n in ("A", "B", "C", "未分级")]}},
    {"field_name": "来源线索", "type": 1},       # 线索 record_id
    {"field_name": "客户状态", "type": 3,
     "property": {"options": [{"name": n} for n in ("活跃", "沉睡")]}},
    {"field_name": "创建时间", "type": 1},
]
# 客户表字段映射（短 key -> 飞书字段名；复用现有字段）
CUSTOMER_FIELD_MAP = {
    "name": "客户名称",
    "grade": "分级",
    "region": "国家/地区",
    "source_lead": "来源线索",
    "email": "邮箱",
    "contact": "联系人",
    "cust_status": "客户状态",
    "follow_status": "跟进状态",
    "channel": "来源渠道",
    "products": "主营产品",
    "created_at": "创建时间",
    "note": "备注",
    "record_id": "record_id",
}

# 订单表（PI 复用）：幂等补 3 个字段
ORDER_PI_FIELDS_SCHEMA = [
    {"field_name": "币种", "type": 1},
    {"field_name": "PI状态", "type": 3,
     "property": {"options": [{"name": n} for n in
                              ("草稿", "已发送", "已确认", "已成交", "已取消")]}},
    {"field_name": "关联客户", "type": 1},       # 客户 record_id
    {"field_name": "PI确认内容", "type": 1},     # 确认后的完整 PI JSON
]
PI_FIELD_MAP = {
    "pi_no": "订单号",
    "customer_name": "客户名称",
    "region": "国家/地区",
    "amount": "订单金额（原币）",
    "currency": "币种",
    "status": "PI状态",
    "fulfill_status": "当前状态",
    "created_at": "下单日期",
    "products": "产品明细",
    "sales": "负责销售",
    "customer_id": "关联客户",
    "note": "备注",
    "confirmed": "PI确认内容",
    "record_id": "record_id",
}
PI_STATUS_OPTIONS = ("草稿", "已发送", "已确认", "已成交", "已取消")

# 邮件记录表（新建）
MAIL_FIELDS = [
    {"field_name": "方向", "type": 3,
     "property": {"options": [{"name": "发件"}, {"name": "收件"}]}},
    {"field_name": "发件人邮箱", "type": 1},
    {"field_name": "收件人邮箱", "type": 1},
    {"field_name": "关联线索", "type": 1},
    {"field_name": "关联客户", "type": 1},
    {"field_name": "主题", "type": 1},
    {"field_name": "正文摘要", "type": 1},
    {"field_name": "正文全文", "type": 1},  # 多行文本
    {"field_name": "时间", "type": 1},
    {"field_name": "状态", "type": 3,
     "property": {"options": [{"name": n} for n in
                              ("发送成功", "发送失败", "已收件", "已回复")]}},
    {"field_name": "消息ID", "type": 1},
]
MAIL_FIELD_MAP = {
    "direction": "方向",
    "from": "发件人邮箱",
    "to": "收件人邮箱",
    "lead_id": "关联线索",
    "customer_id": "关联客户",
    "subject": "主题",
    "summary": "正文摘要",
    "body": "正文全文",
    "time": "时间",
    "status": "状态",
    "message_id": "消息ID",
    "record_id": "record_id",
}

# 系统配置表（新建，key/value 两列；主字段为 key）
CONFIG_FIELDS = [
    {"field_name": "配置键", "type": 1},
    {"field_name": "配置值", "type": 1},
]


def customers_table_id():
    tid = _find_table_id(CUSTOMERS_TABLE_NAME, "tblssVBrZu8VyF2n")
    _ensure_fields(tid, CUSTOMER_FIELDS_SCHEMA)
    return tid


def orders_table_id():
    tid = _find_table_id(ORDERS_TABLE_NAME, "tbl5ftcUigUYS4Oi")
    _ensure_fields(tid, ORDER_PI_FIELDS_SCHEMA)
    return tid


def mails_table_id(create_if_missing=True):
    tid = _find_table_id(MAILS_TABLE_NAME)
    if not tid and create_if_missing:
        tid = _create_table(MAILS_TABLE_NAME, MAIL_FIELDS)
    if tid:
        # 只补「正文全文」，已有字段不改、不删
        _ensure_fields(tid, [{"field_name": "正文全文", "type": 1}])
    return tid


def config_table_id(create_if_missing=True):
    tid = _find_table_id(CONFIG_TABLE_NAME)
    if not tid and create_if_missing:
        tid = _create_table(CONFIG_TABLE_NAME, CONFIG_FIELDS)
    return tid


# ============================================================
# 通用读取
# ============================================================

# 飞书日期字段（type=5）的值为 epoch 毫秒，需要可读化
_DATE_FIELDS = {"created_at"}


def _fmt_date(v):
    """飞书日期值（epoch 毫秒）-> 'YYYY-MM-DD'；字符串原样返回。"""
    if isinstance(v, (int, float)):
        try:
            return datetime.fromtimestamp(v / 1000, CST).strftime("%Y-%m-%d")
        except Exception:
            return str(v)
    return _tv(v)


def _to_epoch_ms(s):
    """'YYYY-MM-DD' 或 'YYYY-MM-DD HH:MM:SS' -> 飞书日期字段所需的 epoch 毫秒。
    已是数字则原样返回。"""
    if isinstance(s, (int, float)):
        return int(s)
    s = (s or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=CST)
            return int(dt.timestamp() * 1000)
        except ValueError:
            continue
    return None


def _norm(rec, field_map):
    fl = rec.get("fields", {})
    out = {"record_id": rec.get("record_id", "")}
    for short, full in field_map.items():
        if short == "record_id":
            continue
        if short in _DATE_FIELDS:
            out[short] = _fmt_date(fl.get(full))
        else:
            out[short] = _tv(fl.get(full))
    return out


def _fetch_all(tid, field_map, cache, force_refresh=False):
    now = time.time()
    if not force_refresh and cache["data"] is not None and now - cache["ts"] < _cache_ttl:
        return list(cache["data"])
    from app.main import FEISHU_ATK
    items, pt = [], None
    while True:
        path = f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records?page_size=100"
        if pt:
            path += f"&page_token={pt}"
        resp = _feishu_api("GET", path)
        d = resp.get("data", {})
        items.extend(_norm(it, field_map) for it in d.get("items", []))
        if not d.get("has_more"):
            break
        pt = d.get("page_token")
    cache["data"] = items
    cache["ts"] = now
    return list(items)


def _invalidate(*caches):
    for c in caches:
        c["data"] = None
        c["ts"] = 0.0


# ============================================================
# 客户档案
# ============================================================

def fetch_customers(force_refresh=False):
    return _fetch_all(customers_table_id(), CUSTOMER_FIELD_MAP,
                      _cust_cache, force_refresh)


def _fetch_all_readonly(tid, field_map, cache):
    """只读拉取：tid 为 None（表未创建）时返回 []，不触发建表。"""
    if not tid:
        return []
    return _fetch_all(tid, field_map, cache, force_refresh=True)


def create_customer(fields: dict):
    """创建客户档案。fields 用飞书字段名。返回归一化记录。"""
    from app.main import FEISHU_ATK
    tid = customers_table_id()
    resp = _feishu_api(
        "POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records",
        {"fields": fields})
    rec = resp.get("data", {}).get("record", {})
    _invalidate(_cust_cache)
    return _norm(rec, CUSTOMER_FIELD_MAP) if rec else dict(fields)


def update_customer(record_id: str, fields: dict):
    from app.main import FEISHU_ATK
    tid = customers_table_id()
    _feishu_api("PUT",
                f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}",
                {"fields": fields})
    _invalidate(_cust_cache)


def find_customer_by_email(email_addr: str):
    return matching_customer(email_addr, fetch_customers(), email_field="email")


def ensure_customer_from_lead(lead: dict):
    """线索转客户联动：按「公司机构」建客户档案。
    拆开后只要有一个邮箱已在客户表，就不新建。新建时写入同一段多值邮箱。
    返回 (customer_record, created: bool)。"""
    email_addr = customer_email_from_lead(lead)
    if email_addr:
        exist = find_customer_by_email(email_addr)
        if exist:
            return exist, False
    now_str = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
    fields = {
        "客户名称": (lead.get("公司机构") or lead.get("标题") or "未命名客户").strip(),
        "国家/地区": lead.get("地区", ""),
        "联系人": "",
        "邮箱": email_addr,
        "来源渠道": "其他",
        "主营产品": "",
        "备注": (lead.get("摘要") or "")[:500],
        # 幂等补充字段
        "分级": "未分级",
        "来源线索": lead.get("record_id", ""),
        "客户状态": "活跃",
        "创建时间": now_str,
    }
    rec = create_customer(fields)
    return rec, True


# ============================================================
# PI 订单（复用订单表）
# ============================================================

def _parse_pi_confirmed(raw):
    if isinstance(raw, dict):
        return raw
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def fetch_pi(force_refresh=False):
    items = _fetch_all(orders_table_id(), PI_FIELD_MAP, _pi_cache, force_refresh)
    for item in items:
        item["confirmed"] = _parse_pi_confirmed(item.get("confirmed"))
    return items


def create_pi(fields: dict):
    from app.main import FEISHU_ATK
    tid = orders_table_id()
    # 「下单日期」为飞书日期字段（type=5），需 epoch 毫秒
    if fields.get("下单日期"):
        ms = _to_epoch_ms(fields["下单日期"])
        if ms:
            fields["下单日期"] = ms
    resp = _feishu_api(
        "POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records",
        {"fields": fields})
    rec = resp.get("data", {}).get("record", {})
    _invalidate(_pi_cache)
    item = _norm(rec, PI_FIELD_MAP) if rec else dict(fields)
    item["confirmed"] = _parse_pi_confirmed(item.get("confirmed") or fields.get("PI确认内容"))
    return item


def update_pi(record_id: str, fields: dict):
    from app.main import FEISHU_ATK
    tid = orders_table_id()
    _feishu_api("PUT",
                f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}",
                {"fields": fields})
    _invalidate(_pi_cache)


def delete_pi(record_id: str) -> None:
    """删除一条 PI 订单记录。记录不存在抛 ValueError。"""
    from app.main import FEISHU_ATK
    record_id = (record_id or "").strip()
    if not record_id:
        raise ValueError("记录不存在")
    tid = orders_table_id()
    path = f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}"
    try:
        resp = _feishu_api("DELETE", path)
    except RuntimeError as e:
        text = str(e)
        if "HTTP 404" in text or "1254043" in text:
            raise ValueError("记录不存在")
        raise
    code = resp.get("code")
    if code not in (0, None):
        msg = str(resp.get("msg") or "")
        if code == 1254043 or "not found" in msg.lower() or "不存在" in msg:
            raise ValueError("记录不存在")
        raise RuntimeError(f"删除 PI 失败: {code} {msg}")
    _invalidate(_pi_cache)


# ============================================================
# 邮件记录
# ============================================================

def fetch_mails(force_refresh=False, lead_id=None, create_if_missing=False):
    """读取邮件记录。create_if_missing=False（默认）时表不存在不自动建表，
    返回 []；发信/同步等写路径显式传 True 才建表。"""
    items = _fetch_all_readonly(
        mails_table_id(create_if_missing=create_if_missing),
        MAIL_FIELD_MAP, _mail_cache) if not create_if_missing else \
        _fetch_all(mails_table_id(create_if_missing=True),
                   MAIL_FIELD_MAP, _mail_cache, force_refresh)
    if lead_id:
        items = [m for m in items if m.get("lead_id") == lead_id]
    return items


def create_mail(fields: dict):
    from app.main import FEISHU_ATK
    tid = mails_table_id()
    resp = _feishu_api(
        "POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records",
        {"fields": fields})
    rec = resp.get("data", {}).get("record", {})
    _invalidate(_mail_cache)
    return _norm(rec, MAIL_FIELD_MAP) if rec else dict(fields)


def update_mail_recipient(record_id: str, recipients: str) -> None:
    """只改一封已有邮件的收件人邮箱。不改方向、主题、正文、状态和关联。"""
    from app.main import FEISHU_ATK
    record_id = (record_id or "").strip()
    if not record_id:
        return
    tid = mails_table_id(create_if_missing=False)
    if not tid:
        return
    _feishu_api(
        "PUT",
        f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}",
        {"fields": {"收件人邮箱": recipients}})
    _invalidate(_mail_cache)


def update_mail(record_id: str, fields: dict) -> None:
    """按飞书字段名更新一封邮件。不改未传入的字段。"""
    from app.main import FEISHU_ATK
    record_id = (record_id or "").strip()
    if not record_id or not fields:
        return
    tid = mails_table_id(create_if_missing=False)
    if not tid:
        return
    _feishu_api(
        "PUT",
        f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}",
        {"fields": fields})
    _invalidate(_mail_cache)


def delete_mail(record_id: str) -> None:
    """删除一条邮件记录。记录不存在抛 ValueError。"""
    from app.main import FEISHU_ATK
    record_id = (record_id or "").strip()
    if not record_id:
        raise ValueError("记录不存在")
    tid = mails_table_id(create_if_missing=False)
    if not tid:
        raise ValueError("记录不存在")
    path = f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}"
    try:
        resp = _feishu_api("DELETE", path)
    except RuntimeError as e:
        text = str(e)
        if "HTTP 404" in text or "1254043" in text:
            raise ValueError("记录不存在")
        raise
    code = resp.get("code")
    if code not in (0, None):
        msg = str(resp.get("msg") or "")
        if code == 1254043 or "not found" in msg.lower() or "不存在" in msg:
            raise ValueError("记录不存在")
        raise RuntimeError(f"删除邮件失败: {code} {msg}")
    _invalidate(_mail_cache)


def _is_unrelated_mail(mail: dict) -> bool:
    """无关邮件：未关联线索、未关联客户，且发件人不是 @rhcmed.com。"""
    return mail_kind(mail) == "unrelated"


_DELETED_IDS_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "inbox_deleted_message_ids.json")


def _read_deleted_ids_file() -> list:
    try:
        with open(_DELETED_IDS_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    if isinstance(data, list):
        return [str(item).strip() for item in data if str(item).strip()]
    return []


def _write_deleted_ids_file(ids: list) -> None:
    folder = os.path.dirname(_DELETED_IDS_FILE)
    os.makedirs(folder, exist_ok=True)
    tmp = _DELETED_IDS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(ids, fh, ensure_ascii=False)
    os.replace(tmp, _DELETED_IDS_FILE)


def load_deleted_message_ids() -> list:
    """已删除无关邮件的消息编号。配置表和本地文件合并，重启后仍有效。"""
    found = []
    try:
        rows = _config_rows(force_refresh=True)
        raw = str((rows.get(DELETED_IDS_KEY) or {}).get("value") or "").strip()
        if raw:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                found.extend(str(item).strip() for item in parsed if str(item).strip())
    except Exception as e:
        print(f"[business] 读取已删除消息编号失败: {e}")
    found.extend(_read_deleted_ids_file())
    merged = []
    for item in found:
        merged = remember_message_id(merged, item)
    return merged


def remember_deleted_message_id(message_id: str) -> None:
    mid = str(message_id or "").strip()
    if not mid:
        return
    ids = remember_message_id(load_deleted_message_ids(), mid)
    try:
        _write_deleted_ids_file(ids)
    except Exception as e:
        print(f"[business] 本地保存已删除消息编号失败: {e}")
    try:
        set_config_kv(DELETED_IDS_KEY, json.dumps(ids, ensure_ascii=False))
    except Exception as e:
        print(f"[business] 配置表保存已删除消息编号失败: {e}")


def delete_unrelated_mail(mail: dict) -> None:
    """只删系统里的无关邮件记录，并记下消息编号。不删邮箱服务器原信。"""
    if not _is_unrelated_mail(mail):
        raise ValueError("只能删除无关邮件")
    rid = str((mail or {}).get("record_id") or "").strip()
    if not rid:
        raise ValueError("记录不存在")
    remember_deleted_message_id(mail.get("message_id") or "")
    delete_mail(rid)


def clear_unrelated_mails() -> int:
    """按表内字段删除无关邮件，返回删除封数。不使用调用方传入的名单。"""
    mails = fetch_mails(force_refresh=True, create_if_missing=True)
    deleted = 0
    for mail in mails:
        if not _is_unrelated_mail(mail):
            continue
        rid = (mail.get("record_id") or "").strip()
        if not rid:
            continue
        delete_unrelated_mail(mail)
        deleted += 1
    return deleted


def cleanup_expired_unrelated_mails(now=None, mails=None) -> int:
    """无关邮件满 15 天删除。客户邮件和内部邮件保留。"""
    if mails is None:
        mails = fetch_mails(force_refresh=True, create_if_missing=True)
    deleted = 0
    for mail in cleanup_candidates(mails, now):
        rid = (mail.get("record_id") or "").strip()
        if not rid:
            continue
        delete_unrelated_mail(mail)
        deleted += 1
    return deleted


# ============================================================
# 系统配置（key/value）
# ============================================================

def _config_rows(force_refresh=False, create_if_missing=False):
    now = time.time()
    if not force_refresh and _cfg_cache["data"] is not None \
            and now - _cfg_cache["ts"] < 30:
        return dict(_cfg_cache["data"])
    tid = config_table_id(create_if_missing=create_if_missing)
    if not tid:
        # 配置表尚未创建：读路径返回空（不触发建表）
        _cfg_cache["data"] = {}
        _cfg_cache["ts"] = now
        return {}
    from app.main import FEISHU_ATK
    rows, pt = {}, None
    while True:
        path = f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records?page_size=100"
        if pt:
            path += f"&page_token={pt}"
        resp = _feishu_api("GET", path)
        d = resp.get("data", {})
        for it in d.get("items", []):
            fl = it.get("fields", {})
            k = _tv(fl.get("配置键"))
            if k:
                rows[k] = {"value": _tv(fl.get("配置值")),
                           "record_id": it.get("record_id", "")}
        if not d.get("has_more"):
            break
        pt = d.get("page_token")
    _cfg_cache["data"] = dict(rows)
    _cfg_cache["ts"] = now
    return dict(rows)


_cfg_cache = {"data": None, "ts": 0.0}


def get_config(include_sensitive: bool):
    """返回配置 dict。默认值与已存值合并；非 admin 不返回敏感项（授权码）。"""
    try:
        rows = _config_rows()
    except Exception as e:
        print(f"[business] 配置表读取失败，仅返回默认值: {e}")
        rows = {}
    out = dict(EMAIL_CONFIG_DEFAULTS)
    for k, v in rows.items():
        out[k] = v["value"]
    # 全局邮箱地址/授权码留在表里作回滚备份，配置接口不再下发。
    for frozen in FROZEN_MAILBOX_KEYS:
        out.pop(frozen, None)
    if not include_sensitive:
        for k in SENSITIVE_CONFIG_KEYS:
            if out.get(k):
                out[k] = "********"  # 已配置但不明文回传
    out["_configured_keys"] = sorted(
        k for k, v in rows.items()
        if v.get("value") and k not in FROZEN_MAILBOX_KEYS)
    return out


def set_config_kv(key: str, value: str):
    """upsert 一个配置项（按配置键查重）。写路径，表不存在则创建。"""
    from app.main import FEISHU_ATK
    rows = _config_rows(force_refresh=True, create_if_missing=True)
    tid = config_table_id(create_if_missing=True)
    if key in rows and rows[key].get("record_id"):
        _feishu_api("PUT",
                    f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{rows[key]['record_id']}",
                    {"fields": {"配置值": value}})
    else:
        _feishu_api("POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records",
                    {"fields": {"配置键": key, "配置值": value}})
    _cfg_cache["data"] = None
    _cfg_cache["ts"] = 0.0


def _positive_config_number(raw, default: int) -> int:
    """正数才采用。0、负数、空值、非数字都回退默认。"""
    text = str(raw or "").strip()
    if not text:
        return default
    try:
        number = float(text)
    except (TypeError, ValueError):
        return default
    if number <= 0:
        return default
    return int(number)


def coerce_followup_value(key: str, raw) -> tuple:
    """返回 (要写入的字符串, 是否回退了默认值)。"""
    default = int(FOLLOWUP_CONFIG_DEFAULTS[key])
    number = _positive_config_number(raw, default)
    return str(number), number == default and str(raw or "").strip() != str(default)


def get_followup_settings() -> dict:
    """四个跟进阈值。每次现读配置表，保存后下一次判定即用新值。"""
    try:
        rows = _config_rows()
    except Exception as e:
        print(f"[business] 跟进规则读取失败，使用默认值: {e}")
        rows = {}
    out = {}
    for key, default_text in FOLLOWUP_CONFIG_DEFAULTS.items():
        stored = ""
        if key in rows:
            stored = rows[key].get("value") or ""
        out[key] = _positive_config_number(stored, int(default_text))
    return out


def ensure_followup_config_keys():
    """缺键时写入初始值。已有值不覆盖。"""
    rows = _config_rows(force_refresh=True, create_if_missing=True)
    for key, value in FOLLOWUP_CONFIG_DEFAULTS.items():
        current = rows.get(key) or {}
        if str(current.get("value") or "").strip():
            continue
        set_config_kv(key, value)


# 运行开关。键名与环境变量相同。配置表有非空值时优先于环境变量。
SWITCH_CONFIG_KEYS = ("ENABLE_AUTO_ENRICH", "ENABLE_SCHEDULED_SEARCH")
_SWITCH_ON = ("1", "true", "yes", "on")


def _flag_on(raw) -> bool:
    return str(raw or "").strip().lower() in _SWITCH_ON


def switch_state(key: str) -> dict:
    """返回 {enabled, source}。source 为 config 或 env。读表失败时退回环境变量。"""
    import os
    rows = {}
    try:
        rows = _config_rows()
    except Exception as e:
        print(f"[business] 运行开关读取失败，改用环境变量: {e}")
    stored = ""
    if key in rows:
        stored = str((rows.get(key) or {}).get("value") or "").strip()
    if stored:
        return {"enabled": _flag_on(stored), "source": "config", "value": stored}
    env_val = os.environ.get(key, "")
    return {"enabled": _flag_on(env_val), "source": "env", "value": str(env_val or "").strip()}


def switch_enabled(key: str) -> bool:
    return bool(switch_state(key).get("enabled"))


# 邮件内容生成规则。四段 JSON 存在系统配置。缺键或空值时用页面默认文案，不主动写入。
MAIL_RULES_KEY = "email_writing_rules"
MAIL_RULE_DEFAULTS = {
    "inquiry": "开头保留称呼和简短寒暄；先根据客户沟通内容列出每一问；每一问单独成段，先写转写后的问题，换行后再写解答；同一封信里同一种开头最多出现一次；有依据才写入，没有依据的解答留空；中文资料先译成英文；结尾保留下一步和落款 Sales Team, RHC Medical；不要写 attached，也不要写附件已附上",
    "development": "全文约120词；价值前置，不用冗长自我介绍；针对客户业务定制、避免群发感；只给一个明确行动号召；首封不带附件",
    "followup": "按报价后3天/7天/14天节奏；每次跟进带来新价值（新案例、新认证、库存或促销信息）；不催促施压；顺带回应客户此前未答问题",
    "quotation": "注明PI编号、总金额与报价有效期；重申贸易条款（FOB/CIF等）与付款方式；明确下一步（回签PI/支付定金）；说明PI附件内容",
}


def get_mail_rules() -> dict:
    """返回 {rules, stored}。stored 为假表示配置表还没有这份 JSON。"""
    import json
    rules = dict(MAIL_RULE_DEFAULTS)
    stored_text = ""
    try:
        rows = _config_rows()
        if MAIL_RULES_KEY in rows:
            stored_text = str((rows.get(MAIL_RULES_KEY) or {}).get("value") or "").strip()
    except Exception as e:
        print(f"[business] 邮件内容生成规则读取失败，使用默认文案: {e}")
        return {"rules": rules, "stored": False}
    if not stored_text:
        return {"rules": rules, "stored": False}
    try:
        data = json.loads(stored_text)
    except Exception:
        return {"rules": rules, "stored": False}
    if not isinstance(data, dict):
        return {"rules": rules, "stored": False}
    for key in MAIL_RULE_DEFAULTS:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            rules[key] = value.strip()
    return {"rules": rules, "stored": True}


def save_mail_rules(rules: dict) -> dict:
    """写入四段规则。空段回退默认文案。返回实际写入的四段。"""
    import json
    out = {}
    for key, default in MAIL_RULE_DEFAULTS.items():
        value = ""
        if isinstance(rules, dict):
            value = str(rules.get(key) or "").strip()
        out[key] = value or default
    set_config_kv(MAIL_RULES_KEY, json.dumps(out, ensure_ascii=False))
    return out


def get_email_settings():
    """发信 SMTP 回退仍读系统配置里的全局邮箱（/api/mails/send）。
    收件同步不再走这里，改读当前登录人的账号行。
    未配置邮箱地址或授权码时返回 None。"""
    try:
        rows = _config_rows()
    except Exception:
        return None
    cfg = dict(EMAIL_CONFIG_DEFAULTS)
    for k, v in rows.items():
        cfg[k] = v["value"]
    if not cfg.get("email_address") or not cfg.get("email_auth_code"):
        return None
    return cfg


def get_mail_server_settings():
    """SMTP/IMAP 主机与端口。仍读系统配置，空值回退 QQ 邮箱默认。"""
    try:
        rows = _config_rows()
    except Exception:
        rows = {}
    cfg = {key: EMAIL_CONFIG_DEFAULTS[key] for key in MAIL_SERVER_KEYS}
    for key in MAIL_SERVER_KEYS:
        row = rows.get(key) if isinstance(rows, dict) else None
        value = (row or {}).get("value") if isinstance(row, dict) else ""
        if str(value or "").strip():
            cfg[key] = str(value).strip()
    return cfg


# ============================================================
# 真实发信（smtplib SSL，零新依赖）
# ============================================================

class EmailNotConfigured(Exception):
    pass


def send_email(to_addr: str, subject: str, body: str, lead_id: str = "",
               customer_id: str = "", cc: str = ""):
    """发信并落「邮件记录」。
    有 RESEND_API_KEY 时优先走 main._resend_send_mail，失败直接抛错，不回退 SMTP。
    无 key 时走飞书系统配置里的 SMTP；地址或授权码缺失抛 EmailNotConfigured。
    cc 为已拆好的英文逗号分隔地址；空串时不写 Cc。邮件记录记下全部收件地址，不记抄送。"""
    resend_key = (os.environ.get("RESEND_API_KEY", "") or "").strip()
    cfg = None
    if not resend_key:
        cfg = get_email_settings()
        if not cfg:
            raise EmailNotConfigured("邮箱未配置，请管理员在配置中心填写授权码")
    frm = cfg["email_address"] if cfg else ""
    now_str = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
    cc_list = [a.strip() for a in str(cc or "").replace("，", ",").split(",") if a.strip()]
    cc_arg = ", ".join(cc_list)
    message_id = ""
    record_subject = subject or ""
    status = "发送成功"
    err = None
    if resend_key:
        try:
            from app.main import _resend_send_mail
            frm = _resend_send_mail(to_addr, subject, body, cc_arg, resend_key)
        except Exception as e:
            status = "发送失败"
            err = e
    else:
        msg = email.message_from_string(body) if body.startswith(("From:", "MIME")) else None
        if msg is None:
            from email.mime.text import MIMEText
            from email.utils import formataddr
            msg = MIMEText(body, "plain", "utf-8")
            msg["From"] = formataddr(("RHC Sales", frm))
            msg["To"] = to_addr
            msg["Subject"] = subject
        else:
            if not msg.get("From"):
                msg["From"] = frm
            if not msg.get("To"):
                msg["To"] = to_addr
            if not msg.get("Subject"):
                msg["Subject"] = subject
        if cc_list and not msg.get("Cc"):
            msg["Cc"] = ", ".join(cc_list)
        message_id = msg.get("Message-ID", "")
        if not record_subject:
            record_subject = msg.get("Subject") or ""
        to_list = [a.strip() for a in str(to_addr or "").replace("，", ",").split(",") if a.strip()]
        envelope = to_list + [a for a in cc_list if a.lower() not in {x.lower() for x in to_list}]
        try:
            port = int(cfg.get("smtp_port") or 465)
            if port == 465:
                with smtplib.SMTP_SSL(cfg["smtp_host"], port, timeout=30) as s:
                    s.login(frm, cfg["email_auth_code"])
                    s.sendmail(frm, envelope, msg.as_string())
            else:
                with smtplib.SMTP(cfg["smtp_host"], port, timeout=30) as s:
                    s.starttls()
                    s.login(frm, cfg["email_auth_code"])
                    s.sendmail(frm, envelope, msg.as_string())
        except Exception as e:
            status = "发送失败"
            err = e
    fields = {
        "方向": "发件",
        "发件人邮箱": frm,
        "收件人邮箱": outbound_stored_recipient(to_addr, cc_arg),
        "关联线索": lead_id or "",
        "关联客户": customer_id or "",
        "主题": record_subject,
        "正文摘要": (body or "")[:200],
        "时间": now_str,
        "状态": status,
        "消息ID": message_id,
    }
    try:
        rec = create_mail(fields)
    except Exception as e2:
        print(f"[business] 发信记录落库失败: {e2}")
        rec = fields
    if err:
        if resend_key:
            raise RuntimeError(f"Resend 发信失败：{err}")
        raise RuntimeError(f"邮件发送失败：{err}")
    return rec


# ============================================================
# 收件同步（imaplib，拉最近 30 天，按邮箱匹配线索/客户，消息ID 去重）
# ============================================================

def _decode_mime(s):
    if not s:
        return ""
    try:
        return str(make_header(decode_header(s)))
    except Exception:
        return str(s)


_MAIL_SCRIPT_RE = re.compile(r"(?is)<(script|style)\b[^>]*>.*?</\1>")
_MAIL_BREAK_RE = re.compile(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>|</h[1-6]>")
_MAIL_TAG_RE = re.compile(r"(?s)<[^>]+>")


def _html_to_text(raw: str) -> str:
    """HTML 或混有标签的正文转纯文本：去掉 script/style、全部标签，解码实体，压缩空白，保留换行。"""
    if not raw:
        return ""
    text = _MAIL_SCRIPT_RE.sub(" ", raw)
    text = _MAIL_BREAK_RE.sub("\n", text)
    text = _MAIL_TAG_RE.sub(" ", text)
    text = html_lib.unescape(text).replace("\xa0", " ").replace("\x00", "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _part_text(part) -> str:
    try:
        payload = part.get_payload(decode=True)
        if payload is None:
            return ""
        charset = part.get_content_charset() or "utf-8"
        return payload.decode(charset, errors="ignore")
    except Exception:
        return ""


def _message_plain_text(msg) -> str:
    """取 text/plain，没有可用纯文本时再用 text/html。结果一律过 _html_to_text。"""
    plain, html_part = "", ""
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype == "text/plain" and not plain:
                plain = _part_text(part)
            elif ctype == "text/html" and not html_part:
                html_part = _part_text(part)
    else:
        raw = _part_text(msg)
        if (msg.get_content_type() or "") == "text/html":
            html_part = raw
        else:
            plain = raw
    cleaned = _html_to_text(plain)
    if cleaned:
        return cleaned
    return _html_to_text(html_part)


def _imap_fetch_payload(msg_data):
    if not msg_data:
        return b""
    for item in msg_data:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            return bytes(item[1])
    return b""


def _imap_message_id(conn, num) -> str:
    """只拉 Message-ID 头，已有邮件不必下载全文。"""
    try:
        typ, msg_data = conn.fetch(num, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
    except Exception:
        return ""
    if typ != "OK":
        return ""
    raw = _imap_fetch_payload(msg_data)
    if not raw:
        return ""
    try:
        msg = email.message_from_bytes(raw)
    except Exception:
        return ""
    return (msg.get("Message-ID") or "").strip()


def sync_inbox(email_address: str = "", email_auth_code: str = ""):
    """IMAP 拉取最近 30 天收件箱邮件，落「邮件记录」。
    凭证来自当前登录人的账号行；服务器参数仍用全局配置。
    收件人邮箱写入 To 和 Cc 的全部地址，并带上本次 INBOX 的绑定邮箱。
    按发件人邮箱匹配线索「联系邮箱」/客户「邮箱」自动关联；消息ID 已存在则跳过，
    只在收件人邮箱里缺绑定邮箱时补这一个字段。
    返回 {"synced": n, "skipped": n}。未绑定抛 EmailNotConfigured。
    已存在的消息编号跳过，不在同步过程中重新关联。已删除的无关邮件编号也跳过。"""
    address = (email_address or "").strip()
    auth_code = (email_auth_code or "").strip()
    if not address or not auth_code:
        raise EmailNotConfigured("请先在配置中心绑定邮箱")
    server = get_mail_server_settings()
    # 同步前确保邮件记录表存在（写路径，允许建表）；读取已有消息ID 集合（去重）
    existing = {}
    mail_rows = []
    deleted_ids = set()
    try:
        deleted_ids = set(load_deleted_message_ids())
    except Exception as e:
        print(f"[business] 读取已删除消息编号失败（继续同步）: {e}")
    try:
        mails_table_id(create_if_missing=True)
        mail_rows = fetch_mails(force_refresh=True, create_if_missing=True)
    except Exception as e:
        print(f"[business] 读取已有邮件记录失败（继续同步）: {e}")
        mail_rows = []
    try:
        deleted_n = cleanup_expired_unrelated_mails(mails=mail_rows)
        if deleted_n:
            mail_rows = fetch_mails(force_refresh=True, create_if_missing=True)
    except Exception as e:
        print(f"[business] 同步前清理无关邮件失败: {e}")
    for m in mail_rows:
        mid_key = str(m.get("message_id") or "").strip()
        if mid_key and mid_key not in existing:
            existing[mid_key] = m

    # 线索/客户邮箱索引。多值按分号拆开，任一地址都能对上发件人。
    lead_by_email, cust_by_email = {}, {}
    try:
        from app.main import _fetch_leads
        lead_by_email = index_contact_emails(_fetch_leads(), "联系邮箱")
    except Exception as e:
        print(f"[business] 线索索引失败: {e}")
    try:
        cust_by_email = index_contact_emails(
            fetch_customers(force_refresh=False), "email")
    except Exception as e:
        print(f"[business] 客户索引失败: {e}")
    try:
        sent_rows = [
            m for m in mail_rows
            if (m.get("direction") or "").strip() == "发件"
        ]
        sent_lead, sent_cust = index_sent_recipients(
            sent_rows, "to", "lead_id", "customer_id")
        lead_by_email = merge_email_index(lead_by_email, sent_lead)
        cust_by_email = merge_email_index(cust_by_email, sent_cust)
    except Exception as e:
        print(f"[business] 发信记录索引失败: {e}")
    try:
        from app.main import _fetch_emails
        outreach_lead, _outreach_cust = index_sent_recipients(
            _fetch_emails(), "recipient_email", "lead_record_id")
        lead_by_email = merge_email_index(lead_by_email, outreach_lead)
    except Exception as e:
        print(f"[business] 开发信记录索引失败: {e}")

    synced = skipped = 0
    port = int(server.get("imap_port") or 993)
    conn = imaplib.IMAP4_SSL(server["imap_host"], port)
    try:
        conn.login(address, auth_code)
        conn.select("INBOX", readonly=True)
        since = (datetime.now(CST) - timedelta(days=30)).strftime("%d-%b-%Y")
        typ, data = conn.search(None, f'(SINCE {since})')
        if typ != "OK":
            return {"synced": 0, "skipped": 0}
        ids = data[0].split()
        for num in ids:
            mid = _imap_message_id(conn, num)
            if should_skip_sync(mid, existing, deleted_ids):
                skipped += 1
                prior = existing.get(mid)
                if prior:
                    plan = known_message_plan(prior, address)
                    patch = plan["update"]
                    if patch and prior.get("record_id"):
                        try:
                            update_mail_recipient(prior["record_id"], patch["收件人邮箱"])
                            prior["to"] = patch["收件人邮箱"]
                        except Exception as e:
                            print(f"[business] 补写收件人邮箱失败: {e}")
                continue
            typ, msg_data = conn.fetch(num, "(RFC822)")
            if typ != "OK" or not msg_data or not msg_data[0]:
                continue
            try:
                msg = email.message_from_bytes(msg_data[0][1])
            except Exception:
                continue
            mid = (msg.get("Message-ID") or "").strip() or mid
            if should_skip_sync(mid, existing, deleted_ids):
                skipped += 1
                continue
            frm_addr = parseaddr(msg.get("From", ""))[1].strip().lower()
            to_addr = inbox_recipient_field(
                msg.get_all("To"), msg.get_all("Cc"), address)
            subject = _decode_mime(msg.get("Subject", ""))
            body_text = _message_plain_text(msg)
            date_hdr = msg.get("Date", "")
            try:
                dt = email.utils.parsedate_to_datetime(date_hdr)
                time_str = dt.astimezone(CST).strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                time_str = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
            lead_id, customer_id = associate_by_sender(
                frm_addr, lead_by_email, cust_by_email)
            # 回信判定：主题含 Re: 且能关联到线索/客户
            is_reply = subject.lower().startswith("re:") and (lead_id or customer_id)
            fields = {
                "方向": "收件",
                "发件人邮箱": frm_addr,
                "收件人邮箱": to_addr,
                "关联线索": lead_id,
                "关联客户": customer_id,
                "主题": subject[:200],
                "正文摘要": body_text[:200],
                "正文全文": body_text,
                "时间": time_str,
                "状态": "已回复" if is_reply else "已收件",
                "消息ID": mid,
            }
            try:
                created = create_mail(fields)
                if mid:
                    stored = created if isinstance(created, dict) else {}
                    existing[mid] = {
                        "record_id": stored.get("record_id") or "",
                        "to": stored.get("to") or to_addr,
                        "direction": "收件",
                        "status": fields["状态"],
                    }
                synced += 1
                if lead_id:
                    try:
                        from app.main import apply_lead_reply
                        apply_lead_reply(lead_id)
                    except Exception as e:
                        print(f"[inbox] 回信状态更新失败: {e}")
            except Exception as e:
                print(f"[business] 收件记录落库失败: {e}")
    finally:
        try:
            conn.close()
            conn.logout()
        except Exception:
            pass
    return {"synced": synced, "skipped": skipped}


def inbox_email_indexes(mail_rows=None):
    """与同步收件箱相同的发件人匹配索引。抄送不参与。"""
    lead_by_email, cust_by_email = {}, {}
    rows = mail_rows
    if rows is None:
        try:
            rows = fetch_mails(force_refresh=True, create_if_missing=True)
        except Exception:
            rows = []
    try:
        from app.main import _fetch_leads
        lead_by_email = index_contact_emails(_fetch_leads(), "联系邮箱")
    except Exception as e:
        print(f"[business] 线索索引失败: {e}")
    try:
        cust_by_email = index_contact_emails(
            fetch_customers(force_refresh=True), "email")
    except Exception as e:
        print(f"[business] 客户索引失败: {e}")
    try:
        sent_rows = [
            m for m in (rows or [])
            if (m.get("direction") or "").strip() == "发件"
        ]
        sent_lead, sent_cust = index_sent_recipients(
            sent_rows, "to", "lead_id", "customer_id")
        lead_by_email = merge_email_index(lead_by_email, sent_lead)
        cust_by_email = merge_email_index(cust_by_email, sent_cust)
    except Exception as e:
        print(f"[business] 发信记录索引失败: {e}")
    try:
        from app.main import _fetch_emails
        outreach_lead, _outreach_cust = index_sent_recipients(
            _fetch_emails(), "recipient_email", "lead_record_id")
        lead_by_email = merge_email_index(lead_by_email, outreach_lead)
    except Exception as e:
        print(f"[business] 开发信记录索引失败: {e}")
    return lead_by_email, cust_by_email


def reidentify_visible_mails(address: str) -> dict:
    """只重新识别当前登录人看得到、并且仍是无关邮件的收件。"""
    from app.inbox_ops import reidentify_decision
    address = (address or "").strip()
    mail_rows = fetch_mails(force_refresh=True, create_if_missing=True)
    lead_by_email, cust_by_email = inbox_email_indexes(mail_rows)
    processed = linked = 0
    for mail in mail_rows:
        plan = reidentify_decision(mail, address, lead_by_email, cust_by_email)
        if not plan.get("process"):
            continue
        processed += 1
        if not plan.get("linked"):
            continue
        rid = str(mail.get("record_id") or "").strip()
        if not rid:
            continue
        update_mail(rid, {
            "关联线索": plan.get("lead_id") or "",
            "关联客户": plan.get("customer_id") or "",
            "状态": plan.get("mail_status") or "已收件",
        })
        linked += 1
        if plan.get("mark_reply") and plan.get("lead_id"):
            try:
                from app.main import apply_lead_reply
                apply_lead_reply(plan["lead_id"])
            except Exception as e:
                print(f"[inbox] 回信状态更新失败: {e}")
    return {"processed": processed, "linked": linked}


# ============================================================
# 销售漏斗后半段统计（邮件 / PI 真表点亮；表不可用返回 None 保持灰框架）
# ============================================================

def funnel_mail_stats():
    """返回 {'sent': n|None, 'replied': n|None}。
    sent    = 邮件记录表中「方向=发件」且状态=发送成功的去重线索/客户覆盖数
              （按 关联线索+关联客户+收件人邮箱 去重，避免同一客户多封重复计数）
    replied = 收件中「状态=已回复」覆盖的线索/客户数（客户回函建档口径）
    邮件记录表不存在/读取失败 -> None（前端显「—」灰框架）。
    注意：只读路径，表不存在时不自动建表。"""
    try:
        mails = _fetch_all_readonly(
            mails_table_id(create_if_missing=False), MAIL_FIELD_MAP, _mail_cache)
    except Exception as e:
        print(f"[business] 漏斗邮件统计失败（降级 None）: {e}")
        return {"sent": None, "replied": None}
    sent_keys, replied_keys = set(), set()
    for m in mails:
        direction = (m.get("direction") or "").strip()
        status = (m.get("status") or "").strip()
        lead_id = (m.get("lead_id") or "").strip()
        cust_id = (m.get("customer_id") or "").strip()
        to_addr = (m.get("to") or "").strip().lower()
        if direction == "发件" and status == "发送成功":
            sent_keys.add(lead_id or cust_id or to_addr)
        elif direction == "收件" and status == "已回复":
            replied_keys.add(lead_id or cust_id)
    return {"sent": len(sent_keys), "replied": len(replied_keys)}


def funnel_pi_stats():
    """返回 {'pi': n|None, 'won': n|None}。
    pi  = PI状态 属于有效推进态（已发送/已确认/已成交）的 PI 数（草稿/已取消不计）
    won = PI状态=已成交 或 履约「当前状态=已成交」的订单数
    订单表读取失败 -> None。"""
    try:
        pis = fetch_pi(force_refresh=True)
    except Exception as e:
        print(f"[business] 漏斗PI统计失败（降级 None）: {e}")
        return {"pi": None, "won": None}
    pi_active = {"已发送", "已确认", "已成交"}
    pi_n = sum(1 for p in pis if (p.get("status") or "").strip() in pi_active)
    won_n = sum(1 for p in pis
                if (p.get("status") or "").strip() == "已成交"
                or (p.get("fulfill_status") or "").strip() == "已成交")
    return {"pi": pi_n, "won": won_n}


# ============================================================
# 排除名单（反馈审核确认竞对/制造商时写入；搜索入池按公司名或域名跳过）
# ============================================================

EXCLUSION_TABLE_NAME = "排除名单"
EXCLUSION_FIELDS = [
    {"field_name": "公司名", "type": 1},
    {"field_name": "域名", "type": 1},
    {"field_name": "原因", "type": 1},
    {"field_name": "时间", "type": 1},
]
EXCLUSION_FIELD_MAP = {
    "company": "公司名",
    "domain": "域名",
    "reason": "原因",
    "time": "时间",
}


def exclusion_table_id(create_if_missing=True):
    tid = _find_table_id(EXCLUSION_TABLE_NAME)
    if not tid and create_if_missing:
        tid = _create_table(EXCLUSION_TABLE_NAME, EXCLUSION_FIELDS)
    return tid


def list_exclusions():
    tid = exclusion_table_id(create_if_missing=False)
    if not tid:
        return []
    return _fetch_all_readonly(tid, EXCLUSION_FIELD_MAP, {"data": None, "ts": 0})


def add_exclusion(company: str, domain: str, reason: str) -> str:
    tid = exclusion_table_id(True)
    now = datetime.now(CST).strftime("%Y-%m-%d %H:%M")
    from app.main import FEISHU_ATK
    resp = _feishu_api(
        "POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records",
        {"fields": {
            "公司名": (company or "").strip(),
            "域名": (domain or "").strip(),
            "原因": (reason or "").strip(),
            "时间": now,
        }})
    rec = ((resp.get("data") or {}).get("record") or {}).get("record_id") or ""
    if not rec:
        raise RuntimeError(f"写入排除名单失败: {resp}")
    return rec


# ============================================================
# 商机判型配置
# ============================================================

JUDGE_KEYWORDS_FIELDS = [
    {"field_name": "词条", "type": 1},
    {"field_name": "词类", "type": 3,
     "property": {"options": []},   # 运行时与主数据字典「判型词类」组合并，永不窄于兜底
    },
    {"field_name": "启用", "type": 7},
    {"field_name": "备注", "type": 1},
]

JUDGE_TERMS_FIELDS = [
    {"field_name": "词条", "type": 1},
    {"field_name": "词类", "type": 3,
     "property": {"options": []},   # 运行时与主数据字典「搜索词类」组合并，永不窄于兜底
    },
    {"field_name": "启用", "type": 7},
    {"field_name": "备注", "type": 1},
]

JUDGE_DOMAINS_FIELDS = [
    {"field_name": "域名", "type": 1},
    {"field_name": "名单类型", "type": 3,
     "property": {"options": []},   # 运行时与主数据字典「域名名单类型」组合并，永不窄于兜底
    },
    {"field_name": "启用", "type": 7},
    {"field_name": "备注", "type": 1},
]

JUDGE_ROLES_FIELDS = [
    {"field_name": "角色编号", "type": 1},
    {"field_name": "角色标识", "type": 1},
    {"field_name": "角色名", "type": 1},
    {"field_name": "判定", "type": 3,
     "property": {"options": []},   # 运行时与主数据字典「信号判定」组合并，永不窄于兜底
    },
    {"field_name": "定义", "type": 1},
    {"field_name": "判据", "type": 1},
    {"field_name": "排序", "type": 2},
    {"field_name": "启用", "type": 7},
]

JUDGE_RULES_FIELDS = [
    {"field_name": "规则编号", "type": 1},
    {"field_name": "规则名", "type": 1},
    {"field_name": "判定", "type": 3,
     "property": {"options": []},   # 运行时与主数据字典「信号判定」组合并，永不窄于兜底
    },
    {"field_name": "判据", "type": 1},
    {"field_name": "典型案例", "type": 1},
    {"field_name": "排序", "type": 2},
    {"field_name": "启用", "type": 7},
]


def judge_keywords_table_id(create_if_missing=True):
    tid = _find_table_id(JUDGE_KEYWORDS_TABLE_NAME)
    if not tid and create_if_missing:
        tid = _create_table(JUDGE_KEYWORDS_TABLE_NAME, JUDGE_KEYWORDS_FIELDS)
    return tid


def judge_terms_table_id(create_if_missing=True):
    tid = _find_table_id(JUDGE_TERMS_TABLE_NAME)
    if not tid and create_if_missing:
        tid = _create_table(JUDGE_TERMS_TABLE_NAME, JUDGE_TERMS_FIELDS)
    return tid


def judge_domains_table_id(create_if_missing=True):
    tid = _find_table_id(JUDGE_DOMAINS_TABLE_NAME)
    if not tid and create_if_missing:
        tid = _create_table(JUDGE_DOMAINS_TABLE_NAME, JUDGE_DOMAINS_FIELDS)
    return tid


def judge_roles_table_id(create_if_missing=True):
    tid = _find_table_id(JUDGE_ROLES_TABLE_NAME)
    if not tid and create_if_missing:
        tid = _create_table(JUDGE_ROLES_TABLE_NAME, JUDGE_ROLES_FIELDS)
    return tid


def judge_rules_table_id(create_if_missing=True):
    tid = _find_table_id(JUDGE_RULES_TABLE_NAME)
    if not tid and create_if_missing:
        tid = _create_table(JUDGE_RULES_TABLE_NAME, JUDGE_RULES_FIELDS)
    return tid


def _judge_enabled(value):
    """复选框读回来可能是 True、False 或 None。None 当启用。
    不用 _tv：它会把 True 收成字符串 "True"。"""
    if value is None:
        return True
    if isinstance(value, bool):
        return value
    return bool(value)


def _judge_number(value):
    """数字字段。飞书有时把 type=2 读成字符串，这里收成 int。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            value = float(text) if "." in text else int(text)
        except ValueError:
            return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else value
    return None


def _judge_record(fields, schema):
    row = {}
    for fdef in schema:
        name = fdef["field_name"]
        raw = fields.get(name)
        if fdef["type"] == 7:
            row[name] = _judge_enabled(raw)
        elif fdef["type"] == 2:
            row[name] = _judge_number(raw)
        else:
            row[name] = _tv(raw)
    return row


def _read_judge_table(table_id_fn, schema):
    """只读。表不存在返回 []，不建表。"""
    tid = table_id_fn(create_if_missing=False)
    if not tid:
        return []
    from app.main import FEISHU_ATK
    items, pt = [], None
    while True:
        path = f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records?page_size=100"
        if pt:
            path += f"&page_token={pt}"
        resp = _feishu_api("GET", path)
        d = resp.get("data") or {}
        for it in d.get("items") or []:
            row = {"record_id": it.get("record_id") or ""}
            row.update(_judge_record(it.get("fields") or {}, schema))
            items.append(row)
        if not d.get("has_more"):
            break
        pt = d.get("page_token")
        if not pt:
            break
    return items


# 按表名缓存全量行。无过期时间，只在该表写成功后失效；进程重启自然清空。
_judge_table_cache = {}


def _load_cached_judge_table(name, loader, force_refresh=False):
    """最外层缓存。loader 仍是原来的分页读取，这里不改飞书请求。"""
    if not force_refresh and name in _judge_table_cache:
        return list(_judge_table_cache[name])
    rows = loader()
    _judge_table_cache[name] = list(rows)
    print(f"[judge-cache] 拉取 {name} {len(rows)} 条")
    return list(_judge_table_cache[name])


def _invalidate_judge_table(name):
    """只丢掉这一张表。其他表的缓存留着。"""
    _judge_table_cache.pop(name, None)
    print(f"[judge-cache] 失效 {name}")


def fetch_judge_config(force_refresh=False):
    """读取五张判型配置表。任何一张不存在则该项为 []，不自动建表。"""
    return {
        "market": "TR",
        "market_name": "土耳其",
        "rules_version": "V3.0",
        "updated_at": datetime.now(CST).strftime("%Y-%m-%dT%H:%M:%S"),
        "判型词表": _load_cached_judge_table(
            "判型词表",
            lambda: _read_judge_table(judge_keywords_table_id, JUDGE_KEYWORDS_FIELDS),
            force_refresh),
        "搜索词表": _load_cached_judge_table(
            "搜索词表",
            lambda: _read_judge_table(judge_terms_table_id, JUDGE_TERMS_FIELDS),
            force_refresh),
        "域名名单": _load_cached_judge_table(
            "域名名单",
            lambda: _read_judge_table(judge_domains_table_id, JUDGE_DOMAINS_FIELDS),
            force_refresh),
        "判型角色": _load_cached_judge_table(
            "判型角色",
            lambda: _read_judge_table(judge_roles_table_id, JUDGE_ROLES_FIELDS),
            force_refresh),
        "判型规则": _load_cached_judge_table(
            "判型规则",
            lambda: _read_judge_table(judge_rules_table_id, JUDGE_RULES_FIELDS),
            force_refresh),
    }


def _read_judge_records(tid, schema, page_size=500):
    """只拉记录，不查字段。page_size=500 时现有数据一页就够。"""
    if not tid:
        return []
    from app.main import FEISHU_ATK
    items, pt = [], None
    while True:
        path = f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records?page_size={page_size}"
        if pt:
            path += f"&page_token={pt}"
        resp = _feishu_api("GET", path)
        d = resp.get("data") or {}
        for it in d.get("items") or []:
            row = {"record_id": it.get("record_id") or ""}
            row.update(_judge_record(it.get("fields") or {}, schema))
            items.append(row)
        if not d.get("has_more"):
            break
        pt = d.get("page_token")
        if not pt:
            break
    return items


def fetch_judge_market_tables():
    """试跑用。只读判型词表和域名名单，与配置中心共用同一份按表缓存。"""
    return {
        "判型词表": _load_cached_judge_table(
            "判型词表",
            lambda: _read_judge_records(
                judge_keywords_table_id(create_if_missing=False), JUDGE_KEYWORDS_FIELDS)),
        "域名名单": _load_cached_judge_table(
            "域名名单",
            lambda: _read_judge_records(
                judge_domains_table_id(create_if_missing=False), JUDGE_DOMAINS_FIELDS)),
    }


_JUDGE_WRITE_TABLES = {
    "keywords": {
        "config_key": "判型词表",
        "id_fn": judge_keywords_table_id,
        "schema": JUDGE_KEYWORDS_FIELDS,
        "primary": ("词条", "词类"),
    },
    "search_terms": {
        "config_key": "搜索词表",
        "id_fn": judge_terms_table_id,
        "schema": JUDGE_TERMS_FIELDS,
        "primary": ("词条", "词类"),
    },
    "domains": {
        "config_key": "域名名单",
        "id_fn": judge_domains_table_id,
        "schema": JUDGE_DOMAINS_FIELDS,
        "primary": ("域名", "名单类型"),
    },
    "roles": {
        "config_key": "判型角色",
        "id_fn": judge_roles_table_id,
        "schema": JUDGE_ROLES_FIELDS,
        "primary": ("角色编号",),
    },
    "rules": {
        "config_key": "判型规则",
        "id_fn": judge_rules_table_id,
        "schema": JUDGE_RULES_FIELDS,
        "primary": ("规则编号",),
    },
}


def _judge_spec(table_key):
    spec = _JUDGE_WRITE_TABLES.get(table_key)
    if not spec:
        raise ValueError("未知的配置表")
    return spec


def _judge_key_part(value):
    return _tv(value).strip()


def _judge_primary_tuple(row, primary):
    return tuple(_judge_key_part(row.get(name)) for name in primary)


# select 字段兜底：字典组不可用时永不窄于现状
_JUDGE_SELECT_FALLBACK = {
    "词类": ["兽医标记", "设备", "配件", "耗材", "药品", "畜牧", "诊所", "平台", "中国海外", "制造商",
             "角色组合", "英文词", "竞品型号", "动物"],
    "名单类型": ["本地域名", "品牌域名", "内容黑名单", "目录站"],
    "判定": ["直接相关", "待确认", "不相关"],
}


def _judge_select_options(field_name):
    """select 可选值：主数据字典组（判型词类/搜索词类/域名名单类型/信号判定）∪ 兜底。

    读不到字典时用代码兜底；字典加新值即生效，永不窄于现状。
    """
    field_name = str(field_name or "").strip()
    group_map = {
        "词类": ("判型词类", "搜索词类"),      # 两个词表共用兜底全集，由表已有行值保真
        "名单类型": ("域名名单类型",),
        "判定": ("信号判定",),
    }
    groups = group_map.get(field_name)
    if not groups:
        return list(_JUDGE_SELECT_FALLBACK.get(field_name, []))
    names = []
    try:
        from app import master_data as _md
        data, _degraded = _md.load_all()
        for r in data.get("dicts") or []:
            g = str(r.get("字典类型") or "").strip()
            if g not in groups:
                continue
            if str(r.get("启用") or "").strip() == "否":
                continue
            name = str(r.get("值名称") or "").strip()
            if name and name not in names:
                names.append(name)
    except Exception as e:
        print(f"[judge-select] 字典读取失败，用代码兜底: {e}")
    for fb in _JUDGE_SELECT_FALLBACK.get(field_name, []):
        if fb not in names:
            names.append(fb)
    return names


def _judge_write_fields(schema, fields, keep_empty_text=False, rows=None):
    """把前端字段收成飞书字段。未知字段丢掉。单选不在选项里抛 ValueError。

    单选合法范围 = 主数据字典组 ∪ 代码兜底 ∪ 本表已有值（历史数据保真）。
    """
    if not isinstance(fields, dict):
        raise ValueError("字段格式不正确")
    allowed = {f["field_name"]: f for f in schema}
    existing = {}
    for row in (rows or []):
        for name in allowed:
            val = _judge_key_part(row.get(name))
            if val:
                existing.setdefault(name, set()).add(val)
    out = {}
    for name, value in fields.items():
        fdef = allowed.get(name)
        if not fdef:
            continue
        typ = fdef["type"]
        if typ == 7:
            out[name] = bool(value)
        elif typ == 2:
            if value is None or value == "":
                continue
            num = _judge_number(value)
            if num is None:
                raise ValueError(f"{name}必须是数字")
            out[name] = num
        elif typ == 3:
            text = _judge_key_part(value)
            options = set(_judge_select_options(name))
            options.update(existing.get(name) or ())
            if text not in options:
                raise ValueError(f"{name}不在可选范围内")
            out[name] = text
        else:
            if value is None:
                continue
            text = _judge_key_part(value)
            if text == "" and not keep_empty_text:
                continue
            out[name] = text
    return out


def _judge_require_primary(fields, primary):
    missing = [name for name in primary if not _judge_key_part(fields.get(name))]
    if missing:
        raise ValueError("请填写" + "、".join(missing))


def _judge_rows(table_key):
    """只读当前这张表。page_size=500 一次拿完，不走五张表缓存。"""
    spec = _judge_spec(table_key)
    tid = spec["id_fn"](create_if_missing=False)
    if not tid:
        raise ValueError("表不存在")
    from app.main import FEISHU_ATK
    resp = _feishu_api(
        "GET", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records?page_size=500")
    rows = []
    for it in (resp.get("data") or {}).get("items") or []:
        row = {"record_id": it.get("record_id") or ""}
        row.update(_judge_record(it.get("fields") or {}, spec["schema"]))
        rows.append(row)
    return spec, tid, rows


def _feishu_write_ok(resp, action):
    if resp.get("code") in (0, None):
        return
    raise RuntimeError(f"{action}失败: {resp.get('code')} {resp.get('msg')}")


def create_judge_record(table_key: str, fields: dict) -> str:
    """新增一条判型配置。返回 record_id。主键重复抛 ValueError。"""
    spec, tid, rows = _judge_rows(table_key)
    payload = _judge_write_fields(spec["schema"], fields, keep_empty_text=False, rows=rows)
    _judge_require_primary(payload, spec["primary"])
    if "启用" not in payload:
        payload["启用"] = True
    key = _judge_primary_tuple(payload, spec["primary"])
    for row in rows:
        if _judge_primary_tuple(row, spec["primary"]) == key:
            raise ValueError("该条已存在")
    from app.main import FEISHU_ATK
    resp = _feishu_api(
        "POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records",
        {"fields": payload})
    _feishu_write_ok(resp, "新增判型配置")
    record_id = ((resp.get("data") or {}).get("record") or {}).get("record_id") or ""
    if not record_id:
        raise RuntimeError(f"新增判型配置失败: {resp}")
    _invalidate_judge_table(spec["config_key"])
    return record_id


def update_judge_record(table_key: str, record_id: str, fields: dict) -> None:
    """修改一条判型配置。记录不存在抛 ValueError。"""
    spec, tid, rows = _judge_rows(table_key)
    record_id = (record_id or "").strip()
    if not record_id or not any(row.get("record_id") == record_id for row in rows):
        raise ValueError("记录不存在")
    payload = _judge_write_fields(spec["schema"], fields, keep_empty_text=True, rows=rows)
    if not payload:
        raise ValueError("没有要修改的内容")
    from app.main import FEISHU_ATK
    resp = _feishu_api(
        "PUT", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}",
        {"fields": payload})
    _feishu_write_ok(resp, "修改判型配置")
    _invalidate_judge_table(spec["config_key"])


def delete_judge_record(table_key: str, record_id: str) -> None:
    """删除一条判型配置。记录不存在抛 ValueError。不重拉五张表。"""
    spec = _judge_spec(table_key)
    tid = spec["id_fn"](create_if_missing=False)
    if not tid:
        raise ValueError("表不存在")
    record_id = (record_id or "").strip()
    if not record_id:
        raise ValueError("记录不存在")
    from app.main import FEISHU_ATK
    path = f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}"
    try:
        resp = _feishu_api("DELETE", path)
    except RuntimeError as e:
        text = str(e)
        if "HTTP 404" in text or "1254043" in text:
            raise ValueError("记录不存在")
        raise
    code = resp.get("code")
    if code not in (0, None):
        msg = str(resp.get("msg") or "")
        if code == 1254043 or "not found" in msg.lower() or "不存在" in msg:
            raise ValueError("记录不存在")
        raise RuntimeError(f"删除判型配置失败: {code} {msg}")
    _invalidate_judge_table(spec["config_key"])
