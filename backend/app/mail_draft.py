"""四类邮件草稿的事实组装。

只根据调用方传入的产品、订单和已发邮件组事实。不读飞书，不发信，不写记录。
正文只保留事实里有的规格、认证、订单和备注原文。没有的项留空，并记入 missing。
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone

TZ = timezone(timedelta(hours=8))
SIGN_OFF = "Sales Team, RHC Medical"
DRAFT_TYPES = ("inquiry", "development", "followup", "quotation")

_CJK = re.compile(r"[\u3400-\u9fff]")
_WORD = re.compile(r"[A-Za-z0-9]+(?:[.'’-][A-Za-z0-9]+)*")
_SENTENCE = re.compile(r"(?<=[.!?])\s+")

_NOTE_PATTERNS = (
    ("贸易条款", re.compile(r"(?:FOB|CIF|CFR|EXW|DAP|DDP)\b[^。\n]{0,80}", re.I)),
    ("付款方式", re.compile(r"(?:T\s*/\s*T|L/C|定金|deposit|payment)\b[^。\n]{0,80}", re.I)),
    ("有效期", re.compile(r"(?:有效期|valid for|validity)\b[^。\n]{0,80}", re.I)),
)

_SPEC_LINES = (
    ("animal_weight_range", "Animal weight range"),
    ("screen", "Screen"),
    ("tidal_volume", "Tidal volume"),
    ("driving_mechanism", "Driving mechanism"),
    ("certifications", "Certifications"),
)

_OUTREACH_OK = {"成功", "发送成功"}
_MAIL_OK = {"发送成功", "成功", "已发送"}


class DraftError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def lead_access_denied(*, lead_id: str, is_admin: bool, is_claimer: bool) -> bool:
    """传入线索时，只有认领人或管理员可以组装草稿。"""
    if not str(lead_id or "").strip():
        return False
    return not (is_admin or is_claimer)


def prepare_draft(
    *,
    draft_type: str,
    customer_name: str = "",
    country: str = "",
    product_models: list | None = None,
    products: list | None = None,
    inquiry_text: str = "",
    style_text: str = "",
    rule_text: str = "",
    orders: list | None = None,
    customer_id: str = "",
    outreach: list | None = None,
    mails: list | None = None,
    lead_id: str = "",
    today: date | None = None,
) -> dict:
    """返回 subject、body、missing、facts、prompt。style_text 不进入 facts。"""
    kind = str(draft_type or "").strip()
    if kind not in DRAFT_TYPES:
        raise DraftError("邮件类型无效")
    if kind == "inquiry" and not str(inquiry_text or "").strip():
        raise DraftError("请先粘贴客户原问")

    today = today or datetime.now(TZ).date()
    missing: list[str] = []
    selected = _select_products(product_models or [], products or [], missing)
    facts: dict = {
        "type": kind,
        "customer_name": str(customer_name or "").strip(),
        "country": str(country or "").strip(),
        "products": selected,
    }
    if kind == "inquiry":
        facts["inquiry_text"] = str(inquiry_text or "").strip()
        subject, body = _compose_inquiry(facts, missing)
    elif kind == "development":
        subject, body = _compose_development(facts, missing)
    elif kind == "followup":
        previous = _previous_mail(lead_id, outreach or [], mails or [], today)
        facts["previous"] = previous
        facts["days_since"] = previous["days"] if previous else None
        if previous is None:
            _add(missing, "上一封已发邮件")
        subject, body = _compose_followup(facts, missing)
    else:
        order = _latest_order(orders or [], customer_id, customer_name, missing)
        facts["order"] = order
        subject, body = _compose_quotation(facts, missing)

    facts["missing"] = list(missing)
    prompt = _build_prompt(facts, rule_text, style_text)
    return {
        "subject": subject,
        "body": body,
        "missing": missing,
        "facts": facts,
        "prompt": prompt,
    }


def parse_model_mail(text: str) -> tuple[str, str]:
    raw = str(text or "").strip()
    lines = raw.splitlines()
    if not lines or not re.match(r"(?i)subject\s*:", lines[0].strip()):
        raise DraftError("模型没有返回主题", 502)
    subject = re.sub(r"(?i)^subject\s*:\s*", "", lines[0].strip()).strip()
    rest = lines[1:]
    while rest and not rest[0].strip():
        rest.pop(0)
    body = "\n".join(rest).strip()
    if not subject or not body:
        raise DraftError("模型没有返回正文", 502)
    return subject, body


def apply_model_text(text: str, facts: dict) -> dict:
    """解析模型输出，并删掉事实里没有的认证、条款、编号和附件表述。"""
    subject, body = parse_model_mail(text)
    subject = guard_subject(subject, facts)
    body = guard_body(body, facts)
    if not subject or not body:
        raise DraftError("模型没有返回可用草稿", 502)
    return {"subject": subject, "body": body}


def guard_subject(subject: str, facts: dict) -> str:
    text = _CJK.sub("", str(subject or ""))
    blob = _allowed_blob(facts)
    if not re.search(r"\bCE\b", blob):
        text = re.sub(r"\bCE\b", "", text)
    if not re.search(r"\bISO\b", blob):
        text = re.sub(r"\bISO\b", "", text)
    pi_no = str(((facts or {}).get("order") or {}).get("pi_no") or "")
    if not pi_no:
        text = re.sub(r"\bPI[-–—\s]*\d[\w-]*", "", text, flags=re.I)
    return re.sub(r"\s+", " ", text).strip(" -")


def guard_body(body: str, facts: dict) -> str:
    kept: list[str] = []
    for sentence in _sentences(body):
        if _sentence_blocked(sentence, facts):
            continue
        cleaned = _CJK.sub("", sentence).strip()
        if cleaned:
            kept.append(cleaned)
    text = "\n".join(kept).strip()
    if SIGN_OFF not in text:
        text = (text + "\n\n" + SIGN_OFF).strip()
    return text


def _build_prompt(facts: dict, rule_text: str, style_text: str) -> str:
    payload = json.dumps(facts, ensure_ascii=False, indent=2)
    return (
        "事实：\n"
        f"{payload}\n\n"
        "规则文案：\n"
        f"{str(rule_text or '').strip()}\n\n"
        "没有的事实就留空。型号、数字和单位按事实原样保留。"
        "事实里的中文译成英文，译文不要出现中文。"
        "图片只表示资料里有图，正文不要写 attached，也不要写附件已附上。"
        "语气只影响措辞，不能写成案例、认证、价格、库存或促销。"
        "规则文案里有、但事实里没有的认证、价格、附件、贸易条款、付款方式和有效期，不要写。\n"
        "语气说明：\n"
        f"{str(style_text or '').strip()}\n\n"
        "输出第一行以 Subject: 开头，空一行后写正文。"
        f"落款使用 {SIGN_OFF}。"
    )


def _select_products(models: list, products: list, missing: list) -> list:
    wanted: list[str] = []
    seen = set()
    for raw in models:
        key = str(raw or "").strip()
        if not key:
            continue
        folded = key.casefold()
        if folded in seen:
            continue
        seen.add(folded)
        wanted.append(key)
    by_model = {}
    for item in products:
        if not isinstance(item, dict):
            continue
        model = str(item.get("product_model") or item.get("model") or "").strip()
        if model and model.casefold() not in by_model:
            by_model[model.casefold()] = item
    selected = []
    for model in wanted:
        item = by_model.get(model.casefold())
        if not item:
            _add(missing, "产品型号：" + model)
            continue
        selected.append(_product_fact(item))
    return selected


def _product_fact(item: dict) -> dict:
    def text(key: str) -> str:
        return str(item.get(key) or "").strip()

    return {
        "product_model": text("product_model") or text("model"),
        "product_name": text("product_name") or text("name"),
        "animal_weight_range": text("animal_weight_range") or text("weight"),
        "screen": text("screen"),
        "tidal_volume": text("tidal_volume") or text("tidal"),
        "certifications": text("certifications") or text("certs"),
        "driving_mechanism": text("driving_mechanism") or text("drive"),
        "main_selling_point": text("main_selling_point") or text("desc"),
        "has_image": bool(text("product_image_url")),
    }


def _compose_inquiry(facts: dict, missing: list) -> tuple[str, str]:
    greet = _latin(facts.get("customer_name")) or "Customer"
    answers = _answer_questions(facts.get("inquiry_text") or "", facts.get("products") or [], missing)
    lines = [f"Dear {greet},", ""]
    lines.extend(answers or ["Not in the product data. Please add this before sending."])
    lines.extend(["", SIGN_OFF])
    return "Reply to your inquiry", "\n".join(lines)


def _answer_questions(text: str, products: list, missing: list) -> list[str]:
    lines = []
    for question in _split_questions(text):
        field = _question_field(question)
        if not field:
            _add(missing, "资料未提供")
            lines.append("Not in the product data. Please add this before sending.")
            continue
        chunks = []
        had_value = False
        for product in products:
            raw = str(product.get(field) or "").strip()
            if not raw:
                continue
            had_value = True
            shown = _latin(raw)
            if not shown:
                continue
            model = _latin(product.get("product_model")) or "Model"
            chunks.append(f"{model}: {shown}")
        if chunks:
            lines.append(" ".join(chunks))
            continue
        if had_value:
            continue
        if field == "certifications":
            _add(missing, "认证")
        else:
            _add(missing, "资料未提供")
        lines.append("Not in the product data. Please add this before sending.")
    return lines


def _question_field(question: str) -> str:
    text = question.casefold()
    if re.search(r"\bce\b|\biso\b|认证|certificate", text):
        return "certifications"
    if any(token in text for token in ("weight", "体重")):
        return "animal_weight_range"
    if any(token in text for token in ("screen", "屏幕", "display")):
        return "screen"
    if any(token in text for token in ("tidal", "潮气")):
        return "tidal_volume"
    if any(token in text for token in ("drive", "驱动", "mechanism")):
        return "driving_mechanism"
    if any(token in text for token in ("model", "型号")):
        return "product_model"
    return ""


def _compose_development(facts: dict, missing: list) -> tuple[str, str]:
    name = str(facts.get("customer_name") or "").strip()
    country = str(facts.get("country") or "").strip()
    if not name:
        _add(missing, "客户名称")
    if not country:
        _add(missing, "国家")
    greet = _latin(name) or "Customer"
    place = _latin(country)
    where = f" in {place}" if place else ""
    blocks = [_product_block(product) for product in facts.get("products") or []]
    blocks = [block for block in blocks if block]
    if blocks:
        catalog = "\n\n".join(blocks)
    else:
        catalog = "No product model was selected, so no specification is listed in this note."
    body = (
        f"Dear {greet},\n\n"
        f"RHC Medical is writing to {greet}{where}. "
        f"The lines below repeat the model and the specifications already stored on the product record. "
        f"Each number and each unit stays as stored. "
        f"The weight range, the screen size, the tidal volume, and the driving mechanism appear only when the record contains them. "
        f"Those figures can be compared with the animals treated by {greet}{where}. "
        f"The model name is kept in full. "
        f"No extra claim is added beside the stored record.\n\n"
        f"{catalog}\n\n"
        f"Reply to this message and name the model you want to review first.\n\n"
        f"{SIGN_OFF}"
    )
    return f"Veterinary equipment for {greet}", body


def _product_block(product: dict) -> str:
    model = _latin(product.get("product_model"))
    if not model:
        return ""
    lines = [model]
    point = _latin(product.get("main_selling_point"))
    if point and not _claim_words(point):
        lines.append(f"Selling point: {point}")
    for key, label in _SPEC_LINES:
        if key == "certifications" and not str(product.get(key) or "").strip():
            continue
        value = _latin(product.get(key))
        if value and not (key != "certifications" and _claim_words(value)):
            lines.append(f"{label}: {value}")
    return "\n".join(lines)


def _compose_followup(facts: dict, missing: list) -> tuple[str, str]:
    greet = _latin(facts.get("customer_name")) or "Customer"
    previous = facts.get("previous")
    if not previous:
        body = (
            f"Dear {greet},\n\n"
            f"No earlier message is on file. "
            f"Tell us which model you want to review.\n\n"
            f"{SIGN_OFF}"
        )
        return "A note from RHC Medical", body
    subject = _latin(previous.get("subject")) or "your last message"
    mode = _followup_mode(int(previous.get("days") or 0))
    facts["followup_ask"] = mode
    ask = {
        "receipt": "Please let us know whether you received it.",
        "specs": "Please let us know if you need any additional specifications.",
        "quotation": "Please let us know whether you still need this quotation.",
    }[mode]
    body = (
        f"Dear {greet},\n\n"
        f"Last subject: {subject}.\n"
        f"Days since that message: {int(previous.get('days') or 0)}.\n"
        f"{ask}\n\n"
        f"{SIGN_OFF}"
    )
    return f"Re: {subject}", body


def _followup_mode(days: int) -> str:
    """3 天内只问是否收到；满 7 天未到 14 天问规格；14 天及以上问是否还需要报价。"""
    if days >= 14:
        return "quotation"
    if days >= 7:
        return "specs"
    return "receipt"


def _compose_quotation(facts: dict, missing: list) -> tuple[str, str]:
    greet = _latin(facts.get("customer_name")) or "Customer"
    order = facts.get("order")
    if not order:
        body = (
            f"Dear {greet},\n\n"
            f"No order number, amount, or currency is on file for this customer.\n\n"
            f"{SIGN_OFF}"
        )
        return "Quotation", body
    lines = [f"Dear {greet},", ""]
    pi_no = _latin(order.get("pi_no"))
    amount = _latin(order.get("amount"))
    currency = _latin(order.get("currency"))
    products = _latin(order.get("products"))
    if pi_no:
        lines.append(f"Order number: {pi_no}")
    if amount:
        lines.append(f"Amount: {amount}")
    if currency:
        lines.append(f"Currency: {currency}")
    if products:
        lines.append(f"Products: {products}")
    trade = _latin(order.get("trade_terms"))
    payment = _latin(order.get("payment"))
    validity = _latin(order.get("validity"))
    if trade:
        lines.append(f"Trade terms: {trade}")
    if payment:
        lines.append(f"Payment: {payment}")
    if validity:
        lines.append(f"Validity: {validity}")
    lines.extend(["", SIGN_OFF])
    subject = f"Order {pi_no}" if pi_no else "Quotation"
    return subject, "\n".join(lines)


def _previous_mail(lead_id: str, outreach: list, mails: list, today: date) -> dict | None:
    lead_id = str(lead_id or "").strip()
    if not lead_id:
        return None
    found = []
    for row in outreach:
        if not isinstance(row, dict):
            continue
        if str(row.get("lead_record_id") or "").strip() != lead_id:
            continue
        if str(row.get("status") or "").strip() not in _OUTREACH_OK:
            continue
        when = _parse_when(row.get("sent_at"))
        if when is None:
            continue
        found.append((when, row.get("subject"), row.get("body"), "outreach"))
    for row in mails:
        if not isinstance(row, dict):
            continue
        if str(row.get("lead_id") or "").strip() != lead_id:
            continue
        if str(row.get("direction") or "").strip() != "发件":
            continue
        if str(row.get("status") or "").strip() not in _MAIL_OK:
            continue
        when = _parse_when(row.get("time") or row.get("sent_at"))
        if when is None:
            continue
        found.append((when, row.get("subject"), row.get("body"), "mail"))
    if not found:
        return None
    when, subject, body, source = max(found, key=lambda item: item[0])
    days = max(0, (today - when.date()).days)
    text = str(body or "").strip()
    summary = re.sub(r"\s+", " ", text)[:240]
    return {
        "subject": str(subject or "").strip(),
        "body": text,
        "summary": summary,
        "sent_at": when.strftime("%Y-%m-%d %H:%M:%S"),
        "days": days,
        "source": source,
    }


def _latest_order(orders: list, customer_id: str, customer_name: str, missing: list) -> dict | None:
    customer_id = str(customer_id or "").strip()
    customer_name = str(customer_name or "").strip()
    matched = []
    for row in orders:
        if not isinstance(row, dict):
            continue
        if "取消" in str(row.get("status") or ""):
            continue
        if customer_id:
            if not _same(row.get("customer_id"), customer_id):
                continue
        elif customer_name:
            if not _same(row.get("customer_name"), customer_name):
                continue
        else:
            continue
        matched.append(row)
    if not matched:
        _add(missing, "PI编号")
        _add(missing, "金额")
        _add(missing, "币种")
        _add(missing, "贸易条款")
        _add(missing, "付款方式")
        _add(missing, "有效期")
        return None
    picked = max(matched, key=lambda row: _parse_when(row.get("created_at")) or datetime.min.replace(tzinfo=TZ))
    note = str(picked.get("note") or "")
    excerpts = {}
    for label, pattern in _NOTE_PATTERNS:
        found = pattern.search(note)
        excerpts[label] = found.group(0).strip() if found else ""
        if not excerpts[label]:
            _add(missing, label)
    order = {
        "pi_no": str(picked.get("pi_no") or "").strip(),
        "amount": str(picked.get("amount") or "").strip(),
        "currency": str(picked.get("currency") or "").strip(),
        "products": str(picked.get("products") or "").strip(),
        "trade_terms": excerpts["贸易条款"],
        "payment": excerpts["付款方式"],
        "validity": excerpts["有效期"],
        "created_at": str(picked.get("created_at") or "").strip(),
    }
    if not order["pi_no"]:
        _add(missing, "PI编号")
    if not order["amount"]:
        _add(missing, "金额")
    if not order["currency"]:
        _add(missing, "币种")
    return order


def _allowed_blob(facts: dict) -> str:
    parts = []
    for product in (facts or {}).get("products") or []:
        parts.append(str(product.get("certifications") or ""))
    previous = (facts or {}).get("previous") or {}
    parts.append(str(previous.get("body") or ""))
    order = (facts or {}).get("order") or {}
    for key in ("trade_terms", "payment", "validity", "pi_no", "amount", "currency"):
        parts.append(str(order.get(key) or ""))
    return "\n".join(parts)


def _sentence_blocked(sentence: str, facts: dict) -> bool:
    if re.search(r"\battached\b|附件已附上", sentence, re.I):
        return True
    products = (facts or {}).get("products") or []
    certs = "\n".join(str(product.get("certifications") or "") for product in products)
    previous = str(((facts or {}).get("previous") or {}).get("body") or "")
    order = (facts or {}).get("order") or {}
    repeated = _sentence_in(sentence, previous)
    if re.search(r"\bCE\b", sentence) and not re.search(r"\bCE\b", certs) and not repeated:
        return True
    if re.search(r"\bISO\b", sentence) and not re.search(r"\bISO\b", certs) and not repeated:
        return True
    trade = str(order.get("trade_terms") or "")
    payment = str(order.get("payment") or "")
    validity = str(order.get("validity") or "")
    if re.search(r"\bFOB\b", sentence, re.I) and not re.search(r"\bFOB\b", trade, re.I) and not repeated:
        return True
    if re.search(r"\bCIF\b", sentence, re.I) and not re.search(r"\bCIF\b", trade, re.I) and not repeated:
        return True
    if re.search(r"T\s*/\s*T", sentence) and not re.search(r"T\s*/\s*T", payment) and not repeated:
        return True
    if re.search(r"30\s*%", sentence) and not re.search(r"30\s*%", payment) and not repeated:
        return True
    if re.search(r"15\s*-?\s*days?", sentence, re.I) and not re.search(r"15\s*-?\s*days?", validity, re.I) and not repeated:
        return True
    pi_no = str(order.get("pi_no") or "")
    if re.search(r"\bPI[-–—\s]*\d", sentence, re.I) and not pi_no and not repeated:
        return True
    amount = str(order.get("amount") or "")
    if not amount and not repeated and re.search(r"(\bUSD\b|\bEUR\b|\$\s?\d)", sentence):
        return True
    return False


def _sentence_in(sentence: str, previous: str) -> bool:
    left = re.sub(r"\s+", " ", sentence).strip()
    right = re.sub(r"\s+", " ", previous)
    return bool(left) and left in right


def _sentences(body: str) -> list[str]:
    parts = []
    for line in str(body or "").splitlines():
        line = line.strip()
        if not line:
            continue
        parts.extend(bit.strip() for bit in _SENTENCE.split(line) if bit.strip())
    return parts


def _claim_words(text: str) -> bool:
    return bool(re.search(
        r"\bCE\b|\bISO\b|\bFOB\b|\bCIF\b|T\s*/\s*T|30\s*%|\battached\b|promotion|in stock|case study",
        text,
        re.I,
    ))


def _split_questions(text: str) -> list[str]:
    out = []
    for part in re.split(r"[\r\n]+", str(text or "")):
        for bit in re.split(r"(?<=[?？])\s*", part):
            bit = bit.strip()
            if bit:
                out.append(bit)
    return out


def _parse_when(value) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=TZ)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=TZ)
    if isinstance(value, (int, float)) and value:
        stamp = float(value)
        if stamp > 10_000_000_000:
            stamp = stamp / 1000.0
        try:
            return datetime.fromtimestamp(stamp, TZ)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=TZ)
        except ValueError:
            continue
    return None


def _latin(value) -> str:
    text = str(value or "").strip()
    if not text or _CJK.search(text):
        return ""
    return text


def _same(left, right) -> bool:
    a = str(left or "").strip()
    b = str(right or "").strip()
    return bool(a) and a.casefold() == b.casefold()


def _add(bucket: list, label: str) -> None:
    if label and label not in bucket:
        bucket.append(label)


def english_word_count(text: str) -> int:
    body = str(text or "").replace(SIGN_OFF, "")
    return len(_WORD.findall(body))


_NOT_PROVIDED = "Not in the product data. Please add this before sending."
_INTERNAL_SENDER = re.compile(r"@rhcmed\.com$", re.I)


def prefer_reply_party(lead_company: str = "", lead_country: str = "",
                       customer_name: str = "", customer_country: str = "") -> tuple[str, str]:
    """客户名先用线索公司，国家先用线索地区。缺了再用客户档案。"""
    name = str(lead_company or "").strip() or str(customer_name or "").strip()
    country = str(lead_country or "").strip() or str(customer_country or "").strip()
    return name, country


def classify_reply(mail: dict) -> tuple[str, bool]:
    """收件正文。返回 (询盘原文, 是否改用了摘要)。内部信和无关信不能回复。"""
    mail = mail or {}
    sender = _sender_address(mail.get("from"))
    lead_id = str(mail.get("lead_id") or "").strip()
    customer_id = str(mail.get("customer_id") or "").strip()
    if _INTERNAL_SENDER.search(sender) or not (lead_id or customer_id):
        raise DraftError("这封信不能生成回复")
    body = str(mail.get("body") or "").strip()
    if body:
        return body, False
    summary = str(mail.get("summary") or "").strip()
    if summary:
        return summary, True
    raise DraftError("这封信没有正文")


def prepare_reply_draft(
    *,
    mail: dict,
    products: list | None = None,
    customer_name: str = "",
    country: str = "",
    rule_text: str = "",
    is_admin: bool = False,
    is_claimer: bool = False,
    today: date | None = None,
) -> dict:
    """把一封已同步的客户来信收成询盘回复草稿。不写记录，不发信。"""
    text, used_summary = classify_reply(mail)
    lead_id = str((mail or {}).get("lead_id") or "").strip()
    if lead_access_denied(lead_id=lead_id, is_admin=is_admin, is_claimer=is_claimer):
        raise DraftError("仅该线索的认领人或管理员可生成草稿", 403)
    named = models_named_in_text(text, products or [])
    plan = prepare_draft(
        draft_type="inquiry",
        customer_name=customer_name,
        country=country,
        product_models=named,
        products=products or [],
        inquiry_text=text,
        rule_text=rule_text,
        today=today,
    )
    if used_summary:
        plan["missing"].insert(0, "正文全文")
    selected = plan["facts"].get("products") or []
    for label in _reply_gap_labels(text, selected):
        _add(plan["missing"], label)
    plan["facts"]["missing"] = list(plan["missing"])
    plan["body"] = _with_named_specs(plan["body"], selected)
    plan["body"] = _ensure_not_provided(plan["body"], plan["missing"])
    plan["prompt"] = _build_prompt(plan["facts"], rule_text, "")
    plan["inquiry_text"] = text
    return plan


def models_named_in_text(text: str, products: list) -> list[str]:
    """正文里原样出现、且能对上产品库型号的型号。没点名的不选。"""
    catalog = []
    seen = set()
    for item in products or []:
        if not isinstance(item, dict):
            continue
        model = str(item.get("product_model") or item.get("model") or "").strip()
        key = model.casefold()
        if not model or key in seen:
            continue
        seen.add(key)
        catalog.append(model)
    catalog.sort(key=len, reverse=True)
    folded = str(text or "").casefold()
    taken = [False] * len(folded)
    found = []
    for model in catalog:
        needle = model.casefold()
        start = 0
        while True:
            idx = folded.find(needle, start)
            if idx < 0:
                break
            end = idx + len(needle)
            before = idx == 0 or _model_boundary(folded[idx - 1])
            after = end == len(folded) or _model_boundary(folded[end])
            if before and after and not any(taken[idx:end]):
                for pos in range(idx, end):
                    taken[pos] = True
                found.append(model)
                break
            start = idx + 1
    return found


def _reply_gap_labels(text: str, products: list) -> list[str]:
    labels: list[str] = []
    if re.search(r"价格|报价|\bprice\b|\bquote\b", text, re.I):
        _add(labels, "价格")
    if re.search(r"交期|交货期|lead\s*time", text, re.I):
        _add(labels, "交期")
    if re.search(r"库存|\bstock\b", text, re.I):
        _add(labels, "库存")
    asked_cert = re.search(r"认证|\bce\b|\biso\b|certificate", text, re.I)
    has_cert = any(str(product.get("certifications") or "").strip() for product in products)
    if asked_cert and not has_cert:
        _add(labels, "认证")
    return labels


def _with_named_specs(body: str, products: list) -> str:
    blocks = [block for block in (_product_block(product) for product in products) if block]
    if not blocks:
        return body
    return _insert_before_signoff(body, "\n\n".join(blocks))


def _ensure_not_provided(body: str, missing: list) -> str:
    watched = {"价格", "交期", "库存", "认证", "资料未提供"}
    if not watched.intersection(missing) or _NOT_PROVIDED in body:
        return body
    return _insert_before_signoff(body, _NOT_PROVIDED)


def _insert_before_signoff(body: str, block: str) -> str:
    text = str(body or "").rstrip()
    if text.endswith(SIGN_OFF):
        head = text[: -len(SIGN_OFF)].rstrip()
        return f"{head}\n\n{block}\n\n{SIGN_OFF}"
    return f"{text}\n\n{block}\n\n{SIGN_OFF}"


def _sender_address(value) -> str:
    text = str(value or "").strip()
    found = re.search(r"<([^>]+)>", text)
    if found:
        return found.group(1).strip()
    return text


def _model_boundary(ch: str) -> bool:
    if _CJK.search(ch):
        return True
    return not ch.isalnum()
