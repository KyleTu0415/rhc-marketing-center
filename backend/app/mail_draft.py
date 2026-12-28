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
INQUIRY_RULE = (
    "开头保留称呼和简短寒暄；逐问覆盖客户沟通内容里的每一问，不要只靠固定关键词；"
    "每一问单独成段，先写转写后的问题，换行后再写解答；同一封信里同一种开头最多出现一次；"
    "有依据才写入，没有依据的解答留空；中文资料先译成英文，译不出来就留空；"
    "结尾保留下一步和落款 Sales Team, RHC Medical；不要写 attached，也不要写附件已附上"
)
DRAFT_TYPES = ("inquiry", "development", "followup", "quotation")
REPLY_KNOWLEDGE_TYPES = ("产品补充", "宣传素材", "质量认证", "客户案例")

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
_GREETING_HEAD = re.compile(
    r"(?is)^((?:Dear|Hello|Hi|Good morning|Good afternoon|Good evening)\b[^,\n]{0,60}"
    r"(?:,\s*(?!Thank\b|We\b|I\b|Please\b|The\b|Our\b|Could\b|Can\b)[A-Z][^,\n.]{0,40})?)\s*,\s*"
)
_QNUM = re.compile(r"(?<![\d.])(\d{1,2})\.(?=\s+\S)")
_VALUE_BEFORE_NUM = re.compile(
    r"(?i)(?::|\b(?:is|are|was|were)|(?:days?|moq|qty|quantity|time)\b)\s*$"
)
_HEADING_AFTER_NUM = re.compile(r"^[A-Z][A-Za-z0-9 /&'-]{0,48}:")
_REPLY_HEADING_BODY = (
    r"((?:Regarding|Concerning|As for|About|For the|On the|On |You also asked)[^\n:]{0,90}[:.])"
)
_CLOSING_PHRASE = re.compile(
    r"(?i)(?:(?<=^)|(?<=\n)|(?<=[.!?])\s+)"
    r"((?:We look forward to[^.!\n]*[.!]|Please tell us which point you want to confirm next\."
    r"|Please review these details[^.!\n]*[.!]|Reply to this message[^.!\n]*[.!]"
    r"|Best regards,?|Kind regards,?|Yours sincerely,?|Thanks and regards,?|Best,?))"
)
_TRAIL_SENTENCE = re.compile(r"([.!?])\s+(Also,|Additionally,|Furthermore,|Besides,)")
MAIL_FORMAT_RULE = (
    "正文格式：称呼单独一行，后面空一行；按意思分段，段与段之间空一行；"
    "多个问题按 1. 2. 3. 分行，每条问题单独成段；"
    "回复时每个问题小标题单独一行，答案写在下面，问题和问题之间空一行；"
    "型号、规格、价格、交期一项一行；结束语单独一段；落款单独一段。"
    "核对或改写后仍保留这些换行和空行，不要把全文收成一段，也不要改成一行一句。"
)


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
    knowledge: list | None = None,
    confirmed_pi: dict | None = None,
    listed_questions: list | None = None,
    today: date | None = None,
) -> dict:
    """返回 subject、body、missing、facts、prompt。style_text 不进入 facts。"""
    kind = str(draft_type or "").strip()
    if kind not in DRAFT_TYPES:
        raise DraftError("邮件类型无效")
    if kind == "inquiry" and not str(inquiry_text or "").strip():
        raise DraftError("来信正文为空")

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
        facts["knowledge"] = _usable_knowledge(knowledge or [], selected)
        facts["confirmed_pi"] = _confirmed_pi_fact(confirmed_pi)
        facts["listed_questions"] = [str(item or "").strip() for item in (listed_questions or []) if str(item or "").strip()]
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

    body = format_mail_body(body)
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
    body = format_mail_body(guard_body(body, facts))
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
    raw = str(body or "").replace("\r\n", "\n").replace("\r", "\n")
    if re.search(r"(?:Order number|Amount|Currency|Products|Trade terms|Payment|Validity)\s*:", raw, re.I):
        raw = _split_quote_closing(_split_quote_items(raw))
    paragraphs = re.split(r"\n\s*\n", raw)
    kept_paras: list[str] = []
    for para in paragraphs:
        kept_lines: list[str] = []
        for line in para.splitlines():
            line = line.strip()
            if not line:
                continue
            kept_bits: list[str] = []
            for sentence in (bit.strip() for bit in _SENTENCE.split(line) if bit.strip()):
                if _sentence_blocked(sentence, facts):
                    continue
                cleaned = _CJK.sub("", sentence).strip()
                if cleaned:
                    kept_bits.append(cleaned)
            if kept_bits:
                kept_lines.append(" ".join(kept_bits))
        if kept_lines:
            kept_paras.append("\n".join(kept_lines))
    text = "\n\n".join(kept_paras).strip()
    if SIGN_OFF not in text:
        text = (text + "\n\n" + SIGN_OFF).strip()
    return format_mail_body(text)


def format_mail_body(text: str) -> str:
    """把邮件正文排成称呼、分段、编号、结束语和落款。只改传入文本，不写回存储。"""
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ").strip()
    if not raw:
        return ""
    had_breaks = "\n" in raw
    raw = re.sub(r"[ \t]+\n", "\n", raw)
    raw = re.sub(r"\n[ \t]+", "\n", raw)
    greeting = _GREETING_HEAD.match(raw)
    if greeting:
        head = re.sub(r"\s+", " ", greeting.group(1)).strip()
        if not head.endswith(","):
            head += ","
        raw = head + "\n\n" + raw[greeting.end():].lstrip()
    raw = _rejoin_sentence_numbers(raw)
    raw = _split_question_numbers(raw)
    raw = _split_reply_headings(raw)
    blocks = re.split(r"\n\s*\n", raw)
    rebuilt: list[str] = []
    for block in blocks:
        piece = block.strip()
        if not piece:
            continue
        if _starts_with_question_number(piece):
            piece = _TRAIL_SENTENCE.sub(r"\1\n\n\2", piece)
            rebuilt.extend(_split_closing_block(piece))
            continue
        if not had_breaks and not piece.startswith(("Dear ", "Hello ", "Hi ")):
            sentences = [bit.strip() for bit in re.split(r"(?<=[.!?])\s+(?=[A-Z])", piece) if bit.strip()]
            rebuilt.extend(sentences or [piece])
            continue
        rebuilt.extend(_split_closing_block(piece))
    text = "\n\n".join(rebuilt)
    text = _split_reply_headings(text)
    text = _CLOSING_PHRASE.sub(lambda match: "\n\n" + match.group(1).strip(), text)
    if SIGN_OFF in text:
        text = re.sub(r"\s*" + re.escape(SIGN_OFF) + r"\s*$", "\n\n" + SIGN_OFF, text)
    text = _rejoin_sentence_numbers(text)
    text = _split_quote_items(text)
    text = _split_quote_closing(text)
    text = _separate_quote_block(text)
    if SIGN_OFF in text:
        text = re.sub(r"\s*" + re.escape(SIGN_OFF) + r"\s*$", "\n\n" + SIGN_OFF, text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _is_question_number(text: str, match: re.Match) -> bool:
    after = text[match.end():]
    if not re.match(r"\s+\S", after):
        return False
    before = text[:match.start()].rstrip()
    after_text = after.lstrip()
    at_line_start = match.start() == 0 or text[:match.start()].endswith("\n") or not before
    heading_like = bool(_HEADING_AFTER_NUM.match(after_text))
    value_context = bool(_VALUE_BEFORE_NUM.search(before))
    if value_context and not heading_like and not at_line_start:
        return False
    if at_line_start or heading_like:
        return True
    if before.endswith((":", "?", "!")):
        return True
    if before.endswith(".") and re.search(r"(?<!\d)1\.\s+\S", text) and re.search(r"(?<!\d)2\.\s+\S", text):
        return True
    return False


def _starts_with_question_number(piece: str) -> bool:
    match = _QNUM.match(piece)
    return bool(match and _is_question_number(piece, match))


def _split_question_numbers(text: str) -> str:
    parts: list[str] = []
    last = 0
    for match in _QNUM.finditer(text):
        if not _is_question_number(text, match):
            continue
        chunk = text[last:match.start()].rstrip()
        if chunk:
            parts.append(chunk)
        last = match.start()
    tail = text[last:].strip()
    if tail:
        parts.append(tail)
    return "\n\n".join(parts) if parts else text


def _rejoin_sentence_numbers(text: str) -> str:
    def keep_or_join(match: re.Match) -> str:
        after = text[match.end():]
        probe = match.group(2) + (after[:24] if after else " ")
        fake = _QNUM.match(probe)
        if fake and _HEADING_AFTER_NUM.match(probe[fake.end():].lstrip()):
            return match.group(0)
        return match.group(1) + " " + match.group(2)

    return re.sub(
        r"(?i)(:|\b(?:is|are|was|were))\s*\n+\s*(\d{1,2}\.)(?=\s*(?:\n|$|[A-Z]))",
        keep_or_join,
        text,
    )


_QUOTE_ITEM = re.compile(
    r"[ \t]+(?=(?:Order number|Amount|Currency|Products|Trade terms|Payment|Validity)\s*:)",
    re.I,
)


def _split_quote_items(text: str) -> str:
    lines = []
    for line in str(text or "").splitlines():
        piece = _QUOTE_ITEM.sub("\n", line).strip()
        if piece:
            lines.extend(bit.strip() for bit in piece.splitlines() if bit.strip())
        else:
            lines.append("")
    return "\n".join(lines)


def _split_quote_closing(text: str) -> str:
    raw = str(text or "")

    def split_closing(match: re.Match) -> str:
        tail = "\n\n" + SIGN_OFF if SIGN_OFF in match.group(0) else ""
        return "\n\n" + match.group(1) + tail

    return re.sub(
        r"(?i)(?<=\S)[ \t]+((?:Please review these details[^.!\n]*[.!]"
        r"|Please tell us which point you want to confirm next\."
        r"|Reply to this message[^.!\n]*[.!]"
        r"|Best regards,?|Kind regards,?|Yours sincerely,?|Thanks and regards,?|Best,?))"
        r"(?:[ \t]+" + re.escape(SIGN_OFF) + r")?\s*$",
        split_closing,
        raw,
        flags=re.M,
    )


def _separate_quote_block(text: str) -> str:
    return re.sub(
        r"(?m)^(?!(?:Order number|Amount|Currency|Products|Trade terms|Payment|Validity)\s*:)(.+)\n"
        r"((?:Order number|Amount|Currency|Products|Trade terms|Payment|Validity)\s*:)",
        r"\1\n\n\2",
        str(text or ""),
    )


def _split_reply_headings(text: str) -> str:
    text = re.sub(
        r"(?<!\n)\s+" + _REPLY_HEADING_BODY,
        r"\n\n\1",
        text,
    )
    text = re.sub(
        r"(?m)^" + _REPLY_HEADING_BODY + r"[ \t]+(\S.*)$",
        r"\1\n\2",
        text,
    )
    return text


def _split_closing_block(block: str) -> list[str]:
    parts = _CLOSING_PHRASE.split(block)
    out: list[str] = []
    for part in parts:
        piece = str(part or "").strip()
        if piece:
            out.append(piece)
    return out or [block.strip()]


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
        "规则文案里有、但事实里没有的认证、价格、附件、贸易条款、付款方式和有效期，不要写。"
        + MAIL_FORMAT_RULE
        + "\n"
        + (
            "询盘回复必须遵守：" + INQUIRY_RULE + "。"
            "覆盖客户来信里的每一问（包括 Electrical compatibility、Vaporizer and circuits、Delivery、Documents 这类问法），"
            "每问先写转写后的问题小标题、单独一行，下面写解答。"
            "不要照抄客户原话，也不要每问都用 Regarding what you mentioned about。"
            "可以改写措辞，但不能删掉已列出的问题，也不能补上没有依据的内容。"
            "事实里没有依据的问题（报价、交期、起订量、标准配置等）不要单独成段空转，合并为一句需与工厂确认后另复。"
            "不要编造价格、交期、库存、电压、质保、认证、案例或附件。"
            "全部解答完成后写结束语，落款 " + SIGN_OFF + "，落款之后立即结束：不要输出任何后续内容，"
            "包括任何 Regarding 或 Concerning 开头的问题清单、引用原文、签名或附注。\n"
            if (facts or {}).get("type") == "inquiry" else ""
        )
        + "语气说明：\n"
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


_TOPICS = (
    ("price", re.compile(r"价格|报价|\bprice\b|\bpricing\b|\bquote\b|\bquotation\b|\bPI\b", re.I), "价格"),
    ("electrical", re.compile(r"electrical|compatibility|电压|\bvoltage\b|电源", re.I), "电压"),
    ("vaporizer", re.compile(r"vaporizer|vapouriser|breathing circuit|\bcircuits?\b|蒸发|回路", re.I), "蒸发器与回路"),
    ("warranty", re.compile(r"质保|保修|\bwarranty\b", re.I), "质保"),
    ("delivery", re.compile(r"交期|交货期|lead\s*time|\bdelivery\b|\bdeliver\b", re.I), "交期"),
    ("documents", re.compile(r"\bdocuments?\b|资料|文件", re.I), "文件"),
    ("stock", re.compile(r"库存|\bstock\b", re.I), "库存"),
    ("certifications", re.compile(r"认证|\bce\b|\biso\b|certificat", re.I), "认证"),
    ("animal_weight_range", re.compile(r"\bweight\b|体重", re.I), "适用体重"),
    ("screen", re.compile(r"\bscreen\b|屏幕|\bdisplay\b", re.I), "屏幕"),
    ("tidal_volume", re.compile(r"\btidal\b|潮气", re.I), "潮气量"),
    ("driving_mechanism", re.compile(r"\bdrive\b|驱动|\bmechanism\b", re.I), "驱动方式"),
    ("product_model", re.compile(r"\bmodel\b|型号", re.I), "型号"),
)
_OPENERS = {
    "price": "Regarding the pricing you asked about:",
    "electrical": "On electrical compatibility:",
    "vaporizer": "As for the vaporizer and breathing circuits:",
    "warranty": "You also asked about warranty and service.",
    "delivery": "Concerning delivery:",
    "documents": "For the documents you requested:",
    "stock": "On the stock position:",
    "certifications": "About the certifications you asked about:",
    "animal_weight_range": "On the animal weight range:",
    "screen": "As for the screen:",
    "tidal_volume": "Concerning the tidal volume:",
    "driving_mechanism": "For the driving mechanism:",
    "product_model": "About the model you named:",
}
_FALLBACK_OPENERS = (
    "You also asked about this point.",
    "On the next point you raised:",
    "As for the remaining question:",
    "Concerning the other item:",
    "For the further detail you asked about:",
)
_ZH_PHRASES = (
    ("供电电压为220V。", "The supply voltage is 220V."),
    ("供电电压为 220V。", "The supply voltage is 220V."),
    ("供电电压为220V", "The supply voltage is 220V"),
    ("电压说明", "Voltage note"),
    ("供电电压", "supply voltage"),
    ("呼吸回路", "breathing circuit"),
    ("蒸发器", "vaporizer"),
    ("交货期", "delivery time"),
    ("质保期", "warranty period"),
)
_UNIT_PRICE = re.compile(r"(?:单价|unit price)\s*[:：]?\s*([0-9]+(?:\.[0-9]+)?)", re.I)
_ASK_PREFIX = re.compile(
    r"(?i)^(?:what(?:'s| is| are)|do you have|please (?:send|advise|confirm|share)|could you|can you)\s+"
)
_GREETING_LINE = re.compile(
    r"(?i)^(hello|hi|dear|thanks|thank you|good morning|good afternoon)\b"
)
_GREETING_PREFIX_RE = re.compile(r"(?i)^(?:dear|hello|hi|hey)\s+[^,]{0,60},\s*")


def letter_asks_quotation(text: str) -> bool:
    """来信谈到价格、报价、PI 或 quotation。"""
    return bool(_TOPICS[0][1].search(str(text or "")))


def translate_fact_text(text: str) -> str:
    """中文资料译成英文。译不出来时返回空串。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    if not _CJK.search(raw):
        return raw
    translated = raw
    for source, target in sorted(_ZH_PHRASES, key=lambda item: len(item[0]), reverse=True):
        translated = translated.replace(source, target)
    translated = re.sub(r"\s+", " ", translated).strip()
    if not translated or _CJK.search(translated):
        return ""
    return translated


def _numbered_questions(text: str) -> list[str]:
    found = []
    blob = str(text or "")
    if not re.search(r"(?m)^\s*\d{1,2}\.\s+\S", blob):
        return found
    for match in re.finditer(r"(?ms)^\s*\d{1,2}\.\s+(.+?)(?=^\s*\d{1,2}\.\s+|\Z)", blob):
        item = re.sub(r"\s+", " ", match.group(1)).strip()
        item = re.split(r"\s+(?:Also,|Additionally,|Furthermore,|Besides,|We look forward\b|Best regards\b|Kind regards\b|Yours sincerely\b|Thanks and regards\b)", item, maxsplit=1, flags=re.I)[0].strip()
        if item and not _is_closing(item):
            found.append(item)
    for para in re.split(r"\n\s*\n", blob):
        piece = para.strip()
        if not piece or re.match(r"\d{1,2}\.\s+\S", piece):
            continue
        if _skip_chunk(piece) or _is_closing(piece):
            continue
        if len(re.findall(r"(?m)^\s*\d{1,2}\.\s+\S", piece)) >= 2:
            continue  # 引导句+编号列表的合并段（无空行分隔）：编号项已提取，整段不当问题
        if "?" in piece or "？" in piece or re.match(r"(?i)(also|additionally|please|could you|can you)\b", piece):
            found.append(re.sub(r"\s+", " ", piece))
    return found


_REQUEST_VERB_RE = re.compile(
    r"(?i)\b(please|could|would|can|may|send|provide|quote|quotation|advise|share|tell|"
    r"inform|know|need|appreciate|let|confirm|require|interested|looking)\b"
)


def _is_fragment(text: str) -> bool:
    """名词性碎片（逗号切出的子短语、签名词），不当独立问题。"""
    t = str(text or "").strip()
    if not t:
        return True
    if "?" in t or "？" in t:
        return False
    if _REQUEST_VERB_RE.search(t):
        return False
    if _topic_of(t):
        return False
    if re.match(r"^[A-Z]", t) and len(t.split()) >= 5:
        return False
    return True


_QUESTION_GATE_RE = re.compile(
    r"(?i)\A\s*(?:please\b|kindly\b|could\b|can\b|would\b|will\b|may\b|might\b|"
    r"do you\b|are you\b|is it\b|is there\b|are there\b|"
    r"what\b|when\b|where\b|which\b|why\b|how\b|who\b|"
    r"let us know\b|"
    r"(?:we|i)\s+(?:also\s+)?would\s+(?:also\s+)?(?:appreciate|like\s+you\s+to)\b|"
    r"(?:we|i)\s+(?:also\s+)?would\s+(?:also\s+)?like\s+to\s+(?:also\s+)?(?:know|see|receive|get|have|request|obtain)\b|"
    r"we need\b|we want\b|"
    r"provide\b|send\b|share\b|advise\b|issue\b|quote\b|confirm\b|"
    r"include\b|arrange\b|deliver\b|inform\b|update\b|"
    r"in addition,\s*please\b|also,\s*please\b)"
)


def _is_question_like(text: str) -> bool:
    """疑问句、礼貌请求、明确祈使才算客户的一问；下单确认等陈述句不算。"""
    t = str(text or "").strip()
    if not t:
        return False
    if "?" in t or "？" in t:
        return True
    if _QUESTION_GATE_RE.match(t):
        return True
    if re.search(r"(?i)\bplease\b", t):
        return True
    return False


def list_inquiry_questions(text: str) -> list[dict]:
    """从客户沟通内容列出每一问。不依赖固定关键词。"""
    found = []
    seen = set()
    numbered = _numbered_questions(text)
    chunks = list(numbered)
    if not numbered:
        chunks.extend(_communication_chunks(text))
    for item in chunks:
        item = _GREETING_PREFIX_RE.sub("", str(item)).strip()
        key = item.casefold()
        if not item or key in seen or _skip_chunk(item) or _is_closing(item) or _is_fragment(item):
            continue
        if not _is_question_like(item):
            continue
        seen.add(key)
        found.append(item)
    used = set()
    questions = []
    for index, item in enumerate(found):
        topic = _topic_of(item)
        heading = _heading_for(item, topic, used)
        used.add(heading)
        questions.append({
            "id": index + 1,
            "source": item,
            "topic": topic,
            "heading": heading,
            "label": _label_for(item, topic),
        })
    return questions


def _compose_inquiry(facts: dict, missing: list) -> tuple[str, str]:
    greet = _latin(facts.get("customer_name")) or "Customer"
    products = facts.get("products") or []
    knowledge = facts.get("knowledge") or []
    confirmed = facts.get("confirmed_pi") or {}
    questions = list_inquiry_questions(facts.get("inquiry_text") or "")
    seen = {str(item.get("source") or "").casefold() for item in questions}
    used = {str(item.get("heading") or "") for item in questions}
    covered_topics = {str(q.get("topic") or "") for q in questions}
    covered_sources = " ".join(str(q.get("source") or "") for q in questions).casefold()
    for extra in facts.get("listed_questions") or []:
        item = str(extra or "").strip()
        if not item or item.casefold() in seen or _skip_chunk(item) or _is_closing(item) or _is_fragment(item):
            continue
        if not _is_question_like(item):
            continue
        topic = _topic_of(item)
        # listing 缩写与 inquiry_text 已提取的同主题问题不重复成段（Regarding 缩写尾巴来源之一）
        if topic and topic in covered_topics:
            continue
        if not topic:
            # 无 topic 匹配词的缩写：内容词已被原问题覆盖六成以上视为重复
            words = [
                w for w in re.split(r"[^a-z0-9\u4e00-\u9fff]+", item.lower())
                if len(w) > 3
            ]
            if words:
                hits = sum(1 for w in words if w in covered_sources)
                if hits >= max(1, (len(words) * 6) // 10):
                    continue
            # 碎片项（发件人头被拆出的单词）不当问题
            if len(item.split()) < 3:
                continue
        covered_topics.add(topic)
        heading = _heading_for(item, topic, used)
        used.add(heading)
        seen.add(item.casefold())
        questions.append({
            "id": len(questions) + 1,
            "source": item,
            "topic": topic,
            "heading": heading,
            "label": _label_for(item, topic),
        })
    lines = [
        f"Dear {greet},",
        "",
        "Thank you for your message.",
        "",
    ]
    answered = []
    for question in questions:
        answer, gap = _answer_question(question, products, knowledge, confirmed)
        question = dict(question)
        question["answer"] = answer
        answered.append(question)
        lines.append(question["heading"])
        lines.append(answer)
        lines.append("")
        if not answer:
            _add(missing, gap or question["label"])
            if question["topic"] in ("price", "delivery", "stock", "electrical", "warranty"):
                _add(missing, "资料未提供")
    if not questions:
        _add(missing, "资料未提供")
    facts["questions"] = answered
    lines.extend([
        "Please tell us which point you want to confirm next.",
        "",
        SIGN_OFF,
    ])
    return "Reply to your inquiry", "\n".join(lines)


def _communication_chunks(text: str) -> list[str]:
    """段落级解析：合并硬折行（RFC2822 75 字符换行）成完整句，编号列表逐条保持。
    按行直切会把句中折行碎片当「每一问」，是下单信/长信垃圾问题的根源。"""
    chunks: list[str] = []

    def push(body: str) -> None:
        body = re.sub(r"\s+", " ", str(body or "")).strip()
        if not body:
            return
        body = re.sub(r"^\[[^\]]+\]\s*", "", body)
        for bit in re.split(r"(?<=[.?!？])\s+", body):
            bit = bit.strip()
            if not bit:
                continue
            if re.match(r"^[^:]{1,40}:\s+\S", bit) and not re.match(r"(?i)^please", bit):
                bit = re.sub(r"^[^:]{1,40}:\s+", "", bit)
            for piece in re.split(r"(?<=[?？])\s*", bit):
                piece = piece.strip()
                if piece:
                    chunks.append(piece)

    for para in re.split(r"\n\s*\n", str(text or "")):
        lines = [ln.strip() for ln in para.splitlines() if ln.strip()]
        if not lines:
            continue
        numbered = [bool(re.match(r"^\d{1,2}\.\s+\S", ln)) for ln in lines]
        if any(numbered):
            cur = ""
            preamble: list[str] = []
            for ln, is_num in zip(lines, numbered):
                if is_num:
                    if cur:
                        push(cur)
                    cur = ln
                elif cur:
                    cur = cur + " " + ln
                else:
                    preamble.append(ln)
            if cur:
                push(cur)
            push(" ".join(preamble))
        else:
            push(" ".join(lines))
    return chunks


def _skip_chunk(chunk: str) -> bool:
    text = str(chunk or "").strip()
    if not text:
        return True
    if _GREETING_LINE.match(text) and "?" not in text and "？" not in text:
        return True
    if re.match(r"(?i)^thank(s| you)\b[^?？]{0,150}$", text):
        return True  # 无问号的感谢寒暄句不当问题
    if re.fullmatch(r"(?i)(we want|we need)\s+(the\s+)?.+", text):
        return True
    if re.fullmatch(r"(?i)(whatsapp|wechat|chat|whatsapp chat|wechat chat)", text):
        return True
    if _is_closing(text):
        return True
    return False


def _is_closing(text: str) -> bool:
    piece = re.sub(r"\s+", " ", str(text or "")).strip()
    if not piece:
        return False
    if piece == SIGN_OFF:
        return True
    if "?" in piece or "？" in piece:
        return False
    if re.fullmatch(
        r"(?i)(best regards,?|kind regards,?|yours sincerely,?|thanks and regards,?|thanks,?|thank you,?|best,?|"
        r"we look forward to[^.?!]*[.!]?)",
        piece,
    ):
        return True
    return bool(re.match(
        r"(?i)^(best regards|kind regards|yours sincerely|thanks and regards)\b",
        piece,
    ) and len(piece.split()) <= 8)


def _split_asked_items(chunk: str) -> list[str]:
    text = re.sub(r"[?？]+$", "", str(chunk or "")).strip()
    body = _ASK_PREFIX.sub("", text).strip() or text
    if _ASK_PREFIX.match(text) and ("," in body or re.search(r"\band\b", body, re.I)):
        parts = [part.strip(" .") for part in re.split(r"\s*,\s*|\s+and\s+", body, flags=re.I)]
        cleaned = []
        for part in parts:
            part = re.sub(r"^(and|or)\s+", "", part, flags=re.I).strip()
            part = re.sub(r"^(the|a|an)\s+", "", part, flags=re.I).strip()
            if part:
                cleaned.append(part)
        if len(cleaned) > 1 and all(1 <= len(part.split()) <= 6 for part in cleaned):
            return cleaned
    if re.search(r"lead\s*time|交期|\bdelivery\b", text, re.I) and re.search(r"local service partner|service partner", text, re.I):
        return ["the lead time", "whether a local service partner is available"]
    return [text]


def _topic_of(question: str) -> str:
    for key, pattern, _label in _TOPICS:
        if pattern.search(question or ""):
            return key
    return ""


def _label_for(question: str, topic: str) -> str:
    for key, _pattern, label in _TOPICS:
        if key == topic:
            return label
    shown = translate_fact_text(question) or question
    return shown[:40]


def _short_topic(question: str) -> str:
    text = translate_fact_text(question) or str(question or "")
    text = re.sub(r"\s+", " ", text).strip(" .")
    text = re.sub(
        r"(?i)^(also,?\s*|additionally,?\s*|furthermore,?\s*|besides,?\s*|please\s+|could you\s+|can you\s+|kindly\s+)",
        "",
        text,
    ).strip()
    text = re.sub(r"(?i)^(advise|confirm|share|send|tell us|let us know)\s+", "", text).strip()
    diff = re.search(
        r"(?i)differences?\s+between\s+(.+?)\s+and\s+(.+?)(?:\s+in\b|\s+for\b|[?.]|$)",
        text,
    )
    if diff:
        left = diff.group(1).strip(" ,.")
        right = diff.group(2).strip(" ,.")
        return f"the differences between {left} and {right}"
    clause = re.split(r"[?.]", text)[0].strip(" ,.")
    words = [word for word in clause.split() if word]
    short = " ".join(words[:8]).strip(" ,.")
    return short or "this point"


def _heading_for(question: str, topic: str, used: set) -> str:
    preferred = _OPENERS.get(topic) or ""
    if preferred and preferred not in used:
        return preferred
    topic_text = _short_topic(question)
    prefixes = (
        "Regarding {topic}:",
        "Concerning {topic}:",
        "As for {topic}:",
        "About {topic}:",
        "For {topic}:",
        "On {topic}:",
    )
    for template in prefixes:
        shown = topic_text[0].lower() + topic_text[1:] if topic_text else "this point"
        if shown.startswith("the "):
            candidate = template.format(topic=shown)
        else:
            candidate = template.format(topic=shown)
        if candidate not in used and "Regarding what you mentioned" not in candidate:
            return candidate
    for opener in _FALLBACK_OPENERS:
        if opener not in used:
            return opener
    return f"On question {len(used) + 1}:"


def _answer_question(question: dict, products: list, knowledge: list, confirmed: dict) -> tuple[str, str]:
    topic = question.get("topic") or ""
    chunks = []
    translation_failed = False
    if topic == "price":
        chunks.extend(_confirmed_pi_lines(confirmed))
    elif topic == "certifications":
        for product in products:
            shown = translate_fact_text(product.get("certifications"))
            if product.get("certifications") and not shown:
                translation_failed = True
                continue
            if not shown:
                continue
            model = _latin(product.get("product_model")) or "Model"
            chunks.append(f"{model}: {shown}")
        cited, failed = _matching_knowledge(knowledge, question, kinds=("质量认证", "产品补充", "宣传素材", "客户案例"))
        chunks.extend(cited)
        translation_failed = translation_failed or failed
    elif topic in ("animal_weight_range", "screen", "tidal_volume", "driving_mechanism", "product_model"):
        for product in products:
            shown = translate_fact_text(product.get(topic))
            if product.get(topic) and not shown:
                translation_failed = True
                continue
            if not shown:
                continue
            model = _latin(product.get("product_model")) or "Model"
            chunks.append(f"{model}: {shown}")
        cited, failed = _matching_knowledge(knowledge, question)
        chunks.extend(cited)
        translation_failed = translation_failed or failed
    else:
        cited, failed = _matching_knowledge(knowledge, question)
        chunks.extend(cited)
        translation_failed = translation_failed or failed
    answer = "\n".join(chunk for chunk in chunks if chunk and not _CJK.search(chunk))
    if answer:
        return answer, ""
    if translation_failed:
        return "", "中文资料待译"
    return "", question.get("label") or "资料未提供"


def _matching_knowledge(knowledge: list, question: dict, kinds: tuple[str, ...] | None = None) -> tuple[list[str], bool]:
    topic = question.get("topic") or ""
    pattern = None
    for key, item_pattern, _label in _TOPICS:
        if key == topic:
            pattern = item_pattern
            break
    tokens = _question_tokens(question.get("source") or "")
    lines = []
    failed = False
    for item in knowledge or []:
        if kinds and str(item.get("type") or "") not in kinds:
            continue
        blob = " ".join((str(item.get("title") or ""), str(item.get("detail") or "")))
        matched = bool(pattern and pattern.search(blob))
        if not matched and tokens:
            folded = blob.casefold()
            matched = any(token in folded for token in tokens)
        if not matched:
            continue
        title = translate_fact_text(item.get("title"))
        detail = translate_fact_text(item.get("detail"))
        if (item.get("title") and not title) or (item.get("detail") and not detail):
            failed = True
            continue
        if title and detail:
            lines.append(f"{title}: {detail}")
        elif title or detail:
            lines.append(title or detail)
    return lines, failed


def _question_tokens(question: str) -> list[str]:
    words = re.findall(r"[A-Za-z]{4,}", question or "")
    stop = {"what", "have", "your", "with", "from", "this", "that", "please", "about", "would", "could"}
    return [word.casefold() for word in words if word.casefold() not in stop]


def _confirmed_pi_lines(confirmed: dict) -> list[str]:
    lines = []
    mapping = (
        ("pi_no", "PI number"),
        ("amount", "Amount"),
        ("currency", "Currency"),
        ("validity", "Validity"),
    )
    for key, label in mapping:
        shown = _latin((confirmed or {}).get(key))
        if shown:
            lines.append(f"{label}: {shown}")
    return lines


def finalize_reply_body(plan: dict, model_body: str = "") -> str:
    """最终正文保留每一问。模型漏问或写出无依据内容时，改回整理后的问答稿。"""
    canonical = str((plan or {}).get("body") or "")
    facts = (plan or {}).get("facts") or {}
    body = str(model_body or "").strip() or canonical
    if body != canonical:
        body = guard_body(body, facts)
    if _CJK.search(body) or re.search(r"\battached\b|附件已附上", body, re.I):
        body = canonical
    for question in facts.get("questions") or []:
        heading = str(question.get("heading") or "")
        if not heading:
            continue
        if heading not in body:
            if _body_covers(body, question):
                continue  # LLM 已用编号等其他措辞覆盖该问，不再拼回 canonical 段（防 Regarding 尾巴）
            section = _question_section(canonical, heading)
            if not section or len(section.splitlines()) <= 1:
                continue  # canonical 无实际答案：拼回只会留空标题行
            body = _restore_question(body, canonical, heading)
        elif _section_unsupported(body, heading, facts, question):
            body = _replace_question_answer(body, heading, str(question.get("answer") or ""))
    body = _trim_trailing_placeholders(body)
    if SIGN_OFF not in body:
        body = (body.rstrip() + "\n\n" + SIGN_OFF).strip()
    def _needs_restore(question: dict) -> bool:
        heading = str(question.get("heading") or "")
        if not heading or heading in body or _body_covers(body, question):
            return False
        section = _question_section(canonical, heading)
        return bool(section) and len(section.splitlines()) > 1

    if any(_needs_restore(question) for question in facts.get("questions") or []):
        return format_mail_body(canonical)
    return format_mail_body(body)


_PLACEHOLDER_HEADING_RE = re.compile(r"(?i)^(regarding|concerning|about the)\b[^:\n]{0,90}[:：]\s*$")


def _trim_trailing_placeholders(body: str) -> str:
    """剪掉正文尾部连续的『标题行无内容』占位段（垃圾问题的空壳）。"""
    lines = str(body or "").splitlines()
    while lines:
        last = lines[-1].strip()
        if not last:
            lines.pop()
            continue
        if _PLACEHOLDER_HEADING_RE.match(last):
            lines.pop()
            continue
        break
    return "\n".join(lines).rstrip()


def _body_covers(body: str, question: dict) -> bool:
    """正文是否已实质覆盖该问题（heading 字面不同也认）。
    取问题原文/标签的内容词，六成以上出现在正文即视为已答。"""
    text = str(body or "").lower()
    if not text:
        return False
    for source in (question.get("source"), question.get("label")):
        words = [
            w for w in re.split(r"[^a-z0-9\u4e00-\u9fff]+", str(source or "").lower())
            if len(w) > 3
        ]
        if words:
            hits = sum(1 for w in words if w in text)
            if len(words) <= 4:
                if any(w in text for w in words):
                    return True
                continue
            if hits >= max(2, (len(words) * 6) // 10):
                return True
    return False


def _restore_question(body: str, canonical: str, heading: str) -> str:
    section = _question_section(canonical, heading)
    if not section:
        return body
    marker = "Please tell us which point you want to confirm next."
    if marker in body:
        return body.replace(marker, section + "\n" + marker, 1)
    return (body.rstrip() + "\n\n" + section).strip()


def _question_section(body: str, heading: str) -> str:
    lines = str(body or "").splitlines()
    for index, line in enumerate(lines):
        if line.strip() != heading:
            continue
        collected = [heading]
        for follow in lines[index + 1:]:
            if follow.strip() == "Please tell us which point you want to confirm next.":
                break
            if follow.strip() in _OPENERS.values() or follow.strip() in _FALLBACK_OPENERS:
                break
            if follow.startswith("On ") and follow.endswith(":"):
                break
            collected.append(follow)
        return "\n".join(collected).strip()
    return ""


def _replace_question_answer(body: str, heading: str, answer: str) -> str:
    section = _question_section(body, heading)
    if not section:
        return body
    replacement = heading if not answer else heading + "\n" + answer
    return body.replace(section, replacement, 1)


def _section_unsupported(body: str, heading: str, facts: dict, question: dict) -> bool:
    section = _question_section(body, heading)
    answer = section[len(heading):].strip() if section.startswith(heading) else section
    if not answer:
        return False
    allowed = str(question.get("answer") or "")
    if answer == allowed:
        return False
    if _sentence_blocked(answer, facts):
        return True
    if not allowed and re.search(r"\b\d{3,}\b|\bUSD\b|\bEUR\b|\bCE\b|\bISO\b|\bFOB\b", answer):
        return True
    return False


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
    body = (
        f"Dear {greet},\n\n"
        f"RHC Medical supports veterinary teams{where} with anesthesia and monitoring equipment.\n\n"
        f"Our work stays close to daily clinic use: stable ventilation, clear operation, and service that a distributor can explain without a long setup. "
        f"We do not push one model in a first note. "
        f"The aim is to show how the company works and where the equipment line helps a practice, a hospital, or a dealer who needs a dependable partner.\n\n"
        f"Clinics often ask for equipment that is straightforward to train on, consistent from case to case, and supported after installation. "
        f"That is the standard we keep across the line. "
        f"If this direction fits the accounts {greet} already serves, we can continue from the needs of those customers.\n\n"
        f"Reply to this message if a short company introduction would help your next discussion.\n\n"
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
        f"Days since that message: {int(previous.get('days') or 0)}.\n\n"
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
    lines = [f"Dear {greet},", "", "Please find the quotation details below.", ""]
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
    lines.extend(["", "Please review these details and let us know if you need any clarification.", "", SIGN_OFF])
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
    for item in (facts or {}).get("knowledge") or []:
        certs += "\n" + str(item.get("title") or "") + "\n" + str(item.get("detail") or "")
    previous = str(((facts or {}).get("previous") or {}).get("body") or "")
    # 客户来信里出现过的术语允许复述：客户自己写的 CIF/30% T/T/FOB 等不是 LLM 幻觉
    customer_text = previous + "\n" + str((facts or {}).get("inquiry_text") or "")
    order = (facts or {}).get("order") or {}
    confirmed = (facts or {}).get("confirmed_pi") or {}
    repeated = _sentence_in(sentence, previous)
    if re.search(r"\bCE\b", sentence) and not re.search(r"\bCE\b", certs) and not repeated and not re.search(r"\bCE\b", customer_text):
        return True
    if re.search(r"\bISO\b", sentence) and not re.search(r"\bISO\b", certs) and not repeated and not re.search(r"\bISO\b", customer_text):
        return True
    trade = str(order.get("trade_terms") or "")
    payment = str(order.get("payment") or "")
    validity = str(order.get("validity") or confirmed.get("validity") or "")
    if re.search(r"\bFOB\b", sentence, re.I) and not re.search(r"\bFOB\b", trade, re.I) and not repeated and not re.search(r"\bFOB\b", customer_text, re.I):
        return True
    if re.search(r"\bCIF\b", sentence, re.I) and not re.search(r"\bCIF\b", trade, re.I) and not repeated and not re.search(r"\bCIF\b", customer_text, re.I):
        return True
    if re.search(r"T\s*/\s*T", sentence) and not re.search(r"T\s*/\s*T", payment) and not repeated and not re.search(r"T\s*/\s*T", customer_text):
        return True
    if re.search(r"30\s*%", sentence) and not re.search(r"30\s*%", payment) and not repeated and not re.search(r"30\s*%", customer_text):
        return True
    if re.search(r"15\s*-?\s*days?", sentence, re.I) and not re.search(r"15\s*-?\s*days?", validity, re.I) and not repeated and not re.search(r"15\s*-?\s*days?", customer_text, re.I):
        return True
    pi_no = str(order.get("pi_no") or confirmed.get("pi_no") or "")
    if re.search(r"\bPI[-–—\s]*\d", sentence, re.I) and not pi_no and not repeated and not re.search(r"\bPI[-–—\s]*\d", customer_text, re.I):
        return True
    amount = str(order.get("amount") or confirmed.get("amount") or "")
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
        return _strip_quoted_history(body), False
    summary = str(mail.get("summary") or "").strip()
    if summary:
        return summary, True
    raise DraftError("这封信没有正文")


_REPLY_CUT_RE = [
    re.compile(r"于\s*\d{4}年.{0,40}写道"),
    re.compile(r"(?i)\bwrote\s*[:：]?\s*$"),
    re.compile(r"[-—―]{5,}"),
]
_HEADER_LINE_RE = re.compile(r"(?i)^(发件人|收件人|发送时间|主题|from|to|sent|subject|date)\s*[:：]")
_BARE_EMAIL_RE = re.compile(r"^[\w.+-]+@[\w-]+\.[\w.]+$")
_SIGNOFF_RE = re.compile(r"(?i)^(best regards|kind regards|best wishes|regards|sales team)"
                         r"([,，.。\s]*[\w .,&]*)?$")


def _looks_like_signature(stripped: str) -> bool:
    """尾部签名行：公司名/职位/裸邮箱/电话/Sales Team 收尾。"""
    if not stripped:
        return True
    if _BARE_EMAIL_RE.fullmatch(stripped):
        return True
    if _HEADER_LINE_RE.match(stripped):
        return True
    if re.search(r"(有限公司|集团|Co\.,?\s?Ltd|Ltd\.?|Inc\.?|GmbH|S\.A\.)", stripped, re.I):
        return True
    if re.match(r"[\u4e00-\u9fff]{2,4}\s*(市场专员|销售经理|总经理|经理|专员|主管|工程师|市场部)", stripped):
        return True
    if re.match(r"(?i)^(tel|phone|mobile|telp|whatsapp|微信|电话|邮箱|web|www\.)", stripped):
        return True
    if re.fullmatch(r"\+?[\d\s-]{7,}", stripped):
        return True
    if _SIGNOFF_RE.match(stripped):
        return True
    if re.fullmatch(r"[A-Z][A-Za-z&.\-]{1,30}(?:\s+[A-Z][A-Za-z&.\-]{1,30}){0,2}", stripped):
        return True  # Kyle / Manager / Innovettex 这类无标点短词行（人名/职位/公司名）
    return False


def _strip_quoted_history(text: str) -> str:
    """截掉回信引用链：引用行、发件人头、分隔线，只留最新一层正文（尾部签名块一并剥掉）。
    引用链会混进「每一问」提取，是询盘回复结尾出现 Regarding 垃圾尾巴的根源。"""
    lines = str(text or "").splitlines()
    kept: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(">") or stripped.startswith("＞"):
            break
        if any(pattern.search(stripped) for pattern in _REPLY_CUT_RE):
            break
        if _HEADER_LINE_RE.match(stripped):
            continue
        kept.append(line)
    popped = 0
    while kept and popped < 8 and _looks_like_signature(kept[-1].strip()):
        kept.pop()
        popped += 1
    return "\n".join(kept).strip()


def prepare_reply_draft(
    *,
    mail: dict,
    products: list | None = None,
    customer_name: str = "",
    country: str = "",
    rule_text: str = "",
    knowledge: list | None = None,
    confirmed_pi: dict | None = None,
    product_models: list | None = None,
    listed_questions: list | None = None,
    is_admin: bool = False,
    is_claimer: bool = False,
    today: date | None = None,
) -> dict:
    """把一封已同步的客户来信收成询盘回复草稿。不写记录，不发信。"""
    text, used_summary = classify_reply(mail)
    draft_text = format_mail_body(text) or text
    lead_id = str((mail or {}).get("lead_id") or "").strip()
    if lead_access_denied(lead_id=lead_id, is_admin=is_admin, is_claimer=is_claimer):
        raise DraftError("仅该线索的认领人或管理员可生成草稿", 403)
    named = models_named_in_text(text, products or [])
    chosen = list(named)
    catalog = {
        str(item.get("product_model") or item.get("model") or "").strip().casefold():
        str(item.get("product_model") or item.get("model") or "").strip()
        for item in products or []
        if isinstance(item, dict) and str(item.get("product_model") or item.get("model") or "").strip()
    }
    for raw in product_models or []:
        model = catalog.get(str(raw or "").strip().casefold())
        if model and model not in chosen:
            chosen.append(model)
    plan = prepare_draft(
        draft_type="inquiry",
        customer_name=customer_name,
        country=country,
        product_models=chosen,
        products=products or [],
        inquiry_text=draft_text,
        rule_text=rule_text,
        knowledge=knowledge or [],
        confirmed_pi=confirmed_pi,
        listed_questions=listed_questions,
        today=today,
    )
    if used_summary:
        plan["missing"].insert(0, "正文全文")
        plan["facts"]["missing"] = list(plan["missing"])
    plan["prompt"] = _build_prompt(plan["facts"], rule_text, "")
    plan["inquiry_text"] = text
    plan["asks_quotation"] = letter_asks_quotation(text)
    plan["named_models"] = named
    plan["body"] = finalize_reply_body(plan, plan["body"])
    return plan


PI_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
PI_DEFAULTS = {
    "shipping_term": "FOB",
    "payment_terms": "100% advance payment by TT",
    "deliver_to": "The Same as INVOICE TO",
    "delivery_time": "10 working days after receipt of payment",
    "ship_via": "By Air",
    "departure_port": "China Port",
    "beneficiary_bank": "CHINA CITIC BANK",
    "beneficiary_bank_address": "China CITIC Bank H.0.General Banking,Beijing, China",
    "beneficiary_swift": "CIBKCNBJ100",
    "beneficiary_account": "A/C No.: 8110701014202067410",
    "beneficiary_name": "Beijing Real Healthcare Medical Equipment Co.,Ltd",
    "beneficiary_address": "Room 401, 4th Floor, Building 2, No. 3 Yard, Hongda South Road, Beijing Economic-Technological Development Area, Beijing, China",
}


def pi_invoice_date(today: date | None = None) -> str:
    day = today or datetime.now(TZ).date()
    return f"{day.day} {PI_MONTHS[day.month - 1]} {day.year}"


def _pi_number(value) -> float | None:
    text = str(value or "").strip().replace(",", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _fmt_pi_amount(value: float) -> str:
    if value == int(value):
        return str(int(value))
    return ("%.2f" % value).rstrip("0").rstrip(".")


def pi_line_amount(qty, unit_price) -> str:
    quantity = _pi_number(qty)
    price = _pi_number(unit_price)
    if quantity is None or price is None:
        return ""
    return _fmt_pi_amount(quantity * price)


def _under_thousand_words(number: int) -> str:
    ones = (
        "", "ONE", "TWO", "THREE", "FOUR", "FIVE", "SIX", "SEVEN", "EIGHT", "NINE",
        "TEN", "ELEVEN", "TWELVE", "THIRTEEN", "FOURTEEN", "FIFTEEN", "SIXTEEN",
        "SEVENTEEN", "EIGHTEEN", "NINETEEN",
    )
    tens = ("", "", "TWENTY", "THIRTY", "FORTY", "FIFTY", "SIXTY", "SEVENTY", "EIGHTY", "NINETY")
    parts = []
    hundred, rest = divmod(number, 100)
    if hundred:
        parts.append(ones[hundred] + " HUNDRED")
    if rest >= 20:
        ten, one = divmod(rest, 10)
        parts.append(tens[ten] + ((" " + ones[one]) if one else ""))
    elif rest:
        parts.append(ones[rest])
    return " ".join(parts)


def usd_amount_words(amount) -> str:
    number = _pi_number(amount)
    if number is None:
        return ""
    negative = number < 0
    number = abs(number)
    dollars = int(number)
    cents = int(round((number - dollars) * 100))
    if cents == 100:
        dollars += 1
        cents = 0
    scales = ("", "THOUSAND", "MILLION", "BILLION")
    chunks = []
    remaining = dollars
    scale = 0
    if remaining == 0:
        chunks.append("ZERO")
    while remaining and scale < len(scales):
        remaining, chunk = divmod(remaining, 1000)
        if chunk:
            words = _under_thousand_words(chunk)
            if scales[scale]:
                words += " " + scales[scale]
            chunks.append(words)
        scale += 1
    text = " ".join(reversed(chunks))
    if cents:
        text += f" AND {cents:02d}/100"
    if negative:
        text = "MINUS " + text
    return text


def _pi_payment_field(raw: dict, key: str) -> str:
    if key not in raw or raw.get(key) is None:
        return PI_DEFAULTS[key]
    return str(raw.get(key) or "").strip()


def normalize_pi(data: dict | None) -> dict:
    """按确认内容重算行金额、小计、总额和大写金额。币种固定 USD。"""
    raw = dict(data or {})
    lines = []
    subtotal = 0.0
    seen = False
    for item in raw.get("lines") or []:
        row = dict(item or {}) if isinstance(item, dict) else {}
        model = _pi_english_line(str(row.get("description") or row.get("model") or "").strip())
        amount = pi_line_amount(row.get("qty"), row.get("unit_price"))
        row["model"] = model
        row["description"] = model
        row["qty"] = str(row.get("qty") or "").strip()
        row["unit_price"] = str(row.get("unit_price") or "").strip()
        row["amount"] = amount
        if amount:
            subtotal += float(amount)
            seen = True
        lines.append(row)
    if not lines:
        lines = [{"model": "", "description": "", "qty": "", "unit_price": "", "amount": ""}]
    freight_raw = str(raw.get("freight_cost") or "").strip()
    freight_num = _pi_number(freight_raw)
    freight_for_total = freight_num if freight_num is not None else 0.0
    grand = _fmt_pi_amount((subtotal if seen else 0.0) + freight_for_total)
    company = str(raw.get("company") or raw.get("customer_name") or "").strip()
    normalized = {
        "pi_no": str(raw.get("pi_no") or raw.get("invoice_no") or "").strip(),
        "invoice_no": str(raw.get("pi_no") or raw.get("invoice_no") or "").strip(),
        "customer_name": company,
        "company": company,
        "address": str(raw.get("address") or "").strip(),
        "contact_person": str(raw.get("contact_person") or "").strip(),
        "tel": str(raw.get("tel") or "").strip(),
        "cell": str(raw.get("cell") or "").strip(),
        "po_no": str(raw.get("po_no") or "").strip(),
        "invoice_date": str(raw.get("invoice_date") or "").strip(),
        "shipping_term": str(raw.get("shipping_term") or "").strip(),
        "payment_terms": str(raw.get("payment_terms") or "").strip(),
        "deliver_to": "The Same as INVOICE TO",
        "deliver_note": str(raw.get("deliver_note") or "").strip(),
        "delivery_time": str(raw.get("delivery_time") or "").strip(),
        "ship_via": str(raw.get("ship_via") or "").strip(),
        "departure_port": str(raw.get("departure_port") or "").strip(),
        "destination_port": str(raw.get("destination_port") or "").strip(),
        "beneficiary_bank": _pi_payment_field(raw, "beneficiary_bank"),
        "beneficiary_bank_address": _pi_payment_field(raw, "beneficiary_bank_address"),
        "beneficiary_swift": _pi_payment_field(raw, "beneficiary_swift"),
        "beneficiary_account": _pi_payment_field(raw, "beneficiary_account"),
        "beneficiary_name": _pi_payment_field(raw, "beneficiary_name"),
        "beneficiary_address": _pi_payment_field(raw, "beneficiary_address"),
        "freight_cost": freight_raw if freight_num is not None or freight_raw == "" else freight_raw,
        "currency": "USD",
        "font_size": str(raw.get("font_size") or "12").strip() or "12",
        "lines": lines,
        "subtotal": _fmt_pi_amount(subtotal) if seen else "0",
        "grand_total": grand,
        "amount": grand,
        "amount_words": usd_amount_words(grand),
    }
    return normalized


def pi_month_prefix(when=None) -> str:
    now = when or datetime.now(TZ)
    if isinstance(now, date) and not isinstance(now, datetime):
        now = datetime(now.year, now.month, now.day, tzinfo=TZ)
    return f"PI-FRAME-{now.strftime('%y%m')}-"


def next_pi_no(saved_numbers=None, when=None) -> str:
    """按已保存编号生成当月下一个 PI 号。外形 PI-FRAME-年月-序号，序号从 001 起。"""
    prefix = pi_month_prefix(when)
    max_seq = 0
    for raw in saved_numbers or []:
        text = str(raw or "").strip()
        if not text.startswith(prefix):
            continue
        tail = text[len(prefix):]
        if tail.isdigit():
            max_seq = max(max_seq, int(tail))
    return f"{prefix}{max_seq + 1:03d}"


_PI_PRODUCT_NAME_EN = {
    "动物专用麻醉机": "Veterinary Anesthesia Machine",
    "动物麻醉工作站": "Veterinary Anesthesia Workstation",
    "动物用麻醉呼吸机": "Veterinary Anesthesia Ventilator",
    "核磁兼容型动物麻醉机": "MRI-Compatible Veterinary Anesthesia Machine",
    "动物呼吸机": "Veterinary Ventilator",
    "异宠麻醉机": "Exotic Animal Anesthesia Machine",
    "大动物麻醉工作站": "Large Animal Anesthesia Workstation",
    "实验室用麻醉机": "Laboratory Anesthesia Machine",
    "双气源（氧气&空气）设备": "Dual Gas Source (Oxygen & Air) Equipment",
    "空气泵": "Air Pump",
    "注射泵（SA系列）": "Syringe Pump (SA Series)",
    "注射泵（SP系列）": "Syringe Pump (SP Series)",
    "兽用监护仪": "Veterinary Patient Monitor",
    "麻醉机": "Anesthesia Machine",
    "辅助设备": "Auxiliary Equipment",
    "氧气源": "Oxygen Supply",
    "便携式麻醉机": "Portable Anesthesia Machine",
}


_PI_EN_SORTED = sorted(_PI_PRODUCT_NAME_EN.items(), key=lambda kv: -len(kv[0]))


def _pi_english_line(text: str) -> str:
    """PI 行文本里的已知中文产品名子串替换为英文（键长降序防『麻醉机』先切『动物专用麻醉机』）。"""
    out = str(text or "")
    for zh, en in _PI_EN_SORTED:
        if zh in out:
            out = out.replace(zh, en)
    return re.sub(r"  +", " ", out).strip()


def _pi_english_name(name: str) -> str:
    """PI 单产品描述必须英文：映射主数据中文名；未映射的中文一律丢弃，只留英文型号。"""
    text = str(name or "").strip()
    if not text:
        return ""
    mapped = _PI_PRODUCT_NAME_EN.get(text)
    if mapped:
        return mapped
    if _CJK.search(text):
        return ""  # 未登记的新中文产品名：不进 PI，避免中文渗出（新上市产品请补映射表）
    return text


def prepare_pi_draft(
    *,
    customer_name: str = "",
    contact_person: str = "",
    models: list | None = None,
    products: list | None = None,
    knowledge: list | None = None,
    pi_no: str = "",
    invoice_date: str = "",
) -> dict:
    """PI 起草。带入模板默认条款。没有已确认单价时，单价和金额留空。"""
    selected_models = [str(model or "").strip() for model in (models or []) if str(model or "").strip()]
    lines = []
    for model in selected_models:
        product = _product_by_model(products or [], model) or {}
        linked = _usable_knowledge(
            knowledge or [],
            [{"product_model": str(product.get("product_model") or product.get("model") or model)}],
        )
        unit = _explicit_unit_price(product, linked)
        name = _pi_english_name(
            str(product.get("product_name") or product.get("name") or model).strip() or model
        ) or model
        if name == model or name.lower().startswith(model.lower()):
            description = name
        else:
            description = f"{model} {name}"
        lines.append({
            "model": description,
            "description": description,
            "name": name,
            "qty": "1",
            "unit_price": unit,
            "amount": unit if unit else "",
        })
    draft = {
        "pi_no": str(pi_no or "").strip(),
        "invoice_no": str(pi_no or "").strip(),
        "customer_name": str(customer_name or "").strip(),
        "company": str(customer_name or "").strip(),
        "address": "",
        "contact_person": str(contact_person or "").strip(),
        "tel": "",
        "cell": "",
        "po_no": "",
        "invoice_date": str(invoice_date or "").strip() or pi_invoice_date(),
        "destination_port": "",
        "freight_cost": "",
        "currency": "USD",
        "font_size": "12",
        "lines": lines,
        **PI_DEFAULTS,
    }
    return normalize_pi(draft)


def apply_pi_model(draft: dict, model_data: dict | None) -> dict:
    """模型只允许整理客户名称。价格、付款、交期、港口和运费保持起草结果。"""
    base = normalize_pi(draft)
    incoming = model_data if isinstance(model_data, dict) else {}
    shown = str(incoming.get("customer_name") or incoming.get("company") or "").strip()
    if shown:
        base["customer_name"] = shown
        base["company"] = shown
    return normalize_pi(base)


def pi_amount_total(lines: list | None) -> str:
    """订单金额按各行已确认金额合计。空行不计入；全部为空时留空。"""
    total = 0.0
    seen = False
    for item in lines or []:
        if not isinstance(item, dict):
            continue
        raw = str(item.get("amount") or "").strip()
        if not raw:
            raw = pi_line_amount(item.get("qty"), item.get("unit_price"))
        if not raw:
            continue
        try:
            total += float(raw)
        except ValueError:
            continue
        seen = True
    if not seen:
        return ""
    return _fmt_pi_amount(total)


def render_confirmed_pi(confirmed: dict) -> str:
    """下载文件只使用销售确认后的字段。"""
    data = normalize_pi(confirmed)
    lines = [
        "Proforma Invoice",
        "Company: " + data["company"],
        "Address: " + data["address"],
        "Contact Person: " + data["contact_person"],
        "Tel: " + data["tel"],
        "Cell: " + data["cell"],
        "PO No: " + data["po_no"],
        "Invoice No: " + data["pi_no"],
        "Invoice Date: " + data["invoice_date"],
        "Shipping Term: " + data["shipping_term"],
        "Payment Terms: " + data["payment_terms"],
        "DELIVER TO: " + data["deliver_to"] + ((" " + data["deliver_note"]) if data.get("deliver_note") else ""),
        "Delivery Time: " + data["delivery_time"],
        "Ship Via: " + data["ship_via"],
        "Departure Port: " + data["departure_port"],
        "Destination Port: " + data["destination_port"],
        "Unit Price (USD)",
        "Signature",
        "Lines:",
    ]
    for item in data.get("lines") or []:
        lines.append(
            " | ".join((
                str(item.get("model") or ""),
                "qty " + str(item.get("qty") or ""),
                "unit " + str(item.get("unit_price") or ""),
                "amount " + str(item.get("amount") or ""),
            ))
        )
    lines.extend((
        "Sub-Total: " + data["subtotal"],
        "Freight Cost: " + data["freight_cost"],
        "Grand Total US$: " + data["grand_total"],
        "TOTAL AMOUNT: SAY US DOLLARS " + data["amount_words"] + " ONLY.",
        "Beneficiary's Bank: " + data["beneficiary_bank"],
        "SWIFT CODE: " + data["beneficiary_swift"],
    ))
    return "\n".join(lines)


def render_confirmed_pi_pdf(confirmed: dict) -> bytes:
    """按模板版式生成 PDF。只使用销售确认后的内容和调整后的字号。"""
    from app.pi_pdf import render_pi_template_pdf
    return render_pi_template_pdf(normalize_pi(confirmed))


def pdf_plain_text(pdf: bytes) -> str:
    """从本模块生成的 PDF 取出正文，供核对确认内容。"""
    raw = pdf.decode("latin-1", errors="ignore")
    found = re.findall(r"\((?:\\.|[^\\)])*\)", raw)
    lines = []
    for item in found:
        inner = item[1:-1]
        inner = inner.replace("\\(", "(").replace("\\)", ")").replace("\\\\", "\\")
        lines.append(inner)
    return "\n".join(lines)


def _simple_pdf(text: str) -> bytes:
    lines = str(text or "").splitlines() or [""]
    content = ["BT", "/F1 11 Tf", "50 780 Td", "14 TL"]
    for index, line in enumerate(lines):
        safe = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        if index:
            content.append("T*")
        content.append(f"({safe}) Tj")
    content.append("ET")
    stream = "\n".join(content).encode("latin-1", errors="replace")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out.extend(f"{index} 0 obj\n".encode("ascii"))
        out.extend(obj)
        out.extend(b"\nendobj\n")
    xref = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        out.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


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


def _usable_knowledge(items: list, products: list) -> list:
    models = {
        str(product.get("product_model") or "").strip().casefold()
        for product in products or []
        if str(product.get("product_model") or "").strip()
    }
    if not models:
        return []
    found = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        status = str(item.get("状态") or item.get("status") or "").strip()
        kind = str(item.get("类型") or item.get("type") or "").strip()
        linked = str(item.get("关联产品") or item.get("product") or "").strip()
        if status != "已通过" or kind not in REPLY_KNOWLEDGE_TYPES:
            continue
        if not linked or linked.casefold() not in models:
            continue
        found.append({
            "type": kind,
            "product": linked,
            "title": str(item.get("标题") or item.get("title") or "").strip(),
            "detail": str(item.get("说明") or item.get("detail") or "").strip(),
        })
    return found


def _confirmed_pi_fact(confirmed) -> dict:
    data = confirmed if isinstance(confirmed, dict) else {}
    return {
        "pi_no": str(data.get("pi_no") or "").strip(),
        "amount": str(data.get("amount") or "").strip(),
        "currency": str(data.get("currency") or "").strip(),
        "validity": str(data.get("validity") or "").strip(),
    }


def _product_by_model(products: list, model: str) -> dict | None:
    for item in products or []:
        if not isinstance(item, dict):
            continue
        current = str(item.get("product_model") or item.get("model") or "").strip()
        if current.casefold() == str(model or "").strip().casefold():
            return item
    return None


def _explicit_unit_price(product: dict, knowledge: list) -> str:
    direct = str((product or {}).get("unit_price") or "").strip()
    if direct:
        return direct
    for item in knowledge or []:
        found = _UNIT_PRICE.search(" ".join((
            str(item.get("title") or ""),
            str(item.get("detail") or item.get("说明") or ""),
        )))
        if found:
            return found.group(1)
    return ""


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
