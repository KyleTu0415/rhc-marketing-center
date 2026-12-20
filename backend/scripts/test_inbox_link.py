"""收件箱手动关联、保存后自动识别和无关邮件清理。不连飞书，不连 IMAP，不发信。"""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.inbox_ops import (  # noqa: E402
    append_contact_email,
    cleanup_candidates,
    link_decision,
    mail_kind,
    reidentify_decision,
    reidentify_saved_mails,
    remember_message_id,
    should_skip_sync,
    unrelated_expired,
)
from app.mail_address import associate_by_sender, index_contact_emails  # noqa: E402

CST = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=CST)
BOUND = "me@rhcmed.com"


def check(name, ok):
    if not ok:
        raise SystemExit("FAIL " + name)
    print("PASS", name)


def _mail(**kwargs):
    base = {
        "record_id": "m1",
        "direction": "收件",
        "from": "buyer@clinic.com",
        "to": BOUND,
        "lead_id": "",
        "customer_id": "",
        "subject": "Need a quote",
        "time": "2026-12-18 09:00:00",
        "message_id": "<m1@clinic.com>",
    }
    base.update(kwargs)
    return base


def _lead(**kwargs):
    base = {
        "record_id": "L1",
        "状态": "跟进中",
        "认领状态": "已认领",
        "认领人": "Sales",
        "联系邮箱": "old@clinic.com",
        "公司机构": "Acme Vet",
    }
    base.update(kwargs)
    return base


def _customer(**kwargs):
    base = {
        "record_id": "C1",
        "客户名称": "Archive Vet",
        "邮箱": "archive@clinic.com",
    }
    base.update(kwargs)
    return base


def test_link_and_email():
    lead = _lead()
    plan = link_decision(
        mail=_mail(),
        address=BOUND,
        role="sales",
        user_name="Sales",
        lead=lead,
        leads=[lead],
        customers=[],
    )
    check("link-ok", plan["ok"] is True and plan["lead_id"] == "L1")
    check("link-adds-email", plan["email_changed"] is True and plan["email_value"] == "old@clinic.com; buyer@clinic.com")
    same = link_decision(
        mail=_mail(),
        address=BOUND,
        role="sales",
        user_name="Sales",
        lead=_lead(**{"联系邮箱": "old@clinic.com; buyer@clinic.com"}),
        leads=[_lead(**{"联系邮箱": "old@clinic.com; buyer@clinic.com"})],
        customers=[],
    )
    check("link-no-dup", same["ok"] is True and same["email_changed"] is False)
    packed, changed = append_contact_email("old@clinic.com; buyer@clinic.com", "Buyer@Clinic.com")
    check("append-casefold", changed is False and packed == "old@clinic.com; buyer@clinic.com")

    archive = link_decision(
        mail=_mail(),
        address=BOUND,
        role="sales",
        user_name="Sales",
        customer=_customer(),
        leads=[],
        customers=[_customer()],
    )
    check("link-customer-archive", archive["ok"] is True and archive["customer_id"] == "C1")
    check("link-customer-email", archive["email_field"] == "邮箱" and archive["email_value"] == "archive@clinic.com; buyer@clinic.com")


def test_link_rejects():
    other = _lead(record_id="L2", **{"联系邮箱": "buyer@clinic.com", "公司机构": "Other Vet"})
    taken = link_decision(
        mail=_mail(),
        address=BOUND,
        role="sales",
        user_name="Sales",
        lead=_lead(),
        leads=[_lead(), other],
        customers=[],
    )
    check("link-email-taken", taken["ok"] is False and taken["message"] == "这个邮箱已属于其他客户")

    internal = link_decision(
        mail=_mail(**{"from": "ella@rhcmed.com"}),
        address=BOUND,
        role="sales",
        user_name="Sales",
        lead=_lead(),
        leads=[_lead()],
        customers=[],
    )
    check("internal-no-link", internal["ok"] is False and mail_kind(_mail(**{"from": "ella@rhcmed.com"})) == "internal")

    bad = link_decision(
        mail=_mail(**{"from": "not-an-email"}),
        address=BOUND,
        role="sales",
        user_name="Sales",
        lead=_lead(),
        leads=[_lead()],
        customers=[],
    )
    check("bad-email", bad["message"] == "联系邮箱格式不正确，请检查")

    hidden = link_decision(
        mail=_mail(**{"to": "other@rhcmed.com"}),
        address=BOUND,
        role="sales",
        user_name="Sales",
        lead=_lead(),
        leads=[_lead()],
        customers=[],
    )
    check("hidden-mail", hidden["message"] == "邮件不存在")

    reply = link_decision(
        mail=_mail(subject="Re: Need a quote"),
        address=BOUND,
        role="sales",
        user_name="Sales",
        lead=_lead(),
        leads=[_lead()],
        customers=[],
    )
    check("re-marks-reply", reply["ok"] is True and reply["mark_reply"] is True)


def test_reidentify():
    mail = _mail()
    empty_leads = index_contact_emails([_lead()], "联系邮箱")
    first = reidentify_decision(mail, BOUND, empty_leads, {})
    check("reidentify-still-unrelated", first["process"] is True and first["linked"] is False)

    updated = _lead(**{"联系邮箱": "old@clinic.com; buyer@clinic.com"})
    lead_index = index_contact_emails([updated], "联系邮箱")
    second = reidentify_decision(mail, BOUND, lead_index, {})
    check("reidentify-links", second["linked"] is True and second["lead_id"] == "L1")

    linked_mail = _mail(lead_id="L1")
    skipped = reidentify_decision(linked_mail, BOUND, lead_index, {})
    check("reidentify-skips-linked", skipped["process"] is False)

    internal = reidentify_decision(_mail(**{"from": "ella@rhcmed.com"}), BOUND, lead_index, {})
    check("reidentify-skips-internal", internal["process"] is False)

    sender_lead, sender_cust = associate_by_sender("buyer@clinic.com", lead_index, {})
    check("same-match-rule", sender_lead == "L1" and sender_cust == "")


def test_save_then_identify():
    unrelated = _mail()
    other = _mail(record_id="m2", message_id="<m2@clinic.com>", **{"from": "other@clinic.com"})
    linked_mail = _mail(record_id="m3", lead_id="L9", message_id="<m3@clinic.com>")
    internal = _mail(record_id="m4", message_id="<m4@clinic.com>", **{"from": "ella@rhcmed.com"})
    before = index_contact_emails([_lead()], "联系邮箱")
    idle = reidentify_saved_mails([unrelated, other, linked_mail, internal], BOUND, before, {})
    check("save-no-new-link", idle["linked"] == 0)
    check("save-no-new-keeps-unrelated", mail_kind(idle["mails"][0]) == "unrelated")

    saved = _lead(**{"联系邮箱": "old@clinic.com; buyer@clinic.com"})
    after = index_contact_emails([saved], "联系邮箱")
    linked = reidentify_saved_mails([unrelated, other, linked_mail, internal], BOUND, after, {})
    check("save-email-links", linked["linked"] == 1 and linked["mails"][0]["lead_id"] == "L1")
    check("save-email-other-stays", mail_kind(linked["mails"][1]) == "unrelated")
    check("save-keeps-linked", linked["mails"][2]["lead_id"] == "L9" and mail_kind(linked["mails"][2]) == "customer")
    check("save-keeps-internal", mail_kind(linked["mails"][3]) == "internal" and not linked["mails"][3].get("lead_id"))

    archive = index_contact_emails([_customer(**{"邮箱": "buyer@clinic.com"})], "邮箱")
    archived = reidentify_saved_mails([unrelated], BOUND, {}, archive)
    check("save-archive-links", archived["linked"] == 1 and archived["mails"][0]["customer_id"] == "C1")


def test_cleanup_and_skip():
    old_unrelated = _mail(record_id="old-u", time="2026-12-05 12:00:00", message_id="<old-u@clinic.com>")
    fresh_unrelated = _mail(record_id="new-u", time="2026-12-10 12:00:00", message_id="<new-u@clinic.com>")
    old_customer = _mail(record_id="old-c", lead_id="L1", time="2026-12-01 12:00:00")
    old_internal = _mail(record_id="old-i", **{"from": "ella@rhcmed.com", "time": "2026-12-01 12:00:00"})
    gone = cleanup_candidates([old_unrelated, fresh_unrelated, old_customer, old_internal], NOW)
    ids = [item["record_id"] for item in gone]
    check("cleanup-old-unrelated", ids == ["old-u"])
    check("keep-fresh-unrelated", unrelated_expired(fresh_unrelated, NOW) is False)
    check("keep-old-customer", unrelated_expired(old_customer, NOW) is False)
    check("keep-old-internal", unrelated_expired(old_internal, NOW) is False)

    deleted = remember_message_id([], "<old-u@clinic.com>")
    check("skip-deleted-id", should_skip_sync("<old-u@clinic.com>", [], deleted) is True)
    check("skip-existing-id", should_skip_sync("<m1@clinic.com>", ["<m1@clinic.com>"], []) is True)
    check("keep-new-id", should_skip_sync("<fresh@clinic.com>", ["<m1@clinic.com>"], deleted) is False)


if __name__ == "__main__":
    test_link_and_email()
    test_link_rejects()
    test_reidentify()
    test_save_then_identify()
    test_cleanup_and_skip()
    print("ALL PASS")
