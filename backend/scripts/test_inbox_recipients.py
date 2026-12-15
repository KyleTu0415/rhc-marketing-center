"""用假信头验证收件人整理。不连接 IMAP，不访问飞书，不发信。"""

import sys
from email.message import EmailMessage
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.mail_address import (  # noqa: E402
    associate_by_sender,
    inbox_recipient_field,
    known_message_plan,
    mail_visible,
    outbound_stored_recipient,
)

BOUND = "me@rhcmed.com"


def check(name, ok):
    if not ok:
        raise SystemExit("FAIL " + name)
    print("PASS", name)


def headers(to_value, cc_value):
    msg = EmailMessage()
    if to_value:
        msg["To"] = to_value
    if cc_value:
        msg["Cc"] = cc_value
    return msg.get_all("To"), msg.get_all("Cc")


def test_cc_and_inbox():
    to_headers, cc_headers = headers(
        "Buyer <Buyer@Clinic.com>",
        "Sales <Me@Rhcmed.com>, Buyer <buyer@clinic.com>",
    )
    field = inbox_recipient_field(to_headers, cc_headers, "Me@Rhcmed.com")
    parts = field.split(",")
    check("cc-has-bound", BOUND in parts and "buyer@clinic.com" in parts)
    check("cc-deduped", parts.count("buyer@clinic.com") == 1 and parts.count(BOUND) == 1)
    check("cc-visible", mail_visible("buyer@clinic.com", field, BOUND) is True)
    check("comma-cn", mail_visible("buyer@clinic.com", "buyer@clinic.com，" + BOUND, BOUND) is True)
    check("comma-en", mail_visible("buyer@clinic.com", "buyer@clinic.com," + BOUND, BOUND) is True)


def test_inbox_without_header():
    field = inbox_recipient_field(
        ["Other <other@clinic.com>"],
        [],
        BOUND,
    )
    check("inbox-forced", field == "other@clinic.com," + BOUND)
    check("inbox-visible", mail_visible("other@clinic.com", field, BOUND) is True)


def test_sender_is_bound():
    check(
        "sender-visible",
        mail_visible(BOUND, "other@clinic.com", BOUND) is True,
    )


def test_existing_message_patches_recipient_only():
    prior = {
        "record_id": "rec1",
        "message_id": "<m@clinic.com>",
        "direction": "收件",
        "status": "已收件",
        "to": "other@clinic.com",
        "lead_id": "L1",
        "customer_id": "C1",
    }
    plan = known_message_plan(prior, BOUND)
    check("no-insert", plan["create"] is False)
    check("direction-unchanged", plan["direction"] == "收件")
    check("status-unchanged", plan["status"] == "已收件")
    update = plan["update"]
    check("patch-only-recipient", list(update.keys()) == ["收件人邮箱"])
    check("patch-adds-bound", update["收件人邮箱"] == "other@clinic.com," + BOUND)
    again = known_message_plan(
        {**prior, "to": update["收件人邮箱"]},
        "Me@Rhcmed.com",
    )
    check("second-pass-no-write", again["update"] is None and again["create"] is False)
    check("chinese-comma-already", known_message_plan(
        {**prior, "to": "other@clinic.com，" + BOUND}, BOUND)["update"] is None)


def test_cc_does_not_associate_and_send_keeps_primary():
    lead_id, customer_id = associate_by_sender(
        "buyer@clinic.com",
        {BOUND: "L-bound"},
        {BOUND: "C-bound"},
    )
    check("cc-not-linked", lead_id == "" and customer_id == "")
    linked_lead, linked_customer = associate_by_sender(
        "Buyer@Clinic.com",
        {"buyer@clinic.com": "L9"},
        {},
    )
    check("sender-linked", linked_lead == "L9" and linked_customer == "")
    stored = outbound_stored_recipient("buyer@clinic.com", BOUND + ",other@clinic.com")
    check("send-primary-only", stored == "buyer@clinic.com" and BOUND not in stored)


if __name__ == "__main__":
    test_cc_and_inbox()
    test_inbox_without_header()
    test_sender_is_bound()
    test_existing_message_patches_recipient_only()
    test_cc_does_not_associate_and_send_keeps_primary()
    print("ALL PASS")
