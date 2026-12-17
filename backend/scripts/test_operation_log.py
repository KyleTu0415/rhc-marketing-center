# -*- coding: utf-8 -*-
"""用户操作日志。纯函数和源码路径，不访问网络。"""

import ast
import os
from datetime import datetime, timezone

import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.account_market import plan_account_update  # noqa: E402
from app.operation_log import (  # noqa: E402
    LOG_COLUMNS,
    LOG_FIELDS,
    LOG_TABLE,
    account_operation_entries,
    build_operation_record,
    confirm_invalid_summary,
    public_operation_row,
    search_log_summary,
    sort_operation_logs,
)

MAIN_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "app",
    "main.py",
)


def _main_function(name):
    source = open(MAIN_PATH, encoding="utf-8").read()
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(source, node) or ""
    raise AssertionError(name)


def _row(username, name, role, market="", enabled=True):
    return {
        "username": username,
        "name": name,
        "role": role,
        "market": market,
        "enabled": enabled,
    }


def test_log_fields_leave_out_password_and_search_terms():
    assert LOG_TABLE == "用户操作日志"
    assert [item["field_name"] for item in LOG_FIELDS] == list(LOG_COLUMNS)
    assert all(item["type"] == 1 for item in LOG_FIELDS)
    stamp = datetime(2026, 12, 16, 16, 30, tzinfo=timezone.utc)
    record = build_operation_record(
        {"name": "", "username": "Admin_001", "password": "secret-pass"},
        "全网搜索",
        "",
        search_log_summary(
            ["MX", "TR"],
            queries=["veterinario máquina de anestesia"],
            password="secret-pass",
            mail_body="Dear customer, this is the mail body",
        ),
        now=stamp,
    )
    assert list(record) == list(LOG_COLUMNS)
    assert record["时间"] == "2026-12-17 00:30"
    assert record["操作人"] == "Admin_001"
    assert record["用户名"] == "Admin_001"
    assert record["动作"] == "全网搜索"
    assert record["摘要"] == "MX,TR"
    blob = "\n".join(record.values())
    assert "secret-pass" not in blob
    assert "veterinario" not in blob
    assert "Dear customer" not in blob
    named = build_operation_record(
        {"name": "小杨", "username": "Admin_001", "password": "secret-pass"},
        "认领",
        "rec1",
        "",
        now=stamp,
    )
    assert named["操作人"] == "小杨"
    assert "secret-pass" not in "\n".join(named.values())
    exposed = public_operation_row({
        "时间": "2026-12-17 00:30",
        "操作人": "小杨",
        "用户名": "Admin_001",
        "动作": "认领",
        "对象": "rec1",
        "摘要": "",
        "密码": "secret-pass",
        "搜索词": "veterinario",
    })
    assert "密码" not in exposed
    assert "搜索词" not in exposed
    assert "secret-pass" not in "\n".join(exposed.values())


def test_confirm_invalid_summary_states_exclusion():
    assert confirm_invalid_summary(True) == "已把域名写入排除名单"
    assert confirm_invalid_summary(False) == "没有把域名写入排除名单"


def test_account_logs_only_real_market_and_enable_changes():
    account = _row("Sales_002", "甲", "sales", "TR")
    renamed = plan_account_update(account, [account], {"name": "新名字"})
    fields = dict(renamed["fields"])
    fields["密码"] = "secret-pass"
    assert account_operation_entries("TR", True, fields, None) == []
    role_only = plan_account_update(account, [account], {"role": "admin"})
    assert "负责市场" not in role_only["fields"]
    assert account_operation_entries("TR", True, role_only["fields"], None) == []
    same = plan_account_update(account, [account], {"market": "TR"})
    assert "负责市场" not in same["fields"]
    assert account_operation_entries("TR", True, same["fields"], None) == []
    changed = plan_account_update(account, [account], {"market": ["MX", "TR"]})
    entries = account_operation_entries("TR", True, changed["fields"], None)
    assert entries == [("修改负责市场", "TR,MX")]
    assert "secret-pass" not in str(entries)
    assert account_operation_entries("TR", True, {"启用": "否", "密码": "secret-pass"}, False) == [("停用", "")]
    assert account_operation_entries("TR", False, {"启用": "是"}, True) == [("启用", "")]
    assert account_operation_entries("TR", True, {"启用": "是"}, True) == []


def test_logs_sort_newest_first_and_cap_at_200():
    rows = [{"时间": "2026-12-17 09:%02d" % (index % 60), "动作": str(index), "密码": "secret-pass"}
            for index in range(201)]
    shown = sort_operation_logs(rows)
    assert len(shown) == 200
    assert shown[0]["时间"] >= shown[-1]["时间"]
    assert "密码" not in shown[0]
    assert "secret-pass" not in str(shown[0])


def test_success_paths_call_writer_and_misses_do_not():
    claim = _main_function("api_leads_claim_by_record")
    assert claim.index('if not result.get("ok")') < claim.index("_record_operation")
    assert '"认领"' in claim
    release = _main_function("api_leads_release_by_record")
    assert release.index("无需释放") < release.index("_record_operation")
    assert release.index("_feishu_api") < release.rindex("_record_operation")
    assert '"释放"' in release
    feedback = _main_function("api_lead_feedback")
    assert feedback.index("if not ok") < feedback.index("_record_operation")
    assert "_record_operation(user_info, result, record_id" in feedback
    confirm = _main_function("api_region_confirm")
    assert confirm.index("补判地区失败") < confirm.index("_record_operation")
    assert '"补判"' in confirm
    undo = _main_function("api_region_undo")
    assert undo.index("撤销补判失败") < undo.index("_record_operation")
    assert '"撤销补判"' in undo
    assert '"其他 - 未知"' in undo
    review = _main_function("api_lead_feedback_review")
    assert review.index("_confirm_invalid_lead") < review.index("_record_operation")
    assert review.index("_restore_valid_lead") < review.index("_record_operation")
    assert "confirm_invalid_summary" in review
    assert 'result.get("ok")' in review
    account = _main_function("api_admin_account_update")
    assert account.index("_feishu_api") < account.index("_record_operation")
    assert "account_operation_entries" in account
    tail = account[account.index("account_operation_entries"):]
    assert "password" not in tail
    search = _main_function("api_leads_search")
    log_at = search.index("_record_operation")
    assert search.index("请至少选择一个市场") < log_at
    assert search.index("SearchMarketError") < log_at
    assert search.index('"cached": True') < log_at
    assert search.index("上一轮搜索仍在进行中") < log_at
    assert search.index("threading.Thread") < log_at
    assert search.count("_record_operation") == 1
    call = search[log_at:search.index("\n", log_at)]
    assert "全网搜索" in call
    assert "search_log_summary(selection_key)" in call
    assert "custom_queries" not in call
    assert "queries" not in call
    writer = _main_function("_record_operation")
    assert "try:" in writer
    assert "except Exception" in writer
    assert "print(" in writer
    assert "raise" not in writer
    listed = _main_function("api_operation_logs")
    assert "_require_role" in listed
    assert '("sysadmin",)' in listed
    assert "MANAGER_ROLES" not in listed
    assert "仅系统管理员可查看操作日志" in listed
    assert "_load_operation_logs" in listed
    loaded = _main_function("_load_operation_logs")
    assert "_ensure_named_table" in loaded
    assert "sort_operation_logs" in loaded


if __name__ == "__main__":
    test_log_fields_leave_out_password_and_search_terms()
    test_confirm_invalid_summary_states_exclusion()
    test_account_logs_only_real_market_and_enable_changes()
    test_logs_sort_newest_first_and_cap_at_200()
    test_success_paths_call_writer_and_misses_do_not()
    print("operation log tests ok")
