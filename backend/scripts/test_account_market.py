# -*- coding: utf-8 -*-
"""账号负责市场。纯函数，不访问网络。"""

import ast
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.account_market import (  # noqa: E402
    accounts_from_read,
    apply_default_markets,
    claim_assignee,
    lead_in_region_queue,
    lead_in_signal_library,
    lead_visible_in_signal_library,
    public_lead_view,
    market_for_role,
    plan_account_create,
    plan_account_update,
    locked_markets,
    region_skips_exclusion,
    sort_accounts,
)


def _row(username, name, role, market="", enabled=True):
    return {
        "username": username,
        "name": name,
        "role": role,
        "market": market,
        "enabled": enabled,
    }


def _by_user(accounts):
    return {item["username"]: item for item in accounts}


def test_fill_empty_sales_by_username():
    accounts = apply_default_markets([
        _row("Sales_002", "甲", "sales"),
        _row("Sales_003", "乙", "sales"),
        _row("ella", "Ella", "sysadmin"),
        _row("yx", "尹雄", "sales"),
        _row("ylh", "杨利和", "sales"),
        _row("yhp", "杨宏平", "admin"),
    ])
    found = _by_user(accounts)
    assert found["Sales_002"]["market"] == "TR"
    assert found["Sales_003"]["market"] == "MX"
    assert found["ella"]["market"] == ""
    assert found["yx"]["market"] == ""
    assert found["ylh"]["market"] == ""
    assert found["yhp"]["market"] == ""


def test_non_sales_sales_002_does_not_get_tr():
    for role in ("admin", "sysadmin", "viewer"):
        accounts = apply_default_markets([_row("Sales_002", "甲", role)])
        assert accounts[0]["market"] == ""
        created = plan_account_create([], "Sales_002", role, {})
        assert created["ok"] is True
        assert created["market"] == ""


def test_create_sales_002_without_market_gets_tr():
    created = plan_account_create([], "Sales_002", "sales", {})
    assert created["ok"] is True
    assert created["market"] == "TR"
    other = plan_account_create([], "Sales_003", "sales", {})
    assert other["market"] == "MX"


def test_read_does_not_change_existing_accounts():
    rows = [
        _row("Sales_002", "甲", "sales", ""),
        _row("Sales_003", "乙", "sales", ""),
        _row("ella", "Ella", "sysadmin", ""),
    ]
    read = accounts_from_read(rows)
    assert [item["market"] for item in read] == ["", "", ""]
    assert [item["market"] for item in rows] == ["", "", ""]
    source = open(
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "app", "main.py"),
        encoding="utf-8").read()
    tree = ast.parse(source)
    names = []
    fetch = None
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            names.append(node.name)
            if node.name == "_fetch_users_from_feishu":
                fetch = node
    assert "_apply_default_account_markets" not in names
    segment = ast.get_source_segment(source, fetch)
    assert "_apply_default_account_markets" not in segment
    assert "负责市场写为" not in segment


def test_existing_market_not_overwritten():
    accounts = apply_default_markets([
        _row("Sales_002", "甲", "sales", "MX"),
        _row("Sales_003", "乙", "sales", "TR"),
    ])
    found = _by_user(accounts)
    assert found["Sales_002"]["market"] == "MX"
    assert found["Sales_003"]["market"] == "TR"


def test_admin_and_sysadmin_can_save_market():
    admin = _row("Admin_001", "甲", "admin")
    saved = plan_account_update(admin, [admin], {"market": "TR"}, actor_role="admin")
    assert saved["ok"] is True
    assert saved["market"] == "TR"
    assert saved["fields"]["负责市场"] == "TR"
    sysadmin = _row("ella", "Ella", "sysadmin")
    saved_sys = plan_account_update(sysadmin, [sysadmin], {"market": "TR"})
    assert saved_sys["ok"] is True
    assert saved_sys["market"] == "TR"
    assert saved_sys["fields"]["负责市场"] == "TR"
    assert market_for_role("admin", "TR") == "TR"
    assert market_for_role("sysadmin", "MX") == "MX"
    assert market_for_role("viewer", "TR") == "TR"
    assert market_for_role("sales", "MX") == "MX"
    assert market_for_role("sales", "") == ""


def test_one_sales_can_hold_both_markets():
    account = _row("Sales_004", "丙", "sales")
    result = plan_account_update(account, [account], {"market": ["MX", "TR", "MX"]})
    assert result["ok"] is True
    assert result["market"] == "TR,MX"
    assert result["fields"]["负责市场"] == "TR,MX"


def test_second_sales_cannot_take_occupied_market():
    accounts = [
        _row("Sales_002", "甲", "sales", "TR", enabled=False),
        _row("Sales_003", "乙", "sales", "MX"),
        _row("Sales_004", "丙", "sales"),
    ]
    taken_tr = plan_account_update(
        accounts[2], accounts, {"market": "TR"})
    assert taken_tr["ok"] is False
    assert taken_tr["fields"] == {}
    assert "Sales_002" in taken_tr["message"]
    assert "土耳其" in taken_tr["message"]
    taken_mx = plan_account_update(
        accounts[2], accounts, {"role": "sales", "market": "MX"})
    assert taken_mx["ok"] is False
    assert taken_mx["fields"] == {}
    assert "Sales_003" in taken_mx["message"]
    assert "墨西哥" in taken_mx["message"]
    holder = _row("Sales_002", "甲", "sales", "TR,MX", enabled=False)
    blocked = plan_account_update(
        _row("Sales_004", "丙", "sales"), [holder], {"market": "TR,MX"})
    assert blocked["ok"] is False
    assert blocked["fields"] == {}
    assert "土耳其" in blocked["message"]
    assert "墨西哥" in blocked["message"]
    partial = plan_account_update(
        _row("Sales_004", "丙", "sales"),
        [_row("Sales_002", "甲", "sales", "TR"), _row("Sales_003", "乙", "sales", "MX")],
        {"market": ["TR", "MX"]})
    assert partial["ok"] is False
    assert partial["fields"] == {}


def test_market_order_and_illegal_list():
    account = _row("Sales_004", "丙", "sales")
    ordered = plan_account_update(account, [account], {"market": "MX, TR"})
    assert ordered["ok"] is True
    assert ordered["market"] == "TR,MX"
    assert ordered["fields"]["负责市场"] == "TR,MX"
    illegal = plan_account_update(account, [account], {"market": ["TR", "US"]})
    assert illegal["ok"] is False
    assert illegal["fields"] == {}
    assert "US" in illegal["message"]
    assert market_for_role("sales", ["MX", "TR"]) == "TR,MX"
    assert market_for_role("admin", "TR,MX") == "TR,MX"
    cleared = plan_account_update(
        _row("Sales_004", "丙", "sales", "TR,MX"), [account], {"market": []})
    assert cleared["ok"] is True
    assert cleared["market"] == ""
    assert cleared["fields"]["负责市场"] == ""


def test_illegal_market_rejected():
    account = _row("Sales_004", "丙", "sales")
    for bad in ("US", "土耳其", "Turkey", "MXN"):
        result = plan_account_update(account, [account], {"market": bad})
        assert result["ok"] is False
        assert result["fields"] == {}
        assert result["market"] == ""


def test_rename_does_not_change_market():
    account = _row("Sales_002", "甲", "sales", "TR")
    result = plan_account_update(account, [account], {"name": "新名字"})
    assert result["ok"] is True
    assert result["market"] == "TR"
    assert result["fields"] == {"姓名": "新名字"}
    assert "负责市场" not in result["fields"]


def test_enabled_only_does_not_clear_market():
    account = _row("Sales_002", "甲", "sales", "TR")
    result = plan_account_update(account, [account], {"enabled": False})
    assert result["ok"] is True
    assert result["market"] == "TR"
    assert result["fields"] == {"启用": "否"}


def test_accounts_sorted_by_role_group_then_username():
    rows = [
        _row("ella", "Ella", "sysadmin"),
        _row("SALES_003", "甲", "sales"),
        _row("Sales", "乙", "sales"),
        _row("sales_002", "丙", "sales"),
        _row("Sales_001", "丁", "admin", "TR"),
        _row("admin_002", "戊", "admin"),
        _row("AAA", "己", "admin"),
        _row("Admin_001", "庚", "admin"),
        _row("Admin_003", "辛", "admin"),
        _row("viewer1", "壬", "viewer"),
    ]
    ordered = sort_accounts(rows)
    groups = []
    for item in ordered:
        role = str(item["role"]).lower()
        group = "admin" if role in ("admin", "viewer") else role
        if not groups or groups[-1] != group:
            groups.append(group)
    assert groups == ["admin", "sales", "sysadmin"]
    admin_names = [item["username"] for item in ordered if str(item["role"]).lower() in ("admin", "viewer")]
    assert admin_names[:3] == ["Admin_001", "admin_002", "Admin_003"]
    assert admin_names.index("Admin_001") < admin_names.index("admin_002")
    assert "Sales_001" in admin_names
    assert admin_names.index("Admin_003") < admin_names.index("Sales_001")
    assert admin_names.index("Admin_003") < admin_names.index("AAA")
    sales_names = [item["username"] for item in ordered if str(item["role"]).lower() == "sales"]
    assert sales_names == ["Sales", "sales_002", "SALES_003"]
    assert "Sales_001" not in sales_names
    assert ordered[-1]["username"] == "ella"
    assert [item["username"] for item in rows][0] == "ella"
    source = open(
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "app", "main.py"),
        encoding="utf-8").read()
    tree = ast.parse(source)
    listed = None
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "api_admin_accounts_list":
            listed = node
    segment = ast.get_source_segment(source, listed)
    assert "sort_accounts" in segment


def test_sales_001_admin_can_save_market():
    account = _row("Sales_001", "甲", "admin")
    saved = plan_account_update(account, [account], {"market": "TR"})
    assert saved["ok"] is True
    assert saved["market"] == "TR"
    assert saved["fields"]["负责市场"] == "TR"
    both = plan_account_update(account, [account], {"market": "MX,TR"})
    assert both["ok"] is True
    assert both["market"] == "TR,MX"
    created = plan_account_create([], "Sales_001", "admin", {})
    assert created["ok"] is True
    assert created["market"] == ""
    assert plan_account_create([], "Sales_001", "sales", {})["market"] == ""
    admin = _row("Admin_001", "乙", "admin")
    saved_admin = plan_account_update(admin, [admin], {"market": "TR"}, actor_role="admin")
    assert saved_admin["ok"] is True
    assert saved_admin["market"] == "TR"
    assert saved_admin["fields"]["负责市场"] == "TR"
    assert market_for_role("admin", "TR", "Admin_001") == "TR"
    assert market_for_role("admin", "TR", "Sales_001") == "TR"
    assert market_for_role("sysadmin", "MX", "Sales_001") == "MX"
    assert market_for_role("admin", "TR", "sales_001") == "TR"
    holder = _row("Sales_001", "甲", "admin", "TR", enabled=False)
    other = plan_account_update(
        _row("Sales_002", "丙", "sales"),
        [holder, _row("Sales_002", "丙", "sales")],
        {"market": "TR"})
    assert other["ok"] is False
    assert other["fields"] == {}
    assert "Sales_001" in other["message"]
    assert "土耳其" in other["message"]
    illegal = plan_account_update(account, [account], {"market": ["TR", "US"]})
    assert illegal["ok"] is False
    assert illegal["fields"] == {}
    renamed = plan_account_update(
        _row("Sales_001", "甲", "admin", "TR"),
        [holder],
        {"name": "新名字", "role": "admin"})
    assert renamed["ok"] is True
    assert renamed["market"] == "TR"
    assert "负责市场" not in renamed["fields"]
    toggled = plan_account_update(
        _row("Sales_001", "甲", "admin", "MX"),
        [_row("Sales_001", "甲", "admin", "MX")],
        {"enabled": False})
    assert toggled["ok"] is True
    assert toggled["market"] == "MX"
    assert toggled["fields"] == {"启用": "否"}
    kept_role = plan_account_update(
        _row("Sales_001", "甲", "admin", "TR"),
        [holder],
        {"role": "sysadmin"})
    assert kept_role["ok"] is True
    assert kept_role["market"] == "TR"
    assert "负责市场" not in kept_role["fields"]


def test_locked_markets_skip_self_and_include_disabled():
    holder = _row("Sales_002", "甲", "sales", "TR")
    other = _row("Sales_004", "丙", "sales")
    assert locked_markets([holder, other], "Sales_004") == ["TR"]
    assert locked_markets([holder, other], "Sales_002") == []
    disabled = _row("Sales_002", "甲", "sales", "TR", enabled=False)
    assert locked_markets([disabled, other], "Sales_004") == ["TR"]
    assert locked_markets([disabled, other], "Sales_002") == []


def test_admin_market_request_is_market_only():
    account = _row("Sales_004", "丙", "sales", "MX")
    only = plan_account_update(account, [account], {"market": "TR"}, actor_role="admin")
    assert only["ok"] is True
    assert only["market"] == "TR"
    assert only["fields"] == {"负责市场": "TR"}
    for extra in ({"role": "sales"}, {"enabled": False}, {"name": "新名字"}, {"password": "secret1"}):
        changes = {"market": "TR"}
        changes.update(extra)
        rejected = plan_account_update(account, [account], changes, actor_role="admin")
        assert rejected["ok"] is False
        assert rejected["fields"] == {}
        assert rejected["market"] == "MX"
    taken = plan_account_update(
        _row("Admin_002", "乙", "admin"),
        [_row("Sales_002", "甲", "sales", "TR", enabled=False), _row("Admin_002", "乙", "admin")],
        {"market": "TR"},
        actor_role="admin")
    assert taken["ok"] is False
    assert taken["fields"] == {}
    assert "土耳其" in taken["message"]
    source = open(
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "app", "main.py"),
        encoding="utf-8").read()
    tree = ast.parse(source)
    update = None
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "api_admin_account_update":
            update = node
    segment = ast.get_source_segment(source, update)
    assert "market_edit_guard" in segment


def test_auto_claim_matches_enabled_market_owner():
    accounts = [
        _row("Sales_002", "甲", "sales", "TR"),
        _row("Sales_003", "乙", "sales", "MX"),
    ]
    assert claim_assignee("直接相关", "Turkey", "高", accounts) == "甲"
    assert claim_assignee("直接相关", "Mexico", "高", accounts) == "乙"
    named = [_row("Sales_002", "", "sales", "TR")]
    assert claim_assignee("直接相关", "Turkey", "高", named) == "Sales_002"
    for level in ("中", "低", "无", "人工确认", "", None):
        assert claim_assignee("直接相关", "Turkey", level, accounts) == ""
    assert claim_assignee("待确认", "Turkey", "高", accounts) == ""
    assert claim_assignee("不相关", "Mexico", "高", accounts) == ""
    assert claim_assignee("直接相关", "Spain", "高", accounts) == ""
    assert claim_assignee("直接相关", "欧洲", "高", accounts) == ""
    assert claim_assignee("直接相关", "阿拉伯语区", "高", accounts) == ""
    assert claim_assignee("直接相关", "东欧区", "高", accounts) == ""
    assert claim_assignee("直接相关", "", "高", accounts) == ""
    assert claim_assignee("直接相关", "未知", "高", accounts) == ""
    disabled = [_row("Sales_002", "甲", "sales", "TR", enabled=False)]
    assert claim_assignee("直接相关", "Turkey", "高", disabled) == ""
    both = [
        _row("Sales_002", "甲", "sales", "TR"),
        _row("Sales_004", "丙", "admin", "TR,MX"),
    ]
    assert claim_assignee("直接相关", "Turkey", "高", both) == ""
    assert claim_assignee("直接相关", "Turkey", "高", accounts, existing_claimer="已有人") == ""


def _lead(verdict, region, confidence, claim="未认领", claimer="", excluded=""):
    return {
        "判型结果": verdict,
        "地区": region,
        "地区置信": confidence,
        "认领状态": claim,
        "认领人": claimer,
        "系统排除": excluded,
    }


def _main_function(name):
    source = open(
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "app", "main.py"),
        encoding="utf-8").read()
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(source, node) or ""
    raise AssertionError(name)


def test_signal_library_follows_enabled_market_owner():
    accounts = [
        _row("Sales_002", "甲", "sales", "TR"),
        _row("Sales_003", "乙", "sales", "MX"),
        _row("yx", "尹雄", "sales", ""),
    ]
    for verdict in ("待确认", "不相关", "直接相关"):
        for level in ("中", "高"):
            turkey = _lead(verdict, "Turkey", level)
            mexico = _lead(verdict, "Mexico", level)
            assert lead_in_signal_library(turkey, accounts, "Sales_002")
            assert not lead_in_signal_library(turkey, accounts, "Sales_003")
            assert not lead_in_signal_library(turkey, accounts, "yx")
            assert not lead_in_region_queue(turkey, accounts)
            assert lead_in_signal_library(mexico, accounts, "Sales_003")
            assert not lead_in_signal_library(mexico, accounts, "yx")
            assert not lead_in_region_queue(mexico, accounts)
    prefixed = _lead("待确认", "其他 - Turkey", "高")
    assert lead_in_signal_library(prefixed, accounts, "Sales_002")
    assert not lead_in_region_queue(prefixed, accounts)
    hyphen_name = _lead("待确认", "Guinea-Bissau", "中")
    assert not lead_in_signal_library(hyphen_name, accounts, "Sales_002")
    assert lead_in_region_queue(hyphen_name, accounts)
    for level in ("低", "无", ""):
        lead = _lead("直接相关", "Turkey", level)
        assert not lead_in_signal_library(lead, accounts, "Sales_002")
        assert not lead_in_signal_library(lead, accounts, "yx")
        assert lead_in_region_queue(lead, accounts)
    for region in ("欧洲", "未知", "", "阿拉伯语区", "东欧区", "其他 - 未知", "其他 - 欧洲"):
        lead = _lead("待确认", region, "高")
        assert not lead_in_signal_library(lead, accounts, "Sales_002")
        assert lead_in_region_queue(lead, accounts)
    for level in ("中", "高"):
        spain = _lead("不相关", "Spain", level)
        assert not lead_in_signal_library(spain, accounts, "Sales_002")
        assert not lead_in_signal_library(spain, accounts, "Sales_003")
        assert not lead_in_signal_library(spain, accounts, "yx")
        assert lead_in_region_queue(spain, accounts)
    disabled = [_row("Sales_002", "甲", "sales", "TR", enabled=False), _row("yx", "尹雄", "sales", "")]
    parked = _lead("直接相关", "Turkey", "高")
    assert not lead_in_signal_library(parked, disabled, "Sales_002")
    assert not lead_in_signal_library(parked, disabled, "yx")
    assert lead_in_region_queue(parked, disabled)
    both = [
        _row("Sales_002", "甲", "sales", "TR"),
        _row("Sales_004", "丙", "admin", "TR,MX"),
        _row("yx", "尹雄", "sales", ""),
    ]
    shared = _lead("待确认", "Turkey", "中")
    assert not lead_in_signal_library(shared, both, "Sales_002")
    assert not lead_in_signal_library(shared, both, "Sales_004")
    assert not lead_in_signal_library(shared, both, "yx")
    assert lead_in_region_queue(shared, both)
    manual = _lead("直接相关", "Mexico", "人工确认")
    assert lead_in_signal_library(manual, accounts, "Sales_003")
    assert not lead_in_signal_library(manual, accounts, "Sales_002")
    assert not lead_in_signal_library(manual, accounts, "yx")
    assert not lead_in_region_queue(manual, accounts)
    confirmed_spain = _lead("待确认", "Spain", "人工确认")
    assert not lead_in_signal_library(confirmed_spain, accounts, "Sales_003")
    assert not lead_in_region_queue(confirmed_spain, accounts)
    claimed = _lead("直接相关", "Turkey", "高", claimer="甲")
    claimed["认领状态"] = "已认领"
    assert not lead_in_signal_library(claimed, accounts, "Sales_002")
    assert not lead_in_region_queue(claimed, accounts)
    excluded = _lead("直接相关", "Turkey", "高", excluded="竞品")
    assert not lead_in_signal_library(excluded, accounts, "Sales_002")
    assert not lead_in_region_queue(excluded, accounts)
    assert region_skips_exclusion("")
    assert region_skips_exclusion("未知")
    assert region_skips_exclusion("其他 - 未知")
    assert region_skips_exclusion("欧洲")
    assert region_skips_exclusion("阿拉伯语区")
    assert region_skips_exclusion("东欧区")
    assert not region_skips_exclusion("Turkey")
    assert not region_skips_exclusion("Spain")
    assert not region_skips_exclusion("其他 - Mexico")
    judge = _main_function("_write_judge_fields")
    assert "_auto_claim_new_judge" not in judge
    assert "认领人" not in judge
    assert "认领状态" not in judge
    assert "反馈结果" not in judge
    assert "lead_visible_in_signal_library" in _main_function("_filter_public_leads")
    public_src = _main_function("api_leads_public")
    assert "has_market" in public_src
    assert 'role in ("sysadmin", "admin")' in public_src
    assert "public_lead_view(ld, accounts, username, role)" in public_src
    queue = _main_function("api_region_queue")
    assert "lead_in_region_queue" in queue
    assert "_reviewer_or_403" in queue
    confirm = _main_function("api_region_confirm")
    assert "该线索地区已有结论" not in confirm
    assert '"认领人": ""' in confirm
    assert '"反馈结果": ""' in confirm
    assert 'updates["地区置信"] = "人工确认"' in _main_function("_restore_valid_lead")
    assert "region_skips_exclusion" in _main_function("_confirm_invalid_lead")
    denial = _main_function("_signal_library_denial")
    assert "该线索不在你的信号库" in denial
    assert "lead_in_signal_library" in denial
    assert "lead_visible_in_signal_library" not in denial
    claim_src = _main_function("api_leads_claim_by_record")
    feedback_src = _main_function("api_lead_feedback")
    assert claim_src.index("_signal_library_denial") < claim_src.index("_claim_lead_if_free")
    assert feedback_src.index("已认领线索不再反馈") < feedback_src.index("_signal_library_denial")
    assert feedback_src.index("_signal_library_denial") < feedback_src.index("_update_leads_record")


def test_file_import_visibility():
    accounts = [
        _row("Sales_002", "甲", "sales", "TR"),
        _row("Sales_003", "乙", "sales", "MX"),
        _row("keeper", "管理员", "admin", ""),
    ]
    sales_import = _lead("直接相关", "Spain", "高")
    sales_import["来源"] = "文件导入"
    sales_import["导入人"] = "Sales_002"
    sales_import["导入归属"] = "Sales_002"
    assert lead_visible_in_signal_library(sales_import, accounts, "Sales_002", "sales")
    assert lead_in_signal_library(sales_import, accounts, "Sales_002", "sales")
    assert not lead_visible_in_signal_library(sales_import, accounts, "Sales_003", "sales")
    assert not lead_in_signal_library(sales_import, accounts, "Sales_003", "sales")
    assert lead_visible_in_signal_library(sales_import, accounts, "keeper", "admin")
    admin_import = _lead("待确认", "Turkey", "高")
    admin_import["来源"] = "文件导入"
    admin_import["导入人"] = "keeper"
    admin_import["导入归属"] = "admin"
    assert lead_visible_in_signal_library(admin_import, accounts, "keeper", "admin")
    assert not lead_visible_in_signal_library(admin_import, accounts, "Sales_002", "sales")
    searched = _lead("直接相关", "Turkey", "高")
    searched["来源"] = "DuckDuckGo搜索"
    assert lead_visible_in_signal_library(searched, accounts, "Sales_002", "sales")
    assert not lead_visible_in_signal_library(searched, accounts, "Sales_003", "sales")
    assert not lead_in_region_queue(sales_import, accounts)


def test_sysadmin_sees_assigned_markets_but_cannot_claim():
    accounts = [
        _row("Sales_002", "甲", "sales", "TR"),
        _row("Sales_003", "乙", "sales", "MX"),
        _row("keeper", "管理员", "admin", ""),
        _row("root", "系统", "sysadmin", ""),
    ]
    turkey = _lead("直接相关", "Turkey", "高")
    mexico = _lead("待确认", "Mexico", "中")
    assert lead_visible_in_signal_library(turkey, accounts, "root", "sysadmin")
    assert lead_visible_in_signal_library(mexico, accounts, "root", "sysadmin")
    assert lead_visible_in_signal_library(turkey, accounts, "Sales_002", "sales")
    assert not lead_visible_in_signal_library(mexico, accounts, "Sales_002", "sales")
    assert lead_visible_in_signal_library(turkey, accounts, "keeper", "admin")
    assert lead_visible_in_signal_library(mexico, accounts, "keeper", "admin")
    spain = _lead("直接相关", "Spain", "高")
    low = _lead("直接相关", "Turkey", "低")
    none = _lead("直接相关", "Turkey", "无")
    blank = _lead("直接相关", "Turkey", "")
    claimed = _lead("直接相关", "Turkey", "高", claimer="甲")
    claimed["认领状态"] = "已认领"
    excluded = _lead("直接相关", "Mexico", "高", excluded="rule:directory")
    for lead in (spain, low, none, blank, claimed, excluded):
        assert not lead_visible_in_signal_library(lead, accounts, "root", "sysadmin")
        assert not lead_in_signal_library(lead, accounts, "root")
    assert not lead_in_signal_library(turkey, accounts, "root")
    owned = [
        _row("Sales_002", "甲", "sales", "TR"),
        _row("root", "系统", "sysadmin", "MX"),
    ]
    assert lead_visible_in_signal_library(turkey, owned, "root", "sysadmin")
    assert lead_visible_in_signal_library(_lead("直接相关", "Mexico", "高"), owned, "root", "sysadmin")
    assert not lead_in_signal_library(turkey, owned, "root")
    assert lead_in_signal_library(_lead("直接相关", "Mexico", "高"), owned, "root")


def test_sysadmin_operable_only_on_owned_market():
    """2026-12-24 语义更新：管理员和系统管理员对全部开放信号可操作（销售离职线索不悬空），
    销售仍只能操作自己负责市场的线索。"""
    accounts = [
        _row("Sales_002", "甲", "sales", "TR"),
        _row("root", "系统", "sysadmin", "MX"),
    ]
    turkey = _lead("直接相关", "Turkey", "高")
    mexico = _lead("直接相关", "Mexico", "高")
    assert lead_visible_in_signal_library(turkey, accounts, "root", "sysadmin")
    assert lead_visible_in_signal_library(mexico, accounts, "root", "sysadmin")
    turkey_view = public_lead_view(turkey, accounts, "root", "sysadmin")
    mexico_view = public_lead_view(mexico, accounts, "root", "sysadmin")
    # sysadmin 全市场可操作
    assert turkey_view["可操作"] is True
    assert mexico_view["可操作"] is True
    assert "可操作" not in turkey
    sales_view = public_lead_view(turkey, accounts, "Sales_002")
    assert sales_view["可操作"] is True
    public_src = _main_function("api_leads_public")
    assert "public_lead_view" in public_src
    assert "lead_in_signal_library" in _main_function("_signal_library_denial")
    page = open(
        os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                     "frontend", "sales.html"),
        encoding="utf-8").read()
    mirror = open(
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "frontend", "sales.html"),
        encoding="utf-8").read()
    assert page == mirror
    assert "查看各市场待认领客户。你负责的市场可以认领、无效和存疑，其他市场只供查看。" in page
    assert "可以查看各市场待认领客户，并可以认领、无效和存疑。" in page
    assert "系统自动分配你负责市场里的待认领客户" in page
    assert "认领、无效和存疑仍由负责该市场的账号操作。" not in page
    assert "ld['可操作']" in page
    assert "!(currentUser&&currentUser.role==='sysadmin')" not in page


def test_admin_sees_and_operates_assigned_markets():
    accounts = [
        _row("Sales_002", "甲", "sales", "TR"),
        _row("Sales_003", "乙", "sales", "MX"),
        _row("keeper", "管理员", "admin", ""),
        _row("root", "系统", "sysadmin", ""),
    ]
    turkey = _lead("直接相关", "Turkey", "高")
    mexico = _lead("待确认", "Mexico", "中")
    assert lead_visible_in_signal_library(turkey, accounts, "keeper", "admin")
    assert lead_visible_in_signal_library(mexico, accounts, "keeper", "admin")
    assert lead_in_signal_library(turkey, accounts, "keeper", "admin")
    assert lead_in_signal_library(mexico, accounts, "keeper", "admin")
    turkey_view = public_lead_view(turkey, accounts, "keeper", "admin")
    mexico_view = public_lead_view(mexico, accounts, "keeper", "admin")
    assert turkey_view["可操作"] is True
    assert mexico_view["可操作"] is True
    # keeper 不传 role（空角色）不可操作；sysadmin 无负责市场也可操作（2026-12-24 新语义）
    assert not lead_in_signal_library(turkey, accounts, "keeper")
    assert public_lead_view(turkey, accounts, "root", "sysadmin")["可操作"] is True
    assert public_lead_view(turkey, accounts, "Sales_002", "sales")["可操作"] is True
    assert not lead_visible_in_signal_library(mexico, accounts, "Sales_002", "sales")
    spain = _lead("直接相关", "Spain", "高")
    claimed = _lead("直接相关", "Turkey", "高", claimer="甲")
    claimed["认领状态"] = "已认领"
    assert not lead_visible_in_signal_library(spain, accounts, "keeper", "admin")
    assert not lead_in_signal_library(spain, accounts, "keeper", "admin")
    assert not lead_in_signal_library(claimed, accounts, "keeper", "admin")
    denial = _main_function("_signal_library_denial")
    assert "canonical_role" in denial
    assert 'lead_in_signal_library(_lead_market_view(fields), accounts, username, role)' in denial


def test_role_change_keeps_market():
    account = _row("Sales_002", "甲", "sales", "TR")
    result = plan_account_update(account, [account], {"role": "admin"})
    assert result["ok"] is True
    assert result["market"] == "TR"
    assert "负责市场" not in result["fields"]
    assert result["fields"]["角色"] == "admin"



def test_region_chinese_and_city_suffix_map_to_market():
    """地区写中文（土耳其/墨西哥）或带城市后缀时，信号库归属与可操作性不受写法影响。"""
    from app.account_market import country_of_region
    accounts = [
        _row("Sales_002", "甲", "sales", "TR"),
        _row("root", "系统", "sysadmin", "MX"),
    ]
    # 纯中文写法与「国家 - 城市」写法都归一到标准国名
    assert country_of_region("土耳其") == "Turkey"
    assert country_of_region("墨西哥") == "Mexico"
    assert country_of_region("土耳其 - 伊斯坦布尔") == "Turkey"
    assert country_of_region("Turkey - Istanbul") == "Turkey"
    assert country_of_region("其他 - 土耳其") == "Turkey"
    assert country_of_region("其他 - 未知") == "未知"
    # 中等置信 + 中文地区：TR 负责人可见可操作，与英文写法一致
    for region in ("土耳其", "Turkey", "土耳其 - 伊斯坦布尔"):
        lead_cn = _lead("直接相关", region, "中")
        assert lead_visible_in_signal_library(lead_cn, accounts, "Sales_002", "sales")
        assert lead_in_signal_library(lead_cn, accounts, "Sales_002", "sales")
    # 墨西哥中文写法由 MX 负责人可操作
    lead_mx_cn = _lead("直接相关", "墨西哥", "中")
    assert lead_in_signal_library(lead_mx_cn, accounts, "root", "sysadmin")
    assert not lead_in_signal_library(lead_mx_cn, accounts, "Sales_002", "sales")


if __name__ == "__main__":
    test_fill_empty_sales_by_username()
    test_non_sales_sales_002_does_not_get_tr()
    test_create_sales_002_without_market_gets_tr()
    test_read_does_not_change_existing_accounts()
    test_existing_market_not_overwritten()
    test_admin_and_sysadmin_can_save_market()
    test_one_sales_can_hold_both_markets()
    test_second_sales_cannot_take_occupied_market()
    test_market_order_and_illegal_list()
    test_illegal_market_rejected()
    test_rename_does_not_change_market()
    test_enabled_only_does_not_clear_market()
    test_accounts_sorted_by_role_group_then_username()
    test_sales_001_admin_can_save_market()
    test_locked_markets_skip_self_and_include_disabled()
    test_admin_market_request_is_market_only()
    test_auto_claim_matches_enabled_market_owner()
    test_signal_library_follows_enabled_market_owner()
    test_sysadmin_sees_assigned_markets_but_cannot_claim()
    test_sysadmin_operable_only_on_owned_market()
    test_admin_sees_and_operates_assigned_markets()
    test_role_change_keeps_market()
    test_file_import_visibility()
    test_region_chinese_and_city_suffix_map_to_market()
    print("ok")
