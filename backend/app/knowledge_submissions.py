# -*- coding: utf-8 -*-
"""知识中心的校验和可见范围。不访问网络，也不写飞书或产品表。"""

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
    "审核人姓名",
    "审核时间",
    "退回原因",
)
FEEDBACK_TYPE = "产品反馈"
PROMO_TYPE = "宣传素材"
LEGACY_SUPPLEMENT_TYPE = "产品补充"
ASSET_TYPES = ("Logo", "质量认证", "客户案例", PROMO_TYPE, "LogoDel")
FILE_REQUIRED_TYPES = ("Logo", "质量认证", PROMO_TYPE)
DISPLAY_STATUS = {"待审核": "审核中", "已通过": "已通过", "已退回": "已拒绝"}
SUBMISSION_STATUSES = ("待审核", "已通过", "已退回")
ALLOWED_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".pdf")
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
EDIT_DENIED = "仅系统管理员可编辑知识"
CASE_DOWNLOAD_DENIED = "客户案例不提供下载"
DOWNLOAD_FAILED = "文件暂时无法下载"
PRODUCT_DETAIL_KEYS = (
    "main_selling_point",
    "animal_weight_range",
    "tidal_volume",
    "screen",
    "driving_mechanism",
    "certifications",
)
PRODUCT_EDIT_KEYS = (
    "product_name",
    "product_name_en",
    "main_selling_point",
    "animal_weight_range",
    "tidal_volume",
    "screen",
    "driving_mechanism",
    "certifications",    "ventilation_modes",
    "monitoring_params",
    "species",
    "application_scenarios",
    "tech_specs",
)
PRODUCT_FIELD_MAP = {
    "product_name": "product_name_cn",
    "product_name_en": "product_name",
    "main_selling_point": "main_selling_point",
    "animal_weight_range": "animal_weight_range",
    "tidal_volume": "tidal_volume",
    "screen": "screen",
    "driving_mechanism": "driving_mechanism",
    "certifications": "certifications",
    "ventilation_modes": "ventilation_modes",
    "monitoring_params": "monitoring_params",
    "species": "species",
    "application_scenarios": "application_scenarios",
    "tech_specs": "tech_specs",
}
FIXED_LOGOS = (
    {"key": "fixed-0", "name": "RHC 主Logo（透明底）", "url": "assets/rhc-logo-full.png", "local": "rhc-logo-full.png"},
    {"key": "fixed-1", "name": "RHC 圆形头像", "url": "assets/rhc-logo-mark.png", "local": "rhc-logo-mark.png"},
    {"key": "fixed-2", "name": "RHC 主Logo（白底）", "url": "assets/rhc-logo-full.png", "local": "rhc-logo-full.png"},
    {"key": "fixed-3", "name": "RHC 横版", "url": "assets/rhc-logo-full.png", "local": "rhc-logo-full.png"},
    {"key": "fixed-4", "name": "RHC 标", "url": "assets/rhc-logo-mark.png", "local": "rhc-logo-mark.png"},
)
FIXED_LOGO_KEYS = tuple(item["key"] for item in FIXED_LOGOS)
MEDIA_PREFIX = "/api/knowledge/media/"
ALLOWED_FIXED_LOGO_URLS = ()
ALLOWED_LOCAL_LOGOS = ("rhc-logo-full.png", "rhc-logo-mark.png")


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


def require_login(user_info):
    if not _username(user_info):
        raise KnowledgeError("未登录", 401)
    return user_info


def require_sysadmin_edit(user_info):
    require_login(user_info)
    if role_of(user_info) != "sysadmin":
        raise KnowledgeError(EDIT_DENIED, 403)
    return user_info


def check_attachment(filename, size):
    ext = os.path.splitext(str(filename or ""))[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        return "只允许 png、jpg、jpeg、webp、pdf"
    if int(size or 0) <= 0 or int(size or 0) > MAX_ATTACHMENT_BYTES:
        return "单个文件不能超过 20MB"
    return ""


def _has_file(filename, size):
    return bool(str(filename or "").strip()) and int(size or 0) > 0


def _checked_file(filename, size):
    if not str(filename or "").strip():
        return False
    problem = check_attachment(filename, size)
    if problem:
        raise KnowledgeError(problem, 400)
    return True


def prepare_feedback(user_info, payload, filename="", size=0, now=None):
    """管理员和业务员提交产品反馈。状态固定待审核，不采用前端传入的账号。"""
    require_login(user_info)
    product = _text(payload, "关联产品", "product")
    detail = _text(payload, "说明", "detail")
    link = _text(payload, "链接", "link")
    if not product:
        raise KnowledgeError("请选择关联产品", 400)
    if not detail:
        raise KnowledgeError("请填写说明", 400)
    needs_upload = _checked_file(filename, size)
    title = _text(payload, "标题", "title") or ("产品反馈 · " + product)
    return {
        "needs_upload": needs_upload,
        "fields": {
            "类型": FEEDBACK_TYPE,
            "关联产品": product,
            "标题": title,
            "说明": detail,
            "链接": link,
            "提交人账号": _username(user_info),
            "提交人姓名": _display_name(user_info),
            "提交时间": operation_stamp(now),
            "状态": "待审核",
            "审核人账号": "",
            "审核人姓名": "",
            "审核时间": "",
            "退回原因": "",
        },
    }


def prepare_product_edit(user_info, payload, filename="", size=0):
    """系统管理员编辑产品资料。型号和价格档不在可改范围内。"""
    require_sysadmin_edit(user_info)
    source = payload or {}
    fields = {}
    for key in PRODUCT_EDIT_KEYS:
        fields[PRODUCT_FIELD_MAP[key]] = _text(source, key, {
            "product_name": "产品类型",
            "product_name_en": "产品类型英文",
            "main_selling_point": "核心卖点",
            "animal_weight_range": "适用体重",
            "tidal_volume": "潮气量",
            "screen": "屏幕",
            "driving_mechanism": "驱动方式",
            "certifications": "资质认证",
            "ventilation_modes": "通气模式",
            "monitoring_params": "监测参数",
            "species": "适用动物",
            "application_scenarios": "应用场景",
            "tech_specs": "电气参数",
        }[key])
    if not fields["product_name_cn"]:
        raise KnowledgeError("请填写产品类型", 400)
    needs_upload = _checked_file(filename, size)
    return {"needs_upload": needs_upload, "fields": fields, "writes_product": True}


def prepare_product_create(user_info, payload, filename="", size=0, existing_models=None):
    """系统管理员新增产品。不写价格档。型号重复时拒绝。"""
    require_sysadmin_edit(user_info)
    source = payload or {}
    model = _text(source, "product_model", "型号")
    if not model:
        raise KnowledgeError("请填写型号", 400)
    known = {str(item or "").strip() for item in (existing_models or []) if str(item or "").strip()}
    if model in known:
        raise KnowledgeError("型号已存在", 400)
    fields = {"product_model": model, "category": _text(source, "category", "一级分类")}
    for key in PRODUCT_EDIT_KEYS:
        fields[PRODUCT_FIELD_MAP[key]] = _text(source, key, {
            "product_name": "产品类型",
            "product_name_en": "产品类型英文",
            "main_selling_point": "核心卖点",
            "animal_weight_range": "适用体重",
            "tidal_volume": "潮气量",
            "screen": "屏幕",
            "driving_mechanism": "驱动方式",
            "certifications": "资质认证",
            "ventilation_modes": "通气模式",
            "monitoring_params": "监测参数",
            "species": "适用动物",
            "application_scenarios": "应用场景",
            "tech_specs": "电气参数",
        }[key])
    if not fields["product_name_cn"]:
        raise KnowledgeError("请填写产品类型", 400)
    needs_upload = _checked_file(filename, size)
    return {"needs_upload": needs_upload, "fields": fields, "writes_price_tier": False}


def _existing_has_file(existing):
    files = (existing or {}).get(ATTACHMENT_FIELD) or []
    return isinstance(files, list) and any(isinstance(item, dict) and item.get("file_token") for item in files)


def prepare_asset_save(user_info, payload, filename="", size=0, existing=None, now=None):
    """系统管理员保存品牌资产，直接生效。Logo 和证书必须有本地文件。"""
    require_sysadmin_edit(user_info)
    kind = _text(payload, "类型", "type")
    title = _text(payload, "标题", "title")
    detail = _text(payload, "说明", "detail")
    link = _text(payload, "链接", "link")
    if kind == "Logo":
        fixed_key = _text(payload, "固定标识", "fixed_key", "关联产品")
        product_link = fixed_key
    else:
        fixed_key = _text(payload, "固定标识", "fixed_key")
        product_link = _text(payload, "关联产品", "product_model")
    if kind not in ASSET_TYPES:
        raise KnowledgeError("类型不正确", 400)
    if not title:
        raise KnowledgeError("请填写标题", 400)
    if not detail:
        raise KnowledgeError("请填写说明", 400)
    if fixed_key and fixed_key not in FIXED_LOGO_KEYS:
        raise KnowledgeError("固定标识不正确", 400)
    if fixed_key and kind != "Logo":
        raise KnowledgeError("只有 Logo 可以替换固定图", 400)
    needs_upload = _checked_file(filename, size)
    if kind in FILE_REQUIRED_TYPES and not needs_upload and not _existing_has_file(existing):
        raise KnowledgeError("请上传本地文件", 400)
    stamp = operation_stamp(now)
    fields = {
        "类型": kind,
        "关联产品": product_link,
        "标题": title,
        "说明": detail,
        "链接": link,
        "提交人账号": _username(user_info),
        "提交人姓名": _display_name(user_info),
        "提交时间": stamp,
        "状态": "已通过",
        "审核人账号": _username(user_info),
        "审核人姓名": _display_name(user_info),
        "审核时间": stamp,
        "退回原因": "",
    }
    if existing:
        fields["提交人账号"] = str(existing.get("提交人账号") or fields["提交人账号"]).strip()
        fields["提交人姓名"] = str(existing.get("提交人姓名") or fields["提交人姓名"]).strip()
        fields["提交时间"] = str(existing.get("提交时间") or stamp).strip()
    return {"needs_upload": needs_upload, "fields": fields, "status": "已通过"}


def prepare_asset_delete(user_info, row):
    require_sysadmin_edit(user_info)
    kind = str((row or {}).get("类型") or "").strip()
    if kind not in ASSET_TYPES:
        raise KnowledgeError("只能删除品牌资产", 400)
    return True


def safe_file_token(value):
    token = str(value or "").strip()
    if not token or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for ch in token):
        return ""
    return token


def media_display_url(file_token):
    token = safe_file_token(file_token)
    return MEDIA_PREFIX + token if token else ""


def external_download_allowed(url):
    return str(url or "").strip() in ALLOWED_FIXED_LOGO_URLS


def attachment_token(row):
    files = (row or {}).get(ATTACHMENT_FIELD) or []
    if not isinstance(files, list):
        return "", ""
    for item in files:
        if not isinstance(item, dict):
            continue
        token = safe_file_token(item.get("file_token"))
        if token:
            return token, str(item.get("name") or "").strip()
    return "", ""


def public_attachments(value):
    items = value if isinstance(value, list) else []
    result = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        url = media_display_url(item.get("file_token"))
        if name or url:
            result.append({"name": name, "url": url})
    return result


def plan_logo_download(logo_id, rows):
    """只决定下载来源。不按记录里的链接取文件。"""
    key = str(logo_id or "").strip()
    fixed = fixed_logo(key)
    if fixed:
        replacement = replacement_for(rows, key)
        if replacement:
            token, name = attachment_token(replacement)
            if not token:
                raise KnowledgeError(DOWNLOAD_FAILED, 502)
            return {"source": "feishu", "file_token": token, "name": name or fixed["name"]}
        if fixed.get("local"):
            if fixed["local"] not in ALLOWED_LOCAL_LOGOS:
                raise KnowledgeError(DOWNLOAD_FAILED, 502)
            return {"source": "local", "filename": fixed["local"], "name": fixed["name"]}
        if not external_download_allowed(fixed.get("url")):
            raise KnowledgeError(DOWNLOAD_FAILED, 502)
        return {"source": "fixed", "url": fixed["url"], "name": fixed["name"]}
    current = next((row for row in (rows or []) if str((row or {}).get("record_id") or "") == key), None)
    if not current or str(current.get("类型") or "") != "Logo" or str(current.get("状态") or "") != "已通过":
        raise KnowledgeError("记录不存在", 404)
    token, name = attachment_token(current)
    if not token:
        raise KnowledgeError(DOWNLOAD_FAILED, 502)
    return {"source": "feishu", "file_token": token, "name": name or str(current.get("标题") or "logo")}


def plan_promo_download(row):
    """宣传素材只按飞书附件下载，不跟随链接。"""
    current = row or {}
    if str(current.get("类型") or "") != PROMO_TYPE or str(current.get("状态") or "") != "已通过":
        raise KnowledgeError("记录不存在", 404)
    token, name = attachment_token(current)
    if not token:
        raise KnowledgeError(DOWNLOAD_FAILED, 502)
    return {"source": "feishu", "file_token": token, "name": name or str(current.get("标题") or "promo")}


def plan_certificate_download(row):
    current = row or {}
    if str(current.get("类型") or "") != "质量认证" or str(current.get("状态") or "") != "已通过":
        raise KnowledgeError("记录不存在", 404)
    token, name = attachment_token(current)
    if not token:
        raise KnowledgeError(DOWNLOAD_FAILED, 502)
    return {"source": "feishu", "file_token": token, "name": name or str(current.get("标题") or "certificate")}


def public_submission(raw):
    row = raw or {}
    result = {"record_id": str(row.get("record_id") or "").strip()}
    for key in TEXT_COLUMNS:
        result[key] = str(row.get(key) or "").strip()
    result[ATTACHMENT_FIELD] = public_attachments(row.get(ATTACHMENT_FIELD))
    return result


def visible_submissions(rows, user_info, status=""):
    require_login(user_info)
    mine = _username(user_info)
    status = str(status or "").strip()
    admin_view = role_of(user_info) == "sysadmin"
    items = []
    for raw in rows or []:
        row = public_submission(raw)
        if not admin_view:
            if row["提交人账号"] != mine or row["类型"] != FEEDBACK_TYPE:
                continue
        elif status and row["状态"] != status:
            continue
        items.append(row)
    return items


def published_submissions(rows):
    return [
        public_submission(row)
        for row in (rows or [])
        if str((row or {}).get("状态") or "").strip() == "已通过"
    ]


def _own_pending_feedback(user_info, row):
    require_login(user_info)
    current = public_submission(row)
    if current["类型"] != FEEDBACK_TYPE:
        raise KnowledgeError("只能处理待审核的产品反馈", 400)
    if current["提交人账号"] != _username(user_info):
        raise KnowledgeError("只能处理自己提交的反馈", 403)
    if current["状态"] != "待审核":
        raise KnowledgeError("只能处理待审核的产品反馈", 400)
    return current


def prepare_withdraw(user_info, row):
    """提交人撤回自己的待审核产品反馈。只标记删除，不改状态词。"""
    _own_pending_feedback(user_info, row)
    return {"delete": True}


def prepare_feedback_edit(user_info, row, payload, filename="", size=0):
    """提交人修改自己的待审核产品反馈。关联产品保持不变。"""
    current = _own_pending_feedback(user_info, row)
    detail = _text(payload, "说明", "detail")
    if not detail:
        raise KnowledgeError("请填写说明", 400)
    needs_upload = _checked_file(filename, size)
    return {
        "needs_upload": needs_upload,
        "fields": {
            "说明": detail,
            "链接": _text(payload, "链接", "link"),
            "状态": "待审核",
        },
        "关联产品": current["关联产品"],
    }


def display_status(stored):
    """只给页面显示。不改飞书里的状态值。"""
    text = str(stored or "").strip()
    return DISPLAY_STATUS.get(text, text)


def prepare_review(user_info, row, action, reason, now=None):
    """只决定审核字段和操作日志摘要。通过产品反馈也不写产品表。"""
    require_login(user_info)
    if role_of(user_info) != "sysadmin":
        raise KnowledgeError("仅系统管理员可审核知识", 403)
    current = public_submission(row)
    if current["类型"] != FEEDBACK_TYPE:
        raise KnowledgeError("只能审核产品反馈", 400)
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
            "审核人姓名": _display_name(user_info),
            "审核时间": operation_stamp(now),
            "退回原因": "" if approved else reason,
        },
        "log_action": "通过知识提交" if approved else "退回知识提交",
        "log_target": current["标题"],
        "log_summary": current["类型"],
        "writes_product": False,
    }


def download_guard(user_info, kind):
    """下载前的权限。客户案例一律不提供下载。"""
    require_login(user_info)
    kind = str(kind or "").strip()
    if kind in ("客户案例", "case", "cases"):
        raise KnowledgeError(CASE_DOWNLOAD_DENIED, 403)
    if kind not in ("Logo", "质量认证", "logo", "certificate", PROMO_TYPE, "promo"):
        raise KnowledgeError("不能下载这类资料", 400)
    return True


def fixed_logo(key):
    for item in FIXED_LOGOS:
        if item["key"] == key:
            return item
    return None


def replacement_for(rows, key):
    for raw in rows or []:
        row = raw or {}
        if (
            str(row.get("类型") or "").strip() == "Logo"
            and str(row.get("状态") or "").strip() == "已通过"
            and str(row.get("关联产品") or "").strip() == key
        ):
            return row
    return None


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
    extra_logos = sum(
        1
        for row in rows
        if row.get("类型") == "Logo" and row.get("关联产品") not in FIXED_LOGO_KEYS
    )
    return {
        "logos": len(FIXED_LOGOS) + extra_logos,
        "certificates": sum(1 for row in rows if row.get("类型") == "质量认证"),
        "cases": sum(1 for row in rows if row.get("类型") == "客户案例"),
        "promos": sum(1 for row in rows if row.get("类型") == PROMO_TYPE),
    }
