"""用假数据验证客户来信回复草稿。不访问 OpenAI、飞书、IMAP 或 SerpAPI。"""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.mail_draft import (  # noqa: E402
    DraftError,
    finalize_reply_body,
    list_inquiry_questions,
    pdf_plain_text,
    pi_amount_total,
    prefer_reply_party,
    normalize_pi,
    pi_line_amount,
    next_pi_no,
    prepare_pi_draft,
    prepare_reply_draft,
    render_confirmed_pi,
    render_confirmed_pi_pdf,
    usd_amount_words,
)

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
    check("greeting", body.startswith("Dear Acme Vet,") and "Thank you for your message." in body)
    check("rewritten-price", "Regarding the pricing you asked about:" in body)
    check("listed-lead-stock", "Concerning delivery:" in body and "On the stock position:" in body)
    check("next-step", "Please tell us which point you want to confirm next." in body and body.strip().endswith("Sales Team, RHC Medical"))
    check("unnamed-absent", "M800" not in body and "1800kg" not in body and "9ml - 9ml" not in body)
    check("no-cert-words", re.search(r"\bCE\b", body) is None and re.search(r"\bISO\b", body) is None)
    check("cert-missing", "认证" in plan["missing"])
    check("no-invented-trade", "价格" in plan["missing"] and "交期" in plan["missing"] and "库存" in plan["missing"])
    check("blank-price-answer", "Regarding the pricing you asked about:\n\n" in body)
    check("no-old-sentence", "Not in the product data. Please add this before sending." not in body)
    check("no-attached", "attached" not in body.lower() and "附件已附上" not in body)
    check("no-fake-price", "5000" not in body and "FOB" not in body and "30%" not in body)
    check("prompt-style", "列出每一问" in plan["prompt"] and "同一种开头最多出现一次" in plan["prompt"])
    check("inquiry-text", plan["inquiry_text"] == LETTER)
    bare = _draft(mail=_mail(body="Please reply when you can."))
    check("no-model-no-catalog", bare["facts"]["products"] == [] and "V5 Plus" not in bare["body"] and "M800" not in bare["body"])
    check("unnamed-no-spec", "200g - 160kg" not in bare["body"] and "12.1-inch" not in bare["body"])


def test_summary_and_access():
    plan = _draft(mail=_mail(body="", summary="Please quote the V5 Plus."))
    check("summary-used", plan["inquiry_text"] == "Please quote the V5 Plus.")
    check("summary-missing-full", "正文全文" in plan["missing"])
    check("summary-spec", "Regarding the pricing you asked about:" in plan["body"] and "M800" not in plan["body"])
    check("summary-named", [item["product_model"] for item in plan["facts"]["products"]] == ["V5 Plus"])
    _raises(_mail(), 403, "仅该线索的认领人或管理员可生成草稿", is_claimer=False, is_admin=False)
    allowed = _draft(mail=_mail(), is_claimer=False, is_admin=True)
    check("admin-allowed", "Regarding the pricing you asked about:" in allowed["body"])


def test_knowledge_and_pi():
    asked = (
        "Hello, we want the V5 Plus.\n"
        "What is the price, the voltage, and the warranty?\n"
        "Do you have certifications?"
    )
    certified = dict(V5)
    certified["certifications"] = "CE mark on file"
    plan = prepare_reply_draft(
        mail=_mail(body=asked),
        products=[V5_SHORT, M800, certified],
        customer_name="Acme Vet",
        is_claimer=True,
    )
    body = plan["body"]
    check("asked-greeting", "Thank you for your message." in body)
    check("asked-cert", "CE mark on file" in body)
    check("asked-blank-price", "Regarding the pricing you asked about:\n\n" in body)
    check("asked-blank-voltage", "On electrical compatibility:\n\n" in body)
    check("asked-blank-warranty", "You also asked about warranty and service.\n\n" in body)
    check("asked-missing", "价格" in plan["missing"] and "电压" in plan["missing"] and "质保" in plan["missing"])

    note = {
        "状态": "已通过",
        "类型": "产品补充",
        "关联产品": "V5 Plus",
        "标题": "Voltage note",
        "说明": "The supply voltage is 220V.",
    }
    pending = dict(note)
    pending["状态"] = "待审核"
    pending["说明"] = "The supply voltage is 110V."
    unlinked = dict(note)
    unlinked["关联产品"] = ""
    unlinked["说明"] = "The supply voltage is 100V."
    feedback = dict(note)
    feedback["类型"] = "产品反馈"
    feedback["说明"] = "The supply voltage is 240V."
    cited = prepare_reply_draft(
        mail=_mail(body=asked),
        products=[V5_SHORT, M800, V5],
        customer_name="Acme Vet",
        knowledge=[note, pending, unlinked, feedback],
        is_claimer=True,
    )
    check("linked-note", "The supply voltage is 220V." in cited["body"])
    check("pending-note", "110V" not in cited["body"])
    check("unlinked-note", "100V" not in cited["body"])
    check("feedback-note", "240V" not in cited["body"])

    draft = prepare_pi_draft(
        customer_name="Acme Vet",
        contact_person="Ann",
        models=["V5 Plus"],
        products=[V5],
        knowledge=[],
        pi_no="PI-1",
        invoice_date="21 Dec 2026",
    )
    check("pi-blank-price", draft["lines"][0]["unit_price"] == "" and draft["lines"][0]["amount"] == "")
    check("pi-draft-defaults", draft["shipping_term"] == "FOB" and draft["payment_terms"] == "100% advance payment by TT")
    check("pi-draft-contact", draft["company"] == "Acme Vet" and draft["contact_person"] == "Ann" and draft["address"] == "")
    check("pi-draft-currency", draft["currency"] == "USD" and "warranty" not in draft and "validity" not in draft)
    confirmed = {
        "pi_no": "PI-1",
        "company": "Acme Vet",
        "customer_name": "Acme Vet",
        "contact_person": "Ann",
        "invoice_date": "21 Dec 2026",
        "shipping_term": "FOB",
        "payment_terms": "100% advance payment by TT",
        "deliver_to": "The Same as INVOICE TO",
        "freight_cost": "",
        "font_size": "12",
        "lines": [
            {"model": "V5 Plus", "qty": "2", "unit_price": "1800"},
            {"model": "M800", "qty": "1", "unit_price": "200"},
            {"model": "X35VET", "qty": "3", "unit_price": "100"},
            {"model": "SA Series", "qty": "1", "unit_price": "50"},
        ],
    }
    normalized = normalize_pi(confirmed)
    text = render_confirmed_pi(confirmed)
    pdf = render_confirmed_pi_pdf(confirmed)
    check("pi-line-amount", pi_line_amount("2", "1800") == "3600" and pi_line_amount("x", "1800") == "")
    check("pi-subtotal-all-lines", normalized["subtotal"] == "4150" and normalized["grand_total"] == "4150")
    check("pi-freight-blank-zero", normalize_pi({**confirmed, "freight_cost": ""})["grand_total"] == "4150")
    check("pi-freight-added", normalize_pi({**confirmed, "freight_cost": "50"})["grand_total"] == "4200")
    check("pi-amount-words", usd_amount_words("4150") == "FOUR THOUSAND ONE HUNDRED FIFTY")
    check("pi-file-confirmed", "Invoice No: PI-1" in text and "unit 1800" in text and "amount 3600" in text and "qty 2" in text)
    check("pi-file-template", "Unit Price (USD)" in text and "Signature" in text and "CHINA CITIC BANK" in text)
    check("pi-pdf-confirmed", pdf.startswith(b"%PDF") and b"/Helvetica" not in pdf)
    from datetime import datetime, timezone, timedelta
    when = datetime(2026, 12, 22, tzinfo=timezone(timedelta(hours=8)))
    check("pi-no-first", next_pi_no([], when) == "PI-FRAME-2612-001")
    check("pi-no-keep-old", next_pi_no(["PI-FRAME-2612-622", "PI-FRAME-2611-009"], when) == "PI-FRAME-2612-623")
    check("pi-no-pad", next_pi_no(["PI-FRAME-2612-001"], when) == "PI-FRAME-2612-002")
    multi = dict(confirmed)
    multi["lines"] = [
        {"model": "V5 Plus row %s extra description text for wrap" % (i + 1), "qty": "1", "unit_price": "100"}
        for i in range(12)
    ]
    multi_pdf = render_confirmed_pi_pdf(multi)
    check(
        "pi-pdf-multipage",
        multi_pdf.startswith(b"%PDF") and b"/Helvetica" not in multi_pdf and multi_pdf.count(b"/Type /Page") >= 2,
    )
    check("pi-file-not-draft", "unit \n" not in text and draft["lines"][0]["unit_price"] not in ("1800",))
    check("pi-amount-sum", pi_amount_total([{"amount": "100"}, {"amount": "200"}, {"amount": ""}]) == "300")
    check("pi-amount-blank", pi_amount_total([{"amount": ""}, {"amount": ""}]) == "")
    priced = prepare_reply_draft(
        mail=_mail(body=asked),
        products=[V5],
        customer_name="Acme Vet",
        confirmed_pi={"pi_no": "PI-1", "amount": "3600", "currency": "USD", "validity": "", "payment": "T/T"},
        is_claimer=True,
    )
    check("pi-mail-confirmed", "PI number: PI-1" in priced["body"] and "Amount: 3600" in priced["body"])
    check("pi-mail-unconfirmed", "T/T" not in priced["body"])


def test_open_questions_and_model_guard():
    letter = (
        "Hello, we want the V5 Plus.\n"
        "What is the price?\n"
        "Electrical compatibility\n"
        "Vaporizer and circuits\n"
        "Delivery\n"
        "Documents\n"
        "Do you have certifications?"
    )
    sources = [item["source"] for item in list_inquiry_questions(letter)]
    check("lists-open-questions", sources == [
        "What is the price",
        "Electrical compatibility",
        "Vaporizer and circuits",
        "Delivery",
        "Documents",
        "Do you have certifications",
    ])
    chat = list_inquiry_questions(
        "WhatsApp chat\n"
        "Buyer: Hi, we need V5 Plus for our clinic.\n"
        "Buyer: What is the price?\n"
        "Buyer: Electrical compatibility?\n"
        "Buyer: Delivery time?\n"
        "Sales: Thanks, I will check."
    )
    check("lists-whatsapp-questions", [item["source"] for item in chat] == [
        "What is the price",
        "Electrical compatibility",
        "Delivery time",
    ])
    plan = prepare_reply_draft(
        mail=_mail(body=letter),
        products=[V5],
        customer_name="Acme Vet",
        is_claimer=True,
    )
    body = plan["body"]
    headings = [item["heading"] for item in plan["facts"]["questions"]]
    check("open-headings", headings == [
        "Regarding the pricing you asked about:",
        "On electrical compatibility:",
        "As for the vaporizer and breathing circuits:",
        "Concerning delivery:",
        "For the documents you requested:",
        "About the certifications you asked about:",
    ])
    check("open-unique-openers", len(headings) == len(set(headings)))
    check("open-blank", "On electrical compatibility:\n\n" in body and "Concerning delivery:\n\n" in body)
    check("open-no-copy", "What is the price?" not in body)

    zh = prepare_reply_draft(
        mail=_mail(body="Hello, we want the V5 Plus.\nElectrical compatibility"),
        products=[V5],
        customer_name="Acme Vet",
        knowledge=[{
            "状态": "已通过",
            "类型": "产品补充",
            "关联产品": "V5 Plus",
            "标题": "电压说明",
            "说明": "供电电压为220V。",
        }],
        is_claimer=True,
    )
    check("zh-translated", "The supply voltage is 220V." in zh["body"] and "电压" not in zh["body"])
    blocked = prepare_reply_draft(
        mail=_mail(body="Hello, we want the V5 Plus.\nElectrical compatibility"),
        products=[V5],
        customer_name="Acme Vet",
        knowledge=[
            {"状态": "待审核", "类型": "产品补充", "关联产品": "V5 Plus", "标题": "电压说明", "说明": "供电电压为220V。"},
            {"状态": "已通过", "类型": "产品补充", "关联产品": "", "标题": "电压说明", "说明": "供电电压为220V。"},
        ],
        is_claimer=True,
    )
    check("zh-unapproved-blocked", "220V" not in blocked["body"])

    missed = body.replace("Concerning delivery:\n\n", "")
    restored = finalize_reply_body(plan, missed + "\nPrice is 5000 USD.\n")
    check("model-keeps-question", "Concerning delivery:" in restored)
    check("model-drops-invented-price", "5000" not in restored)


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
    test_knowledge_and_pi()
    test_open_questions_and_model_guard()
    test_party()
    print("ALL PASS")
