"""用假数据验证客户来信回复草稿。不访问 OpenAI、飞书、IMAP 或 SerpAPI。"""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.mail_draft import DraftError, prefer_reply_party, prepare_reply_draft  # noqa: E402

V5 = {
    "product_model": "V5 Plus",
    "animal_weight_range": "200g - 160kg",
    "screen": "12.1-inch",
    "tidal_volume": "2ml - 1600ml",
    "certifications": "",
    "driving_mechanism": "turbine",
}
M800 = {
    "product_model": "M800",
    "animal_weight_range": "5kg - 1800kg",
    "screen": "15.6-inch",
    "tidal_volume": "50ml - 19L",
    "certifications": "",
}
V5_SHORT = {
    "product_model": "V5",
    "tidal_volume": "9ml - 9ml",
    "certifications": "",
}
PRODUCTS = [V5_SHORT, M800, V5]
LETTER = (
    "Hello, we want the V5 Plus.\n"
    "What is the price, the lead time, and the stock?\n"
    "Do you have CE?"
)


def check(name, ok):
    if not ok:
        raise SystemExit("FAIL " + name)
    print("PASS", name)


def _mail(**kwargs):
    base = {
        "record_id": "m1",
        "direction": "收件",
        "from": "buyer@clinic.com",
        "lead_id": "L1",
        "customer_id": "c1",
        "body": LETTER,
        "summary": "",
    }
    base.update(kwargs)
    return base


def _draft(**kwargs):
    mail = kwargs.pop("mail", None) or _mail()
    return prepare_reply_draft(
        mail=mail,
        products=kwargs.pop("products", PRODUCTS),
        customer_name=kwargs.pop("customer_name", "Acme Vet"),
        country=kwargs.pop("country", "Turkey"),
        is_admin=kwargs.pop("is_admin", False),
        is_claimer=kwargs.pop("is_claimer", True),
    )


def _raises(mail, status, text, **kwargs):
    try:
        _draft(mail=mail, **kwargs)
    except DraftError as exc:
        check(text, exc.status == status and text in exc.message)
        return
    raise SystemExit("FAIL " + text)


def test_rejected():
    _raises(_mail(lead_id="", customer_id="", body="Hello"), 400, "这封信不能生成回复")
    _raises(_mail(**{"from": "team@rhcmed.com", "body": "Hello"}), 400, "这封信不能生成回复")
    _raises(_mail(**{"from": "Team <sales@RHCMed.com>", "body": "Hello"}), 400, "这封信不能生成回复")
    _raises(_mail(body="  ", summary="  "), 400, "这封信没有正文")


def test_named_model_only():
    plan = _draft()
    body = plan["body"]
    models = [item["product_model"] for item in plan["facts"]["products"]]
    check("named-model", models == ["V5 Plus"])
    check("named-spec", "200g - 160kg" in body and "12.1-inch" in body and "2ml - 1600ml" in body)
    check("unnamed-absent", "M800" not in body and "1800kg" not in body and "9ml - 9ml" not in body)
    check("no-cert-words", re.search(r"\bCE\b", body) is None and re.search(r"\bISO\b", body) is None)
    check("cert-missing", "认证" in plan["missing"])
    check("no-invented-trade", "价格" in plan["missing"] and "交期" in plan["missing"] and "库存" in plan["missing"])
    check("says-not-provided", "Not in the product data. Please add this before sending." in body)
    check("no-fake-price", "5000" not in body and "FOB" not in body and "30%" not in body)
    check("inquiry-text", plan["inquiry_text"] == LETTER)
    bare = _draft(mail=_mail(body="Please reply when you can."))
    check("no-model-no-catalog", bare["facts"]["products"] == [] and "V5 Plus" not in bare["body"] and "M800" not in bare["body"])


def test_summary_and_access():
    plan = _draft(mail=_mail(body="", summary="Please quote the V5 Plus."))
    check("summary-used", plan["inquiry_text"] == "Please quote the V5 Plus.")
    check("summary-missing-full", "正文全文" in plan["missing"])
    check("summary-spec", "200g - 160kg" in plan["body"] and "M800" not in plan["body"])
    _raises(_mail(), 403, "仅该线索的认领人或管理员可生成草稿", is_claimer=False, is_admin=False)
    allowed = _draft(mail=_mail(), is_claimer=False, is_admin=True)
    check("admin-allowed", "200g - 160kg" in allowed["body"])


def test_party():
    name, country = prefer_reply_party("线索公司", "Turkey", "档案客户", "Germany")
    check("party-lead-first", name == "线索公司" and country == "Turkey")
    name, country = prefer_reply_party("", "", "档案客户", "Germany")
    check("party-customer-fallback", name == "档案客户" and country == "Germany")
    name, country = prefer_reply_party("线索公司", "", "档案客户", "Germany")
    check("party-country-fallback", name == "线索公司" and country == "Germany")


if __name__ == "__main__":
    test_rejected()
    test_named_model_only()
    test_summary_and_access()
    test_party()
    print("ALL PASS")
