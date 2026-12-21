# -*- coding: utf-8 -*-
"""知识中心校验。不访问网络，不写产品表，不调用外网上传。"""

import ast
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.knowledge_submissions import (  # noqa: E402
    KnowledgeError,
    brand_overview,
    display_status,
    download_guard,
    field_schema,
    prepare_asset_save,
    prepare_feedback,
    prepare_feedback_edit,
    prepare_product_create,
    prepare_product_edit,
    prepare_review,
    prepare_withdraw,
    product_overview,
    public_submission,
    published_submissions,
    visible_submissions,
    ALLOWED_FIXED_LOGO_URLS,
    external_download_allowed,
    plan_certificate_download,
    plan_logo_download,
    plan_promo_download,
)

MAIN_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "app",
    "main.py",
)
NOW = datetime(2026, 12, 18, 9, 5, tzinfo=timezone(timedelta(hours=8)))


def _user(username, role, name=""):
    return {"username": username, "role": role, "name": name, "password": "secret"}


def _row(status="待审核", username="Sales_002", kind="产品反馈", title="产品反馈 · RHC-A1"):
    return {
        "record_id": "rec1",
        "类型": kind,
        "关联产品": "RHC-A1",
        "标题": title,
        "说明": "说明正文不进日志",
        "链接": "",
        "附件": [{"file_token": "box-secret", "name": "note.pdf", "url": "https://example.test/note.pdf"}],
        "提交人账号": username,
        "提交人姓名": "甲",
        "提交时间": "2026-12-18 09:00",
        "状态": status,
        "审核人账号": "",
        "审核时间": "",
        "退回原因": "",
        "password": "secret",
        "token": "raw-token",
    }


def _raises(fn, text):
    try:
        fn()
    except KnowledgeError as exc:
        assert text in exc.message
        return exc
    raise AssertionError(text)


def _function_source(name):
    source = open(MAIN_PATH, encoding="utf-8").read()
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(source, node) or ""
    raise AssertionError(name)


def test_login_and_review_permissions():
    guest = _raises(lambda: prepare_feedback(None, {}), "未登录")
    assert guest.status == 401
    assert _raises(lambda: prepare_review(None, _row(), "通过", ""), "未登录").status == 401
    for role in ("admin", "sales", "viewer"):
        denied = _raises(
            lambda role=role: prepare_review(_user("Admin_001", role), _row(), "通过", ""),
            "仅系统管理员可审核知识",
        )
        assert denied.status == 403
    own = _raises(
        lambda: prepare_review(_user("root", "sysadmin"), _row(username="root"), "通过", ""),
        "不能审核自己提交的资料",
    )
    assert own.status == 400
    empty = _raises(
        lambda: prepare_review(_user("root", "sysadmin"), _row(), "退回", "  "),
        "请填写退回原因",
    )
    assert empty.status == 400
    for status in ("已通过", "已退回"):
        again = _raises(
            lambda status=status: prepare_review(
                _user("root", "sysadmin"), _row(status=status), "通过", ""),
            "这条资料已经审核过",
        )
        assert again.status == 400


def test_edit_feedback_and_assets():
    for role in ("admin", "sales", "viewer"):
        denied_edit = _raises(
            lambda role=role: prepare_product_edit(_user("Admin_001", role), {"product_name": "麻醉机"}),
            "仅系统管理员可编辑知识",
        )
        assert denied_edit.status == 403
        denied_asset = _raises(
            lambda role=role: prepare_asset_save(
                _user("Sales_002", role),
                {"类型": "Logo", "标题": "新标", "说明": "透明底"},
                filename="logo.png",
                size=12,
            ),
            "仅系统管理员可编辑知识",
        )
        assert denied_asset.status == 403
    edited = prepare_product_edit(
        _user("root", "sysadmin"),
        {
            "product_name": "麻醉机",
            "category": "设备",
            "main_selling_point": "平稳",
            "product_model": "SHOULD-NOT-CHANGE",
            "price_tier": "高",
        },
    )
    assert edited["fields"]["product_name_cn"] == "麻醉机"
    assert "product_model" not in edited["fields"]
    assert "price_tier" not in edited["fields"]
    assert edited["needs_upload"] is False

    missing = _raises(
        lambda: prepare_feedback(
            _user("Sales_002", "sales", "甲"),
            {"关联产品": "RHC-A1", "说明": "  "},
        ),
        "请填写说明",
    )
    assert missing.status == 400
    feedback = prepare_feedback(
        _user("Sales_002", "sales", ""),
        {
            "关联产品": "RHC-A1",
            "说明": "卖点写错了",
            "状态": "已通过",
            "提交人账号": "hacker",
            "类型": "Logo",
        },
        now=NOW,
    )
    assert feedback["fields"]["类型"] == "产品反馈"
    assert feedback["fields"]["状态"] == "待审核"
    assert feedback["fields"]["提交人账号"] == "Sales_002"
    assert feedback["fields"]["提交人姓名"] == "Sales_002"
    assert feedback["fields"]["提交时间"] == "2026-12-18 09:05"
    assert feedback["needs_upload"] is False

    for kind in ("Logo", "质量认证"):
        no_file = _raises(
            lambda kind=kind: prepare_asset_save(
                _user("root", "sysadmin"),
                {"类型": kind, "标题": "资料", "说明": "一句说明"},
            ),
            "请上传本地文件",
        )
        assert no_file.status == 400
        link_only = _raises(
            lambda kind=kind: prepare_asset_save(
                _user("root", "sysadmin"),
                {"类型": kind, "标题": "资料", "说明": "一句说明", "链接": "https://example.test/a.png"},
            ),
            "请上传本地文件",
        )
        assert link_only.status == 400
    saved = prepare_asset_save(
        _user("root", "sysadmin", "系统"),
        {"类型": "Logo", "标题": "新标", "说明": "透明底", "链接": "https://example.test/a.png"},
        filename="logo.png",
        size=20,
        now=NOW,
    )
    assert saved["fields"]["状态"] == "已通过"
    assert saved["needs_upload"] is True
    case = prepare_asset_save(
        _user("root", "sysadmin"),
        {"类型": "客户案例", "标题": "诊所", "说明": "只有文字"},
        now=NOW,
    )
    assert case["fields"]["状态"] == "已通过"
    assert case["needs_upload"] is False
    assert case["fields"]["关联产品"] == ""
    linked = prepare_asset_save(
        _user("root", "sysadmin"),
        {"类型": "客户案例", "标题": "诊所", "说明": "只有文字", "关联产品": "V5 Plus"},
        now=NOW,
    )
    assert linked["fields"]["关联产品"] == "V5 Plus"
    promo = prepare_asset_save(
        _user("root", "sysadmin"),
        {"类型": "宣传素材", "标题": "海报", "说明": "一句说明", "关联产品": "V5 Plus"},
        filename="promo.png",
        size=20,
        now=NOW,
    )
    assert promo["fields"]["关联产品"] == "V5 Plus"
    cert = prepare_asset_save(
        _user("root", "sysadmin"),
        {"类型": "质量认证", "标题": "证书", "说明": "一句说明"},
        filename="cert.pdf",
        size=20,
        now=NOW,
    )
    assert cert["fields"]["关联产品"] == ""
    logo_fixed = prepare_asset_save(
        _user("root", "sysadmin"),
        {"类型": "Logo", "标题": "固定标", "说明": "透明底", "固定标识": "fixed-0"},
        filename="logo.png",
        size=20,
        now=NOW,
    )
    assert logo_fixed["fields"]["关联产品"] == "fixed-0"

    names = [item["field_name"] for item in field_schema()]
    assert names[5] == "附件"
    assert field_schema()[5]["type"] == 17

    rows = [
        _row(status="待审核"),
        _row(status="已通过", title="已公开"),
        _row(status="已退回", title="退回件"),
        _row(status="已通过", kind="产品补充", title="旧补充"),
    ]
    published = published_submissions(rows)
    assert [row["标题"] for row in published] == ["已公开", "旧补充"]
    public = public_submission(rows[1])
    blob = str(public)
    assert "password" not in public and "token" not in public
    assert "raw-token" not in blob
    assert "https://example.test/note.pdf" not in blob
    assert public_submission(rows[1])["附件"] == [
        {"name": "note.pdf", "url": "/api/knowledge/media/box-secret"}
    ]
    visible = visible_submissions(rows, _user("Sales_002", "sales"))
    assert [row["类型"] for row in visible] == ["产品反馈", "产品反馈", "产品反馈"]
    assert visible_submissions(rows, _user("Sales_003", "admin")) == []

    decision = prepare_review(
        _user("root", "sysadmin", "系统"), _row(), "通过", "", now=NOW)
    assert decision["writes_product"] is False
    assert list(decision["fields"]) == ["状态", "审核人账号", "审核人姓名", "审核时间", "退回原因"]
    assert decision["fields"]["审核人姓名"] == "系统"
    assert decision["fields"]["状态"] == "已通过"
    assert decision["log_summary"] == "产品反馈"
    assert "说明正文" not in decision["log_summary"]
    assert "product_image_url" not in decision["fields"]
    overview = product_overview([
        {"product_image_url": "https://img", "main_selling_point": ""},
        {"product_image_url": "", "screen": "7寸"},
        {},
    ])
    assert overview == {"count": 3, "with_image": 1, "with_detail": 1}
    assert brand_overview([
        {"类型": "Logo", "关联产品": "fixed-0"},
        {"类型": "Logo", "关联产品": ""},
        {"类型": "质量认证"},
        {"类型": "宣传素材"},
    ]) == {"logos": 6, "certificates": 1, "cases": 0, "promos": 1}


def test_download_permissions():
    for kind in ("Logo", "质量认证"):
        denied = _raises(lambda kind=kind: download_guard(None, kind), "未登录")
        assert denied.status == 401
        assert download_guard(_user("Sales_002", "sales"), kind) is True
    case = _raises(
        lambda: download_guard(_user("Sales_002", "sales"), "客户案例"),
        "客户案例不提供下载",
    )
    assert case.status == 403
    assert _raises(lambda: download_guard(None, "客户案例"), "未登录").status == 401
    uploaded = _row(status="已通过", kind="Logo", title="新标")
    uploaded["附件"] = [{
        "file_token": "box-logo",
        "name": "logo.png",
        "url": "https://feishu.example/tmp.png",
        "tmp_url": "https://feishu.example/tmp.png",
    }]
    shown = public_submission(uploaded)
    assert shown["附件"][0]["url"] == "/api/knowledge/media/box-logo"
    assert "feishu.example" not in shown["附件"][0]["url"]
    linked = dict(uploaded)
    linked["record_id"] = "logo-link"
    linked["附件"] = []
    linked["链接"] = "https://evil.example/logo.png"
    blocked = _raises(lambda: plan_logo_download("logo-link", [linked]), "文件暂时无法下载")
    assert blocked.status == 502
    cert = dict(uploaded)
    cert["类型"] = "质量认证"
    cert["附件"] = []
    cert["链接"] = "https://evil.example/cert.pdf"
    assert _raises(lambda: plan_certificate_download(cert), "文件暂时无法下载").status == 502
    promo = dict(uploaded)
    promo["类型"] = "宣传素材"
    promo["状态"] = "已通过"
    promo["附件"] = [{
        "file_token": "box-promo",
        "name": "promo.pdf",
        "url": "https://feishu.example/tmp.pdf",
    }]
    promo["链接"] = "https://evil.example/promo.pdf"
    planned = plan_promo_download(promo)
    assert planned["source"] == "feishu"
    assert planned["file_token"] == "box-promo"
    assert "evil.example" not in planned["file_token"]
    linked_promo = dict(promo)
    linked_promo["附件"] = []
    assert _raises(lambda: plan_promo_download(linked_promo), "文件暂时无法下载").status == 502
    assert download_guard(_user("Sales_002", "sales"), "宣传素材") is True
    assert ALLOWED_FIXED_LOGO_URLS == ()
    assert external_download_allowed("https://evil.example/logo.png") is False
    assert external_download_allowed("https://iili.io/CZ0tVNn.png") is False
    assert external_download_allowed("https://iili.io/CthILR2.jpg") is False
    assert external_download_allowed("https://iili.io/CZ19Hcx.jpg") is False
    assert external_download_allowed("https://iili.io/CtTySJ2.png") is False
    fixed = plan_logo_download("fixed-0", [])
    assert fixed == {"source": "local", "filename": "rhc-logo-full.png", "name": "RHC 主Logo（透明底）"}
    avatar = plan_logo_download("fixed-1", [])
    assert avatar == {"source": "local", "filename": "rhc-logo-mark.png", "name": "RHC 圆形头像"}
    white = plan_logo_download("fixed-2", [])
    assert white == {"source": "local", "filename": "rhc-logo-full.png", "name": "RHC 主Logo（白底）"}
    local = plan_logo_download("fixed-3", [])
    assert local["source"] == "local" and local["filename"] == "rhc-logo-full.png"


def test_routes_do_not_use_old_upload_or_product_crud():
    submit = _function_source("api_knowledge_submit")
    review = _function_source("api_knowledge_review")
    edit = _function_source("api_knowledge_product_edit")
    create = _function_source("api_knowledge_asset_create")
    logo = _function_source("api_knowledge_download_logo")
    cert = _function_source("api_knowledge_download_certificate")
    case = _function_source("api_knowledge_download_case")
    actor = _function_source("_knowledge_actor")
    product_write = _function_source("_update_knowledge_product")
    assert "未登录" in actor
    assert "prepare_feedback" in submit
    assert submit.index("_upload_bitable_media") < submit.index("_append_named_record")
    assert "freeimage.host" not in submit + edit + create
    assert "/api/upload-image" not in submit + edit + create
    assert "api_product_update" not in edit
    assert "api_product_create" not in edit
    assert "api_product_delete" not in edit
    assert "prepare_product_edit" in edit
    assert edit.index("_upload_bitable_media") < edit.index("_update_knowledge_product")
    assert "price_tier" not in product_write or "不能改型号或价格档" in product_write
    assert "product_model" not in product_write.split("payload")[0]
    assert "/api/products" not in review
    assert "api_product" not in review
    assert "_update_knowledge_product" not in review
    assert "FEISHU_TID" not in review
    assert review.index("_update_knowledge_record") < review.index("_record_operation")
    assert "prepare_review" in review
    assert "_knowledge_actor" in logo and "_knowledge_actor" in cert and "_knowledge_actor" in case
    assert "download_guard" in case
    assert "freeimage.host" not in logo + cert
    assert "plan_logo_download" in logo
    assert "plan_certificate_download" in cert
    assert 'current.get("链接")' not in logo and 'current.get("链接")' not in cert
    promo = _function_source("api_knowledge_download_promo")
    create_product = _function_source("api_knowledge_product_create")
    withdraw = _function_source("api_knowledge_withdraw")
    feedback_edit = _function_source("api_knowledge_feedback_edit")
    product_create_write = _function_source("_create_knowledge_product")
    assert "_knowledge_actor" in promo
    assert "plan_promo_download" in promo
    assert 'current.get("链接")' not in promo
    assert "prepare_product_create" in create_product
    assert "api_product_create" not in create_product
    assert "price_tier" not in create_product
    assert "price_tier" not in product_create_write or "不能改型号或价格档" in product_create_write
    assert create_product.index("_upload_bitable_media") < create_product.index("_create_knowledge_product")
    assert "freeimage.host" not in create_product
    assert "/api/upload-image" not in create_product
    assert "prepare_withdraw" in withdraw
    assert "_delete_knowledge_record" in withdraw
    assert "prepare_feedback_edit" in feedback_edit
    assert feedback_edit.index("_upload_bitable_media") < feedback_edit.index("_update_knowledge_record")
    external = _function_source("_download_external_file")
    assert "external_download_allowed" in external


def test_withdraw_edit_create_and_promo():
    stored = "待审核"
    assert display_status(stored) == "审核中"
    assert stored == "待审核"
    assert display_status("已退回") == "已拒绝"
    assert display_status("已通过") == "已通过"

    guest = _raises(lambda: prepare_withdraw(None, _row()), "未登录")
    assert guest.status == 401
    other = _raises(
        lambda: prepare_withdraw(_user("Sales_003", "sales"), _row()),
        "只能处理自己提交的反馈",
    )
    assert other.status == 403
    admin_other = _raises(
        lambda: prepare_feedback_edit(
            _user("Admin_001", "admin"), _row(), {"说明": "改说明"}),
        "只能处理自己提交的反馈",
    )
    assert admin_other.status == 403
    sys_other = _raises(
        lambda: prepare_withdraw(_user("root", "sysadmin"), _row()),
        "只能处理自己提交的反馈",
    )
    assert sys_other.status == 403
    for status in ("已通过", "已退回"):
        blocked = _raises(
            lambda status=status: prepare_withdraw(
                _user("Sales_002", "sales"), _row(status=status)),
            "只能处理待审核的产品反馈",
        )
        assert blocked.status == 400
        blocked_edit = _raises(
            lambda status=status: prepare_feedback_edit(
                _user("Sales_002", "sales"), _row(status=status), {"说明": "改说明"}),
            "只能处理待审核的产品反馈",
        )
        assert blocked_edit.status == 400
    logo_row = _row(kind="Logo")
    assert _raises(
        lambda: prepare_withdraw(_user("Sales_002", "sales"), logo_row),
        "只能处理待审核的产品反馈",
    ).status == 400
    withdrawn = prepare_withdraw(_user("Sales_002", "sales"), _row())
    assert withdrawn["delete"] is True

    empty_edit = _raises(
        lambda: prepare_feedback_edit(
            _user("Sales_002", "sales"), _row(), {"说明": "  "}),
        "请填写说明",
    )
    assert empty_edit.status == 400
    edited = prepare_feedback_edit(
        _user("Sales_002", "sales"),
        _row(),
        {"说明": "补充说明", "链接": "https://example.test/a", "关联产品": "OTHER"},
    )
    assert edited["fields"]["状态"] == "待审核"
    assert edited["fields"]["说明"] == "补充说明"
    assert "关联产品" not in edited["fields"]
    assert edited["关联产品"] == "RHC-A1"

    rejected = prepare_review(_user("root", "sysadmin", "系统"), _row(), "退回", "资料不全", now=NOW)
    assert rejected["fields"]["状态"] == "已退回"
    assert rejected["fields"]["审核人姓名"] == "系统"
    assert rejected["log_action"] == "退回知识提交"
    empty_reason = _raises(
        lambda: prepare_review(_user("root", "sysadmin"), _row(), "退回", ""),
        "请填写退回原因",
    )
    assert empty_reason.status == 400
    approved = prepare_review(_user("root", "sysadmin", "系统"), _row(), "通过", "", now=NOW)
    assert approved["writes_product"] is False
    assert approved["fields"]["状态"] == "已通过"

    for role in ("admin", "sales", "viewer"):
        denied = _raises(
            lambda role=role: prepare_product_create(
                _user("Admin_001", role),
                {"product_model": "RHC-NEW", "product_name": "新机"},
            ),
            "仅系统管理员可编辑知识",
        )
        assert denied.status == 403
    created = prepare_product_create(
        _user("root", "sysadmin"),
        {
            "product_model": "RHC-NEW",
            "product_name": "新机",
            "price_tier": "高",
        },
        existing_models=["RHC-A1"],
    )
    assert created["fields"]["product_model"] == "RHC-NEW"
    assert "price_tier" not in created["fields"]
    assert created["writes_price_tier"] is False
    duplicate = _raises(
        lambda: prepare_product_create(
            _user("root", "sysadmin"),
            {"product_model": "RHC-A1", "product_name": "重复"},
            existing_models=["RHC-A1"],
        ),
        "型号已存在",
    )
    assert duplicate.status == 400

    promo_no_file = _raises(
        lambda: prepare_asset_save(
            _user("root", "sysadmin"),
            {"类型": "宣传素材", "标题": "手册", "说明": "产品手册"},
        ),
        "请上传本地文件",
    )
    assert promo_no_file.status == 400
    promo_link_only = _raises(
        lambda: prepare_asset_save(
            _user("root", "sysadmin"),
            {"类型": "宣传素材", "标题": "手册", "说明": "产品手册", "链接": "https://example.test/a.pdf"},
        ),
        "请上传本地文件",
    )
    assert promo_link_only.status == 400
    promo_saved = prepare_asset_save(
        _user("root", "sysadmin", "系统"),
        {"类型": "宣传素材", "标题": "手册", "说明": "产品手册"},
        filename="manual.pdf",
        size=20,
        now=NOW,
    )
    assert promo_saved["fields"]["类型"] == "宣传素材"
    assert promo_saved["fields"]["状态"] == "已通过"


if __name__ == "__main__":
    test_login_and_review_permissions()
    test_edit_feedback_and_assets()
    test_download_permissions()
    test_routes_do_not_use_old_upload_or_product_crud()
    test_withdraw_edit_create_and_promo()
    print("ok")
