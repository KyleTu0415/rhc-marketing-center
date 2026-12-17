# -*- coding: utf-8 -*-
"""知识提交校验。不访问网络，不写产品表。"""

import ast
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.knowledge_submissions import (  # noqa: E402
    KnowledgeError,
    field_schema,
    prepare_review,
    prepare_submission,
    product_overview,
    public_submission,
    published_submissions,
    visible_submissions,
)

MAIN_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "app",
    "main.py",
)
NOW = datetime(2026, 12, 17, 9, 5, tzinfo=timezone(timedelta(hours=8)))


def _user(username, role, name=""):
    return {"username": username, "role": role, "name": name, "password": "secret"}


def _row(status="待审核", username="Sales_002", kind="Logo", title="主标志"):
    return {
        "record_id": "rec1",
        "类型": kind,
        "关联产品": "",
        "标题": title,
        "说明": "说明正文不进日志",
        "链接": "https://example.test/logo",
        "附件": [{"file_token": "box-secret", "name": "logo.png", "url": "https://example.test/logo.png"}],
        "提交人账号": username,
        "提交人姓名": "甲",
        "提交时间": "2026-12-17 09:00",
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
    guest = _raises(lambda: prepare_submission(None, {}), "未登录")
    assert guest.status == 401
    assert _raises(lambda: prepare_review(None, _row(), "通过", ""), "未登录").status == 401
    for role in ("admin", "sales"):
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


def test_submission_rules_and_published_rows():
    missing = _raises(
        lambda: prepare_submission(
            _user("Sales_002", "sales", "甲"),
            {"类型": "产品补充", "标题": "补充", "说明": "一句说明"},
        ),
        "请选择关联产品",
    )
    assert missing.status == 400
    for kind in ("Logo", "质量认证"):
        denied = _raises(
            lambda kind=kind: prepare_submission(
                _user("Sales_002", "sales", "甲"),
                {"类型": kind, "标题": "资料", "说明": "一句说明"},
            ),
            "请上传文件或填写链接",
        )
        assert denied.status == 400
    text_only = prepare_submission(
        _user("Sales_002", "sales", ""),
        {
            "类型": "客户案例",
            "标题": "墨西哥诊所",
            "说明": "只有文字",
            "状态": "已通过",
            "提交人账号": "hacker",
            "提交人姓名": "外人",
            "审核人账号": "root",
        },
        now=NOW,
    )
    assert text_only["fields"]["状态"] == "待审核"
    assert text_only["fields"]["提交人账号"] == "Sales_002"
    assert text_only["fields"]["提交人姓名"] == "Sales_002"
    assert text_only["fields"]["审核人账号"] == ""
    assert text_only["fields"]["提交时间"] == "2026-12-17 09:05"
    assert text_only["needs_upload"] is False

    linked = prepare_submission(
        _user("Sales_002", "sales", "甲"),
        {"类型": "Logo", "标题": "新标", "说明": "透明底", "链接": "https://example.test/a.png"},
        now=NOW,
    )
    assert linked["needs_upload"] is False
    names = [item["field_name"] for item in field_schema()]
    assert names[5] == "附件"
    assert field_schema()[5]["type"] == 17
    assert all(item["type"] == 1 for item in field_schema() if item["field_name"] != "附件")

    rows = [
        _row(status="待审核"),
        _row(status="已通过", title="已公开"),
        _row(status="已退回", title="退回件"),
    ]
    published = published_submissions(rows)
    assert [row["标题"] for row in published] == ["已公开"]
    assert published[0]["附件"] == [{"name": "logo.png", "url": "https://example.test/logo.png"}]
    blob = str(public_submission(rows[1]))
    assert "secret" not in blob
    assert "box-secret" not in blob
    assert "raw-token" not in blob
    visible = visible_submissions(rows, _user("Sales_002", "sales"))
    assert len(visible) == 3
    assert visible_submissions(rows, _user("Sales_003", "admin")) == []
    pending = visible_submissions(rows, _user("root", "sysadmin"), "待审核")
    assert [row["标题"] for row in pending] == ["主标志"]

    decision = prepare_review(_user("root", "sysadmin", "系统"), _row(), "通过", "", now=NOW)
    assert list(decision["fields"]) == ["状态", "审核人账号", "审核时间", "退回原因"]
    assert decision["fields"]["状态"] == "已通过"
    assert decision["log_action"] == "通过知识提交"
    assert decision["log_target"] == "主标志"
    assert decision["log_summary"] == "Logo"
    assert "说明正文" not in decision["log_summary"]
    assert "https://example.test" not in decision["log_summary"]
    rejected = prepare_review(_user("root", "sysadmin"), _row(), "退回", "图片模糊", now=NOW)
    assert rejected["fields"]["状态"] == "已退回"
    assert rejected["fields"]["退回原因"] == "图片模糊"
    assert rejected["log_action"] == "退回知识提交"
    assert "product_model" not in decision["fields"]
    overview = product_overview([
        {"product_image_url": "https://img", "main_selling_point": ""},
        {"product_image_url": "", "screen": "7寸"},
        {},
    ])
    assert overview == {"count": 3, "with_image": 1, "with_detail": 1}
    assert product_overview([]) == {"count": 0, "with_image": 0, "with_detail": 0}


def test_review_route_does_not_write_products():
    submit = _function_source("api_knowledge_submit")
    review = _function_source("api_knowledge_review")
    actor = _function_source("_knowledge_actor")
    assert "未登录" in actor
    assert "_knowledge_actor" in submit and "_knowledge_actor" in review
    assert submit.index("_upload_bitable_media") < submit.index("_append_named_record")
    assert "freeimage.host" not in submit
    assert "/api/upload-image" not in submit
    assert "/api/products" not in submit and "/api/products" not in review
    assert "api_product" not in review
    assert "FEISHU_TID" not in review
    assert review.index("_update_knowledge_record") < review.index("_record_operation")
    assert "prepare_review" in review


if __name__ == "__main__":
    test_login_and_review_permissions()
    test_submission_rules_and_published_rows()
    test_review_route_does_not_write_products()
    print("ok")
