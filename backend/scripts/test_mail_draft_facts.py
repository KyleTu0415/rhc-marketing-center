"""用假数据验证邮件草稿的事实组装。不访问 OpenAI、飞书或 SerpAPI。"""

import re
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.mail_draft import (  # noqa: E402
    DraftError,
    apply_model_text,
    english_word_count,
    lead_access_denied,
    prepare_draft,
)

TODAY = date(2026, 12, 15)
PRODUCT = {
    "product_model": "V5 Plus",
    "product_name": "V5 Plus 兽用麻醉",
    "animal_weight_range": "200g - 160kg",
    "screen": "12.1-inch",
    "tidal_volume": "2ml - 1600ml",
    "certifications": "",
    "driving_mechanism": "turbine",
    "main_selling_point": "旗舰工作站",
    "product_image_url": "https://example.com/v5.jpg",
    "price_tier": "高",
}
ORDERS = [
    {
        "pi_no": "SO-NEW",
        "customer_id": "c1",
        "customer_name": "Acme",
        "amount": "99999",
        "currency": "EUR",
        "status": "已取消",
        "products": "X35VET",
        "note": "FOB Shanghai, T/T 30% deposit, valid for 15 days",
        "created_at": "2026-12-10",
    },
    {
        "pi_no": "SO-88",
        "customer_id": "c1",
        "customer_name": "Acme",
        "amount": "12800",
        "currency": "USD",
        "status": "已发送",
        "products": "V5 Plus x 1",
        "note": "请确认型号",
        "created_at": "2026-12-01",
    },
]


def check(name, ok):
    if not ok:
        raise SystemExit("FAIL " + name)
    print("PASS", name)


def test_inquiry_requires_text():
    try:
        prepare_draft(draft_type="inquiry", inquiry_text="  ")
    except DraftError as exc:
        check("inquiry-400", exc.status == 400 and "请先填写客户沟通内容" not in exc.message)
        check("inquiry-empty-letter", "来信正文为空" in exc.message)
        return
    raise SystemExit("FAIL inquiry-400")


def test_empty_certification_is_not_invented():
    plan = prepare_draft(
        draft_type="development",
        customer_name="Acme Vet",
        country="Turkey",
        product_models=["V5 Plus"],
        products=[PRODUCT],
        style_text="Add a CE and ISO certificate, a customer case, a stock offer, and a 30% promotion.",
        rule_text="主动附上认证与图片，并写上 FOB。",
        today=TODAY,
    )
    body = plan["body"]
    facts = plan["facts"]
    check("cert-empty", facts["products"][0]["certifications"] == "")
    check("cert-no-ce", re.search(r"\bCE\b", body) is None and re.search(r"\bISO\b", body) is None)
    check("no-attached", "attached" not in body.lower() and "https://example.com" not in body)
    check("no-model-pitch", "V5 Plus" not in body and "200g - 160kg" not in body and "12.1-inch" not in body and "2ml - 1600ml" not in body)
    check("no-chinese-body", re.search(r"[\u3400-\u9fff]", body) is None)
    check("style-not-fact", "promotion" not in body.lower() and "30%" not in body and "style_text" not in facts)
    check("has-image-flag", facts["products"][0]["has_image"] is True and "price_tier" not in facts["products"][0])
    words = english_word_count(body)
    print("development words", words)
    check("about-120-words", 90 <= words <= 160)
    check("one-cta", body.count("Reply to this message") == 1)
    check("prompt-brief", "材料包" in plan["prompt"] and "一律不写" in plan["prompt"] and "主动附上认证与图片" in plan["prompt"])
    bare = prepare_draft(
        draft_type="development",
        customer_name="Acme Vet",
        country="Turkey",
        product_models=[],
        products=[PRODUCT],
        today=TODAY,
    )
    check("no-unselected-product", "V5 Plus" not in bare["body"] and bare["facts"]["products"] == [])
    asked = prepare_draft(
        draft_type="inquiry",
        customer_name="Acme Vet",
        product_models=["V5 Plus"],
        products=[PRODUCT],
        inquiry_text="Do you have CE certification?\nWhat is the tidal volume?\nWhat is the price?",
        today=TODAY,
    )
    check("inquiry-answers-tidal", "2ml - 1600ml" in asked["body"])
    check("inquiry-no-ce", re.search(r"\bCE\b", asked["body"]) is None and re.search(r"\bISO\b", asked["body"]) is None)
    check("inquiry-missing", "认证" in asked["missing"] and "资料未提供" in asked["missing"])


def test_followup_days():
    plan = prepare_draft(
        draft_type="followup",
        customer_name="Acme Vet",
        lead_id="L1",
        today=TODAY,
        outreach=[
            {
                "lead_record_id": "L1",
                "status": "成功",
                "subject": "First note",
                "body": "Hello from RHC Medical.",
                "sent_at": "2026-12-08 09:00:00",
            },
            {
                "lead_record_id": "L1",
                "status": "失败",
                "subject": "Ignore me",
                "body": "We quoted you.",
                "sent_at": "2026-12-14 09:00:00",
            },
        ],
        mails=[
            {
                "lead_id": "L1",
                "direction": "收件",
                "status": "已回复",
                "subject": "Inbound",
                "body": "thanks",
                "time": "2026-12-14 12:00:00",
            }
        ],
    )
    check("followup-days", plan["facts"]["days_since"] == 7)
    check("followup-subject", plan["facts"]["previous"]["subject"] == "First note")
    check("followup-ask", "additional specifications" in plan["body"])
    check(
        "followup-not-other-bucket",
        "whether you received it" not in plan["body"]
        and "still need this quotation" not in plan["body"]
        and "Ignore me" not in plan["body"],
    )
    none = prepare_draft(
        draft_type="followup",
        customer_name="Acme Vet",
        lead_id="L1",
        today=TODAY,
        outreach=[],
        mails=[],
    )
    check("followup-missing-previous", "上一封已发邮件" in none["missing"])
    lowered = none["body"].lower()
    check(
        "followup-no-prior-claim",
        "quotation" not in lowered and "we sent" not in lowered and "emailed" not in lowered,
    )


def test_quotation_gaps():
    quoted = prepare_draft(
        draft_type="quotation",
        customer_name="Acme",
        customer_id="c1",
        orders=ORDERS,
        today=TODAY,
    )
    body = quoted["body"]
    missing = quoted["missing"]
    check("quote-order", "SO-88" in body and "12800" in body and "USD" in body and "V5 Plus x 1" in body)
    check("quote-skips-cancelled", "SO-NEW" not in body and "99999" not in body and "FOB" not in body)
    check("quote-no-invented-terms", "CIF" not in body and "T/T" not in body and "30%" not in body and "15 day" not in body.lower())
    check("quote-missing-terms", all(label in missing for label in ("贸易条款", "付款方式", "有效期")))
    check("quote-found-amount", "PI编号" not in missing and "金额" not in missing and "币种" not in missing)
    check("quote-no-chinese", re.search(r"[\u3400-\u9fff]", body) is None)
    empty = prepare_draft(
        draft_type="quotation",
        customer_name="Acme",
        customer_id="c-missing",
        orders=ORDERS,
        today=TODAY,
    )
    check(
        "no-pi-missing",
        all(label in empty["missing"] for label in ("PI编号", "金额", "币种")),
    )
    check(
        "no-pi-body",
        "SO-88" not in empty["body"]
        and "12800" not in empty["body"]
        and re.search(r"\bPI[-–—\s]*\d", empty["body"]) is None,
    )


def test_guard_and_access():
    facts = {"products": [{"certifications": ""}], "order": None, "previous": None}
    cleaned = apply_model_text(
        "Subject: CE certificate and PI-100\n\n"
        "This model is CE and ISO certified.\n"
        "Weight 200g - 160kg.\n"
        "FOB Shanghai. Payment by T/T and 30% deposit, valid 15 days.\n"
        "The file is attached. Price 5000 USD.\n\n"
        "Sales Team, RHC Medical\n",
        facts,
    )
    body = cleaned["body"]
    check("guard-keeps-spec", "200g - 160kg" in body)
    check(
        "guard-strips",
        re.search(r"\bCE\b", body) is None
        and re.search(r"\bISO\b", body) is None
        and "FOB" not in body
        and "T/T" not in body
        and "attached" not in body.lower()
        and "5000" not in body
        and "PI-100" not in cleaned["subject"]
        and "PI-100" not in body,
    )
    check("access-open", lead_access_denied(lead_id="", is_admin=False, is_claimer=False) is False)
    check("access-claimer", lead_access_denied(lead_id="L1", is_admin=False, is_claimer=True) is False)
    check("access-admin", lead_access_denied(lead_id="L1", is_admin=True, is_claimer=False) is False)
    check("access-deny", lead_access_denied(lead_id="L1", is_admin=False, is_claimer=False) is True)


if __name__ == "__main__":
    test_inquiry_requires_text()
    test_empty_certification_is_not_invented()
    test_followup_days()
    test_quotation_gaps()
    test_guard_and_access()
    print("ALL PASS")
