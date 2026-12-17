# -*- coding: utf-8 -*-
"""知识提交的校验和可见范围。不访问网络，也不写飞书或产品表。"""

import os

from app.operation_log import operation_stamp

TABLE_NAME = "知识提交"
ATTACHMENT_FIELD = "附件"
TEXT_COLUMNS = (
    "类型",
    "关联产品",
    "标题",
    "说明",
    "链接",
    "提交人账号",
    "提交人姓名",
    "提交时间",
    "状态",
    "审核人账号",
    "审核时间",
    "退回原因",
)
SUBMISSION_TYPES = ("产品补充", "Logo", "质量认证", "客户案例")
SUBMISSION_STATUSES = ("待审核", "已通过", "已退回")
FILE_OR_LINK_TYPES = ("Logo", "质量认证")
ALLOWED_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".pdf")
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
PRODUCT_DETAIL_KEYS = (
    "main_selling_point",
    "animal_weight_range",
    "tidal_volume",
    "screen",
    "driving_mechanism",
    "certifications",
)
FIXED_LOGOS = (
    {"name": "RHC 主Logo（透明底）", "url": "https://iili.io/CZ0tVNn.png"},
    {"name": "RHC 圆形头像", "url": "https://iili.io/CthILR2.jpg"},
    {"name": "RHC 主Logo（白底）", "url": "https://iili.io/CZ19Hcx.jpg"},
    {"name": "RHC 横版", "url": "assets/rhc-logo-full.png"},
    {"name": "RHC 标", "url": "assets/rhc-logo-mark.png"},
)


class KnowledgeError(Exception):
    def __init__(self, message, status):
        super().__init__(message)
        self.message = message
        self.status = status


def field_schema():
    fields = [{"field_name": name, "type": 1} for name in TEXT_COLUMNS]
    fields.insert(5, {"field_name": ATTACHMENT_FIELD, "type": 17})
    return fields


def role_of(user_info):
    role = str((user_info or {}).get("role") or "").strip().lower()
    if role == "sysadmin":
        return "sysadmin"
    if role in ("admin", "viewer"):
        return "admin"
    return "sales"


def _username(user_info):
    return str((user_info or {}).get("username") or "").strip()


def _display_name(user_info):
    name = str((user_info or {}).get("name") or "").strip()
    return name or _username(user_info)


def _text(payload, *keys):
    source = payload or {}
    for key in keys:
        if key in source and source.get(key) is not None:
            return str(source.get(key) or "").strip()
    return ""


def check_attachment(filename, size):
    ext = os.path.splitext(str(filename or ""))[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        return "只允许 png、jpg、jpeg、webp、pdf"
    if int(size or 0) <= 0 or int(size or 0) > MAX_ATTACHMENT_BYTES:
        return "单个文件不能超过 20MB"
    return ""


def prepare_submission(user_info, payload, filename="", size=0, now=None):
    """登录用户提交。状态固定待审核，不采用前端传入的审核人或提交人。"""
    if not _username(user_info):
        raise KnowledgeError("未登录", 401)
    kind = _text(payload, "类型", "type")
    product = _text(payload, "关联产品", "product")
    title = _text(payload, "标题", "title")
    detail = _text(payload, "说明", "detail")
    link = _text(payload, "链接", "link")
    if kind not in SUBMISSION_TYPES:
        raise KnowledgeError("类型不正确", 400)
    if not title:
        raise KnowledgeError("请填写标题", 400)
    if not detail:
        raise KnowledgeError("请填写说明", 400)
    if kind == "产品补充" and not product:
        raise KnowledgeError("请选择关联产品", 400)
    has_file = bool(str(filename or "").strip()) and int(size or 0) > 0
    if kind in FILE_OR_LINK_TYPES and not has_file and not link:
        raise KnowledgeError("请上传文件或填写链接", 400)
    if str(filename or "").strip():
        problem = check_attachment(filename, size)
        if problem:
            raise KnowledgeError(problem, 400)
    return {
        "needs_upload": bool(str(filename or "").strip()),
        "fields": {
            "类型": kind,
            "关联产品": product if kind == "产品补充" else "",
            "标题": title,
            "说明": detail,
            "链接": link,
            "提交人账号": _username(user_info),
            "提交人姓名": _display_name(user_info),
            "提交时间": operation_stamp(now),
            "状态": "待审核",
            "审核人账号": "",
            "审核时间": "",
            "退回原因": "",
        },
    }


def public_attachments(value):
    items = value if isinstance(value, list) else []
    result = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        url = str(item.get("url") or item.get("tmp_url") or "").strip()
        if name or url:
            result.append({"name": name, "url": url})
    return result


def public_submission(raw):
    row = raw or {}
    result = {"record_id": str(row.get("record_id") or "").strip()}
    for key in TEXT_COLUMNS:
        result[key] = str(row.get(key) or "").strip()
    result[ATTACHMENT_FIELD] = public_attachments(row.get(ATTACHMENT_FIELD))
    return result


def visible_submissions(rows, user_info, status=""):
    if not _username(user_info):
        raise KnowledgeError("未登录", 401)
    mine = _username(user_info)
    status = str(status or "").strip()
    admin_view = role_of(user_info) == "sysadmin"
    items = []
    for raw in rows or []:
        row = public_submission(raw)
        if not admin_view and row["提交人账号"] != mine:
            continue
        if admin_view and status and row["状态"] != status:
            continue
        items.append(row)
    return items


def published_submissions(rows):
    return [
        public_submission(row)
        for row in (rows or [])
        if str((row or {}).get("状态") or "").strip() == "已通过"
    ]


def prepare_review(user_info, row, action, reason, now=None):
    """只决定审核字段和操作日志摘要。不写产品表。"""
    if not _username(user_info):
        raise KnowledgeError("未登录", 401)
    if role_of(user_info) != "sysadmin":
        raise KnowledgeError("仅系统管理员可审核知识", 403)
    current = public_submission(row)
    if current["提交人账号"] == _username(user_info):
        raise KnowledgeError("不能审核自己提交的资料", 400)
    if current["状态"] != "待审核":
        raise KnowledgeError("这条资料已经审核过", 400)
    action = str(action or "").strip()
    if action not in ("通过", "退回"):
        raise KnowledgeError("请选择通过或退回", 400)
    reason = str(reason or "").strip()
    if action == "退回" and not reason:
        raise KnowledgeError("请填写退回原因", 400)
    approved = action == "通过"
    return {
        "fields": {
            "状态": "已通过" if approved else "已退回",
            "审核人账号": _username(user_info),
            "审核时间": operation_stamp(now),
            "退回原因": "" if approved else reason,
        },
        "log_action": "通过知识提交" if approved else "退回知识提交",
        "log_target": current["标题"],
        "log_summary": current["类型"],
    }


def product_overview(items):
    rows = list(items or [])
    with_image = 0
    with_detail = 0
    for row in rows:
        row = row or {}
        if str(row.get("product_image_url") or "").strip():
            with_image += 1
        if any(str(row.get(key) or "").strip() for key in PRODUCT_DETAIL_KEYS):
            with_detail += 1
    return {"count": len(rows), "with_image": with_image, "with_detail": with_detail}


def brand_overview(published):
    rows = published or []
    return {
        "logos": len(FIXED_LOGOS) + sum(1 for row in rows if row.get("类型") == "Logo"),
        "certificates": sum(1 for row in rows if row.get("类型") == "质量认证"),
        "cases": sum(1 for row in rows if row.get("类型") == "客户案例"),
    }
