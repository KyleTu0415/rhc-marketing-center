"""多值联系方式的离线核对。不连飞书，不访问外网，不发信。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.mail_address import (  # noqa: E402
    associate_by_sender,
    customer_email_from_lead,
    index_contact_emails,
    matching_customer,
)


def check(name, ok):
    if not ok:
        raise SystemExit("FAIL " + name)
    print("PASS", name)


def test_second_address_reply_associates():
    leads = [{
        "record_id": "L-multi",
        "联系邮箱": "one@clinic.com; two@clinic.com",
    }]
    index = index_contact_emails(leads, "联系邮箱")
    first_lead, first_customer = associate_by_sender(
        "one@clinic.com", index, {})
    second_lead, second_customer = associate_by_sender(
        "Two@Clinic.com", index, {})
    check("first-address-linked", first_lead == "L-multi" and first_customer == "")
    check("second-address-linked", second_lead == "L-multi" and second_customer == "")
    other_lead, other_customer = associate_by_sender(
        "other@clinic.com", index, {})
    check("unknown-sender-unlinked", other_lead == "" and other_customer == "")


def test_shared_email_does_not_create_customer():
    lead = {"联系邮箱": "one@clinic.com; two@clinic.com", "公司机构": "Clinic"}
    customers = [{
        "record_id": "C-exist",
        "email": "two@clinic.com; other@clinic.com",
    }]
    hit = matching_customer(customer_email_from_lead(lead), customers)
    check("shared-email-existing", bool(hit) and hit.get("record_id") == "C-exist")
    miss = matching_customer("fresh@clinic.com", customers)
    check("new-email-creates", miss is None)
    check(
        "store-full-multi-email",
        customer_email_from_lead(lead) == "one@clinic.com; two@clinic.com",
    )
    single = matching_customer(
        "two@clinic.com",
        [{"record_id": "C-one", "email": "two@clinic.com"}],
    )
    check("single-email-still-matches", bool(single) and single.get("record_id") == "C-one")


if __name__ == "__main__":
    test_second_address_reply_associates()
    test_shared_email_does_not_create_customer()
    print("ALL PASS")
